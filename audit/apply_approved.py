"""执行已确认的错写改动（从 approved/*.json 读取）。

approved json 格式：
{
  "batch": "20261201_191500",
  "changes": [
    {"path": "AI观察/xxx.md", "type": "tag",   "old": "旧标签", "new": "新标签"},
    {"path": "AI观察/xxx.md", "type": "body",  "old": "旧词",   "new": "新词"},
    {"path": "AI观察/xxx.md", "type": "title", "old": "旧词",   "new": "新词"},
    {"path": "AI观察/xxx.md", "type": "filename", "old": "旧词", "new": "新词"}
  ]
}

用法：
  python -X utf8 apply_approved.py approved/A_approved.json          # 预演
  python -X utf8 apply_approved.py approved/A_approved.json --apply  # 备份+写入+校验
"""
import datetime
import json
import pathlib
import shutil
import sys

import yaml

HERE = pathlib.Path(__file__).parent
sys.path.insert(0, str(HERE.parent / 'scripts'))
import local_config as lc  # noqa: E402

CFG = lc.skill_json()
VAULT = pathlib.Path(CFG['vault'])
BACKUP_ROOT = VAULT.parent


def parse_scalar(raw):
    s = raw.strip()
    try:
        v = yaml.safe_load(s)
    except Exception:
        v = s
    return v if isinstance(v, str) else s


def render(value, raw):
    raw = raw.strip()
    if len(raw) >= 2 and raw[0] == raw[-1] == "'":
        return "'" + value.replace("'", "''") + "'"
    if len(raw) >= 2 and raw[0] == raw[-1] == '"':
        return '"' + value.replace('\\', '\\\\').replace('"', '\\"') + '"'
    return value


def apply_tag_line(line, mapping):
    """重写 tags 行，做精确整串改名并去重。"""
    import re
    body = line.rstrip('\r\n')
    eol = line[len(body):]
    m = re.match(r'^(\s*tags\s*:\s*\[)(.*?)(\]\s*)$', body)
    if not m:
        return line, 0, 0
    pieces = re.split(r'(,\s*)', m.group(2))
    seen, tokens, n, removed = set(), [], 0, 0
    for i in range(0, len(pieces), 2):
        raw = pieces[i]
        value = parse_scalar(raw)
        if value is None:
            continue
        if value in seen:
            removed += 1
            continue
        seen.add(value)
        new = mapping.get(value, value)
        if new != value:
            raw = render(new, raw)
            n += 1
        tokens.append(raw.strip())
    return m.group(1) + ', '.join(tokens) + m.group(3) + eol, n, removed


def main():
    if len(sys.argv) < 2:
        raise SystemExit('用法: apply_approved.py <approved.json> [--apply]')
    ap_path = pathlib.Path(sys.argv[1])
    apply = '--apply' in sys.argv
    data = json.load(open(ap_path, encoding='utf-8'))
    changes = data.get('changes', [])
    batch = data.get('batch', datetime.datetime.now().strftime('%Y%m%d_%H%M%S'))

    by_type = {}
    for ch in changes:
        by_type.setdefault(ch['type'], []).append(ch)

    print(f'模式: {"执行(写入)" if apply else "预演(不写入)"}')
    print(f'批次: {batch}  改动 {len(changes)} 条')

    tag_map = {}
    for ch in by_type.get('tag', []):
        tag_map.setdefault(ch['path'], {})[ch['old']] = ch['new']
    body_map = {}
    for ch in by_type.get('body', []):
        body_map.setdefault(ch['path'], []).append((ch['old'], ch['new']))
    title_map = {}
    for ch in by_type.get('title', []):
        title_map.setdefault(ch['path'], []).append((ch['old'], ch['new']))
    fname_map = {}
    for ch in by_type.get('filename', []):
        fname_map.setdefault(ch['path'], []).append((ch['old'], ch['new']))

    touched = sorted(set(ch['path'] for ch in changes))
    counts = {'tag': 0, 'body': 0, 'title': 0, 'filename': 0}

    # 备份
    if apply:
        stamp = datetime.datetime.now().strftime('%Y%m%d_%H%M%S')
        backup = BACKUP_ROOT / f'知识库文件夹_{batch}错写修正备份_{stamp}'
        for rel in touched:
            src = VAULT / rel
            if src.exists():
                dst = backup / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
        print(f'备份完成: {backup}')

    # 写入
    for rel in touched:
        p = VAULT / rel
        if not p.exists():
            print(f'  [跳过] 文件不存在: {rel}')
            continue
        text = p.read_text(encoding='utf-8')
        lines = text.splitlines(keepends=True)
        import re
        for i, line in enumerate(lines):
            body = line.rstrip('\r\n')
            if re.match(r'^\s*tags\s*:\s*\[', body):
                new, n, removed = apply_tag_line(line, tag_map.get(rel, {}))
                if n or removed:
                    lines[i] = new
                    counts['tag'] += n
                continue
            if re.match(r'^\s*title\s*:', body):
                nb = body
                for old, new in title_map.get(rel, []):
                    c = nb.count(old)
                    if c:
                        nb = nb.replace(old, new)
                        counts['title'] += c
                lines[i] = nb + (line[len(body):])
                continue
            nb = line
            for old, new in body_map.get(rel, []):
                c = nb.count(old)
                if c:
                    nb = nb.replace(old, new)
                    counts['body'] += c
            lines[i] = nb
        if apply:
            p.write_text(''.join(lines), encoding='utf-8')

        # 文件名
        for old, new in fname_map.get(rel, []):
            if old in p.name:
                new_name = p.name.replace(old, new)
                counts['filename'] += 1
                if apply:
                    dst = p.parent / new_name
                    if not dst.exists():
                        p.rename(dst)

    print(f'\n合计: {counts}')

    if not apply:
        print('\n预演完成，未写入。加 --apply 执行。')
        return

    # 校验：旧标签残留（仅检查 tag 类 old）
    problems = []
    for ch in by_type.get('tag', []):
        old = ch['old']
        for p in VAULT.rglob('*.md'):
            if '.obsidian' in p.parts or '.getnote_sync' in p.parts:
                continue
            text = p.read_text(encoding='utf-8')
            if re.search(r'^tags:\s*\[.*?' + re.escape(old) + r'.*?\]', text, re.M | re.S):
                problems.append(f'旧标签残留 {old}: {p.relative_to(VAULT)}')
                break
    for rel in touched:
        actual = VAULT / rel
        if not actual.exists():
            # 可能已改名，跳过
            continue
        text = actual.read_text(encoding='utf-8')
        if text.startswith('---'):
            parts = text.split('---', 2)
            if len(parts) >= 3:
                try:
                    yaml.safe_load(parts[1])
                except Exception as e:
                    problems.append(f'YAML 解析失败 {rel}: {e}')

    print('\n=== 校验 ===')
    if problems:
        for pr in problems:
            print('  -', pr)
    else:
        print('通过：旧标签无残留，YAML 可解析。')
    print(f'\n执行完成。下一步：update-dict 同步方案C字典 → rebuild_dict.py --apply。')


if __name__ == '__main__':
    main()
