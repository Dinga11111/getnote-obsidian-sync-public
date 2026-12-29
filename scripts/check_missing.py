#!/usr/bin/env python3
"""
Check sync completeness by comparing cloud and local note IDs.
Reports missing notes (cloud has but local doesn't) and deleted notes (local has but cloud doesn't).

Usage:
  python check_missing.py
  python check_missing.py --vault "Vault路径"
  python check_missing.py --report "/path/to/report.json"
"""
import json
import os
import sys
import subprocess
import argparse
from datetime import datetime

sys.stdout.reconfigure(encoding='utf-8')

import local_config as lc

GETNOTE_BIN = lc.GETNOTE_BIN
DEFAULT_VAULT = lc.VAULT


def run_getnote_json(args, timeout=180):
    """Run getnote CLI and return parsed JSON."""
    cmd = [GETNOTE_BIN] + args
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, encoding='utf-8', timeout=timeout)
        if result.returncode != 0:
            return None
        return json.loads(result.stdout)
    except Exception:
        return None


def get_cloud_note_ids():
    """Get all cloud note IDs and metadata."""
    data = run_getnote_json(['notes', '--all', '-o', 'json'])
    if not data:
        return set(), {}
    notes = data.get('data', {}).get('notes', [])
    cloud_ids = set()
    cloud_map = {}
    for note in notes:
        nid = str(note.get('note_id', note.get('id', '')))
        if nid:
            cloud_ids.add(nid)
            cloud_map[nid] = {
                'title': note.get('title', ''),
                'created_at': note.get('created_at', ''),
                'updated_at': note.get('updated_at', '')
            }
    return cloud_ids, cloud_map


def get_local_note_ids(vault_dir):
    """Scan local vault and return set of note_ids with file info."""
    local_ids = set()
    local_map = {}
    for root, dirs, files in os.walk(vault_dir):
        dirs[:] = [d for d in dirs if d not in ['.obsidian', '.getnote_sync']]
        for file in files:
            if not file.endswith('.md'):
                continue
            filepath = os.path.join(root, file)
            try:
                with open(filepath, 'r', encoding='utf-8') as f:
                    for line in f.readlines()[:15]:
                        if line.startswith('getnote_id:'):
                            nid = line.split(':', 1)[1].strip().strip('"').strip("'").strip()
                            if nid and nid != '{{note_id}}':
                                local_ids.add(nid)
                                local_map[nid] = {'filepath': filepath, 'filename': file}
                            break
            except Exception:
                pass
    return local_ids, local_map


def main():
    parser = argparse.ArgumentParser(description='检查同步完整度')
    parser.add_argument('--vault', default=DEFAULT_VAULT, help='Obsidian vault 路径')
    parser.add_argument('--report', default=None, help='报告输出路径')
    args = parser.parse_args()

    print("=" * 60)
    print("同步完整度检查")
    print("=" * 60)

    cloud_ids, cloud_map = get_cloud_note_ids()
    local_ids, local_map = get_local_note_ids(args.vault)

    missing_local = cloud_ids - local_ids
    missing_cloud = local_ids - cloud_ids

    print(f"云端: {len(cloud_ids)}, 本地: {len(local_ids)}")
    print(f"云端有本地缺: {len(missing_local)}, 本地有云端删: {len(missing_cloud)}")

    if missing_local:
        print(f"\n缺失笔记 ({len(missing_local)} 篇):")
        for nid in sorted(missing_local):
            info = cloud_map.get(nid, {})
            print(f"  ID:{nid} | {info.get('title', '?')} | {info.get('created_at', '?')}")
    else:
        print("\n所有云端笔记已同步!")

    if missing_cloud:
        print(f"\n云端已删除 ({len(missing_cloud)} 篇):")
        for nid in sorted(missing_cloud):
            info = local_map.get(nid, {})
            print(f"  ID:{nid} | {info.get('filename', '?')}")

    # Save report
    report_path = args.report or os.path.join(os.path.dirname(os.path.abspath(__file__)), 'missing_report.json')
    report = {
        'timestamp': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        'cloud_count': len(cloud_ids),
        'local_count': len(local_ids),
        'missing_local_count': len(missing_local),
        'missing_cloud_count': len(missing_cloud),
        'missing_local': [{'id': nid, **cloud_map.get(nid, {})} for nid in sorted(missing_local)],
        'missing_cloud': list(missing_cloud)[:50]
    }
    with open(report_path, 'w', encoding='utf-8') as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
    print(f"\n报告已保存: {report_path}")
    print("=" * 60)


if __name__ == '__main__':
    main()
