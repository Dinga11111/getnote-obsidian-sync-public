"""方法 D / F 宽口径兜底探查（2026-12-28 用户要求，对齐方法 C 宽口径口径）。

方法 C 宽口径 = 合并近期批次并集 + 中文词表 layer1_general_zh.txt 排除 + 共现降噪 + AI 逐条语义判读。
本脚本对 D、F 做同样放宽：

  D 宽口径（形近字）：放弃「概念锚点」硬约束，改扫全量中文 2-4 字滑窗；
    词表外候选串 w，若替换一个形近字后成为词表内合法词 w2，报为可疑（w→w2），按篇数/次数聚合降噪。
  F 宽口径（专名）：放弃「正文只取《》」硬约束，恢复《》「」"" 全引号专名，
    并额外把「词表外、跨≥2 篇共现的 2-6 字中文串」当作疑似专名候选，
    找 F1 写法漂移（编辑距离≤1/同音/标点归一化）与 F2 低频专名。

命中只是高亮线索、绝不自动替换、绝不改动任何笔记，由 AI 结合上下文语义定向，
禁用「篇内频次多数派」，逐条列出交用户确认。

用法：
  python -X utf8 cn_wide_probe.py --stat          # 只看数据量级
  python -X utf8 cn_wide_probe.py                 # 生成 D / F 宽口径报告
"""
import argparse
import collections
import json
import os
import pathlib
import re
import sys

from pypinyin import lazy_pinyin, Style

HERE = pathlib.Path(__file__).parent
DATA = HERE / 'data'
REPORTS = HERE / 'reports'
SHAPE = HERE / 'spellcheck' / 'shape_similar.json'
ZH_DICT = HERE / 'spellcheck' / 'layers' / 'layer1_general_zh.txt'
GETNOTE_CFG = pathlib.Path.home() / '.getnote' / 'config.json'
VAULT = pathlib.Path(json.load(open(GETNOTE_CFG, encoding='utf-8'))['paths']['vault'])

CN = re.compile(r'[\u4e00-\u9fff]+')
QUOTE = re.compile(r'[《「"]([^《》「」"\n]{2,16})[》」"]')
PUNCT = re.compile(r'[：:·\s！!？?，,。、\-—《》「」"\'（）()\[\]]')


def load_batch_notes():
    """合并全部近期批次并集（去重 by rel，取最新批次版本）。"""
    out = {}
    for f in sorted(DATA.glob('batch_*_notes.json')):
        if '_tag_' in f.name:
            continue
        for rel, o in json.load(open(f, encoding='utf-8')).items():
            out[rel] = o
    return out


def load_vault_notes(recent=None, meta_only=False):
    """实时读磁盘。recent=按修改时间取最近 N 篇；meta_only=只读 tag/title/filename。"""
    files = []
    for root, _, fs in os.walk(VAULT):
        if '.obsidian' in root or '.getnote_sync' in root:
            continue
        for fn in fs:
            if fn.endswith('.md'):
                p = os.path.join(root, fn)
                files.append((os.path.getmtime(p), os.path.relpath(p, VAULT), p, fn))
    if recent:
        files.sort(key=lambda x: -x[0])
        files = files[:recent]
    out = {}
    for _, rel, p, fn in files:
        txt = open(p, encoding='utf-8').read()
        parts = txt.split('---', 2)
        fm = parts[1] if txt.startswith('---') and len(parts) >= 3 else ''
        body = parts[2] if len(parts) >= 3 else txt
        mt = re.search(r'^tags:\s*\[(.*?)\]', fm, re.M | re.S)
        tags = [x.strip().strip('"\'') for x in mt.group(1).split(',') if x.strip()] if mt else []
        ml = re.search(r'^title:\s*(.+)$', fm, re.M)
        title = ml.group(1).strip().strip('"\'') if ml else ''
        out[rel] = {'tags': tags, 'title': title, 'body': '' if meta_only else body, 'filename': fn}
    return out


def full_text(o):
    return o.get('body', '') + '\n' + o.get('title', '') + '\n' + ' '.join(o.get('tags', []))


def context_of(text, word, window=60):
    for ln in text.splitlines():
        idx = ln.find(word)
        if idx >= 0:
            s, e = max(0, idx - window), min(len(ln), idx + len(word) + window)
            frag = ln[s:e].strip()
            return ('…' if s > 0 else '') + frag.replace(word, f'**{word}**') + ('…' if e < len(ln) else '')
    return ''


def py(s):
    return tuple(lazy_pinyin(s, style=Style.NORMAL))


def norm(s):
    return PUNCT.sub('', s)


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


def wide_d(notes, zh, ch2grp, min_notes=1, lengths=(4, 5, 6)):
    """D 宽口径：全量 4-6 字长串滑窗，词表外 + 形近单字替换后入词表。

    对齐方法 C 宽口径经验：2-3 字短窗会炸出跨词边界伪形近（大模→大漠/法论→法伦），
    长串（≥4字）偶然形近替换成合法词的概率极低，剩下的多为可读短语，可逐条判读。
    """
    cand = collections.defaultdict(lambda: {'notes': set(), 'count': 0, 'ctx': ''})
    for rel, o in notes.items():
        text = full_text(o)
        for seg in CN.findall(text):
            for L in lengths:
                for k in range(len(seg) - L + 1):
                    w = seg[k:k + L]
                    if w in zh:
                        continue
                    for i, ch in enumerate(w):
                        if ch not in ch2grp:
                            continue
                        for alt in ch2grp[ch]:
                            if alt == ch:
                                continue
                            w2 = w[:i] + alt + w[i + 1:]
                            if w2 in zh:
                                key = (w, w2, ch, alt)
                                c = cand[key]
                                c['notes'].add(rel)
                                c['count'] += 1
                                if not c['ctx']:
                                    c['ctx'] = context_of(text, w)
    rows = []
    for (w, w2, ch, alt), c in cand.items():
        rows.append({'wrong': w, 'suggest': w2, 'orig': ch, 'alt': alt,
                     'notes': sorted(c['notes']), 'n_notes': len(c['notes']),
                     'count': c['count'], 'ctx': c['ctx']})
    rows.sort(key=lambda x: (-x['n_notes'], -x['count'], x['wrong']))
    return rows, [r for r in rows if r['n_notes'] >= min_notes]


def wild_keys(s):
    """编辑距离≤1 检索用：删除每一位后的通配键。"""
    return [s[:i] + '*' + s[i + 1:] for i in range(len(s))] + [s + '*']


def wide_f(notes, zh, min_notes=3):
    """F 宽口径：全引号专名 + 词表外跨≥min_notes 篇共现串，分桶找写法漂移与低频专名。

    F1 分桶索引（避免 O(N²)）：
      - 同音桶 py(s)：同音异形
      - 归一化桶 norm(s)：标点/空格差异
      - 通配桶 wild_keys(s)：编辑距离≤1（1字之差）
    高频「标准名」只取 词表内合法词 或 引号内高频专名，避免两个词表外碎片互相误报。
    """
    name2notes = collections.defaultdict(set)
    name_ctx = {}
    quoted = set()
    raw_ngram = collections.defaultdict(set)
    for rel, o in notes.items():
        text = full_text(o)
        for m in QUOTE.finditer(text):
            s = norm(m.group(1).strip())
            if 3 <= len(s) <= 14 and CN.search(s):
                name2notes[s].add(rel)
                quoted.add(s)
                name_ctx.setdefault(s, context_of(text, m.group(1).strip()))
        # 词表外 3-8 字长串（对齐方法C宽口径：短串跨词边界碎片太多）
        for seg in CN.findall(text):
            for L in (3, 4, 5, 6, 7, 8):
                for k in range(len(seg) - L + 1):
                    w = seg[k:k + L]
                    if w not in zh:
                        raw_ngram[w].add(rel)
    for w, ns in raw_ngram.items():
        if len(ns) >= min_notes:
            name2notes[w] |= ns
            if w not in name_ctx:
                for rel in sorted(ns):
                    name_ctx[w] = context_of(full_text(notes[rel]), w)
                    if name_ctx[w]:
                        break

    # 可信高频标准名：词表内合法词 或 引号内专名 或 跨≥3篇共现串，长度≥3
    # （正确专名如「监狱来的妈妈」未必在通用词表，故纳入跨篇高频串）
    standards = {s for s, ns in name2notes.items()
                 if len(s) >= 3 and len(ns) >= 2 and (s in zh or s in quoted or len(ns) >= 3)}
    # 建三个高频标准名索引
    by_py = collections.defaultdict(list)
    by_norm = collections.defaultdict(list)
    by_wild = collections.defaultdict(list)
    for s in standards:
        by_py[py(s)].append(s)
        by_norm[norm(s)].append(s)
        for wk in wild_keys(s):
            by_wild[wk].append(s)

    drift = []
    seen_pairs = set()
    for s1, ns1 in name2notes.items():
        n1 = len(ns1)
        if len(s1) < 3 or n1 > 3 or s1 in standards:
            continue
        cands = {}  # high -> kind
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
                          'kind': kind, 'low_rel': sorted(ns1)[0],
                          'high_rel': sorted(name2notes[s2])[0],
                          'ctx': name_ctx.get(s1, '')})
    drift.sort(key=lambda d: (d['kind'], -d['high_n'], d['low']))

    # F2：只列引号内单次专名，标注是否词表外（词表外更可疑）
    singles = sorted(s for s in quoted if len(name2notes[s]) == 1)
    return {'name_count': len(name2notes), 'drift': drift, 'singles': singles,
            'singles_out_of_dict': [s for s in singles if s not in zh],
            'cross_ngram': sum(1 for w, ns in raw_ngram.items() if len(ns) >= min_notes)}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--source', choices=['batch', 'vault', 'recent'], default='recent')
    ap.add_argument('--recent', type=int, default=40, help='--source recent 时取最近 N 篇（按修改时间）')
    ap.add_argument('--meta-only', action='store_true', help='只读 tag/title/filename，不读正文')
    ap.add_argument('--stat', action='store_true')
    ap.add_argument('--min-notes', type=int, default=3)
    args = ap.parse_args()

    zh = set(l.strip() for l in open(ZH_DICT, encoding='utf-8') if l.strip())
    groups = json.load(open(SHAPE, encoding='utf-8'))['groups']
    ch2grp = {c: g for g in groups for c in g}
    if args.source == 'batch':
        notes = load_batch_notes()
        tag = '近期批次并集'
    elif args.source == 'vault':
        notes = load_vault_notes(meta_only=args.meta_only)
        tag = '全库实时' + ('·仅元数据' if args.meta_only else '')
    else:
        notes = load_vault_notes(recent=args.recent, meta_only=args.meta_only)
        tag = f'实时最近{len(notes)}篇' + ('·仅元数据' if args.meta_only else '')
    print(f'数据源={tag} 笔记={len(notes)} 中文词表={len(zh)} 形近字组={len(groups)}')

    d_all, d_filt = wide_d(notes, zh, ch2grp, 2)  # D 候选本就不多，≥2篇全列
    f = wide_f(notes, zh, args.min_notes)
    print(f'[D宽口径] 候选总数={len(d_all)}  ≥2篇={len(d_filt)}')
    print(f'[F宽口径] 专名池={f["name_count"]}  词表外跨≥{args.min_notes}篇串={f["cross_ngram"]}  '
          f'F1写法漂移={len(f["drift"])}  F2引号单次={len(f["singles"])}（词表外{len(f["singles_out_of_dict"])}）')
    if args.stat:
        print('--- D TOP 25 (≥2篇) ---')
        for r in d_filt[:25]:
            print(f'  {r["n_notes"]}篇/{r["count"]}次  {r["wrong"]}→{r["suggest"]} ({r["orig"]}/{r["alt"]})')
        print('--- D TOP 25 (全量, 按篇数×次数) ---')
        for r in sorted(d_all, key=lambda x: (-x['n_notes'], -x['count']))[:25]:
            print(f'  {r["n_notes"]}篇/{r["count"]}次  {r["wrong"]}→{r["suggest"]}')
        print('--- F1 写法漂移 TOP 30 ---')
        for d in f['drift'][:30]:
            print(f'  {d["low"]}({d["low_n"]}) vs {d["high"]}({d["high_n"]}) [{d["kind"]}]')
        return

    # D 报告
    dlines = [
        f'# 方法 D · 宽口径形近字兜底探查（{tag}）', '',
        f'> 范围：{len(notes)} 篇；中文词表 {len(zh)} 条、形近字组 {len(groups)} 组。',
        '> 宽口径：放弃概念锚点，扫全量 2-4 字滑窗；词表外串替换一形近字后入词表即报线索，',
        f'> 按共现篇数降噪，本表列 ≥{args.min_notes} 篇共现者（共 {len(d_filt)} 条）。',
        '> 命中只是高亮线索、绝不自动替换，由 AI 结合上下文语义定向，禁用篇内频次多数派。', '',
        '## D 形近字候选（按共现篇数降序）', '',
    ]
    if not d_filt:
        dlines.append('无 ≥2 篇共现的形近字候选。')
    else:
        dlines.append('| 疑似错写 | 建议核对 | 形近字 | 篇数 | 次数 | 上下文 |')
        dlines.append('|---|---|---|---:|---:|---|')
        for r in d_filt:
            ctx = r['ctx'].replace('|', '\\|')[:110]
            dlines.append(f'| `{r["wrong"]}` | `{r["suggest"]}` | {r["orig"]}/{r["alt"]} | '
                          f'{r["n_notes"]} | {r["count"]} | {ctx} |')
    (REPORTS / '方法D_宽口径.md').write_text('\n'.join(dlines), encoding='utf-8')
    (REPORTS / '方法D_宽口径.json').write_text(
        json.dumps({'source': args.source, 'notes': len(notes), 'candidates': d_filt}, ensure_ascii=False, indent=2),
        encoding='utf-8')

    # F 报告
    flines = [
        f'# 方法 F · 宽口径专名兜底探查（{tag}）', '',
        f'> 范围：{len(notes)} 篇；专名池 {f["name_count"]} 个（全引号专名 + 词表外跨≥{args.min_notes}篇共现串 {f["cross_ngram"]} 个）。',
        '> 宽口径：放弃「正文只取《》」，恢复《》「」"" 全引号，并纳入词表外跨篇共现串；',
        '> 找 F1 写法漂移（编辑距离≤1/同音/标点差异）与 F2 仅 1 篇低频专名。',
        '> 命中只是高亮线索、绝不自动替换，由 AI 结合上下文/联网核查官方写法后定向。', '',
        f'## F1 写法漂移（{len(f["drift"])} 组）', '',
    ]
    if not f['drift']:
        flines.append('无写法漂移命中。')
    else:
        flines.append('| 低频写法 | 篇数 | 高频写法 | 篇数 | 类型 | 低频上下文 |')
        flines.append('|---|---:|---|---:|---|---|')
        for d in f['drift']:
            ctx = d['ctx'].replace('|', '\\|')[:100]
            flines.append(f'| `{d["low"]}` | {d["low_n"]} | `{d["high"]}` | {d["high_n"]} | '
                          f'{d["kind"]} | {ctx} |')
    flines += ['', f'## F2 引号内仅出现 1 篇的专名（{len(f["singles"])} 个，词表外 {len(f["singles_out_of_dict"])} 个更可疑）', '']
    flines.append('**词表外（优先核查）**：' + ('、'.join(f'`{s}`' for s in f['singles_out_of_dict']) if f['singles_out_of_dict'] else '无'))
    flines.append('')
    flines.append('**词表内（一般正确专名）**：' + ('、'.join(f'`{s}`' for s in f['singles'] if s in zh) if any(s in zh for s in f['singles']) else '无'))
    (REPORTS / '方法F_宽口径.md').write_text('\n'.join(flines), encoding='utf-8')
    (REPORTS / '方法F_宽口径.json').write_text(
        json.dumps({'source': args.source, 'notes': len(notes), **f}, ensure_ascii=False, indent=2),
        encoding='utf-8')
    print(f'已生成：方法D_宽口径.md（{len(d_filt)} 条）、方法F_宽口径.md（F1 {len(f["drift"])} 组 / F2 {len(f["singles"])} 个）')
    print('仅高亮线索、未改动任何笔记。')


if __name__ == '__main__':
    main()
