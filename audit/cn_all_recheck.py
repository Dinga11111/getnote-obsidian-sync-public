"""方法 C / F 宽口径 · 全库四类位置复核（2026-12-28 用户要求）。

用户问清此前 C/F 宽口径只跑了「最近几十篇」，要求放宽到全部笔记再查一遍。
范围：当前 Vault 磁盘全部 .md（约 2654 篇），四类位置 tag / title / filename / body 全覆盖。

方法 C 宽口径（同音异文并存）：
  提取每篇的概念锚点词（术语后缀 + 引号书名号）+ 词表外高频长串，按拼音分组，
  同拼音出现不同写法且至少一方在词表外 → 同音异文线索。
方法 F 宽口径（专名）：
  - 书名号《》专名全集（最高信噪比，四次位置全覆盖）
  - 全引号（《》「」""）专名的 F1 写法漂移（拼音/归一化/编辑距离≤1 分桶索引，
    标准名限词表内或引号内跨≥2篇高频专名，长度≥3）
  - F2 词表外的书名号单次专名（标红可疑）

命中只是高亮线索、绝不自动替换、绝不改动任何笔记；禁用篇内频次多数派，
由 AI 结合上下文语义/联网定向，逐条列用户确认。

用法：python -X utf8 cn_all_recheck.py
"""
import collections
import json
import os
import pathlib
import re

from pypinyin import lazy_pinyin, Style

HERE = pathlib.Path(__file__).parent
REPORTS = HERE / 'reports'
ZH_DICT = HERE / 'spellcheck' / 'layers' / 'layer1_general_zh.txt'
GETNOTE_CFG = pathlib.Path.home() / '.getnote' / 'config.json'
VAULT = pathlib.Path(json.load(open(GETNOTE_CFG, encoding='utf-8'))['paths']['vault'])

CN = re.compile(r'[\u4e00-\u9fff]+')
QUOTE = re.compile(r'[《「"]([^《》「」"\n]{2,16})[》」"]')
BOOK = re.compile(r'《([^《》\n]{2,20})》')
PUNCT = re.compile(r'[：:·\s！!？?，,。、\-—《》「」"\'（）()\[\]_]')
SUFFIXES = ['理论', '模型', '框架', '系统', '协议', '定律', '效应', '算法', '工具',
            '平台', '计划', '模式', '机制', '架构', '引擎', '助手', '浏览器',
            '智能', '基础', '方案', '策略', '方法', '概念', '原则', '范式', '时代', '主义']


def norm(s):
    return PUNCT.sub('', s)


def py(s):
    return tuple(lazy_pinyin(s, style=Style.NORMAL))


def wild_keys(s):
    return [s[:i] + '*' + s[i + 1:] for i in range(len(s))] + [s + '*']


def edit_distance_le1(a, b):
    if abs(len(a) - len(b)) > 1:
        return False
    if len(a) == len(b):
        return sum(x != y for x, y in zip(a, b)) <= 1
    short, long_ = (a, b) if len(a) < len(b) else (b, a)
    i = j = diff = 0
    while i < len(short) and j < len(long_):
        if short[i] == long_[j]:
            i += 1; j += 1
        else:
            diff += 1; j += 1
            if diff > 1:
                return False
    return True


def load_all():
    out = {}
    for root, _, fs in os.walk(VAULT):
        if '.obsidian' in root or '.getnote_sync' in root:
            continue
        for fn in fs:
            if not fn.endswith('.md'):
                continue
            p = os.path.join(root, fn)
            rel = os.path.relpath(p, VAULT)
            txt = open(p, encoding='utf-8').read()
            parts = txt.split('---', 2)
            fm = parts[1] if txt.startswith('---') and len(parts) >= 3 else ''
            body = parts[2] if len(parts) >= 3 else txt
            mt = re.search(r'^tags:\s*\[(.*?)\]', fm, re.M | re.S)
            tags = [x.strip().strip('"\'') for x in mt.group(1).split(',') if x.strip()] if mt else []
            ml = re.search(r'^title:\s*(.+)$', fm, re.M)
            title = ml.group(1).strip().strip('"\'') if ml else ''
            out[rel] = {'tags': tags, 'title': title, 'body': body, 'filename': fn}
    return out


def full_text(o):
    return o.get('body', '') + '\n' + o.get('title', '') + '\n' + ' '.join(o.get('tags', [])) + '\n' + o.get('filename', '')


def context_of(text, word, window=55):
    for ln in text.splitlines():
        idx = ln.find(word)
        if idx >= 0:
            s, e = max(0, idx - window), min(len(ln), idx + len(word) + window)
            frag = ln[s:e].strip()
            return ('…' if s > 0 else '') + frag.replace(word, f'**{word}**') + ('…' if e < len(ln) else '')
    return ''


def concept_terms(text, zh):
    """概念锚点词（后缀 + 引号书名号），四类位置文本通用。"""
    c = collections.Counter()
    for m in QUOTE.finditer(text):
        s = norm(m.group(1).strip())
        if 2 <= len(s) <= 10:
            c[s] += 1
    for seg in CN.findall(text):
        for suf in SUFFIXES:
            for m in re.finditer(r'([\u4e00-\u9fff]{1,6}' + re.escape(suf) + r')', seg):
                w = m.group(1)
                if 3 <= len(w) <= 9:
                    c[w] += 1
    return c


def main():
    zh = set(l.strip() for l in open(ZH_DICT, encoding='utf-8') if l.strip())
    notes = load_all()
    print(f'全库实时读取：{len(notes)} 篇；中文词表 {len(zh)} 条', flush=True)

    # ===== 方法 C 宽口径：全库概念锚点同音异文并存 =====
    # 按拼音聚合所有概念锚点词（全库），找同拼音不同写法、且至少一方词表外
    c_by_py = collections.defaultdict(lambda: collections.defaultdict(lambda: {'notes': set(), 'ctx': ''}))
    for rel, o in notes.items():
        text = full_text(o)
        for w, _ in concept_terms(text, zh).items():
            c_by_py[py(w)][w]['notes'].add(rel)
            if not c_by_py[py(w)][w]['ctx']:
                c_by_py[py(w)][w]['ctx'] = context_of(text, w)
    c_hits = []
    for p, wmap in c_by_py.items():
        if len(wmap) < 2:
            continue
        # 至少一方词表外，避免「登录/登陆」这类正常异形词刷屏
        if all(w in zh for w in wmap):
            continue
        c_hits.append({'pinyin': ' '.join(p),
                       'variants': {w: {'n': len(d['notes']), 'ctx': d['ctx']} for w, d in wmap.items()}})
    c_hits.sort(key=lambda x: -sum(v['n'] for v in x['variants'].values()))

    # ===== 方法 F 宽口径：书名号专名全集 + 全引号专名 F1 漂移 + F2 =====
    book2notes = collections.defaultdict(set)
    book_ctx = {}
    name2notes = collections.defaultdict(set)
    name_ctx = {}
    for rel, o in notes.items():
        text = full_text(o)
        for m in BOOK.finditer(text):
            s = m.group(1).strip()
            book2notes[s].add(rel)
            book_ctx.setdefault(s, context_of(text, s))
        for m in QUOTE.finditer(text):
            s = norm(m.group(1).strip())
            if 3 <= len(s) <= 14 and CN.search(s):
                name2notes[s].add(rel)
                name_ctx.setdefault(s, context_of(text, m.group(1).strip()))

    # F1 分桶漂移：标准名限 词表内 或 引号内跨≥2篇高频，长度≥3
    standards = {s for s, ns in name2notes.items()
                 if len(s) >= 3 and len(ns) >= 2 and (s in zh or len(ns) >= 3)}
    by_py, by_norm, by_wild = collections.defaultdict(list), collections.defaultdict(list), collections.defaultdict(list)
    for s in standards:
        by_py[py(s)].append(s)
        by_norm[norm(s)].append(s)
        for wk in wild_keys(s):
            by_wild[wk].append(s)
    drift, seen_pairs = [], set()
    for s1, ns1 in name2notes.items():
        n1 = len(ns1)
        if len(s1) < 3 or n1 > 3 or s1 in standards:
            continue
        cands = {}
        for s2 in by_py.get(py(s1), []):
            if s2 != s1 and n1 < len(name2notes[s2]):
                cands[s2] = '同音异形'
        for s2 in by_norm.get(norm(s1), []):
            if s2 != s1 and n1 < len(name2notes[s2]):
                cands[s2] = '标点/空格差异'
        for wk in wild_keys(s1):
            for s2 in by_wild.get(wk, []):
                if s2 != s1 and n1 < len(name2notes[s2]) and edit_distance_le1(s1, s2):
                    cands.setdefault(s2, '1字之差(形近/换字)')
        for s2, kind in cands.items():
            pair = (s1, s2)
            if pair in seen_pairs:
                continue
            seen_pairs.add(pair)
            drift.append({'low': s1, 'low_n': n1, 'high': s2, 'high_n': len(name2notes[s2]),
                          'kind': kind, 'low_rel': sorted(ns1)[0], 'ctx': name_ctx.get(s1, '')})
    drift.sort(key=lambda d: (d['kind'], -d['high_n'], d['low']))

    book_singles_out = sorted(s for s, ns in book2notes.items() if len(ns) == 1 and norm(s) not in zh)
    print(f'方法C 同音异文并存={len(c_hits)} 组；方法F 书名号专名={len(book2notes)} 个、'
          f'F1漂移={len(drift)} 组、书名号词表外单次={len(book_singles_out)} 个', flush=True)

    # 报告 C
    clines = [
        '# 方法 C · 宽口径全库四类位置复核', '',
        f'> 范围：全库 {len(notes)} 篇（当前磁盘实时），tag/title/filename/body 四类全覆盖；中文词表 {len(zh)} 条排除。',
        '> 口径：概念锚点词（术语后缀 + 引号书名号）按拼音聚合，同音不同形且至少一方词表外 → 线索。',
        '> 命中只作高亮线索、绝不自动替换，由 AI 结合上下文语义定向，禁用篇内频次多数派。', '',
        '## 同音异文并存（全库按拼音聚合）', '',
    ]
    if not c_hits:
        clines.append('全库无同音异文并存命中。')
    else:
        for i, h in enumerate(c_hits, 1):
            clines.append(f'**{i}. 拼音 `{h["pinyin"]}`**')
            for w, v in sorted(h['variants'].items(), key=lambda x: -x[1]['n']):
                tag = '词表内' if w in zh else '词表外'
                clines.append(f'   - `{w}`（{v["n"]} 篇，{tag}）：{v["ctx"]}')
            clines.append('')
    (REPORTS / '方法C_宽口径全库.md').write_text('\n'.join(clines), encoding='utf-8')
    (REPORTS / '方法C_宽口径全库.json').write_text(
        json.dumps({'notes': len(notes), 'hits': c_hits}, ensure_ascii=False, indent=2), encoding='utf-8')

    # 报告 F
    flines = [
        '# 方法 F · 宽口径全库四类位置复核', '',
        f'> 范围：全库 {len(notes)} 篇（当前磁盘实时），tag/title/filename/body 四类全覆盖；中文词表 {len(zh)} 条排除。',
        '> 口径：书名号《》专名全集 + 全引号专名 F1 写法漂移（拼音/归一化/编辑距离≤1 分桶）+ F2 词表外书名号单次专名。',
        '> 命中只作高亮线索、绝不自动替换，由 AI 结合上下文/联网核查官方写法后定向。', '',
        f'## F1 写法漂移（{len(drift)} 组）', '',
    ]
    if not drift:
        flines.append('无写法漂移命中。')
    else:
        flines.append('| 低频写法 | 篇数 | 高频写法 | 篇数 | 类型 | 低频上下文 |')
        flines.append('|---|---:|---|---:|---|---|')
        for d in drift:
            ctx = d['ctx'].replace('|', '\\|')[:90]
            flines.append(f'| `{d["low"]}` | {d["low_n"]} | `{d["high"]}` | {d["high_n"]} | '
                          f'{d["kind"]} | {ctx} |')
    flines += ['', f'## F2 书名号《》专名全集（{len(book2notes)} 个，词表外单次标 *）', '']
    flines.append('、'.join(f'`{s}`' + ('*' if (len(book2notes[s]) == 1 and norm(s) not in zh) else '')
                           for s in sorted(book2notes)))
    flines += ['', f'## F2 词表外书名号单次专名（{len(book_singles_out)} 个，优先核查）', '']
    flines.append('、'.join(f'`{s}`' for s in book_singles_out) if book_singles_out else '无')
    (REPORTS / '方法F_宽口径全库.md').write_text('\n'.join(flines), encoding='utf-8')
    (REPORTS / '方法F_宽口径全库.json').write_text(
        json.dumps({'notes': len(notes), 'book_total': len(book2notes), 'drift': drift,
                    'book_singles_out': book_singles_out}, ensure_ascii=False, indent=2), encoding='utf-8')
    print('已生成 reports/方法C_宽口径全库.md、方法F_宽口径全库.md；零笔记改动。')


if __name__ == '__main__':
    main()
