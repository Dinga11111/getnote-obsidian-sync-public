"""C1 审核包（2026-12-30 阶段4）：把 A/B/C/X 候选 + 原句上下文 + 字典/提示表/历史裁定命中
打包成 1 份审核包，AI 读 1 份即可裁决；同时提供紧凑判决（verdicts）→ finalize 阶段输入 的展开。

输出（默认）：
  reports/审核包_<批次>.json   结构化全量（含每个候选项 id，供程序/定向查询）
  reports/审核包_<批次>.md     紧凑可读版（AI 一次读取即可裁决）
  reports/判决模板_<批次>.json 空判决模板（AI 另存为 reports/判决_<批次>.json 后填）

紧凑判决格式（AI 只交这一份）：
  {
    "batch": "<批次>",
    "verdicts": [
      {"id": "A-001", "level": "高|中|低|待确认", "verdict": "改|不改|...", "note": "理由",
       "path": "可选", "type": "tag|body|title|filename 可选", "new": "可选覆盖"}
    ],
    "needs_ruling": [{"id": "A-002", "kind": "ambiguous_version|semantic_unconfirmed|conflict",
                      "official": "可选", "note": "口径说明"}]
  }
  - level=高 且 verdict 不是「不改」→ 进该阶段 changes（需有可用新值；type/path 缺省见下）；
  - 其余 level → 进该阶段 grading/reviewed/c_review（中/低/待确认）；
  - 未在 verdicts 里出现的候选 → 自动按「低」兜底进备查（保证候选无漏）。
  - 展开后的结构即 finalize_batch.py --decisions 所需格式，可直接
    finalize_batch.py --batch <批次> --decisions reports/判决_<批次>.json --apply
"""
import argparse
import collections
import json
import pathlib
import re
import sys

HERE = pathlib.Path(__file__).parent
DATA = HERE / 'data'
REPORTS = HERE / 'reports'
LAYERS = HERE / 'spellcheck' / 'layers'
LEDGER = HERE / 'decision_ledger.json'
CN_RE = re.compile(r'[\u4e00-\u9fff]')
WHERE_OK = ('tag', 'body', 'title', 'filename')


def _wstat(wc):
    """事实锚点位置计数 → body7/title1 形式。"""
    return '/'.join(f'{k}{wc[k]}' for k in ('body', 'title', 'filename', 'tag') if wc.get(k))


def read_json(path, default=None):
    try:
        return json.load(open(path, encoding='utf-8'))
    except Exception:
        return default


def batch_sync_time(batch):
    try:
        return f'{batch[0:4]}-{batch[4:6]}-{batch[6:8]} {batch[9:11]}:{batch[11:13]}'
    except Exception:
        return batch


# ---------- 原句定位（与 finalize_batch 同口径的轻量实现，避免反向依赖） ----------

def match_iter(text, word):
    if not text or not word:
        return []
    pat = re.escape(word)
    flags = 0
    if not CN_RE.search(word):
        pat = r'(?<![A-Za-z0-9])' + pat + r'(?![A-Za-z0-9])'
        flags = re.I
    return list(re.finditer(pat, text, flags))


def match_iter_sub(text, word):
    if not text or not word:
        return []
    return list(re.finditer(re.escape(word), text, re.I))


def units_of(text):
    out = []
    for raw in (text or '').splitlines():
        line = raw.strip()
        if not line:
            continue
        for p in re.split(r'(?<=[。！？!?；;])', line):
            p = p.strip()
            if p:
                out.append(p)
    return out


def trim_around(sentence, word, limit=200):
    s = re.sub(r'\s+', ' ', sentence or '').strip()
    if len(s) <= limit:
        return s
    idx = s.lower().find((word or '').lower())
    if idx < 0:
        return s[:limit] + '…'
    start = max(0, idx - limit // 2)
    end = min(len(s), start + limit)
    start = max(0, end - limit)
    return ('…' if start > 0 else '') + s[start:end] + ('…' if end < len(s) else '')


def collect_occurrences(notes, paths, word, where=None, limit=2):
    """在指定笔记的 tag/body/title/filename 提取 word 原句（where 可限定位置）。"""
    if not word:
        return []
    def _run(matcher):
        occ = []
        for rel in paths:
            n = notes.get(rel)
            if not n:
                continue
            for tag in (n.get('tags') or []):
                if where in (None, 'tag') and matcher(tag, word):
                    occ.append({'path': rel, 'where': 'tag', 'sentence': trim_around(tag, word)})
            for u in units_of(n.get('body', '')):
                if where in (None, 'body') and matcher(u, word):
                    occ.append({'path': rel, 'where': 'body', 'sentence': trim_around(u, word)})
            for u in units_of(n.get('title', '')):
                if where in (None, 'title') and matcher(u, word):
                    occ.append({'path': rel, 'where': 'title', 'sentence': trim_around(u, word)})
            fn = n.get('filename', '')
            if where in (None, 'filename') and matcher(fn, word):
                occ.append({'path': rel, 'where': 'filename', 'sentence': trim_around(fn, word)})
        return occ
    occ = _run(match_iter)
    if not occ and not CN_RE.search(word):
        occ = _run(match_iter_sub)
    return occ[:limit]


def _add_ctx(c, cand, notes, paths, word, where=None, evidence=''):
    seen = set()
    if evidence:
        c['context'].append(trim_around(evidence, word, 240))
        seen.add(c['context'][-1])
    for o in collect_occurrences(notes, paths, word, where=where, limit=3):
        if o['sentence'] and o['sentence'] not in seen:
            c['context'].append(o['sentence'])
            seen.add(o['sentence'])
        if len(c['context']) >= 3:
            break


# ---------- 字典/台账参考数据 ----------

def load_rows(path):
    rows = []
    if not path.exists():
        return rows
    for line in path.read_text(encoding='utf-8').splitlines():
        if not line or line.startswith('#') or '\t' not in line:
            continue
        p = line.split('\t')
        rows.append({'wrong': p[0].strip(), 'suggest': p[1].strip() if len(p) > 1 else '',
                     'kind': p[2].strip() if len(p) > 2 else '',
                     'clue': p[3].strip() if len(p) > 3 else '',
                     'src': p[4].strip() if len(p) > 4 else '',
                     'exclude_prev': p[5].strip() if len(p) > 5 else ''})
    return rows


def load_refs():
    ledger = (read_json(LEDGER, {}) or {}).get('decisions', []) or []
    ledger_map = {}
    for d in ledger:
        if isinstance(d, dict) and d.get('old'):
            ledger_map[str(d['old'])] = d
    zh_rows = load_rows(LAYERS / 'homophone_puns.tsv')
    en_rows = load_rows(LAYERS / 'en_hints.tsv')
    amb = {}
    p = LAYERS / 'ambiguous_refs.tsv'
    if p.exists():
        for line in p.read_text(encoding='utf-8').splitlines():
            if not line or line.startswith('#') or '\t' not in line:
                continue
            k, v = line.split('\t', 1)
            if k.strip():
                amb[k.strip()] = v.strip()
    known = {}
    p = LAYERS / 'layer3_known_typos.tsv'
    if p.exists():
        for line in p.read_text(encoding='utf-8').splitlines():
            if not line or line.startswith('#') or '\t' not in line:
                continue
            k, v = line.split('\t', 1)
            known.setdefault(k.strip(), set()).add(v.strip())
    return ledger, ledger_map, zh_rows, en_rows, amb, known


def _hit_refs(c, word, refs):
    ledger, ledger_map, zh_rows, en_rows, amb, known = refs
    if not word:
        return c
    if word in ledger_map:
        d = ledger_map[word]
        c['ledger'] = {k: d.get(k) for k in ('new', 'persist', 'lang', 'kind', 'clue', 'src') if d.get(k) is not None}
    for r in zh_rows:
        if r['wrong'] == word:
            c['hint_table'] = {'table': 'zh', **{k: r[k] for k in ('suggest', 'kind', 'clue', 'src', 'exclude_prev')}}
            break
    if 'hint_table' not in c:
        for r in en_rows:
            if r['wrong'].lower() == word.lower():
                c['hint_table'] = {'table': 'en', **{k: r[k] for k in ('suggest', 'kind', 'clue', 'src')}}
                break
    if word in amb:
        c['ambiguous'] = amb[word]
    bl = known.get(word.lower()) or known.get(word)
    if bl:
        c['blacklist'] = sorted(bl)
    return c


# ---------- 构建审核包 ----------

def build_package(batch):
    notes = read_json(DATA / f'batch_{batch}_notes.json')
    if not notes:
        raise SystemExit(f'缺少批次快照 data/batch_{batch}_notes.json，请先跑 precheck_all.py')
    a = read_json(REPORTS / f'A_候选_{batch}.json', []) or []
    b = read_json(REPORTS / f'B_候选_{batch}.json', []) or []
    c_list = read_json(REPORTS / f'C_候选_{batch}.json', []) or []
    x = read_json(REPORTS / f'X_主动扫描_{batch}.json', {}) or {}
    x1 = x.get('X1', []) or []
    x2_all = x.get('X2', []) or []
    hints = (read_json(REPORTS / f'中文线索_{batch}.json', {}) or {}).get('hints', []) or []
    fa = read_json(REPORTS / f'事实锚点_{batch}.json', {}) or {}
    f_cands = fa.get('candidates') or []
    f_marks = fa.get('marks') or []
    # X2 与 F 段重复词（忽略大小写）统一并入 F 段展示，避免同一 token 两处出题/重复进总表
    f_keys = {str(c.get('token', '')).lower() for c in f_cands}
    x2 = [it for it in x2_all if str(it.get('token', '')).lower() not in f_keys]
    x2_merged = len(x2_all) - len(x2)
    refs = load_refs()

    sections = {'A': [], 'B': [], 'C': [], 'X1': [], 'X2': [], 'H': [], 'F': []}
    index_by_word = collections.defaultdict(list)

    def add(sec, cid, word):
        c['id'] = cid
        sections[sec].append(c)
        if word:
            index_by_word[word].append(cid)

    # A：正文对照/黑名单/版本不定简称
    for i, it in enumerate(a, 1):
        c = {'id': '', 'stage': 'A', 'channel': it.get('channel', ''), 'rel': it.get('rel', ''),
             'tag': it.get('tag', ''), 'current': it.get('current', ''), 'suggest': it.get('suggest', ''),
             'tf': it.get('tf'), 'wf': it.get('wf'), 'warning': bool(it.get('warning')),
             'cand_note': it.get('note', ''), 'context': []}
        _add_ctx(c, None, notes, [c['rel']], c['current'], evidence=it.get('evidence', ''))
        _hit_refs(c, c['current'], refs)
        add('A', f'A-{i:03d}', c['current'])

    # B：标签预筛
    for i, it in enumerate(b, 1):
        paths = it.get('paths') or []
        c = {'id': '', 'stage': 'BC', 'channel': it.get('channel', ''), 'tag': it.get('tag', ''),
             'token': it.get('token', ''), 'n': it.get('n'), 'titles': it.get('titles', ''),
             'paths': paths, 'context': []}
        toks = [t.strip() for t in str(c['token']).split(',') if t.strip()]
        for tk in toks[:2]:
            _add_ctx(c, None, notes, paths, tk)
        if not c['context']:
            _add_ctx(c, None, notes, paths, c['tag'])
        _hit_refs(c, toks[0] if toks else c['tag'], refs)
        if len(toks) > 1:
            hits = []
            for tk in toks[1:]:
                cc = {'context': []}
                _hit_refs(cc, tk, refs)
                if cc.get('ledger') or cc.get('blacklist') or cc.get('hint_table') or cc.get('ambiguous'):
                    hits.append({'token': tk, **{k: cc[k] for k in ('ledger', 'blacklist', 'hint_table', 'ambiguous') if k in cc}})
            if hits:
                c['other_token_refs'] = hits
        add('B', f'B-{i:03d}', toks[0] if toks else c['tag'])

    # C：字典对照
    for i, it in enumerate(c_list, 1):
        paths = it.get('paths') or []
        c = {'id': '', 'stage': 'BC', 'channel': 'C-字典对照', 'tag': it.get('tag', ''),
             'token': it.get('token', ''), 'n': it.get('n'), 'suggest': it.get('suggest', ''),
             'blacklist': it.get('blacklist', ''), 'paths': paths, 'context': []}
        _add_ctx(c, None, notes, paths, c['token'])
        if not c['context']:
            _add_ctx(c, None, notes, paths, c['tag'])
        _hit_refs(c, c['token'], refs)
        add('C', f'C-{i:03d}', c['token'])

    # X1：已知错词/版本不定简称
    for i, it in enumerate(x1, 1):
        c = {'id': '', 'stage': 'X', 'channel': it.get('channel', ''), 'rel': it.get('rel', ''),
             'where': it.get('where', ''), 'current': it.get('current', ''), 'suggest': it.get('suggest', ''),
             'wf': it.get('wf'), 'warning': bool(it.get('warning')), 'cand_note': it.get('note', ''),
             'context': []}
        _add_ctx(c, None, notes, [c['rel']], c['current'], evidence=it.get('evidence', ''))
        _hit_refs(c, c['current'], refs)
        add('X1', f'X1-{i:03d}', c['current'])

    # X2：字典外可疑专名
    for i, it in enumerate(x2, 1):
        c = {'id': '', 'stage': 'X', 'channel': 'X2-字典外可疑专名', 'where': it.get('where', ''),
             'token': it.get('token', ''), 'wf': it.get('wf'), 'n': it.get('n'),
             'rels': it.get('rels') or [], 'context': []}
        _add_ctx(c, None, notes, c['rels'], c['token'], where=c['where'] if c['where'] in WHERE_OK else None,
                 evidence=it.get('evidence', ''))
        _hit_refs(c, c['token'], refs)
        add('X2', f'X2-{i:03d}', c['token'])

    # H：中英线索预检（软线索）
    for i, it in enumerate(hints, 1):
        where = it.get('where')
        c = {'id': '', 'stage': 'hint', 'channel': it.get('channel', ''), 'level': it.get('level', ''),
             'rel': it.get('rel', ''), 'where': where, 'word': it.get('word', ''),
             'suggest': it.get('suggest', ''), 'note': it.get('note', ''), 'lang': it.get('lang', ''),
             'context': []}
        _add_ctx(c, None, notes, [c['rel']], c['word'], where=where if where in WHERE_OK else None,
                 evidence=it.get('evidence', ''))
        _hit_refs(c, c['word'], refs)
        add('H', f'H-{i:03d}', c['word'])

    # F：事实锚点（联网核验前置，2026-12-31；来自 fact_anchor_hint.py；同 token 跨篇聚合一条）
    for i, it in enumerate(f_cands, 1):
        by_rel = it.get('by_rel') or [{'rel': it.get('rel', ''), 'where': it.get('where') or {},
                                       'n': it.get('n'), 'ctx': it.get('ctx', '')}]
        ctxs = []
        for b in by_rel:
            txt = str(b.get('ctx', '') or '').strip()
            if len(by_rel) > 1:
                ctxs.append(f'`{b.get("rel", "")}`（{_wstat(b.get("where") or {})}）：{txt}')
            elif txt:
                ctxs.append(txt)
        c = {'id': '', 'stage': 'F', 'channel': '事实锚点·联网核验', 'token': it.get('token', ''),
             'kind': it.get('kind', ''), 'rel': it.get('rel', ''),
             'rels': [b.get('rel', '') for b in by_rel], 'where_counts': it.get('where') or {},
             'n': it.get('n'), 'context': ctxs}
        _hit_refs(c, c['token'], refs)
        add('F', f'F-{i:03d}', c['token'])

    notes_brief = [{'path': rel, 'title': n.get('title', ''), 'filename': n.get('filename', ''),
                    'tags': n.get('tags', [])} for rel, n in notes.items()]
    pkg = {
        'batch': batch,
        'sync_time': batch_sync_time(batch),
        'notes_count': len(notes),
        'counts': {k: len(v) for k, v in sections.items()},
        'notes_brief': notes_brief,
        'sections': sections,
        'fact_marks': f_marks,
        'x2_merged_to_f': x2_merged,
        'index_by_word': dict(index_by_word),
        'ledger_decisions': [{'old': d.get('old'), 'new': d.get('new'), 'persist': d.get('persist'),
                              'lang': d.get('lang'), 'kind': d.get('kind'), 'clue': d.get('clue')}
                             for d in refs[0] if isinstance(d, dict)],
        'howto': {
            'verdict_file': f'reports/判决_{batch}.json',
            'format': '{"batch": "<批次>", "verdicts": [{"id": "A-001", "level": "高|中|低|待确认", '
                      '"verdict": "改|不改|...", "note": "理由", "path": "可选", "type": "tag|body|title|filename", '
                      '"new": "可选覆盖", "changes": [{"path": "F 段多条改法可选", "type": "...", "old": "...", "new": "..."}]}], '
                      '"needs_ruling": [{"id": "A-002", "kind": "...", "official": "...", "note": "..."}]}',
            'level_rule': '高=确定错写必改（需给 type/new 如与候选建议不同）；中/低/待确认=不改进总表；'
                          '版本不定简称默认原版→待确认+needs_ruling',
            'apply_cmd': f'python -X utf8 finalize_batch.py --batch {batch} --decisions reports/判决_{batch}.json --apply',
            'omitted_candidates': '未在 verdicts 中出现的候选自动按「低」兜底进备查，保证候选无漏',
        },
    }
    return pkg


def render_md(pkg):
    c = pkg['counts']
    lines = [
        f'# 审核包（批次 {pkg["batch"]}，同步时间 {pkg["sync_time"]}）', '',
        f'> 增量笔记 {pkg["notes_count"]} 篇；候选：A {c["A"]} · B {c["B"]} · C {c["C"]} · X1 {c["X1"]} · X2 {c["X2"]} · 中英线索 {c["H"]} · 事实锚点F {c["F"]}。',
        '> 每个候选项带 id（A-/B-/C-/X1-/X2-/H-/F-）。AI 只需读本文件一次，按下方格式写 1 份判决 JSON 交 finalize_batch。',
        f'> 输出：`reports/判决_{pkg["batch"]}.json`（模板 `reports/判决模板_{pkg["batch"]}.json`）。'
        f'执行：`python -X utf8 finalize_batch.py --batch {pkg["batch"]} --decisions reports/判决_{pkg["batch"]}.json --apply`',
        '> level：高=确定错写必改（A/B/C 默认 type=tag，错写实际在正文/标题/文件名须显式给 type；需改其他位置/写法时给 path/new）；中=待确认改动建议/需裁定；低=默认不改（备查）；待确认=需用户裁定（版本不定简称等写 needs_ruling）。',
        '> 未逐条裁决的候选自动按「低」兜底进备查，不会漏。',
        '> 原有判例/提示表/黑名单/版本不定简称命中已附在各项下（`判例`/`提示表`/`黑名单`/`简称警示`）。',
        '> F 段（事实锚点·联网核验，2026-12-31 新增）：对可疑人名/产品名/模型名/工具名/缩写/型号用 WebSearch 核实官方写法；多源确证错写→level=高，用 `changes` 数组逐类给 path/type/old/new（可多条；F 的 type 必填）；疑似未确证→中/低/待确认；正常专名可省略（自动低）。人名规范化按 SKILL.md「人名规范化（2026-12-31）」：非全名确证唯一→改全名；英文名有广泛流传中文译名→全名（中文译名）；互联网昵称→昵称（全名-中文译名，无译名则 昵称（全名））。', '',
    ]
    if pkg.get('x2_merged_to_f'):
        lines.insert(-1, f'> X2 与 F 段重复词已合并：{pkg["x2_merged_to_f"]} 条（同一 token 只在 F 段出题，保留原大小写与跨篇上下文）。')
    names = [('A', 'A 阶段候选（正文对照/黑名单/简称警示）'),
             ('B', 'B 阶段候选（标签预筛）'),
             ('C', 'C 阶段候选（字典对照）'),
             ('X1', 'X1 已知错词/版本不定简称（正文/标题/文件名）'),
             ('X2', 'X2 字典外可疑专名（按位置+词聚合）'),
             ('H', '中英线索预检（软线索）'),
             ('F', 'F 事实锚点（联网核验，2026-12-31）')]
    for sec, title in names:
        items = pkg['sections'].get(sec) or []
        lines.append(f'## {title}（{len(items)}）')
        if not items:
            lines.append('（无）')
            lines.append('')
            continue
        for it in items:
            if sec == 'A':
                head = (f'- **{it["id"]}** `{it["current"]}` → `{it["suggest"] or "（无默认）"}` · {it["channel"]} · '
                        f'`{it["rel"]}` · wf={it["wf"]}' + (' · ⚠版本不定' if it.get('warning') else ''))
            elif sec == 'B':
                head = (f'- **{it["id"]}** 标签 `{it["tag"]}` · {it["channel"]} · token=`{it["token"]}` · n={it["n"]}')
            elif sec == 'C':
                head = (f'- **{it["id"]}** 标签 `{it["tag"]}` · token=`{it["token"]}` · 近似=`{it["suggest"] or "-"}`'
                        f' · 黑名单=`{it["blacklist"] or "-"}` · n={it["n"]}')
            elif sec == 'X1':
                head = (f'- **{it["id"]}** `{it["current"]}` → `{it["suggest"] or "（无默认）"}` · {it["where"]} · '
                        f'`{it["rel"]}` · {it["channel"]} · wf={it["wf"]}' + (' · ⚠版本不定' if it.get('warning') else ''))
            elif sec == 'X2':
                rels = '、'.join(it.get('rels', [])[:2]) + (f' 等{it["n"]}篇' if it.get('n', 0) > 2 else '')
                head = (f'- **{it["id"]}** `{it["token"]}` · {it["where"]} · wf={it["wf"]} · n={it["n"]} · {rels}')
            elif sec == 'F':
                nrel = len(it.get('rels') or [])
                tail = f' · {nrel}篇' if nrel > 1 else f' · `{it["rel"]}`'
                head = f'- **{it["id"]}** `{it["token"]}` · {it["kind"]} · {_wstat(it.get("where_counts") or {})}{tail}'
            else:
                head = (f'- **{it["id"]}** `{it["word"]}` · {it["level"]} · {it["channel"]} · {it["where"]} · '
                        f'`{it["rel"]}` → {it["suggest"][:60]} · {it["note"][:80]}')
            lines.append(head)
            refs = []
            if it.get('ledger'):
                lg = it['ledger']
                refs.append(f'判例(old={lg.get("new")}, persist={lg.get("persist")}, {lg.get("kind", "")}：{str(lg.get("clue", ""))[:60]})')
            if it.get('hint_table'):
                ht = it['hint_table']
                refs.append(f'提示表[{ht.get("table")}]({ht.get("kind", "")}：{str(ht.get("clue", ""))[:50]})')
            if it.get('blacklist'):
                refs.append(f'黑名单→{" / ".join(it["blacklist"])[:60]}')
            if it.get('ambiguous'):
                refs.append(f'简称警示({str(it["ambiguous"])[:70]})')
            if it.get('cand_note'):
                refs.append(f'备注({str(it["cand_note"])[:80]})')
            if refs:
                lines.append('  - ' + '；'.join(refs))
            for ctx in ((it.get('context') or [])[:10] if sec == 'F' else (it.get('context') or [])[:2]):
                lines.append(f'  - 原句：{ctx[:220]}')
        lines.append('')
    marks = pkg.get('fact_marks') or []
    if marks:
        lines += [f'## F 备注：转写自述行（{len(marks)} 条，笔记正文已自注，建议不改）', '']
        for m in marks:
            lines.append(f'- `{m.get("rel", "")}`：{str(m.get("line", ""))[:180]}')
        lines.append('')
    lines += ['## 既往裁定台账（decision_ledger）', '']
    for d in pkg.get('ledger_decisions') or []:
        lines.append(f'- `{d.get("old")}` → `{d.get("new")}` · persist={d.get("persist")} · {d.get("kind", "")} · {str(d.get("clue", ""))[:70]}')
    lines.append('')
    return '\n'.join(lines)


# ---------- 紧凑判决 → finalize 阶段输入 ----------

def _norm_level(v):
    s = str(v or '').strip()
    for lv in ('高', '中', '低', '待确认'):
        if lv in s:
            return lv
    return ''


def _is_edit(verdict):
    s = str(verdict or '').strip()
    return s not in ('不改', '误报', '保持', '跳过', '不改（误报）')


def expand_verdicts(data, batch=None):
    """把紧凑判决 JSON（含 verdicts 列表）展开为 finalize_batch 需要的 {'A','BC','X'} 结构。"""
    batch = batch or data.get('batch')
    if not batch:
        raise SystemExit('判决 JSON 缺少 batch')
    pkg = read_json(REPORTS / f'审核包_{batch}.json')
    if not pkg:
        raise SystemExit(f'缺少审核包 reports/审核包_{batch}.json，请先运行 prep_review.py --batch {batch}')
    verdicts = {}
    for v in (data.get('verdicts') or []):
        if isinstance(v, dict) and v.get('id'):
            verdicts[str(v['id'])] = v
    nr_by_id = {}
    for nr in (data.get('needs_ruling') or []):
        if isinstance(nr, dict) and nr.get('id'):
            nr_by_id[str(nr['id'])] = nr

    stages = {'A': {'changes': [], 'grading': [], 'needs_ruling': []},
              'BC': {'changes': [], 'reviewed': [], 'c_review': [], 'needs_ruling': []},
              'X': {'changes': [], 'grading': [], 'needs_ruling': []}}
    seen_changes = set()
    unknown = [i for i in verdicts if not any(i.startswith(p) for p in ('A-', 'B-', 'C-', 'X1-', 'X2-', 'H-', 'F-'))]

    def add_change(stage, ch):
        key = (ch['path'], ch['type'], ch['old'], ch['new'])
        if key in seen_changes:
            return
        seen_changes.add(key)
        stages[stage]['changes'].append(ch)

    def stage_of(sec):
        if sec == 'A':
            return 'A'
        if sec in ('B', 'C'):
            return 'BC'
        return 'X'

    def guess_type(sec, cand):
        if sec in ('A', 'B', 'C'):
            return 'tag'  # A/B/C 候选默认标签；实际错写在正文/标题/文件名时裁决须显式给 type
        if cand.get('where') in WHERE_OK:
            return cand['where']
        return None

    def add_nr(stage, cand, word, rel='', official='', note='', kind=''):
        nr = {'current': word, 'rel': rel, 'note': note, 'kind': kind, 'official': official}
        for k, v in (nr_by_id.get(cand['id']) or {}).items():
            if k != 'id' and v not in (None, ''):
                nr[k] = v
        stages[stage]['needs_ruling'].append(nr)

    def _handle_f(cand, v, level, verdict, note):
        """F 事实锚点：须显式给 type；改法可用 changes 数组逐类给，或用单条 path/type/new。"""
        word, rel = cand.get('token', ''), cand.get('rel', '')
        wc = cand.get('where_counts') or {}
        where_txt = '/'.join(f'{k}{wc[k]}' for k in ('body', 'title', 'filename', 'tag') if wc.get(k)) or 'fact'
        in_nr = cand['id'] in nr_by_id
        changes = []
        if level in ('高', '中') and _is_edit(verdict) and not in_nr:
            raw = v.get('changes')
            if isinstance(raw, list) and raw:
                for ch in raw:
                    if not isinstance(ch, dict):
                        continue
                    typ = str(ch.get('type', '') or '').strip()
                    new = str(ch.get('new', '') or '').strip()
                    old = str(ch.get('old', '') or '').strip() or word
                    path = str(ch.get('path', '') or '').strip() or rel
                    if not typ or not new or not path:
                        note = (note + '【F 有 changes 条目缺 path/type/new，已跳过】').strip()
                        continue
                    changes.append({'path': path, 'type': typ, 'old': old, 'new': new,
                                    'level': level, 'note': ch.get('note', note)})
            else:
                typ = str(v.get('type', '') or (v.get('change') or {}).get('type') or '').strip()
                new = str(v.get('new', '') or (v.get('change') or {}).get('new') or '').strip()
                old = str(v.get('old', '') or '').strip() or word
                path = str(v.get('path', '') or (v.get('change') or {}).get('path') or '').strip() or rel
                if typ and new and path:
                    changes.append({'path': path, 'type': typ, 'old': old, 'new': new,
                                    'level': level, 'note': note})
        if in_nr and level == '高':
            level = '待确认'
        if level == '高' and _is_edit(verdict) and not in_nr and not changes:
            level = '待确认'
            note = (note + '【F 高置信但缺可用改法（type/new），未落盘】').strip()
        for ch in changes:
            add_change('X', ch)
        if in_nr:
            nr = nr_by_id[cand['id']]
            add_nr('X', cand, word, rel=rel, official=nr.get('official', ''),
                   note=nr.get('note', note), kind=nr.get('kind', ''))
        stages['X']['grading'].append({'where': where_txt, 'current': word, 'suggest': '',
                                       'rel': rel, 'level': level, 'verdict': verdict,
                                       'note': note, 'channel': cand.get('channel', '')})

    def handle(sec, cand):
        cid = cand['id']
        v = verdicts.get(cid) or {}
        level = _norm_level(v.get('level'))
        verdict = v.get('verdict', '')
        note = v.get('note', '')
        explicit = bool(v)
        if not explicit:
            level = '低'
            verdict = '未逐条裁决'
            note = '未在判决文件中出现，按低置信备查兜底'
        elif not level:
            raise SystemExit(f'{cid} 判了 verdict 但缺 level（高/中/低/待确认）')
        if cid in nr_by_id and level == '待确认':
            pass
        if sec == 'F':
            _handle_f(cand, v, level, verdict, note)
            return

        if sec == 'A':
            word, rel = cand.get('current', ''), cand.get('rel', '')
        elif sec == 'B':
            word, rel = cand.get('tag', ''), (cand.get('paths') or [''])[0]
        elif sec == 'C':
            word, rel = cand.get('tag', ''), (cand.get('paths') or [''])[0]
        elif sec == 'X1':
            word, rel = cand.get('current', ''), cand.get('rel', '')
        elif sec == 'X2':
            word, rel = cand.get('token', ''), (cand.get('rels') or [''])[0]
        else:  # H
            word, rel = cand.get('word', ''), cand.get('rel', '')

        want_edit = (level in ('高', '中') and _is_edit(verdict)) and not (cid in nr_by_id)
        if level == '高' and verdict and not _is_edit(verdict):
            want_edit = False
        change = None
        if level == '高' and _is_edit(verdict) and not (cid in nr_by_id):
            old = v.get('old') or word
            new = v.get('new') or (v.get('change') or {}).get('new') or cand.get('suggest', '')
            if sec in ('B', 'C'):
                new = v.get('new') or cand.get('suggest') or ''
            path = v.get('path') or (v.get('change') or {}).get('path') or rel
            typ = v.get('type') or (v.get('change') or {}).get('type') or guess_type(sec, cand)
            if not new:
                # 高置信但无可用新值：降为待确认，避免误落盘
                level, note = '待确认', (note + '【无可用新值，未落盘】').strip()
            elif not path or not typ:
                raise SystemExit(f'{cid} 判高置信但缺 path/type（A/B/C 默认 tag 也需能推断位置）；请补 path/type 或改 level')
            else:
                change = {'path': path, 'type': typ, 'old': old, 'new': new, 'level': '高', 'note': note}
        elif level == '中' and _is_edit(verdict):
            old = v.get('old') or word
            new = v.get('new') or (v.get('change') or {}).get('new') or cand.get('suggest', '')
            path = v.get('path') or (v.get('change') or {}).get('path') or rel
            typ = v.get('type') or (v.get('change') or {}).get('type') or guess_type(sec, cand)
            if new and path and typ:
                change = {'path': path, 'type': typ, 'old': old, 'new': new}

        if change:
            change['level'] = level
            add_change(stage_of(sec), change)
        if cid in nr_by_id:
            nr = nr_by_id[cid]
            add_nr(stage_of(sec), cand, word,
                   rel=rel, official=nr.get('official', ''),
                   note=nr.get('note', note), kind=nr.get('kind', ''))
            if level == '高':
                level = '待确认'

        row_note = note
        if sec == 'A':
            stages['A']['grading'].append({'rel': cand.get('rel', ''), 'current': word, 'suggest': cand.get('suggest', ''),
                                           'channel': cand.get('channel', ''), 'level': level, 'verdict': verdict,
                                           'note': row_note})
        elif sec == 'B':
            stages['BC']['reviewed'].append({'tag': cand.get('tag', ''), 'channel': cand.get('channel', ''),
                                             'token': cand.get('token', ''), 'paths': cand.get('paths') or [],
                                             'level': level, 'verdict': verdict, 'note': row_note})
        elif sec == 'C':
            stages['BC']['c_review'].append({'tag': cand.get('tag', ''), 'token': cand.get('token', ''),
                                             'suggest': cand.get('suggest', ''), 'blacklist': cand.get('blacklist', ''),
                                             'level': level, 'verdict': verdict, 'note': row_note})
        elif sec in ('X1', 'X2'):
            stages['X']['grading'].append({'where': cand.get('where', ''), 'current': word,
                                           'suggest': cand.get('suggest', '') if sec == 'X1' else '',
                                           'rel': rel, 'level': level, 'verdict': verdict, 'note': row_note})
        else:
            stages['X']['grading'].append({'where': cand.get('where', ''), 'current': word,
                                           'suggest': cand.get('suggest', ''), 'rel': cand.get('rel', ''),
                                           'level': level, 'verdict': verdict, 'note': row_note,
                                           'channel': cand.get('channel', '')})

    secmap = [('A', 'A'), ('B', 'B'), ('C', 'C'), ('X1', 'X1'), ('X2', 'X2'), ('H', 'H'), ('F', 'F')]
    for sec, key in secmap:
        for cand in (pkg['sections'].get(sec) or []):
            handle(sec, cand)
    if unknown:
        print(f'[WARN] 判决中有未识别的候选 id（已忽略）：{unknown}', file=sys.stderr)
    return {'batch': batch, '_expanded_from_verdicts': True, 'unknown_ids': unknown, **stages}


def main():
    ap = argparse.ArgumentParser(description='C1 审核包：汇总 A/B/C/X 候选+上下文+判例，并生成判决模板')
    ap.add_argument('--batch', required=True, help='批次号')
    ap.add_argument('--no-md', action='store_true', help='不写 md 审核包')
    args = ap.parse_args()
    pkg = build_package(args.batch)
    REPORTS.mkdir(parents=True, exist_ok=True)
    jp = REPORTS / f'审核包_{args.batch}.json'
    jp.write_text(json.dumps(pkg, ensure_ascii=False, indent=1), encoding='utf-8')
    mp = REPORTS / f'审核包_{args.batch}.md'
    if not args.no_md:
        mp.write_text(render_md(pkg), encoding='utf-8')
    tpl = {'batch': args.batch,
           'note': '按 reports/审核包_<批次>.md 裁决后填写本模板并另存为 reports/判决_<批次>.json；'
                   'level=高 需给出改法（默认取候选 suggest；type/path 默认取候选，A/B/C 默认 tag 请按实际位置确认）；'
                   'F 段（事实锚点·联网核验）须显式给 type，多处改法用 changes 数组 [{path,type,old,new}]；'
                   '待确认项可另写 needs_ruling；未列出的候选自动按低兜底。',
           'verdicts': [], 'needs_ruling': []}
    tp = REPORTS / f'判决模板_{args.batch}.json'
    tp.write_text(json.dumps(tpl, ensure_ascii=False, indent=2), encoding='utf-8')
    c = pkg['counts']
    print(f'审核包已生成：批次 {args.batch} · 笔记 {pkg["notes_count"]} 篇 · 候选 A{c["A"]}/B{c["B"]}/C{c["C"]}/X1{c["X1"]}/X2{c["X2"]}/线索{c["H"]}/F{c["F"]}')
    print(f'  {jp}')
    print(f'  {mp}')
    print(f'  {tp}')


if __name__ == '__main__':
    main()
