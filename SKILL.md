---
name: getnote-1
description: Get笔记 → Obsidian 增量同步技能。用于将 Get笔记 云端笔记同步到本地 Obsidian Vault，按知识库分类整理，并保持增量同步状态。当用户需要：同步笔记到 Obsidian、更新本地笔记、按知识库整理笔记、去重清理、检查同步完整度时使用此技能。
---

# Get笔记 → Obsidian 增量同步

> **本机配置**：下方命令中的 `<Skill目录>` / `<工作目录>` / `<Vault路径>` 等占位符对应本机 `~/.getnote/config.json` 的 `paths.skill_dir` / `paths.workspace` / `paths.vault`；脚本运行时自动读取，无需改代码（见 README「使用前配置」）。

## 日常同步（两步 + 增量检查）

```powershell
cd <工作目录>

# 1. 增量同步（自动：映射重建→新笔记下载→内容更新→标签同步→孤儿归位→子笔记检测）
#    结束时会写 incremental_manifest.json（本次增量笔记清单）
python -X utf8 <Skill目录>\scripts\sync_incremental.py

# 2. 验证完整度
python -X utf8 <Skill目录>\scripts\check_missing.py

# 3. 增量笔记错写检查（2026-12-30 阶段4 起：合并预检 + 1 份审核包 + 1 份判决）
#    若 incremental_manifest.json 的 count > 0 才做
cd <Skill目录>\audit
python -X utf8 precheck_all.py
#   → 单进程依次 init→check-a→中英线索→check-b→check-c→check-x→事实锚点（约 10s；记下打印的批次号）
python -X utf8 prep_review.py --batch <批次号>
#   → 生成 reports/审核包_<批次号>.md（一次读完即可裁决）+ .json + 判决模板_<批次号>.json
#   → AI 按审核包写 1 份判决 JSON：reports/判决_<批次号>.json（紧凑 verdicts，格式见审核包头部/模板）

# 4. 批次收尾（2026-12-29 新流程）：高置信自动落盘 + 字典迭代 + 台账 + 本地 commit
#    + pending v2 + 累积《待确认总表》+ 出《自动落盘记录》
python -X utf8 finalize_batch.py --batch <批次号> --decisions reports/判决_<批次号>.json --apply
#    ← 定时任务到这里结束，不再停下等用户确认（默认不带 --apply 为预演）
#    兼容旧路径：若已手工写好 pending v1，仍可用 --from-pending；原单命令（audit_orchestrator.py init/check-a/...、cn_batch_hint.py）保留兼容

# 5. 用户有空时说「处理待确认总表」时（在场会话执行，不在定时任务里）：
#    先读 reports/待确认总表.md，按用户口径选一种（默认预演，加 --apply 才写入）
python -X utf8 confirm_deferred.py --all --apply                     # 全部确认
python -X utf8 confirm_deferred.py --except DQ-0002,DQ-0005 --apply # 除某些外都确认
python -X utf8 confirm_deferred.py --decisions decisions.json --apply # 逐条裁定
#    ← 补做落盘 + 提示表/字典迭代 + 台账 + 本地 commit + 归档并清零总表
```

## 参数

| 参数 | 说明 |
|------|------|
| `--full` | 全量同步（首次/重建状态） |
| `--dry-run` | 试运行 |
| `--skip-mapping-update` | 跳过映射更新（用缓存） |
| `--skip-child-sync` | 跳过子笔记同步 |
| `--skip-content-update` | 跳过内容更新同步 |
| `--skip-tag-sync` | 跳过标签同步 |
| `--skip-relocate` | 跳过孤儿笔记自动归位 |
| `--from-mcp-dump <PATH>` | 合并 Get笔记 MCP `list_notes(edited_from)` 导出 JSON（发现层旁路，见下） |

### MCP 旁路（发现层，2026-12-30）
- 定时任务在同步前先做：AI 调 Get笔记 MCP `list_notes(edited_from=<last_sync>, response_mode=compact, page_size=100)`（`last_sync` 取自 `<Vault路径>\.getnote_sync\sync_state.json`，转 +08:00 的 RFC3339；按 `cursor` 翻页直到 `has_more=false`），把返回 notes 精简为 `{"note_id","title","created_at","updated_at","topics"}` 写入 `<工作目录>\mcp_recent.json`（`{"notes":[...]}`），再运行：
  `python -X utf8 <Skill目录>\scripts\sync_incremental.py --from-mcp-dump <工作目录>\mcp_recent.json`
- 作用：补 CLI 快路径盲区（快路径页外被编辑的老笔记；上次同步结束前创建却被漏同步的尾部笔记——`created_at <= last_sync` 时原逻辑会永远跳过）；dump 的 `topics` 用于补齐/校正映射。
- 边界：MCP 只做发现层；正文/标签仍由 CLI detail 获取（MCP 批量取正文有预算 defer、单篇可能被敏感内容拦截）。stub 笔记详情失败时不落盘空笔记；stub 不参与标签覆盖（防清空本地标签）；dump 过期无害（已同步 ID 自动跳过）。
- 回退：MCP 不可用/报错时不写 dump 或直接运行原命令；dump 缺失/损坏/格式不符时脚本打印 WARN 并走原 CLI 路径。

## 增量笔记错写检查流程（A→B→C→X，同步后必做）

> 目的：每次增量同步后，对**本次同步写入的笔记**做错别字/错词/错译名/专名张冠李戴检查。
> 核心原则：**只出候选，不改笔记；确认后才改；改前必备份；改后迭代字典。**
> 所有工具在 `skills\getnote-1\audit\`（自包含，三层字典主副本在 `audit\spellcheck\layers\`）。

> **确认门禁（2026-12-29 改版：高置信自动落盘 + 待确认总表累计）**：
> - 定时任务一次连跑：同步 → `precheck_all.py`（init + check-a + 中英线索 + check-b + check-c + check-x + 事实锚点）
>   → `prep_review.py --batch <批次号>` 生成审核包 → AI 读审核包写 `reports/判决_<批次号>.json`
>   → `finalize_batch.py --batch <批次号> --decisions reports/判决_<批次号>.json --apply`。
>   （旧路径仍兼容：手工写三份 pending v1 后 `--from-pending`。）
> - `finalize_batch.py` 对 **仅「可靠度=高」** 的 changes：磁盘复核 → 备份 → 改笔记 → 写 approved 标准名
>   → update-dict → rebuild_dict --apply → sync_decision_tables --apply → 台账 `auto_applied` → 本地 git commit（不 push）；
>   任一条校验/写入失败只把该条转入《待确认总表》，其余高置信项照常落盘。
> - 中置信 / 低置信 / 需你裁定一律不改，累计进《待确认总表》（`audit/deferred_queue.json` + `reports/待确认总表.md`），
>   可跨多批累积；每批另出 `reports/自动落盘记录_<批次号>.md`（留痕、无需确认）。
> - 用户有空时一次处理总表：AI 读总表、按「全部确认 / 除某些外都确认 / 逐条裁定」运行 `confirm_deferred.py ... --apply`；
>   **每次确认处理后，中/低/待裁定不管改不改全部清零**（先归档 `audit/deferred_archive/deferred_queue_<时间戳>.json`，
>   再清空队列与总表），下一次增量同步重新起一份新总表。
> - 无人值守定时任务只允许按上述 `finalize_batch.py --apply` 自动落盘高置信项；不得落盘中/低/待裁定、不得自行裁定需裁定项。
> - 旧版「综合分级报告唯一确认点」已停用：`render_all_report.py` 等只读报告脚本仅作留档/排查，不再作为确认门禁。
> - 标准节奏：
>   1. 定时任务：同步 → `precheck_all.py` → `prep_review.py` → AI 读审核包 1 次写 1 份判决 JSON
>      → `finalize_batch.py --decisions ... --apply`（高置信自动落盘 + 字典迭代 + 本地 commit + 写自动落盘记录 + 累积待确认总表）→ 输出摘要文字后结束；
>   2. 用户有空时（可能隔了多批）：「处理待确认总表」→ 读 `reports/待确认总表.md` → 按用户口径执行
>      `confirm_deferred.py`（全部确认 / 除某些外都确认 / 逐条裁定）→ 补做落盘 + 提示表/字典迭代 + 台账 + 本地 commit
>      → 归档并清零队列与总表；
>   3. **四类逐类核对**：写 changes 前必须逐类检查 tag / body / title / filename，有错写的都要进 changes（按实际位置写 type）；
>   4. 版本不定简称项默认原版、不并入高置信 changes，写入 pending 的 `needs_ruling` 进总表「需你裁定」等你给口径；
>   5. 语义近似官方名同理写 `needs_ruling` 进总表「需你裁定」，不自行改。
> - 用户确认总表时的口径不是高置信自动落盘许可：定时任务不得替用户裁定需裁定项；确认补做只在用户指示后由在场会话执行。

### 触发条件
`sync_incremental.py` 结束时会在 `<Vault路径>\.getnote_sync\incremental_manifest.json`
写入本次同步涉及的笔记清单（新增 + 内容更新 + 标签更新 + 子笔记 + 归位）。
若 `count > 0`，进入下面的检查流程；若为 0 或清单不存在，跳过检查。

### 阶段总览（2026-12-30 阶段4 新流程：合并预检 + 1 份审核包 + 1 份判决 + 高置信自动落盘）
```
同步 → manifest
  → precheck_all.py（单进程）：init → check-a → 中英线索 → check-b → check-c → check-x → 事实锚点
  → prep_review.py --batch <批次号>：reports/审核包_<批次号>.md/.json + 判决模板_<批次号>.json（含 F 事实锚点段）
  → AI 读审核包 1 次（F 段可疑项用 WebSearch 联网核验），写 reports/判决_<批次号>.json（紧凑 verdicts）
  → finalize_batch.py --batch <批次号> --decisions reports/判决_<批次号>.json --apply
       ├─ 高置信 changes：磁盘复核 → 备份 → apply → approved 标准名 → 字典链 → 台账 auto_applied → 本地 commit
       ├─ 中/低/待裁定：并入 deferred_queue + 渲染《待确认总表》
       └─ 输出 pending v2 + reports/自动落盘记录_<批次号>.md
  → 定时任务结束（不等确认）
  →（用户有空时）读 reports/待确认总表.md → confirm_deferred.py --apply
       → 补做落盘/提示表/字典迭代/台账 deferred_confirmations/本地 commit → 归档 + 清零总表
```

### 预检合并：precheck_all.py（B1，2026-12-30）
```powershell
python -X utf8 precheck_all.py                       # 默认生成当前时间批次；记下打印的「批次 <批次号>」
python -X utf8 precheck_all.py --batch <批次号>       # 指定批次
python -X utf8 precheck_all.py --skip-init --batch <批次号>  # 复用已有批次数据只补跑检查
```
- 单进程依次调用 init → check-a → cn_batch_hint → check-b → check-c → check-x → fact_anchor_hint，共享词表/jieba/黑名单，消除 6 次重复启动与重复读大词表；全库背景特征按 (mtime,size) 缓存在 `audit/data/vault_bg_cache.json`（只重算新增/改动笔记）。
- 产物与原逐命令完全一致（`data/batch_<批次>_*.json`、`reports/A_候选/B_候选/C_候选/X_主动扫描/中文线索/事实锚点_<批次>.*`）；`--skip-hint` 可跳过全库背景线索；任一阶段失败会打印失败阶段并以非零退出，其余阶段继续。
- 原单命令（`audit_orchestrator.py init/check-a/check-b/check-c/check-x`、`cn_batch_hint.py`、`fact_anchor_hint.py`）保留兼容。实测真实批次（9 篇/全库 2663 篇）：热缓存 9s 左右（含事实锚点约 +1s）。

### 审核包与紧凑判决：prep_review.py（C1/C3，2026-12-30）
```powershell
python -X utf8 prep_review.py --batch <批次号>
#   → reports/审核包_<批次号>.md（一次读完即可裁决）+ 审核包_<批次号>.json（结构化全量）
#   → reports/判决模板_<批次号>.json（空模板）
```
- 审核包把 A/B/C/X1/X2 候选 + 中英线索 + 事实锚点统一编号（`A-001…`/`B-…`/`C-…`/`X1-…`/`X2-…`/`H-…`/`F-…`），每项带完整原句上下文（最多 2~3 句）、既往判例（decision_ledger）、提示表/黑名单/版本不定简称命中、标签/路径等；末尾附全部既往裁定台账，AI 无需再逐个探针读文件。
- AI 只交 1 份紧凑判决 `reports/判决_<批次号>.json`：
```json
{
  "batch": "<批次号>",
  "verdicts": [
    {"id": "A-007", "level": "高", "verdict": "改", "note": "黑名单确证；type/path 默认取候选", "type": "tag", "new": "可选覆盖"},
    {"id": "A-016", "level": "待确认", "verdict": "不改", "note": "版本上下文完整，默认原版"},
    {"id": "X2-003", "level": "低", "verdict": "不改", "note": "正常专名"},
    {"id": "F-001", "level": "高", "verdict": "改", "note": "联网多源确证官方为 GPT-6 Astra",
     "changes": [
       {"path": "AI使用技巧/…GPT-6 Austria…md", "type": "body", "old": "GPT-6 Austria", "new": "GPT-6 Astra"},
       {"path": "AI使用技巧/…GPT-6 Austria…md", "type": "tag", "old": "GPT-6 Austria", "new": "GPT-6 Astra"}
     ]}
  ],
  "needs_ruling": [
    {"id": "A-016", "kind": "ambiguous_version", "note": "口径"}
  ]
}
```
  - `level`：高=确定错写必改（A/B/C 默认 `type=tag`，错写实际在正文/标题/文件名须显式给 `type`；`path` 默认候选 rel/首路径，`new` 默认候选 suggest，要覆盖时显式给）；中=改动建议（可带 `new` 进总表「待确认改动建议」）；低=默认不改（备查）；待确认=需用户裁定（配合 `needs_ruling`）。
  - **F 段（事实锚点）判决**：`type` 必填（无默认 tag）；同一锚点多处/多类型改法用 `changes` 数组 `[{path,type,old,new}]` 逐条给（也可用单条 `path/type/old/new`）；判高但没给可用改法（缺 type/new）自动降「待确认」不落盘；没写进 verdicts 的 F 项自动按低兜底。
  - 高置信但无可用新值 → 自动降为「待确认」不落盘；`needs_ruling` 引用的候选项自动进对应阶段 `needs_ruling`。
  - 未在 `verdicts` 里出现的候选自动按「低」兜底进备查（候选无漏）。
  - 判决文件由 `finalize_batch.py --decisions <判决文件>` 直接消费（内部 `prep_review.expand_verdicts` 展开为 `{A,BC,X}` 阶段输入，同样支持旧的阶段格式 decisions JSON）。

### 事实锚点联网核验（F 段，2026-12-31 新增；把 12-31 一次性「联网拷问」迭代进常规流程）
背景：2026-12-31 曾对近两次同步 26 篇笔记抽取 665 个事实锚点（英文专名/型号/短语/缩写），AI 逐个 WebSearch 多源交叉核验，产出只读报告《联网拷问疑似转写错误…》，用户逐条裁定后由补做链落盘。该审查现已固化为审核包 F 段：
- **脚本只抽锚点、不联网**：`precheck_all.py` 的 `fact-anchor` 阶段（`audit/fact_anchor_hint.py`）从本批快照 `data/batch_<批次>_notes.json` 抽取英文短语/型号/首字母大写或含数字 token，写 `reports/事实锚点_<批次>.json/.md`；同一 token 跨篇聚合成一条（保留原大小写，附各篇位置/上下文，`by_rel`），只保留正文/标题/文件名命中（标签只展示分布），滤掉常见通用词、纯小写词、URL、文件名残留，并去掉被更长候选完全覆盖的子片段（`Austria ⊂ GPT-6 Austria`）。另收集「转写/ASR/误识/口误/应为/拼写」等自注行（建议不改）。
- **审核包 F 段**：每项给 token、类型（短语/型号/专名token）、出现位置计数（body/title/filename/tag）、原句上下文、既有判例/黑名单命中；同一 token 只出一项（跨篇时列出各篇路径/位置/原句，判高时 `changes` 按篇给 path）。**X2 中与 F 重复的词（忽略大小写）自动并入 F 段**，不再在 X2 重复出题（审核包顶部会写合并条数）。
- **AI 在语义审核阶段联网核验**（定时任务内用 WebSearch，不写进脚本）：对可疑人名、产品/模型/工具名、缩写、型号逐个查官方写法（官网 > 权威媒体 > 百科），多源确证错写才判「高」并给 `changes`（type 必填，可多条）；拿不准的判「中/低/待确认」或不写（自动低）；正常专名可省略。转写自注行（笔记自己已注明「口误/应为…」）可不改。
- **安全边界**：常见词或极易误伤的词（如 `Lab`/`George`/`David`/`Gold`/`Holder`/`Jacob`/`IEA`/`MCC` 或 `GPT-5.6 So` 这类前缀陷阱）只定点改正文/标签，**不进黑名单固化**（否则全局替换误伤）；多源确证的专名/型号才固化。只读链路不变：判高 → `finalize_batch --apply` 自动落盘；中/低/待确认 → 《待确认总表》。

#### 人名规范化（2026-12-31 用户口径，F 段与语义审核通用）
能**准确、确证唯一对应某一个人**的名字，按下表规范化；不能确证唯一对应某人的不改（列待确认/needs_ruling）：
| 原文形态 | 处理 | 例 |
|---|---|---|
| 非全名（名/姓/简称） | 改为他的全名；英文名若有**广泛流传的中文译名**，全名后加括号写译名 | `David` → `David Yanagizawa-Drott`（无广泛流传译名，不加括号）；`Jakub Pachocki` → `Jakub Pachocki（雅库布·帕霍茨基）` |
| 互联网昵称 / 基于名字的昵称 | 保留昵称本身，后加括号：`昵称（全名-中文译名）`；无中文译名则 `昵称（全名）` | `Karpathy` → `Karpathy（Andrej Karpathy-安德烈·卡尔帕蒂）` |
- 判据：昵称是基于名字的变体/网名时，不覆盖昵称本身，只在括号里补全名；确证唯一才改；中文译名只认广泛流传的（不自行音译）。
- 与既有版本口径配合：模型名/简称沿用 Astra/Luna 等版本规则，不补版本号。

### 步骤 0：初始化批次
- **常规由 `precheck_all.py` 一次完成（init + 全部检查）**，见上方「预检合并」；需单独初始化/补跑时才用：
```powershell
cd <Skill目录>\audit
python -X utf8 audit_orchestrator.py init
```
产出 `data/batch_<批次号>_*.json`（标签/映射/正文），记下批次号。

> 阶段 A/B/C/X 单命令为**兼容/排查保留**；常规预检由 `precheck_all.py` 单进程跑完，语义审核读 `prep_review.py` 审核包写 1 份判决，不再分别手工写三份 pending。

### 阶段 A：方案 A 检查（正文对照 + 已知错写黑名单 + 版本不定简称警示）
```powershell
python -X utf8 audit_orchestrator.py check-a --batch <批次号>
```
- 产出 `reports/A_候选_<批次号>.md/.json`。
- **AI 逐条语义核查**：A1（正文对照）多为编辑距离巧合误报，需判断；A2（黑名单命中）多为历史规范项（如 HuggingFace/DeepMind），确认后再决定是否改。
- **A2 版本不定简称**：命中 `layers/ambiguous_refs.tsv`（当前含 Astra / Terra / GPT Image / Sol / Noble AI / 比亚迪玄机S3 等）时只输出警示，**默认用原版、没有默认新值**；原文未写版本就保持简称，不能把“当前最新版”当成唯一正确写法。该项写入 `needs_ruling`（`kind: ambiguous_version`）：未裁定不并入 changes、不补版本号/型号/变体。`update-dict` 仍跳过该表，不把简称固定成某版本。
  - **特例（2026-12-29 用户裁定）**：GPT 的 **Astra / Luna** 是「GPT x.y」模型内分出的档位名，前文已带 GPT 版本号即**完整版本名，不算版本未明** → 判「低 / 默认原版不改」，不补版本号、不列 needs_ruling；仅脱离 GPT 版本号裸写、无法判断所指时才按版本未明处理。
- **A3 官方/广泛流传名称（2026-12-19 二次迭代）**：公司名、产品名、模型名、人名、术语、事件名必须联网核查（官网 > 权威媒体 > 百科），按三种口径处理：
  1. **原文标签连写语义正确、仅写法差异**（如 `skillcreator` → `skill-creator`）：**优先直接采用官方/广泛流传名称**，写入 changes；若官方名原为英文、同时有官方/广泛流传中文名，则采用「中文（英文）」形式。
  2. **语义相近但无法确证同源**（如 `x power` 与官方 `AdsPower`/`Shifter`）：**不自动改**，写入 pending 的 `needs_ruling`（`kind: semantic_unconfirmed`），报告中把官方/广泛流传名称**加粗**，并在对话提醒里主动请你裁定。
  3. 查不到官方/广泛写法最多判「中/低置信度」，不能判「确认错误」。
- **分级写入 pending**：把每条候选按 高/中/低/待确认 分级，连同要改的项写成 `pending/<批次号>/A_pending.json`（含 `grading` + `changes`，另有可选 `needs_ruling` 记录需裁定项；定时任务写 pending、不写 approved）。
- **渲染分级报告（2026-12-29 起改为留档，可选）**：AI 核查并写好 A_pending.json 后，可运行 `render_grading_report.py <批次号>` 产出 `reports/A_分级报告_<批次号>.md` 供留档/排查（展示规则不变：高等级项不逐条展示，只展示 🟡中 / ⚪低 / ⏸待确认 三组 + 末尾改动明细 + 需你裁定区）。**不再作为确认门禁**，也无需在定时任务里必做或呈现给用户；确认与执行统一走 `finalize_batch.py` + 《待确认总表》。
  - 分组口径：高=历史确认规范/字典已收且有佐证（由 `finalize_batch.py` 自动落盘）；中=需用户拍板或子串归并说明；低=误报/标准术语/正文已规范/风格改写（不改）；待确认=版本不定简称（默认原版、主动请求裁定）。
- **当前待确认总表状态**：`finalize_batch.py` 跑完后已把待确认项汇总在 `reports/待确认总表.md`，可用 `list_unconfirmed_reports.py` 查看摘要（当前总表有无待确认 + 12-28 前遗留未确认批次）：
```powershell
python -X utf8 list_unconfirmed_reports.py
#   → 读取 audit/deferred_queue.json + reports/待确认总表.md 给出当前待确认状态；
#     不再输出旧版 A 分级报告未确认列表。
```
  台账机制见下方「确认台账」小节。
- **2026-12-30 阶段4 常规路径**：AI 读 `reports/审核包_<批次号>.md`（prep_review 生成）后只写 1 份判决 `reports/判决_<批次号>.json`（格式见上「审核包与紧凑判决」），由 `finalize_batch.py --batch <批次号> --decisions reports/判决_<批次号>.json --apply` 收尾（只自动落盘高置信项；中/低/待裁定进《待确认总表》）。兼容旧路径：手工写三份 pending（v1）后仍可用 `--from-pending`；不再使用 `apply_approved.py pending/<批次>/A_pending.json --apply` 作为常规确认路径。

### 四类改动覆盖核对（2026-12-19 用户要求，确定改动/字典迭代前必做）
**背景根因**：脚本的 B/C 预筛只遍历 `tags` 字典（`check-b`/`check-c` 都从 tags 取 token），
A1 以标签为锚点去正文找近形词，所以 A/B/C 候选天然偏向标签；历史 approved 统计是
tag 107 / body 6 / title 0 / filename 0。**不要以为 A/B/C 没给候选就等于四处都没错写**——
2026-12-24 起新增**阶段 X（check-x）**主动扫正文/标题/文件名三处，把人工补查变成脚本清单（见下方「阶段 X」）。

- **确定改动时四类都要查**（tag / body 正文 / title 标题 / filename 文件名）：
  - `tag`：A/B/C 标签候选 + 黑名单命中；
  - `body`：A2 / X1 命中若落在正文，须按实际位置写 `type: body`，不要一律记成 tag；再逐条语义核对；
  - `title`：X 主动扫描列出 + 逐条比对 frontmatter `title` 行里的专名/错写；
  - `filename`：X 主动扫描列出 + 逐条比对笔记路径/文件名里的错写（`collect_notes()` 已含 filename 字段）。
- `changes` 的 `type` 四选一，按**错写实际所在位置**填写（tag/body/title/filename），
  apply 脚本四类都有真实替换逻辑；不能因为候选来自标签就把正文命中也写成 tag。
- **核对结果要看得见**：`render_bc_report.py` 会统计 A+BC 合并后四类的真实改动数，
  生成「四类改动覆盖核对」表；某类为 0 必须确认是「逐类核对后确无错写」而非「根本没检查」。
- **字典迭代前门禁**：`update-dict` 对 tag/body/title/filename 四类 old 都写黑名单、对所有 type 的 new token 写白名单；
  执行前先看报告里这张表，四类都核对过才进阶段 D。

### 阶段 B：方案 B 语义审核（预筛 + 人工语义）
```powershell
python -X utf8 audit_orchestrator.py check-b --batch <批次号>
```
- 产出 `reports/B_候选_<批次号>.md/.json`（英文罕见 token、中文同音、领域低频新词）。
- **脚本候选只覆盖标签**：正文/标题/文件名的错写要靠上方「四类改动覆盖核对」逐类补查。
- **这一步必须由 AI 逐条做语义审核**（脚本只预筛）：按「标签 + 标题 + 正文原句 + 行业」判断四类错误
  （英文拼写错 / 中文字词短语错 / 译名不规范 / 专名张冠李戴）。
- 公司名、产品名、模型名、人名、术语、事件名**必须联网核查官方写法**（官网 > 权威媒体 > 百科）。
  查不到官方写法最多判「中/低置信度」，不能判「确认错误」。
  **沿用阶段 A3 三口径**：原文标签连写语义正确、仅写法差异 → 直接采用官方/广泛流传名（英文官方名且有官方/广泛中文名时用「中文（英文）」）；语义相近但无法确证同源 → 不改，写入 `needs_ruling`（`kind: semantic_unconfirmed`），BC 报告加粗官方名并主动请你裁定。
- 分级：高=原文+联网双确认；中=原文明显有误但写法待定；低=仅存疑。
- 审核结果写入 `pending/<批次>/BC_pending.json` 的 `reviewed` 数组（字段：#/tag/channel/level/verdict/note/paths）；需裁定项写入可选 `needs_ruling` 数组。
- **渲染分级报告（2026-12-29 起改为留档，可选）**：若确实需要排查/留档，可运行 `render_bc_report.py <批次号>` 产出 `reports/BC_分级报告_<批次号>.md`（B/C 分表 + 四类覆盖核对 + 需你裁定区）。**不再作为确认门禁**，定时任务不再必做或呈现给用户；审核结论以审核包/判决 JSON 为准，执行统一走 `finalize_batch.py` + 《待确认总表》。
- 把高/中置信度要改的项写进 `pending/<批次>/BC_pending.json` 的 `changes`（不写 approved/）。
- **不单独找用户确认 B**（2026-12-29 改版）：B 与 A/C/X 一起在定时任务中跑完写 pending；高置信项由 `finalize_batch.py --apply` 自动落盘，中/低项并入《待确认总表》等用户统一处理。

### 阶段 C：方案 C 字典对照 + 确认后改
```powershell
python -X utf8 audit_orchestrator.py check-c --batch <批次号>
```
- 产出 `reports/C_候选_<批次号>.md/.json`（三层字典对照：不在通用层/领域层的 token）。
- **用 C 对照 B 的结论**：字典已确认的正确专名（候选但 B 判正常）不要改；
  B 判错写且 C 也支持（在黑名单或近似词指向正确写法）的，优先确认。
- 把 C 对照结果写入 `pending/<批次>/BC_pending.json` 的 `c_review` 数组；最终要改的项补进 `changes`。
- **不单独出「原版/优化版」对照、不二次确认**（2026-12-29 改版）：C 与 A/B/X 一起在定时任务里跑完写 pending，高置信项由 `finalize_batch.py --apply` 自动落盘，中/低项并入《待确认总表》。

### 阶段 X：主动扫描正文/标题/文件名（2026-12-24 新增，用户要求）
> 背景：历史改错都从标签入手（标签驱动），正文/标题/文件名靠标签暴露后再人工补查。
> 现在同步已收敛稳定，且每轮增量笔记最多约 30 篇，量小，故新增一条**不依赖标签**的主动扫描通道，
> 逐篇扫正文 / 标题 / 文件名三处，直接把「已知错词」和「字典外可疑专名」列成清单供 AI 逐条判断。
```powershell
python -X utf8 audit_orchestrator.py check-x --batch <批次号>
```
- 产出 `reports/X_主动扫描_<批次号>.md/.json`，只列候选、不改动任何笔记。
- **X1 已知错词 / 版本不定简称**：黑名单精确命中（标注落在正文/标题/文件名哪一处）；命中 `ambiguous_refs.tsv` 的只警示、**默认原版、不默认替换**。
  - 已知误报：黑名单是子串匹配，已修正写法里若含旧词（如「谷歌（DeepMind）」里的 `DeepMind`），看上下文即可排除，不要重复改。
- **X2 字典外可疑专名**：三层字典外的英文 token，按「位置+词」聚合，附命中数、篇数、涉及笔记与上下文原句。
  绝大多数是正常专名/缩写/型号（如 crypto、PPT、CTO、B300、SOTA），只需挑出**真正的新错写/不规范译名**，
  公司与产品名同样联网核查官方写法（沿用 A3 三口径）。
- X2 判断出的改动与 A/B/C 合并，按错写实际位置写 `type: body/title/filename`，一起进 approved 清单后 apply；铁律同 A/B/C。
- **X 阶段分级（2026-12-27 用户要求，必做）**：X 报告里**所有疑似错误（X1+X2 逐条）按「确定性」分 🔴高 / 🟡中 / ⚪低 三档**，口径与 A/B/C 不同：
  - 🔴高＝原文+联网/字典双确证的确定错写（必改）；🟡中＝疑似错写或版本/写法待裁定（默认不改，必要时列 `needs_ruling`）；⚪低＝正确专名、标准术语、黑名单子串误报、版本未明默认原版（不改）。
  - 与 A 报告「隐藏高等级不逐条展示」相反，**X 分级报告高/中/低三档全部逐条列出**（用户要求「暂时目前要把高中低三种档次的都列出」），产出 `reports/X_分级报告_<批次>.md` 供留档与执行依据。
  - **X 审核结果还要写 `pending/<批次>/X_pending.json`**（2026-12-28 起，格式见下）。
  - 定时任务会执行 check-x 并完成 X 语义审核，写入 `X_pending.json` 后由 `finalize_batch.py --apply` 收尾：高置信项自动落盘，中/低项与需裁定项并入《待确认总表》。

#### X_pending.json 格式（2026-12-28 新增）
```json
{
  "batch": "<批次号>",
  "grading": [
    {"#": 1, "where": "body", "current": "gdpx", "suggest": "GDPX", "level": "高", "verdict": "改", "note": "正文原词，官方写作 GDPX"}
  ],
  "changes": [{"path": "AI观察/xxx.md", "type": "body", "old": "gdpx", "new": "GDPX"}],
  "needs_ruling": []
}
```
- `grading`：覆盖 X1/X2 候选逐条判定（`level` 高/中/低；`where` 为 body/title/filename）。
- `changes`：只写真正要改的项（`type` 填 body/title/filename，按错写实际位置）；低等级不改不进。
- `needs_ruling`：同 A/BC 的 needs_ruling 结构。

### 批次收尾：finalize_batch.py（2026-12-29 新增，唯一自动落盘入口）
```powershell
python -X utf8 finalize_batch.py --batch <批次号> --decisions reports/判决_<批次号>.json --apply      # 正式执行（2026-12-30 常规：紧凑判决）
python -X utf8 finalize_batch.py --batch <批次号> --decisions reports/判决_<批次号>.json --dry-run    # 仅预演
python -X utf8 finalize_batch.py --batch <批次号> --from-pending --apply                              # 兼容：已写三份 pending v1
python -X utf8 finalize_batch.py --batch <批次号> --from-pending --dry-run                            # 仅预演（默认不带 --apply 也是预演）
```
- 输入：`--decisions` 可给**紧凑判决**（含 `verdicts` 列表，按候选 id 裁决；由 `prep_review.expand_verdicts` 展开）或旧版阶段结构 `{"batch","A":{...},"BC":{...},"X":{...}}`；`--from-pending` 读取 `pending/<批次号>/A_pending.json`、`BC_pending.json`、`X_pending.json`。
- 只对 **可靠度=高** 的 changes 自动落盘：
  1. 磁盘实时复核（`live_change_state`）：分 `pending`（待改）/ `already`（旧词已消失或已是新写法，跳过不重复改）/ `missing`（旧词在新版已不在，转待确认）/ `conflict`（需人工判断，转待确认），并处理 `new` 包含 `old` 的嵌套替换不双重替换；
  2. 备份到 `<Vault路径>_<批次号>错写修正备份_<时间戳>\` → 按 path 分组写回（tag 用整标签串替换，title/body 用范围替换）→ 写后逐条复核 → filename 改名（目标已存在则失败）；
  3. 任一条校验/写入失败只把该条转入《待确认总表》，其余高置信项照常落盘；
  4. 写 approved 标准名 `audit/approved/A_approved.json`、`audit/approved/BC_approved.json`（X 并入 BC；旧文件先备份到 `approved/_bak_<时间戳>/`）；
  5. 字典链：`update-dict`（从 approved 收黑名单/白名单）→ `spellcheck/rebuild_dict.py --apply` → `sync_decision_tables.py --apply`；
  6. 台账 `audit/confirmation_ledger.json` 的 `auto_applied[<批次号>]` 记录本次自动落盘证据（不动 `confirmed`）；
  7. 本地 git commit（只提交 `audit/spellcheck/layers` 字典派生文件与 `audit/decision_ledger.json`，白名单 `.gitignore` 排除队列/归档/dryrun，不 push）；
  8. 回写 pending v2（标记已落盘项，deferred 项从 v1 转走不再重复并入）→ 合并进 `audit/deferred_queue.json`（同批幂等）→ 渲染 `reports/待确认总表.md` 和 `reports/自动落盘记录_<批次号>.md`。
- 输出摘要 JSON（`applied_total` / `deferred_*` / `queue_*` / `commit_ok` 等）与两份报告路径；定时任务只需报告这两份报告的位置与数量，**无需等用户确认**。
- `render_all_report.py <批次号>`（综合分级报告）与 `render_deferred_queue.py`（单独重渲染总表）保留为留档/排查工具，**不再是确认门禁**；`render_deferred_queue.py` 读 `audit/deferred_queue.json` 重写 `reports/待确认总表.md`（`--queue/--out` 可覆盖路径）。

### 待确认总表（`audit/deferred_queue.json` + `reports/待确认总表.md`）
- 队列跨批次累计，结构 `deferred-queue-v1`：`items`（按 `DQ-0001` 编号：中置信改动建议 / 需你裁定）、`low`（低置信备查：同词一表、表间按笔记数降序、笔记大行按同步时间、同笔记多处原句小行）、`batches`（批次来源与时间）。
- 总表读取要点：① 中置信/建议改的条目带 `change`（path/type/old/new）与理由；② 需你裁定项引用 `needs_ruling`（版本不定简称 / 语义近似官方名）并给官方名；③ 低置信区只备查、批量确认时默认全部清零不落盘。
- 低置信区不参与自动落盘、不进 approved、不进字典。

### 清零归档 + 确认补做：confirm_deferred.py（2026-12-29 新增）
```powershell
python -X utf8 confirm_deferred.py --all --apply                        # 全部确认（按建议落盘）
python -X utf8 confirm_deferred.py --except DQ-0002,DQ-0005 --apply    # 除列出编号外都确认
python -X utf8 confirm_deferred.py --decisions decisions.json --apply  # 逐条裁定
# 先不加 --apply 为预演（也支持显式 --dry-run），输出 summary JSON 供核对
```
- 三种口径统一规则：
  - `--all`：中置信「待确认改动建议」逐条磁盘复核（`live_change_state` 非 pending 归 `obsolete` 跳过）→ 落盘；需裁定项批量确认未给口径默认**不改**（不进提示表）；低置信全部清零（只归档不落盘）；
  - `--except DQ-...`：列出编号里的建议项不进落盘，改为写「用户裁定不改」提示（`decision_ledger.json` `persist=false`，按 old 语种自动 `lang=zh/en` 分流进中文 `homophone_puns.tsv` / 英文 `en_hints.tsv` 提示表，不进黑名单）；其余同 `--all`；
  - `--decisions decisions.json`：`{"decisions":[{"id":"DQ-0001","action":"apply|decline|keep","change":{...},"hint":true,"kind":"...","clue":"..."}]}`，`apply` 可用 `change` 覆盖原建议，`decline` + `hint=true` 写提示表，未列出的建议默认不改且不进提示表。
- `--apply` 执行链：统一备份 `<Vault路径>_待确认补做_<时间戳>\` → 写笔记并复核 → 写 `approved/Deferred_<时间戳>_approved.json`（可被 `*_approved.json` 扫到）→ 有提示或落盘则跑字典链 → 台账 `deferred_confirmations[<时间戳>]` → 本地 git commit（`deferred: 待确认补做 ...`，不 push）→ 队列归档到 `audit/deferred_archive/deferred_queue_<时间戳>.json` → **清零队列与总表**（中/低/待裁定不论改不改全部清空，下次增量重新起新表）。
- 空队列运行返回 `{"status":"empty"}`，不报错、不写文件。

### 阶段 D：迭代方案 C 字典（改完必做）
```powershell
python -X utf8 audit_orchestrator.py update-dict
cd spellcheck
python -X utf8 rebuild_dict.py --apply
```
- **2026-12-29 起由 `finalize_batch.py` / `confirm_deferred.py` 在落盘后自动按序执行整条字典链**（update-dict → rebuild_dict --apply → sync_decision_tables --apply），并把输出记入 `reports/自动落盘记录_<批次号>.md` 与台账；仅在需要单独重建或排查时手工跑上面两行。
- `update-dict` 从 `approved/*_approved.json` 自动把 tag/body/title/filename 四类 changes 的旧词写入黑名单
  `known_typos_manual.tsv`、新词 token 写入白名单 `domain_manual.txt`；命中 `ambiguous_refs.tsv` 的旧词会跳过黑名单写入，
  避免一次 approved 把版本简称永久固定成某个版本。
- `rebuild_dict.py --apply` 重建 layer2_vault/layer2_domain/layer3（不碰 layer1 大词表，等价重建）。
- 重建前可先不带 `--apply` 预演，确认计数无异常。

### 提示表：中文 homophone_puns.tsv / 英文 en_hints.tsv（软线索，2026-12-29 增英文表）
- 来源：`audit/decision_ledger.json` 里 `persist=false` 的裁定，由 `sync_decision_tables.py --apply` 自动同步（已包含在落盘后的字典链最后一步）：
  - `lang=zh`（缺省按 old 含中文判定）→ `spellcheck/layers/homophone_puns.tsv`（中文表：**子串匹配**；第 6 列可选 `exclude_prev` 指定命中前一字排除，避免把正确写法误高亮）；
  - `lang=en`（old 不含中文）→ `spellcheck/layers/en_hints.tsv`（英文表：**整词匹配**（前后非字母数字）+ 忽略大小写，如 `lexi` 不命中 `lexicon`）。
- 两表分别与黑名单互斥（已落盘的 old 自动从对应提示表移除；`old` 改了 `lang` 会自动跨表迁移）；同参数复跑幂等、文件字节不变。
- 收纳边界：**只收「确定写错、但确定不予全局固化」的项**（专名近似 / 语境相关 / 仅单篇定点 / 用户明确排除）；**正常术语、正常专名、误报不进提示表**；写法本身可能正确、仅特定语境才错写的 `kind` 标 **`语境陷阱`**（写法本身可能正确、仅特定语境才是错写）。
- 消费端：`audit/cn_batch_hint.py`（批次预检步骤 2）同时匹配中文表与英文表，四类位置 tag/body/title/filename 全扫；产出仍写 `reports/中文线索_<批次号>.md/.json`（文件名延续兼容，报告标题为「批次中英线索预检」；英文命中 `channel=步骤2-英文提示表`、`lang=en`）。
- 命中只作软线索、**绝不自动替换、绝不自动进 changes**：AI 结合上下文语义复核——确认错写 → 按实际位置写 type 进 pending（高置信由 `finalize_batch.py` 自动落盘）；确认不落盘 → 写 `decision_ledger.json`（`persist=false`，英文条目加 `"lang":"en"`），由 `sync_decision_tables.py --apply` 同步到对应提示表。`confirm_deferred.py` 的 `decline+hint` 按 old 自动写 `lang`。
- 校验：`verify_blacklist_tiers.py` 关键安全项（黑名单无版本简称、A2 警示不替换、笔记零改动、重建幂等）应 PASS；`副本一致` 类 FAIL 多为旧副本未同步，属已知预期。

### 确认台账（跨次定时任务可见性，2026-12-19 新增；2026-12-29 扩展）
每次定时任务执行在独立对话里，AI 看不到用户此前是否在别的对话确认过某份报告。用磁盘台账作为**唯一权威确认状态源**：

- 台账文件：`audit/confirmation_ledger.json`，结构 `{schema, updated_at, confirmed{...}, auto_applied{...}, deferred_confirmations{...}}`：
  - `confirmed[<批次号>]`：历史批次人工确认记录（`at`/`scope`/`evidence`），保持不动；
  - `auto_applied[<批次号>]`：`finalize_batch.py --apply` 自动落盘证据（`at`/`scope`/`changes`/`backup`/`approved`/`deferred`/`chain`/`evidence`）；
  - `deferred_confirmations[<时间戳>]`：`confirm_deferred.py --apply` 清零归档记录（`at`/`batches`/`mode`/`counts`/`applied`/`declined_hints`/`declined_plain`/`obsolete`/`low_cleared`/`backup`/`approved`/`chain`/`commit`/`archive`）。
- 补录原则：**按证据补录**——不只看 `A_pending.json` 的 `status` 文本，还要看备份目录、工作日志、approved 标准文件、台账三个键。历史上 status 未标但实际已执行的批次（如 `20261219_172145`）必须补录，否则会被误判为未确认、反复让用户确认。
- **排除混淆项**：已确认但报告里缺少确认标识的批次，以台账为准排除在待确认外。
- 查看当前待确认状态：
```powershell
python -X utf8 list_unconfirmed_reports.py [--json]
#   → 输出 deferred_queue 摘要（当前总表建议数/需裁定数/低置信词-篇-处、has_todo）
#      + 12-28 前遗留未确认批次（只扫批次号 < 20261228 的旧 pending，新流程不再产生该问题）。
```
- 用户确认后写台账：自动落盘由 `finalize_batch.py` 写 `auto_applied`，清零补做由 `confirm_deferred.py` 写 `deferred_confirmations`；不再手工改 `confirmed`（除非补录历史批次）。

**⚠️ approved 文件名陷阱（最大的坑）**：
- 常规路径已由 `finalize_batch.py` 写标准名 `approved/A_approved.json` / `approved/BC_approved.json`（X 并入 BC），`confirm_deferred.py` 写 `approved/Deferred_<时间戳>_approved.json`——两者都能被 `update-dict` 的 glob `approved/*_approved.json` 扫到。
- 字典迭代阶段 `update-dict` 硬编码扫 `approved/*_approved.json`（glob），**pending 里的改动它根本看不见**。手工干预时必须把 changes 写进标准文件名，否则会被漏扫。
- **坑**：带批次号后缀的 `A_approved_20261214_230712.json` 会被 glob `*_approved.json` 匹配不到，update-dict 报 `+0/+0`（假成功）。必须用无后缀标准名。
- 覆盖标准文件前先备份旧文件到 `approved/_bak_<时间戳>/`，再写入（finalize_batch 已自动做）。
- 别因 `+0` 就以为失败——先看 approved 文件是否被扫到（文件名是否标准），再看 layer3 计数是否变化；已收过的词跳过是正常的。

### approved JSON 格式
```json
{
  "batch": "<批次号>",
  "changes": [
    {"path": "AI观察/xxx.md", "type": "tag",      "old": "旧标签", "new": "新标签"},
    {"path": "AI观察/xxx.md", "type": "body",     "old": "旧词",   "new": "新词"},
    {"path": "AI观察/xxx.md", "type": "title",    "old": "旧词",   "new": "新词"},
    {"path": "AI观察/xxx.md", "type": "filename", "old": "旧词",   "new": "新词"}
  ]
}
```
- `type` 四选一：tag（tags 行整串改名）/ body（正文）/ title（frontmatter title）/ filename（文件名）。
- apply 脚本自动：备份到 `<Vault路径>_<批次>错写修正备份_<时间戳>\`（前缀标明改的是知识库文件夹）→ 预演 → 写入 → 校验（旧标签残留、YAML 可解析）。
- 同篇多个 tag 改名产生重复标签时，apply 会自动去重。

### 需裁定项（`needs_ruling`，2026-12-19 二次迭代）
`A_pending.json` / `BC_pending.json` 的可选字段；老批次没有该字段，渲染脚本自动跳过、报告不受影响。
```json
"needs_ruling": [
  {"#": 61, "rel": "AI观察/xxx.md", "current": "GPT Image", "official": "", "official_zh": "", "kind": "ambiguous_version", "note": "版本未明，默认原版，请给版本口径"},
  {"#": 12, "rel": "AI使用技巧/xxx.md", "current": "x power 浏览器", "official": "AdsPower", "official_zh": "", "kind": "semantic_unconfirmed", "note": "语义相近，无法确证同源"}
]
```
- 字段：`#` 候选编号、`rel` 笔记相对路径、`current` 原文写法；`kind`：`ambiguous_version`（版本简称，默认用原版）/ `semantic_unconfirmed`（语义近似官方名，默认不改）。
- `official` 填联网查到的官方/广泛流传名称；若有官方/广泛流传中文名填 `official_zh`，报告按 `**中文（英文）**` 加粗展示。
- **裁定请求不是执行许可**：你给出裁定后先更新报告/清单，再按确认门禁执行；未裁定前这些项一律不进 `changes`。

### 注意事项
- **确认门禁（2026-12-29 改版，最高优先级）**：定时任务自动落盘仅限高置信，用户在有空时统一处理《待确认总表》。
  - 定时任务连跑 `precheck_all.py` → `prep_review.py` → AI 读审核包写 1 份判决后，直接运行 `finalize_batch.py --batch <批次号> --decisions reports/判决_<批次号>.json --apply`（兼容旧路径 `--from-pending`）：
    只对**可靠度=高**的 changes 自动做 磁盘复核 → 备份 → 改笔记 → 写 approved 标准名 → 字典链 → 台账 `auto_applied` → 本地 commit（不 push），
    并出《自动落盘记录》与《待确认总表》；
  - **无人值守定时任务不得落盘中/低/待裁定项、不得自行裁定 `needs_ruling`、不得替用户执行 `confirm_deferred.py`**；中/低/待裁定一律进总表累计；
  - 用户有空时（可隔多批）说「处理待确认总表」：在场会话读 `reports/待确认总表.md`，按用户口径跑 `confirm_deferred.py --all|--except|--decisions --apply`，
    补做落盘/提示表/字典链/台账 `deferred_confirmations`/本地 commit → 归档 `audit/deferred_archive/deferred_queue_<时间戳>.json` 并清零队列与总表；
  - **每次确认处理后中/低/待裁定全部清零**；`reports/综合分级报告_*.md` 等仅作留档/排查，不再作为确认点；
  - 用户提出的修改意见 ≠ 执行许可：确认总表时若附带修改意见，须先改方案再执行。
  - 历史：2026-12-09 曾因图快把 A/B/C 合并成一次确认后直接改完被复盘；12-19 起确认点收敛为一个（当时是 A 报告）；
    12-28 起定时任务先把 A/B/C/X 全跑完再出综合报告等用户确认一次；12-29 起改为「高置信自动落盘 + 待确认总表按需处理 + 每次处理完清零」。
- **正文替换范围**：只对 approved 里列出的 `path` 笔记做替换，不全局替换，避免误伤。
- **大小写敏感**：英文专名（如 NOVAI→NovelAI）按整串精确匹配，避免误伤正确写法。
- **规范改名 vs 错别字**：`AI→人工智能（AI）` 这类是规范改名，不进黑名单；只把真正的错写旧词加入黑名单。
- **黑名单分级（2026-12-11，2026-12-19 纳入改版流程）**：确定性错写放 `known_typos_manual.tsv`（重建后进入 layer3）；版本不定简称放 `ambiguous_refs.tsv`，A2 只警示、**默认用原版**、不默认替换，重建 layer3 时会剔除。用户提供原文版本证据后，经确认再决定是改当篇还是升级为确定映射。
  - **连跑铁律**：自动落盘/补做连跑字典链时，**待确认组（命中 `ambiguous_refs.tsv`：ASTRA / Terra / GPT Image / Luna / Sol / Noble AI / 比亚迪玄机S3 等）绝不并入改动**——原文即使写明版本也只写 pending、**默认原版**、不补版本号/型号/变体，等用户单独给口径；同时在总表「需你裁定」里**主动提出需要裁定**。`update-dict` 遇到台账里的版本简称会跳过黑名单写入，不会把简称固定成某版本。
- **官方/广泛名采用边界（2026-12-19 二次迭代）**：只有「联网确认 + 原文标签连写语义正确 + 仅写法差异」三类同时成立才直接采用官方/广泛名；语义相近但无法确证同源的一律不改、只加粗官方名请求裁定。「中文（英文）」形式只在确实存在官方/广泛中文名时使用，不自行翻译。
- **人名规范化（2026-12-31）**：非全名人名确证唯一对应某人 → 改全名，英文名有广泛流传中文译名则 `全名（中文译名）`；互联网昵称/基于名字的昵称 → `昵称（全名-中文译名）`（无译名 `昵称（全名）`），不覆盖昵称本身。详见上方「事实锚点联网核验（F 段）」。
- **字典主副本**：自包含后以 `audit\spellcheck\layers\` 为准；项目里 `.workbuddy\spellcheck\` 保留为历史版本。

## 本地标签规则：AI链接笔记 / 非AI链接笔记（2026-12-28 新增，用户要求）

- 云端 Get笔记 对「转链接让 AI 总结」的笔记常自带 `AI链接笔记` 标签；**本地不保留该标签**。
- 同步脚本的标签写入统一走 `apply_link_note_tag_rule()`（`sync_incremental.py`）：
  - 带 `AI链接笔记` 的笔记 → 写入本地时删掉它；
  - 本次同步涉及、且原本**没有** `AI链接笔记` 的笔记 → 本地额外加 `非AI链接笔记`（只写本地 frontmatter，不回写云端）；
  - 覆盖路径：新笔记保存（`format_note_md`）、内容更新、云端标签同步（`sync_tag_updates`）、子笔记同步（`sync_child_note`）。
- 存量清理：`scripts/cleanup_ai_link_tag.py`（默认预演；`--apply` 先备份到 `知识库文件夹_AI链接笔记清理备份_<时间戳>` 再写）。
  2026-12-28 已执行过一次（清掉 2565 篇存量的 `AI链接笔记`）。
- `非AI链接笔记` 是用户规定的本地标签、不是错写：A/B/C/X 候选里出现时按正常标签处理（判低/不改）。

## 维护操作（按需）

```powershell
# 补充 topics + 移动文件到正确知识库文件夹
python -X utf8 <Skill目录>\scripts\organize_by_topic.py

# 去重（先 --dry-run 查看）
python -X utf8 <Skill目录>\scripts\deduplicate_notes.py [--dry-run]

# 清理标签里的 AI链接笔记（先预演，--apply 才备份并写入）
python -X utf8 <Skill目录>\scripts\cleanup_ai_link_tag.py [--apply]

# 独立重建映射（排查用）
python -X utf8 <Skill目录>\scripts\build_topic_mapping.py --output <工作目录> [--skip-orphans]

# 黑名单分级机制严格校验（改字典/A2/update-dict 后运行，零副作用）
python -X utf8 <Skill目录>\audit\verify_blacklist_tiers.py
```

## 配置

| 项 | 值 |
|----|-----|
| Vault | `<Vault路径>` |
| sync_state | `<Vault路径>\.getnote_sync\sync_state.json` |
| topic_mapping | `<工作目录>\topic_mapping.json` |
| API认证 | `~/.getnote/config.json`（api_key + client_id） |
| CLI | `<Get笔记CLI路径>` |

## 故障排查

- **DNS失败** (`no such host`): 网络波动，重试
- **429限流**: 脚本内置退避，如仍遇限流等待后重试
- **空笔记**: 云端空标题/空内容笔记自动跳过
- **同步状态损坏**: 删 `sync_state.json` 后 `--full` 重建
- **沙箱pyc阻止**: 不影响结果，忽略
- **apply 后校验报"旧标签残留"先辨真伪**：`apply_approved.py` 的残留校验用跨行正则 `^tags:\[.*?old.*?\]`（带 `re.S`），会把正文里的同名字串误判为标签残留。判别方法：**直接读该笔记的 tags 行做精确匹配**，不要信校验提示。若 tags 行已改对、残留只在正文，属遗留项；本次 change 是什么 type 就只动什么范围（tag 类不动正文），按门禁不扩大范围。
- **标签同步来源判定（2026-12-20 改版，已根治老笔记复引入）**：`sync_tag_updates()` 只对云端有正文修改（`created_at != updated_at`）的笔记同步云端标签；云端未修改的老笔记**保留本地标签**，不再把本地已修正的旧词覆盖回来。新笔记在保存时已写入云端 tags，天然符合。
  - 取舍（用户已知悉）：Get笔记的 AI 标签异步补充但 `updated_at` 不变，这类"云端没改但 AI 补了标签"的老笔记，新版不会同步到新标签。
  - 历史现象：改动前每轮 A 候选与历史批次高度重合（如 `20261219_230629` 31 条 old 全部命中历史 approved），都是云端旧标签回写导致；改版后这类复引入应显著减少，若仍出现先查该笔记云端是否 `created_at != updated_at`。
- **verify "副本一致" FAIL 多为预期内**：`verify_blacklist_tiers.py` 比对主技能目录与两处 `getnote-1-extracted` 旧副本的哈希，改过主副本、旧副本没同步就会报 FAIL。关键安全项（版本简称未入黑名单、A2 警示不替换、知识库未改动）全 PASS 即可，不必为这三个 FAIL 强行同步旧副本。
- **finalize 摘要 `skipped_already` / `deferred` 属正常幂等结果**（已落盘/已转总表的不重复计数）；MCP stub 不覆盖正文/标签见「MCP 旁路」；云端「AI链接笔记」不写本地见「本地标签规则」。
- **字典迭代后清理校验产物**：`verify_blacklist_tiers.py` 会生成 `reports/A_候选_verify.md/.json`，收尾时删除，避免与正式批次报告混淆。

详细API/CLI技术文档: `references/api_and_cli.md`
