"""角色权限与统一审计（项目二知识库路径 · 阶段 5 / 融合）。

两条边界：

1. **权限在检索侧裁剪，不在生成后过滤**。角色 → acl 域，`KBIndex.search` 在排序前
   把不在域内的块拿掉；`KBAnswerer.retrieve` 再反向确认一次命中的块确实在域内。
   生成后过滤意味着模型已经读过越权内容，它可能把结论带进回答而引用里没有痕迹。
2. **审计落盘可查**：每次问答记录「谁（角色）、问什么、走了哪条路、召回哪些文档、
   引用了哪些文档」。只记文档 id，不记正文——审计文件本身不应变成第二次泄漏面。
"""

from __future__ import annotations

import json
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[3]
ROLES_PATH = ROOT / "config" / "roles.yaml"
DEFAULT_AUDIT = ROOT / "build" / "kb_audit.jsonl"
_LOCK = threading.Lock()


def load_roles(path: Path | None = None) -> dict:
    p = path or ROLES_PATH
    if not p.exists():
        raise SystemExit(f"缺角色配置 {p}")
    return yaml.safe_load(p.read_text(encoding="utf-8")) or {}


def role_names(path: Path | None = None) -> list[str]:
    return list((load_roles(path).get("roles") or {}).keys())


def default_role(path: Path | None = None) -> str:
    cfg = load_roles(path)
    d = str(cfg.get("default_role") or "")
    roles = cfg.get("roles") or {}
    if d and d in roles:
        return d
    return next(iter(roles), "")


def resolve_role(role: str | None, path: Path | None = None) -> str:
    """None/空 → 默认角色；未知角色 → ValueError（不许静默退回默认角色）。"""
    name = (role or "").strip()
    if not name:
        return default_role(path)
    if name not in role_names(path):
        raise ValueError(f"未知角色 {name!r}，可选：{', '.join(role_names(path))}")
    return name


def acl_for(role: str, path: Path | None = None) -> frozenset[str]:
    roles = load_roles(path).get("roles") or {}
    if role not in roles:
        raise ValueError(f"未知角色 {role!r}")
    acl = (roles[role] or {}).get("acl") or []
    return frozenset(str(x) for x in acl)


def resolve_acl(role: str | None = None, acl: list[str] | set[str] | None = None,
                path: Path | None = None) -> tuple[str, frozenset[str]]:
    """返回 (role, acl)。

    规则：显式 `role` 优先；`role` 为空且传了 `acl` 时按显式权限域（兼容旧接口与
    评测的「指定权限域」用法），角色记为 `自定义`；两者都空 → 默认角色。
    **不会**在角色未知时退回默认角色——静默退回等于越权。
    """
    if (role or "").strip():
        r = resolve_role(role, path)
        return r, acl_for(r, path)
    if acl is not None:
        return "自定义", frozenset(str(x) for x in acl)
    r = default_role(path)
    return r, acl_for(r, path)


def roles_payload(path: Path | None = None) -> dict:
    cfg = load_roles(path)
    return {
        "default_role": default_role(path),
        "roles": [
            {"name": k, "desc": (v or {}).get("desc", ""),
             "acl": list((v or {}).get("acl") or [])}
            for k, v in (cfg.get("roles") or {}).items()
        ],
    }


def audit_path() -> Path:
    """审计日志路径。`ADQUEST_AUDIT_LOG` 可覆盖（测试与部署挂载用）。"""
    import os

    raw = (os.environ.get("ADQUEST_AUDIT_LOG") or "").strip()
    return Path(raw) if raw else DEFAULT_AUDIT


def audit(record: dict[str, Any], path: Path | None = None) -> None:
    """追加一条 JSONL 审计记录。失败不抛（审计坏了不该让问答 500），但会打印告警。"""
    p = path or audit_path()
    rec = {"ts": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    rec.update(record)
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        with _LOCK:
            with p.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
    except OSError as e:  # pragma: no cover - 仅在磁盘/权限异常时触发
        print(f"  (审计写入失败：{type(e).__name__}: {e})")


def audit_body(question: str, body: dict[str, Any], role: str,
               route: str | None = None, latency_ms: int | None = None,
               acl: set[str] | frozenset[str] | None = None,
               path: Path | None = None) -> dict[str, Any]:
    """从统一响应体抽审计字段：召回/引用只落文档 id，不落正文。"""
    hits = body.get("hits") or []
    retrieved = sorted({str(h.get("chunk_id", "")).split("#")[0]
                        for h in hits if h.get("chunk_id")})
    cites = body.get("citations") or []
    cited = sorted({str(c.get("doc_id", "")) for c in cites if c.get("doc_id")})
    rec = {
        "role": role,
        "acl": sorted(acl or []),
        "question": question[:200],
        "route": route or body.get("route") or "",
        "exit": body.get("exit", ""),
        "latency_ms": latency_ms if latency_ms is not None else body.get("latency_ms"),
        "retrieved_docs": retrieved,
        "cited_docs": cited,
        "conflict_groups": len(body.get("conflicts") or []),
        "server_ms": body.get("server_ms"),
    }
    audit(rec, path)
    return rec


def read_audit(path: Path | None = None) -> list[dict]:
    p = path or audit_path()
    if not p.exists():
        return []
    out = []
    for line in p.read_text(encoding="utf-8").splitlines():
        if line.strip():
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return out


def now_ms() -> int:
    return int(time.perf_counter() * 1000)
