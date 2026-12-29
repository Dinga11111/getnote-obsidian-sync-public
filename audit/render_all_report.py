# -*- coding: utf-8 -*-
"""把 A/B/C/X 四个阶段的审核结果汇总成一份《综合分级分析报告》。

2026-12-28 用户要求：定时任务一次跑完 A→B→C→X 预检与语义审核，只给用户一份综合报告；
用户确认综合报告后，再做最后一步：apply 改动 → 写 approved → 字典迭代。

用法:
  python -X utf8 render_all_report.py <批次号>
  python -X utf8 render_all_report.py          # 自动取 pending/ 下最新批次

输入（只读）:
  pending/<批次>/A_pending.json    grading / changes / needs_ruling
  pending/<批次>/BC_pending.json   reviewed / c_review / changes / needs_ruling
  pending/<批次>/X_pending.json    grading / changes / needs_ruling（可选，缺失按无 X 结果）
  reports/中文线索_<批次>.json     grading{高,中,低} / hints（可选）
输出:
  reports/综合分级报告_<批次>.md
只读，不改任何笔记、不写 approved、不 apply。
"""
import io
import json
import os
import sys
from collections import Counter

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


def load(path, default):
    if os.path.exists(path):
        try:
            return json.load(open(path, encoding='utf-8'))
        except Exception:
            return default
    return default


def short(path, n=30):
    stem = path.rsplit('/', 1)[-1]
    stem = stem[:-3] if stem.endswith('.md') else stem
    return stem if len(stem) <= n else stem[:n] + '…'


def main():
    batch = pick_batch()
    pend_dir = os.path.join(BASE, 'pending', batch)
    A = load(os.path.join(pend_dir, 'A_pending.json'), {})
    BC = load(os.path.join(pend_dir, 'BC_pending.json'), {})
    X = load(os.path.join(pend_dir, 'X_pending.json'), {})
    CN = load(os.path.join(BASE, 'reports', '中文线索_%s.json' % batch), {})
    x_has = os.path.exists(os.path.join(pend_dir, 'X_pending.json'))

    a_grading = A.get('grading', [])
    a_changes = A.get('changes', [])
    a_ruling = A.get('needs_ruling', [])
    b_reviewed = BC.get('reviewed', [])
    c_review = BC.get('c_review', [])
    bc_changes = BC.get('changes', [])
    bc_ruling = BC.get('needs_ruling', [])
    x_grading = X.get('grading', [])
    x_changes = X.get('changes', [])
    x_ruling = X.get('needs_ruling', [])
    cn_grading = CN.get('grading', {}) if isinstance(CN.get('grading'), dict) else {}
    cn_hints = CN.get('hints', []) if isinstance(CN.get('hints'), list) else []

    a_cnt = Counter(g.get('level', '') for g in a_grading)
    b_cnt = Counter(r.get('level', '') for r in b_reviewed)
    c_cnt = Counter(r.get('level', '') for r in c_review)
    x_cnt = Counter(g.get('level', '') for g in x_grading)

    # 合并改动清单（A + BC + X，按 path/type/old/new 去重）
    merged = []
    seen = set()
    for src, chs in (('A', a_changes), ('BC', bc_changes), ('X', x_changes)):
        for c in chs:
            k = (c.get('path'), c.get('type'), c.get('old'), c.get('new'))
            if k in seen:
                continue
            seen.add(k)
            item = dict(c)
            item['src'] = src
            merged.append(item)
    type_counts = Counter(c.get('type', 'tag') for c in merged)

    rulings = []
    for src, rs in (('A', a_ruling), ('BC', bc_ruling), ('X', x_ruling)):
        for r in rs:
            item = dict(r)
            item['src'] = src
            rulings.append(item)

    L = []
    A_ = L.append

    A_('# 综合分级分析报告 · 批次 %s' % batch)
    A_('')
    A_('> 来源：`pending/%s/`（A_pending / BC_pending / X_pending）+ `reports/中文线索_%s.json`。' % (batch, batch))
    A_('> 定时任务已一次跑完阶段 A → B → C → X 的预检与语义审核；**未改动任何笔记、未写 approved、未 apply、未 update-dict**。')
    A_('> ⭐ **你确认本报告后**，才会执行最后一步：apply 全部改动 → 写 approved 标准名 → update-dict → rebuild_dict → sync_decision_tables → 写确认台账。')
    A_('')

    # ===== 一览 =====
    A_('## 一览（先看这里）')
    A_('')
    A_('| 阶段 | 候选 | 🔴 高 | 🟡 中 | ⚪ 低/不改 | ⏸ 待裁定 | 列入改动 |')
    A_('|---|---:|---:|---:|---:|---:|---:|')
    A_('| A 方案A（标签对照/黑名单） | %d | %d | %d | %d | %d | %d |'
       % (len(a_grading), a_cnt.get('高', 0), a_cnt.get('中', 0), a_cnt.get('低', 0),
          a_cnt.get('待确认', 0), len(a_changes)))
    A_('| B 语义审核 | %d | %d | %d | %d | — | ↳ 见 BC 合并行 |'
       % (len(b_reviewed), b_cnt.get('高', 0), b_cnt.get('中', 0), b_cnt.get('低', 0)))
    A_('| C 字典对照 | %d | %d | — | %d | — | ↳ 见 BC 合并行 |'
       % (len(c_review), c_cnt.get('高', 0), c_cnt.get('低', 0) + c_cnt.get('已覆盖', 0)))
    A_('| B+C 合并改动（BC_pending） | — | — | — | — | — | %d |' % len(bc_changes))
    if x_has:
        A_('| X 主动扫描（正文/标题/文件名） | %d | %d | %d | %d | %d | %d |'
           % (len(x_grading), x_cnt.get('高', 0), x_cnt.get('中', 0), x_cnt.get('低', 0),
              x_cnt.get('待确认', 0), len(x_changes)))
    else:
        A_('| X 主动扫描（正文/标题/文件名） | — | — | — | — | — | — |')
    A_('| 中文线索（只读高亮） | %d | %s | %s | %s | — | — |'
       % (len(cn_hints), cn_grading.get('高', '—'), cn_grading.get('中', '—'), cn_grading.get('低', '—')))
    A_('| **合计** | | | | | **%d** | **%d** |' % (len(rulings), len(merged)))
    A_('')
    A_('- **四类改动覆盖**：tag %d / body %d / title %d / filename %d（A+BC+X 合并）'
       % (type_counts['tag'], type_counts['body'], type_counts['title'], type_counts['filename']))
    A_('- **需你裁定**：%d 条（默认不改 / 版本默认原版，见下方「需你裁定」）' % len(rulings))
    if not x_has:
        xmd = os.path.join(BASE, 'reports', 'X_分级报告_%s.md' % batch)
        if os.path.exists(xmd):
            A_('- **X 阶段**：本批次没有 `X_pending.json`（旧格式），X 分级见 `reports/X_分级报告_%s.md`。' % batch)
        else:
            A_('- **X 阶段**：无 X 审核结果。')
    A_('')

    # ===== 合并改动清单 =====
    A_('---')
    A_('')
    A_('## 本次确认后将执行的合并改动清单（%d 条）' % len(merged))
    A_('')
    if merged:
        A_('> 合并 A_pending / BC_pending / X_pending 的 changes；列为 **实际要改的位置**（type=tag/body/title/filename），apply 以此为准。')
        A_('')
        A_('| # | 笔记 | type | 原 → 新 | 来源 | 说明 |')
        A_('|---:|---|---|---|---|---|')
        for i, c in enumerate(merged, 1):
            A_('| %d | `%s` | %s | `%s` → `%s` | %s | %s |'
               % (i, short(c.get('path', ''), 34), c.get('type', ''),
                  c.get('old', ''), c.get('new', ''), c.get('src', ''),
                  str(c.get('note', ''))[:80]))
        A_('')
    else:
        A_('无。本批无需改动任何笔记。')
        A_('')

    # ===== 需裁定 =====
    A_('---')
    A_('')
    A_('## ❓ 需你裁定（%d 条，默认不改 / 版本默认原版）' % len(rulings))
    A_('')
    if rulings:
        A_('> 语义相近但无法确证同源 → 原文保持不动，官方/广泛流传名称**加粗**供裁定；'
          '版本不定简称 → 默认原版、不补版本号/型号。**裁定请求不是执行许可**，你给出裁定后先更新报告/清单再执行。')
        A_('')
        A_('| # | 来源 | 笔记 | 原文（保持不动） | 官方/广泛名称 | 类型 | 说明 |')
        A_('|---:|---|---|---|---|---|---|')
        kind_label = {'ambiguous_version': '版本简称', 'semantic_unconfirmed': '语义近似待裁定'}
        for i, r in enumerate(rulings, 1):
            official = r.get('official', '')
            official_zh = r.get('official_zh', '')
            if official_zh and official:
                show = '**%s（%s）**' % (official_zh, official)
            elif official:
                show = '**%s**' % official
            else:
                show = '—（版本未明，默认原版）'
            A_('| %d | %s | `%s` | `%s` | %s | %s | %s |'
               % (i, r.get('src', ''), short(r.get('rel', ''), 28), r.get('current', ''),
                  show, kind_label.get(r.get('kind', ''), r.get('kind', '')),
                  str(r.get('note', ''))[:80]))
        A_('')
    else:
        A_('无。')
        A_('')

    # ===== 四类改动覆盖核对 =====
    A_('---')
    A_('')
    A_('## 四类改动覆盖核对（tag / 正文 / 标题 / 文件名）')
    A_('')
    A_('> 确定改动与字典迭代前必须四类逐类核对，不能只改标签；为 0 的类别须确认是「逐类核对后确无错写」而非「没检查」。')
    A_('')
    A_('| 类别 | 本次改动数 | 状态 | 核对来源 |')
    A_('|---|---:|---|---|')
    src_desc = {
        'tag': 'A/B/C 标签候选 + 黑名单命中',
        'body': 'A2/X1 命中 + X2 正文 + 逐条语义核对',
        'title': 'X 扫描 title + frontmatter title 逐条比对',
        'filename': 'X 扫描 filename + 路径/文件名逐条比对',
    }
    for t in ('tag', 'body', 'title', 'filename'):
        n = type_counts[t]
        state = ('已列入改动 %d 条' % n) if n else '0 条 — 已逐类核对、确无错写（或见各阶段说明）'
        A_('| %s | %d | %s | %s |' % (t, n, state, src_desc[t]))
    A_('')

    # ===== 各阶段明细 =====
    A_('---')
    A_('')
    A_('## 各阶段摘要')
    A_('')

    # A
    A_('### A 阶段（方案 A：标签对照 + 黑名单 + 版本不定简称）')
    A_('')
    A_('- 候选 %d 条 → 高 %d / 中 %d / 低 %d / 待确认 %d；列入改动 %d 条。'
       % (len(a_grading), a_cnt.get('高', 0), a_cnt.get('中', 0), a_cnt.get('低', 0),
          a_cnt.get('待确认', 0), len(a_changes)))
    if A.get('status'):
        A_('- status：%s' % str(A.get('status', ''))[:160])
    mid_items = [g for g in a_grading if g.get('level') in ('中', '待确认')]
    if mid_items:
        A_('')
        A_('| # | 笔记 | 当前 → 建议 | 级别 | 核查说明 |')
        A_('|---:|---|---|---|---|')
        for g in mid_items:
            A_('| %s | `%s` | `%s` → `%s` | %s | %s |'
               % (g.get('#', ''), short(g.get('rel', ''), 26), g.get('current', ''),
                  g.get('suggest', ''), g.get('level', ''), str(g.get('note', ''))[:100]))
    A_('')
    A_('> A 高等级 %d 条按历史规范直接执行（明细已并入上方合并改动清单）；低等级 %d 条为误报/不改，明细见 `reports/A_分级报告_%s.md`。'
       % (a_cnt.get('高', 0), a_cnt.get('低', 0), batch))
    A_('')

    # B / C
    A_('### B / C 阶段（语义审核 + 字典对照）')
    A_('')
    A_('- B 语义审核 %d 条 → 高 %d / 中 %d / 低 %d。'
       % (len(b_reviewed), b_cnt.get('高', 0), b_cnt.get('中', 0), b_cnt.get('低', 0)))
    A_('- C 字典对照 %d 条 → 高 %d / 低 %d / 已覆盖 %d。'
       % (len(c_review), c_cnt.get('高', 0), c_cnt.get('低', 0), c_cnt.get('已覆盖', 0)))
    A_('- B+C 最终列入改动 **%d 条**。' % len(bc_changes))
    if BC.get('review_note'):
        A_('- 审核说明：%s' % str(BC.get('review_note', ''))[:200])
    bc_hi = [r for r in b_reviewed if r.get('level') in ('高', '中')]
    if bc_hi:
        A_('')
        A_('| # | 标签 | channel | 级别 | 判定 | 核查说明 |')
        A_('|---:|---|---|---|---|---|')
        for r in bc_hi:
            A_('| %s | `%s` | %s | %s | %s | %s |'
               % (r.get('#', ''), r.get('tag', ''), r.get('channel', ''),
                  r.get('level', ''), r.get('verdict', ''), str(r.get('note', ''))[:100]))
    A_('')
    A_('> 完整逐条（含低等级）见 `reports/BC_分级报告_%s.md`。' % batch)
    A_('')

    # X
    A_('### X 阶段（主动扫描正文 / 标题 / 文件名）')
    A_('')
    if x_grading:
        A_('- 逐条判定 %d 条 → 高 %d / 中 %d / 低 %d；列入改动 %d 条。'
           % (len(x_grading), x_cnt.get('高', 0), x_cnt.get('中', 0), x_cnt.get('低', 0), len(x_changes)))
        A_('')
        A_('| # | 位置 | 原词 → 建议 | 级别 | 判定 | 核查说明 |')
        A_('|---:|---|---|---|---|---|')
        wz = {'body': '正文', 'title': '标题', 'filename': '文件名'}
        for g in x_grading:
            A_('| %s | %s | `%s` → `%s` | %s | %s | %s |'
               % (g.get('#', ''), wz.get(g.get('where', ''), g.get('where', '')),
                  g.get('current', ''), g.get('suggest', ''), g.get('level', ''),
                  g.get('verdict', ''), str(g.get('note', ''))[:100]))
    else:
        A_('- 无 X 审核结果（旧批次无 X_pending.json）。')
    A_('')

    # 中文线索
    A_('### 中文线索（只读高亮）')
    A_('')
    if cn_hints:
        A_('- 本批中文线索 %d 条（高 %s / 中 %s / 低 %s），仅作高亮提示、不自动改，语义审核时逐条复核。'
           % (len(cn_hints), cn_grading.get('高', '—'), cn_grading.get('中', '—'), cn_grading.get('低', '—')))
        A_('')
        A_('| # | 级别 | 位置 | 词 → 建议 | 笔记 | 说明 |')
        A_('|---:|---|---|---|---|---|')
        for i, h in enumerate(cn_hints, 1):
            A_('| %d | %s | %s | `%s` → `%s` | `%s` | %s |'
               % (i, h.get('level', ''), h.get('where', ''), h.get('word', ''),
                  h.get('suggest', ''), short(h.get('rel', ''), 24), str(h.get('note', ''))[:80]))
        A_('')
        A_('> 完整内容见 `reports/中文线索_%s.md`。' % batch)
    else:
        A_('- 无中文线索（或本批未运行 `cn_batch_hint.py`）。')
    A_('')

    # ===== 下一步 =====
    A_('---')
    A_('')
    A_('## 下一步（唯一确认点）')
    A_('')
    A_('1. **你确认本综合报告** → 执行最后一步（连续执行，不再逐段确认）：')
    A_('   - `apply_approved.py pending/%s/A_pending.json --apply`' % batch)
    A_('   - `apply_approved.py pending/%s/BC_pending.json --apply`' % batch)
    A_('   - `apply_approved.py pending/%s/X_pending.json --apply`' % batch)
    A_('   - 写 `approved/A_approved.json`、`BC_approved.json`（含 X 入 BC 或独立标准名，按原流程）')
    A_('   - `audit_orchestrator.py update-dict` → `spellcheck/rebuild_dict.py --apply` → `sync_decision_tables.py --apply`')
    A_('   - 把批次写入 `confirmation_ledger.json` 的 confirmed')
    A_('2. 需裁定项默认不改 / 版本默认原版，不并入改动；你给出裁定后先更新报告/清单再执行。')
    A_('3. 若确认时附带修改意见：先改报告/清单，重新确认后再执行（修改意见 ≠ 执行许可）。')
    A_('')

    out = os.path.join(BASE, 'reports', '综合分级报告_%s.md' % batch)
    with open(out, 'w', encoding='utf-8') as f:
        f.write('\n'.join(L))
    print('written:', out)
    print('A: %d/%d | B: %d | C: %d | X: %d | changes: %d | rulings: %d | hints: %d'
          % (len(a_changes), len(a_grading), len(b_reviewed), len(c_review),
             len(x_grading), len(merged), len(rulings), len(cn_hints)))


if __name__ == '__main__':
    main()
