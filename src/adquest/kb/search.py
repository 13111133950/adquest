"""文档块检索（项目二知识库路径 · 阶段 2）。

复用 `retrieval/bm25.py` 与 `retrieval/embedding.py` 的**实现**，但不复用
`retrieval/hybrid.py` 的 `HybridSearcher` 类——原因不是嫌重，是那个类的构造假设不成立：

  · 它假设 `units` 与 `texts` 等长且一一对应，语料侧成立；
  · 但它在 `search()` 里对**全部**候选做向量点积，而知识库要按 acl 先裁剪——
    越权块不该参与排序。重写一遍排序循环比给旧类打补丁更安全：
    补丁式「先搜后过滤」会让 top-k 里出现空洞（取 10 条过滤掉 3 条，只剩 7 条上下文）。

所以这里自己写四档，共用 `BM25`、`embed`、`rerank` 三个底层函数，不共享检索循环。

## 四档为什么这么排

    1. bm25        —— 零模型基线。字面命中，不调任何外部服务
    2. hybrid      —— BM25 + 向量，RRF 融合（只用排名，不用分数，无需归一化）
    3. hybrid+rr   —— 再叠 bge-reranker-v2-m3 精排
    4. hybrid+rr+q —— 再加 query 改写（由调用方传入改写后的查询列表，本模块融合）

第四档**不在模块内调模型改写**：改写要调 LLM，而这一层是检索，不该有生成能力。
改写结果由阶段 3 的 `answer` 侧传入，这里是纯函数式的「多查询 RRF」。
理由：如果改写放在检索模块里，那么「检索数字变好」就无法判断是改写变好了
还是检索变好了——归因丢了，调优就变成猜。

## 为什么不用「分数加权」融合两路

BM25 分数无界（随文档长度、词频漂移），余弦在 [-1,1]。直接加权要归一化，
而归一化参数会随查询漂移：同一个阈值在短查询上截断，在长查询上不起作用。
RRF 只用排名，无参可调，这也是 `retrieval/hybrid.py` 当初选它的原因，纪律一致。

用法：
    from adquest.kb.search import KBIndex
    idx = KBIndex.load()
    hits = idx.search("结算单什么时候出", mode="hybrid", k=5, acl={"投放"})
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from pathlib import Path

from ..retrieval.bm25 import BM25
from ..retrieval.embedding import embed as _embed
from ..retrieval.embedding import rerank as _rerank

ROOT = Path(__file__).resolve().parents[3]
CORPUS_JSON = ROOT / "build" / "corpus.json"


@dataclass
class Hit:
    chunk_id: str
    score: float          # 该档的排序分（RRF 或 rerank 分）；**不能用来判拒答**
    rank: int
    # 命中的块本身。带上整块而不是只带 id，是因为阶段 3 要立刻拿正文拼上下文，
    # 再回索引查一次只会多一次出错机会（缓存过期、索引重建）。
    chunk: dict
    cos: float = 0.0      # 查询与块的余弦相似度（绝对量，可用于阈值判拒答）

    @property
    def text(self) -> str:
        return self.chunk["text"]

    @property
    def meta(self) -> dict:
        return self.chunk


def _cos(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


class KBIndex:
    """语料块索引。**只索引子块**——父块是生成上下文，不参与检索。

    为什么父块不参与：父块是整篇（约 1000 字），它的向量是全文的平均，
    对任何一个具体问题都只有中等相似度。放进检索池的结果是所有父块挤在中间段，
    把真正命中的子块往下挤。父块靠 `parent_id` 从命中子块反查，不需要自己参与排序。
    """

    def __init__(self, payload: dict, model: str | None = None, vectors: list | None = None):
        self.payload = payload
        all_chunks = payload.get("chunks") or []
        self.by_id = {c["chunk_id"]: c for c in all_chunks}
        # 检索池 = 子块。父块留在 by_id 里供反查上下文。
        self.kids = [c for c in all_chunks if c["level"] == "child"]
        self.texts = [_search_text(c) for c in self.kids]
        self.bm = BM25(self.texts)
        self.model = model
        self._explicit_vectors = vectors
        self._vectors = vectors
        self._qcache: dict[str, list[float]] = {}
        # 精排失败的累计次数。**不是调试信息**：精排一失败就静默退回未精排的顺序，
        # 于是「hybrid+rr」这一档的数字会变成「部分题精排、部分题没精排」的混合体，
        # 而报表上看起来仍是 clean 的一档。2026-12-18 实测踩到过：服务端 400 七次，
        # `hybrid+rr` 的 Recall 从 0.9538 掉到 0.9485，MRR 从 0.9385 掉到 0.9216，
        # 差得不多但方向被带偏（那轮结论差点写成「rerank 收益变大了」）。
        # 评测侧必须读这个计数并在非 0 时拒绝把数字当结论。
        self.rerank_error = ""
        self.rerank_fail = 0

    # ---------------------------------------------------------------- 构造
    @classmethod
    def load(cls, path: Path | None = None, *, with_vectors: bool = True,
             model: str | None = None) -> "KBIndex":
        path = path or CORPUS_JSON
        if not path.exists():
            raise SystemExit(f"缺 {path.relative_to(ROOT).as_posix()}，先跑 "
                             f"`uv run python -m adquest.kb.chunk`")
        payload = json.loads(path.read_text(encoding="utf-8"))
        idx = cls(payload, model=model)
        if with_vectors:
            idx.ensure_vectors()
        return idx

    @property
    def vectors(self) -> list:
        if self._vectors is None:
            return []
        return self._vectors

    def ensure_vectors(self, allow_fail: bool = True, embed_fn=None,
                       build_dir: Path | None = None) -> bool:
        """算/读块向量。失败时**退化为只有 BM25**并把原因记在 `self.vector_error`。

        阶段 6 起改用按块文本哈希的独立缓存（`kb/vectors.py`）：
        不再与 schema 检索共用 `vectors_<model>_<dim>.json` 互相覆盖，
        也支持「只嵌入变更块」的增量构建。缓存路径仍按模型+维度分文件。
        """
        from .vectors import ChunkVectorStore

        self.vector_error = ""
        try:
            store = ChunkVectorStore(model=self.model, build_dir=build_dir)
            vecs, n = store.ensure(self.texts, embed_fn=embed_fn)
            self._vectors = vecs
            self.vector_stats = n
            self.vector_store = store
            return True
        except (SystemExit, RuntimeError, OSError, ValueError) as e:
            self._vectors = []
            self.vector_error = f"{type(e).__name__}: {e}"
            self.vector_stats = {"total": len(self.texts), "reused": 0, "embedded": 0}
            if not allow_fail:
                raise
            return False

    # ---------------------------------------------------------------- 检索
    def _query_vec(self, q: str) -> list[float]:
        if q not in self._qcache:
            self._qcache[q] = _embed([q], model=self.model)[0]
        return self._qcache[q]

    def _vec_rank(self, q: str, pool: list[int]) -> list[int]:
        qv = self._query_vec(q)
        sims = [(_cos(qv, self._vectors[i]), i) for i in pool]
        sims.sort(key=lambda x: (-x[0], x[1]))
        return [i for _, i in sims]

    def allowed(self, acl: set[str] | None) -> list[int]:
        """按权限域裁剪检索池。`acl=None` 表示**不裁剪**（评测与内部调用），
        不是「谁都能看」——空集合才是「谁都不许看」，两者区别见 `search`。
        """
        if acl is None:
            return list(range(len(self.kids)))
        return [i for i, c in enumerate(self.kids) if set(c.get("acl") or []) & acl]

    def search(
        self,
        query: str,
        k: int = 5,
        mode: str = "hybrid",
        acl: set[str] | None = None,
        rrf_k: int = 60,
        rewrites: list[str] | None = None,
        pool_n: int = 50,
    ) -> list[Hit]:
        """四档检索。

        `mode`：
            bm25        只走字面
            hybrid      BM25 + 向量 RRF
            hybrid+rr   在 hybrid 的 top-`pool_n` 上精排
            hybrid+rr+q 用 `rewrites` 做多查询 RRF 后再精排

        `acl`：调用方角色的权限域集合。**越权块在排序前就被拿掉**，
        不是排完再过滤——排完再滤会让 top-k 出现空洞，上下文条数不足，
        且「过滤前的分数」会泄露越权块与查询的相关性。
        """
        pool = self.allowed(acl)
        if not pool:
            return []
        if mode not in ("bm25", "hybrid", "hybrid+rr", "hybrid+rr+q"):
            raise ValueError(f"未知 mode={mode!r}")

        if mode == "bm25":
            return self._bm25(query, pool, k)

        queries = [query]
        if mode == "hybrid+rr+q":
            # 改写是**额外**查询，原查询永远保留。只用改写会把「用户原话里的
            # 关键实体」丢掉——改写模型往往把口语短句扩写成书面长句，
            # 而短句里的产品名/政策名恰恰是最好用的字面锚点。
            queries = [query] + [r for r in (rewrites or []) if r and r != query]

        fused: dict[int, float] = {}
        for qi, q in enumerate(queries):
            # 原查询权重 1.0，改写各 0.5：改写是辅助通道，不该反客为主。
            w = 1.0 if qi == 0 else 0.5
            for rank, i in enumerate(self._bm25_rank(q, pool)):
                fused[i] = fused.get(i, 0.0) + w / (rrf_k + rank + 1)
            if self.vectors:
                for rank, i in enumerate(self._vec_rank(q, pool)):
                    fused[i] = fused.get(i, 0.0) + w / (rrf_k + rank + 1)

        ranked = sorted(fused.items(), key=lambda kv: (-kv[1], kv[0]))

        if mode in ("hybrid+rr", "hybrid+rr+q"):
            ranked = self._rerank(query, ranked[:pool_n]) + ranked[pool_n:]

        # 拒答要用绝对相似度，而排序用的是 RRF 分数。这里只算**前 k 个**的余弦：
        # 全池算一遍等于把向量那一趟重跑，而需要判拒答的只有最终要展示的这几条。
        qv = self._query_vec(query) if self.vectors else None
        return [self._hit(i, s, r, qv) for r, (i, s) in enumerate(ranked[:k], 1)]

    def _bm25_rank(self, q: str, pool: list[int]) -> list[int]:
        scores = self.bm.scores(q)
        return sorted(pool, key=lambda i: (-scores[i], i))

    def _bm25(self, q: str, pool: list[int], k: int) -> list[Hit]:
        out = []
        qv = self._query_vec(q) if self.vectors else None
        for rank, i in enumerate(self._bm25_rank(q, pool)[:k], 1):
            out.append(self._hit(i, -float(rank), rank, qv))
        return out

    def _rerank(self, q: str, ranked: list[tuple[int, float]]) -> list[tuple[int, float]]:
        if not ranked:
            return ranked
        docs = [self.texts[i] for i, _ in ranked]
        try:
            rr = _rerank(q, docs, top_n=len(docs))
        except (SystemExit, RuntimeError, OSError, ValueError) as e:
            # 精排失败不改顺序，也不假装成功。阶段 3 要报「这轮没精排」，
            # 否则把 rerank 失败当成 rerank 无收益，会得出错误结论。
            print(f"  (rerank 跳过：{e})")
            self.rerank_error = f"{type(e).__name__}: {e}"
            self.rerank_fail += 1
            return ranked
        self.rerank_error = ""
        return [(ranked[i][0], float(score)) for i, score in rr]

    def _hit(self, i: int, score: float, rank: int, qv: list[float] | None = None) -> Hit:
        c = self.kids[i]
        cos = 0.0
        if qv is not None and self.vectors:
            cos = _cos(qv, self.vectors[i])
        return Hit(chunk_id=c["chunk_id"], score=score, rank=rank, chunk=c, cos=cos)

    # ---------------------------------------------------------------- 上下文
    def parent_of(self, chunk_id: str) -> dict | None:
        """命中子块 → 父块（生成上下文用）。引用仍指向子块，父块只供阅读。"""
        c = self.by_id.get(chunk_id)
        if not c:
            return None
        return self.by_id.get(c["parent_id"])

    def context(self, hits: list[Hit], max_chars: int = 6000) -> list[dict]:
        """把命中块整理成生成上下文。

        **按父块去重**：同一个父块下命中三个子块时，只保留该父块一次，
        并把命中的子块标出来。三条子块各喂一遍父块，等于同一段文字
        在上下文里出现三次——既浪费预算，又会让模型把重复当强调。
        """
        seen: dict[str, dict] = {}
        used = 0
        for h in hits:
            p = self.parent_of(h.chunk_id) or h.chunk
            pid = p["chunk_id"]
            if pid in seen:
                seen[pid]["matched"].append(h.chunk_id)
                continue
            if used + len(p["text"]) > max_chars and seen:
                break
            used += len(p["text"])
            seen[pid] = {
                "parent_id": pid,
                "doc_id": p["doc_id"],
                "title": p["title"],
                "anchor": p["anchor"],
                "text": p["text"],
                "meta": {k: p.get(k) for k in
                         ("kind", "domain", "authority", "version",
                          "effective_from", "effective_to", "acl")},
                "matched": [h.chunk_id],
                "matched_anchors": [h.chunk["anchor"]],
            }
        return list(seen.values())


def _search_text(c: dict) -> str:
    """块的检索文本：标题 + 小节标题 + 正文。

    标题进检索文本容易漏，漏了会有个很隐蔽的后果：用户问「结算政策怎么规定」，
    正文里全是「本政策」「结算周期」，**没有「政策」这个词的可检索命中位**，
    BM25 只能靠正文里的「结算」勉强拉回。把 `title` 与各节 `section_titles`
    拼在最前面，等于给每块加了一行「这块在讲什么」的自述。
    """
    head = " · ".join([c.get("title") or ""] + [t for t in c.get("section_titles") or []])
    return f"{head}\n{c.get('text') or ''}"
