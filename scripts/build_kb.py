#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""知识库索引构建 / 增量更新 / 回滚（项目二知识库路径 · 阶段 6）。

## 为什么要增量，以及「增量」到底省了什么

切块本身是毫秒级，真正花钱慢的是**向量化**。所以增量的两个层次分开记：
  · 文档层：只重切变更文档的 chunks（未变更文档原样复用上一版 chunks）
  · 向量层：按**块文本 sha256** 缓存（kb/vectors.py），只有新文本才调嵌入
改 1 篇文档 → `rebuilt_docs` 只列那 1 篇；`embedded` 只增新增/改动的块。
全量重切永远是基线：`--full` 与增量结果必须指纹一致（`verify` 可验）。

## 原子切换与回滚

每次构建写 `build/kb_history/corpus_v<N>.json` 快照，再原子替换 `build/corpus.json`；
`--rollback` 把上一版（或指定版本）快照恢复到 `corpus.json`，不删历史。
缩略日志 `build/kb_changelog.jsonl` 记每次 build / rollback 的时间、版本、变更文件列表、
嵌入块数与指纹——「只重算了一篇」不是口头声明，日志与统计都查得到。

用法：
    uv run python scripts/build_kb.py                 # 增量构建（含向量）
    uv run python scripts/build_kb.py --full          # 全量重切（基线）
    uv run python scripts/build_kb.py --no-vectors    # 只切块，不调向量
    uv run python scripts/build_kb.py --rollback      # 回到上一版
    uv run python scripts/build_kb.py --rollback --to-version 1
    uv run python scripts/build_kb.py --check         # 增量 vs 全量一致性校验
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from adquest.kb import chunk as C  # noqa: E402
from adquest.kb.search import KBIndex  # noqa: E402
from adquest.kb.vectors import ChunkVectorStore  # noqa: E402
from adquest.retrieval.embedding import active_embed_model  # noqa: E402

BUILD = ROOT / "build"
CHANGELOG = "kb_changelog.jsonl"
HISTORY = "kb_history"


def _sha256_file(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def doc_snapshot(corpus: Path) -> dict[str, dict]:
    """doc_id → {sha, source_path}；按文件路径排序保证稳定顺序。"""
    out: dict[str, dict] = {}
    for p in C.corpus_files(corpus):
        fm, _ = C.split_front_matter(p)
        doc_id = str(fm.get("doc_id") or p.stem)
        try:
            rel = p.relative_to(ROOT).as_posix()
        except ValueError:
            rel = p.as_posix()
        out[doc_id] = {"sha": _sha256_file(p), "source_path": rel}
    return out


def _fingerprint(chunks: list[dict]) -> str:
    h = hashlib.sha256()
    for c in chunks:
        h.update(f"{c['chunk_id']}\x00{c['text']}\x00".encode("utf-8"))
    return h.hexdigest()[:16]


def _chunk_dict(c) -> dict:
    return c.__dict__.copy() if hasattr(c, "__dict__") and not isinstance(c, dict) else dict(c)


def _stats(chunks: list[dict]) -> dict:
    objs = [C.Chunk(**{k: v for k, v in c.items()}) for c in chunks]
    return C.stats(objs)


def _write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _log(build_dir: Path, rec: dict) -> None:
    line = json.dumps({"ts": time.strftime("%Y-%m-%d %H:%M:%S"), **rec},
                      ensure_ascii=False, default=str)
    p = build_dir / CHANGELOG
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")


def _load_prev(build_dir: Path) -> dict | None:
    p = build_dir / "corpus.json"
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def build_incremental(
    corpus: Path | None = None,
    build_dir: Path | None = None,
    *,
    full: bool = False,
    update_vectors: bool = True,
    embed_fn=None,
    quiet: bool = False,
) -> dict:
    """构建/增量更新 corpus.json。返回摘要（含版本、diff、嵌入统计、指纹）。"""
    corpus = corpus or C.CORPUS
    build_dir = Path(build_dir or BUILD)
    build_dir.mkdir(parents=True, exist_ok=True)
    cur = doc_snapshot(corpus)
    prev = _load_prev(build_dir)
    prev_chunks = (prev or {}).get("chunks") or []
    prev_hashes = {d: (v or {}).get("sha") for d, v in ((prev or {}).get("doc_hashes") or {}).items()}
    prev_index_version = int((prev or {}).get("index_version") or 0)

    added = [d for d in cur if d not in prev_hashes]
    modified = [d for d in cur if d in prev_hashes and cur[d]["sha"] != prev_hashes[d]]
    removed = [d for d in prev_hashes if d not in cur]
    if full or prev is None:
        changed = set(cur)
        # 全量重建在日志里用 rebuilt_docs 区分「全量」，不完全等同于业务上的 added
        rebuilt = sorted(cur)
        action_mode = "full"
    else:
        changed = set(added) | set(modified)
        rebuilt = sorted(changed)
        action_mode = "incremental"

    new_chunks: list[dict] = []
    warns: list[str] = []
    if changed:
        got, warns = C.build(corpus, only=changed)
        new_chunks = [_chunk_dict(c) for c in got]

    # 未变更文档的块复用上一版（保持确定性顺序：按当前语料文件顺序）
    by_doc: dict[str, list[dict]] = {}
    for c in prev_chunks:
        if c.get("doc_id") in cur and c.get("doc_id") not in changed:
            by_doc.setdefault(c["doc_id"], []).append(c)
    for c in new_chunks:
        by_doc.setdefault(c["doc_id"], []).append(c)
    chunks: list[dict] = []
    for d in cur:
        chunks.extend(by_doc.get(d, []))

    fp = _fingerprint(chunks)
    index_version = (prev_index_version + 1) if prev else 1
    payload = {
        "version": 1,
        "index_version": index_version,
        "fingerprint": fp,
        "child_range": [C.CHILD_MIN, C.CHILD_MAX],
        "built_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "stats": _stats(chunks),
        "doc_hashes": {d: cur[d] for d in cur},
        "chunks": chunks,
    }

    # 向量：按块文本哈希缓存，只嵌入新增/变更块
    vec_info: dict = {}
    if update_vectors:
        try:
            model = active_embed_model()
            idx = KBIndex(payload, model=model)
            store = ChunkVectorStore(model=model, build_dir=build_dir)
            _, st = store.ensure(idx.texts, embed_fn=embed_fn)
            vec_info = {"model": model, **st, "cache": str(store.path.name)}
        except (SystemExit, RuntimeError, OSError, ValueError) as e:
            vec_info = {"error": f"{type(e).__name__}: {e}"}
    else:
        vec_info = {"skipped": True}

    # 历史快照 + 原子切换
    hist = build_dir / HISTORY
    hist.mkdir(parents=True, exist_ok=True)
    snap = hist / f"corpus_v{index_version}.json"
    snap.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    _write_atomic(build_dir / "corpus.json",
                  json.dumps(payload, ensure_ascii=False, indent=1))

    rec = {
        "action": action_mode,
        "index_version": index_version,
        "fingerprint": fp,
        "added": added,
        "modified": modified,
        "removed": removed,
        "rebuilt_docs": rebuilt,
        "chunks": len(chunks),
        "vectors": vec_info,
    }
    _log(build_dir, rec)
    if not quiet:
        print(f"[build_kb] {action_mode} · v{index_version} · 文档 {len(cur)} · 块 {len(chunks)} · "
              f"fingerprint {fp}")
        print(f"  added={added} modified={modified} removed={removed}")
        print(f"  rebuilt_docs={rebuilt} vectors={vec_info}")
        for w in warns:
            print(f"  (告警) {w}")
    return {"payload": payload, "rebuilt_docs": rebuilt, "added": added,
            "modified": modified, "removed": removed, "vectors": vec_info,
            "warns": warns, "index_version": index_version, "fingerprint": fp,
            "chunks": len(chunks)}


def rollback(build_dir: Path | None = None, to_version: int | None = None) -> dict:
    """把指定（默认上一版）快照恢复到 corpus.json，并记 changelog。"""
    build_dir = Path(build_dir or BUILD)
    cur = _load_prev(build_dir)
    if cur is None:
        raise SystemExit("没有 build/corpus.json，无可回滚")
    cur_ver = int(cur.get("index_version") or 0)
    hist = build_dir / HISTORY
    snaps = sorted(hist.glob("corpus_v*.json"),
                   key=lambda p: int(p.stem.replace("corpus_v", ""))) if hist.exists() else []
    cands = [p for p in snaps if int(p.stem.replace("corpus_v", "")) < cur_ver]
    if to_version is not None:
        target = hist / f"corpus_v{to_version}.json"
        if not target.exists():
            raise SystemExit(f"找不到快照 {target.name}")
    else:
        if not cands:
            raise SystemExit("没有更早的版本快照可回滚")
        target = cands[-1]
    payload = json.loads(target.read_text(encoding="utf-8"))
    _write_atomic(build_dir / "corpus.json",
                  json.dumps(payload, ensure_ascii=False, indent=1))
    rec = {
        "action": "rollback",
        "from_version": cur_ver,
        "to_version": int(payload.get("index_version") or 0),
        "fingerprint": payload.get("fingerprint"),
        "target": target.name,
    }
    _log(build_dir, rec)
    print(f"[build_kb] rollback v{cur_ver} → v{payload.get('index_version')} · "
          f"fingerprint {payload.get('fingerprint')} · {target.name}")
    return rec


def verify_incremental(corpus: Path | None = None,
                       build_dir: Path | None = None) -> dict:
    """当前 corpus.json 与「同一语料全量重建」逐块对比（抽样等价的强版：全量比）。"""
    corpus = corpus or C.CORPUS
    build_dir = Path(build_dir or BUILD)
    cur = _load_prev(build_dir)
    if cur is None:
        raise SystemExit("没有 build/corpus.json")
    with tempfile.TemporaryDirectory() as td:
        full = build_incremental(corpus, Path(td), full=True,
                                 update_vectors=False, quiet=True)
    same_fp = full["payload"]["fingerprint"] == cur.get("fingerprint")
    same_chunks = full["payload"]["chunks"] == cur.get("chunks")
    out = {"same_fingerprint": same_fp, "same_chunks": same_chunks,
           "incremental_fp": cur.get("fingerprint"),
           "full_fp": full["payload"]["fingerprint"]}
    if not (same_fp and same_chunks):
        print(f"[build_kb] 校验失败：{out}")
        raise SystemExit(1)
    print(f"[build_kb] 校验通过：增量产物与全量重建逐块一致（fingerprint {cur.get('fingerprint')}）")
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description="知识库索引增量构建 / 回滚")
    ap.add_argument("--corpus", default="", help="语料目录（默认 corpus/）")
    ap.add_argument("--build-dir", default="", help="产物目录（默认 build/）")
    ap.add_argument("--full", action="store_true", help="全量重切（忽略上一版）")
    ap.add_argument("--no-vectors", action="store_true", help="不更新向量缓存")
    ap.add_argument("--rollback", action="store_true", help="回滚到上一版快照")
    ap.add_argument("--to-version", type=int, default=None, help="回滚到指定 index_version")
    ap.add_argument("--check", action="store_true", help="校验增量产物与全量重建一致")
    args = ap.parse_args()
    corpus = Path(args.corpus) if args.corpus else C.CORPUS
    build_dir = Path(args.build_dir) if args.build_dir else BUILD

    if args.rollback:
        rollback(build_dir, args.to_version)
        return 0
    build_incremental(corpus, build_dir, full=args.full,
                      update_vectors=not args.no_vectors)
    if args.check:
        verify_incremental(corpus, build_dir)
    return 0


if __name__ == "__main__":
    sys.exit(main())
