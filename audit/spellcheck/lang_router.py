"""方案三第1步：标签语言路由。

第一层通用词表已按语言拆成两份：
  layers/layer1_general.txt      英文（pyspellchecker）
  layers/layer1_general_zh.txt   中文（jieba）

路由规则（与现有扫描行为等价，不改变任何候选结果）：
  en    含英文 token、无中文   -> 英文 token 检查
  zh    含中文、无英文 token   -> 中文通道（拼音/形近）
  mixed 两者都有               -> 两边都走
  other 纯数字/符号            -> 跳过
"""
import re

TOKEN_RE = re.compile(r'[A-Za-z][A-Za-z0-9]*')
CN_RE = re.compile(r'[\u4e00-\u9fff]')


def lang_of(tag):
    has_en = bool(TOKEN_RE.search(tag or ''))
    has_zh = bool(CN_RE.search(tag or ''))
    if has_en and has_zh:
        return 'mixed'
    if has_en:
        return 'en'
    if has_zh:
        return 'zh'
    return 'other'
