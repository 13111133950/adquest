"""外部模型调用：向量化 + 重排（2026-12-16 起默认硅基流动免费 bge 模型）。

后端清单（`ADQUEST_EMBED_BACKEND` 切换，默认 siliconflow）：
  - **siliconflow（默认）**：硅基流动免费 `BAAI/bge-m3`（1024 维，向量化）
    + `BAAI/bge-reranker-v2-m3`（重排）；Key 经环境变量 `SILICONFLOW_API_KEY` 注入，
    绝不落代码；配置与 `config/models.yaml` 的 embedding 角色对应。
  - **ollama（旧本地档，保留兼容）**：`qwen3-embedding:0.6b`，零成本、断网可用。
  - **cloud（旧云端档，保留兼容）**：`text-embedding-v4`（1024 维，百炼 OpenAI 兼容）。

两条与项目纪律相关的约定：
  1. **换 embedding 必须全量重建索引**（no_mixed_vectors）：缓存文件名带模型与维度，
     不同模型的向量不可能混进同一个索引文件。
  2. **密钥不落代码**：从 `config/.env` 或环境变量读 `SILICONFLOW_API_KEY` /
     `DASHSCOPE_API_KEY`，`config/.env` 已在 .gitignore 里；日志与报错都不回显密钥。
"""

from __future__ import annotations

import json
import os
import random
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]

# 2026-12-16：默认硅基流动免费 bge 模型（以《项目一》文档第五节为准）；
# ollama / cloud 是旧档，只在显式设 ADQUEST_EMBED_BACKEND 时启用。
DEFAULT_BACKEND = "siliconflow"
EMBED_BACKEND = os.environ.get("ADQUEST_EMBED_BACKEND", DEFAULT_BACKEND).strip().lower()

# --- 硅基流动（默认）---
SILICONFLOW_BASE = os.environ.get(
    "SILICONFLOW_BASE", "https://api.siliconflow.cn/v1"
).rstrip("/")
SILICONFLOW_EMBED_MODEL = os.environ.get(
    "ADQUEST_SILICONFLOW_EMBED_MODEL", "BAAI/bge-m3"
)
SILICONFLOW_RERANK_MODEL = os.environ.get(
    "ADQUEST_SILICONFLOW_RERANK_MODEL", "BAAI/bge-reranker-v2-m3"
)

# --- 旧本地档（ollama）---
OLLAMA_BASE = os.environ.get("OLLAMA_BASE", "http://127.0.0.1:11434")
LOCAL_EMBED_MODEL = "qwen3-embedding:0.6b"

# --- 旧云端档（百炼）---
CLOUD_EMBED_MODEL = os.environ.get("ADQUEST_CLOUD_EMBED_MODEL", "text-embedding-v4")
EMBED_DIM = int(os.environ.get("ADQUEST_EMBED_DIM", "1024"))
EMBED_BASE = os.environ.get(
    "DASHSCOPE_BASE", "https://dashscope.aliyuncs.com/compatible-mode/v1"
).rstrip("/")
RERANK_URL = "https://dashscope.aliyuncs.com/api/v1/services/rerank/text-rerank/text-rerank"
RERANK_MODEL = "gte-rerank-v2"

# 兼容旧引用：新代码请用 active_embed_model()
EMBED_MODEL = os.environ.get(
    "ADQUEST_EMBED_MODEL",
    SILICONFLOW_EMBED_MODEL if EMBED_BACKEND == "siliconflow" else LOCAL_EMBED_MODEL,
)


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


def siliconflow_api_key() -> str | None:
    """硅基流动 Key：只从环境变量 / config/.env 读，报错不回显。"""
    load_env()
    return os.environ.get("SILICONFLOW_API_KEY")


def sensenova_api_key() -> str | None:
    """商汤 SenseNova Key：只从环境变量 / config/.env 读，报错不回显。

    2026-12-18 起裁判（judging 角色）走商汤端点，密钥独立于百炼，
    避免把商汤 key 塞进 DASHSCOPE_API_KEY 造成混用。
    """
    load_env()
    return os.environ.get("SENSENOVA_API_KEY")


def _retry_attempts() -> int:
    """HTTP 尝试次数（含首次）；CI 共享出口 IP 被限流时可调大，默认 5。"""
    try:
        n = int(os.environ.get("ADQUEST_HTTP_ATTEMPTS", "5"))
    except ValueError:
        n = 5
    return max(1, min(n, 10))


def _retry_delay(attempt: int, err: BaseException | None = None) -> float:
    """第 attempt 次失败后的等待：指数退避 1.5·2^n（封顶 30s），有 Retry-After 则取大者，再加抖动。"""
    delay = min(1.5 * (2 ** attempt), 30.0)
    if isinstance(err, urllib.error.HTTPError) and err.headers:
        ra = err.headers.get("Retry-After")
        if ra:
            try:
                delay = max(delay, min(float(ra), 30.0))
            except ValueError:
                pass
    return delay + random.uniform(0, 0.5)


def _embed_gap() -> float:
    """硅基流动 embedding 请求之间的最小间隔秒数（默认 0；CI 设 ADQUEST_EMBED_MIN_GAP 降 429 概率）。"""
    try:
        return max(0.0, float(os.environ.get("ADQUEST_EMBED_MIN_GAP", "0")))
    except ValueError:
        return 0.0


_LAST_EMBED_AT = 0.0


def _pace_embed() -> None:
    """按 ADQUEST_EMBED_MIN_GAP 节流相邻两次 siliconflow_embed 批请求。"""
    global _LAST_EMBED_AT
    gap = _embed_gap()
    if gap <= 0:
        return
    wait = gap - (time.monotonic() - _LAST_EMBED_AT)
    if wait > 0:
        time.sleep(wait)
    _LAST_EMBED_AT = time.monotonic()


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
    # 免费档 RPM 限流 / 网关抖动 / CI runner 共享出口 IP 被限流时返回 429/5xx：
    # 指数退避 + 尊重 Retry-After，默认最多 5 次尝试（2026-12-20 CI 实测 429 窗口 >4.5s，
    # 原来 3 次×1.5/3s 退避不够）；4xx 其它错误原样抛。
    attempts = _retry_attempts()
    last: BaseException | None = None
    for attempt in range(attempts):
        try:
            with opener(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            last = e
            if e.code not in (429, 500, 502, 503, 504):
                raise
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            last = e
        if attempt < attempts - 1:
            time.sleep(_retry_delay(attempt, last))
    assert last is not None
    raise last


def cloud_embed(texts: list[str], model: str = CLOUD_EMBED_MODEL) -> list[list[float]]:
    """云端向量：百炼 OpenAI 兼容 /embeddings。云端路径，沙箱无需 ollama。

    单批上限 10 条（实测 text-embedding-v4：>10 报 InvalidParameter），
    所以这里按 10 分批、按原顺序拼回；202 个 unit 会走 21 次请求。
    """
    key = api_key()
    if not key:
        raise SystemExit("缺 DASHSCOPE_API_KEY（放 config/.env 或环境变量）")
    headers = {"Authorization": f"Bearer {key}"}
    out: list[list[float]] = []
    for start in range(0, len(texts), 10):
        batch = texts[start:start + 10]
        resp = _post(
            f"{EMBED_BASE}/embeddings",
            {"model": model, "input": batch, "dimensions": EMBED_DIM},
            headers=headers,
            timeout=180,
        )
        data = resp.get("data") or []
        if len(data) != len(batch):
            raise SystemExit(
                f"云端向量返回不齐：第 {start//10+1} 批请求 {len(batch)} 条，收到 {len(data)} 条"
            )
        out.extend(row["embedding"] for row in sorted(data, key=lambda r: r.get("index", 0)))
    return out


def ollama_embed(texts: list[str], model: str = LOCAL_EMBED_MODEL) -> list[list[float]]:
    """本地 ollama 向量。本地默认；云端不走这条。"""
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


def effective_backend() -> str:
    """实际可用后端：配置为 siliconflow 但缺 SILICONFLOW_API_KEY 时退回本地 ollama。

    这不是静默混用：退回后 active_embed_model() 也会变成 qwen3-embedding:0.6b，
    缓存文件按模型名区分（no_mixed_vectors）；/health 会报出实际 backend。
    要强制只用 bge，设 ADQUEST_EMBED_STRICT=1（缺 key 时调用直接报错）。
    """
    load_env()
    b = os.environ.get("ADQUEST_EMBED_BACKEND", EMBED_BACKEND or DEFAULT_BACKEND).strip().lower()
    if b == "siliconflow" and not os.environ.get("SILICONFLOW_API_KEY"):
        if os.environ.get("ADQUEST_EMBED_STRICT", "") in ("1", "true", "yes"):
            return b
        return "ollama"
    return b


def active_embed_model() -> str:
    """当前生效的向量模型名：由实际后端决定，不是由 .env 里的旧值乱入。"""
    load_env()
    backend = effective_backend()
    if backend == "siliconflow":
        return os.environ.get("ADQUEST_SILICONFLOW_EMBED_MODEL", SILICONFLOW_EMBED_MODEL)
    if backend == "cloud":
        return os.environ.get("ADQUEST_CLOUD_EMBED_MODEL", CLOUD_EMBED_MODEL)
    return os.environ.get("ADQUEST_EMBED_MODEL", LOCAL_EMBED_MODEL)


def siliconflow_embed(texts: list[str], model: str = SILICONFLOW_EMBED_MODEL) -> list[list[float]]:
    """硅基流动 OpenAI 兼容 /embeddings（BAAI/bge-m3，1024 维，免费档）。

    分批送（默认 10 条一批，保守）；响应按 index 排回原顺序，缺条直接报错不静默截断。
    """
    key = siliconflow_api_key()
    if not key:
        raise SystemExit("缺 SILICONFLOW_API_KEY（放 config/.env 或环境变量）")
    headers = {"Authorization": f"Bearer {key}"}
    out: list[list[float]] = []
    for start in range(0, len(texts), 10):
        batch = texts[start:start + 10]
        _pace_embed()
        resp = _post(
            f"{SILICONFLOW_BASE}/embeddings",
            {"model": model, "input": batch, "encoding_format": "float"},
            headers=headers,
            timeout=180,
        )
        data = resp.get("data") or []
        if len(data) != len(batch):
            raise SystemExit(
                f"硅基流动向量返回不齐：第 {start // 10 + 1} 批请求 {len(batch)} 条，收到 {len(data)} 条"
            )
        out.extend(row["embedding"] for row in sorted(data, key=lambda r: r.get("index", 0)))
    return out


def embed(texts: list[str], model: str | None = None) -> list[list[float]]:
    """统一入口：按 ADQUEST_EMBED_BACKEND 选 siliconflow / cloud / ollama。"""
    load_env()
    backend = effective_backend()
    model = model or active_embed_model()
    if backend == "siliconflow":
        return siliconflow_embed(texts, model=model)
    if backend == "cloud":
        return cloud_embed(texts, model=model)
    return ollama_embed(texts, model=model)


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


def siliconflow_rerank(query: str, documents: list[str], top_n: int = 20) -> list[tuple[int, float]]:
    """硅基流动 /rerank（BAAI/bge-reranker-v2-m3，免费档）。返回 [(原下标, 相关度)]。"""
    key = siliconflow_api_key()
    if not key:
        raise SystemExit("缺 SILICONFLOW_API_KEY（放 config/.env 或环境变量）")
    resp = _post(
        f"{SILICONFLOW_BASE}/rerank",
        {
            "model": os.environ.get("ADQUEST_SILICONFLOW_RERANK_MODEL", SILICONFLOW_RERANK_MODEL),
            "query": query,
            "documents": documents,
            "top_n": min(top_n, len(documents)),
            "return_documents": False,
        },
        headers={"Authorization": f"Bearer {key}"},
        timeout=60,
    )
    rows = resp.get("results") or resp.get("data") or []
    return [
        (int(r["index"]), float(r.get("relevance_score", r.get("score", 0.0))))
        for r in rows
    ]


def rerank(query: str, documents: list[str], top_n: int = 20) -> list[tuple[int, float]]:
    """重排统一入口：siliconflow 走 bge-reranker-v2-m3，旧档沿用百炼 gte-rerank-v2。"""
    load_env()
    backend = effective_backend()
    if backend == "siliconflow":
        return siliconflow_rerank(query, documents, top_n=top_n)
    return dashscope_rerank(query, documents, top_n=top_n)
