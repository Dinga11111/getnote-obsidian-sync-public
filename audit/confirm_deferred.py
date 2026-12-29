# -*- coding: utf-8 -*-
"""待确认总表「确认补做 + 清零归档」（阶段 1 收尾）。

用法：
  python -X utf8 confirm_deferred.py --all --dry-run           # 预演：全部确认
  python -X utf8 confirm_deferred.py --all --apply
  python -X utf8 confirm_deferred.py --except DQ-0002,DQ-0005 --apply
  python -X utf8 confirm_deferred.py --decisions decisions.json --apply

语义：
  - --all：所有「待确认改动建议」补做落盘；「需你裁定」默认不改（不进提示表）；低置信备查默认不改并清零。
  - --except IDS：「除某些外都确认」：列出的条目改为不改，并写提示表（decision_ledger persist=false，按 old 语种自动 lang=zh/en → 中文 homophone_puns.tsv / 英文 en_hints.tsv）。
  - --decisions：逐条裁定 JSON，格式 {"items": {"DQ-0001": {"action": "apply"|"decline"|"keep",
    "change": {...可选覆盖...}, "hint": true|false, "kind": "...", "clue": "..."}}}；
    未列出的「待确认改动建议」按不改（不进提示表）处理，「需你裁定」默认不改。
  - 执行前二次校验磁盘：old 已不存在/已改的标 obsolete 跳过；能执行的先统一备份
    `知识库文件夹_待确认补做_<时间戳>` → 写 `approved/Deferred_<时间戳>_approved.json` → update-dict →
    rebuild_dict --apply → sync_decision_tables --apply → 写 confirmation_ledger.deferred_confirmations →
    本地 git commit（不 push）→ 归档 `deferred_archive/deferred_queue_<时间戳>.json` → 清零队列与总表。
  - 默认预演，加 --apply 才写入。
"""
import argparse
import collections
import datetime
import json
import pathlib
import re
import sys

HERE = pathlib.Path(__file__).parent
sys.path.insert(0, str(HERE))
import finalize_batch as FB  # noqa: E402

ARCHIVE_DIR = HERE / 'deferred_archive'
DECISION_LEDGER = HERE / 'decision_ledger.json'


def load_decisions(path):
    d = json.load(open(path, encoding='utf-8'))
    return d.get('items') or {}


def build_plan(queue, all_flag, except_ids, decisions):
    """把队列条目 + 用户确认方式变成逐条动作。action ∈ apply/decline_hint/decline_plain/keep。"""
    overrides = decisions or {}
    actions = []
    for it in (queue.get('items') or []):
        iid = it.get('id', '')
        kind_item = it.get('kind', '')
        base_change = it.get('change') if isinstance(it.get('change'), dict) else None
        ov = overrides.get(iid)
        act = {'id': iid, 'item': it, 'kind': kind_item}
        if ov is not None:
            a = (ov.get('action') or '').strip()
            if a == 'apply':
                ch = ov.get('change') or base_change
                if not ch or not ch.get('old') or not ch.get('new'):
                    act.update(action='decline_plain', reason='逐条裁定为 apply 但缺少可执行 change，按不改处理')
                else:
                    act.update(action='apply', source='用户逐条裁定',
                               change={k: ch.get(k) for k in ('path', 'type', 'old', 'new')})
            elif a == 'decline':
                hint = bool(ov.get('hint', False))
                ch = base_change or {}
                old = ch.get('old') or it.get('word') or it.get('current', '')
                new = ch.get('new') or it.get('suggest', '')
                if hint and old and new:
                    act.update(action='decline_hint', kind=ov.get('kind') or '用户裁定不改',
                               clue=ov.get('clue') or it.get('reason') or it.get('note') or '',
                               hint_old=old, hint_new=new)
                else:
                    act.update(action='decline_plain', reason=ov.get('reason') or '用户裁定不改（不进提示表）')
            elif a == 'keep':
                act.update(action='keep', reason=ov.get('reason') or '保留原样（本次不改）')
            else:
                raise SystemExit(f'decisions 中 {iid} 的 action 无法识别: {a!r}（应为 apply/decline/keep）')
        elif all_flag or except_ids is not None:
            if except_ids and iid in except_ids:
                if kind_item == '待确认改动建议' and base_change:
                    act.update(action='decline_hint', kind='用户裁定不改',
                               clue=it.get('reason') or it.get('note') or '',
                               hint_old=base_change.get('old', ''), hint_new=base_change.get('new', ''))
                else:
                    act.update(action='decline_plain', reason='用户排除确认（不改）')
            elif kind_item == '待确认改动建议' and base_change:
                act.update(action='apply', source='批量确认',
                           change={k: base_change.get(k) for k in ('path', 'type', 'old', 'new')})
            elif kind_item == '需你裁定':
                act.update(action='keep', reason='批量确认未给具体裁定口径，默认不改')
            else:
                act.update(action='decline_plain', reason='无可执行改法，默认不改')
        else:
            if kind_item == '待确认改动建议':
                act.update(action='decline_plain', reason='逐条裁定未列出，默认不改（不进提示表）')
            else:
                act.update(action='keep', reason='逐条裁定未列出，默认不改')
        actions.append(act)
    return actions


def validate_apply_targets(actions):
    """二次校验：仅磁盘上仍可执行的 apply 动作进入 valid，其余列入 skipped(obsolete)。"""
    valid, skipped = [], []
    for act in actions:
        if act['action'] != 'apply':
            continue
        state, detail = FB.live_change_state(act['change'])
        if state == 'pending':
            valid.append(act)
        else:
            skipped.append({'id': act['id'], 'state': state, 'detail': detail, 'change': act['change']})
    return valid, skipped


def brief(act):
    it = act['item']
    ch = act.get('change') or {}
    return {'id': act['id'], 'item_kind': act['kind'],
            'old': ch.get('old') or act.get('hint_old') or it.get('word') or it.get('current', ''),
            'new': ch.get('new') or act.get('hint_new') or it.get('suggest', ''),
            'reason': act.get('reason', '')}


def lang_of(old):
    """按 old 是否含中文判定提示表语种（zh → homophone_puns.tsv；en → en_hints.tsv）。"""
    return 'zh' if re.search(r'[\u4e00-\u9fff]', old or '') else 'en'


def update_decision_ledger(hint_actions, stamp):
    """把「不改但疑似错写」的条目写入 decision_ledger（persist=false），供提示表同步。"""
    if not hint_actions:
        return []
    d = FB.read_json(DECISION_LEDGER) or {'schema': 'decision-ledger-v1', 'decisions': []}
    decisions = d.setdefault('decisions', [])
    idx = {x.get('old'): i for i, x in enumerate(decisions)}
    added = []
    for act in hint_actions:
        old, new = act.get('hint_old', ''), act.get('hint_new', '')
        if not old or not new:
            continue
        entry = {'old': old, 'new': new, 'persist': False,
                 'lang': lang_of(old),
                 'kind': act.get('kind') or '用户裁定不改',
                 'clue': act.get('clue') or '',
                 'src': f'待确认补做_{stamp}'}
        if old in idx:
            decisions[idx[old]] = entry
        else:
            idx[old] = len(decisions)
            decisions.append(entry)
        added.append({'old': old, 'new': new})
    DECISION_LEDGER.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding='utf-8')
    return added


def update_confirmation_ledger(stamp, entry):
    led = FB.read_json(FB.LEDGER) or {'schema': 'confirmation-ledger-v1', 'confirmed': {}}
    led.setdefault('confirmed', {})
    led.setdefault('auto_applied', {})
    led.setdefault('deferred_confirmations', {})
    led['deferred_confirmations'][stamp] = entry
    led['updated_at'] = entry['at']
    FB.LEDGER.write_text(json.dumps(led, ensure_ascii=False, indent=2), encoding='utf-8')


def archive_and_reset(queue, stamp):
    ARCHIVE_DIR.mkdir(parents=True, exist_ok=True)
    arch = ARCHIVE_DIR / f'deferred_queue_{stamp}.json'
    arch.write_text(json.dumps(queue, ensure_ascii=False, indent=2), encoding='utf-8')
    empty = FB.empty_queue()
    FB.QUEUE_FILE.write_text(json.dumps(empty, ensure_ascii=False, indent=2), encoding='utf-8')
    FB.REPORTS.mkdir(parents=True, exist_ok=True)
    (FB.REPORTS / '待确认总表.md').write_text(FB.render_total_md(empty), encoding='utf-8')
    return arch


def main():
    ap = argparse.ArgumentParser(description='待确认总表：确认补做 + 清零归档')
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument('--all', action='store_true', help='全部确认（所有待确认改动建议补做落盘）')
    mode.add_argument('--except', dest='except_ids', help='逗号分隔 DQ 编号：除这些外都确认（列出的不改并进提示表）')
    mode.add_argument('--decisions', help='逐条裁定 JSON 路径')
    ap.add_argument('--apply', action='store_true', help='正式执行（默认预演，不写任何文件）')
    ap.add_argument('--dry-run', action='store_true', help='预演（默认行为，显式写出便于脚本调用）')
    args = ap.parse_args()
    if args.apply and args.dry_run:
        raise SystemExit('--apply 与 --dry-run 不能同时使用')

    except_ids = None
    if args.except_ids is not None:
        except_ids = {x.strip() for x in args.except_ids.split(',') if x.strip()}
    mode_label = 'all' if args.all else ('except' if args.except_ids is not None else 'decisions')
    decisions = load_decisions(args.decisions) if args.decisions else {}

    if not FB.QUEUE_FILE.exists():
        raise SystemExit('没有待确认队列（audit/deferred_queue.json 不存在），无待办。')
    queue = FB.read_json(FB.QUEUE_FILE)
    if not isinstance(queue, dict) or queue.get('schema') != 'deferred-queue-v1':
        raise SystemExit('队列文件格式不对（schema 应为 deferred-queue-v1）。')
    items = queue.get('items') or []
    low = queue.get('low') or {}
    if not items and not low and not queue.get('batches'):
        print(json.dumps({'status': 'empty', 'message': '待确认总表已为空，无需处理。'}, ensure_ascii=False, indent=2))
        return

    actions = build_plan(queue, args.all, except_ids, decisions)
    valid, skipped = validate_apply_targets(actions)
    counts = collections.Counter(a['action'] for a in actions)
    low_stats = {'words': len(low),
                 'notes': sum(len(v.get('notes') or {}) for v in low.values()),
                 'occurrences': sum(n.get('count', 0) for v in low.values() for n in (v.get('notes') or {}).values())}

    summary = {
        'mode': 'apply' if args.apply else 'dry_run',
        'confirm_mode': mode_label,
        'batches': queue.get('batches') or [],
        'cycle_started_at': queue.get('cycle_started_at', ''),
        'items_total': len(items),
        'plan': {'apply': counts.get('apply', 0), 'to_apply_valid': len(valid),
                 'obsolete': len(skipped), 'decline_hint': counts.get('decline_hint', 0),
                 'decline_plain': counts.get('decline_plain', 0), 'keep': counts.get('keep', 0)},
        'low_cleared': low_stats,
        'will_apply': [{'id': a['id'], 'change': a['change'], 'source': a.get('source', '')} for a in valid],
        'obsolete': skipped,
        'decline_hint': [brief(a) for a in actions if a['action'] == 'decline_hint'],
        'decline_plain': [brief(a) for a in actions if a['action'] == 'decline_plain'],
    }

    if not args.apply:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        print('（预演，未写入；加 --apply 执行）')
        return

    stamp = datetime.datetime.now().strftime('%Y%m%d_%H%M%S')
    hint_actions = [a for a in actions if a['action'] == 'decline_hint']
    plain_actions = [a for a in actions if a['action'] == 'decline_plain']

    # 1) 补做落盘（先备份 → 写笔记 → 复核）
    applied, apply_failed, backup = [], [], None
    if valid:
        pairs = [(a['item'].get('stage') or 'DEF', a['change']) for a in valid]
        applied, apply_failed, backup = FB.apply_to_vault(
            pairs, batch=f'待确认补做_{stamp}', backup_prefix='知识库文件夹_待确认补做')
    key2id = {(a['change']['path'], a['change']['type'], a['change']['old'], a['change']['new']): a['id']
              for a in valid}
    applied_ids = [key2id.get((c['path'], c['type'], c['old'], c['new']), '') for _, c in applied]
    failed_out = []
    for it in apply_failed:
        ch = it.get('change') or {}
        failed_out.append({'id': key2id.get((ch.get('path'), ch.get('type'), ch.get('old'), ch.get('new')), ''),
                           'reason': it.get('reason', '')})

    # 2) 写 approved/Deferred_<stamp>_approved.json
    approved_name, approved_path = '', None
    if applied:
        approved_path = FB.APPROVED / f'Deferred_{stamp}_approved.json'
        payload = {'batch': f'待确认补做_{stamp}',
                   'note': f'待确认总表确认补做（{len(applied)} 条）',
                   'changes': [{'path': c['path'], 'type': c['type'], 'old': c['old'], 'new': c['new']}
                               for _, c in applied]}
        approved_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding='utf-8')
        approved_name = approved_path.name

    # 3) 不改但疑似错写 → decision_ledger(persist=false) → 提示表
    added_hints = update_decision_ledger(hint_actions, stamp)

    # 4) 字典链（有落盘或提示表变化才跑）
    chain, commit_ok, commit_msg = {}, False, '无字典/裁定变化，未提交'
    if applied or added_hints:
        chain = FB.run_dict_chain()
        msg = f'deferred: 待确认补做 {stamp} 落盘 {len(applied)} 条、提示表 {len(added_hints)} 条 + 字典迭代'
        commit_ok, commit_msg = FB.git_commit_auto(f'待确认补做_{stamp}', len(applied), msg=msg)

    # 5) 台账（deferred_confirmations）
    at = FB.now_str()
    entry = {
        'at': at, 'batches': queue.get('batches') or [],
        'cycle_started_at': queue.get('cycle_started_at', ''),
        'mode': mode_label,
        'counts': dict(summary['plan']),
        'applied': [{'id': a['id'], 'change': a['change']} for a in valid
                    if a['id'] in applied_ids],
        'declined_hints': added_hints,
        'declined_plain': [brief(a) for a in plain_actions],
        'obsolete': skipped,
        'low_cleared': low_stats,
        'backup': str(backup) if backup else '',
        'approved': approved_name,
        'chain': {k: (v.splitlines()[0] if v else '') for k, v in chain.items()},
        'commit': commit_msg if commit_ok else '',
        'archive': str(ARCHIVE_DIR / f'deferred_queue_{stamp}.json'),
    }
    update_confirmation_ledger(stamp, entry)

    # 6) 归档 + 清零
    arch = archive_and_reset(queue, stamp)

    summary.update({
        'stamp': stamp,
        'applied': applied_ids,
        'apply_failed': failed_out,
        'backup': str(backup) if backup else '',
        'approved': approved_name,
        'hints_added': added_hints,
        'chain': entry['chain'],
        'commit_ok': commit_ok,
        'commit_msg': commit_msg,
        'archive': str(arch),
        'queue_reset': True,
        'ledger_key': stamp,
        'total_table': str(FB.REPORTS / '待确认总表.md'),
    })
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
