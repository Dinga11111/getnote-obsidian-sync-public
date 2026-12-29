# -*- coding: utf-8 -*-
"""把 audit/deferred_queue.json 渲染成《待确认总表》（阶段1）。

用法：
  python -X utf8 render_deferred_queue.py                      # 读 audit/deferred_queue.json → reports/待确认总表.md
  python -X utf8 render_deferred_queue.py --queue <path> --out <path>   # 指定队列/输出（预演用）
"""
import argparse
import json
import pathlib
import sys

HERE = pathlib.Path(__file__).parent
sys.path.insert(0, str(HERE))
import finalize_batch as FB  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--queue', default=str(FB.QUEUE_FILE))
    ap.add_argument('--out', default=str(FB.REPORTS / '待确认总表.md'))
    args = ap.parse_args()
    qp = pathlib.Path(args.queue)
    if not qp.exists():
        raise SystemExit(f'未找到队列文件: {qp}')
    queue = json.load(open(qp, encoding='utf-8'))
    md = FB.render_total_md(queue)
    out = pathlib.Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(md, encoding='utf-8')
    print(f'已渲染 {out}（{len(md)} 字符）')


if __name__ == '__main__':
    main()
