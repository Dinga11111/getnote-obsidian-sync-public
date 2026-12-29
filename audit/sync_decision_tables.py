"""裁定分流同步：把每条裁定 A→B 按 persist 分流到黑名单 / 中文提示表 / 英文提示表，并强制各表互斥。

2026-12-28 用户设计的二分自动迭代机制（2026-12-29 扩展英文提示表分流）：
  - persist=true（落盘）：全局唯一、无语境歧义、无子串误伤 → 黑名单
      known_typos_manual.tsv → rebuild_dict.py → layer3_known_typos.tsv，
      由 check-a(A2) / check-x(X1) 精确命中并给出正确写法（硬映射）。
      落盘项的权威真源是 approved/*_approved.json（update-dict 已同步），本脚本做校验与补齐。
  - persist=false（不落盘）：语境相关 / 子串陷阱 / 仅单篇定点 / 用户排除 → 提示表（软线索）
      · lang=zh（缺省按 old 含中文判定）→ homophone_puns.tsv（子串高亮，可用第 6 列 exclude_prev 排除前缀）
      · lang=en（old 不含中文且未显式标 zh）→ en_hints.tsv（整词匹配 + 忽略大小写）
    命中只高亮、附判别线索供 AI 复核上下文，绝不进黑名单。
    收纳边界：只收「确定写错、但确定不予全局固化」的项；正常术语/正常专名误报不进表；
    语境陷阱（写法本身可能正确）kind=语境陷阱。
  - 归属由 AI 结合语义与用户措辞（「哪些不落盘其余落盘」/「哪些落盘其余不落盘」）自动判定，
    写入 decision_ledger.json；本脚本按 ledger 的 persist + lang 自动分流、幂等去重、两表分别与黑名单互斥。

铁律：本脚本只维护字典/提示表，绝不改任何笔记、不写 approved、不 apply。
用法：
  python -X utf8 sync_decision_tables.py          # 预演
  python -X utf8 sync_decision_tables.py --apply  # 写入
"""
import json
import pathlib
import re
import sys

HERE = pathlib.Path(__file__).parent
LAYERS = HERE / 'spellcheck' / 'layers'
LEDGER = HERE / 'decision_ledger.json'
APPROVED = HERE / 'approved'
MANUAL_BL = LAYERS / 'known_typos_manual.tsv'
HINT = LAYERS / 'homophone_puns.tsv'
EN_HINT = LAYERS / 'en_hints.tsv'
LAYER3 = LAYERS / 'layer3_known_typos.tsv'
AMBIG = LAYERS / 'ambiguous_refs.tsv'
CN_RE = re.compile(r'[\u4e00-\u9fff]')

HINT_HEADER = '''# 同音词 / 谐音梗提示表（命中只高亮、让 AI 复核上下文，绝不自动替换、不进黑名单）
# 自动迭代：由 sync_decision_tables.py 从 decision_ledger.json 的 persist=false 裁定同步（2026-12-28；2026-12-29 增英文分流/语境陷阱）。
# 格式：疑似错写形态\t建议核对为\t类型\t判别线索/语境\t来源[\t排除前一字]
# 设计原则（控制信噪比）：只收「确定写错、但确定不予全局固化」的项（语境相关/子串陷阱/仅单篇定点/用户明确排除），
#   正常术语/误报不进本表；kind=语境陷阱 表示写法本身可能正确、仅特定语境才是错写（与错写区分）。
#   第 6 列可选：命中前一字若在此列（多字逗号分隔）则不高亮。
#   与黑名单互斥（已在黑名单的旧词不进本表，由 A2/X1 精确命中）。命中本表只是线索，
#   由 AI 结合紧邻解释句语义定向，禁用篇内频次多数派；确认错写后按实际位置写 type。
'''

EN_HEADER = '''# 英文提示表（不落盘英文裁定的软高亮；命中只高亮、绝不自动替换、不进黑名单）
# 自动迭代：由 sync_decision_tables.py 从 decision_ledger.json 的 persist=false 且 lang=en 裁定同步（2026-12-29）。
# 格式：疑似错写形态\t建议核对为\t类型\t判别线索/语境\t来源
# 匹配规则：整词匹配（前后非字母数字）+ 忽略大小写，避免子串误伤（如 lexi 不命中 lexicon）。
# 收纳边界：只收「确定写错、但确定不予全局固化」的英文项（专名近似/仅单篇定点/用户排除）；
#   正常术语/正常专名误报不进本表；写法本身可能正确的语境陷阱同样 kind=语境陷阱。
#   与黑名单互斥（已落盘 old 不进本表，由 A2/X1 精确命中）。
'''


def read_kv(path, has_header=True):
    rows = []
    if not path.exists():
        return rows
    for line in path.read_text(encoding='utf-8-sig').splitlines():
        if not line.strip() or (has_header and line.startswith('#')):
            continue
        p = line.split('\t')
        if len(p) >= 2:
            rows.append(p)
    return rows


def norm_row(row):
    """比较用：去首尾空白并裁掉末尾空列，兼容旧 5 列表与新 6 列表。"""
    r = [str(x).strip() for x in row]
    while r and r[-1] == '':
        r.pop()
    return r


def lang_of(d):
    """裁定语种：显式 lang 优先；缺省按 old 是否含中文判定（zh/en）。"""
    lg = (d.get('lang') or '').strip().lower()
    if lg in ('zh', 'en'):
        return lg
    return 'zh' if CN_RE.search(d.get('old', '') or '') else 'en'


def hint_row(d):
    row = [d.get('old', ''), d.get('new', ''), d.get('kind', ''), d.get('clue', ''), d.get('src', '')]
    ex = d.get('exclude_prev') or ''
    if ex:
        row.append(ex)
    return row


def diff_hints(table, targets):
    """返回需新增/更新的行 {old: row}（只收有变化的行）。"""
    add = {}
    for o, d in targets.items():
        row = hint_row(d)
        if o not in table or norm_row(table[o]) != norm_row(row):
            add[o] = row
    return add


def write_hint(path, header, rows):
    body = [header.rstrip('\n')] + ['\t'.join(norm_row(rows[o])) for o in sorted(rows)]
    path.write_text('\n'.join(body) + '\n', encoding='utf-8')


def main():
    apply = '--apply' in sys.argv
    print(f'模式: {"写入" if apply else "预演"}')

    ledger = json.load(open(LEDGER, encoding='utf-8'))
    decisions = ledger.get('decisions', [])

    # 黑名单手工区 / 两张提示表 / 当前 layer3 / 版本不定简称
    bl_manual = {p[0]: p[1] for p in read_kv(MANUAL_BL)}
    bl_layer3 = {p[0]: p[1] for p in read_kv(LAYER3)}
    hints_zh = {p[0]: p for p in read_kv(HINT)}
    hints_en = {p[0]: p for p in read_kv(EN_HINT)}
    ambiguous = {ln.split('\t')[0].strip() for ln in AMBIG.read_text(encoding='utf-8-sig').splitlines()
                 if ln.strip() and not ln.startswith('#')}

    # 落盘权威真源：approved 全量 changes
    approved_pairs = {}
    for f in sorted(APPROVED.glob('*_approved.json')):
        for ch in json.load(open(f, encoding='utf-8')).get('changes', []):
            o, n = ch.get('old', ''), ch.get('new', '')
            if o and n:
                approved_pairs[o] = n

    persist_true = {d['old']: d['new'] for d in decisions if d.get('persist') is True}
    persist_false = {d['old']: d for d in decisions if d.get('persist') is False}

    # 落盘集合 = approved 权威 ∪ ledger 显式 persist=true（排除版本不定简称）
    to_blacklist = {o: n for o, n in {**persist_true, **approved_pairs}.items()
                    if o not in ambiguous and not o.startswith('TOKEN:')}
    # 不落盘集合 = ledger persist=false，按 lang 分流到中/英提示表
    to_hint_zh = {o: d for o, d in persist_false.items() if lang_of(d) == 'zh'}
    to_hint_en = {o: d for o, d in persist_false.items() if lang_of(d) == 'en'}

    # ---- 分流写入计算 ----
    add_bl = {o: n for o, n in to_blacklist.items() if o not in bl_manual}
    add_zh = diff_hints(hints_zh, to_hint_zh)
    add_en = diff_hints(hints_en, to_hint_en)
    # 互斥清理 + 跨表迁移：凡属于落盘集合、或已改归另一张提示表的 old，必须从本表移除
    remove_zh = sorted(o for o in hints_zh if o in to_blacklist or o in to_hint_en)
    remove_en = sorted(o for o in hints_en if o in to_blacklist or o in to_hint_zh)
    # 冲突告警：不落盘的 old 若误在黑名单 layer3
    conflict_zh = [o for o in to_hint_zh if o in bl_layer3]
    conflict_en = [o for o in to_hint_en if o in bl_layer3]
    # 落盘但未在 layer3（需 rebuild）
    bl_not_rebuilt = [o for o in to_blacklist if o not in bl_layer3]

    zh_after = len(hints_zh) - len(remove_zh) + len([o for o in add_zh if o not in hints_zh])
    en_after = len(hints_en) - len(remove_en) + len([o for o in add_en if o not in hints_en])
    print(f'裁定总数 {len(decisions)}：落盘 {len(to_blacklist)}（approved {len(approved_pairs)} + 显式 {len(persist_true)}），'
          f'不落盘 {len(persist_false)}（中文 {len(to_hint_zh)} / 英文 {len(to_hint_en)}）')
    print(f'  黑名单手工区新增 {len(add_bl)} 条')
    print(f'  中文提示表新增/更新 {len(add_zh)} 条（新增 {len([o for o in add_zh if o not in hints_zh])}）；'
          f'互斥/迁移移除 {len(remove_zh)} 条：{remove_zh}')
    print(f'  英文提示表新增/更新 {len(add_en)} 条（新增 {len([o for o in add_en if o not in hints_en])}）；'
          f'互斥/迁移移除 {len(remove_en)} 条：{remove_en}')
    for label, cf in (('中文', conflict_zh), ('英文', conflict_en)):
        if cf:
            print(f'  ⚠ {label}提示表对应不落盘项却误在黑名单 {len(cf)} 条：{cf}（需人工核查，不自动删黑名单）')
    if bl_not_rebuilt:
        print(f'  落盘尚未进 layer3 {len(bl_not_rebuilt)} 条（写入后请运行 rebuild_dict.py --apply）：{bl_not_rebuilt}')
    print(f'  当前提示表：中文 {len(hints_zh)} 条 → 写入后 {zh_after} 条；英文 {len(hints_en)} 条 → 写入后 {en_after} 条')

    if not apply:
        print('\n预演完成，加 --apply 写入。')
        return

    # 写黑名单手工区（幂等追加）
    if add_bl:
        with MANUAL_BL.open('a', encoding='utf-8') as fh:
            for o, n in sorted(add_bl.items()):
                fh.write(f'{o}\t{n}\n')
    # 重写两张提示表：保留注释头 + 互斥/迁移后的行
    final_zh = {o: p for o, p in hints_zh.items() if o not in remove_zh}
    final_zh.update(add_zh)
    write_hint(HINT, HINT_HEADER, final_zh)
    final_en = {o: p for o, p in hints_en.items() if o not in remove_en}
    final_en.update(add_en)
    write_hint(EN_HINT, EN_HEADER, final_en)
    print('\n写入完成（中文提示表 + 英文提示表）。若黑名单手工区有新增，请运行 rebuild_dict.py --apply 重建 layer3。')


if __name__ == '__main__':
    main()
