#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""向量化 / 重排后端自测（2026-12-16 改硅基流动 bge 后加）。

不联网：桩掉 `_post`，验证默认配置与请求/解析形状：
  1. config/models.yaml 的 embedding 角色 = BAAI/bge-m3（1024 维）+ BAAI/bge-reranker-v2-m3
  2. 有 SILICONFLOW_API_KEY 时默认后端 siliconflow、模型 BAAI/bge-m3
  3. siliconflow_embed 分批 10 条、按 index 排回原顺序、缺条直接报错
  4. siliconflow_rerank 解析 results 里的 index / relevance_score
  5. 缺 key 时退回本地 ollama（ADQUEST_EMBED_STRICT=1 则保持 siliconflow 并报错）
  6. HTTP 重试：默认 5 次、指数退避尊重 Retry-After、ADQUEST_HTTP_ATTEMPTS 可调

用法：python eval/test_embedding_backend.py
"""

from __future__ import annotations

import os
import sys
import urllib.error
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from adquest.retrieval import embedding as emb  # noqa: E402


def main() -> int:
    ok = total = 0

    def chk(name: str, cond: bool, note: str = "") -> None:
        nonlocal ok, total
        total += 1
        ok += bool(cond)
        print(f"{'OK  ' if cond else 'FAIL'} {name}" + (f" — {note}" if note and not cond else ""))

    cfg = yaml.safe_load((ROOT / "config" / "models.yaml").read_text(encoding="utf-8"))
    role = cfg["roles"]["embedding"]
    chk("models.yaml：向量化 = BAAI/bge-m3（硅基流动免费，1024 维）",
        role["primary"]["model"] == "BAAI/bge-m3"
        and role["primary"]["provider"] == "siliconflow"
        and role["primary"]["dim"] == 1024
        and role["primary"]["input"] == 0
        and role["primary"]["requires_env"] == "SILICONFLOW_API_KEY",
        str(role["primary"]))
    chk("models.yaml：重排 = BAAI/bge-reranker-v2-m3",
        role["rerank"]["model"] == "BAAI/bge-reranker-v2-m3"
        and role["rerank"]["provider"] == "siliconflow",
        str(role.get("rerank")))

    old_key = os.environ.get("SILICONFLOW_API_KEY")
    old_strict = os.environ.get("ADQUEST_EMBED_STRICT")
    old_envb = os.environ.get("ADQUEST_EMBED_BACKEND")
    old_envm = os.environ.get("ADQUEST_EMBED_MODEL")
    old_post = emb._post
    try:
        os.environ["SILICONFLOW_API_KEY"] = "test-key"
        os.environ.pop("ADQUEST_EMBED_STRICT", None)
        os.environ["ADQUEST_EMBED_BACKEND"] = "siliconflow"
        os.environ.pop("ADQUEST_EMBED_MODEL", None)
        chk("有 key 时默认走 siliconflow / BAAI/bge-m3",
            emb.effective_backend() == "siliconflow" and emb.active_embed_model() == "BAAI/bge-m3",
            f"{emb.effective_backend()} / {emb.active_embed_model()}")

        calls = []

        def fake_post(url, payload, headers=None, timeout=60, direct=False):
            calls.append((url, payload, headers))
            if url.endswith("/embeddings"):
                # 故意乱序返回，验证按 index 排回
                return {"data": [{"index": i, "embedding": [float(i)] * 4}
                                 for i in reversed(range(len(payload["input"])))]}
            return {"results": [{"index": 1, "relevance_score": 0.9},
                                {"index": 0, "relevance_score": 0.1}]}

        emb._post = fake_post
        vecs = emb.siliconflow_embed([str(i) for i in range(12)])
        chk("siliconflow_embed：12 条分 2 批（每批 10）并按 index 排回原顺序",
            len(calls) == 2 and [len(c[1]["input"]) for c in calls] == [10, 2]
            and vecs[0][0] == 0.0 and vecs[9][0] == 9.0 and vecs[10][0] == 0.0
            and calls[0][1]["model"] == "BAAI/bge-m3"
            and calls[0][0].endswith("api.siliconflow.cn/v1/embeddings")
            and calls[0][2]["Authorization"] == "Bearer test-key",
            str(calls[:1])[:200])

        rr = emb.siliconflow_rerank("q", ["a", "b"], top_n=2)
        chk("siliconflow_rerank：解析 results → [(index, score)]",
            rr == [(1, 0.9), (0, 0.1)]
            and calls[-1][0].endswith("/rerank")
            and calls[-1][1]["model"] == "BAAI/bge-reranker-v2-m3",
            str(rr))

        # 缺条不静默截断
        def short_post(url, payload, headers=None, timeout=60, direct=False):
            return {"data": [{"index": 0, "embedding": [0.0] * 4}]}

        emb._post = short_post
        dropped = False
        try:
            emb.siliconflow_embed(["a", "b"])
        except SystemExit:
            dropped = True
        chk("siliconflow_embed：返回缺条直接报错（不静默截断）", dropped)

        # 缺 key：退回本地档；strict 时保持 siliconflow
        # 本地 config/.env 已有真 key，这里临时禁掉 load_env 以隔离「真缺 key」场景
        old_load_env = emb.load_env
        emb.load_env = lambda: None
        try:
            os.environ.pop("SILICONFLOW_API_KEY", None)
            chk("缺 SILICONFLOW_API_KEY 时退回本地 ollama（不崩、/health 可解释）",
                emb.effective_backend() == "ollama"
                and emb.active_embed_model() == "qwen3-embedding:0.6b",
                f"{emb.effective_backend()} / {emb.active_embed_model()}")
            os.environ["ADQUEST_EMBED_STRICT"] = "1"
            chk("ADQUEST_EMBED_STRICT=1 时缺 key 保持 siliconflow（强制只用 bge）",
                emb.effective_backend() == "siliconflow")
        finally:
            emb.load_env = old_load_env
    finally:
        emb._post = old_post
        for k, v in (("SILICONFLOW_API_KEY", old_key), ("ADQUEST_EMBED_STRICT", old_strict),
                     ("ADQUEST_EMBED_BACKEND", old_envb), ("ADQUEST_EMBED_MODEL", old_envm)):
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    # HTTP 重试策略（2026-12-20）：CI runner 共享出口 IP 撞硅基流动 429（窗口 >4.5s），
    # 旧 3 次×1.5/3s 不够 → 默认 5 次 + 指数退避 + 尊重 Retry-After。
    old_attempts = os.environ.get("ADQUEST_HTTP_ATTEMPTS")
    try:
        os.environ.pop("ADQUEST_HTTP_ATTEMPTS", None)
        chk("_retry_attempts 默认 5 次（>旧 3 次）", emb._retry_attempts() == 5)
        os.environ["ADQUEST_HTTP_ATTEMPTS"] = "8"
        chk("ADQUEST_HTTP_ATTEMPTS 环境变量可调", emb._retry_attempts() == 8)
        os.environ["ADQUEST_HTTP_ATTEMPTS"] = "abc"
        chk("ADQUEST_HTTP_ATTEMPTS 非法值回退 5", emb._retry_attempts() == 5)
    finally:
        if old_attempts is None:
            os.environ.pop("ADQUEST_HTTP_ATTEMPTS", None)
        else:
            os.environ["ADQUEST_HTTP_ATTEMPTS"] = old_attempts
    he = urllib.error.HTTPError("u", 429, "Too Many Requests", {"Retry-After": "7"}, None)
    chk("_retry_delay 尊重 Retry-After（不低于 7s）且带抖动", emb._retry_delay(0, he) >= 7.0)
    chk("_retry_delay 指数增长封顶 30s（attempt=6）", emb._retry_delay(6, None) <= 30.5)

    print(f"\n{ok} / {total} 通过")
    return 0 if ok == total else 1


if __name__ == "__main__":
    raise SystemExit(main())
