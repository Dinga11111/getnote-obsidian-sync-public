#!/usr/bin/env python3
"""
Verify sync: check that each note's frontmatter topics matches its folder location.

Checks:
1. If a note is in a topic subfolder, its frontmatter topics should match the folder name
2. If a note is in the vault root, its frontmatter topics should be empty
3. Cross-reference with topic_mapping.json: note's mapped topic should match its location

Usage:
  python verify_sync.py
  python verify_sync.py --fix   # Auto-fix mismatches
  python verify_sync.py --dry-run
"""
import json
import os
import sys
import argparse

sys.stdout.reconfigure(encoding='utf-8')

import local_config as lc

DEFAULT_VAULT = lc.VAULT
DEFAULT_MAPPING = os.path.join(lc.WORKSPACE, 'topic_mapping.json')


def load_topic_mapping(path):
    """Load topic mapping from JSON file."""
    if not os.path.exists(path):
        print(f"[WARN] topic_mapping.json not found: {path}")
        return {}
    with open(path, 'r', encoding='utf-8') as f:
        data = json.load(f)
    if isinstance(data, dict) and 'mapping' in data:
        return data['mapping']
    return data


def parse_frontmatter(content):
    """Parse YAML frontmatter, return dict of key-value pairs."""
    if not content.startswith('---'):
        return {}
    parts = content.split('---', 2)
    if len(parts) < 3:
        return {}
    fm = {}
    for line in parts[1].split('\n'):
        line = line.strip()
        if ':' in line and not line.startswith('-'):
            key, val = line.split(':', 1)
            fm[key.strip()] = val.strip()
    return fm


def get_note_id_from_frontmatter(fm):
    """Extract getnote_id from parsed frontmatter."""
    nid = fm.get('getnote_id', '')
    return nid.strip().strip('"').strip("'").strip()


def get_topics_from_frontmatter(fm):
    """Extract topics string from parsed frontmatter."""
    topics = fm.get('topics', '')
    return topics.strip()


def main():
    parser = argparse.ArgumentParser(description='验证同步结果')
    parser.add_argument('--vault', default=DEFAULT_VAULT, help='Obsidian vault 路径')
    parser.add_argument('--mapping', default=DEFAULT_MAPPING, help='topic_mapping.json 路径')
    parser.add_argument('--fix', action='store_true', help='自动修复不一致')
    parser.add_argument('--dry-run', action='store_true', help='仅报告')
    args = parser.parse_args()

    print("=" * 60)
    print("同步验证 - 检查 topics 与文件夹位置一致性")
    print("=" * 60)

    topic_mapping = load_topic_mapping(args.mapping)
    print(f"[INFO] 加载映射: {len(topic_mapping)} 条")

    # Collect all .md files
    notes = []
    for root, dirs, files in os.walk(args.vault):
        dirs[:] = [d for d in dirs if d not in ['.obsidian', '.getnote_sync']]
        for f in files:
            if not f.endswith('.md'):
                continue
            fp = os.path.join(root, f)
            notes.append(fp)

    print(f"[INFO] 扫描到 {len(notes)} 篇笔记")

    # Verification results
    ok_count = 0
    mismatch_folder_topic = []    # folder != frontmatter topics
    mismatch_mapping = []         # mapping topic != folder
    orphan_in_folder = []         # no mapping but in a subfolder
    no_fm = []                    # no frontmatter
    fix_count = 0

    for fp in notes:
        rel = os.path.relpath(fp, args.vault)
        parent = os.path.dirname(rel)
        folder_name = parent if parent and parent != '.' else ''

        try:
            with open(fp, 'r', encoding='utf-8') as f:
                content = f.read()
        except Exception:
            continue

        fm = parse_frontmatter(content)
        if not fm:
            no_fm.append(rel)
            continue

        note_id = get_note_id_from_frontmatter(fm)
        fm_topics = get_topics_from_frontmatter(fm)
        mapped_topic = topic_mapping.get(note_id, '') if note_id else ''

        # Check 1: folder vs frontmatter topics
        if folder_name != fm_topics:
            mismatch_folder_topic.append({
                'file': rel,
                'folder': folder_name,
                'fm_topics': fm_topics,
                'note_id': note_id,
            })

        # Check 2: mapping vs folder (only if note has mapping)
        if note_id and mapped_topic and mapped_topic != folder_name:
            mismatch_mapping.append({
                'file': rel,
                'folder': folder_name,
                'mapped_topic': mapped_topic,
                'note_id': note_id,
            })

        # Check 3: orphan note in a subfolder
        if note_id and not mapped_topic and folder_name:
            orphan_in_folder.append({
                'file': rel,
                'folder': folder_name,
                'note_id': note_id,
            })

        if folder_name == fm_topics:
            ok_count += 1

    # Report
    print(f"\n{'=' * 60}")
    print(f"验证结果:")
    print(f"  一致: {ok_count}")
    print(f"  文件夹≠frontmatter topics: {len(mismatch_folder_topic)}")
    print(f"  映射≠文件夹位置: {len(mismatch_mapping)}")
    print(f"  孤儿笔记在子文件夹中: {len(orphan_in_folder)}")
    print(f"  无frontmatter: {len(no_fm)}")

    if mismatch_folder_topic:
        print(f"\n--- 文件夹 ≠ frontmatter topics ({len(mismatch_folder_topic)}) ---")
        for item in mismatch_folder_topic[:20]:
            print(f"  {item['file']}")
            print(f"    文件夹: '{item['folder']}' | topics: '{item['fm_topics']}'")
        if len(mismatch_folder_topic) > 20:
            print(f"  ... 还有 {len(mismatch_folder_topic) - 20} 项")

    if mismatch_mapping:
        print(f"\n--- 映射 ≠ 文件夹位置 ({len(mismatch_mapping)}) ---")
        for item in mismatch_mapping[:20]:
            print(f"  {item['file']}")
            print(f"    文件夹: '{item['folder']}' | 映射: '{item['mapped_topic']}'")
        if len(mismatch_mapping) > 20:
            print(f"  ... 还有 {len(mismatch_mapping) - 20} 项")

    if orphan_in_folder:
        print(f"\n--- 孤儿笔记在子文件夹中 ({len(orphan_in_folder)}) ---")
        for item in orphan_in_folder[:20]:
            print(f"  {item['file']}")
            print(f"    文件夹: '{item['folder']}' | note_id: {item['note_id']}")
        if len(orphan_in_folder) > 20:
            print(f"  ... 还有 {len(orphan_in_folder) - 20} 项")

    # Fix mode
    if args.fix or args.dry_run:
        print(f"\n--- 修复 ---")
        # Fix mismatch_folder_topic: align frontmatter topics with folder name
        for item in mismatch_folder_topic:
            fp = os.path.join(args.vault, item['file'])
            new_topics = item['folder']  # align with folder
            try:
                with open(fp, 'r', encoding='utf-8') as f:
                    content = f.read()
                fm = parse_frontmatter(content)
                old_topics = fm.get('topics', '')
                
                # Replace topics line in frontmatter
                parts = content.split('---', 2)
                if len(parts) >= 3:
                    fm_text = parts[1]
                    body = parts[2]
                    new_fm = fm_text.replace(f'topics: {old_topics}', f'topics: {new_topics}', 1)
                    new_content = '---' + new_fm + '---' + body
                    
                    if args.dry_run:
                        print(f"  [DRY] {item['file']}: topics '{old_topics}' -> '{new_topics}'")
                    else:
                        with open(fp, 'w', encoding='utf-8') as f:
                            f.write(new_content)
                        print(f"  [FIX] {item['file']}: topics '{old_topics}' -> '{new_topics}'")
                    fix_count += 1
            except Exception as e:
                print(f"  [ERROR] {item['file']}: {e}")

        # Fix mismatch_mapping: move file to mapped folder
        for item in mismatch_mapping:
            fp = os.path.join(args.vault, item['file'])
            mapped = item['mapped_topic']
            filename = os.path.basename(fp)
            dest_dir = os.path.join(args.vault, mapped)
            dest = os.path.join(dest_dir, filename)
            
            if os.path.exists(dest):
                print(f"  [SKIP] {item['file']}: 目标已存在 {mapped}/{filename}")
                continue
            
            try:
                os.makedirs(dest_dir, exist_ok=True)
                # Also update frontmatter topics
                with open(fp, 'r', encoding='utf-8') as f:
                    content = f.read()
                
                parts = content.split('---', 2)
                if len(parts) >= 3:
                    fm = parse_frontmatter(content)
                    old_topics = fm.get('topics', '')
                    fm_text = parts[1]
                    body = parts[2]
                    new_fm = fm_text.replace(f'topics: {old_topics}', f'topics: {mapped}', 1)
                    new_content = '---' + new_fm + '---' + body
                    
                    if args.dry_run:
                        print(f"  [DRY] {item['file']}: 移动到 {mapped}/ (topics: '{old_topics}' -> '{mapped}')")
                    else:
                        with open(dest, 'w', encoding='utf-8') as f:
                            f.write(new_content)
                        os.remove(fp)
                        print(f"  [FIX] {item['file']}: 移动到 {mapped}/ (topics: '{old_topics}' -> '{mapped}')")
                    fix_count += 1
            except Exception as e:
                print(f"  [ERROR] {item['file']}: {e}")

        print(f"\n{'[DRY RUN] ' if args.dry_run else ''}修复: {fix_count} 项")

    print(f"\n{'=' * 60}")


if __name__ == '__main__':
    main()
