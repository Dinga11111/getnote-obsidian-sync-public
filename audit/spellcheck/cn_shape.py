"""方案二第3步：中文形近字通道。

设计原则：
  1. 只查「形近但音不同」的字对；同音字对归拼音通道（第2步），此处跳过。
  2. 只差一个字（其余字全同），低频标签(n<=2) vs 高频参照(n>=3)。
  3. 正文证据门槛与研判分级沿用第2步口径：参照命中>=2 且 > 自身命中；
     同句共现判为疑似对照。
  4. 合法通用词(jieba)直接跳过；本模块只产出线索，不修改任何笔记。
"""
import collections
import re

from pypinyin import lazy_pinyin, Style

CN_RE = re.compile(r'[\u4e00-\u9fff]')


def py_char(c):
    return lazy_pinyin(c, style=Style.NORMAL)[0]


def body_evidence(tag, ref, tag_notes, note_text):
    """返回 (参照命中, 自身命中, 同句共现)，口径与第2步一致。"""
    ref_hits = self_hits = co_sent = 0
    core = re.split(r'[（(]', ref)[0]
    for p in tag_notes.get(tag, [])[:3]:
        blob = note_text.get(p, {}).get('body', '') + '\n' + note_text.get(p, {}).get('title', '')
        ref_hits += note_text.get(p, {}).get('body', '').count(ref)
        ref_hits += note_text.get(p, {}).get('body', '').count(core)
        ref_hits += note_text.get(p, {}).get('title', '').count(ref)
        self_hits += blob.count(tag)
        for sent in re.split(r'[。！？\n；;]', blob):
            if tag in sent and core in sent:
                co_sent += 1
    return ref_hits, self_hits, co_sent


class ShapeChecker:
    def __init__(self, counts, tag_notes, note_text, shape_cfg, general_zh=None):
        self.counts = counts
        self.tag_notes = tag_notes
        self.note_text = note_text
        self.general_zh = general_zh or set()
        self.groups = shape_cfg.get('groups', [])
        self.pairs = set()          # frozenset({a,b})，仅收非同音字对
        self.skipped_same_py = set()
        for group in self.groups:
            for i in range(len(group)):
                for j in range(i + 1, len(group)):
                    a, b = group[i], group[j]
                    if py_char(a) == py_char(b):
                        self.skipped_same_py.add((a, b))
                    else:
                        self.pairs.add(frozenset((a, b)))
        self._build_index()

    def _build_index(self):
        """按 (长度, 位置) 索引高频中文标签。"""
        self.index = collections.defaultdict(list)
        for tag, n in self.counts.items():
            if n < 3 or len(tag) > 14 or not CN_RE.search(tag):
                continue
            for i, c in enumerate(tag):
                if CN_RE.match(c):
                    self.index[(len(tag), i)].append((tag, n))

    def check(self, max_note_count=2):
        rows = []
        for tag, n in self.counts.items():
            if n > max_note_count or len(tag) > 14 or not CN_RE.search(tag):
                continue
            if tag in self.general_zh:
                continue
            hits = {}
            for i, c in enumerate(tag):
                if not CN_RE.match(c):
                    continue
                for ref, rn in self.index.get((len(tag), i), []):
                    if ref == tag or rn <= n or ref[i] == c:
                        continue
                    if frozenset((c, ref[i])) not in self.pairs:
                        continue
                    if any(tag[j] != ref[j] for j in range(len(tag)) if j != i):
                        continue  # 只允许一字之差
                    hits[ref] = rn
            if not hits:
                continue
            best = sorted(hits.items(), key=lambda x: -x[1])[:4]
            refs = []
            for ref, rn in best:
                rh, sh, co = body_evidence(tag, ref, self.tag_notes, self.note_text)
                if rh < 2 or rh <= sh:
                    continue
                refs.append({
                    'ref': ref, 'ref_n': rn,
                    'diff': [f'{tag[i]}→{ref[i]}' for i in range(len(tag)) if tag[i] != ref[i]],
                    'ref_hits': rh, 'self_hits': sh, 'co_sent': co,
                })
            if not refs:
                continue
            if any(x['ref_hits'] >= 3 and x['self_hits'] <= 1 and x['co_sent'] == 0 for x in refs):
                verdict = '优先核查'
            elif all(x['co_sent'] > 0 for x in refs):
                verdict = '疑似对照'
            else:
                verdict = '一般确认'
            titles = [self.note_text.get(p, {}).get('title', '')
                      for p in self.tag_notes.get(tag, [])[:2]]
            rows.append({'tag': tag, 'n': n, 'refs': refs, 'titles': titles, 'verdict': verdict})

        order = {'优先核查': 0, '一般确认': 1, '疑似对照': 2}
        rows.sort(key=lambda r: (order.get(r['verdict'], 3),
                                 -max(x['ref_n'] for x in r['refs']), r['tag']))
        return rows
