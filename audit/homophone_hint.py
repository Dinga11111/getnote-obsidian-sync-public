"""同音词 / 谐音梗命中高亮（2026-12-28 用户要求，步骤2）。

读 spellcheck/layers/homophone_puns.tsv，扫某批次每篇笔记的 tag/body/title/filename 四处，
命中「疑似错写形态」即在上下文原句里高亮，产出 reports/同音谐音提示_<批次>.md/.json
供 AI 在语义审核环节复核上下文。

铁律：只产出高亮线索清单，绝不自动替换、绝不改动任何笔记、绝不写 changes/approved。
命中绝大多数可能是正常词或需语境定向，禁用「篇内频次多数派」。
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
TABLE = HERE / 'spellcheck' / 'layers' / 'homophone_puns.tsv'
EN_TABLE = HERE / 'spellcheck' / 'layers' / 'en_hints.tsv'
GETNOTE_CFG = pathlib.Path.home() / '.getnote' / 'config.json'
VAULT = pathlib.Path(json.load(open(GETNOTE_CFG, encoding='utf-8'))['paths']['vault'])
MANIFEST = VAULT / '.getnote_sync' / 'incremental_manifest.json'
WHERE_ZH = {'tag': '标签', 'body': '正文', 'title': '标题', 'filename': '文件名'}


def load_live_notes():
    """实时从当前 Vault 磁盘读 manifest 里的笔记，避免读过期批次快照造成假阳性。"""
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
        tags = []
        title = ''
        mt = re.search(r'^tags:\s*\[(.*?)\]', fm, re.M | re.S)
        if mt:
            tags = [x.strip().strip('"\'') for x in mt.group(1).split(',') if x.strip()]
        else:
            for line in fm.splitlines():
                if line.strip().startswith('- '):
                    tags.append(line.strip()[2:].strip().strip('"\''))
        ml = re.search(r'^title:\s*(.+)$', fm, re.M)
        if ml:
            title = ml.group(1).strip().strip('"\'')
        notes[rel] = {'tags': tags, 'title': title, 'body': body, 'filename': p.name}
    return notes


def _load_rows(path):
    rows = []
    if not path.exists():
        return rows
    for line in path.read_text(encoding='utf-8').splitlines():
        if not line or line.startswith('#'):
            continue
        parts = line.split('\t')
        if len(parts) < 3:
            continue
        rows.append({
            'wrong': parts[0].strip(),
            'suggest': parts[1].strip(),
            'kind': parts[2].strip(),
            'clue': parts[3].strip() if len(parts) > 3 else '',
            'src': parts[4].strip() if len(parts) > 4 else '',
            'exclude_prev': parts[5].strip() if len(parts) > 5 else '',
        })
    return rows


def load_table():
    """中文提示表（子串匹配；exclude_prev 为命中前一字排除集）。"""
    return _load_rows(TABLE)


def load_en_table():
    """英文提示表（整词匹配 + 忽略大小写）。"""
    return _load_rows(EN_TABLE)


def latest_batch():
    files = sorted(DATA.glob('batch_*_notes.json'))
    if not files:
        raise SystemExit('尚无批次数据，请先运行 init。')
    return files[-1].name[len('batch_'):-len('_notes.json')]


def count_hits(text, word, exclude_prev=''):
    """中文子串命中计数；命中前一字在 exclude_prev 内则不计。"""
    if not word:
        return 0
    bad = set(exclude_prev or '')
    n = 0
    start = 0
    while True:
        i = text.find(word, start)
        if i < 0:
            break
        if not (bad and i > 0 and text[i - 1] in bad):
            n += 1
        start = i + len(word)
    return n


def highlight(line, word, exclude_prev=''):
    """只给未被排除的命中加 ** 高亮（避免把正确写法误高亮）。"""
    if not word:
        return line
    bad = set(exclude_prev or '')
    out = []
    start = 0
    while True:
        i = line.find(word, start)
        if i < 0:
            out.append(line[start:])
            break
        if bad and i > 0 and line[i - 1] in bad:
            out.append(line[start:i + len(word)])
        else:
            out.append(line[start:i] + f'**{word}**')
        start = i + len(word)
    return ''.join(out)


def _en_re(word):
    return re.compile(r'(?<![A-Za-z0-9])' + re.escape(word) + r'(?![A-Za-z0-9])', re.IGNORECASE)


def count_en_hits(text, word):
    """英文提示表命中计数：整词匹配（前后非字母数字）+ 忽略大小写。"""
    if not word:
        return 0
    return len(_en_re(word).findall(text))


def highlight_en(line, word):
    if not word:
        return line
    return _en_re(word).sub(lambda m: f'**{m.group(0)}**', line)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--batch', default=None, help='批次号，默认最新（与 --live 互斥）')
    ap.add_argument('--live', action='store_true', help='实时读当前磁盘快照（避免过期批次快照假阳性）')
    args = ap.parse_args()

    if args.live:
        notes = load_live_notes()
        batch = 'LIVE'
        source = f'当前 Vault 磁盘实时读取（{VAULT}），反映最新落盘状态'
    else:
        batch = args.batch or latest_batch()
        notes = json.load(open(DATA / f'batch_{batch}_notes.json', encoding='utf-8'))
        source = f'批次快照 data/batch_{batch}_notes.json（冻结于同步时刻，可能含此后已修正的旧标签）'
    table = load_table()
    hits = []
    for rel, d in notes.items():
        fields = {
            'tag': ' '.join(d.get('tags', [])),
            'body': d.get('body', ''),
            'title': d.get('title', ''),
            'filename': d.get('filename', ''),
        }
        for r in table:
            w = r['wrong']
            if not w:
                continue
            ex = r.get('exclude_prev', '')
            for where, text in fields.items():
                cnt = count_hits(text, w, ex)
                if not cnt:
                    continue
                # 取命中所在原句/上下文（正文按行，其他字段整段）
                if where == 'body':
                    ctx_lines = [ln.strip()[:180] for ln in text.splitlines() if count_hits(ln, w, ex)]
                else:
                    ctx_lines = [text.strip()[:180]]
                ctx = ctx_lines[0] if ctx_lines else ''
                hits.append({
                    'rel': rel, 'where': where, 'wrong': w,
                    'suggest': r['suggest'], 'kind': r['kind'],
                    'clue': r['clue'], 'src': r['src'],
                    'count': cnt, 'context': highlight(ctx, w, ex),
                })

    hits.sort(key=lambda x: (x['wrong'], x['where'], x['rel']))
    agg = collections.Counter(h['wrong'] for h in hits)

    lines = [
        f'# 同音词 / 谐音梗命中高亮（批次 {batch}）', '',
        f'> 数据来源：{source}。',
        f'> 笔记 {len(notes)} 篇，提示表 {len(table)} 条。扫 tag/body/title/filename 四处，命中即高亮供 AI 复核上下文。',
        '> **只作高亮线索、绝不自动替换**：命中词绝大多数可能是正常词或需语境定向，请结合紧邻解释句判断，',
        '> 禁用「篇内频次多数派」（错写常占多数会反向改错）。确认为错写后按实际位置写 type，走正常确认门禁。', '',
        '## 命中一览', '',
        '| 疑似错写 | 建议核对为 | 类型 | 命中处数 |',
        '|---|---|---|---:|',
    ]
    for w, n in agg.most_common():
        sug = next(h['suggest'] for h in hits if h['wrong'] == w)
        kind = next(h['kind'] for h in hits if h['wrong'] == w)
        lines.append(f'| `{w}` | {sug} | {kind} | {n} |')
    lines += ['', '## 逐条高亮上下文', '']
    if not hits:
        lines.append('本批无命中。')
    else:
        for i, h in enumerate(hits, 1):
            lines.append(f'**{i}. `{h["wrong"]}` → 核对 `{h["suggest"]}`（{h["kind"]}）** · {WHERE_ZH[h["where"]]} ×{h["count"]} · `{h["rel"]}`')
            lines.append(f'   - 判别线索：{h["clue"]}')
            lines.append(f'   - 上下文：{h["context"]}')
            lines.append('')

    (REPORTS / f'同音谐音提示_{batch}.md').write_text('\n'.join(lines), encoding='utf-8')
    (REPORTS / f'同音谐音提示_{batch}.json').write_text(
        json.dumps({'batch': batch, 'notes': len(notes), 'table': len(table), 'hits': hits},
                   ensure_ascii=False, indent=2), encoding='utf-8')
    print(f'同音/谐音命中高亮：{len(hits)} 处（{len(agg)} 个词）→ reports/同音谐音提示_{batch}.md')
    print('仅高亮线索、未改动任何笔记。')


if __name__ == '__main__':
    main()
