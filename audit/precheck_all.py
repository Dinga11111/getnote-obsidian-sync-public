"""B1 单进程合并预检（2026-12-30 阶段4）：init → check-a → 中英线索 → check-b → check-c → check-x → 事实锚点。

在同一进程内依次调用各阶段函数，共享词表/黑名单/jieba/全库读取，避免 6 次重复启动与重复读大词表；
各阶段仍写原来的报告文件（data/batch_<批次>_*.json、reports/*_<批次>.md/.json），
原单命令（audit_orchestrator.py init/check-a/...、cn_batch_hint.py）全部保留兼容。

用法：
  python -X utf8 precheck_all.py [--batch YYYYMMDD_HHMMSS] [--rel-filter 串] [--skip-hint]
  python -X utf8 precheck_all.py --skip-init --batch <已初始化批次>   # 复用已有批次数据，只补跑检查
"""
import argparse
import datetime
import sys
import time
import traceback

import pathlib

HERE = pathlib.Path(__file__).parent
sys.path.insert(0, str(HERE))
import audit_orchestrator as AO  # noqa: E402
import cn_batch_hint as HINT  # noqa: E402
import fact_anchor_hint as FACT  # noqa: E402


def run(batch=None, rel_filter=None, skip_hint=False, skip_init=False):
    batch = batch or datetime.datetime.now().strftime('%Y%m%d_%H%M%S')
    ns = argparse.Namespace(batch=batch, rel_filter=rel_filter)
    stages = []
    if not skip_init:
        stages.append(('init', lambda: AO.cmd_init(ns)))
    stages += [
        ('check-a', lambda: AO.cmd_check_a(ns)),
    ]
    if not skip_hint:
        stages.append(('cn-hint', lambda: HINT.run(batch)))
    stages += [
        ('check-b', lambda: AO.cmd_check_b(ns)),
        ('check-c', lambda: AO.cmd_check_c(ns)),
        ('check-x', lambda: AO.cmd_check_x(ns)),
        ('fact-anchor', lambda: FACT.run(batch)),
    ]

    timings, failed = [], []
    t_all = time.time()
    for name, fn in stages:
        t0 = time.time()
        status = 'OK'
        try:
            fn()
        except SystemExit as e:
            print(f'[FAIL] {name}: {e}', flush=True)
            status, _ = 'FAIL', failed.append(name)
        except Exception:
            traceback.print_exc()
            status, _ = 'FAIL', failed.append(name)
        dt = round(time.time() - t0, 2)
        timings.append({'stage': name, 'sec': dt, 'status': status})
        print(f'[precheck] {name}: {dt}s {status}', flush=True)
        if status == 'FAIL' and name == 'init':
            break
    total = round(time.time() - t_all, 2)
    print(f'[precheck] 批次 {batch} 完成：总耗时 {total}s；失败阶段: {"、".join(failed) or "无"}', flush=True)
    return {'batch': batch, 'total_sec': total, 'stages': timings, 'failed': failed}


def main():
    ap = argparse.ArgumentParser(description='单进程合并预检（B1）：init/check-a/中英线索/check-b/check-c/check-x/事实锚点')
    ap.add_argument('--batch', help='批次号（默认当前时间生成；配合 --skip-init 可指定已有批次）')
    ap.add_argument('--rel-filter', help='只取路径含该串的增量笔记（init 用）')
    ap.add_argument('--skip-hint', action='store_true', help='跳过全库背景的中英线索预检')
    ap.add_argument('--skip-init', action='store_true', help='跳过 init，复用已有 batch_<批次>_notes.json')
    args = ap.parse_args()
    res = run(args.batch, args.rel_filter, args.skip_hint, args.skip_init)
    raise SystemExit(1 if res['failed'] else 0)


if __name__ == '__main__':
    main()
