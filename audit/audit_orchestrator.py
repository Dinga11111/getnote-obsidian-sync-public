"""getnote-1 增量笔记错写检查编排器（A→B→C）。

从 .getnote_sync/incremental_manifest.json 读取本次同步的增量笔记，
分阶段做错写检查。所有检查只出候选，不直接改笔记；改动必须先写入
approved/<阶段>_approved.json，再由 apply_approved.py 执行。

子命令：
  init        从 manifest 构建本批基础数据，生成批次号
  check-a     方案A：正文对照 + 已知错写黑名单 + 版本不定简称警示 → A_候选
  check-b     方案B：预筛（英文罕见token/中文同音/领域低频/专名）→ B_候选（供AI语义审核）
  check-c     方案C：三层字典对照扫描 → C_候选
  check-x     方案X：主动扫描正文/标题/文件名三处（已知错词 + 字典外可疑专名）→ X_主动扫描
  update-dict 从已执行的 approved 清单同步方案C字典（白名单+黑名单）并重建

用法：
  python -X utf8 audit_orchestrator.py <子命令> [--batch YYYYMMDD_HHMMSS]
"""
import argparse
import collections
import datetime
import difflib
import json
import pathlib
import re
import shutil
import sys

import yaml

HERE = pathlib.Path(__file__).parent
sys.path.insert(0, str(HERE.parent / 'scripts'))
import local_config as lc  # noqa: E402

CFG = lc.skill_json()
VAULT = pathlib.Path(CFG['vault'])
SYNC_DIR = VAULT / '.getnote_sync'
MANIFEST = SYNC_DIR / 'incremental_manifest.json'
DATA = HERE / 'data'
REPORTS = HERE / 'reports'
APPROVED = HERE / 'approved'
SPELL = HERE / 'spellcheck'
LAYERS = SPELL / 'layers'

TOKEN_RE = re.compile(r'[A-Za-z][A-Za-z0-9]*')
CN_RE = re.compile(r'[\u4e00-\u9fff]')
_ZH_GENERAL = None
_STATIC_LAYERS = None
_KNOWN = None
_AMBIGUOUS = None


def load_static_layers():
    """check-c / check-x 共用：三层字典静态词表进程内只读一次（B1 合并预检提速）。"""
    global _STATIC_LAYERS
    if _STATIC_LAYERS is None:
        general = {ln.strip() for ln in (LAYERS / 'layer1_general.txt').read_text(encoding='utf-8').splitlines() if ln.strip()}
        common = {ln.strip() for ln in (LAYERS / 'layer2_common.txt').read_text(encoding='utf-8').splitlines() if ln.strip() and not ln.startswith('#')}
        vault = {ln.strip() for ln in (LAYERS / 'layer2_vault.txt').read_text(encoding='utf-8').splitlines() if ln.strip() and not ln.startswith('#')}
        manual = {ln.strip() for ln in (LAYERS / 'domain_manual.txt').read_text(encoding='utf-8').splitlines() if ln.strip() and not ln.startswith('#')}
        _STATIC_LAYERS = (general, common | vault | manual)
    return _STATIC_LAYERS


_GENERAL_BY_LEN = None


def close_general(tk, n=1, cutoff=0.8):
    """与 difflib.get_close_matches(tk, general, ...) 等价：按长度 2/3~3/2 倍预筛
    （SequenceMatcher.real_quick_ratio 上界低于 cutoff 的串本就不会入选），避免每次遍历 12 万词。"""
    global _GENERAL_BY_LEN
    if _GENERAL_BY_LEN is None:
        d = collections.defaultdict(list)
        for w in load_static_layers()[0]:
            d[len(w)].append(w)
        _GENERAL_BY_LEN = d
    la = len(tk)
    lo, hi = max(1, int(la / 1.5) - 1), int(la * 1.5) + 1
    cands = [w for L in range(lo, hi + 1) for w in _GENERAL_BY_LEN.get(L, ())]
    return difflib.get_close_matches(tk, cands, n=n, cutoff=cutoff)


def load_general_zh():
    """方案 A：加载中文通用词表 layer1_general_zh.txt（jieba 词频构建，297,387 词）。"""
    global _ZH_GENERAL
    if _ZH_GENERAL is None:
        p = LAYERS / 'layer1_general_zh.txt'
        _ZH_GENERAL = ({ln.strip() for ln in p.read_text(encoding='utf-8').splitlines() if ln.strip()}
                       if p.exists() else set())
    return _ZH_GENERAL


def zh_words(text):
    """方案 B：jieba 分词，返回长度>=2 的纯中文词，供中文通用词表排除合法词。"""
    import jieba
    pure_cn = re.compile(r'^[\u4e00-\u9fff]{2,}$')
    return [w for w in jieba.cut(text or '') if pure_cn.match(w)]

for d in (REPORTS, APPROVED, DATA):
    d.mkdir(parents=True, exist_ok=True)


def parse_note(path):
    text = path.read_text(encoding='utf-8')
    tags, title, body = [], '', text
    if text.startswith('---'):
        parts = text.split('---', 2)
        if len(parts) >= 3:
            fm_raw, body = parts[1], parts[2]
            try:
                fm = yaml.safe_load(fm_raw)
                if isinstance(fm, dict):
                    title = str(fm.get('title', ''))
                    t = fm.get('tags', [])
                    if isinstance(t, str):
                        tags = [x.strip() for x in t.split(',') if x.strip()]
                    elif isinstance(t, list):
                        tags = [str(x).strip() for x in t if str(x).strip()]
            except Exception:
                pass
            for m in re.finditer(r'^tags:\s*\[(.*?)\]', fm_raw, re.M | re.S):
                for x in m.group(1).split(','):
                    x = x.strip().strip('"\'')
                    if x and x not in tags:
                        tags.append(x)
            if not title:
                m = re.search(r'^title:\s*(.+)$', fm_raw, re.M)
                if m:
                    title = m.group(1).strip().strip('"\'')
    return tags, body, title


def load_manifest(rel_filter=None):
    if not MANIFEST.exists():
        raise SystemExit(f'未找到增量清单: {MANIFEST}\n请先运行 sync_incremental.py 生成清单。')
    m = json.load(open(MANIFEST, encoding='utf-8'))
    notes = m.get('notes', [])
    if rel_filter:
        notes = [n for n in notes if rel_filter in n]
    return m, notes


def build_batch(notes):
    return datetime.datetime.now().strftime('%Y%m%d_%H%M%S')


def collect_notes(rel_paths):
    """读取增量笔记 → {rel: {title, body, tags, filename}}"""
    out = {}
    for rel in rel_paths:
        p = VAULT / rel
        if not p.exists():
            continue
        tags, body, title = parse_note(p)
        out[rel] = {'title': title, 'body': body, 'tags': tags,
                    'filename': pathlib.Path(rel).name}
    return out


def write_report(name, lines):
    (REPORTS / name).write_text('\n'.join(lines), encoding='utf-8')


def cmd_init(args):
    m, rels = load_manifest(args.rel_filter)
    batch = args.batch or build_batch(rels)
    notes = collect_notes(rels)
    tag_notes = collections.defaultdict(list)
    for rel, d in notes.items():
        for t in set(d['tags']):
            tag_notes[t].append(rel)
    counts = {t: len(ps) for t, ps in tag_notes.items()}
    (DATA / f'batch_{batch}_tags.json').write_text(json.dumps(counts, ensure_ascii=False, indent=2), encoding='utf-8')
    (DATA / f'batch_{batch}_tag_notes.json').write_text(json.dumps(tag_notes, ensure_ascii=False, indent=2), encoding='utf-8')
    (DATA / f'batch_{batch}_notes.json').write_text(json.dumps(notes, ensure_ascii=False, indent=2), encoding='utf-8')
    print(f'批次 {batch}: 增量笔记 {len(rels)} 篇（有效 {len(notes)} 篇），标签 {len(counts)} 个')
    print(f'清单生成时间: {m.get("generated_at")}')
    print('数据已写入 audit/data/batch_' + batch + '_*.json')


def load_batch(batch):
    tags = json.load(open(DATA / f'batch_{batch}_tags.json', encoding='utf-8'))
    tag_notes = json.load(open(DATA / f'batch_{batch}_tag_notes.json', encoding='utf-8'))
    notes = json.load(open(DATA / f'batch_{batch}_notes.json', encoding='utf-8'))
    return tags, tag_notes, notes


def latest_batch():
    files = sorted(DATA.glob('batch_*_tags.json'))
    if not files:
        raise SystemExit('尚无批次数据，请先运行 init。')
    return files[-1].name[len('batch_'):-len('_tags.json')]


def edit_distance(a, b, max_d=2):
    if abs(len(a) - len(b)) > max_d:
        return max_d + 1
    la, lb = len(a), len(b)
    prev2, prev = None, list(range(lb + 1))
    for i in range(1, la + 1):
        cur = [i] + [0] * lb
        for j in range(1, lb + 1):
            cost = 0 if a[i - 1] == b[j - 1] else 1
            cur[j] = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + cost)
            if i > 1 and j > 1 and a[i - 1] == b[j - 2] and a[i - 2] == b[j - 1]:
                cur[j] = min(cur[j], prev2[j - 2] + 1)
        prev2, prev = prev, cur
    return prev[lb]


def load_blacklist():
    global _KNOWN
    if _KNOWN is not None:
        return _KNOWN
    known = {}
    for line in (LAYERS / 'layer3_known_typos.tsv').read_text(encoding='utf-8').splitlines():
        if not line or line.startswith('#') or '\t' not in line:
            continue
        k, v = line.split('\t', 1)
        known.setdefault(k, set()).add(v)
    _KNOWN = known
    return known


def load_ambiguous():
    """版本不定简称：A2 命中只警示，绝不提供默认替换值。"""
    global _AMBIGUOUS
    if _AMBIGUOUS is not None:
        return _AMBIGUOUS
    path = LAYERS / 'ambiguous_refs.tsv'
    if not path.exists():
        return {}
    out = {}
    for line in path.read_text(encoding='utf-8').splitlines():
        if not line or line.startswith('#'):
            continue
        parts = line.split('\t', 1)
        key = parts[0].strip()
        if key:
            out[key] = parts[1].strip() if len(parts) > 1 else ''
    _AMBIGUOUS = out
    return out


def cmd_check_a(args):
    batch = args.batch or latest_batch()
    tags, tag_notes, notes = load_batch(batch)
    known = load_blacklist()
    ambiguous = load_ambiguous()
    cands = []

    # A1: 正文对照——标签 token 与正文近形高频词
    for rel, d in notes.items():
        body_tokens = collections.Counter(x.lower() for x in TOKEN_RE.findall(d['body']))
        for tag in d['tags']:
            for raw in TOKEN_RE.findall(tag):
                t = raw.lower()
                if len(t) < 3:
                    continue
                tf = body_tokens.get(t, 0)
                for w, wf in body_tokens.items():
                    if w == t or len(w) < 3 or wf < 2:
                        continue
                    if edit_distance(t, w, 2) > 2:
                        continue
                    if wf < max(2, (tf + 1) * 2):
                        continue
                    sent = next((ln.strip()[:160] for ln in d['body'].splitlines() if raw in ln or w in ln), '')
                    cands.append({'rel': rel, 'tag': tag, 'channel': 'A1-正文对照',
                                  'current': raw, 'suggest': w, 'tf': tf, 'wf': wf,
                                  'evidence': sent})
    # A2: 已知错写黑名单精确匹配（大小写敏感）
    # 版本不定简称单独分级：只输出警示，不给默认替换值，避免把「当前最新版」当成唯一正确版本。
    for rel, d in notes.items():
        blob = d['body'] + '\n' + ' '.join(d['tags']) + '\n' + d['title']
        for old, note in ambiguous.items():
            if old in blob:
                sent = next((ln.strip()[:160] for ln in blob.splitlines() if old in ln), '')
                cands.append({'rel': rel, 'tag': old, 'channel': 'A2-版本不定简称（警示）',
                              'current': old, 'suggest': '', 'warning': True,
                              'note': note, 'tf': 0, 'wf': blob.count(old), 'evidence': sent})
        for old, news in known.items():
            if old.startswith('TOKEN:'):
                continue
            if old in ambiguous:
                continue
            if old in blob:
                sent = next((ln.strip()[:160] for ln in blob.splitlines() if old in ln), '')
                cands.append({'rel': rel, 'tag': old, 'channel': 'A2-已知错写黑名单',
                              'current': old, 'suggest': ' / '.join(sorted(news)),
                              'tf': 0, 'wf': blob.count(old), 'evidence': sent})

    # 去重
    seen, uniq = set(), []
    for c in cands:
        k = (c['rel'], c['current'], c['suggest'])
        if k not in seen:
            seen.add(k)
            uniq.append(c)
    uniq.sort(key=lambda x: (x['channel'], -x['wf'], x['rel']))

    lines = [f'# 方案 A 检查候选（批次 {batch}）', '',
             f'> 增量笔记 {len(notes)} 篇。只列候选，未改动任何笔记。',
             '> 字段：channel=来源；current=当前写法；suggest=建议；wf=正文/全文命中次数。',
             '> A2-版本不定简称（警示）：只提醒人工核对原文是否写明版本，**不提供默认替换值**；原文未写版本时保持版本中立。', '']
    lines.append('| # | 笔记 | channel | 当前 | 建议 | 命中 | 原文/上下文 |')
    lines.append('|---:|---|---|---|---|---:|---|')
    for i, c in enumerate(uniq, 1):
        suggested = '⚠ 版本未明，人工确认' if c.get('warning') else c['suggest']
        lines.append(f'| {i} | `{c["rel"]}` | {c["channel"]} | `{c["current"]}` | {suggested} | {c["wf"]} | {c["evidence"][:120]} |')
    write_report(f'A_候选_{batch}.md', lines)
    (REPORTS / f'A_候选_{batch}.json').write_text(json.dumps(uniq, ensure_ascii=False, indent=2), encoding='utf-8')
    print(f'方案A候选 {len(uniq)} 条 → reports/A_候选_{batch}.md')
    print('请逐条语义核查（尤其 A1 多为编辑距离巧合误报），确认后把改动写入 approved/A_approved.json，再运行 apply_approved.py approved/A_approved.json --apply。')


def cmd_check_b(args):
    batch = args.batch or latest_batch()
    tags, tag_notes, notes = load_batch(batch)
    toks = collections.Counter()
    tag_tokens = {}
    for t in tags:
        ws = [w.lower() for w in TOKEN_RE.findall(t)]
        tag_tokens[t] = ws
        for w in ws:
            toks[w] += 1
    rare = {w for w, n in toks.items() if n == 1 and len(w) >= 3}
    cands = []
    for t, ws in tag_tokens.items():
        hit = [w for w in ws if w in rare]
        if hit:
            ps = tag_notes[t]
            titles = ' | '.join(notes[p]['title'][:40] for p in ps[:2] if p in notes)
            cands.append({'tag': t, 'n': tags[t], 'channel': 'B1-英文罕见token',
                          'token': ','.join(hit), 'titles': titles, 'paths': ps[:3]})
    # 领域低频新词（方案A/B：jieba 分词 + layer1_general_zh.txt 中文通用词排除）
    # 旧版裸 2-gram 切分中文会炸出「大模/散模/作流/腾芯」等跨词边界碎片误报；
    # 改用 jieba 按词切分，凡在中文通用词表内的合法词一律排除，只留词表外词作低频线索。
    domain_kw = ['AI', '人工智能', '机器人', '智驾', '智能驾驶', '大模型', 'agent', '具身',
                 '自动驾驶', '模型', '芯片', '算力', '算法', '神经网络']
    general_zh = load_general_zh()
    for t, n in tags.items():
        if not any(k in t.lower() for k in domain_kw) or not CN_RE.search(t):
            continue
        oov = [w for w in zh_words(t) if w not in general_zh]
        if not oov:
            continue
        cands.append({'tag': t, 'n': n, 'channel': 'B2-领域低频新词(中文词表排除后)',
                      'token': ','.join(oov[:4]),
                      'titles': ' | '.join(notes[p]['title'][:40] for p in tag_notes[t][:2] if p in notes),
                      'paths': tag_notes[t][:3]})
    cands.sort(key=lambda x: (-x['n'], x['tag']))
    lines = [f'# 方案 B 预筛候选（批次 {batch}）', '',
             '> 只做规则预筛。请按 `方案B标签语义审核_操作手册` 逐条看「标签+标题+正文原句+行业」做语义审核，',
             '> 可疑专名必须联网核查官方写法。确认后把改动写入 approved/BC_approved.json。',
             f'> 中文通道（B2，方案A/B）：jieba 按词切分 + `layer1_general_zh.txt`（{len(general_zh)} 词）排除合法词，只留词表外词作线索；命中仅作高亮，需 AI 语义定向。', '']
    lines.append('| # | 标签 | 篇数 | channel | token | 标题 |')
    lines.append('|---:|---|---:|---|---|---|')
    for i, c in enumerate(cands, 1):
        lines.append(f'| {i} | `{c["tag"]}` | {c["n"]} | {c["channel"]} | {c["token"]} | {c["titles"][:80]} |')
    write_report(f'B_候选_{batch}.md', lines)
    (REPORTS / f'B_候选_{batch}.json').write_text(json.dumps(cands, ensure_ascii=False, indent=2), encoding='utf-8')
    print(f'方案B预筛候选 {len(cands)} 条 → reports/B_候选_{batch}.md')
    print('方案B语义审核由执行本技能的 AI 逐条完成（含联网核查），非纯脚本可自动化。')


def cmd_check_c(args):
    batch = args.batch or latest_batch()
    tags, tag_notes, notes = load_batch(batch)
    general, domain = load_static_layers()
    known = load_blacklist()
    ignore = set(CFG.get('ignore_tokens', []))
    min_len = CFG.get('min_token_len', 3)
    cands = []
    for t, n in tags.items():
        for raw in TOKEN_RE.findall(t):
            tk = raw.lower()
            if len(tk) < min_len or tk in ignore:
                continue
            if tk in general or tk in domain:
                continue
            close = close_general(tk, n=1, cutoff=0.8)
            suggest = close[0] if close else ''
            # 黑名单兜底
            bl = ' / '.join(sorted(known[tk])) if tk in known else ''
            cands.append({'tag': t, 'n': n, 'token': tk,
                          'suggest': suggest, 'blacklist': bl,
                          'paths': tag_notes[t][:3]})
    cands.sort(key=lambda x: (-x['n'], x['token']))
    lines = [f'# 方案 C 对照检查候选（批次 {batch}）', '',
             '> 三层字典：token 不在通用层/领域层即为候选；近似词仅作参考，专名多为误报，需人工判断。', '']
    lines.append('| # | 标签 | 篇数 | token | 字典近似 | 黑名单映射 |')
    lines.append('|---:|---|---:|---|---|---|')
    for i, c in enumerate(cands, 1):
        lines.append(f'| {i} | `{c["tag"]}` | {c["n"]} | `{c["token"]}` | {c["suggest"]} | {c["blacklist"]} |')
    write_report(f'C_候选_{batch}.md', lines)
    (REPORTS / f'C_候选_{batch}.json').write_text(json.dumps(cands, ensure_ascii=False, indent=2), encoding='utf-8')
    print(f'方案C候选 {len(cands)} 条 → reports/C_候选_{batch}.md')
    print('方案C用于对照 B 的语义结论：字典已确认的正确专名不要改；确定错写的旧词写入 approved 后由 update-dict 同步字典。')


def cmd_check_x(args):
    """主动扫描正文/标题/文件名三处：已知错词精确命中 + 字典外可疑专名。

    增量笔记最多约 30 篇，量小，故不依赖标签先暴露，直接逐篇扫三处。
    """
    batch = args.batch or latest_batch()
    tags, tag_notes, notes = load_batch(batch)
    known = load_blacklist()
    ambiguous = load_ambiguous()
    general, domain = load_static_layers()
    ignore = set(CFG.get('ignore_tokens', []))
    min_len = CFG.get('min_token_len', 3)
    where_zh = {'body': '正文', 'title': '标题', 'filename': '文件名'}
    fields = ('body', 'title', 'filename')

    d1, d2 = [], []
    for rel, d in notes.items():
        for field in fields:
            text = d.get(field, '')
            if not text:
                continue
            sent0 = next((ln.strip()[:160] for ln in text.splitlines() if ln.strip()), '')
            # X1: 已知错词黑名单 + 版本不定简称（按位置精确命中）
            for old, note in ambiguous.items():
                if old in text:
                    sent = next((ln.strip()[:160] for ln in text.splitlines() if old in ln), sent0)
                    d1.append({'rel': rel, 'where': field, 'channel': 'X1-版本不定简称（警示）',
                               'current': old, 'suggest': '', 'warning': True,
                               'note': note, 'wf': text.count(old), 'evidence': sent})
            for old, news in known.items():
                if old.startswith('TOKEN:') or old in ambiguous:
                    continue
                if old in text:
                    sent = next((ln.strip()[:160] for ln in text.splitlines() if old in ln), sent0)
                    d1.append({'rel': rel, 'where': field, 'channel': 'X1-已知错词',
                               'current': old, 'suggest': ' / '.join(sorted(news)),
                               'wf': text.count(old), 'evidence': sent})
            # X2: 三层字典外可疑专名（逐篇按 token 去重）
            uniq_tokens = collections.Counter()
            for w in TOKEN_RE.findall(text):
                tk = w.lower()
                if len(tk) < min_len or tk in ignore or tk in general or tk in domain:
                    continue
                uniq_tokens[tk] += 1
            for tk, cnt in uniq_tokens.items():
                sent = next((ln.strip()[:160] for ln in text.splitlines() if tk in ln.lower()), sent0)
                d2.append({'rel': rel, 'where': field, 'token': tk, 'wf': cnt, 'evidence': sent})

    d1.sort(key=lambda x: (x['where'], x['channel'], x['current'], x['rel']))
    # X2 按「位置+词」聚合，控制清单规模，便于逐条判断
    agg = collections.defaultdict(lambda: {'wf': 0, 'rels': [], 'evidence': ''})
    for c in d2:
        a = agg[(c['where'], c['token'])]
        a['wf'] += c['wf']
        if c['rel'] not in a['rels']:
            a['rels'].append(c['rel'])
        if not a['evidence']:
            a['evidence'] = c['evidence']
    d2_rows = [{'where': w, 'token': tk, 'wf': a['wf'], 'n': len(a['rels']),
                'rels': a['rels'], 'evidence': a['evidence']}
               for (w, tk), a in sorted(agg.items(), key=lambda kv: (kv[0][0], -kv[1]['wf'], kv[0][1]))]

    pure_cn = re.compile(r'[\u4e00-\u9fff]')
    zh_bl_n = sum(1 for old in known if not old.startswith('TOKEN:') and old not in ambiguous and pure_cn.search(old))
    zh_hit_n = sum(1 for c in d1 if c['channel'] == 'X1-已知错词' and pure_cn.search(c['current']))
    lines = [f'# 方案 X 主动扫描候选（批次 {batch}）', '',
             f'> 增量笔记 {len(notes)} 篇。主动扫描每篇的**正文 / 标题 / 文件名**三处，不依赖标签。只列候选，未改动任何笔记。',
             '> X1=已知错词黑名单精确命中与版本不定简称警示；X2=三层字典外的可疑专名（新错写/不规范译名入口，需人工逐条判断）。',
             f'> 中文黑名单（方案G）：X1 载入含中文已知错词 {zh_bl_n} 条（不经英文 token 过滤，正文/标题/文件名子串精确匹配），本批命中 {zh_hit_n} 条；标签侧由 A2 覆盖。',
             '> 分级规则（2026-12-27 用户要求，必做）：X 阶段所有疑似错误按**确定性**分 🔴高 / 🟡中 / ⚪低 三档，'
             '口径与 A/B/C 不同（X 按「确定性」判档：高=确证错写必改、中=疑似/版本不定待裁定、低=正确专名/子串误报/默认原版不改）；'
             '**三档全部逐条列出**，不隐藏高等级（与 A 报告隐藏高等级不同）。',
             '> 确认后把改动写入 approved 清单（type 填 body/title/filename），再运行 apply_approved.py --apply；铁律同 A/B/C。', '',
             '## X1 已知错词 / 版本不定简称', '',
             '| # | 笔记 | 位置 | 当前 | 建议 | 命中 | 原文/上下文 |',
             '|---:|---|---|---|---|---:|---|']
    for i, c in enumerate(d1, 1):
        suggested = '⚠ 版本未明，人工确认' if c.get('warning') else c['suggest']
        lines.append(f'| {i} | `{c["rel"]}` | {where_zh[c["where"]]} | `{c["current"]}` | {suggested} | {c["wf"]} | {c["evidence"][:120]} |')
    lines += ['', '## X2 字典外可疑专名（按「位置+词」聚合）', '',
              '| # | 位置 | 词 | 命中 | 篇数 | 涉及笔记 | 上下文原句 |',
              '|---:|---|---|---:|---:|---|---|']
    for i, r in enumerate(d2_rows, 1):
        rels = '、'.join('`%s`' % x for x in r['rels'][:3]) + (' 等%d篇' % r['n'] if r['n'] > 3 else '')
        lines.append(f'| {i} | {where_zh[r["where"]]} | `{r["token"]}` | {r["wf"]} | {r["n"]} | {rels} | {r["evidence"][:100]} |')
    lines += ['', '> ⚠ 上表为脚本初筛候选（未含语义分级）。**分级版见 `reports/X_分级报告_<批次>.md`**：'
                  '由 AI 逐条语义核查，按确定性分高/中/低三档并**全部列出**，作为执行依据。']
    write_report(f'X_主动扫描_{batch}.md', lines)
    (REPORTS / f'X_主动扫描_{batch}.json').write_text(
        json.dumps({'X1': d1, 'X2': d2_rows}, ensure_ascii=False, indent=2), encoding='utf-8')
    print(f'方案X主动扫描：X1 {len(d1)} 条、X2 {len(d2_rows)} 条 → reports/X_主动扫描_{batch}.md')
    print('请逐条判断 X2 是否为新错写/不规范译名，按确定性分高/中/低三档全列出（口径区别于 A/B/C），确认后写入 approved 清单再 apply。')


def cmd_update_dict(args):
    """从已执行的 approved 清单同步字典：旧词进黑名单、新词 token 进白名单。"""
    approved_files = sorted(APPROVED.glob('*_approved.json'))
    if not approved_files:
        raise SystemExit('无 approved 清单。')
    wl = LAYERS / 'domain_manual.txt'
    bl = LAYERS / 'known_typos_manual.tsv'
    cur_wl = set(wl.read_text(encoding='utf-8').splitlines())
    cur_bl = bl.read_text(encoding='utf-8')
    ambiguous = load_ambiguous()
    add_wl, add_bl, skipped_ambiguous = [], [], []
    seen_bl = set()
    for f in approved_files:
        data = json.load(open(f, encoding='utf-8'))
        for ch in data.get('changes', []):
            old, new = ch.get('old', ''), ch.get('new', '')
            if not old or not new:
                continue
            if old in ambiguous:
                # 版本不定简称不因一次 approved 就永久变成默认替换；如确有确定版本，人工维护黑名单。
                skipped_ambiguous.append((old, new))
                continue
            # 四类错写的 old 都进黑名单：tag/正文/标题/文件名。
            # 只写 tag 会让正文等复引入时抓不到（2026-12-19 用户要求补上）。
            # 同批同 old 多条 changes（如 tag+body）只写一次（cur_bl 是循环前快照，需用 seen_bl 去重）。
            if ch.get('type') in ('tag', 'body', 'title', 'filename') and old not in cur_bl and old not in seen_bl:
                seen_bl.add(old)
                add_bl.append((old, new))
            for tk in TOKEN_RE.findall(new):
                tk = tk.lower()
                if tk not in cur_wl and len(tk) >= 3:
                    add_wl.append(tk)
    if add_wl:
        with wl.open('a', encoding='utf-8') as fh:
            fh.write('\n' + '\n'.join(sorted(set(add_wl))) + '\n')
    if add_bl:
        with bl.open('a', encoding='utf-8') as fh:
            fh.write('\n'.join(f'{a}\t{b}' for a, b in add_bl) + '\n')
    print(f'字典同步：白名单 +{len(set(add_wl))}，黑名单 +{len(add_bl)}')
    if skipped_ambiguous:
        print(f'版本不定简称跳过写入黑名单 {len(skipped_ambiguous)} 项：'
              + '、'.join(f'{a}→{b}' for a, b in skipped_ambiguous)
              + '（如确认版本唯一，请人工编辑 known_typos_manual.tsv）')
    print('请运行 rebuild_dict.py --apply 重建 layer2/layer3。')


def main():
    ap = argparse.ArgumentParser(description='增量笔记错写检查编排 A→B→C→X')
    ap.add_argument('command', choices=['init', 'check-a', 'check-b', 'check-c', 'check-x', 'update-dict'])
    ap.add_argument('--batch', help='批次号（默认取最新）')
    ap.add_argument('--rel-filter', help='只取路径含该串的增量笔记（init 用）')
    args = ap.parse_args()
    {'init': cmd_init, 'check-a': cmd_check_a, 'check-b': cmd_check_b,
     'check-c': cmd_check_c, 'check-x': cmd_check_x, 'update-dict': cmd_update_dict}[args.command](args)


if __name__ == '__main__':
    main()
