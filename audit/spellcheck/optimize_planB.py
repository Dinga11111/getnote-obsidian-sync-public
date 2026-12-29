"""方案C优化：对方案B修改方案的每个「改后标签」做三层字典体检。
只读分析，不改字典、不改笔记。输出哪些改后词会被拼写检查器误报、需要补什么。

用法：python optimize_planB.py
输出：reports/PLANB_OPTIMIZE.md
"""
import difflib
import json
import pathlib
import re
import sys

BASE = pathlib.Path(__file__).parent
sys.path.insert(0, str(BASE.parent.parent / 'scripts'))
import local_config as lc  # noqa: E402

LAYERS = BASE / 'layers'
CFG = lc.skill_json()
VAULT = pathlib.Path(CFG['vault'])
TOKEN_RE = re.compile(r'[A-Za-z][A-Za-z0-9]*')

# 方案B改后标签（来自用户确认的修改方案原版）
NEW_TAGS = [
    'MakeGirlsMoe', 'Waifu Labs', 'NovelAI', 'AI绘图简史',
    'Claude Fable 5', '多智能体（Multi-Agent）', 'TapNow平台',
    'Lib TV教程', 'Sand AI（三呆科技）',
]
# 对应旧标签（检查是否已在 layer3 黑名单）
OLD_TAGS = [
    'Make Girls Move', 'WifLaps', 'NOVAI', 'AI绘画简史',
    'Fable Five', '多智能体（MOTA）', 'tapnow平台',
    'Live TV教程', 'Sand AI / 三代科技', 'Sand AI（三代科技）',
]

layer1 = set((LAYERS / 'layer1_general.txt').read_text(encoding='utf-8').split())
layer1_zh = set((LAYERS / 'layer1_general_zh.txt').read_text(encoding='utf-8').split())
layer2_common = set((LAYERS / 'layer2_common.txt').read_text(encoding='utf-8').split())
layer2_vault = set((LAYERS / 'layer2_vault.txt').read_text(encoding='utf-8').split())
layer2 = layer2_common | layer2_vault
manual_wl = {l.strip() for l in (LAYERS / 'domain_manual.txt').read_text(encoding='utf-8').splitlines()
             if l.strip() and not l.startswith('#')}
blacklist = {}
for line in (LAYERS / 'layer3_known_typos.tsv').read_text(encoding='utf-8').splitlines():
    if not line or line.startswith('#') or '\t' not in line:
        continue
    k, v = line.split('\t', 1)
    blacklist.setdefault(k, []).append(v)

min_len = CFG.get('min_token_len', 3)
ignore = set(CFG.get('ignore_tokens', []))

lines = []
lines.append('# 方案 C 优化分析：方案 B 修改方案\n')
lines.append('> 只读分析，未改字典、未改笔记。用于生成「优化版」修改方案。\n')
lines.append('## 一、改后标签的三层字典体检\n')
lines.append('| 改后标签 | 英文 token | 在通用层 | 在领域层 | 拼写检查判定 | 建议 |')
lines.append('|---|---|---|---|---|---|')

need_add_wl = set()
for tag in NEW_TAGS:
    toks = [t.lower() for t in TOKEN_RE.findall(tag) if len(t) >= min_len and t.lower() not in ignore]
    cells = []
    for t in toks:
        in_l1 = t in layer1
        in_l2 = t in layer2
        if in_l1 or in_l2 or t in manual_wl:
            judge = '通过'
            cells.append(f'{t}(通用/领域通过)')
        else:
            close = difflib.get_close_matches(t, layer1, n=1, cutoff=0.8)
            corr = close[0] if close else '?'
            judge = f'可能被判错(近似{corr})'
            cells.append(f'{t}({judge})')
            need_add_wl.add(t)
    if not toks:
        cells = ['(纯中文/无英文token)']
        judge = '跳过（语言路由 zh）'
    else:
        judge = '全部通过' if not any('判错' in c for c in cells) else '需补白名单'
    lines.append(f'| `{tag}` | {"、".join(toks) or "—"} | {"是" if all(t in layer1 for t in toks) else "部分" if toks else "—"} | '
                 f'{"是" if all(t in layer2 for t in toks) else "部分" if toks else "—"} | {judge} | '
                 f'{"补 domain_manual.txt" if need_add_wl.intersection(toks) else "无需"} |')

lines.append('\n## 二、旧标签黑名单状态\n')
lines.append('| 旧标签 | 是否已在 layer3 | 当前映射 | 建议 |')
lines.append('|---|---|---|---|')
for old in OLD_TAGS:
    if old in blacklist:
        lines.append(f'| `{old}` | 已在 | {" / ".join(blacklist[old])} | 无需重复添加 |')
    else:
        lines.append(f'| `{old}` | 未在 | — | 建议加入 layer3 黑名单 |')

# 还没进黑名单的旧词
missing_bl = [o for o in OLD_TAGS if o not in blacklist]
lines.append('\n## 三、需补入 domain_manual.txt 的 token\n')
if need_add_wl:
    for t in sorted(need_add_wl):
        lines.append(f'- `{t}`')
else:
    lines.append('- 无')

lines.append('\n## 四、需补入 layer3 黑名单的旧词\n')
if missing_bl:
    for o in missing_bl:
        lines.append(f'- `{o}`')
else:
    lines.append('- 无')

lines.append('\n## 五、优化结论\n')
lines.append(f'- 改后标签共 {len(NEW_TAGS)} 个，其中 {sum(1 for t in NEW_TAGS if TOKEN_RE.search(t))} 个含英文 token。')
lines.append(f'- 需补白名单 token：{len(need_add_wl)} 个。')
lines.append(f'- 需补黑名单旧词：{len(missing_bl)} 个。')
lines.append('- 这些补充只影响方案 C 词典，**不改变方案 B 的任何改动项与次数**；目的是让改名后下次扫描不再误报旧词。')

out = '\n'.join(lines)
(BASE / 'reports').mkdir(exist_ok=True)
(BASE / 'reports' / 'PLANB_OPTIMIZE.md').write_text(out, encoding='utf-8')
print(out)
print('\n=== 摘要 ===')
print('需补白名单:', sorted(need_add_wl))
print('需补黑名单:', missing_bl)
