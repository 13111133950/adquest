"""混合检索：BM25 + 向量 → RRF 融合 →（可选）bge-reranker-v2-m3 精排。

为什么用 RRF 而不是分数加权：
  BM25 分数无界、余弦在 [-1,1]，直接加权需要归一化，而归一化参数会随查询漂移。
  RRF 只用排名，稳健、无需调参，业界默认。

三档（对应阶段 2 的三组对照数）：
  1. bm25       —— 零模型基线
  2. hybrid     —— BM25 + 向量，RRF 融合
  3. hybrid+rr  —— 再叠 bge-reranker-v2-m3 精排（只在缺口仍大时开，多一个外部依赖）

向量缓存文件名带模型名与维度：换模型必然换文件，符合 no_mixed_vectors 纪律。
"""

from __future__ import annotations

import json
import math
import os
from pathlib import Path

from .bm25 import BM25
from .embedding import EMBED_DIM, active_embed_model, embed, rerank as rerank_docs

ROOT = Path(__file__).resolve().parents[3]


def _cache_path(model: str, dim: int) -> Path:
    safe = model.replace(":", "-").replace("/", "-")
    return ROOT / "build" / f"vectors_{safe}_{dim}.json"


def load_or_build_vectors(texts: list[str], model: str | None = None, dim: int = EMBED_DIM):
    """有缓存读缓存，无缓存现算并落盘。缓存以文本内容指纹校验。"""
    import hashlib

    model = model or active_embed_model()
    h = hashlib.sha256()
    for t in texts:
        h.update(t.encode("utf-8"))
    fp = h.hexdigest()[:16]

    path = _cache_path(model, dim)
    if path.exists():
        cached = json.loads(path.read_text(encoding="utf-8"))
        if cached.get("fingerprint") == fp and len(cached.get("vectors", [])) == len(texts):
            return cached["vectors"]

    vectors = embed(texts, model=model)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"model": model, "dim": dim, "fingerprint": fp, "vectors": vectors}),
        encoding="utf-8",
    )
    return vectors


def _cos(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


class HybridSearcher:
    def __init__(self, units, texts: list[str], model: str | None = None,
                 vectors: list | None = None):
        """`vectors` 显式传入时不再读缓存 / 不调向量服务。

        给服务化用：容器里没有 ollama 也没有 `build/` 缓存，此时传 `[]` 就是
        「只有 BM25」。**退化了要说出来**——`/api/health` 会报 `bm25-only`，
        因为混合检索与纯 BM25 在阶段 2 是 0.991 vs 0.955 的召回差，
        一次「找不到表」若被当成模型不行，后面的判断就全错了。
        """
        self.units = units
        self.texts = texts
        self.bm = BM25(texts)
        self.model = model or active_embed_model()
        if vectors is None:
            vectors = load_or_build_vectors(texts, model=model)
        self.vectors = vectors
        self._qcache: dict[str, list[float]] = {}

    def _query_vec(self, query: str) -> list[float]:
        if query not in self._qcache:
            self._qcache[query] = embed([query], model=self.model)[0]
        return self._qcache[query]

    def _vec_rank(self, query: str) -> list[int]:
        qv = self._query_vec(query)
        sims = [(_cos(qv, v), i) for i, v in enumerate(self.vectors)]
        sims.sort(key=lambda x: (-x[0], x[1]))
        return [i for _, i in sims]

    def search(
        self,
        query: str,
        n: int = 20,
        rrf_k: int = 60,
        w_bm: float = 1.0,
        w_vec: float = 1.0,
        rerank: bool = False,
    ):
        bm_scores = self.bm.scores(query)
        bm_rank = sorted(range(len(self.units)), key=lambda i: (-bm_scores[i], i))

        fused: dict[int, float] = {}
        for rank, idx in enumerate(bm_rank):
            fused[idx] = fused.get(idx, 0.0) + w_bm / (rrf_k + rank + 1)
        # w_vec=0 时完全不碰向量：这样才能在没有 ollama 的环境里跑纯 BM25
        # （离线自测、CI、别人的机器）。否则「跑个守卫」会先要求起一个 embedding 服务。
        # `self.vectors` 为空（显式传入 []）同理：按 BM25 走，不静默报错也不假装混合。
        if w_vec > 0 and self.vectors:
            for rank, idx in enumerate(self._vec_rank(query)):
                fused[idx] = fused.get(idx, 0.0) + w_vec / (rrf_k + rank + 1)

        ranked = sorted(fused.items(), key=lambda kv: (-kv[1], kv[0]))[:n]

        if rerank and ranked:
            docs = [self.texts[i] for i, _ in ranked]
            try:
                rr = rerank_docs(query, docs, top_n=len(docs))
                # rerank 只改顺序，分数用它自己的，便于观察相关度分布
                return [(ranked[i][0], score) for i, score in rr]
            except SystemExit as e:
                print(f"  (rerank 跳过：{e})")
        return ranked
