#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""阶段 7：Harness 运行时加固（显式状态图 / 检查点续跑 / 上下文契约 / trace 记账 / 预算硬上限）。

飞书《项目一 研发全链路多 Agent 执行计划》阶段 7「Harness 运行时加固」落地件：
  1. **显式状态图**：``NODES`` / ``EDGES`` / ``transition()`` 把控制流写成节点与转移，
     不把控制流藏进 prompt；``validate_graph()`` 断言节点齐备、终态无出边、passed / human_required 可达。
  2. **检查点**：``Checkpoint`` 在 runs/<run_id>/checkpoint.json 原子落盘（每节点结束一次）；
     resume 前先 ``verify()`` 逐个校验产物 sha256，对不上拒绝续跑（不带着被改过的产物继续）。
  3. **上下文契约**：``CONTEXT_CONTRACT`` 写死每角色只拿「自己的指令 + 上游产物 + 必要语义层片段」；
     ``check_context()`` 拒绝多收 / 收到对话性键（messages / history / dialogue …）。
  4. **预算硬上限**：``Budget`` 管 steps / tokens / cost_cny 三个上限，超限立刻停并给原因码
     （BUDGET_STEPS_EXCEEDED / BUDGET_TOKENS_EXCEEDED / BUDGET_COST_EXCEEDED），不靠模型自觉。
  5. **trace 记账**：每条事件补齐 model / tokens / latency_ms / cost_cny / ok / inputs，
     外加产物 sha256；``replay_trace()`` / CLI ``--replay`` 逐跳回放。

用法：
    python -m adquest.devagent.harness --graph
    python -m adquest.devagent.harness --replay runs/stage7_A1/trace.jsonl
    python -m adquest.devagent.harness --totals runs/stage7_A1/trace.jsonl
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[3]
MODELS_PATH = ROOT / "config" / "models.yaml"


class HarnessError(Exception):
    """Harness 运行时前置条件失败。"""


class ContextError(HarnessError):
    """角色上下文越界（收到不属于自己的输入或对话性键）。"""


class GraphError(HarnessError):
    """状态图非法 / 不存在的转移。"""


class CheckpointError(HarnessError):
    """检查点损坏 / 与当前 run 不匹配 / 产物 sha256 校验失败。"""


# --------------------------------------------------------------------------- #
# 1. 显式状态图
# --------------------------------------------------------------------------- #
NODES: dict[str, dict] = {
    "analyst": {"role": "Analyst", "desc": "读冻结规格 + 审批校验（全链路仅 1 次）"},
    "developer": {"role": "Developer", "desc": "按冻结规格生成 ddl.sql / load.sql"},
    "tester": {"role": "Tester", "desc": "派生用例并在沙箱执行，出 report.json"},
    "reviewer": {"role": "Reviewer", "desc": "七类规则 + rubric 评审，放行或打回"},
    "passed": {"role": "-", "desc": "终态：Reviewer 放行"},
    "human_required": {"role": "Human", "desc": "终态：修复超限 / 需人工裁决"},
    "budget_exhausted": {"role": "Harness", "desc": "终态：步数 / token / 成本预算硬上限触发"},
}
TERMINALS: frozenset[str] = frozenset({"passed", "human_required", "budget_exhausted"})
EDGES: list[dict] = [
    {"from": "analyst", "to": "developer", "on": "ok"},
    {"from": "developer", "to": "tester", "on": "ok"},
    {"from": "developer", "to": "developer", "on": "error_retry"},
    {"from": "tester", "to": "reviewer", "on": "done"},
    {"from": "reviewer", "to": "passed", "on": "pass"},
    {"from": "reviewer", "to": "developer", "on": "reject_retry"},
    {"from": "reviewer", "to": "human_required", "on": "reject_exhausted"},
    {"from": "analyst", "to": "budget_exhausted", "on": "budget"},
    {"from": "developer", "to": "budget_exhausted", "on": "budget"},
    {"from": "tester", "to": "budget_exhausted", "on": "budget"},
    {"from": "reviewer", "to": "budget_exhausted", "on": "budget"},
]


def validate_graph() -> None:
    """断言状态图合法：节点存在、无重复边、终态无出边、passed / human_required 可达。"""
    seen: set[tuple[str, str, str]] = set()
    for e in EDGES:
        if e["from"] not in NODES or e["to"] not in NODES:
            raise GraphError(f"状态图边引用未知节点：{e}")
        if e["from"] in TERMINALS:
            raise GraphError(f"终态节点不许有出边：{e}")
        key = (e["from"], e["to"], e["on"])
        if key in seen:
            raise GraphError(f"状态图有重复边：{e}")
        seen.add(key)
    # BFS 可达性
    reach = {"analyst"}
    frontier = ["analyst"]
    while frontier:
        cur = frontier.pop()
        if cur in TERMINALS:
            continue
        for e in EDGES:
            if e["from"] == cur and e["to"] not in reach:
                reach.add(e["to"])
                frontier.append(e["to"])
    for t in ("passed", "human_required"):
        if t not in reach:
            raise GraphError(f"终态 {t} 从 analyst 不可达")
    for n in NODES:
        if n not in reach:
            raise GraphError(f"节点 {n} 从 analyst 不可达")


def transition(node: str, outcome: str) -> str:
    """按显式边查下一节点；没有对应边即 GraphError（控制流不靠隐式 if 兜底）。"""
    if node not in NODES:
        raise GraphError(f"未知状态节点：{node}")
    if node in TERMINALS:
        raise GraphError(f"终态节点 {node} 不可再转移（outcome={outcome}）")
    for e in EDGES:
        if e["from"] == node and e["on"] == outcome:
            return e["to"]
    raise GraphError(f"状态 {node} 没有 outcome={outcome} 的转移边")


def graph_dict() -> dict:
    return {
        "nodes": {k: dict(v) for k, v in NODES.items()},
        "edges": [dict(e) for e in EDGES],
        "terminals": sorted(TERMINALS),
    }


# --------------------------------------------------------------------------- #
# 2. 上下文契约（每角色只拿自己的输入 + 上游产物 + 语义层片段）
# --------------------------------------------------------------------------- #
CONTEXT_CONTRACT: dict[str, dict] = {
    "Analyst": {
        "instruction": "把业务原文翻成数据语言并填规格 / 读冻结规格",
        "inputs": ["task_entry", "frozen_spec"],
    },
    "Developer": {
        "instruction": "按冻结 spec 生成 DDL 与加工 SQL",
        "inputs": ["spec", "feedback"],
    },
    "Tester": {
        "instruction": "按 spec 与 SQL 派生用例并在沙箱执行",
        "inputs": ["spec", "tests", "ddl_sql", "load_sql"],
    },
    "Reviewer": {
        "instruction": "按规则与 rubric 评审产物",
        "inputs": ["spec", "ddl_sql", "load_sql", "tests", "report"],
    },
}
# 任何角色都不许收到整段对话 / 历史，只能拿契约里声明的结构化输入
FORBIDDEN_KEYS: frozenset[str] = frozenset({
    "messages", "history", "dialogue", "conversation", "prompt", "transcript", "turns",
})


def check_context(role: str, keys) -> dict:
    """校验某角色本次收到的输入键：多收 / 收到对话性键都抛 ContextError，返回审计留档。"""
    if role not in CONTEXT_CONTRACT:
        raise ContextError(f"未知角色：{role}")
    keys = set(keys)
    bad = keys & FORBIDDEN_KEYS
    if bad:
        raise ContextError(f"{role} 上下文含禁用键（不许继承对话/历史）：{sorted(bad)}")
    allowed = set(CONTEXT_CONTRACT[role]["inputs"])
    extra = keys - allowed
    if extra:
        raise ContextError(f"{role} 只许拿 {sorted(allowed)}，多收到 {sorted(extra)}")
    return {"role": role, "inputs": sorted(keys)}


def assert_no_forbidden(arguments) -> None:
    """校验传给节点的实参键里没有对话/历史键（上下文隔离的结构性断言）。"""
    bad = set(arguments) & FORBIDDEN_KEYS
    if bad:
        raise ContextError(f"节点实参含对话性键：{sorted(bad)}")


# --------------------------------------------------------------------------- #
# 3. trace 记账 / 回放
# --------------------------------------------------------------------------- #
@lru_cache(maxsize=1)
def _model_names() -> dict:
    """从 config/models.yaml 取角色模型标签（读不到就退回占位，不让 trace 因配置缺失崩掉）。"""
    dev_model = "qwen4-35b-a3b"
    judges = "deepseek-v4-pro,glm-5.3"
    try:
        cfg = yaml.safe_load(MODELS_PATH.read_text(encoding="utf-8")) or {}
        roles = cfg.get("roles") or {}
        dev_model = ((roles.get("sql_generation") or {}).get("primary") or {}).get("model") or dev_model
        j = roles.get("judging") or {}
        jm = [((j.get("primary") or {}).get("model")), ((j.get("secondary") or {}).get("model"))]
        jm = [m for m in jm if m]
        if jm:
            judges = ",".join(jm)
    except Exception:  # noqa: BLE001
        pass
    return {
        "Analyst": "rules:analyst",
        "Developer": dev_model,
        "Tester": "deterministic:tester",
        "Reviewer": f"rules+rubric({judges})",
        "Harness": "deterministic:harness",
        "Human": "human",
    }


def role_model(role: str) -> str:
    return _model_names().get(role, "unknown")


def event_meta(role: str, status: str) -> dict:
    """trace 公共字段默认值：model / tokens / latency_ms / cost_cny / ok。"""
    return {
        "model": role_model(role),
        "tokens": 0,
        "latency_ms": 0,
        "cost_cny": 0.0,
        "ok": status in ("ok", "pass"),
    }


def sha_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def sha_file(path: Path | str) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def replay_trace(path: Path | str) -> list[dict]:
    """把 trace.jsonl 读成逐跳回放行（缺字段的旧事件用缺省值补齐）。"""
    rows: list[dict] = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        e = json.loads(line)
        artifacts = {k: v for k, v in e.items() if k.endswith("_sha256")}
        rows.append({
            "seq": e.get("seq"),
            "role": e.get("role"),
            "action": e.get("action"),
            "status": e.get("status"),
            "attempt": e.get("attempt"),
            "model": e.get("model"),
            "tokens": int(e.get("tokens") or 0),
            "latency_ms": int(e.get("latency_ms") or 0),
            "cost_cny": float(e.get("cost_cny") or 0.0),
            "ok": e.get("ok"),
            "inputs": e.get("inputs"),
            "artifacts": artifacts,
            "error": e.get("error"),
        })
    return rows


def format_replay(rows: list[dict]) -> str:
    lines = []
    for r in rows:
        att = "-" if r["attempt"] is None else str(r["attempt"])
        sha = ",".join(f"{k}={str(v)[:8]}" for k, v in (r["artifacts"] or {}).items())
        extra = f" inputs={','.join(r['inputs'])}" if r.get("inputs") else ""
        lines.append(
            f"#{str(r['seq']).zfill(2)} {str(r['role']):<9} {str(r['action']):<14} "
            f"{str(r['status']):<16} attempt={att} model={r['model']} "
            f"tokens={r['tokens']} {r['latency_ms']}ms ¥{r['cost_cny']:.4f}"
            + (f" sha[{sha}]" if sha else "")
            + extra
            + (f" error={r['error']}" if r.get("error") else "")
        )
    return "\n".join(lines)


def trace_totals(path: Path | str) -> dict:
    """汇总 trace：事件数 / 各角色调用数 / tokens / 时延 / 成本。"""
    rows = replay_trace(path)
    by_role: dict[str, int] = {}
    tokens = latency = 0
    cost = 0.0
    for r in rows:
        by_role[r["role"]] = by_role.get(r["role"], 0) + 1
        tokens += r["tokens"]
        latency += r["latency_ms"]
        cost += r["cost_cny"]
    return {
        "events": len(rows),
        "by_role": by_role,
        "tokens": tokens,
        "latency_ms": latency,
        "cost_cny": round(cost, 6),
    }


# --------------------------------------------------------------------------- #
# 4. 预算硬上限
# --------------------------------------------------------------------------- #
DEFAULT_MAX_STEPS = 12
DEFAULT_MAX_TOKENS = 500_000
DEFAULT_MAX_COST_CNY = 5.0


class Budget:
    """步数 / token / 成本三个硬上限；超限返回原因（不静默继续）。"""

    def __init__(self, max_steps: int = DEFAULT_MAX_STEPS,
                 max_tokens: int = DEFAULT_MAX_TOKENS,
                 max_cost_cny: float = DEFAULT_MAX_COST_CNY):
        if int(max_steps) < 1:
            raise HarnessError(f"max_steps 必须 ≥ 1：{max_steps}")
        if int(max_tokens) < 0:
            raise HarnessError(f"max_tokens 必须 ≥ 0：{max_tokens}")
        if float(max_cost_cny) < 0:
            raise HarnessError(f"max_cost_cny 必须 ≥ 0：{max_cost_cny}")
        self.max_steps = int(max_steps)
        self.max_tokens = int(max_tokens)
        self.max_cost_cny = float(max_cost_cny)
        self.steps = 0
        self.tokens = 0
        self.cost_cny = 0.0

    def to_dict(self) -> dict:
        return {
            "max_steps": self.max_steps,
            "steps_used": self.steps,
            "max_tokens": self.max_tokens,
            "tokens_used": self.tokens,
            "max_cost_cny": self.max_cost_cny,
            "cost_cny_used": round(self.cost_cny, 6),
        }

    def load_used(self, saved: dict) -> None:
        """续跑时只恢复已用量（上限仍以本次参数为准）。"""
        self.steps = int(saved.get("steps_used") or 0)
        self.tokens = int(saved.get("tokens_used") or 0)
        self.cost_cny = float(saved.get("cost_cny_used") or 0.0)

    def _violation(self, code: str, node: str, used, limit) -> dict:
        msg = {
            "BUDGET_STEPS_EXCEEDED": f"步数预算超限：节点 {node} 需要第 {used} 步 > 上限 {limit}",
            "BUDGET_TOKENS_EXCEEDED": f"token 预算超限：节点 {node} 累计 {used} > 上限 {limit}",
            "BUDGET_COST_EXCEEDED": f"成本预算超限：节点 {node} 累计 ¥{used} > 上限 ¥{limit}",
        }[code]
        return {
            "code": code,
            "message": msg,
            "evidence": {"node": node, "used": used, "limit": limit,
                         "budget": self.to_dict()},
        }

    def before_step(self, node: str) -> dict | None:
        """调节点前扣 1 步；超过 max_steps 返回违规（该节点不执行）。"""
        if self.steps + 1 > self.max_steps:
            return self._violation("BUDGET_STEPS_EXCEEDED", node, self.steps + 1, self.max_steps)
        self.steps += 1
        return None

    def charge(self, node: str, usage: dict | None) -> dict | None:
        """节点返回后记 tokens / 成本；超过上限返回违规（立即停）。"""
        if usage:
            self.tokens += int(usage.get("tokens") or 0)
            self.cost_cny += float(usage.get("cost_cny") or 0.0)
        if self.tokens > self.max_tokens:
            return self._violation("BUDGET_TOKENS_EXCEEDED", node, self.tokens, self.max_tokens)
        if self.cost_cny > self.max_cost_cny + 1e-12:
            return self._violation("BUDGET_COST_EXCEEDED", node, round(self.cost_cny, 6),
                                   self.max_cost_cny)
        return None


# --------------------------------------------------------------------------- #
# 5. 检查点（原子写 + 产物 sha256）
# --------------------------------------------------------------------------- #
def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


class Checkpoint:
    """runs/<run_id>/checkpoint.json：completed 节点列表 + 产物 sha256；resume 前先 verify。"""

    SCHEMA_VERSION = 1

    def __init__(self, run_dir: Path | str, run_id: str, task_id: str):
        self.run_dir = Path(run_dir)
        self.run_id = run_id
        self.task_id = task_id
        self.path = self.run_dir / "checkpoint.json"
        self.data: dict = self._empty()

    def _empty(self) -> dict:
        return {
            "schema_version": self.SCHEMA_VERSION,
            "run_id": self.run_id,
            "task_id": self.task_id,
            "status": "running",
            "node": "analyst",
            "attempt": 0,
            "step": 0,
            "spec_sha256": None,
            "tests_sha256": None,
            "approval": None,
            "completed": [],
            "artifacts": {},
            "budget": {},
            "updated_at": None,
        }

    def _rel(self, path: Path | str) -> str:
        p = Path(path)
        try:
            return p.resolve().relative_to(self.run_dir.resolve()).as_posix()
        except ValueError:
            return str(p.resolve())

    def load(self) -> dict:
        if not self.path.exists():
            raise CheckpointError(f"检查点不存在：{self.path}")
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            raise CheckpointError(f"检查点损坏（不是合法 JSON）：{exc}") from exc
        if data.get("schema_version") != self.SCHEMA_VERSION:
            raise CheckpointError(f"检查点版本不符：{data.get('schema_version')}")
        if data.get("task_id") != self.task_id or data.get("run_id") != self.run_id:
            raise CheckpointError("检查点与当前 run 不匹配（task_id / run_id）")
        if not isinstance(data.get("completed"), list) or not isinstance(data.get("artifacts"), dict):
            raise CheckpointError("检查点缺 completed / artifacts 字段")
        self.data = data
        return data

    def create(self, *, spec_sha256: str, tests_sha256: str, approval: dict,
               budget: dict) -> None:
        self.data = self._empty()
        self.data.update({
            "spec_sha256": spec_sha256,
            "tests_sha256": tests_sha256,
            "approval": approval,
            "budget": budget,
        })
        self.save()

    def save(self) -> None:
        self.data["updated_at"] = _now()
        _atomic_write(self.path, json.dumps(self.data, ensure_ascii=False, indent=2) + "\n")

    def has(self, key: str) -> bool:
        return key in (self.data.get("completed") or [])

    def add_artifact(self, key: str, path: Path | str) -> dict:
        p = Path(path)
        if not p.exists():
            raise CheckpointError(f"登记产物不存在：{key} → {p}")
        rec = {"path": self._rel(p), "sha256": sha_file(p)}
        self.data["artifacts"][key] = rec
        return rec

    def artifact_path(self, key: str) -> Path:
        rec = (self.data.get("artifacts") or {}).get(key)
        if not rec:
            raise CheckpointError(f"检查点无产物记录：{key}")
        p = Path(rec["path"])
        return p if p.is_absolute() else self.run_dir / p

    def mark(self, key: str | None = None, *, artifacts: dict | None = None,
             node: str | None = None, attempt: int | None = None,
             status: str | None = None, budget: dict | None = None) -> None:
        if key and key not in self.data["completed"]:
            self.data["completed"].append(key)
        for k, p in (artifacts or {}).items():
            self.add_artifact(k, p)
        if node is not None:
            self.data["node"] = node
        if attempt is not None:
            self.data["attempt"] = attempt
        if status is not None:
            self.data["status"] = status
        if budget is not None:
            self.data["budget"] = budget
        self.data["step"] = int((budget or {}).get("steps_used") or self.data.get("step") or 0)
        self.save()

    def verify(self) -> None:
        """续跑前逐个校验产物 sha256；缺失 / 被改一律拒绝。"""
        for key, rec in (self.data.get("artifacts") or {}).items():
            p = self.artifact_path(key)
            if not p.exists():
                raise CheckpointError(f"检查点产物丢失：{key} → {p}")
            got = sha_file(p)
            if got != rec.get("sha256"):
                raise CheckpointError(
                    f"检查点产物被改（{key}）：期望 sha256={rec.get('sha256')}，实际 {got}")


# --------------------------------------------------------------------------- #
# CLI：看图 / 逐跳回放 / 汇总
# --------------------------------------------------------------------------- #
def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="阶段 7 Harness：状态图 / trace 回放 / 汇总")
    ap.add_argument("--graph", action="store_true", help="打印显式状态图（节点 / 转移）")
    ap.add_argument("--replay", metavar="TRACE", help="逐跳回放一条 trace.jsonl")
    ap.add_argument("--totals", metavar="TRACE", help="汇总一条 trace.jsonl 的调用 / tokens / 成本")
    args = ap.parse_args(argv)
    if args.graph:
        validate_graph()
        print("状态节点：")
        for name, meta in NODES.items():
            print(f"  {name:<16} [{meta['role']}] {meta['desc']}")
        print("转移：")
        for e in EDGES:
            print(f"  {e['from']} --{e['on']}--> {e['to']}")
        print(f"终态：{', '.join(sorted(TERMINALS))}")
        return 0
    if args.replay:
        rows = replay_trace(args.replay)
        print(format_replay(rows))
        print(f"-- {len(rows)} 步")
        return 0
    if args.totals:
        print(json.dumps(trace_totals(args.totals), ensure_ascii=False, indent=2))
        return 0
    ap.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
