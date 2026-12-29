"""方案C：用三层词典扫描全库含英文标签（初始版本，可持续迭代）。

用法：
  python -X utf8 scan_tags.py            # 扫描并写报告
  python -X utf8 scan_tags.py --stdout   # 同时打印摘要

输出：
  reports/spellcheck_report_YYYYMMDD.md
  reports/spellcheck_latest.md
"""
import collections
import datetime
import json
import pathlib
import sys

from spellchecker import SpellChecker

from lang_router import TOKEN_RE, lang_of

HERE = pathlib.Path(__file__).parent
sys.path.insert(0, str(HERE.parent.parent / 'scripts'))
import local_config as lc  # noqa: E402

CFG = lc.skill_json()
BASE = pathlib.Path(CFG['spellcheck_dir'])
AUDIT = pathlib.Path(CFG['tag_audit_dir'])
LAYERS = BASE / 'layers'
REPORTS = BASE / 'reports'
REPORTS.mkdir(parents=True, exist_ok=True)


def load_set(path):
    p = pathlib.Path(path)
    if not p.exists():
        return set()
    return {line.strip().lower() for line in p.read_text(encoding='utf-8').splitlines()
            if line.strip() and not line.startswith('#')}


def load_known(path):
    d = collections.defaultdict(set)
    for line in pathlib.Path(path).read_text(encoding='utf-8').splitlines():
        if not line.strip() or line.startswith('#'):
            continue
        parts = line.split('\t')
        if len(parts) >= 2:
            d[parts[0].strip()].add(parts[1].strip())
    return d


def main():
    scoring_on = CFG.get('risk_scoring_enabled', True)
    counts = json.load(open(AUDIT / CFG.get('tags_file', 'tags_v5.json'), encoding='utf-8'))
    notes = json.load(open(AUDIT / CFG.get('tag_notes_file', 'tag_notes_v5.json'), encoding='utf-8'))
    note_text_v5 = json.load(open(AUDIT / CFG.get('note_text_file', 'note_text_v5.json'), encoding='utf-8'))
    general = load_set(LAYERS / 'layer1_general.txt')
    # 第二层拆成通用 + 本库两份，加载后合并；与旧 layer2_domain.txt 等价
    common = load_set(LAYERS / 'layer2_common.txt')
    vault = load_set(LAYERS / 'layer2_vault.txt')
    domain = common | vault
    known = load_known(LAYERS / 'layer3_known_typos.tsv')
    known_tokens = {k[len('TOKEN:'):]: v for k, v in known.items() if k.startswith('TOKEN:')}
    known_full = {k: v for k, v in known.items() if not k.startswith('TOKEN:')}
    sc = SpellChecker(language=CFG.get('language', 'en'))

    # 语言路由（方案三第1步）：先按标签语言分流，再走各自通道。
    # 第一层词表已拆成 en / zh 两份，这里统一加载。
    lang_stats = collections.Counter(lang_of(t) for t in counts)
    general_zh = load_set(LAYERS / 'layer1_general_zh.txt')

    # 中文拼音通道（方案二第2步）：可选，默认开启；只产出独立候选，不影响英文扫描
    cn_exact = []
    cn_near = []
    if CFG.get('cn_phonetic_enabled', True):
        try:
            from cn_phonetic import PhoneticChecker
            confusion = json.load(open(BASE / 'phonetic_confusion.json', encoding='utf-8'))
            checker = PhoneticChecker(counts, notes, note_text_v5, confusion, general_zh=general_zh)
            cn_exact, cn_near = checker.check()
        except Exception as e:
            print('WARN cn_phonetic 通道跳过:', e)

    # 中文形近字通道（方案二第3步）：可选，默认开启；独立产出，不影响其他通道
    cn_shape = []
    if CFG.get('cn_shape_enabled', True):
        try:
            from cn_shape import ShapeChecker
            shape_cfg = json.load(open(BASE / 'shape_similar.json', encoding='utf-8'))
            cn_shape = ShapeChecker(counts, notes, note_text_v5, shape_cfg,
                                    general_zh=general_zh).check()
        except Exception as e:
            print('WARN cn_shape 通道跳过:', e)

    exact_hits = []      # 整体标签命中黑名单
    token_hits = []      # token 命中黑名单
    spell_cands = []     # 拼写候选

    for tag, n in sorted(counts.items(), key=lambda x: (-x[1], x[0])):
        # 语言路由：只有含英文 token 的标签（en/mixed）才走英文扫描；
        # zh/other 交给中文通道，语义与原来的 if not toks: continue 完全等价。
        if lang_of(tag) not in ('en', 'mixed'):
            continue
        toks = [m.group(0) for m in TOKEN_RE.finditer(tag)]
        if not toks:
            continue
        # 1) 整体标签精确命中
        if tag in known_full:
            exact_hits.append({'tag': tag, 'n': n, 'to': sorted(known_full[tag]),
                               'paths': notes.get(tag, [])[:2]})
            continue
        # 2) token 级检查
        for raw in toks:
            t = raw.lower()
            if len(t) < CFG.get('min_token_len', 3):
                continue
            if t in domain:          # 领域白名单（含高频规范词）不报
                continue
            if t in general and t not in known_tokens:
                continue             # 通用英文词且非已知错写
            if t in known_tokens:
                token_hits.append({'tag': tag, 'token': t, 'n': n,
                                   'to': sorted(known_tokens[t]),
                                   'paths': notes.get(tag, [])[:2]})
                continue
            # pyspellchecker.correction() 对同频候选依赖 set 迭代顺序，
            # 进程间哈希随机化会让建议不稳定。这里改为「词频降序 + 字母序」稳定选取。
            cands = sc.candidates(t)
            corr = min(cands, key=lambda w: (-sc.word_frequency[w], w)) if cands else None
            if corr and corr != t:
                spell_cands.append({'tag': tag, 'token': t, 'n': n,
                                    'suggest': corr,
                                    'in_general': t in general,
                                    'paths': notes.get(tag, [])[:2]})

    # 风险打分排序（方案三第3步）：只改变第三节候选顺序，不改候选内容。
    # 关闭开关时退回原来的 (-篇数, token) 排序，行为与第2步完全一致。
    risk_detail = {}
    if CFG.get('risk_scoring_enabled', True):
        from risk_score import build_token_freq, score_candidate
        token_freq = build_token_freq(counts)
        for r in spell_cands:
            s, d = score_candidate(r['tag'], r['token'], r['suggest'],
                                   r['paths'], note_text_v5, token_freq)
            r['risk'] = s
            risk_detail[(r['tag'], r['token'])] = d
        spell_cands.sort(key=lambda x: (-x['risk'], -x['n'], x['token'], x['tag']))

    stamp = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    day = datetime.datetime.now().strftime('%Y%m%d')
    lines = []
    lines.append('# 方案C 拼写检查扫描报告（初始版本）')
    lines.append('')
    lines.append(f'- 扫描时间：{stamp}')
    lines.append(f'- 词典：通用英文 {len(general)} 词；领域白名单 {len(domain)} token（通用 {len(common)} / 本库 {len(vault)}，重叠 {len(common & vault)}）；已知错写 {len(known)} 条')
    lines.append(f'- 全库标签 {len(counts)} 个，含英文标签 {sum(1 for t in counts if TOKEN_RE.search(t))} 个')
    lines.append(f'- 语言路由：英文 {lang_stats["en"]}；中文 {lang_stats["zh"]}；中英混合 {lang_stats["mixed"]}；其他 {lang_stats["other"]}')
    lines.append(f'- 命中：整体已知错写 {len(exact_hits)}；token 已知错写 {len(token_hits)}；拼写候选 {len(spell_cands)}'
                 + ('（按风险分降序）' if scoring_on else ''))
    lines.append(f'- 中文拼音通道：精确同音 {len(cn_exact)}；近似音 {len(cn_near)}（近似音仅在精确同音未命中且正文有证据时输出）')
    lines.append(f'- 中文形近字通道：形近候选 {len(cn_shape)}（只查形近且音不同，同音字对归拼音通道）')
    lines.append('')
    lines.append('## 一、整体标签命中已知错写黑名单（优先处理）')
    lines.append('')
    lines.append('| 现标签 | 篇数 | 应改为 | 笔记 |')
    lines.append('|---|---:|---|---|')
    for r in sorted(exact_hits, key=lambda x: -x['n']):
        lines.append(f"| {r['tag']} | {r['n']} | {' / '.join(r['to'])} | {r['paths'][0] if r['paths'] else ''} |")
    lines.append('')
    lines.append('## 二、token 命中已知错写黑名单')
    lines.append('')
    lines.append('| 标签 | token | 篇数 | 建议 | 笔记 |')
    lines.append('|---|---|---:|---|---|')
    for r in sorted(token_hits, key=lambda x: -x['n']):
        lines.append(f"| {r['tag']} | {r['token']} | {r['n']} | {' / '.join(r['to'])} | {r['paths'][0] if r['paths'] else ''} |")
    lines.append('')
    lines.append('## 三、拼写候选（pyspellchecker 建议，需人工确认）')
    lines.append('')
    if scoring_on:
        lines.append('> 按风险分降序：正文证据(50+) > 库内稀缺度(0-10) - 全大写缩写降分(8)。分数越高越可疑，先看。')
        lines.append('> 候选集合未变，只是排序；绝大多数是合法专名被词表误报，不等于错别字。')
        lines.append('')
        lines.append('| 风险分 | 标签 | token | 篇数 | 建议 | 通用词表内 | 笔记 |')
        lines.append('|---:|---|---|---:|---|---|---|')
        for r in spell_cands:
            lines.append(f"| {r['risk']} | {r['tag']} | {r['token']} | {r['n']} | {r['suggest']} | "
                         f"{'是' if r['in_general'] else '否'} | {r['paths'][0] if r['paths'] else ''} |")
    else:
        lines.append('| 标签 | token | 篇数 | 建议 | 通用词表内 | 笔记 |')
        lines.append('|---|---|---:|---|---|---|')
        for r in spell_cands:
            lines.append(f"| {r['tag']} | {r['token']} | {r['n']} | {r['suggest']} | "
                         f"{'是' if r['in_general'] else '否'} | {r['paths'][0] if r['paths'] else ''} |")
    lines.append('')
    lines.append('## 四、中文同音候选（精确同音，需人工确认）')
    lines.append('')
    lines.append('> 同音词多为合法近义词/对照词，本表只是「线索」不是错别字结论。')
    lines.append('> 研判说明：优先核查=正文只写参照词且无对照句式；一般确认=证据中等；疑似对照=同句共现，多为合法对照论述。')
    lines.append('')
    lines.append('| 现标签 | 篇数 | 参照标签(篇数) | 异字 | 正文命中/自身/同句 | 研判 | 标题1 |')
    lines.append('|---|---:|---|---|---|---|---|')
    for r in cn_exact:
        rs = '; '.join(f"{x['ref']}({x['ref_n']})" for x in r['refs'])
        ds = '; '.join(','.join(x['diff']) for x in r['refs'])
        es = '; '.join(f"{x['ref_hits']}/{x['self_hits']}/{x['co_sent']}" for x in r['refs'])
        lines.append(f"| {r['tag']} | {r['n']} | {rs} | {ds} | {es} | {r['verdict']} | {(r['titles'][0] if r['titles'] else '')[:50]} |")
    lines.append('')
    lines.append('## 五、中文近似音候选（方言/发音不准，需人工确认）')
    lines.append('')
    lines.append('| 现标签 | 篇数 | 参照标签(篇数) | 异字 | 正文命中/自身/同句 | 研判 | 标题1 |')
    lines.append('|---|---:|---|---|---|---|---|')
    for r in cn_near:
        rs = '; '.join(f"{x['ref']}({x['ref_n']})" for x in r['refs'])
        ds = '; '.join(','.join(x['diff']) for x in r['refs'])
        es = '; '.join(f"{x['ref_hits']}/{x['self_hits']}/{x['co_sent']}" for x in r['refs'])
        lines.append(f"| {r['tag']} | {r['n']} | {rs} | {ds} | {es} | {r['verdict']} | {(r['titles'][0] if r['titles'] else '')[:50]} |")
    lines.append('')
    lines.append('## 六、中文形近字候选（形近但音不同，需人工确认）')
    lines.append('')
    lines.append('> 形近字只是字形线索，绝大多数为合法词，本表不是错别字结论。')
    lines.append('> 同音字对不在此表（归第四节）；研判口径同上。')
    lines.append('')
    lines.append('| 现标签 | 篇数 | 参照标签(篇数) | 异字 | 正文命中/自身/同句 | 研判 | 标题1 |')
    lines.append('|---|---:|---|---|---|---|---|')
    for r in cn_shape:
        rs = '; '.join(f"{x['ref']}({x['ref_n']})" for x in r['refs'])
        ds = '; '.join(','.join(x['diff']) for x in r['refs'])
        es = '; '.join(f"{x['ref_hits']}/{x['self_hits']}/{x['co_sent']}" for x in r['refs'])
        lines.append(f"| {r['tag']} | {r['n']} | {rs} | {ds} | {es} | {r['verdict']} | {(r['titles'][0] if r['titles'] else '')[:50]} |")
    lines.append('')
    lines.append('## 迭代说明')
    lines.append('')
    lines.append('- 误报的规范专名：加入 `layers/domain_manual.txt`，重建后不再出现。')
    lines.append('- 新发现的错写：加入 `layers/known_typos_manual.tsv`（旧词\\t新词），重建后进入黑名单。')
    lines.append('- 重建词典：`python -X utf8 build_dictionary.py`；重新扫描：`python -X utf8 scan_tags.py`。')
    lines.append('- 本工具只输出候选，不自动修改笔记。')
    lines.append('')

    text = '\n'.join(lines)
    out = REPORTS / f'spellcheck_report_{day}.md'
    out.write_text(text, encoding='utf-8')
    (REPORTS / 'spellcheck_latest.md').write_text(text, encoding='utf-8')

    summary = {
        'time': stamp,
        'general': len(general), 'domain': len(domain),
        'domain_common': len(common), 'domain_vault': len(vault),
        'domain_overlap': len(common & vault), 'known': len(known),
        'lang': dict(lang_stats),
        'exact_hits': len(exact_hits), 'token_hits': len(token_hits),
        'spell_candidates': len(spell_cands),
        'cn_exact': len(cn_exact), 'cn_near': len(cn_near),
        'cn_shape': len(cn_shape),
        'report': str(out),
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    if '--stdout' in sys.argv:
        print('\n'.join(lines[:12]))


if __name__ == '__main__':
    main()
