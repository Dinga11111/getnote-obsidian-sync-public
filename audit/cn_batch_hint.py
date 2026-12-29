"""批次中英线索预检（定时任务 A 预检阶段只读挂接，2026-12-28 用户要求；2026-12-29 增英文提示表通道）。

合成步骤 2（中文提示表 + 英文提示表）+ 方法 C + 方法 F 的放宽口径，对「本批增量笔记」出高亮线索，
供 AI 在语义审核时逐条定向（内部资料，不呈现给用户）；确认后写 pending，高置信由 finalize_batch 自动落盘。

设计要点：
  - 只读：读 batch_<批次号>_notes.json（与 check-a 同源）+ 全库共现背景，
    产出 reports/中文线索_<批次号>.md/.json（文件名沿用兼容；报告标题为「中英线索预检」），
    绝不改笔记、不写 changes/approved、不 apply。
  - 中文提示表（homophone_puns.tsv）：子串匹配，第 6 列 exclude_prev 指定命中前一字排除，
    避免把正确写法误高亮。
  - 英文提示表（en_hints.tsv）：整词匹配（前后非字母数字）+ 忽略大小写，避免子串误伤。
  - 两条提示表命中只作软线索、绝不自动替换，也绝不自动进 changes。
  - 全库背景：方法 F 的 F1 漂移 / F2 单次、方法 C 的同音异文都依赖「全库标准名库」，
    增量批次单独跑会失真；故以全库专名/概念锚点共现为背景，只报本批涉及的线索。
  - 中文词表排除：layer1_general_zh.txt（297,387 词，方案 A）。
  - 分级按确定性 🔴高 / 🟡中 / ⚪低 三档全列（口径同 X 阶段，不隐藏高等级）；
    命中仅作高亮线索，禁用「篇内频次多数派」，由 AI 结合上下文语义定向。

用法：
  python -X utf8 cn_batch_hint.py --batch <批次号>
  python -X utf8 cn_batch_hint.py            # 默认最新批次
"""
import argparse
import collections
import json
import pathlib
import re
import sys
from functools import lru_cache

from pypinyin import lazy_pinyin, Style

HERE = pathlib.Path(__file__).parent
sys.path.insert(0, str(HERE))
import cn_all_recheck as ALL
import cn_method_c as C
import cn_method_f as F
import homophone_hint as H

DATA = HERE / 'data'
REPORTS = HERE / 'reports'
ZH_DICT = HERE / 'spellcheck' / 'layers' / 'layer1_general_zh.txt'
VAULT = ALL.VAULT
BOOK = re.compile(r'《([^《》\n]{2,20})》')
WHERE_ZH = {'tag': '标签', 'body': '正文', 'title': '标题', 'filename': '文件名'}
# 与 C.concept_terms 等价的合并正则：一次扫描提取所有「1-5字 + 术语后缀」概念锚点
_CONCEPT_RE = re.compile(r'[\u4e00-\u9fff]{1,5}(?:' + '|'.join(re.escape(s) for s in C.SUFFIXES) + r')')


def fast_concept_terms(text):
    """与 C.concept_terms 等价，但用合并正则一次扫描（全库背景提速用）。"""
    c = collections.Counter()
    for q in C.QUOTE_RE.findall(text):
        c[q] += 1
    # 合并正则只含汉字段+中文后缀，直接全文扫描与逐中文段扫描等价（B1 预检提速）
    for m in _CONCEPT_RE.finditer(text):
        if 2 <= len(m.group(0)) <= 7:
            c[m.group(0)] += 1
    return c


@lru_cache(maxsize=None)
def py(s):
    return tuple(lazy_pinyin(s, style=Style.NORMAL))


@lru_cache(maxsize=None)
def first_py(ch):
    return lazy_pinyin(ch, style=Style.NORMAL)[0]


def load_batch(batch):
    p = DATA / f'batch_{batch}_notes.json'
    if not p.exists():
        raise SystemExit(f'未找到批次快照 {p}，请先运行 audit_orchestrator.py init。')
    return json.load(open(p, encoding='utf-8'))


def four_fields(o):
    return [('tag', ' '.join(o.get('tags', []))), ('body', o.get('body', '')),
            ('title', o.get('title', '')), ('filename', o.get('filename', ''))]


def full_text(o):
    return o.get('body', '') + '\n' + o.get('title', '') \
        + '\n' + ' '.join(o.get('tags', [])) + '\n' + o.get('filename', '')


BG_CACHE = DATA / 'vault_bg_cache.json'


def _file_features(txt, fn):
    """单篇笔记的全库背景特征：引号专名 / 书名号 / 概念锚点（供磁盘缓存复用）。"""
    parts = txt.split('---', 2)
    fm = parts[1] if txt.startswith('---') and len(parts) >= 3 else ''
    body = parts[2] if len(parts) >= 3 else txt
    title = re.search(r'^title:\s*(.+)$', fm, re.M)
    title = title.group(1).strip().strip('"\'') if title else ''
    mt = re.search(r'^tags:\s*\[(.*?)\]', fm, re.M | re.S)
    tags = mt.group(1) if mt else ''
    meta = tags + '\n' + title + '\n' + fn
    names = F.extract(meta)
    books = []
    for m in BOOK.finditer(body):
        s = m.group(1).strip()
        if ALL.CN.search(s):
            books.append(s)
    concepts = list(fast_concept_terms(full_raw(body, title, tags, fn)).keys())
    return names, books, concepts


def build_vault_bg(zh, target_pys):
    """全库背景：专名共现（引号专名 + 书名号）、批内目标拼音的异形词索引、书名号标准名。

    方法 C 只需「与批内概念锚点同拼音」的全库异形词，故按批内拼音长度+首字预筛，
    避免对全库数万概念碎片逐一算拼音（52s → 数秒）。
    单篇提取特征按 (mtime_ns,size) 缓存到 audit/data/vault_bg_cache.json（B1 预检提速）：
    下次只重算新增/改动笔记，其余直接复用缓存，不再重读重扫全库。
    """
    old = {}
    try:
        c = json.load(open(BG_CACHE, encoding='utf-8'))
        if isinstance(c, dict) and c.get('v') == 2:
            old = c.get('files') or {}
    except Exception:
        old = {}
    files = {}
    changed = False
    name2notes = collections.defaultdict(set)
    book2notes = collections.defaultdict(set)
    first_by_len = collections.defaultdict(set)
    for tp in target_pys:
        first_by_len[len(tp)].add(tp[0])
    variant_by_py = collections.defaultdict(lambda: collections.defaultdict(set))
    n = 0
    for root, _, fs in ALL.os.walk(VAULT):
        if '.obsidian' in root or '.getnote_sync' in root:
            continue
        for fn in fs:
            if not fn.endswith('.md'):
                continue
            p = ALL.os.path.join(root, fn)
            rel = ALL.os.path.relpath(p, VAULT)
            try:
                st = ALL.os.stat(p)
            except Exception:
                continue
            prev = old.get(rel)
            if prev and prev.get('m') == st.st_mtime_ns and prev.get('s') == st.st_size:
                names, books, concepts = prev.get('n') or [], prev.get('b') or [], prev.get('c') or []
            else:
                try:
                    txt = open(p, encoding='utf-8').read()
                except Exception:
                    continue
                names, books, concepts = _file_features(txt, fn)
                changed = True
            n += 1
            files[rel] = {'m': st.st_mtime_ns, 's': st.st_size, 'n': names, 'b': books, 'c': concepts}
            for s in names:
                name2notes[s].add(rel)
            for s in books:
                book2notes[s].add(rel)
            for w in concepts:
                if len(w) not in first_by_len:
                    continue
                first = first_py(w[0])
                if first not in first_by_len[len(w)]:
                    continue
                wp = py(w)
                if wp in target_pys:
                    variant_by_py[wp][w].add(rel)
    if changed or len(files) != len(old):
        try:
            tmp = BG_CACHE.with_name(BG_CACHE.name + '.tmp')
            with open(tmp, 'w', encoding='utf-8') as fh:
                json.dump({'v': 2, 'files': files}, fh, ensure_ascii=False, separators=(',', ':'))
            ALL.os.replace(tmp, BG_CACHE)
        except Exception:
            pass
    return n, name2notes, book2notes, variant_by_py


def full_raw(body, title, tags, fn):
    return body + '\n' + title + '\n' + tags + '\n' + fn


_ZH = None


def load_zh():
    global _ZH
    if _ZH is None:
        _ZH = set(l.strip() for l in open(ZH_DICT, encoding='utf-8') if l.strip())
    return _ZH


def run(batch):
    """单进程预检入口（precheck_all.py 调用）；返回摘要。"""
    notes = load_batch(batch)
    zh = load_zh()
    # 先算批内概念锚点拼音作为预筛目标（每篇只算一次，方法 C 复用）
    terms_by_rel = {rel: C.concept_terms(full_text(o)) for rel, o in notes.items()}
    batch_terms = {w for terms in terms_by_rel.values() for w in terms if len(w) >= 3}
    target_pys = {py(w) for w in batch_terms}
    print(f'读取批次 {batch}：{len(notes)} 篇，批内概念锚点 {len(batch_terms)} 个；构建全库背景…', flush=True)
    n_all, name2notes, book2notes, variant_by_py = build_vault_bg(zh, target_pys)
    print(f'全库背景：{n_all} 篇，引号专名 {len(name2notes)}、书名号 {len(book2notes)}、同音异形 {len(variant_by_py)} 组', flush=True)

    hints = []

    # ===== 步骤 2：中文提示表（同音词/谐音梗）+ 英文提示表命中（四类位置） =====
    table = H.load_table()
    for rel, o in notes.items():
        for where, txt in four_fields(o):
            for r in table:
                w = r['wrong']
                ex = r.get('exclude_prev', '')
                if w and H.count_hits(txt, w, ex):
                    sent = next((ln.strip()[:140] for ln in txt.splitlines()
                                 if H.count_hits(ln, w, ex)), txt[:140])
                    hints.append({'level': '🔴高', 'channel': '步骤2-提示表', 'rel': rel,
                                  'where': where, 'word': w, 'suggest': r['suggest'],
                                  'note': f'{r["kind"]}：{r["clue"]}', 'evidence': sent})
    en_table = H.load_en_table()
    for rel, o in notes.items():
        for where, txt in four_fields(o):
            for r in en_table:
                w = r['wrong']
                if w and H.count_en_hits(txt, w):
                    sent = next((ln.strip()[:140] for ln in txt.splitlines()
                                 if H.count_en_hits(ln, w)), txt[:140])
                    hints.append({'level': '🔴高', 'channel': '步骤2-英文提示表', 'rel': rel,
                                  'where': where, 'word': w, 'suggest': r['suggest'], 'lang': 'en',
                                  'note': f'{r["kind"]}：{r["clue"]}', 'evidence': sent})

    # ===== 方法 C：批内概念锚点 vs 全库同音异文 =====
    seen_c = set()
    for rel, o in notes.items():
        for w in terms_by_rel[rel]:
            if len(w) < 3 or w in zh:
                continue
            variants = variant_by_py.get(py(w), {})
            others = {v: len(ns) for v, ns in variants.items()
                      if v != w and (v in zh or len(ns) >= 2)}
            if not others:
                continue
            key = (w, tuple(sorted(others)))
            if key in seen_c:
                continue
            seen_c.add(key)
            top = sorted(others.items(), key=lambda x: -x[1])[:3]
            hints.append({'level': '🟡中', 'channel': '方法C-同音异文', 'rel': rel,
                          'where': '四类', 'word': w,
                          'suggest': ' / '.join(f'{v}({c})' for v, c in top),
                          'note': '同拼音不同写法，至少一方词表外；需语义定向，禁用频次多数派',
                          'evidence': '、'.join(top and [v for v, _ in top])})

    # ===== 方法 F：全库标准名库下的 F1 漂移 + F2 词表外书名号单次 =====
    standards = {s for s, ns in name2notes.items()
                 if len(s) >= 3 and len(ns) >= 2 and (s in zh or len(ns) >= 3)}
    by_py = collections.defaultdict(list)
    by_norm = collections.defaultdict(list)
    by_wild = collections.defaultdict(list)
    for s in standards:
        by_py[py(s)].append(s)
        by_norm[F.norm(s)].append(s)
        for wk in ALL.wild_keys(s):
            by_wild[wk].append(s)

    seen_f = set()
    for rel, o in notes.items():
        # 批内四处的引号专名 + 正文书名号
        words = set(F.extract(full_text(o)))
        for where, txt in four_fields(o):
            for m in BOOK.finditer(txt):
                s = m.group(1).strip()
                if ALL.CN.search(s):
                    words.add(s)
        for s in words:
            if len(s) < 3 or s in zh or s in standards:
                continue
            cands = {}
            for s2 in by_py.get(py(s), []):
                if s2 != s:
                    cands[s2] = '同音异形'
            for s2 in by_norm.get(F.norm(s), []):
                if s2 != s:
                    cands[s2] = '标点/空格差异'
            for wk in ALL.wild_keys(s):
                for s2 in by_wild.get(wk, []):
                    if s2 != s and ALL.edit_distance_le1(s, s2):
                        cands.setdefault(s2, '1字之差(形近/换字)')
            if cands:
                top = sorted(cands.items(), key=lambda x: -len(name2notes[x[0]]))[:3]
                key = (s, tuple(top))
                if key not in seen_f:
                    seen_f.add(key)
                    hints.append({'level': '🔴高' if any(k in ('同音异形', '1字之差(形近/换字)')
                                                      for _, k in top) else '🟡中',
                                  'channel': '方法F-F1漂移', 'rel': rel, 'where': '四类',
                                  'word': s,
                                  'suggest': ' / '.join(f'{v}({len(name2notes[v])})' for v, _ in top),
                                  'note': '低频写法 vs 全库高频标准名；需结合上下文/联网定向',
                                  'evidence': '、'.join(k for _, k in top)})
            elif s in book2notes and len(book2notes[s]) == 1:
                key = ('F2', s)
                if key not in seen_f:
                    seen_f.add(key)
                    hints.append({'level': '⚪低', 'channel': '方法F-词表外书名号单次',
                                  'rel': rel, 'where': '书名号', 'word': s, 'suggest': '人工核对',
                                  'note': '词表外、全库仅此1篇的书名号专名', 'evidence': ''})

    order = {'🔴高': 0, '🟡中': 1, '⚪低': 2}
    hints.sort(key=lambda x: (order[x['level']], x['channel'], x['word']))
    cn_hi = sum(1 for h in hints if h['level'] == '🔴高')
    cn_mid = sum(1 for h in hints if h['level'] == '🟡中')
    cn_lo = sum(1 for h in hints if h['level'] == '⚪低')

    lines = [
        f'# 批次中英线索预检（批次 {batch}）', '',
        f'> 本批增量笔记 {len(notes)} 篇；全库背景 {n_all} 篇；中文通用词表 {len(zh)} 词；'
        f'提示表：中文 {len(table)} 条 / 英文 {len(en_table)} 条。',
        '> 只读预检：合成步骤2（中文同音词/谐音梗提示表子串高亮 + 英文提示表整词忽略大小写高亮）'
        '+ 方法C（概念锚点同音异文）+ 方法F（全库标准名下 F1 漂移 / F2 词表外书名号单次）。',
        '> 命中只作高亮线索，按确定性分 🔴高 / 🟡中 / ⚪低 三档全列；绝不自动替换、绝不改笔记，禁用「篇内频次多数派」，由 AI 结合上下文语义/联网定向。',
        f'> 汇总：🔴高 {cn_hi} · 🟡中 {cn_mid} · ⚪低 {cn_lo}，共 {len(hints)} 条。', '',
        '| # | 档 | channel | 笔记 | 位置 | 疑似 | 建议核对 | 说明 |',
        '|---:|---|---|---|---|---|---|---|']
    for i, h in enumerate(hints, 1):
        ctx = h['evidence'].replace('|', '\\|')[:70]
        lines.append(f'| {i} | {h["level"]} | {h["channel"]} | `{h["rel"]}` | {h["where"]} | '
                     f'`{h["word"]}` | {h["suggest"][:60]} | {h["note"][:40]}{" · " + ctx if ctx else ""} |')
    lines += ['', '> 语义审核时把这些线索逐条读上下文定向，确认为错写的按实际位置写 type 并入 changes（高置信由 finalize_batch 自动落盘）；'
                  '确认不落盘的写 decision_ledger（persist=false，按 lang 进中文 homophone_puns.tsv 或英文 en_hints.tsv 提示表）；'
                  '正常术语/误报不进提示表。以上只是只读线索，未改动任何笔记。']

    (REPORTS / f'中文线索_{batch}.md').write_text('\n'.join(lines), encoding='utf-8')
    (REPORTS / f'中文线索_{batch}.json').write_text(
        json.dumps({'batch': batch, 'notes': len(notes), 'vault_notes': n_all,
                    'grading': {'高': cn_hi, '中': cn_mid, '低': cn_lo}, 'hints': hints},
                   ensure_ascii=False, indent=2), encoding='utf-8')
    print(f'中英线索预检：🔴高 {cn_hi} / 🟡中 {cn_mid} / ⚪低 {cn_lo}（共 {len(hints)}）'
          f' → reports/中文线索_{batch}.md', flush=True)
    print('只读线索，未改动任何笔记。')
    return {'batch': batch, 'notes': len(notes), 'hints': len(hints),
            'grading': {'高': cn_hi, '中': cn_mid, '低': cn_lo}}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--batch', default=None, help='批次号，默认最新')
    args = ap.parse_args()
    batch = args.batch or H.latest_batch()
    run(batch)


if __name__ == '__main__':
    main()
