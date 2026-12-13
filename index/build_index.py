"""构建 Schema 检索索引（阶段 2）。

产物 `build/retrieval_index.json`：检索单元 + BM25 词表统计 + 索引指纹。
不落盘向量：向量由 `index/build_vectors.py` 单独建，因为「换 embedding 必须全量重建」
（config/models.yaml 的 no_mixed_vectors 纪律），两者生命周期不同。

用法：
    uv run python index/build_index.py            # 建 BM25 索引
    uv run python index/build_index.py --stats    # 只看统计，不写盘
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from adquest.retrieval import build_units, corpus_text, load_schema  # noqa: E402
from adquest.retrieval.bm25 import BM25, tokenize  # noqa: E402


def fingerprint(units) -> str:
    h = hashlib.sha256()
    for u in units:
        h.update(f"{u.id}|{u.text}".encode("utf-8"))
    return h.hexdigest()[:16]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--stats", action="store_true", help="只打印统计，不写盘")
    ap.add_argument("--out", default="build/retrieval_index.json")
    args = ap.parse_args()

    schema = load_schema(ROOT)
    units = build_units(schema)
    texts = corpus_text(units)
    bm = BM25(texts)

    n_field = sum(1 for u in units if u.kind == "field")
    n_metric = sum(1 for u in units if u.kind == "metric")
    vocab = len(bm.postings)

    print("=== Schema 索引 ===")
    print(f"单元   : {len(units)}（字段 {n_field} / 指标 {n_metric}）")
    print(f"词表   : {vocab} 个 term（中文 bigram + 单字 + 英文词）")
    print(f"平均长度: {bm.avgdl:.1f} term/单元")
    print(f"指纹   : {fingerprint(units)}")

    if args.stats:
        return 0

    payload = {
        "version": 1,
        "fingerprint": fingerprint(units),
        "backend": "bm25",
        "params": {"k1": bm.k1, "b": bm.b},
        "stats": {"n": bm.n, "avgdl": bm.avgdl, "vocab": vocab},
        "units": [
            {
                "id": u.id,
                "kind": u.kind,
                "name": u.name,
                "cn": u.cn,
                "table": u.table,
                "text": u.text,
                **u.extra,
            }
            for u in units
        ],
    }
    out = ROOT / args.out
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"已写 {out.relative_to(ROOT)}（{out.stat().st_size / 1024:.1f} KB）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
