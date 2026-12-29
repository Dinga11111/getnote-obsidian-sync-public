# Get笔记 API 与 CLI 技术参考

## CLI 位置与调用

- 可执行文件: `<Get笔记CLI路径>`
- PowerShell 调用必须使用 `.exe` 后缀（避免执行策略拦截）
- Python subprocess 调用必须指定 `encoding='utf-8'`
- Windows 控制台需 `sys.stdout.reconfigure(encoding='utf-8')` 防止 UnicodeEncodeError

## API 限制

| 限制类型 | 说明 |
|---------|------|
| QPS 全局限流 | `qps_global` — 具体阈值未公开 |
| QPS 桶级限流 | `qps_bucket` — 按知识库限流 |
| 时间格式 | 请求/响应: `YYYY-MM-DD HH:MM:SS`，`reset_at`: Unix 时间戳 |
| 列表参数 | 仅支持 `page` 和 `count`，无 `updated_at_min`/`since` 过滤 |
| 笔记ID | 修改后不变，是唯一不变标识符，必须用字符串类型存储（超过JS Number安全整数范围2^53会精度丢失） |
| DNS 可靠性 | `openapi.biji.com` 偶发 DNS 解析失败（`no such host`），属网络波动，重试即可 |

## 常用 CLI 命令

```bash
# 全部笔记列表 (JSON)
getnote.exe notes --all -o json

# 笔记详情
getnote.exe note <note_id> -o json

# 知识库列表
getnote.exe kbs -o json

# 知识库内全部笔记
getnote.exe kb <topic_id> --all -o json
```

## API 响应结构

### 笔记列表 (notes --all)
```json
{
  "data": {
    "notes": [
      {
        "note_id": "1909378890267419448",
        "id": 0,
        "title": "标题",
        "created_at": "2026-05-08 21:41:04",
        "updated_at": "2026-05-08 21:41:04",
        "note_type": "link",
        "tags": [{"name": "标签1"}]
      }
    ]
  }
}
```

### 知识库笔记 (kb --all)
```json
{
  "data": {
    "notes": [
      {
        "id": 0,           // ⚠️ 始终为0，不是真正的笔记ID
        "note_id": "1909378890267419448",  // ✅ 这才是笔记ID
        "title": "标题"
      }
    ]
  }
}
```

### 笔记详情 (note <id>)
```json
{
  "data": {
    "note": {
      "note_id": "...",
      "title": "...",
      "content": "正文markdown",
      "created_at": "...",
      "updated_at": "...",
      "note_type": "link|text",
      "tags": [{"name": "标签"}]
    }
  }
}
```

### 笔记详情 API（HTTP 直连，含子母关系字段）

**端点**: `GET https://openapi.biji.com/open/api/v1/resource/note/detail?id=<note_id>`

**认证**: 
- Header: `Authorization: <api_key>`（无Bearer前缀）
- Header: `X-Client-ID: <client_id>`

**响应**:
```json
{
  "data": {
    "note": {
      "note_id": "...",
      "title": "...",
      "content": "...",
      "is_child_note": false,
      "parent_id": "0",
      "children_ids": [1907047536922209160]
    }
  }
}
```

**注意**: 
- `note/list` 分页API不返回子笔记（`is_child_note` 全为 false）
- 子笔记只能通过 detail API 查询
- API Key 和 Client-ID 从 `~/.getnote/config.json` 读取（字段名: `api_key`, `client_id`）
- `getnote config` 命令不存在

## 关键陷阱

1. **`id` vs `note_id`**: `kb --all` 返回 `id: 0` + `note_id: <真实ID>`，必须用 `note_id`
2. **无服务端时间过滤**: API 不支持 `updated_at_min`，增量同步需客户端本地过滤
3. **QPS 限流**: 批量操作需每条间隔 0.3-1s，遇到 429 需等待
4. **空笔记**: 云端存在空标题空内容的笔记，需跳过
5. **topic_mapping.json 格式**: v2 格式为 `{"mapping": {...}, "topic_stats": {...}}`，读取时需检查 `mapping` 键
6. **Windows 编码**: print 输出含中文/emoji 时需 `sys.stdout.reconfigure(encoding='utf-8')`，否则 UnicodeEncodeError
7. **笔记ID精度**: 必须用字符串类型存储和传输，int/Number 会导致末尾被截断为00（JS Number 2^53限制）
8. **DNS波动**: `openapi.biji.com` 偶发 `no such host`，属网络问题非脚本bug，重试即可
9. **沙箱pyc阻止**: 沙箱安全策略阻止写入 `.pyc` 缓存文件，不影响脚本执行结果，exit code 仍为 0
10. **getnote_id截断bug**: 早期同步脚本用int类型存储ID导致末尾为00，已修复；后续脚本必须用字符串类型

## Frontmatter 标准模板

```yaml
---
getnote_id: 1909378890267419448
title: 标题
created_at: 2026-05-08 21:41:04
updated_at: 2026-05-08 21:41:04
note_type: link
tags: [标签1, 标签2]
topics: AI观察
---
```

## 子笔记 frontmatter 标准模板

```yaml
---
getnote_id: "1907047536922209160"
title: "子笔记标题"
created_at: "2026-05-08 21:41:04"
updated_at: "2026-05-08 21:41:04"
note_type: "text"
is_child_note: true
parent_id: "1907046988239612808"
tags: [标签1]
topics: 向追求学习的泛知识
---

正文内容...

📎 母笔记：[[母笔记标题]]
```
