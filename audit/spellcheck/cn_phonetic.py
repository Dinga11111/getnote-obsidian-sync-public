"""方案二第2步：中文拼音同音通道 + 近似音通道。

设计原则：
  1. 精确同音（py）优先；近似音（loose_py）降级，仅在精确同音未命中时启用。
  2. 只差一个字（len(diff)==1），且拼音音节数 == 字符数（aligned）。
  3. 正文证据门槛：参照命中 >= 2 且明显多于候选标签自身命中。
  4. 同音词绝大多数是合法近义/对照词（日漫/国漫、闭源/开源），本通道只产出
     「同音线索」，不是错别字结论。每条附研判标签，必须人工语义审核。
  5. 混淆规则来自 phonetic_confusion.json，可持续迭代。
  6. 本模块只产出候选，不修改任何笔记。
"""
import collections
import json
import pathlib
import re

from pypinyin import lazy_pinyin, Style

CN_RE = re.compile(r'[\u4e00-\u9fff]')


def py(s):
    """标准普通话拼音（不带声调）"""
    return tuple(lazy_pinyin(s, style=Style.NORMAL))


def aligned(s):
    """拼音音节数 == 字符数，保证逐字对齐"""
    return len(py(s)) == len(s)


class PhoneticChecker:
    def __init__(self, counts, tag_notes, note_text, confusion_cfg, min_ref_count=3, general_zh=None):
        self.counts = counts
        self.tag_notes = tag_notes
        self.note_text = note_text
        self.cfg = confusion_cfg
        self.min_ref_count = min_ref_count
        self.general_zh = general_zh or set()
        self.rules = confusion_cfg.get('rules', [])
        self._py_cache = {}
        self._loose_cache = {}
        self._build_index()

    def _p(self, tag):
        if tag not in self._py_cache:
            self._py_cache[tag] = py(tag)
        return self._py_cache[tag]

    def _loose(self, tag):
        """近似音：对标准拼音依次应用混淆规则，做归一化折叠。"""
        if tag not in self._loose_cache:
            out = []
            for syllable in self._p(tag):
                s = syllable
                for rule in self.rules:
                    for a, b in rule.get('pairs', []):
                        s = s.replace(a, b)
                out.append(s)
            self._loose_cache[tag] = tuple(out)
        return self._loose_cache[tag]

    def _build_index(self):
        """为高频中文标签建索引：按 (长度, 位置, 拼音) 归组，分别建精确和近似两套。"""
        self.exact_mask = collections.defaultdict(list)
        self.loose_mask = collections.defaultdict(list)
        for tag, n in self.counts.items():
            if n < self.min_ref_count or not CN_RE.search(tag):
                continue
            if len(tag) > 14 or not aligned(tag):
                continue
            pt = self._p(tag)
            lt = self._loose(tag)
            L = len(tag)
            for i in range(L):
                if CN_RE.match(tag[i]):
                    self.exact_mask[(L, i, pt[i])].append((tag, n, pt))
                    self.loose_mask[(L, i, lt[i])].append((tag, n, lt))

    def _body_evidence(self, tag, ref):
        """返回 (参照命中次数, 现标签自身命中次数, 同句共现次数)。

        同句共现是「对照论述」的强信号：日漫/国漫、公域/私域、闭源/开源
        这类合法对照词会在同一句中同时出现，不能判为错别字。
        """
        ref_hits = 0
        self_hits = 0
        co_sent = 0
        core = re.split(r'[（(]', ref)[0]
        for p in self.tag_notes.get(tag, [])[:3]:
            body = self.note_text.get(p, {}).get('body', '')
            title = self.note_text.get(p, {}).get('title', '')
            ref_hits += body.count(ref) + body.count(core) + title.count(ref)
            self_hits += body.count(tag) + title.count(tag)
            blob = body + '\n' + title
            for sent in re.split(r'[。！？\n；;]', blob):
                if tag in sent and core in sent:
                    co_sent += 1
        return ref_hits, self_hits, co_sent

    def check(self, max_note_count=2):
        """返回 (exact_candidates, near_candidates)。"""
        exact, near = [], []
        for tag, n in self.counts.items():
            if n > max_note_count or not CN_RE.search(tag) or len(tag) > 14 or not aligned(tag):
                continue
            # 合法通用词直接跳过：「爱国」「商法」「飞机」「德国」都在 jieba 词表，
            # 不能因为正文提到「中国」「刑法」「经济」就判成错别字。
            if tag in self.general_zh:
                continue
            pt = self._p(tag)
            lt = self._loose(tag)
            L = len(tag)
            exact_hits = {}
            near_hits = {}

            # 精确同音通道
            for i in range(L):
                if not CN_RE.match(tag[i]):
                    continue
                for ref, rn, pr in self.exact_mask.get((L, i, pt[i]), []):
                    if ref == tag or rn <= n:
                        continue
                    diff = [j for j in range(L) if pt[j] != pr[j]]
                    if len(diff) == 1 and CN_RE.match(ref[diff[0]]):
                        exact_hits[ref] = rn

            if exact_hits:
                best = sorted(exact_hits.items(), key=lambda x: -x[1])[:4]
                row = self._make_row(tag, n, best, channel='exact')
                # 正文证据门槛：参照标签必须在正文/标题实际出现，否则是「德国/美国」这类合法词误配
                row['refs'] = [r for r in row['refs']
                               if r['ref_hits'] >= 2 and r['ref_hits'] > r['self_hits']]
                if row['refs']:
                    exact.append(row)
                    continue  # 精确同音命中则不再走近似音，避免重复

            # 近似音通道（仅精确未命中时）
            for i in range(L):
                if not CN_RE.match(tag[i]):
                    continue
                for ref, rn, lr in self.loose_mask.get((L, i, lt[i]), []):
                    if ref == tag or rn <= n:
                        continue
                    diff = [j for j in range(L) if lt[j] != lr[j]]
                    if len(diff) != 1 or not CN_RE.match(ref[diff[0]]):
                        continue
                    # 近似音要求：该位置标准拼音不同（否则就是精确同音，已被上面拦掉）
                    if pt[diff[0]] == self._p(ref)[diff[0]]:
                        continue
                    near_hits[ref] = rn

            if near_hits:
                best = sorted(near_hits.items(), key=lambda x: -x[1])[:4]
                # 正文证据门槛：至少一个参照在正文命中
                row = self._make_row(tag, n, best, channel='near')
                # 正文证据门槛：至少一个参照在正文命中
                row['refs'] = [r for r in row['refs']
                               if r['ref_hits'] >= 2 and r['ref_hits'] > r['self_hits']]
                if row['refs']:
                    near.append(row)

        verdict_order = {'优先核查': 0, '一般确认': 1, '疑似对照': 2}
        def key(r):
            return (verdict_order.get(r['verdict'], 3),
                    -max(x['ref_n'] for x in r['refs']), r['tag'])
        exact.sort(key=key)
        near.sort(key=key)
        return exact, near

    def _make_row(self, tag, n, best, channel):
        refs = []
        for ref, rn in best:
            pr = self._p(ref)
            lr = self._loose(ref)
            pt, lt = self._p(tag), self._loose(tag)
            if channel == 'exact':
                diff = [tag[j] + '→' + ref[j] for j in range(len(tag)) if pt[j] != pr[j]]
            else:
                diff = [tag[j] + '→' + ref[j] for j in range(len(tag)) if lt[j] != lr[j]]
            ref_hits, self_hits, co_sent = self._body_evidence(tag, ref)
            refs.append({
                'ref': ref, 'ref_n': rn, 'diff': diff,
                'ref_hits': ref_hits, 'self_hits': self_hits,
                'co_sent': co_sent,
                'channel': channel,
            })
        if any(x['ref_hits'] >= 3 and x['self_hits'] <= 1 and x['co_sent'] == 0 for x in refs):
            verdict = '优先核查'
        elif all(x['co_sent'] > 0 for x in refs):
            verdict = '疑似对照'
        else:
            verdict = '一般确认'
        paths = self.tag_notes.get(tag, [])
        titles = [self.note_text.get(p, {}).get('title', '') for p in paths[:2]]
        return {'tag': tag, 'n': n, 'channel': channel, 'refs': refs,
                'titles': titles, 'verdict': verdict}
