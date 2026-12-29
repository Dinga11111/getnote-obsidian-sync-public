#!/usr/bin/env python3
"""
Deduplicate local Obsidian notes by getnote_id.
Keep the newest version (by file mtime), delete older duplicates.

Usage:
  python deduplicate_notes.py
  python deduplicate_notes.py --vault "Vault路径"
  python deduplicate_notes.py --dry-run  # Report only, no deletion
"""
import json
import os
import sys
import argparse
from datetime import datetime

sys.stdout.reconfigure(encoding='utf-8')

import local_config as lc

DEFAULT_VAULT = lc.VAULT


def get_note_id(filepath):
    """Extract getnote_id from frontmatter."""
    try:
        with open(filepath, 'r', encoding='utf-8') as f:
            for line in f.readlines()[:15]:
                if line.startswith('getnote_id:'):
                    nid = line.split(':', 1)[1].strip().strip('"').strip("'").strip()
                    if nid and nid != '{{note_id}}':
                        return nid
    except Exception:
        pass
    return None


def scan_all_notes(vault_dir):
    """Scan vault and group files by note_id."""
    id_to_files = {}
    no_id_files = []

    for root, dirs, files in os.walk(vault_dir):
        dirs[:] = [d for d in dirs if d not in ['.obsidian', '.getnote_sync']]
        for file in files:
            if not file.endswith('.md'):
                continue
            filepath = os.path.join(root, file)
            note_id = get_note_id(filepath)
            if note_id:
                id_to_files.setdefault(note_id, []).append(filepath)
            else:
                no_id_files.append(filepath)

    return id_to_files, no_id_files


def main():
    parser = argparse.ArgumentParser(description='笔记去重')
    parser.add_argument('--vault', default=DEFAULT_VAULT, help='Obsidian vault 路径')
    parser.add_argument('--dry-run', action='store_true', help='仅报告，不删除')
    args = parser.parse_args()

    print("=" * 60)
    print("笔记去重 (保留最新版本)")
    print("=" * 60)

    id_to_files, no_id_files = scan_all_notes(args.vault)
    duplicates = {k: v for k, v in id_to_files.items() if len(v) > 1}

    print(f"唯一ID: {len(id_to_files)}, 无ID: {len(no_id_files)}, 重复组: {len(duplicates)}")

    if not duplicates:
        print("无重复笔记!")
        return

    deleted_count = 0
    for note_id, filepaths in duplicates.items():
        # Sort by mtime, newest first
        file_times = [(fp, os.path.getmtime(fp)) for fp in filepaths]
        file_times.sort(key=lambda x: x[1], reverse=True)
        keep = file_times[0][0]
        delete_list = [f for f, _ in file_times[1:]]

        for df in delete_list:
            if args.dry_run:
                print(f"  [DRY] 将删除: {os.path.basename(df)}")
            else:
                try:
                    os.remove(df)
                    deleted_count += 1
                except Exception as e:
                    print(f"  [ERROR] 删除失败 {df}: {e}")

    print(f"\n{'=' * 60}")
    print(f"{'[DRY RUN] ' if args.dry_run else ''}删除: {deleted_count if not args.dry_run else len([f for v in duplicates.values() for f in v[1:]])} 个旧版本")
    print(f"{'=' * 60}")


if __name__ == '__main__':
    main()
