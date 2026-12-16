"""构建向量索引（阶段 2 的可选档）。

产物 `build/vectors_<model>_<dim>.json`：201 个单元 × 1024 维，带文本指纹。
为什么单独一个脚本：
  1. 换 embedding 必须**全量重建**（models.yaml 的 no_mixed_vectors 纪律），
     文件名带模型名与维度，换模型必然写到另一个文件，旧文件不会被复用；
  2. BM25 索引与向量索引生命周期不同：改语义层要重建两者，换 embedding 只重建向量。
     绑在一起会逼你为了换向量去重建 BM25。

日常评测不需要手动跑：`eval/schema_recall.py --backend hybrid` 首次会自动建并落盘。

用法：
    uv run python index/build_vectors.py            # 有缓存且指纹一致则跳过
    uv run python index/build_vectors.py --force    # 强制重算（换模型后必用）
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from adquest.retrieval import build_units, corpus_text, load_schema  # noqa: E402
from adquest.retrieval.embedding import EMBED_DIM, active_embed_model, embed  # noqa: E402
from adquest.retrieval.hybrid import _cache_path  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--force", action="store_true", help="忽略缓存，强制重算")
    ap.add_argument("--model", default=active_embed_model())
    ap.add_argument("--dim", type=int, default=EMBED_DIM)
    args = ap.parse_args()

    units = build_units(load_schema(ROOT))
    texts = corpus_text(units)
    path = _cache_path(args.model, args.dim)

    if path.exists() and not args.force:
        print(f"已存在 {path.relative_to(ROOT)}（{path.stat().st_size / 1024 / 1024:.2f} MB），跳过；换模型或改语义层请加 --force")
        return 0

    import hashlib
    import json

    vectors = embed(texts, model=args.model)
    got_dim = len(vectors[0])
    if got_dim != args.dim:
        print(f"FAIL 维度不符：模型返回 {got_dim}，配置 {args.dim}")
        return 1

    h = hashlib.sha256()
    for t in texts:
        h.update(t.encode("utf-8"))

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "model": args.model,
                "dim": got_dim,
                "fingerprint": h.hexdigest()[:16],
                "vectors": vectors,
            }
        ),
        encoding="utf-8",
    )
    print(f"已写 {path.relative_to(ROOT)}：{len(vectors)} × {got_dim}，{path.stat().st_size / 1024 / 1024:.2f} MB")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
