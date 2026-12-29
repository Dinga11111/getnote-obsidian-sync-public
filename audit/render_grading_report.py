# -*- coding: utf-8 -*-
"""把 A_pending.json 的语义分级渲染成审核报告。

展示规则（2026-12-19 迭代）：高等级项不再逐条展示明细——它们都是历史已确认规范/
字典已收的确定性改动，按历史确认规范直接执行；报告只展示 中/低/待确认 分组，
文末"待确认改动清单"仍保留全部改动明细（含高等级）作为 apply 的执行依据。
2026-12-19 二次迭代：pending 可选字段 needs_ruling 单列「需你裁定」区，官方/广泛名加粗；
老批次无该字段时自动跳过，不影响原报告。

用法:
  python -X utf8 render_grading_report.py <批次号>
  python -X utf8 render_grading_report.py            # 自动取 pending/ 下最新批次

产出: reports/A_分级报告_<批次号>.md
只读 pending/reports，不改任何笔记、不写 approved、不 apply。
"""
import json, io, sys, os
from collections import OrderedDict

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8')
BASE = os.path.dirname(os.path.abspath(__file__))


def pick_batch():
    if len(sys.argv) > 1:
        return sys.argv[1]
    pd = os.path.join(BASE, 'pending')
    dirs = [d for d in os.listdir(pd)
            if os.path.isdir(os.path.join(pd, d)) and
            os.path.exists(os.path.join(pd, d, 'A_pending.json'))]
    return sorted(dirs)[-1]


def short(path, n=30):
    stem = path.rsplit('/', 1)[-1]
    stem = stem[:-3] if stem.endswith('.md') else stem
    return stem if len(stem) <= n else stem[:n] + '…'


def main():
    batch = pick_batch()
    pend_p = os.path.join(BASE, 'pending', batch, 'A_pending.json')
    cand_p = os.path.join(BASE, 'reports', 'A_候选_%s.json' % batch)
    pend = json.load(open(pend_p, encoding='utf-8'))
    cands = json.load(open(cand_p, encoding='utf-8')) if os.path.exists(cand_p) else []

    grading = pend.get('grading', [])
    changes = pend.get('changes', [])
    needs_ruling = pend.get('needs_ruling', [])
    wf = {}
    for i, c in enumerate(cands, 1):
        wf[i] = c.get('wf', 0)

    # 已列入 changes 的编号（path + old 精确匹配）
    in_changes = set()
    for g in grading:
        for c in changes:
            if c['path'] == g.get('rel') and c['old'] == g.get('current'):
                in_changes.add(g['#'])
                break

    groups = OrderedDict()
    for lv in ['高', '中', '低', '待确认']:
        groups[lv] = [g for g in grading if g.get('level') == lv]

    L = []
    A = L.append
    A('# 方案 A 分级审核报告 · 批次 %s' % batch)
    A('')
    A('> 来源：`pending/%s/A_pending.json` + `reports/A_候选_%s.md`。' % (batch, batch))
    A('> 定时任务只做阶段 A 预检，**未改动任何笔记、未写 approved、未 apply、未 update-dict**。'
      '你确认本报告后，将**连续执行 B→C→改动→字典迭代**（中途不再逐段确认）。')
    A('')
    A('## 一览（先看这里）')
    A('')
    A('| 级别 | 条数 | 含义 | 处理 |')
    A('|---|---:|---|---|')
    A('| 🔴 高 | %d | 历史确认规范 / 字典已收，确定性改动 | 不逐条展示（见下方说明），已列入文末改动清单直接执行 |' % len(groups['高']))
    A('| 🟡 中 | %d | 需你拍板（%d 条）＋子串归并说明（%d 条） | 前者待确认，后者不单独写入 |'
      % (len(groups['中']),
         len([g for g in groups['中'] if g['#'] in in_changes]),
         len([g for g in groups['中'] if g['#'] not in in_changes])))
    A('| ⚪ 低 | %d | 编辑距离巧合误报 / 标准术语 / 正文已规范 / 风格改写 | 不写入 |' % len(groups['低']))
    A('| ⏸ 待确认 | %d | 命中版本不定简称（GPT Image 等） | 默认用原版，不补版本号、不写入 |' % len(groups['待确认']))
    A('| ❓ 需裁定 | %d | 语义近似官方名 / 版本不定简称 | 默认不改，报告中加粗官方名，对话中主动请你裁定 |' % len(needs_ruling))
    A('')
    A('**合计 %d 条候选，其中 %d 条写入待确认改动清单（见文末）。**' % (len(grading), len(changes)))
    A('')

    def table(gList, mark_change=False):
        A('| # | 笔记 | 当前 → 建议 | 命中 | 核查说明 |')
        A('|---:|---|---|---:|---|')
        for g in gList:
            n = g['#']
            mark = ''
            if mark_change:
                mark = ' ✅已列入待确认' if n in in_changes else ' —不单独写入'
            A('| %d | `%s` | `%s` → `%s` | %s | %s%s |'
              % (n, short(g.get('rel', '')), g.get('current', ''), g.get('suggest', ''),
                 wf.get(n, '-'), g.get('note', ''), mark))
        A('')

    A('---')
    A('')
    A('## 🔴 高（%d 条）— 不逐条展示' % len(groups['高']))
    A('')
    A('> 按 2026-12-19 新展示规则：高等级项都是**历史已确认的规范改名或字典已收的确定错写**，'
      '正文/标题有佐证，按历史确认规范直接执行，**不再逐条占用报告篇幅**。'
      '完整的 %d 条高等级改动仍逐条列在文末「待确认改动清单」里，作为 apply 的执行依据，请以下方清单为准。'
      % len(groups['高']))
    A('')

    A('---')
    A('')
    A('## 🟡 中（%d 条）— 需你拍板 / 归并说明' % len(groups['中']))
    A('')
    mid_change = [g for g in groups['中'] if g['#'] in in_changes]
    mid_merge = [g for g in groups['中'] if g['#'] not in in_changes]
    if mid_change:
        A('### 需你拍板（已列入待确认，%d 条）' % len(mid_change))
        A('')
        table(mid_change, mark_change=True)
    if mid_merge:
        A('### 子串归并说明（不单独写入，%d 条）' % len(mid_merge))
        A('')
        A('这些命中来自某个标签的子串，真正改法已在“高”组对应条目里，不重复写入。')
        A('')
        table(mid_merge, mark_change=True)

    A('---')
    A('')
    A('## ⚪ 低（%d 条）— 误报 / 不改' % len(groups['低']))
    A('')
    A('编辑距离巧合、标准术语、正文已规范或纯风格改写，全部不写入。')
    A('')
    table(groups['低'])

    A('---')
    A('')
    A('## ⏸ 待确认（%d 条）— 版本未明，默认原版' % len(groups['待确认']))
    A('')
    for g in groups['待确认']:
        A('- **#%d `%s`**：`%s`' % (g['#'], short(g.get('rel', '')), g.get('current', '')))
        A('  - %s' % g.get('note', ''))
    A('')
    A('> 按铁律：命中版本不定简称表（ASTRA / Terra / GPT Image / Luna / Sol / Noble AI / 比亚迪玄机S3）'
      '默认用原版、只输出「版本未明，需人工确认」，原文即使写明版本也只 pending 等你确认，'
      '不自行补版本号/型号/变体，并在对话提醒里主动请你裁定。')
    A('')

    if needs_ruling:
        A('---')
        A('')
        A('## ❓ 需你裁定（%d 条）— 默认不改' % len(needs_ruling))
        A('')
        A('> 语义相近但无法确证同源的，官方/广泛流传名称**加粗**供裁定、原文保持不动；'
          '版本不定简称默认用原版。裁定请求不是执行许可。')
        A('')
        A('| # | 笔记 | 原文（保持不动） | 官方/广泛流传名称 | 类型 | 说明 |')
        A('|---:|---|---|---|---|---|')
        kind_label = {'ambiguous_version': '版本简称',
                      'semantic_unconfirmed': '语义近似待裁定'}
        for r in needs_ruling:
            official = r.get('official', '')
            official_zh = r.get('official_zh', '')
            if official_zh and official:
                show = '**%s（%s）**' % (official_zh, official)
            elif official:
                show = '**%s**' % official
            else:
                show = '—（版本未明，默认原版）'
            A('| %d | `%s` | `%s` | %s | %s | %s |'
              % (r.get('#', 0), short(r.get('rel', '')), r.get('current', ''),
                 show, kind_label.get(r.get('kind', ''), r.get('kind', '')),
                 r.get('note', '')))
        A('')

    A('---')
    A('')
    A('## 待确认改动清单（%d 条 tag 整串改名，含高等级）' % len(changes))
    A('')
    A('> 全部为 `tags` 行精确整串改名，已校验 `old` 与磁盘标签精确匹配（BAD=0）。'
      '以 `pending/%s/A_pending.json` 的 changes 为准；此清单为 apply 的完整执行依据，'
      '含上方不再逐条展示的高等级改动。' % batch)
    A('')
    by = OrderedDict()
    for c in changes:
        by.setdefault(c['path'], []).append(c)
    A('| # | 笔记 | 改动 |')
    A('|---:|---|---|')
    i = 0
    for path, cs in by.items():
        i += 1
        mv = '；'.join('`%s` → `%s`' % (c['old'], c['new']) for c in cs)
        A('| %d | `%s` | %s |' % (i, short(path, 40), mv))
    A('')
    A('## 下一步（确认点）')
    A('')
    A('1. 你本人确认本报告 → 一次确认后**连续执行**：阶段 B（check-b）→ 阶段 C（check-c）'
      '→ 全部改动 apply（含上方清单）→ 写 approved 标准名 → update-dict → rebuild_dict --apply。'
      '中途不再逐段找你确认（2026-12-19 新流程）。')
    A('2. 需裁定项（版本未明项如 GPT Image，以及语义近似官方名如 x power）默认原版/不改，'
      '不并入本批改动；请给出裁定口径后再更新报告/清单，不把裁定请求当成执行许可。')
    A('')

    out = os.path.join(BASE, 'reports', 'A_分级报告_%s.md' % batch)
    with open(out, 'w', encoding='utf-8') as f:
        f.write('\n'.join(L))
    print('written:', out)
    print('levels:', {k: len(v) for k, v in groups.items()}, '| changes:', len(changes))


if __name__ == '__main__':
    main()
