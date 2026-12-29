"""getnote-1 skill 自包含字典增量重建（轻量版）。

只重建 layer2_vault / layer2_domain / layer3，不碰 layer1 通用大词表。
- layer2_vault  : 从 audit/data/tags_current.json 中笔记数>=domain_min_count 的标签 token
- layer2_domain : layer2_common ∪ layer2_vault（合并视图，向后兼容）
- layer3        : 现有 layer3 保留项 ∪ 手工区 known_typos_manual.tsv（幂等去重）
                  再剔除 ambiguous_refs.tsv 中的版本不定简称（只警示，不默认替换）

用法:
  python -X utf8 rebuild_dict.py            # 预演，打印将变化的数量
  python -X utf8 rebuild_dict.py --apply    # 写入
"""
import json
import pathlib
import re
import sys

HERE = pathlib.Path(__file__).parent
sys.path.insert(0, str(HERE.parent.parent / 'scripts'))
import local_config as lc  # noqa: E402

CFG = lc.skill_json()
LAYERS = HERE / 'layers'
DATA = pathlib.Path(CFG['tag_audit_dir'])
TOKEN_RE = re.compile(r'[A-Za-z][A-Za-z0-9]*')
IGNORE = {w.lower() for w in CFG.get('ignore_tokens', [])}


def tokens(tag):
    # 与原版 build_dictionary.py 的 tokens() 完全一致：不过滤长度
    return {m.group(0).lower() for m in TOKEN_RE.finditer(tag or '')}


def load_lines(path):
    if not path.exists():
        return set()
    return {ln.strip() for ln in path.read_text(encoding='utf-8').splitlines()
            if ln.strip() and not ln.startswith('#')}


def load_rows(path):
    rows = {}
    if not path.exists():
        return rows
    for line in path.read_text(encoding='utf-8').splitlines():
        if not line or line.startswith('#') or '\t' not in line:
            continue
        k, v = line.split('\t', 1)
        rows.setdefault(k, set()).add(v)
    return rows


def load_ambiguous():
    path = LAYERS / 'ambiguous_refs.tsv'
    if not path.exists():
        return set()
    out = set()
    for line in path.read_text(encoding='utf-8').splitlines():
        if not line or line.startswith('#'):
            continue
        key = line.split('\t', 1)[0].strip()
        if key:
            out.add(key)
    return out


def main():
    apply = '--apply' in sys.argv
    print(f'模式: {"写入" if apply else "预演"}')

    counts = json.load(open(DATA / 'tags_current.json', encoding='utf-8'))
    min_n = CFG.get('domain_min_count', 2)

    # layer2 vault
    vault = set()
    for tag, n in counts.items():
        if n >= min_n:
            vault |= {t for t in tokens(tag) if t not in IGNORE}
    old_vault = load_lines(LAYERS / 'layer2_vault.txt')
    common = load_lines(LAYERS / 'layer2_common.txt')
    domain = common | vault

    # layer3: 现有 + 手工区（手工覆盖同名 key），再剔除版本不定简称
    ambiguous = load_ambiguous()
    old3 = load_rows(LAYERS / 'layer3_known_typos.tsv')
    manual3 = load_rows(LAYERS / 'known_typos_manual.tsv')
    new3 = {k: set(v) for k, v in old3.items() if k not in ambiguous}
    removed = sorted(k for k in set(old3) | set(manual3) if k in ambiguous)
    for k, vs in manual3.items():
        if k in ambiguous:
            continue
        new3.setdefault(k, set()).update(vs)
    rows3 = [f'{k}\t{v}' for k in sorted(new3) for v in sorted(new3[k])]

    print(f'layer2_vault: {len(old_vault)} -> {len(vault)}')
    print(f'layer2_domain: {len(load_lines(LAYERS / "layer2_domain.txt"))} -> {len(domain)}')
    print(f'layer3 rows: {sum(len(v) for v in old3.values())} -> {len(rows3)}')
    if removed:
        print('版本不定简称已从 layer3 剔除: ' + '、'.join(removed))

    if not apply:
        print('\n预演完成，加 --apply 写入。')
        return

    (LAYERS / 'layer2_vault.txt').write_text('\n'.join(sorted(vault)) + '\n', encoding='utf-8')
    (LAYERS / 'layer2_domain.txt').write_text('\n'.join(sorted(domain)) + '\n', encoding='utf-8')
    (LAYERS / 'layer3_known_typos.tsv').write_text('\n'.join(rows3) + '\n', encoding='utf-8')
    meta = json.load(open(LAYERS / 'build_meta.json', encoding='utf-8'))
    meta['layer2_vault_tokens'] = len(vault)
    meta['layer2_domain_tokens'] = len(domain)
    meta['layer3_known_typo_rows'] = len(rows3)
    meta['skill_rebuilt_at'] = __import__('datetime').datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    (LAYERS / 'build_meta.json').write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding='utf-8')
    print('\n写入完成。')


if __name__ == '__main__':
    main()
