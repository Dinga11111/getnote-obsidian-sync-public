"""方案C：构建三层拼写词典（初始版本，可持续迭代）。

三层：
  layer1_general.txt / layer1_general_zh.txt   第一层通用词（英文 pyspellchecker / 中文 jieba）
  layer2_common.txt / layer2_vault.txt         第二层领域白名单（通用专名 / 本库高频）
  layer2_domain.txt                            第二层合并视图（common ∪ vault，向后兼容）
  layer3_known_typos.tsv                       第三层已知错写黑名单（旧词 -> 新词）

迭代方式：
  - 自动层可随时重建：python -X utf8 build_dictionary.py
  - 手工白名单写 layers/domain_manual.txt（每行一个 token），不会被覆盖
  - 手工错写写 layers/known_typos_manual.tsv（旧词\\t新词），不会被覆盖
"""
import ast
import collections
import datetime
import json
import pathlib
import re
import sys

from spellchecker import SpellChecker

HERE = pathlib.Path(__file__).parent
sys.path.insert(0, str(HERE.parent.parent / 'scripts'))
import local_config as lc  # noqa: E402

CFG = lc.skill_json()
BASE = pathlib.Path(CFG['spellcheck_dir'])
AUDIT = pathlib.Path(CFG['tag_audit_dir'])
WORKSPACE = BASE.parent.parent
LAYERS = BASE / 'layers'
LAYERS.mkdir(parents=True, exist_ok=True)

TOKEN_RE = re.compile(r'[A-Za-z][A-Za-z0-9]*')
CN_RE = re.compile(r'[\u4e00-\u9fff]')


def write_lines(path, items):
    path.write_text('\n'.join(sorted(set(items))) + '\n', encoding='utf-8')


def load_general():
    p = LAYERS / 'layer1_general.txt'
    if p.exists():
        return {line.strip() for line in p.read_text(encoding='utf-8').splitlines() if line.strip()}
    sc = SpellChecker(language=CFG.get('language', 'en'))
    return set(sc.word_frequency.dictionary.keys())


def tokens(text):
    return [m.group(0).lower() for m in TOKEN_RE.finditer(text or '')]


# ---------- Layer 1: 通用英文 + 通用中文 ----------
def build_layer1():
    """英文通用词（pyspellchecker）+ 中文通用词（jieba），分别存文件。

    英文文件 layer1_general.txt 文件名与格式保持不变，保证向后兼容。
    中文文件 layer1_general_zh.txt 供中文通道过滤合法通用词。
    方案三第1步起 scan_tags.py 按语言路由：en/zh 两份词表分别加载。
    """
    sc = SpellChecker(language=CFG.get('language', 'en'))
    words = set(sc.word_frequency.dictionary.keys())
    min_len = CFG.get('min_token_len', 3)
    words = {w for w in words if len(w) >= min_len and w.isalpha()}
    write_lines(LAYERS / 'layer1_general.txt', words)

    zh = build_layer1_zh()
    return len(words), zh


def build_layer1_zh():
    """用 jieba 词频表构建中文通用词表：纯中文、2-8字、词频>=3。"""
    import jieba
    jieba.initialize()
    zh_min_freq = CFG.get('zh_min_freq', 3)
    zh_min_len = CFG.get('zh_min_len', 2)
    zh_max_len = CFG.get('zh_max_len', 8)
    pure_cn = re.compile(r'^[\u4e00-\u9fff]+$')
    words = {w for w, f in jieba.dt.FREQ.items()
             if pure_cn.match(w)
             and zh_min_len <= len(w) <= zh_max_len and f >= zh_min_freq}
    write_lines(LAYERS / 'layer1_general_zh.txt', words)
    return len(words)


# ---------- 改名对提取 ----------
def pairs_from_markdown(path):
    """从 md 表格中提取 (旧, 新) 对，按常见列名自动识别方向。"""
    out = []
    if not path.exists():
        return out
    header = None
    for line in path.read_text(encoding='utf-8').splitlines():
        if not line.startswith('|'):
            header = None
            continue
        cells = [c.strip().strip('`').strip() for c in line.strip('|').split('|')]
        if all(set(c) <= set('-: ') for c in cells):
            continue
        if header is None:
            header = cells
            continue
        if len(cells) != len(header):
            continue
        row = dict(zip(header, cells))
        old = row.get('现标签') or row.get('疑似错别字标签') or row.get('改前标签') or row.get('原标签') or row.get('改前')
        new = row.get('改后标签') or row.get('疑似正确标签') or row.get('正确标签') or row.get('改后')
        if not old or not new:
            continue
        if old in ('原标签', '现标签') or new in ('改后标签', '正确标签'):
            continue
        for a in re.split(r'\s*/\s*', old):
            for b in re.split(r'\s*\+\s*', new):
                a, b = a.strip(), b.strip()
                if a and b and a != b:
                    out.append((a, b))
    return out


def pairs_from_python(path, names):
    out = []
    if not path.exists():
        return out
    try:
        tree = ast.parse(path.read_text(encoding='utf-8'))
    except Exception:
        return out
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        for tgt in node.targets:
            if isinstance(tgt, ast.Name) and tgt.id in names:
                try:
                    val = ast.literal_eval(node.value)
                except Exception:
                    continue
                if isinstance(val, dict):
                    for k, v in val.items():
                        vals = v if isinstance(v, list) else [v]
                        for b in vals:
                            out.append((k, b))
    return out


def collect_rename_pairs():
    pairs = []
    md_files = [
        WORKSPACE / '标签错别词第二轮复检改名方案_2026-11-29.md',
        WORKSPACE / '疑似错别字标签对照_2026-11-27.md',
        WORKSPACE / '标签改名方案_全量_2026-11-27.md',
        WORKSPACE / '标签_完全相同_低频标签改名方案_2026-11-27.md',
    ]
    for f in md_files:
        pairs += pairs_from_markdown(f)
    pairs += pairs_from_python(AUDIT / 'apply_typo_fix_v4.py', {'TAG_MAP', 'SPLIT_TAG', 'ADD_TAG'})
    pairs += pairs_from_python(AUDIT / 'rename_cloud.py', {'MAPPING'})
    # apply_pending_v5.py 的改名未用字典字面量，直接补录
    pairs += [('Workbody', 'Workbuddy'), ('英伟达CS发布会', '英伟达CES发布会'), ('AGENT', 'AI Agent')]
    return pairs


# ---------- Layer 2: 领域白名单（通用 + 本库） ----------
def build_layer2(rename_pairs):
    """拆成两层，合并后与原 layer2_domain.txt 完全一致（行为等价）。

    通用层 common：改名目标专名 token（已联网确认）+ 手工白名单。
    本库层 vault ：库内高频标签 token（笔记数>=domain_min_count）。
    两层允许重叠，合并去重；layer2_domain.txt 保留为合并视图，向后兼容。
    """
    counts = json.load(open(AUDIT / 'tags_v5.json', encoding='utf-8'))
    min_n = CFG.get('domain_min_count', 2)
    ignore = {w.lower() for w in CFG.get('ignore_tokens', [])}

    # 本库层
    vault = set()
    for tag, n in counts.items():
        if n >= min_n:
            for t in tokens(tag):
                if t not in ignore:
                    vault.add(t)

    # 通用层
    common = set()
    for _, new in rename_pairs:
        for t in tokens(new):
            if t not in ignore:
                common.add(t)
    manual_path = LAYERS / 'domain_manual.txt'
    if not manual_path.exists():
        manual_path.write_text('# 手工领域白名单：每行一个英文 token，不会被自动重建覆盖\n', encoding='utf-8')
    for line in manual_path.read_text(encoding='utf-8').splitlines():
        line = line.strip()
        if line and not line.startswith('#'):
            common.add(line.lower())

    write_lines(LAYERS / 'layer2_common.txt', common)
    write_lines(LAYERS / 'layer2_vault.txt', vault)
    domain = common | vault
    write_lines(LAYERS / 'layer2_domain.txt', domain)
    return len(common), len(vault), len(domain)


# ---------- Layer 3: 已知错写黑名单 ----------
def build_layer3(rename_pairs, general):
    ignore = {w.lower() for w in CFG.get('ignore_tokens', [])}
    known = {}
    # 规范改名白名单：这些是同义/格式规范，不是错别字，不进黑名单
    normative = {'AI', 'AGI', 'AIGC', 'AIPC', 'Prompt 工程', 'Token 成本',
                 'AI 产品设计', 'AI产品设计', 'AI 代码生成', 'AI代码生成',
                 'AI 工作流', 'AI工作流', 'AI 编码代理', 'AI编码代理',
                 'AI 辅助开发', 'AI辅助开发', 'AI生成内容', 'AI智能体',
                 'AGI通用人工智能', 'AIGC 创业', 'AIGC创业',
                 '谷歌（DeepMind）', 'Google DeepMind', '谷歌DeepMind', 'GoogleDeepMind'}
    for old, new in rename_pairs:
        # 只记录含英文的错误写法；中文错写由方案 B 负责
        ot = tokens(old)
        nt = tokens(new)
        if not ot:
            continue
        # 旧词整体：排除纯规范改名
        if old in normative:
            continue
        known.setdefault(old, set()).add(new)
        # TOKEN 级只拉黑「不在通用词表」的错拼 token；
        # google/deepmind/brain/bench 等真实词不拉黑，避免误报
        for t in ot:
            if t in ignore or t in general:
                continue
            for n in nt:
                if n and n != t:
                    known.setdefault('TOKEN:' + t, set()).add(n)
    manual_path = LAYERS / 'known_typos_manual.tsv'
    if not manual_path.exists():
        manual_path.write_text('# 手工错写\t正确写法（不会被自动重建覆盖）\n', encoding='utf-8')
    for line in manual_path.read_text(encoding='utf-8').splitlines():
        line = line.strip()
        if not line or line.startswith('#'):
            continue
        parts = line.split('\t')
        if len(parts) >= 2:
            known.setdefault(parts[0].strip(), set()).add(parts[1].strip())

    rows = []
    for k in sorted(known):
        for v in sorted(known[k]):
            rows.append(f'{k}\t{v}')
    (LAYERS / 'layer3_known_typos.tsv').write_text('\n'.join(rows) + '\n', encoding='utf-8')
    return len(rows)


def main():
    stamp = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    n1, n1_zh = build_layer1()
    general = load_general()
    pairs = collect_rename_pairs()
    n2_common, n2_vault, n2 = build_layer2(pairs)
    n3 = build_layer3(pairs, general)
    meta = {
        'built_at': stamp,
        'layer1_general_en_words': n1,
        'layer1_general_zh_words': n1_zh,
        'layer2_common_tokens': n2_common,
        'layer2_vault_tokens': n2_vault,
        'layer2_domain_tokens': n2,
        'layer3_known_typo_rows': n3,
        'rename_pairs_collected': len(pairs),
        'layer1_languages': ['en', 'zh'],
        'language_routing': True,
        'layer2_split': True,
        'note': 'layer1 按 en/zh 分流；layer2 拆 common/vault，domain 为合并视图；scan_tags.py 按语言路由',
    }
    (LAYERS / 'build_meta.json').write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding='utf-8')
    print('方案C词典构建完成:')
    print(json.dumps(meta, ensure_ascii=False, indent=2))
    print('输出目录:', LAYERS)


if __name__ == '__main__':
    main()
