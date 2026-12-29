# -*- coding: utf-8 -*-
"""列出当前待办：当前《待确认总表》 + 12-28 前遗留的未确认批次报告。

用法:
  python -X utf8 list_unconfirmed_reports.py            # 文本
  python -X utf8 list_unconfirmed_reports.py --json     # 机器可读

判定规则（2026-12-29 阶段 1 改版）：
  - 当前待办 = audit/deferred_queue.json（中/低/待裁定累计队列）+ reports/待确认总表.md；
    队列为空/不存在 → 显示「无」。
  - 12-28 前的遗留批次（批次号前 8 位 < 20261228）：沿用旧规则看 confirmation_ledger.json 的
    confirmed/auto_applied 台账 + A_pending.json 的 status 确认证据，仍未确认且报告存在的才列出。
  - 12-28 起的新流程批次由《待确认总表》承接，不再按批次报告列为未确认。

只读，不改任何文件。
"""
import io
import json
import os
import sys

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8')
BASE = os.path.dirname(os.path.abspath(__file__))
LEDGER = os.path.join(BASE, 'confirmation_ledger.json')
QUEUE = os.path.join(BASE, 'deferred_queue.json')
LEGACY_CUTOFF = '20261228'

# status 中出现这些词即视为「已确认/已执行」的证据
CONFIRM_MARKS = ['已确认', '已执行', '确认执行', '人在场确认', '确认A', '用户确认', '授权最终执行']


def load_ledger_keys():
    keys = set()
    if not os.path.exists(LEDGER):
        return keys
    try:
        d = json.load(open(LEDGER, encoding='utf-8'))
        keys |= set((d.get('confirmed') or {}).keys())
        keys |= set((d.get('auto_applied') or {}).keys())
        keys |= set((d.get('deferred_confirmations') or {}).keys())
    except Exception:
        pass
    return keys


def status_confirmed(status):
    return any(m in status for m in CONFIRM_MARKS)


def report_path(batch):
    for name in ['综合分级报告_%s.md' % batch, 'A_分级报告_%s.md' % batch, 'A_候选_%s.md' % batch]:
        p = os.path.join(BASE, 'reports', name)
        if os.path.exists(p):
            return p
    return None


def queue_summary():
    """当前待确认总表状态。"""
    qpath = os.path.join(BASE, 'reports', '待确认总表.md')
    out = {'exists': False, 'queue_file': QUEUE, 'report': qpath, 'batches': [],
           'suggestions': 0, 'rulings': 0, 'low_words': 0, 'low_notes': 0, 'low_occurrences': 0}
    if not os.path.exists(QUEUE):
        return out
    try:
        q = json.load(open(QUEUE, encoding='utf-8'))
    except Exception:
        return out
    items = q.get('items') or []
    low = q.get('low') or {}
    out.update({
        'exists': True,
        'batches': q.get('batches') or [],
        'suggestions': sum(1 for x in items if (x.get('kind') or '').startswith('待确认改动建议')),
        'rulings': sum(1 for x in items if (x.get('kind') or '') == '需你裁定'),
        'low_words': len(low),
        'low_notes': sum(len(v.get('notes') or {}) for v in low.values()),
        'low_occurrences': sum(n.get('count', 0) for v in low.values() for n in (v.get('notes') or {}).values()),
    })
    out['has_todo'] = bool(out['batches'] or out['suggestions'] or out['rulings'] or out['low_words'])
    return out


def scan_legacy():
    confirmed = load_ledger_keys()
    pd = os.path.join(BASE, 'pending')
    unconfirmed = []
    if not os.path.isdir(pd):
        return unconfirmed
    for batch in sorted(os.listdir(pd)):
        if batch[:8] >= LEGACY_CUTOFF:
            continue  # 12-28 起由《待确认总表》承接
        bdir = os.path.join(pd, batch)
        pend = os.path.join(bdir, 'A_pending.json')
        if not os.path.isdir(bdir) or not os.path.exists(pend) or batch in confirmed:
            continue
        try:
            st = json.load(open(pend, encoding='utf-8')).get('status', '')
        except Exception:
            st = ''
        if status_confirmed(st):
            continue
        rp = report_path(batch)
        if rp is None:
            continue
        unconfirmed.append({'batch': batch, 'report': rp, 'status_tail': st[-120:]})
    return unconfirmed


def main():
    q = queue_summary()
    legacy = scan_legacy()
    if '--json' in sys.argv:
        print(json.dumps({'deferred_total': q, 'legacy_unconfirmed': legacy}, ensure_ascii=False, indent=2))
        return

    if q.get('has_todo'):
        print('当前待确认总表：有 %d 条待确认（改动建议 %d / 需你裁定 %d），低置信备查 %d 词（%d 篇 / %d 处）'
              % (q['suggestions'] + q['rulings'], q['suggestions'], q['rulings'],
                 q['low_words'], q['low_notes'], q['low_occurrences']))
        print('   报告：%s' % q['report'])
        if q['batches']:
            print('   涉及批次：%s' % '、'.join(q['batches']))
    else:
        print('当前待确认总表：无')
    print()
    if not legacy:
        print('12-28 前遗留未确认批次：无')
        return
    print('12-28 前遗留未确认批次 %d 个，请一并确认：' % len(legacy))
    for i, it in enumerate(legacy, 1):
        print('%d. 批次 %s' % (i, it['batch']))
        print('   报告：%s' % it['report'])
        print('   status：...%s' % it['status_tail'].replace('\n', ' '))


if __name__ == '__main__':
    main()
