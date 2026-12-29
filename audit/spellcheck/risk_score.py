"""方案三第3步：拼写候选的风险打分（只排序，不改变候选集合）。

打分口径（分数越高越可疑，越该先看）：
  1. 正文反向证据（最高权重）：正文里建议词出现 >=2 且明显多于 token 自身，
     说明作者正文写的是建议词，标签才可能是错写。
  2. 库内稀缺度：token 在库内命中笔记数越少，越可能是偶发错拼/生造词。
  3. 全大写缩写信号（降分）：token 在标签原文中全大写且较短，多为合法缩写
     （CEO/CNC/GLP 等），降低风险分。

本模块不删除任何候选，只给出分数供排序；不改变任何候选内容。
"""
import collections
import re

TOKEN_RE = re.compile(r'[A-Za-z][A-Za-z0-9]*')


def build_token_freq(counts):
    """token -> 命中笔记数（按标签去重前的累计，用于稀缺度参考）。"""
    freq = collections.Counter()
    for tag, n in counts.items():
        for t in TOKEN_RE.findall(tag):
            freq[t.lower()] += n
    return freq


def score_candidate(tag, token, suggest, paths, note_text, token_freq):
    """返回 (总分, 明细dict)。"""
    # 1) 正文反向证据
    body = ' '.join(note_text.get(p, {}).get('body', '') for p in paths[:3])
    toks = collections.Counter(x.lower() for x in TOKEN_RE.findall(body))
    self_n = toks[token]
    sug_n = toks[suggest]
    body_evidence = 0
    if sug_n >= 2 and sug_n > self_n:
        body_evidence = 50 + min(sug_n, 20)

    # 2) 库内稀缺度：1篇=10分，逐次递减，>=6篇=0
    f = token_freq.get(token, 0)
    scarcity = max(0, 10 - f)

    # 3) 全大写缩写信号：在标签原文里找到原大写形式则降分
    abbrev_penalty = 0
    for raw in TOKEN_RE.findall(tag):
        if raw.lower() == token and raw.isupper() and len(raw) <= 6:
            abbrev_penalty = 8
            break

    total = body_evidence + scarcity - abbrev_penalty
    return total, {
        'body': body_evidence, 'scarcity': scarcity,
        'abbrev': abbrev_penalty, 'self_n': self_n, 'sug_n': sug_n,
    }
