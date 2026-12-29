"""方法 C：中文同音定向检测（2026-12-28 用户要求，步骤3-C）。

思路：不做全量中文 n-gram（跨词边界会炸出上千条伪同音碎片），而是加「概念锚点」约束——
只提取被当作概念/专名使用的中文串（带术语后缀如 理论/模型/框架/系统…，或被引号书名号包裹），
再找「同音不同形」的并列写法，即「篇内同音异文并存」。

命中只是高亮线索，绝不自动替换、绝不改动任何笔记；由 AI 结合上下文语义定向，
禁用「篇内频次多数派」（错写常占多数会反向改错）。

用法：
  python -X utf8 cn_method_c.py --live           # 实时读当前磁盘（推荐，避免过期快照）
  python -X utf8 cn_method_c.py --batch <批次号>  # 读指定批次快照
"""
import argparse
import collections
import json
import pathlib
import re

from pypinyin import lazy_pinyin, Style

HERE = pathlib.Path(__file__).parent
DATA = HERE / 'data'
REPORTS = HERE / 'reports'
TABLE = HERE / 'spellcheck' / 'layers' / 'homophone_puns.tsv'
GETNOTE_CFG = pathlib.Path.home() / '.getnote' / 'config.json'
VAULT = pathlib.Path(json.load(open(GETNOTE_CFG, encoding='utf-8'))['paths']['vault'])
MANIFEST = VAULT / '.getnote_sync' / 'incremental_manifest.json'

CN_RE = re.compile(r'[\u4e00-\u9fff]+')
# 概念锚点后缀：这些结尾的中文串通常是「被当作一个概念/术语来用」的词，而非跨词边界碎片
SUFFIXES = ['理论', '模型', '框架', '系统', '协议', '定律', '效应', '算法', '工具',
            '平台', '计划', '模式', '机制', '架构', '引擎', '助手', '浏览器',
            '智能', '基础', '方案', '策略', '方法', '概念', '原则', '范式']
QUOTE_RE = re.compile(r'[《「"]([\u4e00-\u9fff]{2,8})[》」"]')


def py(s):
    return tuple(lazy_pinyin(s, style=Style.NORMAL))


def load_live_notes():
    m = json.load(open(MANIFEST, encoding='utf-8'))
    notes = {}
    for rel in m.get('notes', []):
        p = VAULT / rel
        if not p.exists():
            continue
        txt = p.read_text(encoding='utf-8')
        parts = txt.split('---', 2)
        fm = parts[1] if txt.startswith('---') and len(parts) >= 3 else ''
        body = parts[2] if len(parts) >= 3 else txt
        mt = re.search(r'^tags:\s*\[(.*?)\]', fm, re.M | re.S)
        tags = [x.strip().strip('"\'') for x in mt.group(1).split(',') if x.strip()] if mt else []
        ml = re.search(r'^title:\s*(.+)$', fm, re.M)
        title = ml.group(1).strip().strip('"\'') if ml else ''
        notes[rel] = {'tags': tags, 'title': title, 'body': body, 'filename': p.name}
    return notes


def concept_terms(text):
    """提取概念锚点中文串 → 命中次数。"""
    c = collections.Counter()
    for q in QUOTE_RE.findall(text):
        c[q] += 1
    for seg in CN_RE.findall(text):
        for suf in SUFFIXES:
            for m in re.finditer(r'([\u4e00-\u9fff]{1,5}' + re.escape(suf) + r')', seg):
                w = m.group(1)
                if 2 <= len(w) <= 7:
                    c[w] += 1
    return c


def load_hint_table():
    table = {}
    if not TABLE.exists():
        return table
    for line in TABLE.read_text(encoding='utf-8').splitlines():
        if not line or line.startswith('#'):
            continue
        parts = line.split('\t')
        if len(parts) >= 3:
            table[parts[0].strip()] = (parts[1].strip(), parts[2].strip(), parts[3].strip() if len(parts) > 3 else '')
    return table


def context_of(text, word, window=70):
    for ln in text.splitlines():
        idx = ln.find(word)
        if idx >= 0:
            s = max(0, idx - window)
            e = min(len(ln), idx + len(word) + window)
            frag = ln[s:e].strip()
            return ('…' if s > 0 else '') + frag.replace(word, f'**{word}**') + ('…' if e < len(ln) else '')
    return ''


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--batch', default=None)
    ap.add_argument('--live', action='store_true')
    args = ap.parse_args()

    if args.live:
        notes = load_live_notes()
        batch = 'LIVE'
        source = f'当前 Vault 磁盘实时读取（{VAULT}）'
    else:
        batch = args.batch
        if not batch:
            fs = sorted(DATA.glob('batch_*_notes.json'))
            if not fs:
                raise SystemExit('尚无批次数据')
            batch = fs[-1].name[len('batch_'):-len('_notes.json')]
        notes = json.load(open(DATA / f'batch_{batch}_notes.json', encoding='utf-8'))
        source = f'批次快照 data/batch_{batch}_notes.json（冻结于同步时刻）'

    hint = load_hint_table()
    hits = []
    for rel, d in notes.items():
        body = d.get('body', '')
        title = d.get('title', '')
        tags = ' '.join(d.get('tags', []))
        fields = {'正文': body, '标题': title, '标签': tags}
        c = concept_terms(body + ' ' + title + ' ' + tags)
        bypy = collections.defaultdict(set)
        for w in c:
            bypy[py(w)].add(w)
        for p, ws in bypy.items():
            if len(ws) < 2:
                continue
            for w in sorted(ws):
                # 若命中提示表，标注建议核对写法
                clue = hint.get(w)
                hits.append({
                    'rel': rel, 'pinyin': ' '.join(p), 'variants': sorted(ws),
                    'counts': {x: c[x] for x in sorted(ws)},
                    'hit_word': w, 'suggest': clue[0] if clue else '',
                    'kind': clue[1] if clue else '同音异文（概念锚点）',
                    'clue': clue[2] if clue else '',
                    'context': context_of(body + '\n' + title, w),
                })

    lines = [
        f'# 方法 C · 中文同音定向检测（批次 {batch}）', '',
        f'> 数据来源：{source}。笔记 {len(notes)} 篇。',
        '> 只扫「概念锚点」中文串（带 理论/模型/框架… 后缀或引号书名号包裹），找**同音不同形**的并列写法，',
        '> 过滤跨词边界碎片。命中只是高亮线索、绝不自动替换，由 AI 结合上下文语义定向，禁用篇内频次多数派。', '',
        '## 同音异文并存（按篇聚合）', '',
    ]
    # 按 (rel, pinyin) 聚合，避免同一组重复多行
    seen = set()
    grouped = []
    for h in hits:
        key = (h['rel'], h['pinyin'])
        if key in seen:
            continue
        seen.add(key)
        grouped.append(h)
    if not grouped:
        lines.append('本批无同音异文并存命中。')
    else:
        for i, h in enumerate(grouped, 1):
            vs = ' / '.join(f'`{v}`×{h["counts"][v]}' for v in h['variants'])
            lines.append(f'**{i}. 拼音 `{h["pinyin"]}`：{vs}** · `{h["rel"]}`')
            if h['suggest']:
                lines.append(f'   - 提示表核对：`{h["hit_word"]}` → `{h["suggest"]}`（{h["kind"]}）；{h["clue"]}')
            for v in h['variants']:
                ctx = context_of(notes[h['rel']].get('body', '') + '\n' + notes[h['rel']].get('title', ''), v)
                if ctx:
                    lines.append(f'   - `{v}` 上下文：{ctx}')
            lines.append('')
    lines += ['---', '', '> 逐条核对结论由 AI 语义审核给出；确认为错写后按实际位置写 type，走正常确认门禁。']

    (REPORTS / f'方法C_中文同音_{batch}.md').write_text('\n'.join(lines), encoding='utf-8')
    (REPORTS / f'方法C_中文同音_{batch}.json').write_text(
        json.dumps({'batch': batch, 'notes': len(notes), 'hits': grouped}, ensure_ascii=False, indent=2),
        encoding='utf-8')
    print(f'方法C中文同音检测：{len(grouped)} 组同音异文并存 → reports/方法C_中文同音_{batch}.md')
    print('仅高亮线索、未改动任何笔记。')


if __name__ == '__main__':
    main()
