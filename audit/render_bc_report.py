# -*- coding: utf-8 -*-
"""把 BC_pending.json 的 B/C 审核结果渲染成【单篇】分级语义审核报告。

2026-12-19 二次迭代：B/C 只出这一篇，不再另出「修改方案原版 / 优化版」两篇对照。
- 开头用「摘要：B 与 C 的差异」简洁说明两阶段结论差异；
- B 阶段、C 阶段各用独立表格展现；
- 新增「四类改动覆盖核对」表，统计 A+BC 合并后 tag/body/title/filename 的真实分布，
  强制每次确定改动时逐类核对，避免只改标签。
- 可选字段 needs_ruling 单列「需你裁定」区，官方/广泛名加粗；老批次无该字段时自动跳过。

用法:
  python -X utf8 render_bc_report.py <批次号>
  python -X utf8 render_bc_report.py            # 自动取 pending/ 下最新批次

数据源: pending/<批次>/BC_pending.json
  - reviewed: B 阶段逐条语义审核，字段 {#, tag, channel, level, verdict, note, paths}
  - c_review: C 阶段字典对照，字段 {#, tag, level, note}
  - changes: 最终要改的项（path/type/old/new/note）
  - needs_ruling: 需裁定项（可选）
  - review_note/status: 概览说明
  同时读取 pending/<批次>/A_pending.json 的 changes 用于四类覆盖统计（缺失则只用 BC）。

产出: reports/BC_分级报告_<批次号>.md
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
            os.path.exists(os.path.join(pd, d, 'BC_pending.json'))]
    return sorted(dirs)[-1]


def short(path, n=30):
    stem = path.rsplit('/', 1)[-1]
    stem = stem[:-3] if stem.endswith('.md') else stem
    return stem if len(stem) <= n else stem[:n] + '…'


def main():
    batch = pick_batch()
    pend_p = os.path.join(BASE, 'pending', batch, 'BC_pending.json')
    pend = json.load(open(pend_p, encoding='utf-8'))

    reviewed = pend.get('reviewed', [])
    c_review = pend.get('c_review', [])
    changes = pend.get('changes', [])
    needs_ruling = pend.get('needs_ruling', [])
    review_note = pend.get('review_note', '')
    status = pend.get('status', '')

    # A 阶段 changes 一起纳入四类覆盖统计
    a_pend_p = os.path.join(BASE, 'pending', batch, 'A_pending.json')
    a_changes = []
    if os.path.exists(a_pend_p):
        a_changes = json.load(open(a_pend_p, encoding='utf-8')).get('changes', [])
    type_counts = OrderedDict((k, 0) for k in ['tag', 'body', 'title', 'filename'])
    for ch in a_changes + changes:
        t = ch.get('type', 'tag')
        if t in type_counts:
            type_counts[t] += 1

    # B 分组：高/中/低（待确认并入低，因 B 阶段待确认=无法确证保持原名）
    b_groups = OrderedDict()
    for lv in ['高', '中', '低']:
        b_groups[lv] = [r for r in reviewed if r.get('level') == lv]

    # C 分组：低/已覆盖/高
    c_groups = OrderedDict()
    for lv in ['高', '低', '已覆盖']:
        c_groups[lv] = [r for r in c_review if r.get('level') == lv]

    # 已列入 changes 的标签（按 old 精确匹配）
    in_changes_tags = set(c['old'] for c in changes)

    L = []
    A = L.append
    A('# 方案 B+C 分级语义审核报告 · 批次 %s' % batch)
    A('')
    A('> 来源：`pending/%s/BC_pending.json`（reviewed = B 逐条语义审核，c_review = C 字典对照）；'
      '四类覆盖统计另读 `A_pending.json`。' % batch)
    A('> 本次只出这**一篇**报告，不再另出「修改方案原版 / 优化版」两篇对照；'
      '报告只读 pending，未改动任何笔记、未 apply、未 update-dict。')
    A('')

    # ===== 开头摘要：B 与 C 的差异 =====
    A('## 摘要：B 与 C 的差异（先看这里）')
    A('')
    A('> B（语义审核）与 C（字典对照）用不同口径看同一批笔记，这里只说**差异**，细节见下方各自表格。')
    A('')
    A('- **B 阶段（语义审核）**：预筛 %d 条 → 🔴高 %d / 🟡中 %d / ⚪低 %d；本阶段列入改动 **%d 条**。'
      % (len(reviewed), len(b_groups['高']), len(b_groups['中']), len(b_groups['低']), len(changes)))
    A('- **C 阶段（字典对照）**：对照 %d 条 → 高 %d / 低 %d / 已覆盖 %d；'
      '相对 B **新增 %d 条**，已覆盖 %d 条（A/B 已处理，不重复改）。'
      % (len(c_review), len(c_groups['高']), len(c_groups['低']), len(c_groups['已覆盖']),
         len(c_groups['高']), len(c_groups['已覆盖'])))
    if c_groups['高']:
        A('- **差异结论**：C 新增 %d 条（B 判错写且字典支持），已并入下方改动清单；'
          'B 与 C 冲突处按「原文+联网双确认」优先。' % len(c_groups['高']))
    else:
        A('- **差异结论**：C 未新增改动，与 B 语义结论一致；本次最终改动以 A+B 已确认项为准。')
    A('- **四类改动覆盖**：tag %d / body %d / title %d / filename %d（A+BC 合并）；'
      '详见下方「四类改动覆盖核对」表。'
      % (type_counts['tag'], type_counts['body'], type_counts['title'], type_counts['filename']))
    A('')
    if review_note:
        A('> 分级口径：%s' % review_note)
        A('')

    A('## 一览（先看这里）')
    A('')
    A('| 阶段 | 级别 | 条数 | 含义 | 处理 |')
    A('|---|---|---:|---|---|')
    A('| B | 🔴 高 | %d | 原文+联网双确认错写 | 已列入待确认改动 |' % len(b_groups['高']))
    A('| B | 🟡 中 | %d | 写法待定/存疑，需用户拍板 | 已列入待确认，不强推 |' % len(b_groups['中']))
    A('| B | ⚪ 低 | %d | 正确专名/术语/A阶段已处理/无法确证保持原名 | 不写入 |' % len(b_groups['低']))
    A('| C | 高 | %d | B 判错且 C 字典支持 | 优先确认 |' % len(c_groups['高']))
    A('| C | 低 | %d | 字典近似误报 / B 已判正确 | 不写入 |' % len(c_groups['低']))
    A('| C | 已覆盖 | %d | 已在 changes 或 A 阶段处理 | 不重复添加 |' % len(c_groups['已覆盖']))
    A('| 裁定 | ❓ 需裁定 | %d | 语义近似官方名 / 版本不定简称 | 默认不改，官方名加粗，对话中主动请你裁定 |' % len(needs_ruling))
    A('')
    A('**B 候选 %d 条 → 确认 %d 条；C 候选 %d 条 → 新增 %d 条。**'
      % (len(reviewed), len(changes), len(c_review), len(c_groups['高'])))
    A('')

    def b_table(gList):
        A('| # | 标签 | channel | 级别 | 判定 | 核查说明 |')
        A('|---:|---|---|---|---|---|')
        for r in gList:
            mark = ' ✅已列入待确认' if r.get('tag') in in_changes_tags else ''
            A('| %d | `%s` | %s | %s | %s | %s%s |' %
              (r.get('#', 0), r.get('tag', ''), r.get('channel', ''),
               r.get('level', ''), r.get('verdict', ''), r.get('note', ''), mark))
        A('')

    # ===== B 阶段表格 =====
    A('---')
    A('')
    A('# B 阶段表格（语义审核）')
    A('')
    A('## B · 🔴 高（%d 条）— 双确认错写' % len(b_groups['高']))
    A('')
    if b_groups['高']:
        b_table(b_groups['高'])
    else:
        A('无。')
        A('')

    A('## B · 🟡 中（%d 条）— 需你拍板' % len(b_groups['中']))
    A('')
    if b_groups['中']:
        A('写法待定或存疑，联网能查到官方写法但不强推，已列入待确认由你定夺。')
        A('')
        b_table(b_groups['中'])
    else:
        A('无。')
        A('')

    A('## B · ⚪ 低（%d 条）— 正确/不改' % len(b_groups['低']))
    A('')
    A('正确专名、标准术语、A 阶段已处理、或无法确证按铁律保持原名，全部不写入。')
    A('')
    if b_groups['低']:
        b_table(b_groups['低'])

    # ===== C 阶段表格 =====
    A('---')
    A('')
    A('# C 阶段表格（字典对照）')
    A('')
    if c_review:
        A('| # | 标签 | 级别 | 对照说明 |')
        A('|---:|---|---|---|')
        for r in c_review:
            A('| %d | `%s` | %s | %s |' %
              (r.get('#', 0), r.get('tag', ''), r.get('level', ''), r.get('note', '')))
        A('')
    else:
        A('无 C 候选。')
        A('')

    # ===== 四类改动覆盖核对 =====
    A('---')
    A('')
    A('# 四类改动覆盖核对（tag / 正文 / 标题 / 文件名）')
    A('')
    A('> 用户要求（2026-12-19）：确定改动与字典迭代前，**四类都要逐类核对**，不能只改标签。'
      '下表统计 `A_pending.json` + `BC_pending.json` 的 changes 真实分布；'
      '为 0 的类别必须确认是「逐类核对后确无错写」，而不是「根本没检查」。')
    A('')
    A('| 类别 | 本次改动数 | 本次状态 | 核对来源（必查） |')
    A('|---|---:|---|---|')
    src = {
        'tag': 'A/B/C 标签候选 + 黑名单命中',
        'body': 'A2 正文命中（须标注命中位置）+ 逐条语义核对',
        'title': 'frontmatter `title` 逐条比对',
        'filename': '笔记路径/文件名逐条比对',
    }
    for t in ['tag', 'body', 'title', 'filename']:
        n = type_counts[t]
        state = ('已改 %d 处' % n) if n else '本次 0 条 — 须确认已逐类核对且确无错写'
        A('| %s | %d | %s | %s |' % (t, n, state, src[t]))
    A('')
    A('> 注：`update-dict` 对 tag/body/title/filename 四类 old 都写黑名单、对所有 type 的 new token 写白名单；'
      '字典迭代前须确认本表四类都已核对。')
    A('')

    # ===== 需裁定项 =====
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

    # ===== 改动清单 =====
    A('---')
    A('')
    A('## 待确认改动清单（%d 条）' % len(changes))
    A('')
    if changes:
        A('> 以 `pending/%s/BC_pending.json` 的 changes 为准；A 阶段改动以 `A_pending.json` 为准。'
          'A 确认后连跑链路直接 apply，不再单独确认 B/C。' % batch)
        A('')
        by = OrderedDict()
        for c in changes:
            by.setdefault(c['path'], []).append(c)
        A('| # | 笔记 | type | 改动 | 说明 |')
        A('|---:|---|---|---|---|')
        i = 0
        for path, cs in by.items():
            for c in cs:
                i += 1
                A('| %d | `%s` | %s | `%s` → `%s` | %s |' %
                  (i, short(path, 36), c.get('type', ''), c.get('old', ''),
                   c.get('new', ''), c.get('note', '')))
        A('')
    else:
        A('无。C 无新增改动，与 B 结论一致。')
        A('')

    A('## 下一步')
    A('')
    A('1. A 报告已确认 → 连跑链路以 pending 路径 apply（不写 approved），不再单独确认 B/C。')
    A('2. apply 后进阶段 D：把 A/BC 的 changes 写进 `approved/A_approved.json` 和 `BC_approved.json` 标准名。')
    A('3. **字典迭代前先看上方「四类改动覆盖核对」表**：tag/body/title/filename 四类必须都已逐类核对。')
    A('4. 需裁定项（语义近似官方名 / 版本简称）默认不改，请给出裁定口径后再更新报告/清单。')
    A('5. 收尾：清理 verify 校验产物（`reports/A_候选_verify.md/.json`）。')
    A('')

    out = os.path.join(BASE, 'reports', 'BC_分级报告_%s.md' % batch)
    with open(out, 'w', encoding='utf-8') as f:
        f.write('\n'.join(L))
    print('written:', out)
    print('B:', {k: len(v) for k, v in b_groups.items()},
          '| C:', {k: len(v) for k, v in c_groups.items()},
          '| changes:', len(changes), '| types:', dict(type_counts))


if __name__ == '__main__':
    main()
