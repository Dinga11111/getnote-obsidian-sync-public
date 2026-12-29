#!/usr/bin/env python3
"""
Get笔记 → Obsidian 增量同步脚本

自动流程: 映射重建 → 新笔记下载 → 内容更新同步 → 标签同步 → 孤儿归位 → 子笔记检测

Usage:
  python sync_incremental.py           # 增量同步
  python sync_incremental.py --full    # 全量同步
  python sync_incremental.py --dry-run # 试运行
  python sync_incremental.py --skip-mapping-update   # 跳过映射更新
  python sync_incremental.py --skip-child-sync       # 跳过子笔记同步
  python sync_incremental.py --skip-content-update   # 跳过内容更新同步
  python sync_incremental.py --skip-tag-sync         # 跳过标签同步
  python sync_incremental.py --skip-relocate         # 跳过孤儿归位
  python sync_incremental.py --from-mcp-dump <json>  # 合并 Get笔记 MCP list_notes(edited_from) 导出（发现层旁路）
"""
import json
import os
import re
import sys
import subprocess
import time
import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from itertools import islice

sys.stdout.reconfigure(encoding='utf-8')

import local_config as lc
import getnote_throttle

GETNOTE_BIN = lc.GETNOTE_BIN
DEFAULT_VAULT = lc.VAULT
DEFAULT_MAPPING = os.path.join(lc.WORKSPACE, 'topic_mapping.json')
BUILD_MAPPING_SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'build_topic_mapping.py')

CHILD_RELS_FILE = os.path.join(lc.WORKSPACE, 'child_parent_relationships.json')
CHILD_DIR_NAME = '子笔记'

# 2026-12-28 用户要求：本地不保留云端自带的「AI链接笔记」标签；
# 没有该标签的笔记在本地补「非AI链接笔记」标记（只写本地 frontmatter，不回写云端）。
LINK_NOTE_TAG = 'AI链接笔记'
NON_LINK_NOTE_TAG = '非AI链接笔记'


def apply_link_note_tag_rule(tag_names):
    """本地标签规则：去掉「AI链接笔记」；原本没有该标签的补「非AI链接笔记」。幂等。"""
    names = [t for t in tag_names if t != LINK_NOTE_TAG]
    if LINK_NOTE_TAG not in tag_names and NON_LINK_NOTE_TAG not in names:
        names.append(NON_LINK_NOTE_TAG)
    return names


def run_getnote(args, timeout=120, retries=2):
    """Run getnote CLI and return stdout. 跨进程节流（≥1.1s）+ 平台限流（请求过快）短重试。"""
    cmd = [GETNOTE_BIN] + args
    for attempt in range(retries + 1):
        try:
            getnote_throttle.wait_slot()
            result = subprocess.run(cmd, capture_output=True, text=True, encoding='utf-8', timeout=timeout)
            if result.returncode != 0:
                err = result.stderr[:300] if result.stderr else "Unknown error"
                if ('请求过快' in err or '429' in err or 'rate' in err.lower() or 'limit' in err.lower()) and attempt < retries:
                    time.sleep(1.5)
                    continue
                print(f"[ERROR] getnote: {err}")
                return None
            return result.stdout
        except subprocess.TimeoutExpired:
            if attempt < retries:
                time.sleep(1.5)
                continue
            print(f"[ERROR] Timeout after {timeout}s")
            return None
        except Exception as e:
            if attempt < retries:
                time.sleep(1.5)
                continue
            print(f"[ERROR] {e}")
            return None
    return None


def run_getnote_json(args, timeout=120):
    """Run getnote CLI and return parsed JSON."""
    output = run_getnote(args, timeout)
    if not output:
        return None
    try:
        return json.loads(output)
    except json.JSONDecodeError as e:
        print(f"[ERROR] JSON parse: {e}")
        return None


def load_state(sync_dir):
    """Load sync state from sync_state.json."""
    state_file = os.path.join(sync_dir, 'sync_state.json')
    if os.path.exists(state_file):
        try:
            with open(state_file, 'r', encoding='utf-8') as f:
                return json.load(f)
        except Exception:
            pass
    return {"last_sync": "", "total_synced": 0, "synced_ids": []}


def save_state(sync_dir, state):
    """Save sync state."""
    os.makedirs(sync_dir, exist_ok=True)
    state_file = os.path.join(sync_dir, 'sync_state.json')
    with open(state_file, 'w', encoding='utf-8') as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


def write_incremental_manifest(vault_dir, sync_dir, since_ts):
    """把本次同步期间被写入的笔记写入 manifest，供 A→B→C 检查流程使用。

    since_ts: 同步开始时间戳（略微提前 2 秒作为容差）。
    扫描 vault 中 mtime >= since_ts 的 .md（排除系统目录）。
    此时尚未执行标签错写检查/改名，mtime 干净可靠。
    """
    paths = []
    for root, dirs, files in os.walk(vault_dir):
        dirs[:] = [d for d in dirs if d not in ['.obsidian', '.getnote_sync']]
        for f in files:
            if not f.endswith('.md'):
                continue
            fp = os.path.join(root, f)
            try:
                if os.path.getmtime(fp) >= since_ts:
                    rel = os.path.relpath(fp, vault_dir).replace('\\', '/')
                    paths.append(rel)
            except OSError:
                pass
    paths.sort()
    os.makedirs(sync_dir, exist_ok=True)
    manifest = {
        "generated_at": datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        "since_ts": since_ts,
        "count": len(paths),
        "notes": paths,
    }
    out = os.path.join(sync_dir, 'incremental_manifest.json')
    with open(out, 'w', encoding='utf-8') as fh:
        json.dump(manifest, fh, ensure_ascii=False, indent=2)
    print(f"\n[增量清单] 本次同步涉及 {len(paths)} 篇笔记 → {out}")
    return paths


def get_local_note_ids(vault_dir):
    """Scan local vault and return set of existing note_ids."""
    local_ids = set()
    for root, dirs, files in os.walk(vault_dir):
        dirs[:] = [d for d in dirs if d not in ['.obsidian', '.getnote_sync']]
        for file in files:
            if not file.endswith('.md'):
                continue
            filepath = os.path.join(root, file)
            try:
                with open(filepath, 'r', encoding='utf-8') as f:
                    for line in islice(f, 15):
                        if line.startswith('getnote_id:'):
                            nid = line.split(':', 1)[1].strip().strip('"').strip("'").strip()
                            if nid and nid != '{{note_id}}':
                                local_ids.add(nid)
                            break
            except Exception:
                pass
    return local_ids


def get_all_cloud_notes():
    """Get all cloud notes list."""
    print("[INFO] 获取云端笔记列表...")
    data = run_getnote_json(['notes', '--all', '-o', 'json'], timeout=180)
    if not data:
        return []
    notes = data.get('data', {}).get('notes', [])
    print(f"[INFO] 云端共有 {len(notes)} 篇笔记")
    return notes


FAST_PAGES = 3  # 每日快路径最多拉取最近 3 页（约 60 篇）；不够覆盖到上次同步则回退全量


def get_cloud_notes_fast(last_sync_time, max_pages=FAST_PAGES):
    """每日快路径：只按游标拉最近 2-3 页云端笔记（新笔记都在最新页）。

    返回拉取到的 notes 列表；若拉取失败或 3 页仍未覆盖到上次同步时间，返回 None（由调用方回退全量）。
    """
    print(f"[INFO] 获取云端笔记列表（每日快路径，最多 {max_pages} 页）...")
    notes = []
    seen = set()
    cursor = None
    has_more = False
    pages = 0
    for _ in range(max_pages):
        args = ['notes', '-o', 'json']
        if cursor:
            args += ['--since-id', str(cursor)]
        data = run_getnote_json(args, timeout=60)
        if not data:
            print("[WARN] 快路径拉取云端笔记失败，改走全量拉取")
            return None
        d = data.get('data', {}) or {}
        page_notes = d.get('notes', []) or []
        pages += 1
        for n in page_notes:
            nid = str(n.get('note_id', n.get('id', '')))
            if nid and nid not in seen:
                seen.add(nid)
                notes.append(n)
        cursor = d.get('next_cursor')
        has_more = bool(d.get('has_more'))
        if not has_more or not page_notes:
            has_more = False
            break
        if last_sync_time != datetime.min:
            oldest = min(parse_datetime(n.get('created_at', '')) for n in page_notes)
            if oldest <= last_sync_time:
                break

    if has_more and last_sync_time != datetime.min and notes:
        oldest_all = min(parse_datetime(n.get('created_at', '')) for n in notes)
        if oldest_all > last_sync_time:
            print(f"[WARN] 最近 {pages} 页（{len(notes)} 篇）仍未覆盖到上次同步时间，改走全量拉取")
            return None
    print(f"[INFO] 快路径拉取 {pages} 页共 {len(notes)} 篇笔记")
    return notes


def get_note_detail(note_id):
    """Get note detail with content."""
    data = run_getnote_json(['note', str(note_id), '-o', 'json'], timeout=30)
    if not data:
        return None
    return data.get('data', {}).get('note', {})


def _norm_ts(value):
    """把 MCP dump 里的时间戳规整成 CLI 的 YYYY-MM-DD HH:MM:SS 格式（parse_datetime 只认这种）。"""
    s = str(value or '').strip()
    if len(s) >= 19 and s[4] == '-' and s[7] == '-' and s[10] in 'T ' and s[13] == ':':
        return s[:10] + ' ' + s[11:19]
    return s


def load_mcp_dump(dump_path):
    """读取 Get笔记 MCP list_notes(edited_from) 导出的旁路 JSON（发现层补盲，2026-12-30）。

    格式: {"notes": [{"note_id": "1931...", "title": "...", "created_at": "...", "updated_at": "...",
                     "topics": [{"id": "...", "name": "..."}]}]}
    （MCP list_notes 输出原样裁剪即可，只取用得到的字段。）
    返回 (notes, topics)：notes 为 stub 列表（带 _mcp_stub 标记、无 tags/content，正文由 CLI detail 取），
    topics 为 {note_id: 知识库名}；文件缺失/损坏/格式不符返回 (None, None)，调用方回退原 CLI 路径。
    """
    if not dump_path:
        return None, None
    try:
        with open(dump_path, 'r', encoding='utf-8') as f:
            data = json.load(f)
    except Exception as e:
        print(f"[WARN] MCP dump 读取失败，回退 CLI 路径: {e}")
        return None, None
    raw = data.get('notes') if isinstance(data, dict) else data
    if not isinstance(raw, list):
        print("[WARN] MCP dump 格式不符（缺少 notes 列表），忽略")
        return None, None
    notes, topics = [], {}
    for item in raw:
        if not isinstance(item, dict):
            continue
        nid = str(item.get('note_id') or item.get('id') or '').strip()
        if not nid.isdigit():
            continue
        created = _norm_ts(item.get('created_at'))
        notes.append({
            'note_id': nid,
            'title': item.get('title', '') or '',
            'created_at': created,
            'updated_at': _norm_ts(item.get('updated_at')) or created,
            'note_type': item.get('note_type', ''),
            'tags': [],
            '_mcp_stub': True,
        })
        for t in (item.get('topics') or []):
            if isinstance(t, dict) and t.get('name'):
                topics[nid] = t['name']
                break
    return notes, topics


def parse_datetime(dt_str):
    """Parse datetime string from API or frontmatter.
    支持格式：YYYY-MM-DD HH:MM:SS / YYYY-MM-DDTHH:MM:SS / YYYY-MM-DDTHH:MM:SSZ
    """
    if not dt_str:
        return datetime.min
    for fmt in ['%Y-%m-%d %H:%M:%S', '%Y-%m-%dT%H:%M:%S', '%Y-%m-%dT%H:%M:%SZ',
                '%Y-%m-%dT%H:%M:%S.%f', '%Y-%m-%dT%H:%M:%S.%fZ']:
        try:
            return datetime.strptime(dt_str, fmt)
        except ValueError:
            continue
    return datetime.min


def find_local_note_file(note_id, vault_dir):
    """通过getnote_id在本地查找笔记文件路径。
    
    Args:
        note_id: 笔记ID（字符串）
        vault_dir: Vault路径
    
    Returns:
        (filepath, local_updated_at) 或 (None, '')
    """
    for root, dirs, files in os.walk(vault_dir):
        dirs[:] = [d for d in dirs if d not in ['.obsidian', '.getnote_sync']]
        for f in files:
            if not f.endswith('.md'):
                continue
            fp = os.path.join(root, f)
            try:
                with open(fp, 'r', encoding='utf-8-sig') as fh:
                    head = fh.read(2000)
            except Exception:
                continue
            m_id = re.search(r'getnote_id:\s*["\']?(\d+)', head)
            if m_id and m_id.group(1) == str(note_id):
                m_upd = re.search(r'updated_at:\s*["\']?(\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2})', head)
                local_upd = m_upd.group(1) if m_upd else ''
                return fp, local_upd
    return None, ''


def sync_tag_updates(cloud_notes, vault_dir, dry_run=False):
    """标签同步（2026-12-20 改版）：只有云端有修改的笔记才走云端标签。

    旧版对所有本地笔记全量对比覆盖，导致一个死循环：本地 A→B/C 改名后，
    下次同步又用云端旧标签覆盖回来（复引入），每轮都要重改一遍。
    新版改为按来源判定：
    - 新笔记：save_note_to_file 保存时已写入云端 tags，天然符合，无需本函数处理；
    - 云端有修改的笔记（created_at != updated_at）：用 note/list 的云端 tags 覆盖本地；
    - 其余老笔记（云端未修改）：跳过，保留本地标签，避免复引入已修正的旧词。

    取舍（用户已知悉）：Get笔记的 AI 标签是异步补充的，但 updated_at 不随之更新；
    这类"云端没改但 AI 补了标签"的老笔记，新版不会同步到新标签。

    零额外API调用（复用 note/list 数据）；只读写 frontmatter 的 tags 行，不动正文；
    扫描本地文件只读前2000字符（frontmatter范围）。

    Args:
        cloud_notes: note/list API返回的全部笔记列表
        vault_dir: Vault路径
        dry_run: 试运行模式

    Returns:
        (updated_count, skipped_count)
    """
    print(f"\n{'=' * 60}")
    print("标签同步（仅云端有修改的笔记走云端tags）")
    print(f"{'=' * 60}")
    
    # Step 1: 构建云端标签映射 + 云端有修改的笔记ID集合
    cloud_tag_map = {}  # note_id -> set of tag names
    cloud_modified_ids = set()  # 云端有正文修改的笔记（created_at != updated_at）
    for note in cloud_notes:
        if note.get('_mcp_stub'):
            # MCP 旁路 stub 无云端 tags 字段：不参与标签比对，避免把本地标签清空
            # （新笔记保存/内容更新时会取 CLI 详情，自带云端 tags）
            continue
        nid = str(note.get('note_id', note.get('id', '')))
        tags = note.get('tags', [])
        tag_names = set(t.get('name', '') for t in tags if t.get('name'))
        # 2026-12-28：云端标签写入本地前统一走本地标签规则（去 AI链接笔记 / 补 非AI链接笔记）
        tag_names = set(apply_link_note_tag_rule(tag_names))
        cloud_tag_map[nid] = tag_names
        if note.get('created_at', '') != note.get('updated_at', ''):
            cloud_modified_ids.add(nid)
    
    print(f"[INFO] 云端标签映射: {len(cloud_tag_map)} 篇")
    print(f"[INFO] 云端有修改: {len(cloud_modified_ids)} 篇（仅这些同步云端标签，其余保留本地）")
    
    # Step 2: 扫描本地文件，对比标签
    need_update = []  # (filepath, note_id, cloud_tags_str)
    match_count = 0
    keep_local_count = 0  # 云端未修改，保留本地标签（不复引入）
    
    for root, dirs, files in os.walk(vault_dir):
        dirs[:] = [d for d in dirs if d not in ['.obsidian', '.getnote_sync']]
        for f in files:
            if not f.endswith('.md'):
                continue
            fp = os.path.join(root, f)
            try:
                with open(fp, 'r', encoding='utf-8-sig') as fh:
                    head = fh.read(2000)
            except Exception:
                continue
            
            m_id = re.search(r'getnote_id:\s*["\']?(\d+)', head)
            if not m_id:
                continue
            nid = m_id.group(1)
            
            # 2026-12-20：云端未修改的老笔记保留本地标签，不被云端旧词覆盖（根治复引入）
            if nid not in cloud_modified_ids:
                keep_local_count += 1
                continue
            
            cloud_tags = cloud_tag_map.get(nid)
            if cloud_tags is None:
                continue  # 云端已删除或子笔记，跳过
            
            # 提取本地tags
            m_tags = re.search(r'^tags:\s*\[(.*?)\]', head, re.MULTILINE)
            local_tags = set()
            if m_tags:
                tag_str = m_tags.group(1).strip()
                if tag_str:
                    local_tags = set(t.strip().strip('"').strip("'") for t in tag_str.split(','))
            
            if local_tags != cloud_tags:
                tags_str = ', '.join(sorted(cloud_tags)) if cloud_tags else ''
                need_update.append((fp, nid, tags_str))
            else:
                match_count += 1
    
    print(f"[INFO] 云端未修改、保留本地标签: {keep_local_count} 篇")
    print(f"[INFO] 云端有修改且标签一致: {match_count} 篇")
    print(f"[INFO] 云端有修改、需要更新: {len(need_update)} 篇")
    
    if not need_update:
        print("[INFO] 云端有修改的笔记标签均已最新，其余保留本地标签")
        return 0, 0
    
    if dry_run:
        print(f"\n[DRY RUN] 将更新 {len(need_update)} 篇笔记的标签")
        for fp, nid, tags_str in need_update[:5]:
            print(f"  - {os.path.basename(fp)[:50]} | tags: {tags_str[:60]}...")
        if len(need_update) > 5:
            print(f"  ... 还有 {len(need_update) - 5} 篇")
        return 0, 0
    
    # Step 3: 更新本地文件的tags行
    updated_count = 0
    failed_count = 0
    
    for i, (fp, nid, tags_str) in enumerate(need_update, 1):
        try:
            # 从tags_str重建cloud_tags集合用于验证
            cloud_tags = set(t.strip() for t in tags_str.split(', ') if t.strip())
            
            with open(fp, 'r', encoding='utf-8-sig') as fh:
                content = fh.read()
            
            # 替换frontmatter中的tags行
            new_tags_line = f'tags: [{tags_str}]'
            if re.search(r'^tags:\s*\[.*?\]', content, re.MULTILINE):
                new_content = re.sub(r'^tags:\s*\[.*?\]', new_tags_line, content, count=1, flags=re.MULTILINE)
            else:
                # frontmatter中无tags行，在---结束前插入
                lines = content.split('\n')
                fm_end = -1
                for j, line in enumerate(lines[1:], 1):
                    if line.strip() == '---':
                        fm_end = j
                        break
                if fm_end > 0:
                    lines.insert(fm_end, new_tags_line)
                    new_content = '\n'.join(lines)
                else:
                    new_content = content  # 无法找到frontmatter，跳过
            
            with open(fp, 'w', encoding='utf-8') as fh:
                fh.write(new_content)
            
            # 写入验证：读回文件确认tags已更新
            with open(fp, 'r', encoding='utf-8-sig') as fh:
                verify_head = fh.read(2000)
            m_verify = re.search(r'^tags:\s*\[(.*?)\]', verify_head, re.MULTILINE)
            if m_verify:
                verify_tags = set(t.strip().strip('"').strip("'") for t in m_verify.group(1).split(',') if t.strip())
                if verify_tags == cloud_tags:
                    updated_count += 1
                else:
                    # 写入后验证失败——可能文件被其他进程覆盖
                    failed_count += 1
                    if failed_count <= 5:
                        print(f"  [VERIFY FAIL] {os.path.basename(fp)[:50]}: expected {len(cloud_tags)} tags, got {len(verify_tags)}")
            else:
                updated_count += 1  # tags行存在但无法解析，算成功（边缘情况）
            
            if i % 100 == 0:
                print(f"  [{i}/{len(need_update)}] 已更新...")
        except Exception as e:
            failed_count += 1
            if failed_count <= 3:
                print(f"  [ERROR] {os.path.basename(fp)[:50]}: {e}")
    
    print(f"\n[标签同步] 完成: {updated_count} 成功, {failed_count} 失败")
    return updated_count, failed_count


def sync_content_updates(cloud_notes, vault_dir, dry_run=False):
    """内容更新同步：检查云端修改过的笔记，更新本地内容。
    
    采用方式B（第二省token）：
    1. 从云端列表筛选 created_at != updated_at 的笔记（约90/2108 ≈ 4%）
    2. 只读取这些笔记的本地frontmatter updated_at
    3. 云端更晚的笔记重新下载详情覆盖本地
    
    优势：
    - 无需全量扫描本地文件（方式A耗时30s+）
    - 无需维护额外状态文件（方式C首次需全量扫描）
    - 只扫描修改过的笔记对应的本地文件，token消耗低
    
    Args:
        cloud_notes: 云端全部笔记列表
        vault_dir: Vault路径
        dry_run: 试运行模式
    
    Returns:
        (updated_count, failed_count)
    """
    print(f"\n{'=' * 60}")
    print("内容更新同步（检查云端修改过的笔记）")
    print(f"{'=' * 60}")
    
    # Step 1: 筛选云端修改过的笔记
    modified_notes = []
    for note in cloud_notes:
        created = note.get('created_at', '')
        updated = note.get('updated_at', '')
        if created != updated:
            modified_notes.append(note)
    
    print(f"[INFO] 云端修改过的笔记: {len(modified_notes)} / {len(cloud_notes)} 篇")
    
    if not modified_notes:
        print("[INFO] 无修改过的笔记，跳过内容更新")
        return 0, 0
    
    # Step 2: 构建修改笔记ID集合，扫描本地文件提取updated_at
    modified_ids = set(str(n.get('note_id', '')) for n in modified_notes)
    local_map = {}  # getnote_id → (updated_at, filepath)
    
    for root, dirs, files in os.walk(vault_dir):
        dirs[:] = [d for d in dirs if d not in ['.obsidian', '.getnote_sync']]
        for f in files:
            if not f.endswith('.md'):
                continue
            fp = os.path.join(root, f)
            try:
                with open(fp, 'r', encoding='utf-8-sig') as fh:
                    head = fh.read(2000)
            except Exception:
                continue
            m_id = re.search(r'getnote_id:\s*["\']?(\d+)', head)
            if m_id and m_id.group(1) in modified_ids:
                m_upd = re.search(r'updated_at:\s*["\']?(\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2})', head)
                local_map[m_id.group(1)] = (m_upd.group(1) if m_upd else '', fp)
    
    print(f"[INFO] 本地匹配到 {len(local_map)} / {len(modified_ids)} 篇修改笔记")
    
    # Step 3: 对比云端和本地的updated_at，找出需要更新的笔记
    need_update = []
    for note in modified_notes:
        nid = str(note.get('note_id', ''))
        cloud_upd = note.get('updated_at', '')
        if not cloud_upd or nid not in local_map:
            continue
        local_upd, fp = local_map[nid]
        if not local_upd:
            # 本地无updated_at，需要更新
            need_update.append((nid, note, cloud_upd, local_upd, fp))
        elif parse_datetime(cloud_upd) > parse_datetime(local_upd):
            need_update.append((nid, note, cloud_upd, local_upd, fp))
    
    print(f"[INFO] 需要更新内容: {len(need_update)} 篇")
    
    if not need_update:
        print("[INFO] 所有笔记已是最新")
        return 0, 0
    
    if dry_run:
        print("\n[DRY RUN] 将更新:")
        for nid, note, cloud_upd, local_upd, fp in need_update:
            title = note.get('title', '')[:50]
            print(f"  - {title} | 云端:{cloud_upd} > 本地:{local_upd or 'N/A'}")
        return 0, 0
    
    # Step 4: 下载并覆盖本地文件
    updated_count = 0
    failed_count = 0
    
    for i, (nid, note, cloud_upd, local_upd, fp) in enumerate(need_update, 1):
        title = note.get('title', '')
        print(f"\n[{i}/{len(need_update)}] 更新: {title[:50]}")
        print(f"  云端: {cloud_upd} > 本地: {local_upd or 'N/A'}")
        
        # 通过API获取完整笔记内容（含content）
        detail = get_note_detail(nid)
        if not detail:
            print(f"  ✗ 获取详情失败")
            failed_count += 1
            continue
        
        # 获取本地文件的topics（保留知识库归属）
        local_topic = ''
        try:
            with open(fp, 'r', encoding='utf-8-sig') as fh:
                local_content = fh.read()
            m_topic = re.search(r'^topics:\s*(.+)$', local_content, re.MULTILINE)
            if m_topic:
                local_topic = m_topic.group(1).strip().strip('"').strip("'")
        except Exception:
            pass
        
        # 如果本地没有topics，尝试从topic_mapping获取
        if not local_topic:
            workspace_dir = lc.WORKSPACE
            topic_mapping = load_topic_mapping(workspace_dir)
            local_topic = topic_mapping.get(nid, '')
        
        # 格式化新内容
        new_content = format_note_md(detail, local_topic)
        
        # 覆盖本地文件
        try:
            with open(fp, 'w', encoding='utf-8') as fh:
                fh.write(new_content)
            print(f"  ✓ 已更新: {os.path.relpath(fp, vault_dir)}")
            updated_count += 1
        except Exception as e:
            print(f"  ✗ 写入失败: {e}")
            failed_count += 1
        
        time.sleep(0.3)  # QPS limit
    
    print(f"\n[内容更新] 完成: {updated_count} 成功, {failed_count} 失败")
    return updated_count, failed_count


def build_topic_mapping(workspace_dir, timeout=480, incremental=True):
    """Run build_topic_mapping.py to rebuild topic_mapping.json (与云端笔记列表并行执行).

    incremental=True（每日快路径）：只刷新 updated_at/note_count 变动的知识库，未变复用上次映射。
    incremental=False（周度全量/--full/--full-refresh）：全量并发拉取 20 个知识库。

    Uses --skip-orphans by default since orphan detection requires an extra
    full API call (notes --all) which is the main timeout risk. Orphan data
    from the previous run is preserved.
    """
    mode_txt = '增量模式' if incremental else '全量模式'
    print(f"[INFO] 重建知识库映射（{mode_txt}，跳过孤儿检测）...")
    cmd = [sys.executable, '-X', 'utf8', BUILD_MAPPING_SCRIPT,
           '--output', workspace_dir, '--skip-orphans', '--max-retries', '3']
    if incremental:
        cmd.append('--incremental')
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, encoding='utf-8', timeout=timeout)
        if result.returncode != 0:
            err = result.stderr[:300] if result.stderr else "Unknown error"
            print(f"[WARN] 映射重建失败: {err}")
            print("[WARN] 将使用现有映射继续同步")
            return False
        # Print build output (summary lines only)
        for line in result.stdout.split('\n'):
            if line.strip() and not line.startswith('  '):
                print(f"  {line}")
        print("[INFO] 映射重建完成")
        return True
    except subprocess.TimeoutExpired:
        print(f"[WARN] 映射重建超时 ({timeout}s)，将使用现有映射继续同步")
        return False
    except Exception as e:
        print(f"[WARN] 映射重建异常: {e}")
        print("[WARN] 将使用现有映射继续同步")
        return False


def load_topic_mapping(workspace_dir):
    """Load topic mapping from workspace with fallback paths."""
    # Try multiple candidate paths
    candidates = [
        os.path.join(workspace_dir, 'topic_mapping.json'),
        os.path.join(os.path.dirname(os.path.abspath(__file__)), 'topic_mapping.json'),
        os.path.join(lc.WORKSPACE, 'topic_mapping.json'),
    ]
    for mapping_file in candidates:
        if os.path.exists(mapping_file):
            try:
                with open(mapping_file, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                    if isinstance(data, dict) and 'mapping' in data:
                        return data['mapping']
                    return data
            except Exception as e:
                print(f"[WARN] Failed to load {mapping_file}: {e}")
                continue
    print("[WARN] No topic_mapping.json found, all notes will be saved to vault root")
    return {}


def format_note_md(note, topic_name=""):
    """Format note as Obsidian markdown with frontmatter."""
    title = note.get('title', 'Untitled')
    content = note.get('content', '')
    note_id = note.get('note_id', note.get('id', ''))
    created_at = note.get('created_at', '')
    updated_at = note.get('updated_at', '')
    note_type = note.get('note_type', 'text')
    tags = note.get('tags', [])
    tag_names = [t.get('name', '') for t in tags if t.get('name')]
    tag_names = apply_link_note_tag_rule(tag_names)
    tags_str = ', '.join(tag_names)

    fm_lines = [
        '---',
        f'getnote_id: {note_id}',
        f'title: {title}',
        f'created_at: {created_at}',
        f'updated_at: {updated_at}',
        f'note_type: {note_type}',
        f'tags: [{tags_str}]',
    ]
    if topic_name:
        fm_lines.append(f'topics: {topic_name}')
    fm_lines.append('---')
    fm_lines.append('')

    return '\n'.join(fm_lines) + content


# NOTE: TAG_TOPIC_RULES 已移除（2026-05-10）
# 孤儿笔记（无知识库归属）不再自动推断，保存到 vault 根目录，frontmatter topics 留空
# 原因：基于 tags 的推断太宽泛，结果与云端实际归属不一致


def api_detail_note(note_id):
    """Get note detail via API (includes is_child_note, parent_id, children_ids).
    Uses direct HTTP API call instead of CLI for richer metadata."""
    import urllib.request
    import urllib.error
    
    config_path = os.path.join(os.path.expanduser('~'), '.getnote', 'config.json')
    try:
        with open(config_path, 'r', encoding='utf-8') as f:
            cfg = json.load(f)
        api_key = cfg.get('api_key', '')
        client_id = cfg.get('client_id', '')
    except Exception:
        return None
    
    url = f"https://openapi.biji.com/open/api/v1/resource/note/detail?id={note_id}"
    req = urllib.request.Request(url)
    req.add_header('Authorization', api_key)
    req.add_header('X-Client-ID', client_id)
    
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                data = json.loads(resp.read().decode('utf-8'))
            note_data = data.get('data', {})
            return note_data.get('note', note_data)
        except urllib.error.HTTPError as e:
            if e.code == 429:
                wait = 2 ** attempt
                time.sleep(wait)
                continue
            return None
        except Exception:
            return None
    return None


def sync_child_note(child_id, parent_id, parent_title, vault_dir, child_rels):
    """同步单个子笔记：下载内容→创建原件+副本→更新关系文件。
    
    Args:
        child_id: 子笔记ID
        parent_id: 母笔记ID
        parent_title: 母笔记标题
        vault_dir: Vault路径
        child_rels: 关系文件数据(dict)
    
    Returns:
        (success: bool, child_title: str)
    """
    import re as _re
    
    # 通过 CLI 获取完整笔记内容
    note = get_note_detail(child_id)
    if not note:
        return False, ''
    
    child_title = note.get('title', '')
    content = note.get('content', '')
    tags = [t.get('name', '') for t in note.get('tags', []) if t.get('name')]
    tags = apply_link_note_tag_rule(tags)
    created_at = note.get('created_at', '')
    updated_at = note.get('updated_at', '')
    note_type = note.get('note_type', 'plain_text')
    
    if not child_title.strip() and not content.strip():
        return False, ''
    
    # 确定母笔记所在知识库文件夹
    topic = ''
    parent_link_target = ''
    
    # 查找母笔记本地文件
    for root, dirs, files in os.walk(vault_dir):
        dirs[:] = [d for d in dirs if d not in ['.obsidian', '.getnote_sync', CHILD_DIR_NAME]]
        for f in files:
            if not f.endswith('.md'):
                continue
            fp = os.path.join(root, f)
            try:
                with open(fp, 'r', encoding='utf-8-sig') as fh:
                    c = fh.read()
            except Exception:
                continue
            # 通过 getnote_id 匹配母笔记
            m = _re.search(r'getnote_id:\s*["\']?(\d+)', c[:2000])
            if m and m.group(1) == str(parent_id):
                topic = os.path.basename(root)
                parent_link_target = f[:-3]  # 去掉.md
                break
        if topic:
            break
    
    if not parent_link_target:
        # 兜底：sanitize母笔记标题
        forbidden = r'<>:"/\\|?*'
        parent_link_target = child_title  # 尽力而为
        for ch in forbidden:
            parent_link_target = parent_link_target.replace(ch, '')
    
    # sanitize子笔记文件名
    forbidden = r'<>:"/\\|?*'
    safe_child_title = child_title
    for ch in forbidden:
        safe_child_title = safe_child_title.replace(ch, '')
    if not safe_child_title.strip():
        safe_child_title = f'note_{child_id}'
    
    # 构建frontmatter
    tags_str = ', '.join(tags) if tags else ''
    fm_lines = [
        '---',
        f'getnote_id: "{child_id}"',
        f'title: "{child_title}"',
        f'created_at: "{created_at}"',
        f'updated_at: "{updated_at}"',
        f'note_type: "{note_type}"',
        'is_child_note: true',
        f'parent_id: "{parent_id}"',
        f'tags: [{tags_str}]' if tags_str else 'tags: []',
        f'topics: {topic}' if topic else 'topics: ',
        '---',
        '',
    ]
    
    body = content.rstrip('\n')
    body += f'\n\n📎 母笔记：[[{parent_link_target}]]\n'
    full_content = '\n'.join(fm_lines) + body
    
    # 写入原件（知识库文件夹）
    wrote_original = False
    if topic:
        orig_dir = os.path.join(vault_dir, topic)
        os.makedirs(orig_dir, exist_ok=True)
        orig_name = safe_child_title + '.md'
        orig_path = os.path.join(orig_dir, orig_name)
        if not os.path.exists(orig_path):
            with open(orig_path, 'w', encoding='utf-8') as fh:
                fh.write(full_content)
            print(f"        原件: {topic}/{orig_name}")
            wrote_original = True
    
    # 写入副本（子笔记文件夹）
    child_dir = os.path.join(vault_dir, CHILD_DIR_NAME)
    os.makedirs(child_dir, exist_ok=True)
    copy_name = safe_child_title + '.md'
    copy_path = os.path.join(child_dir, copy_name)
    with open(copy_path, 'w', encoding='utf-8') as fh:
        fh.write(full_content)
    print(f"        副本: {CHILD_DIR_NAME}/{copy_name}")
    
    # 更新关系文件
    if 'child_parent_map' not in child_rels:
        child_rels['child_parent_map'] = {}
    child_rels['child_parent_map'][str(child_id)] = {
        'title': child_title,
        'parent_id': str(parent_id),
    }
    
    if 'parent_details' not in child_rels:
        child_rels['parent_details'] = {}
    if str(parent_id) not in child_rels['parent_details']:
        child_rels['parent_details'][str(parent_id)] = {
            'title': parent_title,
            'children_ids': [int(child_id)] if child_id.isdigit() else [child_id],
        }
    else:
        existing_children = child_rels['parent_details'][str(parent_id)].get('children_ids', [])
        if int(child_id) not in existing_children and child_id not in existing_children:
            existing_children.append(int(child_id) if child_id.isdigit() else child_id)
        child_rels['parent_details'][str(parent_id)]['title'] = parent_title
    
    # 更新母笔记双向链接
    if topic and wrote_original:
        # 找到母笔记文件并添加子笔记链接
        for root, dirs, files in os.walk(vault_dir):
            dirs[:] = [d for d in dirs if d not in ['.obsidian', '.getnote_sync', CHILD_DIR_NAME]]
            for f in files:
                if not f.endswith('.md'):
                    continue
                fp = os.path.join(root, f)
                try:
                    with open(fp, 'r', encoding='utf-8-sig') as fh:
                        pc = fh.read()
                except Exception:
                    continue
                m = _re.search(r'getnote_id:\s*["\']?(\d+)', pc[:2000])
                if m and m.group(1) == str(parent_id):
                    # 收集所有子笔记链接目标
                    child_targets = []
                    for cid_str, cinfo in child_rels['child_parent_map'].items():
                        if cinfo.get('parent_id') == str(parent_id):
                            ct = cinfo.get('title', '')
                            if ct:
                                ct_safe = ct
                                for ch in forbidden:
                                    ct_safe = ct_safe.replace(ch, '')
                                child_targets.append(ct_safe)
                    
                    # 移除旧链接块
                    pc = pc.rstrip('\n')
                    pc = _re.sub(r'\n*📎 子笔记：.*$', '', pc, flags=_re.DOTALL)
                    if child_targets:
                        links = '\n'.join(f' - [[{ct}]]' for ct in child_targets)
                        pc += f'\n\n📎 子笔记：\n{links}\n'
                    
                    with open(fp, 'w', encoding='utf-8') as fh:
                        fh.write(pc)
                    break
            else:
                continue
            break
    
    return True, child_title


def sync_child_notes_for_new_notes(new_note_ids, vault_dir, child_rels_file):
    """对新同步的笔记检查是否为子笔记或母笔记，自动同步子笔记。
    
    Args:
        new_note_ids: 本次新同步的笔记ID列表
        vault_dir: Vault路径
        child_rels_file: 关系文件路径
    
    Returns:
        (synced_count: int, failed_count: int)
    """
    if not new_note_ids:
        return 0, 0
    
    print(f"\n{'=' * 60}")
    print("子笔记同步（自动检测新笔记的子母关系）")
    print(f"{'=' * 60}")
    
    # 加载关系文件
    child_rels = {}
    if os.path.exists(child_rels_file):
        try:
            with open(child_rels_file, 'r', encoding='utf-8') as f:
                child_rels = json.load(f)
        except Exception:
            child_rels = {}
    if 'child_parent_map' not in child_rels:
        child_rels['child_parent_map'] = {}
    if 'parent_details' not in child_rels:
        child_rels['parent_details'] = {}
    
    # 获取本地已有子笔记ID集合（避免重复同步）
    local_child_ids = set(child_rels['child_parent_map'].keys())
    
    synced = 0
    failed = 0
    
    for note_id in new_note_ids:
        note_id_str = str(note_id)
        print(f"\n  检查笔记 {note_id_str}...")
        
        detail = api_detail_note(note_id_str)
        if not detail:
            print(f"    ⚠ API detail查询失败，跳过")
            continue
        
        is_child = detail.get('is_child_note', False)
        parent_id = str(detail.get('parent_id', '') or '')
        children_ids = detail.get('children_ids', [])
        note_title = detail.get('title', '')
        
        time.sleep(0.5)  # QPS limit
        
        # 情况1：新笔记本身是子笔记
        if is_child and parent_id and parent_id != '0':
            if note_id_str in local_child_ids:
                print(f"    ✓ 已是已知子笔记，跳过")
                continue
            
            print(f"    📎 发现新子笔记: {note_title}")
            print(f"        母笔记ID: {parent_id}")
            
            # 查询母笔记标题
            parent_detail = api_detail_note(parent_id)
            parent_title = parent_detail.get('title', '') if parent_detail else ''
            if parent_title:
                print(f"        母笔记: {parent_title}")
            time.sleep(0.5)
            
            success, _ = sync_child_note(note_id_str, parent_id, parent_title, vault_dir, child_rels)
            if success:
                synced += 1
                local_child_ids.add(note_id_str)
            else:
                failed += 1
        
        # 情况2：新笔记是母笔记（有children_ids）
        elif children_ids and len(children_ids) > 0:
            print(f"    📋 母笔记，检查 {len(children_ids)} 个子笔记...")
            
            for cid in children_ids:
                cid_str = str(cid)
                if cid_str in local_child_ids:
                    continue  # 已同步
                
                # 检查子笔记是否已在本地（通过getnote_id扫描）
                already_local = False
                for root, dirs, files in os.walk(vault_dir):
                    dirs[:] = [d for d in dirs if d not in ['.obsidian', '.getnote_sync']]
                    for f in files:
                        if not f.endswith('.md'):
                            continue
                        fp = os.path.join(root, f)
                        try:
                            with open(fp, 'r', encoding='utf-8-sig') as fh:
                                head = fh.read(2000)
                        except Exception:
                            continue
                        import re as _re2
                        m = _re2.search(r'getnote_id:\s*["\']?(\d+)', head)
                        if m and m.group(1) == cid_str:
                            already_local = True
                            break
                    if already_local:
                        break
                    
                    if already_local:
                        continue
                
                if already_local:
                    local_child_ids.add(cid_str)
                    continue
                
                # 同步子笔记
                success, child_title = sync_child_note(cid_str, note_id_str, note_title, vault_dir, child_rels)
                if success:
                    synced += 1
                    local_child_ids.add(cid_str)
                    print(f"        ✓ 子笔记同步: {child_title}")
                else:
                    failed += 1
                    print(f"        ✗ 子笔记同步失败: {cid_str}")
                
                time.sleep(0.5)  # QPS limit
    
    # 保存关系文件
    if synced > 0:
        try:
            with open(child_rels_file, 'w', encoding='utf-8') as f:
                json.dump(child_rels, f, ensure_ascii=False, indent=2)
            print(f"\n  ✓ 关系文件已更新: {child_rels_file}")
        except Exception as e:
            print(f"\n  ⚠ 关系文件保存失败: {e}")
    
    print(f"\n  子笔记同步完成: {synced} 成功, {failed} 失败")
    return synced, failed


def relocate_orphan_notes(vault_dir, topic_mapping, dry_run=False):
    """自动归位根目录的孤儿笔记。
    
    扫描vault根目录（不含子文件夹）的.md文件，读取getnote_id，
    查topic_mapping获取知识库归属。有映射的笔记自动移动到对应
    知识库文件夹，并补充topics frontmatter字段。
    
    解决的问题：新笔记同步时映射中尚无归属（孤儿），保存到根目录。
    后续映射重建后有了归属，但已有笔记不会自动从根目录移走。
    
    Args:
        vault_dir: Vault路径
        topic_mapping: note_id -> topic_name 映射dict
        dry_run: 试运行模式
    
    Returns:
        relocated_count: int
    """
    print(f"\n{'=' * 60}")
    print("孤儿笔记自动归位（检查根目录笔记是否已有知识库归属）")
    print(f"{'=' * 60}")
    
    # 只扫描vault根目录，不递归子文件夹
    root_files = []
    for f in os.listdir(vault_dir):
        fp = os.path.join(vault_dir, f)
        if os.path.isfile(fp) and f.endswith('.md'):
            root_files.append(fp)
    
    if not root_files:
        print("[INFO] 根目录无.md文件，跳过")
        return 0
    
    relocated = 0
    skipped = 0
    
    for fp in root_files:
        try:
            with open(fp, 'r', encoding='utf-8-sig') as fh:
                content = fh.read()
        except Exception:
            continue
        
        # 提取getnote_id
        m_id = re.search(r'getnote_id:\s*["\']?(\d+)', content[:2000])
        if not m_id:
            continue  # 非Get笔记文件（如问心.md），跳过
        note_id = m_id.group(1)
        
        # 查映射
        topic_name = topic_mapping.get(note_id, '')
        if not topic_name:
            continue  # 仍无映射，跳过
        
        # 检查是否已有topics字段
        has_topics = bool(re.search(r'^topics:\s*\S+', content, re.MULTILINE))
        if has_topics:
            # 已有topics但仍在根目录，也需要移动
            pass
        
        filename = os.path.basename(fp)
        target_dir = os.path.join(vault_dir, topic_name)
        target_path = os.path.join(target_dir, filename)
        
        # 处理目标文件已存在的情况
        if os.path.exists(target_path):
            # 目标已存在同名文件，跳过移动（可能已在目标位置有副本）
            print(f"  [跳过] {filename[:50]} → {topic_name}/（目标已存在同名文件）")
            skipped += 1
            continue
        
        if dry_run:
            print(f"  [DRY] {filename[:50]} → {topic_name}/")
            relocated += 1
            continue
        
        # 补充topics frontmatter（如果没有的话）
        if not has_topics:
            # 在frontmatter的---结束前插入topics行
            lines = content.split('\n')
            fm_end = -1
            for i, line in enumerate(lines[1:], 1):
                if line.strip() == '---':
                    fm_end = i
                    break
            if fm_end > 0:
                lines.insert(fm_end, f'topics: {topic_name}')
                content = '\n'.join(lines)
        
        # 写入目标位置并删除原文件
        try:
            os.makedirs(target_dir, exist_ok=True)
            with open(target_path, 'w', encoding='utf-8') as fh:
                fh.write(content)
            os.remove(fp)
            print(f"  ✓ {filename[:50]} → {topic_name}/")
            relocated += 1
        except Exception as e:
            print(f"  ✗ {filename[:50]}: {e}")
    
    if relocated > 0 or skipped > 0:
        print(f"\n[归位] {relocated} 篇已移动, {skipped} 篇跳过")
    else:
        print("[INFO] 根目录无需归位的笔记")
    
    return relocated


def save_note_to_file(note, vault_dir, topic_name=""):
    """Save note to Obsidian vault, in topic subfolder if specified.
    
    孤儿笔记（topic_name为空）保存到 vault 根目录，不自动推断归属。
    
    文件名冲突处理：先检查已存在文件是否是同一条笔记（通过getnote_id），
    是则覆盖；否则才加 _1 后缀创建新文件。
    """
    note_id = str(note.get('note_id', note.get('id', '')))
    title = note.get('title', 'Untitled')

    # 孤儿笔记不推断，直接保存到根目录
    # （之前的 TAG_TOPIC_RULES 推断太宽泛，已移除）

    safe_title = "".join(c for c in title if c.isalnum() or c in ' _-').strip()
    if not safe_title:
        safe_title = f"note_{note_id}"

    filename = f"{safe_title}.md"
    target_dir = os.path.join(vault_dir, topic_name) if topic_name else vault_dir
    os.makedirs(target_dir, exist_ok=True)

    filepath = os.path.join(target_dir, filename)
    
    # 文件名冲突时：先检查是否是同一条笔记
    if os.path.exists(filepath):
        try:
            with open(filepath, 'r', encoding='utf-8-sig') as f:
                head = f.read(2000)
            m = re.search(r'getnote_id:\s*["\']?(\d+)', head)
            if m and m.group(1) == note_id:
                # 同一条笔记，直接覆盖
                pass
            else:
                # 不同笔记，文件名冲突，加后缀
                counter = 1
                base = filepath
                while os.path.exists(filepath):
                    name, ext = os.path.splitext(base)
                    filepath = f"{name}_{counter}{ext}"
                    counter += 1
        except Exception:
            # 读取失败，保守加后缀
            counter = 1
            base = filepath
            while os.path.exists(filepath):
                name, ext = os.path.splitext(base)
                filepath = f"{name}_{counter}{ext}"
                counter += 1

    content = format_note_md(note, topic_name)
    try:
        with open(filepath, 'w', encoding='utf-8') as f:
            f.write(content)
        return filepath
    except Exception as e:
        print(f"[ERROR] 保存失败: {e}")
        return None


def main():
    parser = argparse.ArgumentParser(description='Get笔记增量同步')
    parser.add_argument('--full', action='store_true', help='全量同步')
    parser.add_argument('--full-refresh', action='store_true',
                        help='强制全量刷新云端笔记列表与知识库映射（周度全量兜底的立即版）')
    parser.add_argument('--dry-run', action='store_true', help='试运行')
    parser.add_argument('--vault', default=DEFAULT_VAULT, help='Obsidian vault 路径')
    parser.add_argument('--skip-mapping-update', action='store_true', help='跳过映射更新，使用现有topic_mapping.json')
    parser.add_argument('--skip-child-sync', action='store_true', help='跳过子笔记同步')
    parser.add_argument('--skip-content-update', action='store_true', help='跳过内容更新同步（检查云端修改过的笔记并更新本地）')
    parser.add_argument('--skip-tag-sync', action='store_true', help='跳过标签同步（用云端tags更新本地frontmatter）')
    parser.add_argument('--skip-relocate', action='store_true', help='跳过孤儿笔记自动归位')
    parser.add_argument('--from-mcp-dump', default='', metavar='PATH',
                        help='合并 Get笔记 MCP list_notes(edited_from) 导出的 JSON（发现层旁路；缺失/损坏自动回退 CLI）')
    args = parser.parse_args()

    # 记录本次同步开始时间（提前 2 秒容差），用于生成增量笔记清单
    manifest_start_ts = time.time() - 2

    vault_dir = args.vault
    sync_dir = os.path.join(vault_dir, '.getnote_sync')

    print("=" * 60)
    print("Get笔记 → Obsidian 增量同步")
    print("=" * 60)

    # Load state
    state = load_state(sync_dir)
    last_sync_str = state.get('last_sync', '')
    last_sync_time = parse_datetime(last_sync_str)
    synced_ids = set(state.get('synced_ids', []))

    if args.full:
        print("[INFO] 全量同步模式")
        last_sync_time = datetime.min
        synced_ids = set()
    else:
        if last_sync_time == datetime.min:
            print("[INFO] 首次同步")
        else:
            print(f"[INFO] 上次同步: {last_sync_str}")

    # ===== A4：每日快路径 + 周度全量兜底 =====
    # 超过 7 天（或首次运行/--full/--full-refresh）才拉 notes --all + 全量映射；
    # 其余每日只拉最近 2-3 页云端列表 + 只刷新变动知识库的映射。
    last_full_str = state.get('last_full_sync', '')
    last_full_time = parse_datetime(last_full_str)
    weekly_due = (last_full_time == datetime.min) or (
        (datetime.now() - last_full_time) >= timedelta(days=7))
    is_full_refresh = bool(args.full or args.full_refresh or weekly_due)
    if is_full_refresh:
        if args.full_refresh:
            why = '--full-refresh'
        elif args.full:
            why = '--full'
        elif last_full_time == datetime.min:
            why = '首次建立全量基线'
        else:
            why = '已超过 7 天，周度全量兜底'
        print(f"[INFO] 全量刷新云端列表与知识库映射（{why}）")
    else:
        print(f"[INFO] 每日快路径：最近 {FAST_PAGES} 页云端列表 + 增量映射（上次全量: {last_full_str}）")

    # ===== 自动重建知识库映射（增量或全量）与获取云端笔记并行（A6） =====
    workspace_dir = lc.WORKSPACE

    def _mapping_task():
        if args.skip_mapping_update:
            return None
        return build_topic_mapping(workspace_dir, incremental=not is_full_refresh)

    def _cloud_task():
        if is_full_refresh:
            return get_all_cloud_notes()
        fast = get_cloud_notes_fast(last_sync_time)
        if fast is None:
            return get_all_cloud_notes()
        return fast

    with ThreadPoolExecutor(max_workers=2) as ex:
        f_map = ex.submit(_mapping_task)
        f_cloud = ex.submit(_cloud_task)
        try:
            f_map.result()
        except Exception as e:
            print(f"[WARN] 映射重建异常: {e}")
        cloud_notes = f_cloud.result()

    # ===== MCP 旁路（发现层，2026-12-30）：合并 list_notes(edited_from) dump =====
    # 只补“发现”（快路径页外被编辑的老笔记、上次同步结束前创建却漏同步的尾部笔记）；
    # 正文/标签仍走 CLI detail；dump 缺失/损坏时 load_mcp_dump 返回 None，自动回退原路径。
    mcp_ids = set()
    mcp_notes, mcp_topics = load_mcp_dump(args.from_mcp_dump)
    if mcp_notes:
        existing_ids = set(str(n.get('note_id', n.get('id', ''))) for n in cloud_notes)
        added = 0
        for mn in mcp_notes:
            nid = mn['note_id']
            mcp_ids.add(nid)
            if nid not in existing_ids:
                cloud_notes.append(mn)
                existing_ids.add(nid)
                added += 1
        print(f"[INFO] MCP 旁路: dump {len(mcp_notes)} 篇（快路径已含 {len(mcp_notes) - added} 篇，额外补入 {added} 篇）")

    if args.skip_mapping_update:
        print("[INFO] 跳过映射更新（使用缓存）")

    # Get topic mapping (try workspace dir, fallback to script dir)
    topic_mapping = load_topic_mapping(workspace_dir)
    print(f"[INFO] 加载映射: {len(topic_mapping)} 条")
    if mcp_topics:
        patched = sum(1 for nid, topic_name in mcp_topics.items() if topic_mapping.get(nid) != topic_name)
        topic_mapping.update(mcp_topics)
        print(f"[INFO] MCP 旁路: 用 dump topics 补齐/校正映射 {patched} 条")

    # Get local existing IDs (to avoid duplicates)
    local_ids = get_local_note_ids(vault_dir)
    print(f"[INFO] 本地已有 {len(local_ids)} 篇笔记")

    if not cloud_notes:
        print("[WARN] 未获取到云端笔记")
        return

    # Filter: new notes not in local, and newer than last sync
    new_notes = []
    for note in cloud_notes:
        nid = str(note.get('note_id', note.get('id', '')))
        created_at = note.get('created_at', '')
        created_time = parse_datetime(created_at)

        # Skip if already synced or already local
        if nid in synced_ids or nid in local_ids:
            continue
        # MCP 旁路发现的笔记不受 created_at > last_sync 限制（补上次同步结束前创建却被漏掉的）
        if args.full or created_time > last_sync_time or nid in mcp_ids:
            new_notes.append(note)

    print(f"[INFO] 需要同步: {len(new_notes)} 篇新笔记")

    new_synced_ids = []  # 本次新同步的笔记ID（用于子笔记检测）

    if not new_notes:
        print("[INFO] 无新笔记")
    elif args.dry_run:
        print("\n[DRY RUN] 将同步:")
        for note in new_notes[:10]:
            print(f"  - {note.get('title', 'Untitled')} ({note.get('created_at', '')})")
        if len(new_notes) > 10:
            print(f"  ... 还有 {len(new_notes) - 10} 篇")
    else:
        # Sync new notes
        synced_count = 0
        failed_count = 0
        orphan_count = 0

        for i, note in enumerate(new_notes, 1):
            nid = str(note.get('note_id', note.get('id', '')))
            title = note.get('title', 'Untitled')
            topic_name = topic_mapping.get(nid, '')

            # Get full detail if no content
            if not note.get('content'):
                detail = get_note_detail(nid)
                if detail:
                    note = detail
                elif note.get('_mcp_stub'):
                    # MCP 旁路 stub 只有标题没有正文：详情失败不落盘空笔记
                    print(f"[{i}/{len(new_notes)}] 跳过: MCP 旁路笔记获取详情失败 ID:{nid}")
                    failed_count += 1
                    continue

            # Skip empty notes
            if not note.get('title', '').strip() and not note.get('content', '').strip():
                print(f"[{i}/{len(new_notes)}] 跳过空笔记 ID:{nid}")
                continue

            filepath = save_note_to_file(note, vault_dir, topic_name)
            if filepath:
                print(f"[{i}/{len(new_notes)}] 同步: {title[:50]}")
                if topic_name:
                    print(f"        → {topic_name}")
                else:
                    orphan_count += 1
                    print(f"        [孤儿] 无知识库归属，已保存到根目录")
                synced_count += 1
                synced_ids.add(nid)
            else:
                print(f"[{i}/{len(new_notes)}] 失败: {title[:50]}")
                failed_count += 1

            time.sleep(0.3)  # QPS limit

        # 记录本次新同步的笔记ID（用于子笔记检测）
        new_synced_ids = [str(nid) for nid in synced_ids if nid not in (state.get('synced_ids', []) or [])]
        
        # Update state
        now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        state['last_sync'] = now
        state['total_synced'] = state.get('total_synced', 0) + synced_count
        state['synced_ids'] = list(synced_ids)
        save_state(sync_dir, state)

        print(f"\n{'=' * 60}")
        print(f"同步完成! 成功: {synced_count}, 失败: {failed_count}, 孤儿: {orphan_count}")
        print(f"同步时间: {now}")
        if orphan_count > 0:
            print(f"[提示] {orphan_count} 篇笔记无知识库归属，已保存到根目录")
            print(f"       运行 organize_by_topic.py 整理，或手动分类")
        print(f"{'=' * 60}")

    # ===== 内容更新同步 =====
    # 检查云端修改过的笔记（created_at != updated_at），更新本地内容
    # 在新笔记同步之后、子笔记同步之前执行
    # 无论是否有新笔记都需要执行（检查已有笔记的云端修改）
    if not args.skip_content_update and not args.dry_run:
        try:
            content_updated, content_failed = sync_content_updates(
                cloud_notes, vault_dir, dry_run=False
            )
        except Exception as e:
            print(f"\n[WARN] 内容更新同步异常: {e}")
    elif args.skip_content_update:
        print("\n[INFO] 跳过内容更新同步（--skip-content-update）")

    # ===== 标签同步（2026-12-20 改版）=====
    # 只对云端有修改（created_at != updated_at）的笔记同步云端标签；
    # 云端未修改的老笔记保留本地标签，避免把已修正的旧词复引入。
    # 新笔记保存时已写入云端 tags；此处只补云端改过那部分的标签。
    if not args.skip_tag_sync and not args.dry_run:
        try:
            tag_updated, tag_failed = sync_tag_updates(
                cloud_notes, vault_dir, dry_run=False
            )
        except Exception as e:
            print(f"\n[WARN] 标签同步异常: {e}")
    elif args.skip_tag_sync:
        print("\n[INFO] 跳过标签同步（--skip-tag-sync）")

    # ===== 孤儿笔记自动归位 =====
    # 映射重建后，之前因无映射而保存到根目录的笔记可能已有知识库归属
    # 自动将其移动到正确的知识库文件夹
    # 必须在映射重建之后、子笔记同步之前执行
    if not args.dry_run and not args.skip_relocate:
        try:
            # 重新加载映射（映射重建可能已更新）
            topic_mapping = load_topic_mapping(workspace_dir)
            relocated = relocate_orphan_notes(vault_dir, topic_mapping, dry_run=False)
            if relocated > 0:
                print(f"\n[归位] {relocated} 篇孤儿笔记已移至正确知识库文件夹")
        except Exception as e:
            print(f"\n[WARN] 孤儿笔记归位异常: {e}")
    elif args.skip_relocate:
        print("\n[INFO] 跳过孤儿笔记归位（--skip-relocate）")

    # ===== 子笔记自动同步 =====
    # 对本次新同步的笔记检查子母关系，自动同步新子笔记
    if not args.skip_child_sync and new_synced_ids:
        try:
            child_synced, child_failed = sync_child_notes_for_new_notes(
                new_synced_ids, vault_dir, CHILD_RELS_FILE
            )
            if child_synced > 0:
                print(f"\n[子笔记] 自动同步 {child_synced} 篇新子笔记")
        except Exception as e:
            print(f"\n[WARN] 子笔记同步异常: {e}")
            print(f"       可手动运行 manage_child_notes.py discover && manage_child_notes.py sync")
    elif args.skip_child_sync:
        print("\n[INFO] 跳过子笔记同步（--skip-child-sync）")

    # ===== 记录全量刷新时间（周度兜底计时） =====
    if is_full_refresh and cloud_notes and not args.dry_run:
        state['last_full_sync'] = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        save_state(sync_dir, state)

    # ===== 生成增量笔记清单（供 A→B→C 错写检查流程使用） =====
    # 在所有同步动作完成后、任何检查/改名之前执行，确保 mtime 只反映同步写入。
    if not args.dry_run:
        try:
            write_incremental_manifest(vault_dir, sync_dir, manifest_start_ts)
        except Exception as e:
            print(f"\n[WARN] 增量清单生成失败: {e}")
            print("       检查流程可回退到按 ctime 界定增量笔记。")


if __name__ == '__main__':
    main()
