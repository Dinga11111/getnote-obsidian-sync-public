# getnote-obsidian-sync

Get笔记 → Obsidian 增量同步技能（WorkBuddy / QClaw Skill）。

把 Get笔记云端的笔记增量同步到本地 Obsidian Vault，按知识库分类整理，并对本次同步写入的笔记做错写检查（A→B→C）、字典迭代。

## 目录结构

```
SKILL.md                     技能主文档：流程、铁律、确认门禁
scripts/                     同步主脚本与辅助脚本
  sync_incremental.py        增量同步（新笔记/内容更新/标签同步/归位/子笔记）
  check_missing.py           完整度验证
  build_topic_mapping.py     知识库映射重建
  organize_by_topic.py       按主题归档
  deduplicate_notes.py       去重
  verify_sync.py             同步验证
audit/                       错写检查工具链
  audit_orchestrator.py      A/B/C 检查编排 + update-dict
  apply_approved.py          改动执行（备份→预演→写入→校验）
  render_grading_report.py   A 分级报告
  render_bc_report.py        B/C 单篇分级报告
  list_unconfirmed_reports.py 未确认报告扫描
  verify_blacklist_tiers.py  字典分级校验
  spellcheck/                三层字典与拼写检查工具
references/api_and_cli.md    Get笔记 API / CLI 技术文档
```

## 使用前配置

1. **认证**：本技能不内置任何密钥。把你的 Get笔记 API Key 和 Client ID 写到
   `~/.getnote/config.json`（字段名 `api_key`、`client_id`）。该文件不要提交到仓库。
2. **路径**：真实路径不写入本公开仓库，统一放在本机 `~/.getnote/config.json` 的 `paths` 段（与密钥同文件，不提交）：
   ```json
   {
     "api_key": "...",
     "client_id": "...",
     "paths": {
       "user_home": "C:\\Users\\你的名字",
       "vault": "你的 Obsidian Vault 路径",
       "skill_dir": "本技能安装路径",
       "workspace": "topic_mapping.json 等状态文件所在目录",
       "getnote_bin": "本地 getnote.exe 路径",
       "python": "带 PyYAML 的 Python 可执行文件"
     }
   }
   ```
   脚本通过 `scripts/local_config.py` 读取上述配置；文档命令里的 `<...>` 为占位符，运行时按本机路径替换。
   `audit/spellcheck/config.json` 保持占位符模板，由 `local_config.skill_json()` 在运行时填入真实路径。
3. **Python 依赖**：`PyYAML`（`pip install pyyaml`）。

## 用法

日常同步与完整检查流程见 `SKILL.md`。最简入口：

```powershell
python -X utf8 <Skill目录>\scripts\sync_incremental.py
python -X utf8 <Skill目录>\scripts\check_missing.py
```
（`<Skill目录>` = 本机 `paths.skill_dir`，`<工作目录>` / `<Vault路径>` 同理对应 `paths.workspace` / `paths.vault`。）

错写检查（A→B→C）在 `SKILL.md` 的「增量笔记错写检查流程」章节，含确认门禁、分级报告、字典迭代步骤。

## 标签同步策略

2026-12-20 改版：只有云端有正文修改（`created_at != updated_at`）的笔记才同步云端标签，
其余老笔记保留本地标签，避免本地修正的标签被云端旧词反复覆盖。
新笔记在保存时已写入云端标签。

取舍：Get笔记的 AI 标签异步补充但 `updated_at` 不变，这类老笔记不会同步到新标签。

## 数据与隐私（公开仓库不包含个人词典）

公开仓库只包含代码、流程文档与空白模板，**不含任何个人笔记内容、个人词典、黑名单/白名单、提示表或裁定台账数据**：

- `audit/spellcheck/layers/` 只保留空白种子模板（`known_typos_manual.tsv`、`domain_manual.txt`、`ambiguous_refs.tsv`、`homophone_puns.tsv`、`en_hints.tsv`）；由个人语料生成的 `layer1_general*.txt`、`layer2_*.txt`、`layer3_known_typos.tsv`、`build_meta.json` 已加入 `.gitignore`。
- `audit/decision_ledger.json` 为空白台账模板（`decisions: []`）。
- 运行前请先按自己的语料初始化：`python -X utf8 audit/spellcheck/build_dictionary.py`，再 `python -X utf8 audit/spellcheck/rebuild_dict.py --apply` 生成 layer2/layer3（需要 `pyspellchecker`、`jieba` 等依赖）。
- 仓库已忽略运行时数据（`audit/data|pending|reports|approved|dryrun`、`confirmation_ledger.json`、`deferred_queue.json` 等）；请勿把自己含个人内容的词典/台账提交到公开仓库。

## 许可

仅供个人学习与备份使用。Get笔记 API 属其服务方，使用前请自行确认服务条款。
