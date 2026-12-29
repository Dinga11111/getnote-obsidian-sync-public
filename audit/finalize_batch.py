# -*- coding: utf-8 -*-
"""阶段 1：批次收尾（pending v2 + 自动落盘高置信 + 待确认总表）预演/执行。

用法：
  python -X utf8 finalize_batch.py --batch <批次号> --from-pending --dry-run
  python -X utf8 finalize_batch.py --batch <批次号> --decisions <decisions.json> --dry-run
  python -X utf8 finalize_batch.py --batch <批次号> --from-pending --apply

说明：
  - 默认/`--dry-run` 只写 `audit/dryrun/<批次号>/` 下的预览产物，不碰真实 pending/笔记/字典/台账。
  - 预演校验高置信改动时用批次快照 `batch_<批次号>_notes.json`（历史批次可能已落盘）；
    `--apply` 时用磁盘上的真实笔记文件校验。
  - `--decisions`（后续由 AI 提供）：{"batch": "...", "A": {...}, "BC": {...}, "X": {...}}；
    也可用 `--from-pending` 直接读取现有 `audit/pending/<批次号>/` 的 v1 pending 做预演。
"""
import argparse
import collections
import datetime
import json
import pathlib
import re
import shutil
import subprocess
import sys

HERE = pathlib.Path(__file__).parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / 'scripts'))
import local_config as lc  # noqa: E402

CFG = lc.skill_json()
VAULT = pathlib.Path(CFG['vault'])
DATA = HERE / 'data'
REPORTS = HERE / 'reports'
PENDING = HERE / 'pending'
APPROVED = HERE / 'approved'
DRYRUN = HERE / 'dryrun'
QUEUE_FILE = HERE / 'deferred_queue.json'
LEDGER = HERE / 'confirmation_ledger.json'
LAYERS = HERE / 'spellcheck' / 'layers'
CN_RE = re.compile(r'[\u4e00-\u9fff]')

COVER_WORDS = ('不重复写入', '已由 A', '已由A', 'A阶段已处理', '已覆盖', '已在 A', '已在A')


# ---------- 基础工具 ----------

def now_str():
    return datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')


def batch_sync_time(batch):
    try:
        y, m, d = batch[0:4], batch[4:6], batch[6:8]
        hh, mm = batch[9:11], batch[11:13]
        return f'{y}-{m}-{d} {hh}:{mm}'
    except Exception:
        return batch


def esc_cell(s):
    return str(s or '').replace('|', '\\|').replace('\r', ' ').replace('\n', ' ').strip()


def match_iter(text, word):
    if not text or not word:
        return []
    pat = re.escape(word)
    flags = 0
    if not CN_RE.search(word):
        pat = r'(?<![A-Za-z0-9])' + pat + r'(?![A-Za-z0-9])'
        flags = re.I
    return list(re.finditer(pat, text, flags))


def match_iter_sub(text, word):
    """子串兜底匹配（仅用于英文词整词匹配不到时的原句定位）。"""
    if not text or not word:
        return []
    return list(re.finditer(re.escape(word), text, re.I))


def units_of(text):
    out = []
    for raw in (text or '').splitlines():
        line = raw.strip()
        if not line:
            continue
        for p in re.split(r'(?<=[。！？!?；;])', line):
            p = p.strip()
            if p:
                out.append(p)
    return out


def trim_around(sentence, word, limit=220):
    s = re.sub(r'\s+', ' ', sentence or '').strip()
    if len(s) <= limit:
        return s
    idx = s.lower().find((word or '').lower())
    if idx < 0:
        return s[:limit] + '…'
    start = max(0, idx - limit // 2)
    end = min(len(s), start + limit)
    start = max(0, end - limit)
    return ('…' if start > 0 else '') + s[start:end] + ('…' if end < len(s) else '')


def collect_occurrences(notes, paths, word):
    """在指定笔记的 tag/body/title/filename 四处提取 word 出现的原句。"""
    def _collect(matcher):
        occ = []
        for rel in paths:
            n = notes.get(rel)
            if not n:
                continue
            for tag in (n.get('tags') or []):
                for _ in matcher(tag, word):
                    occ.append({'path': rel, 'where': 'tag',
                                'sentence': trim_around(tag, word)})
            for u in units_of(n.get('body', '')):
                for _ in matcher(u, word):
                    occ.append({'path': rel, 'where': 'body',
                                'sentence': trim_around(u, word)})
            for u in units_of(n.get('title', '')):
                for _ in matcher(u, word):
                    occ.append({'path': rel, 'where': 'title',
                                'sentence': trim_around(u, word)})
            fn = n.get('filename', '')
            for _ in matcher(fn, word):
                occ.append({'path': rel, 'where': 'filename',
                            'sentence': trim_around(fn, word)})
        return occ

    occ = _collect(match_iter)
    if not occ and word and not CN_RE.search(word):
        # 英文词整词匹配不到（如 URL 片段 fgetnotes 嵌在更长 token 里）：子串兜底定位原句
        occ = _collect(match_iter_sub)
    return occ


def is_covered(item):
    lv = str(item.get('level', '')).strip()
    if lv in ('高', '已覆盖'):
        return True
    txt = str(item.get('note', '')) + ' ' + str(item.get('verdict', ''))
    return any(k in txt for k in COVER_WORDS)


def load_notes(batch):
    p = DATA / f'batch_{batch}_notes.json'
    if not p.exists():
        raise SystemExit(f'缺少批次快照: {p}')
    return json.load(open(p, encoding='utf-8'))


def read_json(path, default=None):
    try:
        return json.load(open(path, encoding='utf-8'))
    except Exception:
        return default


# ---------- 批次输入读取 ----------

def load_stage_inputs(batch, decisions_path=None, from_pending=False):
    """返回 {'A': {...}, 'BC': {...}, 'X': {...}}（缺失的阶段为空 dict）。"""
    stages = {'A': {}, 'BC': {}, 'X': {}}
    if decisions_path:
        d = read_json(decisions_path)
        if not isinstance(d, dict):
            raise SystemExit(f'decisions 文件无法解析: {decisions_path}')
        if d.get('batch') and str(d.get('batch')) != str(batch):
            raise SystemExit(f'decisions 的 batch={d.get("batch")} 与 --batch {batch} 不一致')
        if 'verdicts' in d:
            import prep_review as PR  # C1 紧凑判决：{batch, verdicts:[{id,level,...}], needs_ruling:[...]}
            d = PR.expand_verdicts(d, batch)
        for k in stages:
            if isinstance(d.get(k), dict):
                stages[k] = d[k]
        return stages
    if from_pending:
        base = PENDING / batch
        for k, fn in (('A', 'A_pending.json'), ('BC', 'BC_pending.json'), ('X', 'X_pending.json')):
            p = base / fn
            if p.exists():
                d = read_json(p, {}) or {}
                # v2 pending 的 deferred 是上次产物：重跑时从 grading/reviewed/c_review/changes 重新推导，避免重复
                d.pop('deferred', None)
                stages[k] = d
        if not any(stages.values()):
            raise SystemExit(f'未找到现有 pending: {base}')
        return stages
    raise SystemExit('请指定 --from-pending 或 --decisions <path>')


# ---------- 阶段归一化 & 低置信/中低项构建 ----------

def build_stage_deferred(stage, data, notes, sync_time):
    """把某阶段的 grading/reviewed/c_review + needs_ruling 转成 deferred 列表。"""
    out = []
    covered = 0
    lists = []
    if stage == 'A':
        lists = [('grading', data.get('grading') or [])]
    elif stage == 'BC':
        lists = [('reviewed', data.get('reviewed') or []),
                 ('c_review', data.get('c_review') or [])]
    elif stage == 'X':
        lists = [('grading', data.get('grading') or [])]

    for key, items in lists:
        for it in items:
            lv = str(it.get('level', '')).strip()
            if is_covered(it):
                covered += 1
                continue
            if lv not in ('中', '低', '待确认'):
                # 其他未知等级按待确认处理
                lv = lv or '待确认'

            # 决定 word 与检索路径
            if stage == 'A':
                word = str(it.get('current', ''))
                rel = it.get('rel', '')
                paths = [rel] if rel else []
            elif stage == 'X':
                word = str(it.get('current', ''))
                paths = list(notes.keys())
            else:  # BC
                if key == 'c_review':
                    word = str(it.get('tag', ''))
                    paths = [r for r, n in notes.items() if word and word in (n.get('tags') or [])]
                else:
                    word = str(it.get('tag', ''))
                    paths = it.get('paths') or []
                    if not paths and word:
                        paths = [r for r, n in notes.items() if word and word in (n.get('tags') or [])]

            occ = collect_occurrences(notes, paths, word) if word else []

            base = {
                'stage': stage,
                'level': lv,
                'word': word,
                'current': it.get('current', ''),
                'suggest': it.get('suggest', ''),
                'verdict': it.get('verdict', ''),
                'note': it.get('note', ''),
                'rel': it.get('rel', ''),
                'paths': list(it.get('paths') or ([it['rel']] if it.get('rel') else [])),
            }
            if lv == '低':
                base['kind'] = '低置信默认不改'
                base['occurrences'] = occ
            else:
                # 中/待确认：默认无明确改法，进「需你裁定」；若数据里显式带了 change 则是可确认建议
                base['kind'] = '待确认改动建议' if it.get('change') else '需你裁定'
                base['occurrences'] = occ
                if it.get('change'):
                    base['change'] = it['change']
            out.append(base)

    # needs_ruling 单独条目
    for nr in (data.get('needs_ruling') or []):
        word = str(nr.get('current') or nr.get('old') or '')
        rel = nr.get('rel', '')
        paths = [rel] if rel else []
        occ = collect_occurrences(notes, paths, word) if (word and paths) else []
        out.append({
            'stage': stage, 'level': '待确认', 'kind': '需你裁定',
            'word': word, 'current': word, 'rel': rel, 'paths': paths,
            'suggest': nr.get('official', '') or nr.get('suggest', ''),
            'note': nr.get('note', ''),
            'ruling': {k: nr.get(k) for k in ('#', 'kind', 'official', 'official_zh', 'note')},
            'occurrences': occ,
        })
    return out, covered


def split_auto_changes(stage, data, notes):
    """拆分高置信 changes（auto）与显式 deferred change 建议。"""
    changes = []
    deferred_extra = []
    for ch in (data.get('changes') or []):
        lv = str(ch.get('level', '高')).strip()
        c = {'path': ch.get('path', ''), 'type': ch.get('type', ''),
             'old': ch.get('old', ''), 'new': ch.get('new', ''),
             'level': lv, 'note': ch.get('note', '')}
        if lv == '高':
            changes.append(c)
        else:
            deferred_extra.append({'stage': stage, 'level': lv, 'kind': '待确认改动建议',
                                   'word': ch.get('old', ''), 'change': {k: c[k] for k in ('path', 'type', 'old', 'new')},
                                   'note': ch.get('note', ''), 'occurrences': []})
    for it in (data.get('deferred') or []):
        if isinstance(it, dict) and it.get('change'):
            deferred_extra.append({'stage': stage, 'level': it.get('level', '中'),
                                   'kind': it.get('kind', '待确认改动建议'),
                                   'word': it.get('word', it['change'].get('old', '')),
                                   'change': it['change'], 'note': it.get('note', ''),
                                   'occurrences': [], 'reason': it.get('reason', '')})
    return changes, deferred_extra


# ---------- 校验 ----------

def validate_change_live(change):
    """对真实磁盘笔记逐条校验 old 是否存在于对应位置；通过时按文件实际内容替换一次校验统计。"""
    p = VAULT / change['path']
    if not p.exists():
        return False, '文件不存在'
    try:
        text = p.read_text(encoding='utf-8')
    except Exception as e:
        return False, f'读取失败: {e}'
    return validate_change_text(change, text_parse(text), filename=p.name)


def validate_change_snapshot(change, notes):
    n = notes.get(change['path'])
    if not n:
        return False, '快照无此笔记'
    return validate_change_text(change, n, filename=n.get('filename', pathlib.Path(change['path']).name))


def text_parse(text):
    """从真实文件文本解析出 tags/title/body/filename 结构（轻量，和快照同形）。"""
    import yaml  # 本机有
    tags, title, body = [], '', text
    if text.startswith('---'):
        parts = text.split('---', 2)
        if len(parts) >= 3:
            fm_raw, body = parts[1], parts[2]
            try:
                fm = yaml.safe_load(fm_raw) or {}
            except Exception:
                fm = {}
            if isinstance(fm, dict):
                title = str(fm.get('title', '') or '')
                t = fm.get('tags', []) or []
                if isinstance(t, str):
                    tags = [x.strip() for x in t.split(',') if x.strip()]
                elif isinstance(t, list):
                    tags = [str(x).strip() for x in t if str(x).strip()]
            for m in re.finditer(r'^tags:\s*\[(.*?)\]', fm_raw, re.M | re.S):
                for x in m.group(1).split(','):
                    x = x.strip().strip('"\'')
                    if x and x not in tags:
                        tags.append(x)
            if not title:
                m = re.search(r'^title:\s*(.+)$', fm_raw, re.M)
                if m:
                    title = m.group(1).strip().strip('"\'')
    return {'tags': tags, 'body': body, 'title': title}


def validate_change_text(change, n, filename):
    typ, old, new = change.get('type'), change.get('old', ''), change.get('new', '')
    if not old or not new:
        return False, 'old/new 为空'
    if old == new:
        return False, 'old==new'
    if typ == 'tag':
        hit = sum(1 for t in (n.get('tags') or []) if t == old)
        return (True, f'整串命中标签 {hit} 处') if hit else (False, 'tags 行无此整串标签')
    if typ == 'body':
        c = (n.get('body') or '').count(old)
        return (True, f'正文命中 {c} 处') if c else (False, '正文无此串')
    if typ == 'title':
        c = (n.get('title') or '').count(old)
        return (True, f'标题命中 {c} 处') if c else (False, '标题无此串')
    if typ == 'filename':
        hit = old in (filename or '')
        return (True, '文件名命中') if hit else (False, '文件名无此串')
    return False, f'未知 type: {typ}'


# ---------- 队列合并 ----------

def empty_queue():
    return {'schema': 'deferred-queue-v1', 'cycle_started_at': now_str(),
            'updated_at': now_str(), 'batches': [], 'next_id': 1,
            'items': [], 'low': {}}


def load_queue():
    q = read_json(QUEUE_FILE)
    if isinstance(q, dict) and q.get('schema') == 'deferred-queue-v1':
        q.setdefault('items', [])
        q.setdefault('low', {})
        q.setdefault('batches', [])
        q.setdefault('next_id', len(q.get('items', [])) + 1)
        return q
    return empty_queue()


def item_key(it):
    if it.get('kind') == '待确认改动建议' and it.get('change'):
        c = it['change']
        return ('change', c.get('path'), c.get('type'), c.get('old'), c.get('new'))
    return ('item', it.get('stage'), it.get('kind'), it.get('current') or it.get('word'),
            (it.get('rel') or (it.get('paths') or [''])[0]))


def merge_into_queue(queue, batch, sync_time, deferred):
    """把本批 deferred 合并进队列（同批幂等：若批次已并入则先移除其贡献较复杂，此处直接返回提示）。"""
    if batch in (queue.get('batches') or []):
        print(f'[queue] 批次 {batch} 已在本周期队列中，跳过重复合并。')
        return queue
    queue['batches'] = sorted(set(queue.get('batches') or []) | {batch})
    queue['last_batch'] = batch
    queue['updated_at'] = now_str()

    existing = {item_key(it): it for it in queue['items']}

    for it in deferred:
        if it.get('level') == '低' or it.get('kind') == '低置信默认不改':
            _merge_low(queue, it, batch, sync_time)
            continue
        k = item_key(it)
        if k in existing:
            cur = existing[k]
            cur.setdefault('occurrences_batches', [])
            if batch not in cur['occurrences_batches']:
                cur['occurrences_batches'].append(batch)
            cur['last_batch'] = batch
            cur['last_sync_time'] = sync_time
            # 保留首次 id，不覆盖
            continue
        new_it = dict(it)
        new_it['id'] = f'DQ-{queue["next_id"]:04d}'
        queue['next_id'] += 1
        new_it['first_batch'] = batch
        new_it['last_batch'] = batch
        new_it['first_sync_time'] = sync_time
        new_it['last_sync_time'] = sync_time
        new_it['occurrences_batches'] = [batch]
        new_it['status'] = 'pending'
        queue['items'].append(new_it)
        existing[k] = new_it
    return queue


def _merge_low(queue, it, batch, sync_time):
    word = str(it.get('word') or it.get('current') or '').strip()
    if not word:
        return
    key = word.lower()
    entry = queue['low'].setdefault(key, {'word': word, 'notes': {}})
    occs = it.get('occurrences') or []
    by_path = collections.OrderedDict()
    for o in occs:
        by_path.setdefault(o.get('path', ''), []).append(o)
    if not by_path:
        for p in (it.get('paths') or ([it['rel']] if it.get('rel') else [])):
            by_path.setdefault(p, [])
    for path, os_ in by_path.items():
        ne = entry['notes'].setdefault(path, {
            'path': path, 'first_batch': batch, 'last_batch': batch,
            'first_sync_time': sync_time, 'last_sync_time': sync_time,
            'occurrences': [], 'count': 0, 'stages': [], 'levels': [],
            'verdict': it.get('verdict', ''), 'note': it.get('note', ''),
        })
        ne['last_batch'] = batch
        ne['last_sync_time'] = sync_time
        if it.get('stage') and it['stage'] not in ne['stages']:
            ne['stages'].append(it['stage'])
        if it.get('level') and it['level'] not in ne['levels']:
            ne['levels'].append(it['level'])
        if not ne.get('verdict') and it.get('verdict'):
            ne['verdict'] = it['verdict']
        if not ne.get('note') and it.get('note'):
            ne['note'] = it['note']
        seen = {(o.get('where'), o.get('sentence')) for o in ne['occurrences']}
        for o in os_:
            k2 = (o.get('where'), o.get('sentence'))
            if k2 not in seen:
                ne['occurrences'].append({'path': path, 'where': o.get('where', ''),
                                          'sentence': o.get('sentence', '')})
                seen.add(k2)
        ne['count'] = len(ne['occurrences'])


# ---------- 渲染：待确认总表 ----------

def queue_stats(queue):
    items = queue.get('items') or []
    sugg = [x for x in items if x.get('kind') == '待确认改动建议']
    rule = [x for x in items if x.get('kind') == '需你裁定']
    low = queue.get('low') or {}
    words = len(low)
    notes = sum(len(v.get('notes') or {}) for v in low.values())
    occ = sum(n.get('count', 0) for v in low.values() for n in (v.get('notes') or {}).values())
    return {'batches': len(queue.get('batches') or []), 'suggestions': len(sugg),
            'rulings': len(rule), 'low_words': words, 'low_notes': notes, 'low_occurrences': occ}


def render_total_md(queue):
    st = queue_stats(queue)
    lines = []
    lines.append('# 待确认总表')
    lines.append('')
    lines.append(f'> 周期开始：{queue.get("cycle_started_at", "")} · 最近批次：{queue.get("last_batch", "")} · 生成时间：{now_str()}')
    lines.append(f'> 本周期涉及批次：{", ".join(queue.get("batches") or []) or "（无）"}')
    lines.append('')
    lines.append('## 摘要')
    lines.append('')
    lines.append(f'- 待确认改动建议（中置信，有明确改法）：**{st["suggestions"]}** 条')
    lines.append(f'- 需你裁定（中/待确认/版本简称/语义近似/冲突）：**{st["rulings"]}** 条')
    lines.append(f'- 低置信默认不改（备查）：**{st["low_words"]}** 个词，**{st["low_notes"]}** 篇笔记，**{st["low_occurrences"]}** 处')
    lines.append('- 确认方式：可「全部确认」/「除某些外都确认」/ 逐条给裁定；确认处理一次后本表全部清零，下一次增量同步重新起一份。')
    lines.append('- 本表只列待你判断的项；高置信项已由定时任务自动落盘并记入各批《自动落盘记录》，不在本表。')
    lines.append('')

    # 一、待确认改动建议
    lines.append('## 一、待确认改动建议（中置信，有明确改法）')
    lines.append('')
    sugg = [x for x in (queue.get('items') or []) if x.get('kind') == '待确认改动建议']
    if not sugg:
        lines.append('（无）')
    else:
        lines.append('| 编号 | 首次-最近批次 | 阶段 | 笔记 | 类型 | 原 → 新 | 理由 |')
        lines.append('|---|---|---|---|---|---|---|')
        for it in sugg:
            c = it.get('change') or {}
            lines.append('| {id} | {fb} → {lb} | {stage} | `{path}` | {typ} | `{old}` → `{new}` | {reason} |'.format(
                id=it.get('id', ''), fb=it.get('first_batch', ''), lb=it.get('last_batch', ''),
                stage=it.get('stage', ''), path=esc_cell(c.get('path', '')), typ=c.get('type', ''),
                old=esc_cell(c.get('old', '')), new=esc_cell(c.get('new', '')),
                reason=esc_cell(it.get('reason') or it.get('note') or '')[:160]))
    lines.append('')

    # 二、需你裁定
    lines.append('## 二、需你裁定')
    lines.append('')
    rule = [x for x in (queue.get('items') or []) if x.get('kind') == '需你裁定']
    if not rule:
        lines.append('（无）')
    else:
        lines.append('| 编号 | 阶段 | 等级 | 笔记/对象 | 原文 | 建议/官方写法 | 说明 |')
        lines.append('|---|---|---|---|---|---|---|')
        for it in rule:
            rels = it.get('paths') or ([it['rel']] if it.get('rel') else [])
            loc = '、'.join(f'`{esc_cell(r)}`' for r in rels[:2]) or '（未定位）'
            if it.get('stage') in ('BC', 'X') and it.get('word'):
                loc = f'`{esc_cell(it["word"])}` @ {loc}'
            sug = it.get('suggest', '')
            if it.get('ruling', {}).get('official'):
                sug = it['ruling']['official']
                if it.get('ruling', {}).get('official_zh'):
                    sug = f'{it["ruling"]["official_zh"]}（{sug}）'
            lines.append('| {id} | {stage} | {lv} | {loc} | `{cur}` | {sug} | {note} |'.format(
                id=it.get('id', ''), stage=it.get('stage', ''), lv=it.get('level', ''),
                loc=loc, cur=esc_cell(it.get('current') or it.get('word') or ''),
                sug=esc_cell(sug or '—'), note=esc_cell(it.get('note', ''))[:200]))
    lines.append('')

    # 三、低置信默认不改（备查）
    lines.append('## 三、低置信默认不改（备查）')
    lines.append('')
    lines.append('> 规则：同一个词一个表格；表格之间按「笔记大行数」从多到少排；表内每个笔记为一大行、按增量同步时间早→晚排；同一笔记内复数处同词时，每处另起一小行列出该处原句。默认不改。')
    lines.append('')
    low = queue.get('low') or {}
    if not low:
        lines.append('（无）')
    else:
        # 排序：笔记数降序；并列时最早同步时间早→晚，再按词
        def sort_key(kv):
            k, v = kv
            notes_ = v.get('notes') or {}
            earliest = min((n.get('first_sync_time') or '9999') for n in notes_.values()) if notes_ else '9999'
            return (-len(notes_), earliest, v.get('word', k))
        for key, entry in sorted(low.items(), key=sort_key):
            notes_ = entry.get('notes') or {}
            total_occ = sum(n.get('count', 0) for n in notes_.values())
            lines.append(f'### 词：`{esc_cell(entry.get("word", key))}`（{len(notes_)} 篇笔记 / {total_occ} 处）')
            lines.append('')
            if not notes_:
                lines.append('（快照中未定位到命中原句）')
                lines.append('')
                continue
            lines.append('| 笔记 | 同步时间(批次) | 命中次数 | 判定与说明 |')
            lines.append('|---|---|---|---|')
            for path, ne in sorted(notes_.items(), key=lambda kv: (kv[1].get('first_sync_time') or '', kv[0])):
                desc = '；'.join(x for x in [ne.get('verdict', ''), ne.get('note', '')] if x)
                lines.append('| `{p}` | {t} ({b}) | {c} | {d} |'.format(
                    p=esc_cell(path), t=ne.get('first_sync_time', ''),
                    b=ne.get('first_batch', ''), c=ne.get('count', 0), d=esc_cell(desc)[:200]))
                for i, o in enumerate(ne.get('occurrences') or [], 1):
                    sent = esc_cell(o.get('sentence', ''))
                    lines.append(f'| ↳ 原句{i} | | | 「{sent}」 |')
            lines.append('')

    # 四、历史已处理
    lines.append('## 四、历史已处理')
    lines.append('')
    arch = QUEUE_FILE.parent / 'deferred_archive'
    files = sorted(arch.glob('deferred_queue_*.json')) if arch.exists() else []
    lines.append(f'- 已归档快照：{len(files)} 份' + (f'（最近：{files[-1].name}）' if files else ''))
    lines.append('- 确认补做后本表会清零重开，旧内容进归档快照。')
    return '\n'.join(lines) + '\n'


# ---------- 渲染：自动落盘记录 ----------

def estimate_dict(api_changes):
    """预演 update-dict 预计新增（只读）。"""
    bl_path = LAYERS / 'known_typos_manual.tsv'
    wl_path = LAYERS / 'domain_manual.txt'
    bl = set()
    if bl_path.exists():
        for ln in bl_path.read_text(encoding='utf-8').splitlines():
            if ln.strip() and not ln.startswith('#') and '\t' in ln:
                bl.add(ln.split('\t', 1)[0])
    wl = set(x.strip() for x in wl_path.read_text(encoding='utf-8').splitlines() if x.strip() and not x.startswith('#'))
    try:
        amb = {ln.split('\t')[0].strip() for ln in (LAYERS / 'ambiguous_refs.tsv').read_text(encoding='utf-8').splitlines()
               if ln.strip() and not ln.startswith('#')}
    except Exception:
        amb = set()
    add_bl, add_wl, skipped = [], [], []
    for ch in api_changes:
        old, new = ch.get('old', ''), ch.get('new', '')
        if not old or not new:
            continue
        if old in amb:
            skipped.append((old, new))
            continue
        if ch.get('type') in ('tag', 'body', 'title', 'filename') and old not in bl:
            add_bl.append((old, new))
        for tk in re.findall(r'[A-Za-z][A-Za-z0-9]*', new):
            tk = tk.lower()
            if len(tk) >= 3 and tk not in wl:
                add_wl.append(tk)
    return sorted(set(add_bl)), sorted(set(add_wl)), skipped


def render_auto_record(batch, sync_time, changes_by_stage, validation, covered_counts, deferred_counts, mode, extra_note='', apply_info=None):
    is_apply = mode == 'apply'
    all_changes = [c for v in changes_by_stage.values() for c in v]
    total = len(all_changes)
    passed = sum(1 for v in validation.values() for ok, _ in v if ok)
    failed = total - passed
    by_type = collections.Counter(c['type'] for c in all_changes)
    apply_info = apply_info or {}

    lines = []
    lines.append(f'# 自动落盘记录（批次 {batch}）')
    lines.append('')
    lines.append(f'- 批次：{batch} · 同步时间：{sync_time}')
    if is_apply:
        lines.append('- 模式：正式执行（已备份 + 改笔记 + 写 approved + 字典迭代 + 写台账）')
    else:
        lines.append('- 模式：预演（不写笔记/字典/台账/队列）')
    if extra_note:
        lines.append(f'- 说明：{extra_note}')
    if is_apply:
        lines.append(f'- 高置信改动：**已落盘 {total}** 条，写入后逐条复核通过 {passed}'
                     f'（按类型：{dict(by_type)}）')
    else:
        lines.append(f'- 高置信改动：**{total}** 条（校验通过 {passed}，失败 {failed}）；按类型：{dict(by_type)}')
    lines.append(f'- 中/低/待裁定：合计 **{deferred_counts.get("total", 0)}** 条进入《待确认总表》'
                 f'（中/待确认 {deferred_counts.get("nonlow", 0)}，低置信 {deferred_counts.get("low", 0)}）；'
                 f'另有 {covered_counts} 条为高置信项本身或已由高置信覆盖/已处理，不进入总表')
    lines.append('')
    lines.append(f'## 一、高置信改动清单（{"已落盘并复核" if is_apply else "预演校验"}）')
    lines.append('')
    idx = 0
    for stage in ('A', 'BC', 'X'):
        chs = changes_by_stage.get(stage) or []
        if not chs:
            continue
        lines.append(f'### {stage} 阶段')
        lines.append('')
        lines.append('| # | 笔记 | 类型 | 原 → 新 | 校验 |')
        lines.append('|---:|---|---|---|---|')
        for ch, (ok, detail) in zip(chs, validation.get(stage, [])):
            idx += 1
            lines.append('| {i} | `{p}` | {t} | `{o}` → `{n}` | {v} |'.format(
                i=idx, p=esc_cell(ch['path']), t=ch['type'], o=esc_cell(ch['old']), n=esc_cell(ch['new']),
                v=('✅ ' if ok else '❌ ') + esc_cell(detail)))
        lines.append('')
    if is_apply:
        skipped = apply_info.get('skipped') or []
        if skipped:
            lines.append('### 跳过（已是新写法 / 此前已落盘，未重复修改）')
            lines.append('')
            for st, c, detail in skipped:
                lines.append(f'- {st} `{esc_cell(c["path"])}` {c["type"]} `{esc_cell(c["old"])}`→`{esc_cell(c["new"])}`：{esc_cell(detail)}')
            lines.append('')
        af = apply_info.get('apply_failed') or []
        if af:
            lines.append('### 校验或写入失败（单条转入《待确认总表》，其余照常落盘）')
            lines.append('')
            for it in af:
                c = it.get('change') or {}
                lines.append(f'- {it.get("stage", "")} `{esc_cell(c.get("path", ""))}` {c.get("type", "")} '
                             f'`{esc_cell(c.get("old", ""))}`→`{esc_cell(c.get("new", ""))}`：{esc_cell(it.get("reason", ""))}')
            lines.append('')

    if is_apply:
        lines.append('## 二、执行结果与落盘链')
        lines.append('')
        backup = apply_info.get('backup')
        lines.append(f'- 改前备份：`{backup}`' if backup else '- 改前备份：（本批无落盘，未创建备份）')
        aw = apply_info.get('approved_written') or []
        ab = apply_info.get('approved_bak')
        if aw:
            lines.append('- approved 标准清单：' + '、'.join(f'`approved/{x}`' for x in aw)
                         + (f'（旧文件备份 `approved/{pathlib.Path(ab).name}/`）' if ab else ''))
        else:
            lines.append('- approved 标准清单：（无新增落盘，未改写）')
        chain = apply_info.get('chain') or {}
        for k, label in (('update_dict', 'update-dict'), ('rebuild_dict', 'rebuild_dict --apply'),
                         ('sync_decision_tables', 'sync_decision_tables --apply')):
            out = chain.get(k, '')
            lines.append(f'- {label}：')
            if out:
                for ln in out.splitlines():
                    if ln.strip():
                        lines.append(f'  - {ln}')
            else:
                lines.append('  - （未执行）')
        if apply_info.get('ledger_at'):
            lines.append(f'- 台账：`confirmation_ledger.json` 新增 `auto_applied["{batch}"]`（{apply_info["ledger_at"]}），`confirmed` 未动')
        else:
            lines.append('- 台账：（无落盘，未写 auto_applied）')
        if apply_info.get('commit_ok'):
            lines.append(f'- 本地 git commit：{esc_cell(apply_info.get("commit_msg", ""))}（未 push）')
        else:
            lines.append(f'- 本地 git commit：未提交（{esc_cell(apply_info.get("commit_msg", ""))}）')
        lines.append('')
        lines.append('## 三、说明')
        lines.append('')
        lines.append('- 本记录只留痕、无需确认；不执行 git push。')
        lines.append('- 单条校验/写入失败只转该条到《待确认总表》，其余高置信照常落盘。')
        lines.append('')
        lines.append('## 四、待确认总表')
        lines.append('')
        lines.append('- 本批中/低/待裁定已并入：`audit/deferred_queue.json`')
        lines.append('- 总表：`reports/待确认总表.md`')
        return '\n'.join(lines) + '\n'

    lines.append('## 二、预演校验结论')
    lines.append('')
    lines.append(f'- 校验结果：**{passed}/{total} 通过**' + ('，全部通过。' if failed == 0 else f'，**{failed} 条失败**（正式执行时失败单条会转入待确认总表，其余照常落盘）。'))
    lines.append('- 本次为预演：未改任何真实笔记、未写 approved、未更新字典/提示表/台账、未改真实 pending 与队列；产物在 `audit/dryrun/<批次>/`。')
    lines.append('')
    lines.append('## 三、正式执行时将做的动作（预演仅列示）')
    lines.append('')
    lines.append('- 改前备份：`知识库文件夹_<批次>错写修正备份_<时间戳>`（apply_approved.py 内置）')
    lines.append('- 写 approved 标准清单：`approved/A_approved.json`、`approved/BC_approved.json`（X 并入 BC；旧文件备份 `approved/_bak_<时间戳>/`）')
    add_bl, add_wl, skipped_amb = estimate_dict(all_changes)
    lines.append(f'- update-dict 预计新增：黑名单 {len(add_bl)} 条、白名单 {len(add_wl)} 条' +
                 (f'（版本不定简称跳过 {len(skipped_amb)}）' if skipped_amb else ''))
    if add_bl:
        lines.append('  - 黑名单预计新增样例：' + '、'.join(f'{a}→{b}' for a, b in add_bl[:8]) + (' 等' if len(add_bl) > 8 else ''))
    lines.append('- 随后：`rebuild_dict.py --apply` → `sync_decision_tables.py --apply` → 写台账 → 本地 git commit（不 push）')
    lines.append('')
    lines.append('## 四、待确认总表')
    lines.append('')
    lines.append('- 本批中/低/待裁定已写入预演队列：`audit/dryrun/<批次>/deferred_queue.json`')
    lines.append('- 总表预览：`audit/dryrun/<批次>/待确认总表_预览.md`')
    return '\n'.join(lines) + '\n'


# ---------- 主流程 ----------

def partition_changes(stage, changes, notes):
    """落盘前校验：通过的原样保留；单条失败只把该条转入待确认（带失败原因），其余照常。"""
    valid, details, failed = [], [], []
    for c in changes:
        ok, detail = validate_change_snapshot(c, notes)
        if ok:
            valid.append(c)
            details.append((ok, detail))
        else:
            failed.append({
                'stage': stage, 'level': '中', 'kind': '待确认改动建议',
                'word': c.get('old', ''), 'current': c.get('old', ''),
                'suggest': c.get('new', ''),
                'change': {k: c[k] for k in ('path', 'type', 'old', 'new')},
                'note': f'落盘前校验失败：{detail}',
                'reason': f'落盘前校验失败：{detail}',
                'occurrences': [],
            })
    return valid, details, failed


# ---------- 自动落盘执行链（--apply） ----------

def _failure_deferred(stage, c, reason):
    return {
        'stage': stage, 'level': '中', 'kind': '待确认改动建议',
        'word': c.get('old', ''), 'current': c.get('old', ''),
        'suggest': c.get('new', ''),
        'change': {k: c.get(k, '') for k in ('path', 'type', 'old', 'new')},
        'note': reason, 'reason': reason, 'occurrences': [],
    }


def replaceable_spans(text, old, new):
    """old 的可替换位置；new 已包含 old 时（如 NVIDIA→英伟达（NVIDIA））排除已落盘部分。"""
    if not text or not old:
        return []
    if not new or old not in new:
        return [(m.start(), m.end()) for m in re.finditer(re.escape(old), text)]
    protected = [(m.start(), m.end()) for m in re.finditer(re.escape(new), text)]
    return [(m.start(), m.end()) for m in re.finditer(re.escape(old), text)
            if not any(s <= m.start() and m.end() <= e for s, e in protected)]


def replace_spans(text, spans, new):
    for s, e in reversed(spans):
        text = text[:s] + new + text[e:]
    return text


def live_change_state(change):
    """按磁盘当前文件判断高置信改动：pending（可落盘）/ already / missing / conflict。"""
    p = VAULT / change['path']
    if not p.exists():
        return 'missing', '文件不存在'
    try:
        text = p.read_text(encoding='utf-8')
    except Exception as e:
        return 'missing', f'读取失败: {e}'
    typ, old, new = change.get('type'), change.get('old', ''), change.get('new', '')
    if not old or not new or old == new:
        return 'conflict', 'old/new 为空或相同'
    if typ == 'filename':
        if old not in p.name:
            return ('already', '文件名已是新名') if new in p.name else ('missing', '文件名无此串')
        if old in new and new in p.name:
            return 'already', '文件名已是新名'
        return 'pending', '文件名命中'
    n = text_parse(text)
    if typ == 'tag':
        tags = n.get('tags') or []
        if any(t == old for t in tags):
            return 'pending', '整串命中标签 1 处'
        if any(old in t for t in tags):
            return 'conflict', '标签中仅子串命中（非整串），不自动改'
        if any(new in t for t in tags):
            return 'already', '标签已是新写法'
        return 'missing', 'tags 行无此整串标签'
    if typ in ('body', 'title'):
        seg = n.get('body' if typ == 'body' else 'title', '') or ''
        hit = len(replaceable_spans(seg, old, new))
        if hit:
            return 'pending', f'{"正文" if typ == "body" else "标题"}命中 {hit} 处'
        if new in seg:
            return 'already', '已是新写法'
        return 'missing', f'{"正文" if typ == "body" else "标题"}无此串'
    return 'conflict', f'未知 type: {typ}'


def partition_changes_live(stage, changes):
    """--apply 用：按磁盘现状分 pending / 已落盘跳过 / 失败转待确认（单条隔离）。"""
    valid, details, failed, skipped = [], [], [], []
    for c in changes:
        state, detail = live_change_state(c)
        if state == 'pending':
            valid.append(c)
            details.append((True, detail))
        elif state == 'already':
            skipped.append((c, detail))
        else:
            failed.append(_failure_deferred(stage, c, f'自动校验失败：{detail}'))
    return valid, details, failed, skipped


def apply_to_vault(stage_changes, batch, backup_prefix=None):
    """备份 → 写入 → 逐条复核。返回 (applied[(stage,c)], failed[deferred], backup_dir or None)。"""
    stamp = datetime.datetime.now().strftime('%Y%m%d_%H%M%S')
    touched = sorted({c['path'] for _, c in stage_changes})
    backup = None
    if stage_changes:
        name = f'{backup_prefix}_{stamp}' if backup_prefix else f'知识库文件夹_{batch}错写修正备份_{stamp}'
        backup = VAULT.parent / name
        for rel in touched:
            src = VAULT / rel
            if src.exists():
                dst = backup / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)

    import apply_approved as AA
    by_path = collections.OrderedDict()
    for st, c in stage_changes:
        by_path.setdefault(c['path'], []).append((st, c))
    applied, failed = [], []
    for rel, items in by_path.items():
        p = VAULT / rel
        if not p.exists():
            for st, c in items:
                failed.append(_failure_deferred(st, c, '自动写入失败：文件不存在'))
            continue
        chs = [c for _, c in items]
        tag_map = {c['old']: c['new'] for c in chs if c['type'] == 'tag'}
        title_chs = [c for c in chs if c['type'] == 'title']
        body_chs = [c for c in chs if c['type'] == 'body']
        try:
            lines = p.read_text(encoding='utf-8').splitlines(keepends=True)
            for i, line in enumerate(lines):
                body = line.rstrip('\r\n')
                eol = line[len(body):]
                if re.match(r'^\s*tags\s*:\s*\[', body):
                    if tag_map:
                        lines[i], _, _ = AA.apply_tag_line(line, tag_map)
                    continue
                if re.match(r'^\s*title\s*:', body):
                    nb = body
                    for c in title_chs:
                        nb = replace_spans(nb, replaceable_spans(nb, c['old'], c['new']), c['new'])
                    lines[i] = nb + eol
                    continue
                nb = body
                for c in body_chs:
                    nb = replace_spans(nb, replaceable_spans(nb, c['old'], c['new']), c['new'])
                lines[i] = nb + eol
            p.write_text(''.join(lines), encoding='utf-8')
        except Exception as e:
            for st, c in items:
                failed.append(_failure_deferred(st, c, f'自动写入失败：{e}'))
            continue
        # 逐条复核（正文/标签/标题）；文件名单独处理
        for st, c in items:
            if c['type'] == 'filename':
                continue
            state, detail = live_change_state(c)
            if state == 'already':
                applied.append((st, c))
            else:
                failed.append(_failure_deferred(st, c, f'自动写入后复核未生效：{detail}'))
        for st, c in items:
            if c['type'] != 'filename':
                continue
            src = VAULT / c['path']
            if not src.exists():
                failed.append(_failure_deferred(st, c, '自动写入失败：文件不存在'))
                continue
            if c['old'] not in src.name:
                if c['new'] in src.name:
                    applied.append((st, c))
                else:
                    failed.append(_failure_deferred(st, c, '自动写入失败：文件名无此串'))
                continue
            dst = src.parent / src.name.replace(c['old'], c['new'])
            if dst.exists():
                failed.append(_failure_deferred(st, c, f'自动写入失败：目标文件名已存在 {dst.name}'))
                continue
            try:
                src.rename(dst)
                applied.append((st, c))
            except Exception as e:
                failed.append(_failure_deferred(st, c, f'自动写入失败：{e}'))
    return applied, failed, backup


def write_approved_files(batch, applied_by_stage):
    """写标准名 approved：A_approved.json / BC_approved.json（BC 含 X）；旧文件先备份。"""
    stamp = datetime.datetime.now().strftime('%Y%m%d_%H%M%S')
    bak = APPROVED / f'_bak_{stamp}'
    written = []
    for fname, key in (('A_approved.json', 'A'), ('BC_approved.json', 'BC')):
        chs = applied_by_stage.get(key) or []
        if not chs:
            continue
        dst = APPROVED / fname
        if dst.exists():
            bak.mkdir(parents=True, exist_ok=True)
            shutil.copy2(dst, bak / fname)
        payload = {'batch': batch,
                   'changes': [{'path': c['path'], 'type': c['type'], 'old': c['old'], 'new': c['new']} for c in chs]}
        dst.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding='utf-8')
        written.append(fname)
    return written, (bak if written and bak.exists() else None)


def _capture(fn):
    import contextlib
    import io
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        fn()
    return buf.getvalue().strip()


def run_dict_chain():
    """update-dict → rebuild_dict --apply → sync_decision_tables --apply（全部进程内调用，隔离沙箱可重定向）。"""
    import audit_orchestrator as AO
    import importlib.util
    out = {'update_dict': _capture(lambda: AO.cmd_update_dict(None))}
    rb_path = HERE / 'spellcheck' / 'rebuild_dict.py'
    spec = importlib.util.spec_from_file_location('rebuild_dict_stage1', str(rb_path))
    rb = importlib.util.module_from_spec(spec)
    old_argv = sys.argv
    try:
        spec.loader.exec_module(rb)
        sys.argv = ['rebuild_dict.py', '--apply']
        out['rebuild_dict'] = _capture(rb.main)
        import sync_decision_tables as SDT
        sys.argv = ['sync_decision_tables.py', '--apply']
        out['sync_decision_tables'] = _capture(SDT.main)
    finally:
        sys.argv = old_argv
    return out


def update_auto_ledger(batch, applied_changes, backup_dir, deferred_counts, approved_written, chain):
    led = read_json(LEDGER) or {'schema': 'confirmation-ledger-v1', 'confirmed': {}}
    if not isinstance(led, dict):
        led = {'schema': 'confirmation-ledger-v1', 'confirmed': {}}
    led.setdefault('confirmed', {})
    led.setdefault('auto_applied', {})
    by_type = collections.Counter(c['type'] for c in applied_changes)
    at = now_str()
    chain_first = {k: (v.splitlines()[0] if v else '') for k, v in chain.items()}
    led['auto_applied'][batch] = {
        'at': at,
        'scope': f'高置信自动落盘 {len(applied_changes)} 条（'
                 + ' / '.join(f'{k}{v}' for k, v in sorted(by_type.items())) + '）+ 字典迭代',
        'changes': [{'path': c['path'], 'type': c['type'], 'old': c['old'], 'new': c['new']} for c in applied_changes],
        'backup': str(backup_dir) if backup_dir else '',
        'approved': approved_written,
        'deferred': deferred_counts,
        'chain': chain_first,
        'evidence': f'finalize_batch.py --apply 批次 {batch}；明细见 reports/自动落盘记录_{batch}.md',
    }
    led['updated_at'] = at
    LEDGER.write_text(json.dumps(led, ensure_ascii=False, indent=2), encoding='utf-8')
    return at


def git_commit_auto(batch, n_applied, msg=None):
    """只提交已跟踪的字典/裁定文件（白名单），不 add -A、不 push；无变化不提交。"""
    repo = HERE.parent
    paths = ['audit/spellcheck/layers', 'audit/decision_ledger.json']
    try:
        st = subprocess.run(['git', '-C', str(repo), 'status', '--porcelain', '--', *paths],
                            capture_output=True, text=True, encoding='utf-8')
        if st.returncode != 0:
            return False, f'git status 失败: {st.stderr.strip()}'
        if not st.stdout.strip():
            return False, '字典/裁定无变化，未提交'
        subprocess.run(['git', '-C', str(repo), 'add', '--', *paths],
                       check=True, capture_output=True, text=True, encoding='utf-8')
        diff = subprocess.run(['git', '-C', str(repo), 'diff', '--cached', '--quiet', '--', *paths])
        if diff.returncode == 0:
            return False, '暂存区无变化，未提交'
        msg = msg or f'auto: 批次 {batch} 自动落盘 {n_applied} 条 + 字典迭代'
        cm = subprocess.run(['git', '-C', str(repo), 'commit', '-m', msg, '--', *paths],
                            capture_output=True, text=True, encoding='utf-8')
        if cm.returncode != 0:
            return False, f'git commit 失败: {(cm.stderr or cm.stdout).strip()[:200]}'
        sha = subprocess.run(['git', '-C', str(repo), 'rev-parse', '--short', 'HEAD'],
                             capture_output=True, text=True, encoding='utf-8').stdout.strip()
        return True, f'{sha} {msg}'
    except Exception as e:
        return False, f'git 异常: {e}'


def run_dry(batch, stages, notes):
    sync_time = batch_sync_time(batch)
    outdir = DRYRUN / batch
    outdir.mkdir(parents=True, exist_ok=True)
    (outdir / 'pending_v2').mkdir(parents=True, exist_ok=True)

    all_deferred = []
    changes_by_stage = {}
    validation = {}
    covered_counts = 0
    deferred_by_stage = {}
    norm_pending = {}

    for st in ('A', 'BC', 'X'):
        data = stages.get(st) or {}
        if not data:
            continue
        changes, extra = split_auto_changes(st, data, notes)
        deferred, covered = build_stage_deferred(st, data, notes, sync_time)
        valid, valid_details, failed = partition_changes(st, changes, notes)
        # 合并显式 deferred change 建议 + 校验失败转入项
        deferred = deferred + extra + failed
        covered_counts += covered
        deferred_by_stage[st] = deferred
        all_deferred.extend(deferred)
        changes_by_stage[st] = valid
        validation[st] = valid_details

        # pending v2 预览：原字段 + 本阶段 deferred + batch_time
        p2 = dict(data)
        p2['batch'] = batch
        p2['batch_time'] = sync_time
        p2['deferred'] = deferred
        norm_pending[st] = p2
        fn = {'A': 'A_pending.json', 'BC': 'BC_pending.json', 'X': 'X_pending.json'}[st]
        (outdir / 'pending_v2' / fn).write_text(json.dumps(p2, ensure_ascii=False, indent=2), encoding='utf-8')

    # 预演：用空队列起一个干净的周期（不读真实 queue，避免污染）
    queue = empty_queue()
    queue['cycle_started_at'] = sync_time
    merge_into_queue(queue, batch, sync_time, all_deferred)
    (outdir / 'deferred_queue.json').write_text(json.dumps(queue, ensure_ascii=False, indent=2), encoding='utf-8')
    total_md = render_total_md(queue)
    (outdir / '待确认总表_预览.md').write_text(total_md, encoding='utf-8')

    low_n = sum(1 for x in all_deferred if x.get('level') == '低')
    nonlow_n = len(all_deferred) - low_n
    dc = {'total': len(all_deferred), 'low': low_n, 'nonlow': nonlow_n}

    note = ''
    n_fail = sum(1 for v in validation.values() for ok, _ in v if not ok)
    # 若本批快照校验与当前磁盘状态不同（批次已被落盘），提示
    live_fail = 0
    for st, chs in changes_by_stage.items():
        for c in chs:
            ok, _ = validate_change_live(c)
            if not ok:
                live_fail += 1
    if live_fail:
        total_ch = sum(len(v) for v in changes_by_stage.values())
        note = (f'校验基于批次快照 batch_{batch}_notes.json；磁盘复核：{live_fail}/{total_ch} 条 old 已消失（本批疑似已落盘），'
                f'其余 {total_ch - live_fail} 条仍能匹配 old（可能尚未落盘，或 new 本身包含 old，如 NVIDIA→英伟达（NVIDIA）），以快照校验为准。')

    rec = render_auto_record(batch, sync_time, changes_by_stage, validation, covered_counts, dc, 'dry_run', note)
    (outdir / f'自动落盘记录_{batch}.md').write_text(rec, encoding='utf-8')

    stt = queue_stats(queue)
    summary = {
        'batch': batch,
        'mode': 'dry_run',
        'sync_time': sync_time,
        'outdir': str(outdir),
        'changes_total': sum(len(v) for v in changes_by_stage.values()),
        'changes_by_stage': {k: len(v) for k, v in changes_by_stage.items()},
        'validation_pass': sum(1 for v in validation.values() for ok, _ in v if ok),
        'validation_fail': n_fail,
        'live_already_applied': live_fail,
        'covered_skipped': covered_counts,
        'deferred_total': len(all_deferred),
        'deferred_low': low_n,
        'deferred_nonlow': nonlow_n,
        'queue_items': len(queue.get('items') or []),
        'queue_low_words': stt['low_words'],
        'queue_low_notes': stt['low_notes'],
        'queue_low_occurrences': stt['low_occurrences'],
        'files': {
            'auto_record': str(outdir / f'自动落盘记录_{batch}.md'),
            'total_table': str(outdir / '待确认总表_预览.md'),
            'queue': str(outdir / 'deferred_queue.json'),
            'pending_v2': str(outdir / 'pending_v2'),
        },
    }
    (outdir / 'dryrun_summary.json').write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps(summary, ensure_ascii=False, indent=2))


def run_apply(batch, stages, notes):
    sync_time = batch_sync_time(batch)
    covered_counts = 0
    changes_by_stage, validation, detail_map = {}, {}, {}
    per_stage_deferred, skipped_entries, pre_failed = {}, [], []
    order = [st for st in ('A', 'BC', 'X') if stages.get(st)]
    for st in order:
        data = stages[st]
        changes, extra = split_auto_changes(st, data, notes)
        deferred, covered = build_stage_deferred(st, data, notes, sync_time)
        covered_counts += covered
        valid, details, failed, skipped = partition_changes_live(st, changes)
        pre_failed.extend(failed)
        for c, detail in skipped:
            skipped_entries.append((st, c, detail))
        for c, (_, detail) in zip(valid, details):
            detail_map[(st, c['path'], c['type'], c['old'], c['new'])] = detail
        per_stage_deferred[st] = deferred + extra + failed
        changes_by_stage[st] = valid
        validation[st] = details

    stage_changes = [(st, c) for st in order for c in (changes_by_stage.get(st) or [])]
    applied, apply_failed, backup_dir = apply_to_vault(stage_changes, batch)
    for item in apply_failed:
        per_stage_deferred.setdefault(item.get('stage', 'A'), []).append(item)

    applied_by_stage = {}
    approved_key_map = {'A': [], 'BC': []}
    for st, c in applied:
        applied_by_stage.setdefault(st, []).append(c)
        approved_key_map['A' if st == 'A' else 'BC'].append(c)
    applied_val = {st: [(True, detail_map.get((st, c['path'], c['type'], c['old'], c['new']), '已复核生效'))
                        for c in chs]
                   for st, chs in applied_by_stage.items()}

    all_deferred = [x for st in order for x in per_stage_deferred.get(st, [])]
    low_n = sum(1 for x in all_deferred if x.get('level') == '低')
    dc = {'total': len(all_deferred), 'low': low_n, 'nonlow': len(all_deferred) - low_n}

    approved_written, approved_bak = [], None
    chain, ledger_at, commit_ok, commit_msg = {}, None, False, ''
    applied_count = len(applied)
    if applied_count:
        approved_written, approved_bak = write_approved_files(batch, approved_key_map)
        chain = run_dict_chain()
        ledger_at = update_auto_ledger(batch, [c for _, c in applied], backup_dir, dc, approved_written, chain)
        commit_ok, commit_msg = git_commit_auto(batch, applied_count)
    else:
        commit_msg = '无新增落盘改动，未执行字典迭代/提交'

    base = PENDING / batch
    base.mkdir(parents=True, exist_ok=True)
    status_add = ''
    if applied_count:
        by_stage_n = collections.Counter(st for st, _ in applied)
        status_add = (f'【自动落盘 {now_str()}：高置信 {applied_count} 条已落盘并复核'
                      f'（A{by_stage_n.get("A", 0)}/BC{by_stage_n.get("BC", 0)}/X{by_stage_n.get("X", 0)}），'
                      f'备份 {backup_dir.name if backup_dir else "无"}；'
                      f'approved {"、".join(approved_written) or "无"}；字典链已执行；台账 auto_applied 已写；'
                      f'本地 commit {"成功" if commit_ok else "未提交（" + commit_msg + "）"}（未 push）】')
    for st in order:
        p2 = dict(stages[st])
        p2['batch'] = batch
        p2['batch_time'] = sync_time
        p2['deferred'] = per_stage_deferred.get(st, [])
        if status_add and '【自动落盘' not in str(p2.get('status', '')):
            p2['status'] = (str(p2.get('status', '')).rstrip() + ' ' + status_add).strip()
        fn = {'A': 'A_pending.json', 'BC': 'BC_pending.json', 'X': 'X_pending.json'}[st]
        (base / fn).write_text(json.dumps(p2, ensure_ascii=False, indent=2), encoding='utf-8')

    queue = load_queue()
    merge_into_queue(queue, batch, sync_time, all_deferred)
    QUEUE_FILE.write_text(json.dumps(queue, ensure_ascii=False, indent=2), encoding='utf-8')
    REPORTS.mkdir(parents=True, exist_ok=True)
    (REPORTS / '待确认总表.md').write_text(render_total_md(queue), encoding='utf-8')

    apply_info = {
        'skipped': skipped_entries,
        'apply_failed': pre_failed + apply_failed,
        'backup': str(backup_dir) if backup_dir else '',
        'approved_written': approved_written,
        'approved_bak': str(approved_bak) if approved_bak else '',
        'chain': chain,
        'ledger_at': ledger_at,
        'commit_ok': commit_ok,
        'commit_msg': commit_msg,
    }
    rec = render_auto_record(
        batch, sync_time, applied_by_stage, applied_val, covered_counts, dc, 'apply',
        f'本批高置信落盘 {applied_count} 条；跳过已落盘 {len(skipped_entries)} 条；'
        f'校验/写入失败 {len(pre_failed) + len(apply_failed)} 条已转总表。',
        apply_info=apply_info)
    rec_path = REPORTS / f'自动落盘记录_{batch}.md'
    rec_path.write_text(rec, encoding='utf-8')

    stt = queue_stats(queue)
    summary = {
        'batch': batch, 'mode': 'apply', 'sync_time': sync_time,
        'applied_total': applied_count,
        'applied_by_stage': {k: len(v) for k, v in applied_by_stage.items()},
        'skipped_already': len(skipped_entries),
        'validation_failed': len(pre_failed),
        'write_failed': len(apply_failed),
        'covered_skipped': covered_counts,
        'deferred_total': len(all_deferred),
        'deferred_low': low_n,
        'deferred_nonlow': len(all_deferred) - low_n,
        'queue_items': len(queue.get('items') or []),
        'queue_low_words': stt['low_words'],
        'queue_low_notes': stt['low_notes'],
        'queue_low_occurrences': stt['low_occurrences'],
        'backup': str(backup_dir) if backup_dir else '',
        'approved': approved_written,
        'approved_bak': str(approved_bak) if approved_bak else '',
        'ledger_at': ledger_at,
        'commit_ok': commit_ok,
        'commit_msg': commit_msg,
        'files': {
            'auto_record': str(rec_path),
            'total_table': str(REPORTS / '待确认总表.md'),
            'queue': str(QUEUE_FILE),
            'pending_dir': str(base),
        },
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))


def cmd_main():
    ap = argparse.ArgumentParser(description='阶段1 批次收尾：pending v2 + 自动落盘校验 + 待确认总表')
    ap.add_argument('--batch', required=True, help='批次号 YYYYMMDD_HHMMSS')
    ap.add_argument('--from-pending', action='store_true', help='从现有 audit/pending/<批次>/ 读取 v1 pending')
    ap.add_argument('--decisions', help='decisions JSON（AI 产出）')
    ap.add_argument('--dry-run', action='store_true', help='预演（默认；只写 audit/dryrun/<批次>/）')
    ap.add_argument('--apply', action='store_true', help='正式执行（写 pending/队列/笔记/字典/台账/本地 commit）')
    args = ap.parse_args()
    if args.apply and args.dry_run:
        raise SystemExit('--apply 与 --dry-run 不能同时使用')
    if not args.apply:
        args.dry_run = True

    batch = args.batch
    notes = load_notes(batch)
    stages = load_stage_inputs(batch, args.decisions, args.from_pending)
    if args.apply:
        run_apply(batch, stages, notes)
    else:
        run_dry(batch, stages, notes)


if __name__ == '__main__':
    cmd_main()
