#!/usr/bin/env python3
"""Get笔记 CLI 跨进程节流（2026-12-30 阶段5 实测修复）。

平台规则：同账号请求过快（间隔 <1 秒）会返回「该账号请求过快。本次操作未执行，请至少等待 1 秒后重试相同请求。」
sync_incremental.py 的云端列表/映射子进程并行执行、build_topic_mapping.py 多知识库并发时，
多路 getnote 调用会互相撞限流 → 请求被拒（映射曾出现 1 个知识库失败、云端列表回退）。

本模块用「临时目录锁文件 + 上次调用时间戳」在进程间串行化请求启动：
每次调用 getnote 前保证距上一次调用启动 ≥ MIN_INTERVAL 秒（默认 1.1s），
既保留并行任务的重叠（网络等待可重叠），又不触发平台限流。
"""
import os
import tempfile
import time

MIN_INTERVAL = 1.1
_LOCK = os.path.join(tempfile.gettempdir(), 'getnote_cli_throttle.lock')
_STAMP = os.path.join(tempfile.gettempdir(), 'getnote_cli_throttle.stamp')


def wait_slot(min_interval=MIN_INTERVAL, max_wait=30.0):
    """阻塞到可以发起下一次 getnote 调用（跨进程安全）。"""
    deadline = time.time() + max_wait
    while True:
        try:
            fd = os.open(_LOCK, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.close(fd)
            break
        except FileExistsError:
            try:
                if time.time() - os.path.getmtime(_LOCK) > max_wait:
                    os.remove(_LOCK)
                    continue
            except Exception:
                pass
            if time.time() > deadline:
                return  # 拿不到锁也不卡死调用方
            time.sleep(0.05)
    try:
        last = 0.0
        try:
            with open(_STAMP, 'r') as f:
                last = float(f.read().strip() or 0)
        except Exception:
            last = 0.0
        now = time.time()
        if now < last + min_interval:
            time.sleep(last + min_interval - now)
        try:
            with open(_STAMP, 'w') as f:
                f.write(str(time.time()))
        except Exception:
            pass
    finally:
        try:
            os.remove(_LOCK)
        except Exception:
            pass
