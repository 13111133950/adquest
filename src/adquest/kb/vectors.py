"""KB 按块向量缓存（阶段 6 / 融合）。

## 为什么 KB 不能继续共用 schema 检索的向量缓存

`retrieval/hybrid.py` 的缓存文件按「模型 + 维度」命名，内部只有**一个整体指纹**
（全部文本拼起来算的 sha）。schema 检索与 KB 索引都调 `load_or_build_vectors`，
共用一个路径 → 两条路交替跑时一次次把对方的缓存覆盖掉，每次都要全量重算；
更糟的是「缓存有效」判断依赖整串指纹，改一篇文档就全量重算。

这里改成 **按块文本 sha256 索引**的缓存：同一模型、同一段文本永远复用，
只有新增/修改的块需要重新嵌入。文件仍带模型名与维度（换模型不会混用向量），
写入走 tmp + `os.replace`（原子切换，半截文件不会成为下游输入）。
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path

from ..retrieval.embedding import EMBED_DIM, active_embed_model, embed as _embed

ROOT = Path(__file__).resolve().parents[3]
BUILD = ROOT / "build"


def text_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def cache_path(model: str, dim: int = EMBED_DIM, build_dir: Path | None = None) -> Path:
    safe = model.replace(":", "-").replace("/", "-")
    return (build_dir or BUILD) / f"kb_vectors_{safe}_{dim}.json"


class ChunkVectorStore:
    """按块文本哈希的向量缓存。

    `vectors`: {"<sha256(text)>": [float,...]}；`meta` 只记模型/维度/更新时间。
    `last_stats`: {"total", "reused", "embedded"} —— 增量测试与日志都读它。
    """

    def __init__(self, model: str | None = None, dim: int = EMBED_DIM,
                 build_dir: Path | None = None):
        self.model = model or active_embed_model()
        self.dim = dim
        self.path = cache_path(self.model, self.dim, build_dir)
        self.vectors: dict[str, list[float]] = {}
        self.last_stats = {"total": 0, "reused": 0, "embedded": 0}
        self._load()

    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        if data.get("model") != self.model or data.get("dim") != self.dim:
            return
        vecs = data.get("vectors")
        if isinstance(vecs, dict):
            self.vectors = {str(k): list(v) for k, v in vecs.items() if isinstance(v, list)}

    def _save_atomic(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        payload = {
            "model": self.model,
            "dim": self.dim,
            "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "vectors": self.vectors,
        }
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.path)

    def ensure(self, texts: list[str], embed_fn=None) -> tuple[list[list[float]], dict]:
        """返回 (与发展顺序一致的向量列表, stats)。只嵌入缓存缺失的文本。"""
        hashes = [text_hash(t) for t in texts]
        missing: list[int] = []
        seen: set[int] = set()
        for i, h in enumerate(hashes):
            if h not in self.vectors and i not in seen:
                # 同样的文本只嵌入一次（缓存按文本哈希去重）
                missing.append(i)
                seen.add(i)
        # 去重后真正要请求的文本
        todo: list[str] = []
        todo_hashes: list[str] = []
        for i in missing:
            h = hashes[i]
            if h not in self.vectors and h not in todo_hashes:
                todo.append(texts[i])
                todo_hashes.append(h)
        embedded = 0
        if todo:
            fn = embed_fn or _embed
            got = fn(todo, model=self.model) if embed_fn is None else embed_fn(todo)
            if len(got) != len(todo):
                raise RuntimeError(f"向量返回条数不符：要 {len(todo)} 得 {len(got)}")
            for h, v in zip(todo_hashes, got):
                self.vectors[h] = list(v)
            embedded = len(todo)
            self._save_atomic()
        out = [self.vectors.get(h, []) for h in hashes]
        self.last_stats = {
            "total": len(texts),
            "reused": len(texts) - embedded,
            "embedded": embedded,
        }
        return out, dict(self.last_stats)
