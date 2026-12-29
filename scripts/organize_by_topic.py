#!/usr/bin/env python3
"""
Organize local Obsidian notes into topic folders based on cloud knowledge base mapping.
- Move files to topic-named folders
- Add 'topics' field to frontmatter

Usage:
  python organize_by_topic.py
  python organize_by_topic.py --vault "Vault路径"
  python organize_by_topic.py --mapping "/path/to/topic_mapping.json"
  python organize_by_topic.py --batch-size 10
  python organize_by_topic.py --dry-run
"""
import json
import os
import re
import sys
import argparse

sys.stdout.reconfigure(encoding='utf-8')

import local_config as lc

DEFAULT_VAULT = lc.VAULT
DEFAULT_MAPPING = os.path.join(lc.WORKSPACE, 'topic_mapping.json')


def load_mapping(mapping_path):
    """Load note_id -> topic_name mapping."""
    with open(mapping_path, 'r', encoding='utf-8') as f:
        data = json.load(f)
    if isinstance(data, dict) and 'mapping' in data:
        return data['mapping']
    return data


def get_note_id_from_file(filepath):
    """Extract getnote_id from frontmatter."""
    try:
        with open(filepath, 'r', encoding='utf-8') as f:
            for line in f.readlines()[:15]:
                if line.startswith('getnote_id:'):
                    return line.split(':', 1)[1].strip().strip('"').strip("'").strip()
    except Exception:
        pass
    return None


def add_topics_to_frontmatter(content, topic_name):
    """Add topics field to frontmatter. Returns modified content."""
    if not content.startswith('---'):
        return f"---\ntopics: {topic_name}\n---\n\n" + content

    lines = content.split('\n')
    fm_end = -1
    for i, line in enumerate(lines[1:], 1):
        if line.strip() == '---':
            fm_end = i
            break

    if fm_end == -1:
        return content

    # Check if topics already exists
    for line in lines[:fm_end]:
        if line.strip().startswith('topics:'):
            return content  # Already has topics

    # Insert topics before closing ---
    lines.insert(fm_end, f"topics: {topic_name}")
    return '\n'.join(lines)


def main():
    parser = argparse.ArgumentParser(description='按知识库整理笔记')
    parser.add_argument('--vault', default=DEFAULT_VAULT, help='Obsidian vault 路径')
    parser.add_argument('--mapping', default=DEFAULT_MAPPING, help='topic_mapping.json 路径')
    parser.add_argument('--batch-size', type=int, default=5, help='每批处理数')
    parser.add_argument('--dry-run', action='store_true', help='仅报告')
    args = parser.parse_args()

    # Default mapping path: same dir as this script
    mapping_path = args.mapping or os.path.join(
        os.path.dirname(os.path.abspath(__file__)), 'topic_mapping.json')

    print("=" * 60)
    print("按知识库整理笔记")
    print("=" * 60)

    mapping = load_mapping(mapping_path)
    print(f"已加载 {len(mapping)} 条映射")

    # Collect files to process
    files_to_process = []
    for root, dirs, files in os.walk(args.vault):
        dirs[:] = [d for d in dirs if d not in ['.obsidian', '.getnote_sync']]
        for file in files:
            if not file.endswith('.md'):
                continue
            filepath = os.path.join(root, file)
            note_id = get_note_id_from_file(filepath)
            if not note_id or note_id not in mapping:
                continue

            topic_name = mapping[note_id]
            topic_folder = os.path.join(args.vault, topic_name)
            current_folder = os.path.dirname(filepath)

            # Skip if already in correct folder with topics
            if current_folder == topic_folder:
                try:
                    with open(filepath, 'r', encoding='utf-8') as f:
                        text = f.read()
                    if 'topics:' in text.split('---')[1] if '---' in text else '':
                        continue
                except Exception:
                    pass

            files_to_process.append({
                'filepath': filepath,
                'note_id': note_id,
                'topic': topic_name
            })

    print(f"待处理: {len(files_to_process)} 个文件")

    if not files_to_process:
        print("所有文件已整理!")
        return

    # Process in batches
    total = len(files_to_process)
    processed = 0

    for i in range(0, total, args.batch_size):
        batch = files_to_process[i:i + args.batch_size]
        for item in batch:
            try:
                with open(item['filepath'], 'r', encoding='utf-8') as f:
                    content = f.read()

                new_content = add_topics_to_frontmatter(content, item['topic'])
                topic_folder = os.path.join(args.vault, item['topic'])
                os.makedirs(topic_folder, exist_ok=True)

                dest = os.path.join(topic_folder, os.path.basename(item['filepath']))
                counter = 1
                base = dest
                while os.path.exists(dest) and dest != item['filepath']:
                    name, ext = os.path.splitext(base)
                    dest = f"{name}_{counter}{ext}"
                    counter += 1

                if args.dry_run:
                    print(f"  [DRY] {os.path.basename(item['filepath'])} -> {item['topic']}/")
                else:
                    with open(dest, 'w', encoding='utf-8') as f:
                        f.write(new_content)
                    if dest != item['filepath']:
                        os.remove(item['filepath'])
                    processed += 1
                    print(f"  [{processed}/{total}] {os.path.basename(item['filepath'])} -> {item['topic']}/")
            except Exception as e:
                print(f"  [ERROR] {os.path.basename(item['filepath'])}: {e}")

        print(f"Batch {i // args.batch_size + 1} done. Progress: {min(i + args.batch_size, total)}/{total}")

    print(f"\n{'=' * 60}")
    print(f"{'[DRY RUN] ' if args.dry_run else ''}处理完成: {processed}/{total}")
    print(f"{'=' * 60}")


if __name__ == '__main__':
    main()
