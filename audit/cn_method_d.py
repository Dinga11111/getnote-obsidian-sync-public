"""方法 D：中文形近字定向检测（2026-12-28 用户要求，步骤3-D）。

用现成 spellcheck/shape_similar.json（51 组形近字），只扫「概念锚点」中文串
（带 理论/模型/框架… 后缀或引号书名号包裹），若某个概念词本身不在中文词表，
而替换其中一个形近字后成为词表内合法词，则报为形近错写线索。

适用边界：形近字错写多来自 OCR / 手打，本库以 ASR 语音转写为主，命中通常很少（≈0）。
命中只是高亮线索、绝不自动替换、绝不改动任何笔记，由 AI 结合上下文语义定向。

用法：
  python -X utf8 cn_method_d.py --live           # 实时读当前磁盘
  python -X utf8 cn_method_d.py --batch <批次号>  # 读指定批次快照
"""
import argparse
import collections
import glob
import json
import pathlib
import re

HERE = pathlib.Path(__file__).parent
DATA = HERE / 'data'
REPORTS = HERE / 'reports'
SHAPE = HERE / 'spellcheck' / 'shape_similar.json'
ZH_DICT = HERE / 'spellcheck' / 'layers' / 'layer1_general_zh.txt'
GETNOTE_CFG = pathlib.Path.home() / '.getnote' / 'config.json'
VAULT = pathlib.Path(json.load(open(GETNOTE_CFG, encoding='utf-8'))['paths']['vault'])
MANIFEST = VAULT / '.getnote_sync' / 'incremental_manifest.json'

CN_RE = re.compile(r'[\u4e00-\u9fff]+')
SUFFIXES = ['理论', '模型', '框架', '系统', '协议', '定律', '效应', '算法', '工具',
            '平台', '计划', '模式', '机制', '架构', '引擎', '助手', '浏览器',
            '智能', '基础', '方案', '策略', '方法', '概念', '原则', '范式']
QUOTE_RE = re.compile(r'[《「"]([\u4e00-\u9fff]{2,8})[》」"]')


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


def load_all_batch_notes():
    out = {}
    for f in sorted(DATA.glob('batch_*_notes.json')):
        if '_tag_' in f.name:
            continue
        for rel, o in json.load(open(f, encoding='utf-8')).items():
            out[rel] = o
    return out


def concepts(text):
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


def context_of(text, word, window=60):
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
    ap.add_argument('--all', action='store_true', help='扫全部近期批次并集（测试用）')
    args = ap.parse_args()

    if args.live:
        notes, batch = load_live_notes(), 'LIVE'
        source = f'当前 Vault 磁盘实时读取（{VAULT}）'
    elif args.all:
        notes, batch = load_all_batch_notes(), 'ALL'
        source = '全部近期批次并集（去重）'
    else:
        batch = args.batch
        if not batch:
            fs = sorted(DATA.glob('batch_*_notes.json'))
            batch = fs[-1].name[len('batch_'):-len('_notes.json')]
        notes = json.load(open(DATA / f'batch_{batch}_notes.json', encoding='utf-8'))
        source = f'批次快照 data/batch_{batch}_notes.json'

    groups = json.load(open(SHAPE, encoding='utf-8'))['groups']
    ch2grp = {c: g for g in groups for c in g}
    zh = set(l.strip() for l in open(ZH_DICT, encoding='utf-8'))

    hits = []
    for rel, d in notes.items():
        text = d.get('body', '') + '\n' + d.get('title', '') + '\n' + ' '.join(d.get('tags', []))
        for w in concepts(text):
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
                        hits.append({
                            'rel': rel, 'wrong': w, 'suggest': w2,
                            'pos': i, 'orig_char': ch, 'alt_char': alt,
                            'context': context_of(d.get('body', '') + '\n' + d.get('title', ''), w),
                        })
    # 去重 (rel, wrong, suggest)
    seen = set(); uniq = []
    for h in hits:
        k = (h['rel'], h['wrong'], h['suggest'])
        if k not in seen:
            seen.add(k); uniq.append(h)

    lines = [
        f'# 方法 D · 中文形近字定向检测（批次 {batch}）', '',
        f'> 数据来源：{source}。笔记 {len(notes)} 篇，形近字组 {len(groups)} 组。',
        '> 只扫「概念锚点」中文串（带 理论/模型/框架… 后缀或引号书名号包裹），',
        '> 若词表外概念词替换一个形近字后成为词表内合法词，则报为线索。',
        '> 适用边界：形近字多来自 OCR/手打，本库以 ASR 转写为主，命中通常≈0；',
        '> 命中只作高亮线索、绝不自动替换，由 AI 结合上下文定向。', '',
        '## 形近字候选', '',
    ]
    if not uniq:
        lines.append('本批无形近字候选命中。')
    else:
        for i, h in enumerate(uniq, 1):
            lines.append(f'**{i}. `{h["wrong"]}` → 核对 `{h["suggest"]}`**（`{h["orig_char"]}` / `{h["alt_char"]}` 形近）· `{h["rel"]}`')
            lines.append(f'   - 上下文：{h["context"]}')
            lines.append('')
    (REPORTS / f'方法D_中文形近_{batch}.md').write_text('\n'.join(lines), encoding='utf-8')
    (REPORTS / f'方法D_中文形近_{batch}.json').write_text(
        json.dumps({'batch': batch, 'notes': len(notes), 'hits': uniq}, ensure_ascii=False, indent=2),
        encoding='utf-8')
    print(f'方法D中文形近检测：{len(uniq)} 条候选 → reports/方法D_中文形近_{batch}.md')
    print('仅高亮线索、未改动任何笔记。')


if __name__ == '__main__':
    main()
