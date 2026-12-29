#!/usr/bin/env python3
"""一次性清理：删除本地笔记 tags 里的「AI链接笔记」标签（2026-12-28 用户要求）。

同步脚本已按新规则过滤云端「AI链接笔记」标签；本脚本用于清理存量笔记。
只删这一个标签，不动其它标签、不加「非AI链接笔记」。

用法：
  python -X utf8 cleanup_ai_link_tag.py            # 预演（只统计，不改文件）
  python -X utf8 cleanup_ai_link_tag.py --apply    # 备份后执行
"""
import argparse
import datetime
import os
import re
import shutil
import sys

sys.stdout.reconfigure(encoding='utf-8')
import local_config as lc

VAULT = lc.VAULT
TARGET = 'AI链接笔记'
TAGS_RE = re.compile(r'^(\s*tags\s*:\s*\[)(.*?)(\]\s*)$')


def split_tags(inner):
    """按逗号拆标签项，返回 [(raw, value), ...]（与 apply_approved 同口径）。"""
    parts = re.split(r'(,\s*)', inner)
    out = []
    for i in range(0, len(parts), 2):
        raw = parts[i].strip()
        if not raw:
            continue
        val = raw
        if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in '"\'':
            val = raw[1:-1]
        out.append((raw, val))
    return out


def rewrite_line(line):
    """删除 tags 行里的 TARGET 标签。返回 (new_line, removed_count)。"""
    body = line.rstrip('\r\n')
    eol = line[len(body):]
    m = TAGS_RE.match(body)
    if not m:
        return line, 0
    items = split_tags(m.group(2))
    kept = [raw for raw, val in items if val != TARGET]
    removed = len(items) - len(kept)
    if not removed:
        return line, 0
    return m.group(1) + ', '.join(kept) + m.group(3) + eol, removed


def iter_frontmatter_lines(lines):
    """frontmatter（首个 --- 到下一个 ---）内的行号。"""
    if not lines or lines[0].strip() != '---':
        return
    for i in range(1, len(lines)):
        if lines[i].strip() == '---':
            return
        yield i


def scan():
    """返回 [(fp, rel, new_lines, removed)]，只读。"""
    hits = []
    for root, dirs, files in os.walk(VAULT):
        dirs[:] = [d for d in dirs if d not in ('.obsidian', '.getnote_sync')]
        for f in files:
            if not f.endswith('.md'):
                continue
            fp = os.path.join(root, f)
            try:
                with open(fp, 'r', encoding='utf-8-sig') as fh:
                    lines = fh.read().splitlines(keepends=True)
            except Exception:
                continue
            removed = 0
            for i in iter_frontmatter_lines(lines):
                new, n = rewrite_line(lines[i])
                if n:
                    lines[i] = new
                    removed += n
            if removed:
                hits.append((fp, os.path.relpath(fp, VAULT).replace('\\', '/'), lines, removed))
    return hits


def main():
    ap = argparse.ArgumentParser(description='清理本地笔记标签里的「AI链接笔记」')
    ap.add_argument('--apply', action='store_true', help='备份后实际写入（默认仅预演）')
    args = ap.parse_args()

    hits = scan()
    total_removed = sum(h[3] for h in hits)
    print(f'扫描完成：{len(hits)} 篇的 tags 行含「{TARGET}」，共 {total_removed} 处')

    if not args.apply:
        for fp, rel, _, n in hits[:5]:
            print(f'  [预演] {rel}（删 {n} 处）')
        if len(hits) > 5:
            print(f'  ... 还有 {len(hits) - 5} 篇')
        print('\n预演结束，未改动任何文件。加 --apply 备份后执行。')
        return

    if not hits:
        print('没有需要清理的笔记。')
        return

    stamp = datetime.datetime.now().strftime('%Y%m%d_%H%M%S')
    backup = os.path.join(os.path.dirname(VAULT), f'知识库文件夹_AI链接笔记清理备份_{stamp}')
    for fp, rel, _, _ in hits:
        dst = os.path.join(backup, rel)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.copy2(fp, dst)
    print(f'备份完成: {backup}（{len(hits)} 篇）')

    written = 0
    for fp, rel, lines, _ in hits:
        with open(fp, 'w', encoding='utf-8') as fh:
            fh.write(''.join(lines))
        written += 1
    print(f'已写入: {written} 篇')

    left = [h for h in scan()]
    print(f'复查: 残留 {len(left)} 篇（应为 0）')


if __name__ == '__main__':
    main()
