"""方法 F：书名号/引号内专名定点抽取 + 全库共现比对（2026-12-28 用户要求，步骤3-F）。

专名边界清晰、数量少、信噪比远高于全量 n-gram。抽取《》「」"" 内的中文专名，
以全库共现为「标准名库」，找两类线索：
  F1 写法漂移：同一专名在同音 / 编辑距离≤1 下的多种写法（含标点差异），
     低频写法若与高频写法近似，报疑似不规范/错写；
  F2 单次专名：仅出现 1 篇的专名清单，供 AI 按常识/联网核查是否错写。

两段测试（用户指定顺序）：
  --scope full-meta   : 全库全部本地笔记的 tag / title / filename，不跑正文
  --scope recent-body : 最近 N 篇笔记的正文（默认 40 篇，按文件修改时间）

命中只是高亮线索、绝不自动替换、绝不改动任何笔记，由 AI 结合语境/联网定向。
"""
import argparse
import collections
import json
import os
import pathlib
import re

from pypinyin import lazy_pinyin, Style

HERE = pathlib.Path(__file__).parent
REPORTS = HERE / 'reports'
GETNOTE_CFG = pathlib.Path.home() / '.getnote' / 'config.json'
VAULT = pathlib.Path(json.load(open(GETNOTE_CFG, encoding='utf-8'))['paths']['vault'])

QUOTE = re.compile(r'[《「"]([^《》「」"\n]{2,12})[》」"]')
CN = re.compile(r'[\u4e00-\u9fff]')
PUNCT = re.compile(r'[：:·\s！!？?，,。、\-—]')


def extract(txt):
    return [m.group(1).strip() for m in QUOTE.finditer(txt) if CN.search(m.group(1))]


def py(s):
    return tuple(lazy_pinyin(s, style=Style.NORMAL))


def norm(s):
    """去掉标点/空格后的归一化形式，用于识别纯标点写法差异。"""
    return PUNCT.sub('', s)


def edit_distance(a, b):
    if abs(len(a) - len(b)) > 1:
        return 99
    dp = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        nd = [i]
        for j, cb in enumerate(b, 1):
            nd.append(min(dp[j] + 1, nd[j - 1] + 1, dp[j - 1] + (ca != cb)))
        dp = nd
    return dp[-1]


def iter_files():
    for r, _, fs in os.walk(VAULT):
        if '.obsidian' in r or '.getnote_sync' in r:
            continue
        for f in fs:
            if f.endswith('.md'):
                p = os.path.join(r, f)
                yield os.path.relpath(p, VAULT), p


def collect(scope, recent_n):
    """返回 name2notes(专名->笔记集合), note_count, scope_desc, rels"""
    name2notes = collections.defaultdict(set)
    if scope == 'full-meta':
        rels = []
        for rel, p in iter_files():
            rels.append(rel)
            txt = open(p, encoding='utf-8').read()
            parts = txt.split('---', 2)
            fm = parts[1] if txt.startswith('---') and len(parts) >= 3 else ''
            mt = re.search(r'^tags:\s*\[(.*?)\]', fm, re.M | re.S)
            tags = ' '.join(x.strip().strip('"\'') for x in mt.group(1).split(',')) if mt else ''
            ml = re.search(r'^title:\s*(.+)$', fm, re.M)
            title = ml.group(1).strip().strip('"\'') if ml else ''
            for field in (tags, title, os.path.basename(p)):
                for s in extract(field):
                    name2notes[s].add(rel)
        desc = '全库本地笔记的 标签 / 标题 / 文件名（不含正文）'
    elif scope == 'recent-body':
        # 正文只取《》书名号专名（正文的 "" / 「」 多为强调与口语，噪声极高）
        book_re = re.compile(r'《([^《》\n]{2,12})》')
        allf = [(p, os.path.getmtime(p), rel) for rel, p in iter_files()]
        allf.sort(key=lambda x: -x[1])
        rels = []
        for p, _, rel in allf[:recent_n]:
            rels.append(rel)
            txt = open(p, encoding='utf-8').read()
            body = txt.split('---', 2)[2] if txt.startswith('---') and txt.count('---') >= 2 else txt
            for m in book_re.finditer(body):
                s = m.group(1).strip()
                if CN.search(s):
                    name2notes[s].add(rel)
        desc = f'最近 {len(rels)} 篇笔记（按修改时间）正文的《》书名号专名'
    else:
        raise SystemExit('unknown scope')
    return name2notes, len(rels), desc, rels


def context_in(rel, word, scope):
    p = os.path.join(VAULT, rel)
    txt = open(p, encoding='utf-8').read()
    if scope == 'recent-body':
        txt = txt.split('---', 2)[2] if txt.startswith('---') and txt.count('---') >= 2 else txt
    for ln in txt.splitlines():
        idx = ln.find(word)
        if idx >= 0:
            s, e = max(0, idx - 50), min(len(ln), idx + len(word) + 50)
            return ('…' if s > 0 else '') + ln[s:e].strip().replace(word, f'**{word}**') + ('…' if e < len(ln) else '')
    return ''


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--scope', choices=['full-meta', 'recent-body'], required=True)
    ap.add_argument('--recent-n', type=int, default=40)
    args = ap.parse_args()

    name2notes, n_notes, desc, rels = collect(args.scope, args.recent_n)
    items = sorted(((len(ns), s) for s, ns in name2notes.items()), key=lambda x: (-x[0], x[1]))

    # F1 写法漂移：低频 vs 高频，编辑距离<=1 / 同音 / 归一化后相同
    drift = []
    for n1, s1 in items:
        if n1 > 3:
            continue
        for n2, s2 in items:
            if n2 <= n1 or n2 < 2 or s1 == s2:
                continue
            if abs(len(s1) - len(s2)) > 1:
                continue
            d = edit_distance(s1, s2)
            same_py = py(s1) == py(s2)
            same_norm = norm(s1) == norm(s2)
            if d == 1 or same_py or same_norm:
                kind = '标点/空格差异' if same_norm else ('同音异形' if same_py else '1字之差')
                drift.append({'low': s1, 'low_n': n1, 'high': s2, 'high_n': n2,
                              'kind': kind, 'ed': d,
                              'low_rel': sorted(name2notes[s1])[0],
                              'high_rel': sorted(name2notes[s2])[0]})
                break
    singles = sorted(s for s, ns in name2notes.items() if len(ns) == 1)

    tag = '全库三处' if args.scope == 'full-meta' else '最近正文'
    lines = [
        f'# 方法 F · 专名定点抽取与共现比对（{tag}）', '',
        f'> 范围：{desc}；笔记 {n_notes} 篇，抽到专名 {len(name2notes)} 个。',
        '> 来源：《》「」"" 内中文专名。以全库/本篇共现为线索，找写法漂移与单次专名。',
        '> 命中只是高亮线索、绝不自动替换，由 AI 结合语境/联网核查官方写法后定向。', '',
        '## F1 写法漂移（低频写法 vs 高频写法）', '',
    ]
    if not drift:
        lines.append('无写法漂移命中。')
    else:
        lines.append('| 低频写法 | 篇数 | 高频写法 | 篇数 | 类型 | 低频上下文 |')
        lines.append('|---|---:|---|---:|---|---|')
        for d in drift:
            ctx = context_in(d['low_rel'], d['low'], args.scope).replace('|', '\\|')[:100]
            lines.append(f'| `{d["low"]}` | {d["low_n"]} | `{d["high"]}` | {d["high_n"]} | {d["kind"]} | {ctx} |')
    lines += ['', '## F2 仅出现 1 篇的专名（供 AI 逐个人工/联网判读）', '']
    lines.append('、'.join(f'`{s}`' for s in singles) if singles else '无')

    out = REPORTS / f'方法F_专名_{tag}.md'
    out.write_text('\n'.join(lines), encoding='utf-8')
    (REPORTS / f'方法F_专名_{tag}.json').write_text(
        json.dumps({'scope': args.scope, 'notes': n_notes, 'name_count': len(name2notes),
                    'drift': drift, 'singles': singles}, ensure_ascii=False, indent=2),
        encoding='utf-8')
    print(f'方法F（{tag}）：专名 {len(name2notes)} 个，写法漂移 {len(drift)} 组，单次专名 {len(singles)} 个 → {out.name}')
    print('仅高亮线索、未改动任何笔记。')


if __name__ == '__main__':
    main()
