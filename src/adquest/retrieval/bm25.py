"""零模型基线：中文 bigram + 单字 BM25。

为什么先做这个（而不是直接上向量）：
  向量分数低时分不清「模型不行」还是「字段描述不行」，诊断信息会被丢掉。
  BM25 只吃字面，召回不上就说明语义层的别名/中文名写得不够，先修语义层。

分词策略（不引入 jieba，保持零依赖、可复现）：
  - 中文连续片段 → bigram；长度 1 的片段保留单字
  - 英文/数字 → 整词，并额外按 `_` 切子词（`ad_cost` 同时索引 ad / cost）
  - 单字只在两字词之外补充，查询侧给低权重（0.2），避免噪声主导排序
"""

from __future__ import annotations

import math
import re
from collections import Counter

CJK = r"\u4e00-\u9fff"
TOKEN_RE = re.compile(rf"[{CJK}]+|[A-Za-z0-9_]+")

# 只用于单字通道的停用字；两字词不做停用（「消耗」「曝光」本身有信息）
STOP_CHARS = set("的了是在和与个这那么呢吗呀吧啊我你他她它们把给对按上下中里就都也很还")


def normalize(s: str) -> str:
    # 全角 → 半角（数字与字母），统一小写
    out = []
    for ch in s:
        code = ord(ch)
        if 0xFF01 <= code <= 0xFF5E:
            ch = chr(code - 0xFEE0)
        out.append(ch.lower())
    return "".join(out)


def tokenize(text: str) -> tuple[list[str], list[str]]:
    """返回 (两字词/英文词, 单字)。"""
    text = normalize(text)
    grams: list[str] = []
    singles: list[str] = []
    for m in TOKEN_RE.finditer(text):
        tok = m.group(0)
        if re.fullmatch(rf"[{CJK}]+", tok):
            if len(tok) == 1:
                if tok not in STOP_CHARS:
                    singles.append(tok)
                continue
            grams.extend(tok[i : i + 2] for i in range(len(tok) - 1))
            singles.extend(ch for ch in tok if ch not in STOP_CHARS)
        else:
            grams.append(tok)
            # ad_cost → ad, cost；数字串不切
            if "_" in tok:
                grams.extend(p for p in tok.split("_") if p)
    return grams, singles


class BM25:
    def __init__(self, docs: list[str], k1: float = 1.2, b: float = 0.75):
        self.k1, self.b = k1, b
        self.n = len(docs)
        self.postings: dict[str, dict[int, int]] = {}
        self.doc_len: list[int] = []
        self._build(docs)
        self.avgdl = sum(self.doc_len) / max(self.n, 1)

    def _build(self, docs: list[str]) -> None:
        for i, doc in enumerate(docs):
            grams, singles = tokenize(doc)
            terms = Counter(grams) + Counter(singles)
            self.doc_len.append(sum(terms.values()))
            for t, tf in terms.items():
                self.postings.setdefault(t, {})[i] = tf

    def idf(self, term: str) -> float:
        df = len(self.postings.get(term, {}))
        if df == 0:
            return 0.0
        return math.log(1 + (self.n - df + 0.5) / (df + 0.5))

    def scores(self, query: str, w_gram: float = 1.0, w_single: float = 0.2) -> list[float]:
        grams, singles = tokenize(query)
        weighted: dict[str, float] = {}
        for t in grams:
            weighted[t] = max(weighted.get(t, 0.0), w_gram)
        for t in singles:
            weighted.setdefault(t, w_single)

        out = [0.0] * self.n
        for term, w in weighted.items():
            posting = self.postings.get(term)
            if not posting:
                continue
            idf = self.idf(term)
            for i, tf in posting.items():
                dl = self.doc_len[i]
                denom = tf + self.k1 * (1 - self.b + self.b * dl / self.avgdl)
                out[i] += w * idf * tf * (self.k1 + 1) / denom
        return out

    def top_k(self, query: str, k: int = 5) -> list[tuple[int, float]]:
        sc = self.scores(query)
        order = sorted(range(self.n), key=lambda i: (-sc[i], i))[:k]
        return [(i, sc[i]) for i in order]
