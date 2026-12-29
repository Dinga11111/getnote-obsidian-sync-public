#!/usr/bin/env python3
"""
Build note_id -> topic_name mapping from Get笔记 cloud knowledge bases.
Save to topic_mapping.json for use by other scripts.

Usage:
  python build_topic_mapping.py                         # Build mapping (全量)
  python build_topic_mapping.py --incremental           # 只刷新变动知识库（按 kbs.updated_at/note_count）
  python build_topic_mapping.py --output /path/to       # Custom output dir
  python build_topic_mapping.py --skip-orphans          # Skip orphan detection (faster)
  python build_topic_mapping.py --max-retries 3         # Max retries per KB (default 3)
  python build_topic_mapping.py --workers 8             # 并发拉取知识库的线程数（默认 8）
"""
import argparse
import json
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

sys.stdout.reconfigure(encoding='utf-8')

import local_config as lc
import getnote_throttle

GETNOTE_BIN = lc.GETNOTE_BIN
DEFAULT_WORKERS = 8


def run_getnote(args, timeout=120, retries=3, backoff_base=5):
    """Run getnote CLI and return parsed JSON, with retry + exponential backoff.
    
    Args:
        args: CLI arguments
        timeout: per-attempt timeout in seconds
        retries: max retry attempts (0 = no retry)
        backoff_base: base seconds for exponential backoff (actual = backoff_base * 2^attempt)
    """
    cmd = [GETNOTE_BIN] + args
    last_error = None
    for attempt in range(retries + 1):
        try:
            getnote_throttle.wait_slot()  # 跨进程节流：距上次请求启动 ≥1.1s，避免撞平台限流
            result = subprocess.run(cmd, capture_output=True, text=True, encoding='utf-8', timeout=timeout)
            if result.returncode != 0:
                stderr_text = result.stderr[:300] if result.stderr else 'Unknown'
                # 限流：英文 429/rate/limit 或中文「请求过快」（平台原文：至少等待 1 秒后重试）
                is_rate = ('429' in stderr_text or 'rate' in stderr_text.lower()
                           or 'limit' in stderr_text.lower() or '请求过快' in stderr_text)
                if is_rate:
                    if attempt < retries:
                        wait = 1.5 if '请求过快' in stderr_text else backoff_base * (2 ** attempt)
                        print(f"[WARN] 限流，等待{wait}s后重试 ({attempt+1}/{retries})...")
                        time.sleep(wait)
                        continue
                print(f"[ERROR] getnote: {stderr_text}")
                return None
            return json.loads(result.stdout)
        except subprocess.TimeoutExpired:
            if attempt < retries:
                wait = backoff_base * (2 ** attempt)
                print(f"[WARN] 超时({timeout}s)，等待{wait}s后重试 ({attempt+1}/{retries})...")
                time.sleep(wait)
                continue
            print(f"[ERROR] 超时 after {timeout}s (已重试{retries}次)")
            return None
        except json.JSONDecodeError as e:
            print(f"[ERROR] JSON parse: {e}")
            return None
        except Exception as e:
            last_error = e
            if attempt < retries:
                wait = backoff_base * (2 ** attempt)
                print(f"[WARN] 异常: {e}，等待{wait}s后重试 ({attempt+1}/{retries})...")
                time.sleep(wait)
                continue
    print(f"[ERROR] {last_error or 'All retries exhausted'}")
    return None


def get_all_kbs():
    """Get all knowledge bases (topics)."""
    data = run_getnote(['kbs', '-o', 'json'])
    if not data or 'data' not in data:
        return []
    return data['data'].get('topics', [])


def get_kb_notes(topic_id, max_retries=3):
    """Get all notes in a knowledge base. Returns None on failure, [] on empty."""
    data = run_getnote(['kb', topic_id, '--all', '-o', 'json'],
                       timeout=120, retries=max_retries, backoff_base=8)
    if not data or 'data' not in data:
        return None
    notes = data['data'].get('notes', [])
    return notes if notes is not None else []


def get_all_cloud_notes(max_retries=3):
    """Get all cloud notes to detect orphans."""
    data = run_getnote(['notes', '--all', '-o', 'json'],
                       timeout=180, retries=max_retries, backoff_base=8)
    if not data or 'data' not in data:
        return None  # Return None to distinguish failure from empty
    return data['data'].get('notes', [])


def fetch_kbs_concurrent(kbs, max_retries=3, workers=DEFAULT_WORKERS):
    """并发拉取多个知识库笔记；返回 {topic_id: notes 或 None(失败)}。"""
    results = {}

    def _one(kb):
        tid = kb['topic_id']
        try:
            return tid, get_kb_notes(tid, max_retries=max_retries)
        except Exception as e:
            print(f"[WARN] 拉取知识库异常 {kb.get('name', tid)}: {e}")
            return tid, None

    if workers <= 1 or len(kbs) <= 1:
        for kb in kbs:
            tid, notes = _one(kb)
            results[tid] = notes
        return results
    with ThreadPoolExecutor(max_workers=min(workers, len(kbs))) as ex:
        futs = [ex.submit(_one, kb) for kb in kbs]
        for fut in as_completed(futs):
            tid, notes = fut.result()
            results[tid] = notes
    return results


def _prev_topic_meta(prev_data):
    """读取上次映射里的知识库元信息（兼容旧文件：无 topics 时返回空 dict）。"""
    topics = prev_data.get('topics') if isinstance(prev_data.get('topics'), dict) else {}
    out = {}
    for tid, info in topics.items():
        if isinstance(info, dict):
            out[tid] = {'name': info.get('name', ''), 'updated_at': info.get('updated_at', '')}
    return out


def _kb_note_count(kb):
    stats = kb.get('stats')
    if isinstance(stats, dict) and stats.get('note_count') is not None:
        try:
            return int(stats.get('note_count'))
        except (TypeError, ValueError):
            return None
    return None


def main():
    parser = argparse.ArgumentParser(description='Build topic mapping')
    parser.add_argument('--output', default=None, help='Output directory for topic_mapping.json')
    parser.add_argument('--skip-orphans', action='store_true',
                        help='Skip orphan detection (much faster, use when only mapping is needed)')
    parser.add_argument('--incremental', action='store_true',
                        help='Incremental refresh: only fetch knowledge bases whose updated_at/note_count changed')
    parser.add_argument('--max-retries', type=int, default=3,
                        help='Max retries per API call on failure (default: 3)')
    parser.add_argument('--workers', type=int, default=DEFAULT_WORKERS,
                        help=f'Concurrent workers for kb fetch (default: {DEFAULT_WORKERS})')
    args = parser.parse_args()

    output_dir = args.output or os.path.dirname(os.path.abspath(__file__))
    mapping_path = os.path.join(output_dir, 'topic_mapping.json')
    max_retries = args.max_retries
    workers = max(1, args.workers)

    # Load previous mapping for orphan data reuse + 增量对比
    prev_data = {}
    if os.path.exists(mapping_path):
        try:
            with open(mapping_path, 'r', encoding='utf-8') as f:
                prev_data = json.load(f)
        except Exception:
            prev_data = {}
    prev_mapping = prev_data.get('mapping', {}) if isinstance(prev_data.get('mapping'), dict) else {}
    prev_stats = prev_data.get('topic_stats', {}) if isinstance(prev_data.get('topic_stats'), dict) else {}
    prev_topics = _prev_topic_meta(prev_data)
    prev_orphans = prev_data.get('orphans', [])
    prev_orphan_count = prev_data.get('orphan_count', len(prev_orphans))

    print("=" * 60)
    print("构建知识库映射 (note_id -> topic_name)")
    if args.incremental:
        print("[模式] 增量刷新（仅变动知识库）" + (" + 跳过孤儿检测" if args.skip_orphans else ""))
    elif args.skip_orphans:
        print("[模式] 跳过孤儿检测（快速模式）")
    print("=" * 60)

    kbs = get_all_kbs()
    if not kbs:
        print("[ERROR] 未获取到知识库列表，中止")
        return
    print(f"发现 {len(kbs)} 个知识库")

    current_ids = {kb['topic_id'] for kb in kbs}

    # 决定哪些知识库需要拉取；未变动者在增量模式下复用上次映射
    to_fetch = []
    for kb in kbs:
        tid = kb['topic_id']
        need = True
        if args.incremental:
            pt = prev_topics.get(tid)
            if pt:
                same_upd = pt.get('updated_at', '') == kb.get('updated_at', '')
                cur_cnt = _kb_note_count(kb)
                same_cnt = (cur_cnt is None) or (prev_stats.get(pt.get('name') or kb.get('name'), None) == cur_cnt)
                need = not (same_upd and same_cnt)
        if need:
            to_fetch.append(kb)

    if args.incremental:
        print(f"[增量] 知识库 {len(kbs)} 个：变动 {len(to_fetch)} 个，未变 {len(kbs) - len(to_fetch)} 个复用上次映射")

    fetched = fetch_kbs_concurrent(to_fetch, max_retries=max_retries, workers=workers) if to_fetch else {}
    fetch_ids = {kb['topic_id'] for kb in to_fetch}

    # 增量模式：清掉被刷新/被删除知识库的旧映射，再按当前知识库顺序写入新映射
    stale_names = set()
    if args.incremental:
        for kb in to_fetch:
            pt = prev_topics.get(kb['topic_id'])
            if pt and pt.get('name'):
                stale_names.add(pt['name'])
            stale_names.add(kb['name'])
        for tid, pt in prev_topics.items():
            if tid not in current_ids and pt.get('name'):
                stale_names.add(pt['name'])
        mapping = {nid: t for nid, t in prev_mapping.items() if t not in stale_names}
    else:
        mapping = {}

    topic_stats = {}
    failed_kbs = []
    failed_set = set()

    for i, kb in enumerate(kbs, 1):
        topic_id = kb['topic_id']
        topic_name = kb['name']
        pt = prev_topics.get(topic_id, {})
        old_name = pt.get('name') or topic_name
        prev_count = prev_stats.get(topic_name, prev_stats.get(old_name, 0))

        if topic_id in fetch_ids:
            notes = fetched.get(topic_id)
            if notes is None:
                # 拉取失败：保留该知识库上次映射（若有），不丢已有归类
                print(f"\n[{i}/{len(kbs)}] 处理知识库: {topic_name} ({topic_id})")
                print(f"  [WARN] 获取失败，保留上次映射（{prev_count} 篇）")
                failed_kbs.append(topic_name)
                failed_set.add(topic_id)
                count = prev_count
                topic_stats[topic_name] = count
                for nid, t in prev_mapping.items():
                    if t in (old_name, topic_name) and nid not in mapping:
                        mapping[nid] = t
                continue
            count = len(notes)
            topic_stats[topic_name] = count
            print(f"\n[{i}/{len(kbs)}] 处理知识库: {topic_name} ({topic_id})")
            print(f"  笔记数: {count}")
            if count == 0 and prev_count > 0:
                print(f"  [WARN] 之前有{prev_count}篇笔记，本次获取0篇，可能API失败")
                failed_kbs.append(topic_name)
                failed_set.add(topic_id)
            for note in notes:
                # getnote kb returns id=0, note_id=<actual_id>
                note_id = str(note.get('note_id', note.get('id', '')))
                if note_id and note_id != '0' and note_id not in mapping:
                    mapping[note_id] = topic_name
        else:
            # 增量复用：映射已在 mapping 中保留，只补统计输出
            count = prev_count
            topic_stats[topic_name] = count
            print(f"\n[{i}/{len(kbs)}] 复用知识库: {topic_name} ({topic_id})")
            print(f"  笔记数: {count}")

    if failed_kbs:
        print(f"\n[WARN] {len(failed_kbs)} 个知识库可能获取失败: {', '.join(failed_kbs)}")

    # Detect orphan notes (optional — can be skipped for speed)
    orphans = prev_orphans  # Default: reuse previous orphan data
    orphan_count = prev_orphan_count

    if not args.skip_orphans:
        print("\n检测孤儿笔记...")
        all_cloud_notes = get_all_cloud_notes(max_retries=max_retries)
        if all_cloud_notes is not None:
            all_cloud_ids = set(str(n.get('note_id', n.get('id', ''))) for n in all_cloud_notes if n.get('note_id') or n.get('id'))
            mapped_ids = set(mapping.keys())
            orphan_ids = all_cloud_ids - mapped_ids

            orphans = []
            for note in all_cloud_notes:
                nid = str(note.get('note_id', note.get('id', '')))
                if nid in orphan_ids:
                    orphans.append({
                        'note_id': nid,
                        'title': note.get('title', ''),
                        'tags': [t.get('name', '') for t in note.get('tags', [])],
                        'created_at': note.get('created_at', ''),
                    })

            orphan_count = len(orphans)
            if orphans:
                print(f"  发现 {orphan_count} 篇孤儿笔记 (不属于任何知识库)")
                for o in orphans[:5]:
                    print(f"    - {o['title'][:50]} (tags: {', '.join(o['tags'][:3])})")
                if len(orphans) > 5:
                    print(f"    ... 还有 {len(orphans) - 5} 篇")
            else:
                print("  无孤儿笔记")
        else:
            print("  [WARN] 获取云端笔记列表失败，复用上次孤儿数据")
    else:
        print(f"\n[跳过孤儿检测] 保留上次孤儿数据: {orphan_count} 篇")

    output = {
        'mapping': mapping,
        'topic_stats': topic_stats,
        # 失败知识库的 updated_at 保留上次值（无上次则空），保证下次增量会重试拉取
        'topics': {kb['topic_id']: {
            'name': kb['name'],
            'updated_at': (prev_topics.get(kb['topic_id'], {}).get('updated_at', '')
                           if kb['topic_id'] in failed_set else kb.get('updated_at', ''))} for kb in kbs},
        'total_mapped': len(mapping),
        'total_topics': len(kbs),
        'orphan_count': orphan_count,
        'orphans': orphans,
        'updated_at': time.strftime('%Y-%m-%d %H:%M:%S')
    }

    if failed_kbs:
        output['failed_kbs'] = failed_kbs

    os.makedirs(output_dir, exist_ok=True)
    with open(mapping_path, 'w', encoding='utf-8') as f:
        json.dump(output, f, ensure_ascii=False, indent=2)

    print(f"\n{'=' * 60}")
    print(f"映射完成: {len(mapping)} 条笔记 -> {len(kbs)} 个知识库")
    if failed_kbs:
        print(f"失败知识库: {len(failed_kbs)} 个")
    if orphans:
        print(f"孤儿笔记: {orphan_count} 篇")
    print(f"保存到: {mapping_path}")
    print(f"{'=' * 60}")


if __name__ == '__main__':
    main()
