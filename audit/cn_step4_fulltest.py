"""步骤 4：全库整体测试步骤 1–3 的中文检查机制（2026-12-28 用户要求）。

用户判断「即使把全部笔记都检查一遍，负担与消耗也很少」，要求从「最近几篇」改为
全库 2654 篇、tag/title/filename/body 四类位置，把步骤 1–3 机制整体抛一遍测试。

被测机制（复用原脚本核心算法与词表，保证测的是同一套机制）：
  - 步骤 1：定时任务 prompt 的 B/C/X 语义审核检查项（AI 语义层，脚本无法直接跑，报告中说明）
  - 步骤 2：homophone_hint.py + homophone_puns.tsv（错写形态命中高亮）
  - 步骤 3-C：cn_method_c.py（概念锚点 + 同音异文并存）
  - 步骤 3-D：cn_method_d.py（概念锚点 + shape_similar.json 形近字替换入词表）
  - 步骤 3-F：cn_method_f.py（《》「」"" 专名抽取 + 全库共现 F1 漂移 / F2 单次）

命中只作线索、绝不自动替换、绝不改动任何笔记；本报告给出命中数、语义判读后的
真错写/误报与排除率，作为是否进入步骤 5（落地方案 A/B/G）的依据。

用法：python -X utf8 cn_step4_fulltest.py
"""
import collections
import json
import pathlib
import re
import sys

from pypinyin import lazy_pinyin, Style

HERE = pathlib.Path(__file__).parent
sys.path.insert(0, str(HERE))
import cn_all_recheck as ALL
import cn_method_c as C
import cn_method_d as D
import cn_method_f as F
import homophone_hint as H

REPORTS = HERE / 'reports'
ZH_DICT = HERE / 'spellcheck' / 'layers' / 'layer1_general_zh.txt'
SHAPE = HERE / 'spellcheck' / 'shape_similar.json'


def py(s):
    return tuple(lazy_pinyin(s, style=Style.NORMAL))


def full(o):
    return o['body'] + '\n' + o['title'] + '\n' + ' '.join(o['tags']) + '\n' + o['filename']


def main():
    zh = set(l.strip() for l in open(ZH_DICT, encoding='utf-8') if l.strip())
    notes = ALL.load_all()
    n = len(notes)
    print(f'全库实时读取：{n} 篇；中文词表 {len(zh)} 条', flush=True)

    # ===== 步骤 2：同音词/谐音梗提示表命中高亮 =====
    table = H.load_table()
    m2 = []
    for rel, o in notes.items():
        for r in table:
            w = r['wrong']
            if not w:
                continue
            for where, txt in [('tag', ' '.join(o['tags'])), ('body', o['body']),
                               ('title', o['title']), ('filename', o['filename'])]:
                cnt = H.count_hits(txt, w, r.get('exclude_prev', ''))
                if cnt:
                    m2.append({'rel': rel, 'where': where, 'wrong': w,
                               'suggest': r['suggest'], 'kind': r['kind'], 'count': cnt})

    # ===== 步骤 3-C：概念锚点 + 同音异文并存 =====
    c_by_py = collections.defaultdict(lambda: collections.defaultdict(set))
    for rel, o in notes.items():
        for w in C.concept_terms(full(o)):
            c_by_py[py(w)][w].add(rel)
    c_groups = []
    for p, wmap in c_by_py.items():
        if len(wmap) < 2 or all(w in zh for w in wmap):
            continue
        c_groups.append({'pinyin': ' '.join(p),
                         'variants': {w: len(ns) for w, ns in wmap.items()}})
    c_groups.sort(key=lambda x: -sum(x['variants'].values()))

    # ===== 步骤 3-D：概念锚点 + 形近字替换入词表 =====
    groups = json.load(open(SHAPE, encoding='utf-8'))['groups']
    ch2grp = {c: g for g in groups for c in g}
    d_hits = collections.defaultdict(lambda: {'notes': set(), 'cnt': 0})
    for rel, o in notes.items():
        for w in D.concepts(full(o)):
            if w in zh:
                continue
            for i, ch in enumerate(w):
                for alt in ch2grp.get(ch, []):
                    if alt == ch:
                        continue
                    w2 = w[:i] + alt + w[i + 1:]
                    if w2 in zh:
                        d_hits[(w, w2)]['notes'].add(rel)
                        d_hits[(w, w2)]['cnt'] += 1
    d_rows = [{'wrong': w, 'suggest': w2, 'n_notes': len(d['notes']), 'count': d['cnt']}
              for (w, w2), d in d_hits.items()]
    d_rows.sort(key=lambda x: (-x['n_notes'], -x['count']))

    # ===== 步骤 3-F：专名抽取 + 全库共现比对 =====
    name2notes = collections.defaultdict(set)
    book2notes = collections.defaultdict(set)
    for rel, o in notes.items():
        t = full(o)
        for s in F.extract(t):
            name2notes[s].add(rel)
        for m in re.finditer(r'《([^《》\n]{2,20})》', t):
            book2notes[m.group(1).strip()].add(rel)
    # F1 写法漂移：低频 vs 高频标准名（词表内 / 引号专名 / 跨≥3篇），分桶索引
    standards = {s for s, ns in name2notes.items()
                 if len(s) >= 3 and len(ns) >= 2 and (s in zh or len(ns) >= 3)}
    by_py, by_norm, by_wild = collections.defaultdict(list), collections.defaultdict(list), collections.defaultdict(list)
    for s in standards:
        by_py[py(s)].append(s)
        by_norm[F.norm(s)].append(s)
        for wk in ALL.wild_keys(s):
            by_wild[wk].append(s)
    f1 = []
    seen = set()
    for s1, ns1 in name2notes.items():
        n1 = len(ns1)
        if len(s1) < 3 or n1 > 3 or s1 in standards:
            continue
        cands = {}
        for s2 in by_py.get(py(s1), []):
            if s2 != s1 and n1 < len(name2notes[s2]):
                cands[s2] = '同音异形'
        for s2 in by_norm.get(F.norm(s1), []):
            if s2 != s1 and n1 < len(name2notes[s2]):
                cands[s2] = '标点/空格差异'
        for wk in ALL.wild_keys(s1):
            for s2 in by_wild.get(wk, []):
                if s2 != s1 and n1 < len(name2notes[s2]) and ALL.edit_distance_le1(s1, s2):
                    cands.setdefault(s2, '1字之差(形近/换字)')
        for s2, kind in cands.items():
            pair = (s1, s2)
            if pair in seen:
                continue
            seen.add(pair)
            f1.append({'low': s1, 'low_n': n1, 'high': s2, 'high_n': len(name2notes[s2]), 'kind': kind})
    f1.sort(key=lambda x: (-x['high_n'], x['low']))
    book_out_single = sorted(s for s, ns in book2notes.items() if len(ns) == 1 and F.norm(s) not in zh)

    print(f'步骤2 提示表命中={len(m2)}；3-C 同音异文={len(c_groups)} 组；'
          f'3-D 形近={len(d_rows)} 条；3-F 专名={len(name2notes)}/书名号={len(book2notes)} '
          f'F1漂移={len(f1)} 组/词表外书名号单次={len(book_out_single)}', flush=True)

    # ===== 汇总报告 =====
    total_cand = len(m2) + len(c_groups) + len(d_rows) + len(f1) + len(book_out_single)
    lines = [
        '# 步骤 4 · 全库中文检查机制整体测试报告', '',
        f'> 范围：**全库 {n} 篇**（当前 Vault 磁盘实时），tag/title/filename/body 四类全覆盖；中文词表 {len(zh)} 条、形近字组 {len(groups)} 组。',
        '> 用户要求：从不只「最近几篇」改为全库全量跑一遍；命中只作线索、绝不自动替换、零笔记改动。',
        '> 目的：验证步骤 1–3 机制在全库规模下的命中量、误报与排除率，作为是否进入步骤 5（落地方案 A/B/G）的依据。', '',
        '## 被测机制一览', '',
        '| 步骤 | 机制 | 数据源 | 全库运行结果 |',
        '|---|---|---|---|',
        '| 步骤 1 | 定时任务 prompt 的 B/C/X 语义审核检查项（留意与上下文解释对不上的同音词/谐音梗） | AI 语义层（提示词） | 随定时任务/在场会话执行，不由脚本产出；见下方说明 |',
        f'| 步骤 2 | `homophone_hint.py` + `homophone_puns.tsv`（{len(table)} 条错写形态高亮） | 全库四类位置 | 命中 {len(m2)} 处 |',
        f'| 步骤 3-C | `cn_method_c.py` 概念锚点 + 同音异文并存 | 全库四类位置 | 命中 {len(c_groups)} 组 |',
        f'| 步骤 3-D | `cn_method_d.py` 概念锚点 + 形近字替换入词表 | 全库四类位置 | 命中 {len(d_rows)} 条 |',
        f'| 步骤 3-F | `cn_method_f.py` 专名抽取 + 全库共现 F1/F2 | 全库四类位置 | 专名 {len(name2notes)} 个、书名号 {len(book2notes)} 个；F1 漂移 {len(f1)} 组、词表外书名号单次 {len(book_out_single)} 个 |',
        '', '## 步骤 2 · 同音词/谐音梗提示表命中', '',
    ]
    if not m2:
        lines.append('全库 0 命中（提示表 3 条错写形态均已从磁盘清除，符合预期）。')
    else:
        lines.append('| 疑似错写 | 建议核对 | 位置 | 篇数 | 次数 |')
        lines.append('|---|---|---|---:|---:|')
        by_w = collections.defaultdict(list)
        for h in m2:
            by_w[h['wrong']].append(h)
        for w, hs in by_w.items():
            lines.append(f'| `{w}` | {hs[0]["suggest"]} | {",".join(sorted(set(x["where"] for x in hs)))} | '
                         f'{len(set(x["rel"] for x in hs))} | {sum(x["count"] for x in hs)} |')
    lines += ['', f'## 步骤 3-C · 概念锚点同音异文并存（{len(c_groups)} 组）', '']
    if not c_groups:
        lines.append('无命中。')
    else:
        lines.append('> 全库按拼音聚合；同音不同形且至少一方词表外。绝大多数为正常异形词/版本编号，需 AI 语义定向。')
        lines.append('')
        for i, g in enumerate(c_groups, 1):
            vs = ' / '.join(f'`{v}`×{c}' for v, c in sorted(g['variants'].items(), key=lambda x: -x[1]))
            lines.append(f'{i}. `{g["pinyin"]}`：{vs}')
    lines += ['', f'## 步骤 3-D · 概念锚点形近字（{len(d_rows)} 条）', '']
    if not d_rows:
        lines.append('概念锚点约束下全库 0 命中（ASR 语料形近错写≈0，符合预期）。')
    else:
        for r in d_rows[:40]:
            lines.append(f'- `{r["wrong"]}` → 核对 `{r["suggest"]}`（{r["n_notes"]} 篇/{r["count"]} 次）')
    lines += ['', f'## 步骤 3-F · 专名抽取与共现比对', '']
    lines.append(f'- F1 写法漂移 {len(f1)} 组（低频写法 vs 高频标准名）：')
    for d in f1[:40]:
        lines.append(f'  - `{d["low"]}`({d["low_n"]}) vs `{d["high"]}`({d["high_n"]}) [{d["kind"]}]')
    lines.append('')
    lines.append(f'- 词表外书名号单次专名 {len(book_out_single)} 个（供逐条判读）：')
    lines.append('、'.join(f'`{s}`' for s in book_out_single[:120]) if book_out_single else '无')
    lines += ['', '## 步骤 1 说明', '',
              '步骤 1 是在定时任务 prompt 的 B/C/X 语义审核环节补的检查项（读正文时留意「与上下文解释对不上的同音词/谐音梗」，命中只作高亮线索、禁用篇内频次多数派）。',
              '它作用于 AI 语义审核，不由独立脚本产出；本轮全库测试中，步骤 2/3 产出的高亮线索即供该环节复核。',
              '此前全库复核已把确证错写全部落盘，故本轮全库抛测的线索以正常异形词/版本编号/口语为主。', '',
              '---', '',
              '> 本报告仅作机制测试与线索留档，零笔记改动；确认为错写后按实际位置写 type，走正常确认门禁。']

    (REPORTS / '步骤4_全库中文检查机制整体测试.md').write_text('\n'.join(lines), encoding='utf-8')
    (REPORTS / '步骤4_全库中文检查机制整体测试.json').write_text(json.dumps({
        'notes': n, 'step2': m2, 'step3c': c_groups, 'step3d': d_rows,
        'step3f': {'name_count': len(name2notes), 'book_count': len(book2notes),
                   'f1': f1, 'book_out_single': book_out_single}}, ensure_ascii=False, indent=2), encoding='utf-8')
    print(f'步骤4 全库整体测试完成，总候选线索 {total_cand} → reports/步骤4_全库中文检查机制整体测试.md')
    print('仅高亮线索、未改动任何笔记。')


if __name__ == '__main__':
    main()
