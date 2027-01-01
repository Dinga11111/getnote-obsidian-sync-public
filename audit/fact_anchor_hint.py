"""事实锚点预检（联网核验前处理，2026-12-31 新增；只读，不联网）。

从本批增量笔记（`data/batch_<批次>_notes.json` 快照）抽取「可联网核验的事实锚点」：
多词专名/人名短语、型号/版本短语、首字母大写或含数字的英文 token；同一 token 跨篇聚合成一条
（保留原大小写，附 `by_rel` 各篇位置/次数/上下文）；另收集笔记里已自注的转写自述行（建议不改）。
输出 `reports/事实锚点_<批次>.json/.md`，供 prep_review 合入审核包 F 段；
由 AI 在语义审核阶段对可疑锚点做 WebSearch 联网交叉核验（见 SKILL.md「事实锚点联网核验」）。

口径（沿用 2026-12-31 联网拷问实测方法，只取用得到的部分）：
  - 只统计 body 命中的锚点（标签行只作 where 分布展示；仅在标签出现的 token 不进 F 段，
    标签词表正常词太多，标签错写由 A/B/C 兜底）。
  - 纯小写英文词、URL 片段、常见通用词（SAFE/COMMON）不进候选；正常专名由 AI 判低即可。
  - 不判定对错、不联网、不改笔记、不写 changes/approved。

用法：
  python -X utf8 fact_anchor_hint.py --batch <批次号>
  python -X utf8 fact_anchor_hint.py            # 默认最新批次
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

URL = re.compile(r'https?://\S+')
PHRASE = re.compile(r"\b[A-Z][A-Za-z0-9.\-']*(?:\s+[A-Z][A-Za-z0-9.\-']*){1,2}\b")
MODEL = re.compile(r'\b[A-Za-z][A-Za-z0-9\-]*(?:\s+[A-Za-z0-9.\-]+){0,2}\s+\d+(?:\.\d+)+\b')
TOKEN = re.compile(r'[A-Za-z][A-Za-z0-9.\-]{1,}')
ZH = re.compile(r'[\u4e00-\u9fff]')
NOTE_MARK = re.compile(r'转写|ASR|误识|口误|听错|应为|拼写')

# 常见通用词/技术词（已是最常见正确写法，不进 F 候选；大小写不敏感）
SAFE = set(x.lower() for x in '''AI Agent Agents Claude Anthropic OpenAI ChatGPT GPT Codex Gemini Google DeepMind
Microsoft Meta Apple Amazon NVIDIA GitHub YouTube Bilibili Obsidian Notion Skill Skills Prompt Prompts Token Tokens
API App Apps Model Models Harness Code Workflow Creator Content Video Image Data LLM LLMs RAG SOP OKR KPI ROI CEO
CTO CFO The This That And For With From Your You Our We It In On Of To Is Are Was Be As At By Or An If Not No
Yes md png jpg jpeg com www http https html json csv pdf pptx docx txt exe zip mp3 mp4 mov URL URLS PDF PPT Excel
Word Markdown Python Java JavaScript Rust Go SQL SQLite Docker Linux Windows Mac macOS iOS Android Chrome Edge Safari
Firefox'''.split())
SAFE_PHRASE = {'claude code', 'ai agent', 'ai agents', 'open source', 'computer use', 'github copilot'}
# 常见普通英文词（句首大写也会命中，避免噪声）
COMMON = set(x.lower() for x in '''A An The This That These Those It Its He She They We You I His Her Their Our Your My
There Here Then Than When Where What Which Who How Why Because But And Or If So Not No Yes All Any Some Many More Most
Other Another Each Every Both Few Several Such Same Own Just Only Also Very Can Could Will Would Should May Might
Must Do Does Did Done Have Has Had Being Been Am Is Was Were Be To Of In On At By For With From About Into Through
During Before After Above Below Between Under Over Again Further Once Out Off Up Down Time Year Day New Old Good Bad
Big Small High Low Long Short More Less While Though Although Whether Within Without Because Since Until Unless'''.split())

WHERE_ORDER = ('body', 'title', 'filename', 'tag')
WHERE_CN = {'body': '正文', 'title': '标题', 'filename': '文件名', 'tag': '标签'}
KIND_ORDER = {'phrase': 0, 'model': 1, 'token': 2}
KIND_CN = {'phrase': '短语', 'model': '型号', 'token': '专名/token'}


def latest_batch():
    files = sorted(DATA.glob('batch_*_notes.json'))
    if not files:
        raise SystemExit('未找到任何批次快照 data/batch_*_notes.json')
    return files[-1].name[len('batch_'):-len('_notes.json')]


def load_batch(batch):
    p = DATA / f'batch_{batch}_notes.json'
    if not p.exists():
        raise SystemExit(f'未找到批次快照 {p}，请先运行 precheck_all.py。')
    return json.load(open(p, encoding='utf-8'))


def is_candidate(w, kind):
    wl = w.lower()
    if len(w) < 2 or ZH.search(w):
        return False
    if kind == 'phrase' and wl in SAFE_PHRASE:
        return False
    if wl in SAFE or wl in COMMON:
        return False
    if re.fullmatch(r'[a-z]{2,}', w):  # 纯小写英文词（URL 残留/普通词/ASR 全小写）不进候选
        return False
    if w.startswith('.') or w.endswith('.') or w.startswith('-'):
        return False
    if re.search(r'\.(md|markdown|png|jpe?g|gif|txt|pdf|json|csv|html?|pptx?|docx?|xlsx?)$', w, re.I):
        return False  # 文件名残留（如 IMF.md）
    return True


def extract_note(rel, note):
    """返回该篇候选列表：[{token,kind,rel,where:{...},n,ctx}]。"""
    body = note.get('body', '') or ''
    title = note.get('title', '') or ''
    filename = note.get('filename', '') or ''
    tags = note.get('tags') or []
    fields = {'body': body, 'title': title, 'filename': filename, 'tag': '\n'.join(tags)}
    found = collections.OrderedDict()  # token -> {'kind', 'ctx'}
    for where, txt in fields.items():
        txt = URL.sub(' ', txt)
        hits = []
        for m in PHRASE.finditer(txt):
            hits.append((m.group(0).strip(), 'phrase'))
        for m in MODEL.finditer(txt):
            hits.append((m.group(0).strip(), 'model'))
        for m in TOKEN.finditer(txt):
            hits.append((m.group(0).strip('.-'), 'token'))
        for w, kind in hits:
            w = w.strip('.-')
            if not is_candidate(w, kind):
                continue
            cur = found.get(w)
            if cur is None:
                i = txt.find(w)
                s = max(0, i - 45)
                e = min(len(txt), i + len(w) + 45)
                ctx = ('…' if s > 0 else '') + txt[s:e].replace('\n', ' ').strip() + ('…' if e < len(txt) else '')
                found[w] = {'kind': kind, 'ctx': ctx}
            elif KIND_ORDER.get(kind, 9) < KIND_ORDER.get(cur['kind'], 9):
                cur['kind'] = kind
    out = []
    for w, info in found.items():
        counts = {wh: fields[wh].count(w) for wh in WHERE_ORDER}
        if not any(counts.get(x) for x in ('body', 'title', 'filename')):
            continue  # 仅标签出现的 token 不进 F 段（标签由 A/B/C 覆盖）
        out.append({'token': w, 'kind': info['kind'], 'rel': rel,
                    'where': {k: v for k, v in counts.items() if v},
                    'n': sum(counts.values()), 'ctx': info['ctx']})
    return out


def aggregate(cands):
    """同一 token 跨篇聚合为一条（原大小写为准），并去掉被更长候选完全覆盖的子片段。"""
    groups = collections.OrderedDict()
    for c in cands:
        g = groups.setdefault(c['token'], {'token': c['token'], 'kind': c['kind'], 'where': {}, 'n': 0, 'by_rel': []})
        if KIND_ORDER.get(c['kind'], 9) < KIND_ORDER.get(g['kind'], 9):
            g['kind'] = c['kind']
        for k, v in (c.get('where') or {}).items():
            if v:
                g['where'][k] = g['where'].get(k, 0) + v
        g['n'] += c.get('n', 0)
        g['by_rel'].append({'rel': c['rel'], 'where': c.get('where') or {}, 'n': c.get('n', 0), 'ctx': c.get('ctx', '')})
    out = []
    for g in groups.values():
        g['by_rel'].sort(key=lambda b: -b['n'])
        g['rel'] = g['by_rel'][0]['rel']
        g['rels'] = [b['rel'] for b in g['by_rel']]
        g['ctx'] = g['by_rel'][0]['ctx']
        out.append(g)
    # 去掉被更长候选完全覆盖的子片段（如 Austria⊂GPT-6 Austria、Plan⊂Plan Mode；按跨篇总次数比较）
    keep = []
    for it in out:
        w, covered = it['token'], False
        for o in out:
            lw = o['token']
            if lw == w or len(lw) <= len(w) or w not in lw or it['n'] > o['n']:
                continue
            i = lw.find(w)
            while i >= 0:
                before = lw[i - 1] if i > 0 else ''
                j = i + len(w)
                after = lw[j] if j < len(lw) else ''
                if not (before.isalnum() or after.isalnum()):
                    covered = True
                    break
                i = lw.find(w, i + 1)
            if covered:
                break
        if not covered:
            keep.append(it)
    keep.sort(key=lambda x: (KIND_ORDER.get(x['kind'], 9), -x['n'], x['token']))
    return keep


def collect_marks(rel, note):
    marks = []
    for ln in (note.get('body', '') or '').splitlines():
        if NOTE_MARK.search(ln):
            marks.append({'rel': rel, 'line': ln.strip()[:220]})
    return marks


def run(batch=None):
    batch = batch or latest_batch()
    notes = load_batch(batch)
    raw, marks = [], []
    for rel, note in notes.items():
        raw.extend(extract_note(rel, note))
        marks.extend(collect_marks(rel, note))
    candidates = aggregate(raw)

    data = {'batch': batch, 'notes': len(notes), 'candidates': candidates, 'marks': marks,
            'stats': {'candidates': len(candidates),
                      'by_kind': dict(collections.Counter(c['kind'] for c in candidates)),
                      'marks': len(marks)}}
    REPORTS.mkdir(parents=True, exist_ok=True)
    (REPORTS / f'事实锚点_{batch}.json').write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding='utf-8')

    lines = [
        f'# 事实锚点预检（批次 {batch}）', '',
        f'> 本批增量笔记 {len(notes)} 篇；可联网核验的候选锚点 {len(candidates)} 个（同一 token 跨篇聚合）'
        f'（短语 {data["stats"]["by_kind"].get("phrase", 0)} / 型号 {data["stats"]["by_kind"].get("model", 0)}'
        f' / 专名token {data["stats"]["by_kind"].get("token", 0)}）；转写自述行 {len(marks)} 条。',
        '> 只读预检：不联网、不判对错、不改笔记；候选锚点已合入审核包 F 段，由 AI 在语义审核时对可疑项联网核验。',
        '> 口径：只统计正文/标题/文件名出现的英文短语、型号或首字母大写/含数字 token（纯小写普通词、URL 片段不进候选）；'
        '「标签」只作分布展示；同一 token 出现在多篇时合并为一条并列出各篇位置。', '',
        '| # | token | 类型 | 次数(body/title/filename/tag) | 笔记 | 上下文 |',
        '|---:|---|---|---|---|---|']
    for i, c in enumerate(candidates, 1):
        wc = '/'.join(str(c['where'].get(x, 0)) for x in WHERE_ORDER)
        ctx = c['ctx'].replace('|', '\\|')[:80]
        nrel = len(c.get('by_rel') or [])
        rel = c['rel'] + (f' 等{nrel}篇' if nrel > 1 else '')
        lines.append(f'| {i} | `{c["token"]}` | {KIND_CN.get(c["kind"], c["kind"])} | {wc} | `{rel}` | {ctx} |')
    lines += ['', f'## 转写自述行（{len(marks)} 条，笔记正文已自注，建议不改）', '']
    for m in marks:
        lines.append(f'- `{m["rel"]}`：{m["line"]}')
    lines.append('')
    (REPORTS / f'事实锚点_{batch}.md').write_text('\n'.join(lines), encoding='utf-8')

    print(f'事实锚点预检：候选 {len(candidates)} 个（短语 {data["stats"]["by_kind"].get("phrase", 0)}'
          f' / 型号 {data["stats"]["by_kind"].get("model", 0)}'
          f' / 专名token {data["stats"]["by_kind"].get("token", 0)}），转写自述行 {len(marks)} 条'
          f' → reports/事实锚点_{batch}.md', flush=True)
    return data['stats']


def main():
    ap = argparse.ArgumentParser(description='事实锚点预检（只读，供联网核验；输出 reports/事实锚点_<批次>.json/.md）')
    ap.add_argument('--batch', default=None, help='批次号，默认最新')
    args = ap.parse_args()
    run(args.batch)


if __name__ == '__main__':
    main()
