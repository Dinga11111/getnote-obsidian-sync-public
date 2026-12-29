# layers 目录说明（公开仓库不含任何个人词典数据）

本目录在公开仓库中只保留可手工维护的空白模板；以下由你自己的语料生成或维护的文件已加入 `.gitignore`，不会随仓库分发：

- `layer1_general.txt` / `layer1_general_zh.txt`：第一层通用词表（英文 pyspellchecker / 中文 jieba），由 `build_dictionary.py` 生成
- `layer2_common.txt` / `layer2_vault.txt` / `layer2_domain.txt`：第二层领域白名单（通用专名 / 本库高频），由 `build_dictionary.py` / `rebuild_dict.py` 生成
- `layer3_known_typos.tsv`：第三层已知错写黑名单，由 `rebuild_dict.py` 合并 `known_typos_manual.tsv` 后生成
- `build_meta.json`：重建计数与时间戳

手工维护种子（空白模板）：

- `known_typos_manual.tsv`：手工错写 → 正确写法
- `domain_manual.txt`：手工领域白名单 token
- `ambiguous_refs.tsv`：版本不定简称（只警示、不替换）
- `homophone_puns.tsv` / `en_hints.tsv`：中英文提示表（由 `decision_ledger.json` 的 persist=false 项自动同步）

请勿把含真实笔记/个人语料的这些文件提交到公开仓库。
