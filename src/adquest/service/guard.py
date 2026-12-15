"""公网守卫：访问码 + 每 IP 限流。

只做两件事，且都在服务端——**访问码绝不写进前端源码**：
  1. 访问码校验通过后发一枚 HMAC 签名的 cookie（含过期时间），后续请求凭 cookie 放行。
     签名密钥由访问码派生，所以不额外引入第二个 secret；cookie 只含时间戳，不含码本身。
  2. 对会消耗模型额度的 /api/ask* 做每 IP 滑动窗口限流，超出回 429。

无外部依赖：签名用标准库 hmac，计数用进程内 deque。符合发布沙箱「单端口、
无数据库/缓存」的约束。多实例部署时计数不共享——本项目上云是单实例，够用。

开关：`ADQUEST_ACCESS_CODE` 为空 = 不启用守卫（本机开发默认如此）；
非空 = 全站 API 要求解锁。这样本地自测 57 条不受影响，只有上云才上锁。
"""

from __future__ import annotations

import hashlib
import hmac
import os
import time
from collections import defaultdict, deque

from fastapi import Request
from fastapi.responses import JSONResponse

COOKIE = "adq_ok"
UNLOCK_PATH = "/api/unlock"
GUARD_PATH = "/api/guard"
PUBLIC_PATHS = {"/", "/api/health", UNLOCK_PATH, GUARD_PATH, "/favicon.ico"}

# 每 IP 在窗口内最多允许多少次问数请求；窗口 60 秒。
RATE_LIMIT = int(os.environ.get("ADQUEST_RATE_LIMIT", "20"))
RATE_WINDOW = 60

_counts: dict[str, deque[float]] = defaultdict(deque)


def access_code() -> str:
    return (os.environ.get("ADQUEST_ACCESS_CODE") or "").strip()


def enabled() -> bool:
    return bool(access_code())


def _secret() -> bytes:
    return hashlib.sha256(access_code().encode("utf-8")).digest()


def make_cookie(ttl_seconds: int = 7 * 24 * 3600) -> str:
    expiry = str(int(time.time()) + ttl_seconds)
    sig = hmac.new(_secret(), expiry.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{expiry}.{sig}"


def cookie_valid(value: str | None) -> bool:
    if not value or "." not in value:
        return False
    expiry, sig = value.rsplit(".", 1)
    try:
        if int(expiry) < time.time():
            return False
    except ValueError:
        return False
    expected = hmac.new(_secret(), expiry.encode("ascii"), hashlib.sha256).hexdigest()
    return hmac.compare_digest(sig, expected)


def client_ip(req: Request) -> str:
    # 沙箱经反向代理，X-Forwarded-For 的首跳才是真实来源；没有则回退 socket 地址。
    xff = req.headers.get("x-forwarded-for", "")
    return xff.split(",")[0].strip() if xff else (req.client.host if req.client else "unknown")


def rate_limited(req: Request) -> bool:
    """仅对会消耗模型额度的问数接口计数。"""
    if not req.url.path.startswith("/api/ask"):
        return False
    now = time.time()
    q = _counts[client_ip(req)]
    while q and q[0] <= now - RATE_WINDOW:
        q.popleft()
    if len(q) >= RATE_LIMIT:
        return True
    q.append(now)
    return False


async def guard_middleware(req: Request, call_next):
    if not enabled():
        return await call_next(req)

    # 状态探针永远公开：让页面能先判断"要不要解锁"，也让 healthcheck 可用。
    if req.url.path in PUBLIC_PATHS:
        return await call_next(req)

    if not cookie_valid(req.cookies.get(COOKIE)):
        if req.url.path.startswith("/api/"):
            return JSONResponse(status_code=401, content={"ok": False, "why": "需要访问码"})
        return JSONResponse(status_code=401, content={"ok": False, "why": "需要访问码"})

    if rate_limited(req):
        return JSONResponse(
            status_code=429,
            content={"ok": False, "why": f"请求太频繁，每分钟最多 {RATE_LIMIT} 次，请稍后再试"},
        )
    return await call_next(req)
