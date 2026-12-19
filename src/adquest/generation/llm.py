"""模型调用：只调用，不做决策。

一条硬约束写进代码而不是注释：**升级到 Qwen4-Max 必须先经用户确认**。
所以这里没有 `if failed: use_big_model()` 这种分支，升级入口是一个显式函数
`request_escalation()`，它只会抛 `NeedsApproval`，不会自己换模型。
理由不是省钱：贵模型会把错误藏起来——一个本该被静态校验拦下的问题，
在强模型手里可能「看起来跑通了」，校验闭环被绕过、评测分数跟着失真。

调用走 OpenAI 兼容模式，用标准 urllib，不引入 SDK 依赖：
  · 默认百炼（`DASHSCOPE_BASE`，缺省 `.../compatible-mode/v1`，密钥 DASHSCOPE_API_KEY）
  · `provider="sensenova"` 走商汤 SenseNova（`SENSENOVA_BASE`，缺省
    `https://token.sensenova.cn/v1`，密钥 SENSENOVA_API_KEY）——裁判角色用这条
"""

from __future__ import annotations

import json
import os
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone

from ..retrieval.embedding import api_key, sensenova_api_key

BASE = os.environ.get("DASHSCOPE_BASE", "https://dashscope.aliyuncs.com/compatible-mode/v1")
SENSENOVA_BASE = os.environ.get("SENSENOVA_BASE", "https://token.sensenova.cn/v1")
PRIMARY_MODEL = os.environ.get("ADQUEST_SQL_MODEL", "qwen4-35b-a3b")
ESCALATE_MODEL = "qwen4-max"
PROVIDER_SENSENOVA = "sensenova"


class NeedsApproval(RuntimeError):
    """升级到 Max 档被拦下。调用方只能走拒答分支，不许自己换模型。"""


_AUDIT_LOCK = threading.Lock()


def audit(event: str, **fields) -> None:
    """把一次模型调用 / 升级请求追加到调用台账（仅当设置 ADQUEST_LLM_AUDIT 时）。

    只记「发生了什么」，不改任何调用决策——是否升级仍由 request_escalation 的
    NeedsApproval 拦下。门禁脚本用这份台账自动统计升级率（升级请求 / 总调用）。
    """
    path = os.environ.get("ADQUEST_LLM_AUDIT")
    if not path:
        return
    rec = {"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"), "event": event}
    rec.update(fields)
    try:
        with _AUDIT_LOCK:
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
    except OSError:
        pass


class EmptyContent(RuntimeError):
    """HTTP 200、finish_reason=length，但 content 为空。

    思考型模型（qwen4-35b-a3b）的 reasoning 与 content 是两个字段，
    **推理 token 计入 max_tokens**：预算被推理吃光时不会报错，
    只会返回空字符串。这个失败若当成「JSON 解析失败」处理，
    会被误归因为模型输出格式问题，实际是预算问题。
    """


@dataclass
class Reply:
    text: str
    model: str
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cached_tokens: int = 0
    reasoning_tokens: int = 0
    latency_ms: int = 0

    @property
    def usage_line(self) -> str:
        cache = f"（缓存命中 {self.cached_tokens}）" if self.cached_tokens else ""
        think = f"（其中推理 {self.reasoning_tokens}）" if self.reasoning_tokens else ""
        return (
            f"{self.model} · 输入 {self.prompt_tokens} / 输出 {self.completion_tokens}{think} tokens"
            f"{cache} · {self.latency_ms} ms"
        )


def chat(
    messages: list[dict],
    model: str = PRIMARY_MODEL,
    temperature: float = 0.0,
    max_tokens: int = 1600,
    timeout: int = 120,
    retries: int = 1,
    thinking: bool = False,
    provider: str = "",
) -> Reply:
    """单次对话。失败只重试同档模型，**绝不自动换档**。

    `thinking` 默认关闭：本任务的规则已写到可执行粒度（白名单、分区、禁用方言、
    窗口取法都在 prompt 里），思考带来的收益低于它多花的输出 token 与 3 倍延迟；
    真需要时打开，**必须同时把 max_tokens 抬到 3000+**，否则推理会把预算吃光、
    content 返回空串（见 EmptyContent）。

    `provider` 决定端点与密钥：`""` / 缺省走百炼（DASHSCOPE_API_KEY）；
    `"sensenova"` 走商汤 SenseNova（SENSENOVA_API_KEY）。裁判角色两个模型都在商汤，
    由 `config/models.yaml` 的 judging.<slot>.provider 声明后经调用方传入。
    """
    if model == ESCALATE_MODEL:
        audit("escalation_request", model=model, source="chat")
        raise NeedsApproval(
            "调用 Qwen4-Max 需要用户明确确认（config/models.yaml: policies.escalation_requires_user_approval）"
        )
    is_sensenova = provider == PROVIDER_SENSENOVA
    base = SENSENOVA_BASE if is_sensenova else BASE
    key = sensenova_api_key() if is_sensenova else api_key()
    if not key:
        raise SystemExit(
            "缺 SENSENOVA_API_KEY（放 config/.env 或环境变量）"
            if is_sensenova
            else "缺 DASHSCOPE_API_KEY（放 config/.env 或环境变量）"
        )
    audit("call_request", model=model, temperature=temperature, max_tokens=max_tokens,
          provider=PROVIDER_SENSENOVA if is_sensenova else "dashscope")

    payload = {
        "model": model,
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
    }
    if not is_sensenova:
        # 商汤端点默认即带推理（glm-5.3 实测不带该字段也会返回 reasoning_content），
        # 不塞 enable_thinking，避免字段语义与百炼不一致而被忽略或误拒。
        payload["enable_thinking"] = bool(thinking)
    data = json.dumps(payload).encode("utf-8")
    last: Exception | None = None
    for attempt in range(retries + 1):
        t0 = time.perf_counter()
        req = urllib.request.Request(
            f"{base}/chat/completions",
            data=data,
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = json.loads(resp.read().decode("utf-8"))
            break
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", "replace")[:300]
            last = RuntimeError(f"HTTP {e.code}: {detail}")
            if e.code in (429, 500, 502, 503) and attempt < retries:
                time.sleep(2 * (attempt + 1))
                continue
            raise last from None
        except urllib.error.URLError as e:
            last = RuntimeError(f"网络错误：{e.reason}")
            if attempt < retries:
                time.sleep(2)
                continue
            raise last from None
    else:  # pragma: no cover
        raise last or RuntimeError("未知调用失败")

    latency = int((time.perf_counter() - t0) * 1000)
    choice = (body.get("choices") or [{}])[0]
    usage = body.get("usage") or {}
    details = usage.get("prompt_tokens_details") or {}
    out_details = usage.get("completion_tokens_details") or {}
    text = (choice.get("message") or {}).get("content", "") or ""
    thinking_tokens = out_details.get("reasoning_tokens", 0) or 0
    if not text.strip():
        raise EmptyContent(
            f"content 为空（finish_reason={choice.get('finish_reason')}，"
            f"推理 {thinking_tokens} tok / 输出上限 {max_tokens}）；"
            f"思考型模型的推理计入 max_tokens，需抬高上限或关掉 thinking"
        )
    reply = Reply(
        text=text,
        model=body.get("model", model),
        prompt_tokens=usage.get("prompt_tokens", 0),
        completion_tokens=usage.get("completion_tokens", 0),
        cached_tokens=details.get("cached_tokens", 0) or usage.get("prompt_cache_hit_tokens", 0),
        reasoning_tokens=thinking_tokens,
        latency_ms=latency,
    )
    audit("call_done", model=reply.model, prompt_tokens=reply.prompt_tokens,
          completion_tokens=reply.completion_tokens, cached_tokens=reply.cached_tokens,
          latency_ms=reply.latency_ms)
    return reply


def request_escalation(reason: str) -> None:
    """升级入口：只有人类能批准。永远抛，不会返回一个模型句柄。"""
    audit("escalation_request", model=ESCALATE_MODEL, source="request_escalation", reason=reason)
    raise NeedsApproval(
        f"需要升级到 {ESCALATE_MODEL}，必须先取得用户确认。原因：{reason}。"
        f"未确认前按 policies.fallback_on_approval_denied 拒答。"
    )
