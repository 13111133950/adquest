"""外部模型调用：本地 ollama 向量化 + 百炼 rerank。

两条与项目纪律相关的约定：
  1. **换 embedding 必须全量重建索引**（no_mixed_vectors）：缓存文件名带模型与维度，
     不同模型的向量不可能混进同一个索引文件。
  2. **密钥不落代码**：从 `config/.env` 或环境变量读 `DASHSCOPE_API_KEY`，
     `config/.env` 已在 .gitignore 里；日志与报错都不回显密钥。

当前实现：
  embedding —— 本地 ollama `qwen3-embedding:0.6b`（1024 维），零成本、断网可用
  rerank    —— 百炼 `gte-rerank-v2`，仅在混合检索仍不够时启用
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]

OLLAMA_BASE = os.environ.get("OLLAMA_BASE", "http://127.0.0.1:11434")
EMBED_MODEL = os.environ.get("ADQUEST_EMBED_MODEL", "qwen3-embedding:0.6b")
EMBED_DIM = 1024

RERANK_URL = "https://dashscope.aliyuncs.com/api/v1/services/rerank/text-rerank/text-rerank"
RERANK_MODEL = "gte-rerank-v2"


def load_env(path: Path | None = None) -> None:
    """把 config/.env 里的键值读进 os.environ（已存在的不覆盖）。"""
    path = path or ROOT / "config" / ".env"
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def api_key() -> str | None:
    load_env()
    return os.environ.get("DASHSCOPE_API_KEY") or os.environ.get("BAILIAN_API_KEY")


def _post(url: str, payload: dict, headers: dict | None = None, timeout: int = 60,
          direct: bool = False) -> dict:
    """`direct=True` 绕过 HTTP_PROXY，只用于本地服务。

    这条不是洁癖：机器上一旦有 `HTTP_PROXY=http://127.0.0.1:xxxx`（IDE / 网关工具常设），
    urllib 会把 `127.0.0.1:11434` 也送去代理，代理回一句 **502 Bad Gateway**——
    报错看起来像「ollama 挂了」，实际服务健康、`curl` 也可能被同样劫持。
    本地地址永远不该走代理，所以这里显式直连。
    """
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json", **(headers or {})},
        method="POST",
    )
    if direct:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({})).open
    else:
        opener = urllib.request.urlopen
    with opener(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def ollama_embed(texts: list[str], model: str = EMBED_MODEL) -> list[list[float]]:
    try:
        resp = _post(
            f"{OLLAMA_BASE}/api/embed",
            {"model": model, "input": texts},
            timeout=180,
            direct=True,  # 本地服务，绕过 HTTP_PROXY（见 _post 注释）
        )
    except urllib.error.URLError as e:
        raise SystemExit(
            f"连不上本地 ollama（{OLLAMA_BASE}）：{e.reason}。先确认 `ollama list` 里有 {model}"
        ) from e
    vecs = resp.get("embeddings")
    if not vecs:
        raise SystemExit(f"ollama 未返回向量，响应键：{list(resp)}")
    return vecs


def dashscope_rerank(query: str, documents: list[str], top_n: int = 20) -> list[tuple[int, float]]:
    """返回 [(原下标, 相关度)]，按相关度降序。无密钥时由调用方跳过。"""
    key = api_key()
    if not key:
        raise SystemExit("缺 DASHSCOPE_API_KEY（放 config/.env 或环境变量）")
    resp = _post(
        RERANK_URL,
        {
            "model": RERANK_MODEL,
            "input": {"query": query, "documents": documents},
            "parameters": {"return_documents": False, "top_n": min(top_n, len(documents))},
        },
        headers={"Authorization": f"Bearer {key}"},
        timeout=60,
    )
    results = resp.get("output", {}).get("results", [])
    return [(r["index"], float(r["relevance_score"])) for r in results]
