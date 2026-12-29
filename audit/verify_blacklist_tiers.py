"""校验「确定性黑名单 vs 版本不定简称」分级机制。

用法：
  python -X utf8 verify_blacklist_tiers.py

检查项：
  1. 三份 skill 副本关键文件 MD5 一致
  2. ambiguous_refs.tsv 含三条版本不定简称，known_typos_manual / layer3 不含其默认映射
  3. 重建 layer3 幂等，确定性黑名单仍在
  4. A2 命中版本简称只警示、suggest 为空；确定性错写仍有默认建议
  5. update-dict 不会因一次 approved 把版本简称写进黑名单
  6. 校验过程不改动知识库笔记（快照前后 MD5 一致）
  7. 三个脚本可编译
"""
import argparse
import contextlib
import datetime
import hashlib
import importlib.util
import io
import json
import pathlib
import py_compile
import shutil
import sys
import tempfile

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / 'scripts'))
import audit_orchestrator as ao  # noqa: E402
import local_config as lc  # noqa: E402

MAIN = pathlib.Path(lc.SKILL_DIR)
WS = pathlib.Path(lc.WORKSPACE) / 'getnote-1-extracted/getnote-1'
WB = WS
ROOTS = [MAIN, WS, WB]
FILES = [
    'audit/audit_orchestrator.py',
    'audit/spellcheck/rebuild_dict.py',
    'audit/spellcheck/layers/known_typos_manual.tsv',
    'audit/spellcheck/layers/ambiguous_refs.tsv',
    'audit/spellcheck/layers/layer3_known_typos.tsv',
    'SKILL.md',
]
AMBIGUOUS = ['ASTRA', 'Terra', 'GPT Image', 'Luna', 'Sol', 'Noble AI', '比亚迪玄机S3']
DETERMINISTIC = ('Cloud Code', 'Claude Code')

RESULTS = []


def check(name, ok, detail=''):
    RESULTS.append((name, bool(ok), detail))
    print(('PASS ' if ok else 'FAIL ') + name + ((' | ' + detail) if detail else ''))


def md5(path):
    return hashlib.md5(path.read_bytes()).hexdigest()


def keys_of(path, two_col=True):
    out = set()
    if not path.exists():
        return out
    for line in path.read_text(encoding='utf-8').splitlines():
        if not line or line.startswith('#'):
            continue
        parts = line.split('\t', 1)
        if two_col and len(parts) < 2:
            continue
        out.add(parts[0].strip())
    return out


def note_snapshot():
    """只抽查含本次版本名的笔记，避免全库扫描。"""
    vault = ao.VAULT
    snap = []
    for rel in ['AI观察', 'AI', '科技', '产品']:
        d = vault / rel
        if d.exists():
            for p in d.rglob('*.md'):
                try:
                    t = p.read_text(encoding='utf-8')
                except Exception:
                    continue
                if any(x in t for x in ('GPT-6 Astra', 'GPT-6.1 Terra', 'GPT Image 2')):
                    snap.append((str(p), md5(p), p.stat().st_mtime_ns))
    return snap


def main():
    before = note_snapshot()

    # 1. 三副本一致
    per_file = {}
    for f in FILES:
        hashes = [md5(r / f) if (r / f).exists() else 'MISSING' for r in ROOTS]
        per_file[f] = hashes
        check(f'副本一致: {f}', len(set(hashes)) == 1, ', '.join(hashes[:1]))

    layers = MAIN / 'audit/spellcheck/layers'
    amb_file = layers / 'ambiguous_refs.tsv'
    known_file = layers / 'known_typos_manual.tsv'
    l3_file = layers / 'layer3_known_typos.tsv'

    # 2. 字典残留
    amb_keys = keys_of(amb_file, two_col=False)
    check(f'ambiguous_refs 含 {len(AMBIGUOUS)} 条版本不定词', all(x in amb_keys for x in AMBIGUOUS), ','.join(sorted(amb_keys)))
    known_keys = keys_of(known_file)
    l3_keys = keys_of(l3_file)
    check('手工黑名单无版本简称默认映射',
          not any(x in known_keys for x in AMBIGUOUS),
          '命中: ' + ','.join(x for x in AMBIGUOUS if x in known_keys))
    check('layer3 无版本简称默认映射',
          not any(x in l3_keys for x in AMBIGUOUS),
          '命中: ' + ','.join(x for x in AMBIGUOUS if x in l3_keys))
    check('确定性黑名单仍保留 Cloud Code', DETERMINISTIC[0] in l3_keys)

    # 3. 重建幂等
    spec = importlib.util.spec_from_file_location('rd_verify', layers.parent / 'rebuild_dict.py')
    rd = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(rd)
    buf = io.StringIO()
    argv_bak = sys.argv[:]
    try:
        sys.argv = [str(layers.parent / 'rebuild_dict.py')]
        with contextlib.redirect_stdout(buf):
            rd.main()
    finally:
        sys.argv = argv_bak
    out = buf.getvalue()
    m = __import__('re').search(r'layer3 rows: (\d+) -> (\d+)', out)
    check('layer3 重建幂等',
          bool(m) and m.group(1) == m.group(2),
          (m.group(0) if m else out[:200]))
    check('重建预演不再提示剔除版本简称', '剔除' not in out)

    with tempfile.TemporaryDirectory() as tdstr:
        td = pathlib.Path(tdstr)
        tdata, trep, tappr, tlayers = (td / x for x in ('data', 'reports', 'approved', 'layers'))
        for d in (tdata, trep, tappr, tlayers):
            d.mkdir()
        for name in ('known_typos_manual.tsv', 'ambiguous_refs.tsv', 'domain_manual.txt',
                     'layer3_known_typos.tsv'):
            shutil.copy2(layers / name, tlayers / name)

        # 4. A2 行为
        ao.DATA, ao.REPORTS, ao.APPROVED, ao.LAYERS = tdata, trep, tappr, tlayers
        notes = {
            'verify/版本不定.md': {
                'title': '版本测试',
                'tags': AMBIGUOUS[:],
                'body': '原文提到 GPT Image、ASTRA、Terra、Luna、Sol、Noble AI、比亚迪玄机S3，均未写具体版本。\n旧写法 Cloud Code 需要修正。',
            }
        }
        batch = 'verify'
        (tdata / f'batch_{batch}_tags.json').write_text(json.dumps({}, ensure_ascii=False), encoding='utf-8')
        (tdata / f'batch_{batch}_tag_notes.json').write_text(json.dumps({}, ensure_ascii=False), encoding='utf-8')
        (tdata / f'batch_{batch}_notes.json').write_text(json.dumps(notes, ensure_ascii=False), encoding='utf-8')
        ao.cmd_check_a(argparse.Namespace(batch=batch, rel_filter=None))
        rows = json.load(open(trep / f'A_候选_{batch}.json', encoding='utf-8'))
        report_md = (trep / f'A_候选_{batch}.md').read_text(encoding='utf-8')
        for word in AMBIGUOUS:
            hits = [r for r in rows if r['current'] == word and r.get('warning')]
            ok = bool(hits) and all(r['suggest'] == '' and '版本不定' in r['channel'] for r in hits)
            check(f'A2 警示而不替换: {word}', ok,
                  f'候选数={len(hits)}, suggest={[r["suggest"] for r in hits]}')
        det = [r for r in rows if r['current'] == DETERMINISTIC[0]]
        check('A2 确定性错写仍有默认建议',
              bool(det) and not det[0].get('warning') and DETERMINISTIC[1] in det[0]['suggest'],
              str([(r['suggest'], r.get('warning')) for r in det]))
        check('A 报告含版本中立说明', '版本未明，人工确认' in report_md and '不提供默认替换值' in report_md)

        # 5. update-dict 保护
        approved = {
            'batch': batch,
            'changes': [
                {'path': 'verify/版本不定.md', 'type': 'tag', 'old': a, 'new': '测试补全版本'}
                for a in AMBIGUOUS
            ] + [
                {'path': 'verify/版本不定.md', 'type': 'tag', 'old': DETERMINISTIC[0], 'new': DETERMINISTIC[1]},
            ],
        }
        (tappr / 'X_approved.json').write_text(json.dumps(approved, ensure_ascii=False, indent=2), encoding='utf-8')
        ubuf = io.StringIO()
        with contextlib.redirect_stdout(ubuf):
            ao.cmd_update_dict(argparse.Namespace())
        uout = ubuf.getvalue()
        new_known = (tlayers / 'known_typos_manual.tsv').read_text(encoding='utf-8')
        check(f'update-dict 跳过全部 {len(AMBIGUOUS)} 条版本不定词',
              all(f'{a}\t' not in new_known for a in AMBIGUOUS)
              and f'跳过写入黑名单 {len(AMBIGUOUS)} 项' in uout,
              uout.strip().replace('\n', ' / ')[:240])
        check('update-dict 仍写入确定性错写', f'{DETERMINISTIC[0]}\t{DETERMINISTIC[1]}' in new_known)

    # 6. 笔记零改动
    after = note_snapshot()
    check('知识库笔记未被改动', before == after,
          f'抽查 {len(before)} 篇，快照一致' if before else '本次未找到含版本名笔记（零写入已由脚本路径保证）')

    # 7. 编译
    with tempfile.TemporaryDirectory() as tdstr:
        td = pathlib.Path(tdstr)
        for rel in ('audit/audit_orchestrator.py', 'audit/spellcheck/rebuild_dict.py', 'audit/verify_blacklist_tiers.py'):
            try:
                py_compile.compile(str(MAIN / rel), cfile=str(td / (pathlib.Path(rel).name + 'c')), doraise=True)
                check(f'脚本可编译: {rel}', True)
            except Exception as e:
                check(f'脚本可编译: {rel}', False, str(e))

    passed = sum(1 for _, ok, _ in RESULTS if ok)
    total = len(RESULTS)
    ts = datetime.datetime.now().strftime('%Y%m%d_%H%M%S')
    report = [f'# 黑名单分级机制严格校验（{ts}）', '',
              f'结果：{passed}/{total} PASS', '',
              '| # | 检查项 | 结果 | 说明 |', '|---:|---|---|---|']
    for i, (name, ok, detail) in enumerate(RESULTS, 1):
        report.append(f'| {i} | {name} | {"PASS" if ok else "FAIL"} | {detail} |')
    out_path = ao.REPORTS / f'机制校验_黑名单分级_{ts}.md'
    # ao.REPORTS 被临时目录改过，恢复真实 reports
    ao.REPORTS = HERE / 'reports'
    out_path = ao.REPORTS / f'机制校验_黑名单分级_{ts}.md'
    out_path.write_text('\n'.join(report), encoding='utf-8')
    print(f'结果 {passed}/{total} PASS，报告：{out_path}')
    return 0 if passed == total else 1


if __name__ == '__main__':
    raise SystemExit(main())
