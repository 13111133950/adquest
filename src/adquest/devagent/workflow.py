#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""阶段 8.5：交互式研发工作台（逐环执行 + 人工审批）。

与 batch.run_multi_agent_once 的「从冻结DDL一次跑完闭环」不同，这里把链路拆成
可单步推进的会话：每步只执行一环，人工检查后再点下一步，并在三个位置停下等审批：

    ① Router 路由分诊         —— 规则确定性分诊：develop / clarify / refuse / human /
                                   project2 / explore / ticket；非 develop 直接出口结束
    ② Analyst 起草DDL        —— 只在 14 条已注册单表任务上起草 spec.json（自由文本给出候选题）
    【人工审批 1：确认冻结】   —— 可按自然语言说明让 Analyst 重起草（redraft_spec：换任务 / 输出列增删 /
                                   指标增删 / 追加验收，仍不冻结）；可编辑 spec 后确认（写 manifest：
                                   confirmed_by / confirmed_at / sha256，并生成 tests.yaml）；或驳回终止
    ③ Developer               —— 读冻结DDL（校验审批记录与 sha256）→ DDL + 装载 SQL → 沙箱建表
    ④ Tester                  —— 独立沙箱重放 + tests.yaml 全量用例 → report.json
    ⑤ Reviewer                —— 七类确定性规则 → verdict.json
    通过 →【人工审批 2：终审放行】→ done；或人工转人工终止
    打回 →【人工审批 3：打回重修 / 转人工】→ 同意重修则 Developer 携带本轮 reasons
           重生成（最多 MAX_REPAIRS 次），用完即转人工

状态机（session["stage"]）：
    new → routed_develop → spec_draft → await_developer → await_developer_confirm
        → await_tester → await_tester_confirm → await_reviewer → await_reviewer_confirm
        → await_final_approval → done
    人工确认卡点（8.10）：① 审批① 冻结 DDL；③ Developer 生成后停在 await_developer_confirm
        （可手工修改 DDL / 加工口径（LOAD SQL）→ 确认）；④ Tester 跑完停在 await_tester_confirm
        （确认测试结果）；⑤ Reviewer 跑完停在 await_reviewer_confirm（确认审阅结果）；
        任意非终态可 step_back 返回上一步（清掉下游产物，不丢上游）。
    分支：exit（Router 出口）/ spec_rejected（审批 1 驳回）/ await_repair_decision
        → （同意）await_developer（attempt+1）
        → （拒绝或用尽修复次数）human_required

所有产物落 runs/console/<sid>/（session.json / trace.jsonl / specs/ / tests/ /
attempts/a<n>/{ddl,load}.sql + tester_report.json + verdict.json / sandboxes/），
不写 build/devagent/ 下的冻结DDL与结果卡。
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import shutil
import threading
import time
import uuid
from datetime import datetime
from difflib import SequenceMatcher
from pathlib import Path

import duckdb

import yaml

from . import demand, developer, harness, reviewer, router, tester
from .sandbox import BASE_DB, RUNS
from .spec import analyst, new_demand, validate as spec_validate

CONSOLE_DIR = RUNS / "console"
MAX_REPAIRS = 2
SCHEMA = "devagent.console.session/v1"
DEFAULT_OPERATOR = "数据研发工程师"   # 工作台身份固定：提交与审批均为数据研发工程师，不再逐处索要姓名

_SID_RE = re.compile(r"^[A-Za-z0-9_-]{4,64}$")
_GLOCK = threading.RLock()
_LOCKS: dict[str, threading.RLock] = {}

TERMINAL_STATUS = ("exited", "done", "human_required", "rejected")

# 返回上一步：确定性前驱映射（分支阶段 await_repair_decision 动态判定）
BACK_MAP = {
    "routed_develop": "new",
    "spec_draft": "routed_develop",
    "await_developer": "spec_draft",
    "await_developer_confirm": "await_developer",
    "await_tester": "await_developer_confirm",
    "await_tester_confirm": "await_tester",
    "await_reviewer": "await_tester_confirm",
    "await_reviewer_confirm": "await_reviewer",
    "await_final_approval": "await_reviewer_confirm",
}


class WorkflowError(Exception):
    """工作台会话操作错误。

    code：bad_request（入参/DDL不合规）、not_found（会话不存在）、stage（当前阶段不允许该操作）。
    """

    def __init__(self, message: str, code: str = "bad_request"):
        super().__init__(message)
        self.code = code


# --------------------------------------------------------------------------- #
# 基础工具
# --------------------------------------------------------------------------- #
def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _lock(sid: str) -> threading.RLock:
    with _GLOCK:
        lk = _LOCKS.get(sid)
        if lk is None:
            lk = threading.RLock()
            _LOCKS[sid] = lk
        return lk


def _base(console_dir: Path | str | None) -> Path:
    return Path(console_dir) if console_dir else CONSOLE_DIR


def _session_dir(sid: str, console_dir: Path | str | None = None) -> Path:
    sid = str(sid or "")
    if not _SID_RE.match(sid):
        raise WorkflowError(f"非法会话 ID：{sid!r}", code="not_found")
    return _base(console_dir) / sid


def _read_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return None


def _write_json(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2, default=str) + "\n",
                    encoding="utf-8")


def _entries() -> dict[str, dict]:
    return {e["id"]: e for e in analyst.load_tasks()}


def _registry_deviation(spec: dict) -> list[str]:
    """模板任务的 spec 偏离 tasks.yaml 条目（改表名 / 粒度 / 来源 / 回刷）→ 不再视为原任务。

    命中已有需求 / 直接选已注册任务起草后，人工在审批① 改表粒度 / 指标 / 表名另建一张新表：
    返回的差异清单非空即需另起新任务号（N<yymmdd>_<hex>），否则 validate 会按原任务集拒绝。
    """
    tid = str((spec or {}).get("task_id") or "")
    entry = _entries().get(tid)
    if entry is None:
        return []
    diffs: list[str] = []
    tgt = spec.get("target") if isinstance(spec.get("target"), dict) else {}
    if entry.get("target_table") and tgt.get("table") != entry["target_table"]:
        diffs.append(f"目标表 {entry['target_table']} → {tgt.get('table')}")
    if entry.get("target_grain") and tgt.get("grain") != entry["target_grain"]:
        diffs.append(f"粒度 {entry['target_grain']} → {tgt.get('grain')}")
    if entry.get("source_tables") is not None and list(spec.get("source_tables") or []) != list(entry.get("source_tables") or []):
        diffs.append("来源表变化")
    want_rr = {"mode": "full"} if entry.get("refresh_range") == "full" else entry.get("refresh_range")
    if want_rr is not None and spec.get("refresh_range") != want_rr:
        diffs.append("回刷窗口变化")
    return diffs


def _detach_new_task(spec: dict) -> tuple[dict, str | None, list[str]]:
    """偏离已注册任务条目的模板草案 → 另起新任务号（N...），按新表 / 新需求路径冻结与下游。

    未偏离（含新需求 N 任务、改注释等非结构编辑）原样返回；偏离时返回 (新 spec, 原任务号, 改动清单)。
    """
    diffs = _registry_deviation(spec)
    if not diffs:
        return spec, None, []
    old_tid = str(spec.get("task_id") or "")
    new_tid = new_demand.new_task_id()
    out = copy.deepcopy(spec)
    out["task_id"] = new_tid
    tgt = out.get("target") if isinstance(out.get("target"), dict) else {}
    entry = _entries().get(old_tid) or {}
    note = f"另建新任务 {old_tid} → {new_tid}（基于任务模板修改，按新表 / 新需求走冻结与下游）"
    if tgt.get("table") and tgt.get("table") == entry.get("target_table"):
        note += f"；注意目标表仍是原任务同名表 {tgt.get('table')}，如需新表请改 DDL 目标表名"
    return out, old_tid, diffs + [note]


def _role_label(role: str) -> str:
    r = str(role or "").strip().lower()
    return router.INTERNAL_ROLES.get(r) or router.EXTERNAL_ROLES.get(r) or "未知角色"


def _log(session: dict, d: Path, role: str, action: str, status: str = "ok",
         summary: str = "", **fields) -> dict:
    """追加一条会话步骤日志（同时写 trace.jsonl，字段与 loop 的 trace 对齐）。"""
    seq = len(session.get("steps") or []) + 1
    ev = {"seq": seq, "ts": _now(), "role": role, "action": action, "status": status,
          "summary": summary}
    ev.update(harness.event_meta(role, status))
    if role == "Router":
        ev["model"] = "deterministic:router"
    ev.update(fields)
    session.setdefault("steps", []).append(ev)
    with (d / "trace.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(ev, ensure_ascii=False, default=str) + "\n")
    return ev


def _save(session: dict, d: Path) -> None:
    session["updated_at"] = _now()
    _write_json(d / "session.json", session)


def _attempt_rec(session: dict, attempt: int) -> dict:
    """取/建当前轮 attempt 记录（就地改 session["attempts"]）。"""
    attempts = session.setdefault("attempts", [])
    for a in attempts:
        if a.get("attempt") == attempt:
            return a
    rec = {"attempt": attempt, "developer": None, "tester": None, "reviewer": None,
           "reasons": [], "at": _now()}
    attempts.append(rec)
    return rec


def _truncate_sandbox_dbs(d: Path) -> None:
    """把本会话沙箱的 work.duckdb 副本截断为 0 字节（SQL 产物已落盘，保留目录结构）。"""
    sb = d / "sandboxes"
    if sb.is_dir():
        for db in sb.glob("*/work.duckdb"):
            try:
                db.write_bytes(b"")
            except OSError:
                pass


def _back_target(session: dict, d: Path) -> str | None:
    """返回上一步的目标阶段；终态返回 None。"""
    stage = session.get("stage")
    if stage in BACK_MAP:
        return BACK_MAP[stage]
    if stage == "await_repair_decision":
        att = int(session.get("attempt") or 0)
        vd = _read_json(d / "attempts" / f"a{att}" / "verdict.json")
        if isinstance(vd, dict) and vd.get("verdict") == "reject":
            return "await_reviewer_confirm"
        return "await_developer"
    return None


# --------------------------------------------------------------------------- #
# 任务目录 / 自由文本候选匹配
# --------------------------------------------------------------------------- #
def task_catalog() -> list[dict]:
    """20 条任务目录（含 kind / is_spec），供工作台选择任务。"""
    out = []
    for e in analyst.load_tasks():
        is_spec = bool(analyst.is_spec_task(e))
        if e.get("category") == "D":
            kind = "negative_route"
        elif is_spec:
            kind = "sql_build"
        else:
            kind = "process_guard"
        out.append({
            "id": e["id"], "category": e.get("category"), "kind": kind, "is_spec": is_spec,
            "raw": e.get("raw"), "target_table": e.get("target_table"),
            "target_grain": e.get("target_grain"), "source_tables": e.get("source_tables") or [],
            "expect": e.get("expect"),
        })
    return out


def task_candidates(text: str, *, top: int = 3) -> list[dict]:
    """自由文本 → 最接近的已注册单表任务候选（按原话相似度 + 表名命中加权，确定性）。"""
    text = (text or "").strip()
    if not text:
        return []
    sem = spec_validate.load_semantics()
    tables_hit = {h["target"] for h in analyst.semantic_hits(text, sem) if h["kind"] == "table"}
    scored: list[tuple[float, str]] = []
    for e in analyst.load_tasks():
        if not analyst.is_spec_task(e):
            continue
        ratio = SequenceMatcher(None, text, str(e.get("raw") or "")).ratio()
        score = ratio
        if e.get("target_table") and str(e["target_table"]) in text:
            score += 0.25
        if tables_hit & set(e.get("source_tables") or []):
            score += 0.05
        scored.append((round(min(score, 1.0), 3), e["id"]))
    scored.sort(key=lambda x: (-x[0], x[1]))
    return [{"task_id": tid, "score": s} for s, tid in scored[:max(int(top), 1)]]


# --------------------------------------------------------------------------- #
# 会话读写 / 详情
# --------------------------------------------------------------------------- #
def _new_session(sid: str, text: str, role: str) -> dict:
    now = _now()
    return {
        "schema": SCHEMA,
        "id": sid,
        "created_at": now,
        "updated_at": now,
        "status": "active",       # active / exited / done / human_required / rejected
        "stage": "new",
        "input": {"text": text, "role": role, "role_label": _role_label(role)},
        "router": None,
        "task_id": None,
        "candidates": [],
        "recommendation": None,   # Router 后算的已有需求命中 / 已上线表推荐（含查询 SQL）
        "draft_source": None,     # registry（任务集模板） / llm_new（新需求 LLM 起草）
        "new_demand": None,       # 新需求起草留档（text / model / usage / attempts / base_spec）
        "spec": None,
        "approval": None,
        "attempt": 0,
        "attempts_used": 0,
        "repairs_used": 0,
        "max_repairs": MAX_REPAIRS,
        "attempts": [],
        "last_reasons": [],
        "feedback": None,
        "steps": [],
        "final": None,
        "note": "",
        "archived": False,
        "archived_at": None,
    }


def _detail(session: dict, d: Path) -> dict:
    """会话详情：附带当前轮产物文件内容（DDL / 装载 SQL / Tester 报告 / Reviewer 裁决）。"""
    out = copy.deepcopy(session)
    att = int(session.get("attempt") or 0)
    a_dir = d / "attempts" / f"a{att}"
    artifacts = {
        "attempt": att,
        "ddl_sql": "",
        "load_sql": "",
        "tester_report": _read_json(a_dir / "tester_report.json"),
        "verdict": _read_json(a_dir / "verdict.json"),
    }
    for key, fn in (("ddl_sql", "ddl.sql"), ("load_sql", "load.sql")):
        p = a_dir / fn
        if p.exists():
            artifacts[key] = p.read_text(encoding="utf-8")
    out["artifacts"] = artifacts
    bt = _back_target(session, d)
    out["can_back"] = bt is not None
    out["back_to"] = bt
    try:
        out["ddl_preview"] = ddl_preview(session.get("spec")) if session.get("spec") else None
    except Exception:  # noqa: BLE001
        out["ddl_preview"] = None
    out["archived"] = bool(session.get("archived"))
    out["archived_at"] = session.get("archived_at")
    nd = session.get("new_demand")
    if isinstance(nd, dict):  # base_spec 与 session.spec 重复，不下发
        out["new_demand"] = {k: copy.deepcopy(v) for k, v in nd.items() if k != "base_spec"}
    else:
        out["new_demand"] = None
    out["draft_source"] = copy.deepcopy(session.get("draft_source"))
    out["recommendation"] = copy.deepcopy(session.get("recommendation"))
    tid = session.get("task_id")
    tests_yaml = (d / "tests" / str(tid) / "tests.yaml") if tid else None
    out["files"] = {
        "session_dir": str(d),
        "session_json": str(d / "session.json"),
        "trace_jsonl": str(d / "trace.jsonl"),
        "specs_dir": str(d / "specs") if (d / "specs").is_dir() else None,
        "tests_yaml": str(tests_yaml) if tests_yaml and tests_yaml.exists() else None,
        "attempt_dir": str(a_dir) if a_dir.is_dir() else None,
    }
    return out


def _hive_type(t: str) -> str:
    """语义层 / DuckDB 类型 → HiveSQL 类型（审批① DDL 预览用）。"""
    t = (t or "").strip().lower()
    if t.startswith("decimal") or t.startswith("numeric"):
        m = re.match(r"(?:decimal|numeric)\((\d+)\s*,\s*(\d+)\)", t)
        return f"DECIMAL({m.group(1)},{m.group(2)})" if m else "DECIMAL(18,2)"
    if t in ("bigint", "int8", "long"):
        return "BIGINT"
    if t in ("int", "integer", "int4"):
        return "INT"
    if t in ("double", "float8", "float", "real"):
        return "DOUBLE"
    return "STRING"


def _sql_comment(v) -> str:
    return str(v or "").replace("'", "''").replace("\n", " ").strip()


def _source_ddl(sem: dict, name: str) -> str:
    """源表 DDL（HiveSQL 口径：分区字段 + 字段 COMMENT + 暴露级别标注），供审批① 对照确认。"""
    tab = (sem.get("tables") or {}).get(name)
    if not tab:
        return f"-- 源表 {name} 不在语义层"
    lines = [f"-- 源表 adadm.{name} · {tab.get('cn', '')}（刷新：{tab.get('refresh', '—')}）"]
    lines.append(f"CREATE TABLE IF NOT EXISTS adadm.{name} (")
    cols = tab.get("columns") or []
    normal = [c for c in cols if c["n"] != "dt"]
    part = [c for c in cols if c["n"] == "dt"]
    body = []
    for c in normal:
        exp = c.get("exposure", "query")
        tag = "" if exp == "query" else f" [{exp}]"
        body.append(f"  {c['n']} {_hive_type(c.get('type', 'string'))} "
                    f"COMMENT '{_sql_comment((c.get('cn', '') or '') + tag)}'")
    lines.append(",\n".join(body) if body else "  -- （仅分区字段）")
    lines.append(f") COMMENT '{_sql_comment(tab.get('cn', ''))}'")
    if part:
        lines.append(f"PARTITIONED BY (dt STRING COMMENT "
                     f"'{_sql_comment(part[0].get('cn') or '分区日期')}（yyyyMMdd）')")
    lines.append("STORED AS PARQUET;")
    return "\n".join(lines)


def _hive_target_ddl(plan: dict, spec: dict, sem: dict) -> str:
    """目标表 HiveSQL 建表口径：dt 单列为分区字段，其余每个字段带 COMMENT，并带表 COMMENT。"""
    target = plan["target"]
    grain = (spec.get("target") or {}).get("grain") or ""
    tab_meta = (sem.get("tables") or {}).get(target) or {}
    tcn = tab_meta.get("cn") or f"{plan.get('layer', 'mid')} 层汇总表（粒度：{grain}）"
    cols = plan["columns"]
    normal = [c for c in cols if c["name"] != "dt"]
    dt_col = next((c for c in cols if c["name"] == "dt"), None)
    has_dt = dt_col is not None or "dt" in (plan.get("grain_keys") or [])
    lines = [
        f"-- 目标表 adadm.{target} · {tcn}（分区表：dt）",
        f"CREATE TABLE IF NOT EXISTS adadm.{target} (",
    ]
    body = [f"  {c['name']} {_hive_type(c['type'])} COMMENT '{_sql_comment(c.get('cn') or c['name'])}'"
            for c in normal]
    lines.append(",\n".join(body) if body else "  -- （仅分区字段）")
    lines.append(f") COMMENT '{_sql_comment(tcn)}'")
    if has_dt:
        dt_cn = _sql_comment((dt_col or {}).get("cn") or "分区日期")
        lines.append(f"PARTITIONED BY (dt STRING COMMENT '{dt_cn}（yyyyMMdd）')")
    lines.append("STORED AS PARQUET;")
    return "\n".join(lines) + "\n"


def ddl_preview(spec: dict | None, *, sem: dict | None = None) -> dict:
    """DDL → 目标表建表 DDL 预览（HiveSQL 口径：分区字段 + 字段 COMMENT）+ 源表结构。

    ``target_ddl`` 为审批① 展示的 HiveSQL 建表口径；``sandbox_ddl`` 为 Developer 在 DuckDB
    沙箱实际执行的 DDL（留档对照）。只生成不执行；DDL编辑后实时调用（不落盘）；
    校验不过 / 计划推不出时 ok=False 并带原因。
    """
    spec = spec if isinstance(spec, dict) else {}
    sem = sem or spec_validate.load_semantics()
    out = {
        "ok": False, "error": "", "target_ddl": "", "sandbox_ddl": "", "columns": [],
        "target_table": (spec.get("target") or {}).get("table") or "",
        "source_ddl": [{"table": t, "ddl": _source_ddl(sem, str(t))}
                       for t in (spec.get("source_tables") or [])],
    }
    try:
        try:
            analyst.assert_valid(spec)
        except Exception:  # noqa: BLE001
            # 模板任务被改表 / 粒度：按「另建新任务」试算（N 号不受原任务集表/粒度约束），仍不落盘
            probe, detach_from, _diffs = _detach_new_task(spec)
            if not detach_from:
                raise
            analyst.assert_valid(probe)
            spec = probe
            out["detached_preview"] = True
        plan = developer.plan_build(spec, sem)
        out["sandbox_ddl"] = developer.build_ddl(plan)
        out["target_ddl"] = _hive_target_ddl(plan, spec, sem)
        out["columns"] = [{"name": c["name"], "type": c["type"],
                           "agg": c.get("agg") or "", "cn": c.get("cn", "")}
                          for c in plan["columns"]]
        out["ok"] = True
    except Exception as exc:  # noqa: BLE001
        out["error"] = str(exc)
    return out


# --------------------------------------------------------------------------- #
# 审批①：DDL 手工修改 → 反向同步 spec JSON（阶段 8.11）
# --------------------------------------------------------------------------- #
_DDL_COL_RE = re.compile(
    r"^([A-Za-z_][A-Za-z0-9_]*)\s+([A-Za-z]+(?:\s*\(\s*\d+\s*(?:,\s*\d+\s*)?\))?)"
    r"\s*(?:COMMENT\s+'((?:[^']|'')*)')?$", re.I)
_DDL_TYPES_SUPPORTED = {"STRING", "BIGINT", "INT", "DOUBLE"}


def _parse_hive_ddl(ddl: str) -> dict:
    """解析审批① 展示形式的 HiveSQL 建表 DDL（列名 / 类型 / COMMENT / 分区 dt / 表名）。"""
    raw = str(ddl or "").replace("\r\n", "\n")
    text = "\n".join(line for line in raw.splitlines() if not line.strip().startswith("--"))
    m = re.search(r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?(?:adadm\.)?"
                  r"([A-Za-z_][A-Za-z0-9_]*)", text, re.I)
    if not m:
        raise WorkflowError("DDL 解析失败：缺少 CREATE TABLE <目标表> 语句")
    table = m.group(1)
    start = text.find("(", m.end())
    if start < 0:
        raise WorkflowError("DDL 解析失败：缺少字段列表 ( ... )")
    depth, end = 0, -1
    for i in range(start, len(text)):
        ch = text[i]
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                end = i
                break
    if end < 0:
        raise WorkflowError("DDL 解析失败：字段列表括号不匹配")
    body = text[start + 1:end]
    parts: list[str] = []
    buf: list[str] = []
    depth = 0
    in_str = False
    i = 0
    while i < len(body):
        ch = body[i]
        if in_str:
            buf.append(ch)
            if ch == "'":
                if i + 1 < len(body) and body[i + 1] == "'":
                    buf.append("'")
                    i += 2
                    continue
                in_str = False
        elif ch == "'":
            in_str = True
            buf.append(ch)
        elif ch == "(":
            depth += 1
            buf.append(ch)
        elif ch == ")":
            depth -= 1
            buf.append(ch)
        elif ch == "," and depth == 0:
            parts.append("".join(buf).strip())
            buf = []
        else:
            buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        parts.append(tail)
    cols: list[dict] = []
    seen: set[str] = set()
    for part in parts:
        part = " ".join(part.split())
        if not part:
            continue
        pm = _DDL_COL_RE.match(part)
        if not pm:
            raise WorkflowError(
                f"DDL 解析失败：无法识别字段定义 {part!r}（应形如 `col STRING COMMENT '中文名'`）")
        name = pm.group(1)
        typ = pm.group(2).upper().replace(" ", "")
        cmt = (pm.group(3) or "").replace("''", "'").strip()
        base = typ.split("(")[0]
        if base not in _DDL_TYPES_SUPPORTED and base != "DECIMAL":
            raise WorkflowError(
                f"DDL 字段 {name} 类型不支持：{typ}（仅支持 STRING / BIGINT / INT / DOUBLE / DECIMAL(p,s)）")
        if name in seen:
            raise WorkflowError(f"DDL 字段名重复：{name}")
        seen.add(name)
        cols.append({"name": name, "type": typ, "comment": cmt})
    if not cols:
        raise WorkflowError("DDL 解析失败：字段列表为空")
    has_part = bool(re.search(r"PARTITIONED\s+BY", text, re.I))
    pm = re.search(r"PARTITIONED\s+BY\s*\(\s*dt\s+STRING(?:\s+COMMENT\s+'((?:[^']|'')*)')?\s*\)",
                   text, re.I)
    if has_part and not pm:
        raise WorkflowError("DDL 分区定义无法识别：仅支持 PARTITIONED BY (dt STRING COMMENT '...')")
    dt_cmt = (pm.group(1) or "").replace("''", "'").strip() if pm else ""
    return {"table": table, "columns": cols, "partition_dt": has_part, "dt_comment": dt_cmt}


def _hive_to_spec_type(typ: str) -> str:
    t = typ.strip()
    base = t.split("(")[0].upper()
    if base == "DECIMAL":
        return "decimal" + t[len("DECIMAL"):].lower()
    return base.lower()


def _ddl_rename_in_build(build: dict, ren: dict[str, str]) -> None:
    """build 计划里引用被改名列表的字段同步改名（day / window / ratio / add / joins / output_columns）。"""
    if not ren:
        return
    for d in build.get("day_columns") or []:
        if isinstance(d, dict) and d.get("name") in ren:
            d["name"] = ren[d["name"]]
    for w in build.get("window_columns") or []:
        if not isinstance(w, dict):
            continue
        if w.get("name") in ren:
            w["name"] = ren[w["name"]]
        if w.get("base") in ren:
            w["base"] = ren[w["base"]]
    for r in build.get("ratio_columns") or []:
        if not isinstance(r, dict):
            continue
        for k in ("name", "num", "den"):
            if r.get(k) in ren:
                r[k] = ren[r[k]]
    for a in build.get("add_columns") or []:
        if not isinstance(a, dict):
            continue
        if a.get("name") in ren:
            a["name"] = ren[a["name"]]
        if isinstance(a.get("terms"), list):
            a["terms"] = [ren.get(x, x) for x in a["terms"]]
    for j in build.get("joins") or []:
        if isinstance(j, dict) and isinstance(j.get("columns"), list):
            j["columns"] = [ren.get(x, x) for x in j["columns"]]
    if isinstance(build.get("output_columns"), list):
        build["output_columns"] = [ren.get(x, x) for x in build["output_columns"]]


def _ddl_drop_in_build(build: dict, name: str, grain_keys: list[str]) -> None:
    """build 计划里删除被 DDL 删掉的输出列；被其他派生列引用时拒绝。"""
    if name in grain_keys:
        raise WorkflowError(f"DDL 不能删除粒度键列：{name}")
    refs: list[str] = []
    for w in build.get("window_columns") or []:
        if isinstance(w, dict) and (w.get("base") == name or w.get("name") == name):
            refs.append(f"窗口列 {w.get('name')}")
    for r in build.get("ratio_columns") or []:
        if isinstance(r, dict) and name in (r.get("name"), r.get("num"), r.get("den")):
            refs.append(f"比率列 {r.get('name')}")
    for a in build.get("add_columns") or []:
        if isinstance(a, dict) and (a.get("name") == name or name in (a.get("terms") or [])):
            refs.append(f"加法列 {a.get('name')}")
    if refs:
        raise WorkflowError(
            f"DDL 删除列「{name}」会影响 build 派生列（{'、'.join(refs)}），请先在 JSON 中调整 build")
    build["day_columns"] = [d for d in (build.get("day_columns") or [])
                            if not (isinstance(d, dict) and d.get("name") == name)]
    for j in build.get("joins") or []:
        if isinstance(j, dict) and isinstance(j.get("columns"), list):
            j["columns"] = [x for x in j["columns"] if x != name]
    if isinstance(build.get("output_columns"), list):
        build["output_columns"] = [x for x in build["output_columns"] if x != name]


def ddl_sync(spec: dict | None, ddl: str) -> dict:
    """审批① 手工修改 DDL → 反向同步 spec JSON（不落盘；确认冻结时才生效）。

    支持：改字段 COMMENT（→ output_columns.cn）/ 类型 / 列顺序、列重命名（同步 build 引用）、
    删除未被依赖的列、按任务集允许的表名；新增列需在 JSON build 中声明口径（有 build 时拒绝自动加列）。
    解析或校验不过抛 WorkflowError（bad_request），调用方保持原 JSON 不变。
    """
    if not isinstance(spec, dict):
        raise WorkflowError("DDL 草案必须是 JSON 对象")
    parsed = _parse_hive_ddl(ddl)
    new = copy.deepcopy(spec)
    changes: list[str] = []
    target = new.get("target") if isinstance(new.get("target"), dict) else {}
    old_table = str(target.get("table") or "")
    if parsed["table"] != old_table:
        table = parsed["table"]
        if not spec_validate.TABLE_RE.match(table):
            raise WorkflowError(f"DDL 表名命名不合规：{table}（应 (mid|adm|dim)_xxx_1d|_ds|_df）")
        layer = table.split("_", 1)[0]
        target["table"] = table
        target["layer"] = layer
        changes.append(f"目标表 {old_table} → {table}")

    old_ocs = [c for c in (new.get("output_columns") or []) if isinstance(c, dict)]
    old_names = [str(c.get("name") or "") for c in old_ocs]
    old_map = {str(c.get("name")): c for c in old_ocs}
    grain_keys = [x.strip() for x in re.split(
        r"\s*×\s*|\s+[xX]\s+", str(target.get("grain") or "")) if x.strip()]

    # 组装 DDL 输出列（普通列顺序 + dt 分区列回到原位置，保持 spec 输出列顺序稳定）
    cols = [dict(c) for c in parsed["columns"] if c["name"] != "dt" or not parsed["partition_dt"]]
    if parsed["partition_dt"]:
        dt_cmt = parsed["dt_comment"]
        for suffix in ("（yyyyMMdd）", "(yyyyMMdd)", " (yyyyMMdd)"):
            if dt_cmt.endswith(suffix):
                dt_cmt = dt_cmt[:-len(suffix)].strip()
                break
        dt_col = {"name": "dt", "type": "STRING", "comment": dt_cmt or "分区日期"}
        if "dt" in old_names:
            cols.insert(old_names.index("dt"), dt_col)
        else:
            cols.append(dt_col)
    elif "dt" in old_names and not any(c["name"] == "dt" for c in cols):
        raise WorkflowError("DDL 缺少分区字段 PARTITIONED BY (dt STRING COMMENT '...')，无法同步")
    new_names = [c["name"] for c in cols]
    miss_grain = [k for k in grain_keys if k not in new_names]
    if miss_grain:
        raise WorkflowError(f"DDL 缺少粒度键列：{miss_grain}（需在 JSON 中改粒度后再改 DDL）")

    build = new.get("build") if isinstance(new.get("build"), dict) else None
    auto_names: list[str] = []
    if build is None:
        # 最小闭环（无 build）：DDL 里的度量列由源表可加数值列自动派生，不在 spec.output_columns 里；
        # 这些自动列只读（类型/COMMENT 来自语义层），不参与 JSON 增删改，保证原样 DDL 往返零改动。
        try:
            plan = developer.plan_build(spec)
        except Exception as exc:  # noqa: BLE001
            raise WorkflowError(f"无法基于当前 DDL 草案推演加工计划：{exc}") from exc
        plan_map = {c["name"]: c for c in (plan.get("columns") or [])}
        auto_names = [n for n in plan_map if n not in set(old_names) and n != "dt"]
    else:
        plan_map = {}
    auto_bad: list[str] = []
    for c in cols:
        if c["name"] in auto_names:
            pc = plan_map[c["name"]]
            exp_type = _hive_type(pc.get("type") or "string")
            exp_cn = pc.get("cn") or c["name"]
            if c["type"] != exp_type or (c.get("comment") or "") != exp_cn:
                auto_bad.append(c["name"])
    missing_auto = [n for n in auto_names if n not in new_names]
    if auto_bad or missing_auto:
        raise WorkflowError(
            "列 " + "、".join(auto_bad + missing_auto) +
            " 是源表自动派生的度量列（当前任务无 build 计划），其类型/COMMENT 由语义层决定，"
            "无法通过审批① DDL 同步到 JSON；可改输出列（" + "、".join(old_names) +
            "）或让 Analyst 重起草")

    # 识别重命名 / 新增 / 删除（只针对 spec.output_columns 里的列；自动派生列已剔除）
    ren: dict[str, str] = {}
    old_set = set(old_names)
    parsed_base = [n for n in new_names if n not in set(auto_names)]
    new_set = set(parsed_base)
    for i in range(min(len(old_names), len(parsed_base))):
        o, n = old_names[i], parsed_base[i]
        if o != n and o not in new_set and n not in old_set and o not in ren.values():
            ren[o] = n
    renamed_to = {v: k for k, v in ren.items()}
    added = [n for n in parsed_base if n not in old_set and n not in renamed_to]
    removed = [o for o in old_names if o not in new_set and o not in ren]

    if build is not None:
        if added:
            raise WorkflowError(
                f"DDL 新增列「{', '.join(added)}」无法自动推导加工口径：请在 JSON 的 build 中声明来源/聚合后再改 DDL"
                "（DDL 可直接改列名、COMMENT、类型、顺序或删除列）")
        _ddl_rename_in_build(build, ren)
        for n in removed:
            _ddl_drop_in_build(build, n, grain_keys)
    elif added:
        # 无 build 的最小闭环：允许把源表已有可查询列（或已授权 restricted 列）加入输出列
        sem = spec_validate.load_semantics()
        allowed_restricted = set(new.get("restricted_columns") or [])
        src_cols: set[str] = set()
        for t in (new.get("source_tables") or []):
            tab = (sem.get("tables") or {}).get(t) or {}
            for c in tab.get("columns") or []:
                lv = c.get("exposure", "query")
                if lv == "query" or (lv == "restricted" and c["n"] in allowed_restricted):
                    src_cols.add(c["n"])
        bad_add = [n for n in added if n not in src_cols]
        if bad_add:
            raise WorkflowError(
                f"DDL 新增列「{', '.join(bad_add)}」不在源表可查询列中（无法自动推导加工口径）")
    for k, v in ren.items():
        changes.append(f"列改名 {k} → {v}")
    for n in removed:
        changes.append(f"删除列 {n}")
    for n in added:
        changes.append(f"新增列 {n}")

    # metrics / mapping 仍指向语义层指标（列改名不改变已收录指标名，避免校验悬空）

    # 重建 output_columns（按 DDL 顺序与注释 / 类型；自动派生列不进 spec）
    new_ocs: list[dict] = []
    for c in cols:
        name = c["name"]
        if name in auto_names:
            continue
        old = old_map.get(renamed_to.get(name, name)) or old_map.get(name) or {}
        typ = _hive_to_spec_type(c["type"])
        cn = c.get("comment") or old.get("cn") or name
        oc = {"name": name, "type": typ, "cn": cn}
        if old.get("note"):
            oc["note"] = old["note"]
        if old.get("type") and old.get("type") != typ:
            changes.append(f"列 {name} 类型 {old.get('type')} → {typ}")
        if old.get("cn") and old.get("cn") != cn:
            changes.append(f"列 {name} 注释 {old.get('cn')} → {cn}")
        new_ocs.append(oc)
    if [c["name"] for c in new_ocs] != old_names and not ren and not added and not removed:
        changes.append("列顺序调整")
    new["output_columns"] = new_ocs
    if build is not None:
        build["output_columns"] = [c["name"] for c in new_ocs]

    # 模板任务改表名 / 粒度 / 指标另建新表 → 自动另起新任务号（N...），不再受原任务集约束
    new, detach_from, detach_changes = _detach_new_task(new)
    if detach_from:
        changes.extend(c for c in detach_changes if c not in changes)

    # 最终交给校验器与预览兜底
    try:
        analyst.assert_valid(new)
    except Exception as exc:  # noqa: BLE001
        raise WorkflowError(f"DDL 同步后 DDL 定义不合规：{exc}") from exc
    preview = ddl_preview(new)
    if not preview.get("ok"):
        raise WorkflowError(f"DDL 同步后无法生成建表口径：{preview.get('error') or '未知错误'}")
    return {"spec": new, "preview": preview, "changes": changes}


def create_session(text: str, role: str = "data_engineer", *,
                   console_dir: Path | str | None = None) -> dict:
    """新建会话（只记录需求原文与提交角色，等待执行「① 路由分诊」）。"""
    text = str(text or "").strip()
    if not text:
        raise WorkflowError("需求原文不能为空")
    role = str(role or "data_engineer").strip().lower() or "data_engineer"
    sid = f"c{datetime.now().strftime('%y%m%d_%H%M%S')}_{uuid.uuid4().hex[:4]}"
    d = _session_dir(sid, console_dir)
    with _lock(sid):
        d.mkdir(parents=True, exist_ok=True)
        (d / "trace.jsonl").write_text("", encoding="utf-8")
        session = _new_session(sid, text, role)
        _log(session, d, "Human", "create_session", "ok",
             summary=f"提交需求（角色：{session['input']['role_label']} / {role}）")
        _save(session, d)
        return _detail(session, d)


def get_session(sid: str, *, console_dir: Path | str | None = None) -> dict | None:
    try:
        d = _session_dir(sid, console_dir)
    except WorkflowError:
        return None
    p = d / "session.json"
    if not p.exists():
        return None
    doc = _read_json(p)
    if not isinstance(doc, dict):
        return None
    return _detail(doc, d)


def list_sessions(*, console_dir: Path | str | None = None, limit: int = 20,
                  include_archived: bool = False) -> list[dict]:
    """会话列表；默认隐藏已归档会话（include_archived=True 时才返回）。"""
    base = _base(console_dir)
    if not base.is_dir():
        return []
    rows = []
    for p in base.glob("*/session.json"):
        doc = _read_json(p)
        if not isinstance(doc, dict):
            continue
        archived = bool(doc.get("archived"))
        if archived and not include_archived:
            continue
        rows.append({
            "id": doc.get("id") or p.parent.name,
            "created_at": doc.get("created_at"),
            "updated_at": doc.get("updated_at"),
            "stage": doc.get("stage"),
            "status": doc.get("status"),
            "task_id": doc.get("task_id"),
            "text": str((doc.get("input") or {}).get("text") or "")[:80],
            "attempts_used": doc.get("attempts_used"),
            "archived": archived,
            "archived_at": doc.get("archived_at"),
        })
    rows.sort(key=lambda r: str(r.get("updated_at") or ""), reverse=True)
    return rows[:max(int(limit), 1)]


def archive_session(sid: str, *, archived: bool = True,
                    console_dir: Path | str | None = None) -> dict:
    """归档 / 取消归档会话（只改元数据、不删产物；已归档会话从默认列表隐藏）。"""
    with _lock(sid):
        session, d = _load_for_update(sid, console_dir)
        want = bool(archived)
        if bool(session.get("archived")) != want:
            session["archived"] = want
            session["archived_at"] = _now() if want else None
            _log(session, d, "Human", "archive_session" if want else "unarchive_session", "ok",
                 summary=f"{'归档' if want else '取消归档'}会话 {sid}（产物保留在 {d}）")
            _save(session, d)
        return _detail(session, d)


def delete_session(sid: str, *, console_dir: Path | str | None = None) -> dict:
    """删除一条会话目录（含 session.json / trace / 冻结DDL / 沙箱目录）。"""
    with _lock(sid):
        d = _session_dir(sid, console_dir)
        if not (d / "session.json").exists():
            raise WorkflowError(f"会话不存在：{sid}", code="not_found")
        try:
            shutil.rmtree(d)
        except OSError as exc:
            raise WorkflowError(f"删除会话失败：{exc}") from exc
        with _GLOCK:
            _LOCKS.pop(sid, None)
        return {"ok": True, "deleted": sid}


def _load_for_update(sid: str, console_dir: Path | str | None) -> tuple[dict, Path]:
    d = _session_dir(sid, console_dir)
    p = d / "session.json"
    if not p.exists():
        raise WorkflowError(f"会话不存在：{sid}", code="not_found")
    doc = _read_json(p)
    if not isinstance(doc, dict):
        raise WorkflowError(f"会话文件损坏：{p}", code="not_found")
    return doc, d


def _require_stage(session: dict, expected: str | tuple[str, ...], action: str) -> None:
    want = (expected,) if isinstance(expected, str) else tuple(expected)
    if session.get("stage") not in want:
        raise WorkflowError(
            f"当前阶段 {session.get('stage')} 不能执行「{action}」（需要 {' / '.join(want)}）",
            code="stage",
        )


# --------------------------------------------------------------------------- #
# 各环单步执行
# --------------------------------------------------------------------------- #
def step_router(sid: str, *, console_dir: Path | str | None = None) -> dict:
    """① Router 路由分诊：develop → 待 Analyst 起草；其余出口 → 结束。"""
    with _lock(sid):
        session, d = _load_for_update(sid, console_dir)
        _require_stage(session, "new", "路由分诊")
        text = session["input"]["text"]
        role = session["input"]["role"]
        try:
            rec = router.route(text, role, run_dir=d, run_id=f"route_{sid}")
        except router.RouterError as exc:
            raise WorkflowError(f"路由失败：{exc}") from exc
        route = rec.get("route")
        intent = rec.get("intent")
        code = (rec.get("reason") or {}).get("code")
        session["router"] = {k: rec.get(k) for k in (
            "route_id", "route", "intent", "reason", "gate", "exit",
            "task_id", "task_category", "enters_main_chain", "rules_hit", "sql",
        )}

        if route == "develop":
            tid = rec.get("task_id")
            entry = _entries().get(tid) if tid else None
            cands = task_candidates(text)
            # 已有需求相似度命中 / 已上线表推荐（命中 > 90% 且目标表已上线 → 推荐已有表 + 查询 SQL）
            try:
                rec_dem = demand.recommend(text, task_id=tid if (entry is not None and analyst.is_spec_task(entry)) else None)
            except Exception as exc:  # noqa: BLE001  推荐失败不影响分诊主流程
                rec_dem = {"threshold": demand.SIMILARITY_THRESHOLD, "text": text,
                           "hit": False, "task_id": None, "similarity": 0.0, "basis": "none",
                           "candidates": [], "recommended": None,
                           "note": f"推荐计算失败：{type(exc).__name__}: {exc}"}
            session["recommendation"] = rec_dem
            rec_summary = ""
            if (rec_dem.get("recommended") or {}).get("table"):
                rec_summary = (f" · 推荐已上线表 adadm.{rec_dem['recommended']['table']}"
                               f"（相似度 {rec_dem.get('similarity', 0) * 100:.1f}%，含查询 SQL）")
            elif rec_dem.get("hit"):
                rec_summary = (f" · 命中已有需求 {rec_dem.get('task_id')}"
                               f"（相似度 {rec_dem.get('similarity', 0) * 100:.1f}%，目标表未上线）")
            if entry is not None and analyst.is_spec_task(entry):
                session["task_id"] = tid
                session["candidates"] = (
                    [{"task_id": tid, "score": 1.0}]
                    + [c for c in cands if c["task_id"] != tid]
                )
                session["stage"] = "routed_develop"
                _log(session, d, "Router", "route", "ok",
                     summary=f"route=develop · intent={intent} · 精确匹配任务 {tid}（{code}）{rec_summary}",
                     route=route, intent=intent, task_id=tid, reason_code=code)
            elif entry is not None:
                # C5 流程守卫型：不产 spec / DDL，不进 Developer 链路
                session["task_id"] = tid
                session["candidates"] = []
                session["stage"] = "exit"
                session["status"] = "exited"
                note = ("流程守卫型任务（C5）：不产 spec / DDL，不进 Developer 开发链路；"
                        "守卫检查（loader / check_naming / 两条反向自测）请在「评测看板」查看。")
                session["note"] = note
                session["final"] = {"kind": "process_guard", "route": route, "task_id": tid,
                                    "message": note}
                _log(session, d, "Router", "route", "ok",
                     summary=f"route=develop · 任务 {tid} 为流程守卫型，转出口说明（不产 SQL）{rec_summary}",
                     route=route, intent=intent, task_id=tid, reason_code=code)
            else:
                session["task_id"] = None
                session["candidates"] = cands
                session["stage"] = "routed_develop"
                _log(session, d, "Router", "route", "ok",
                     summary=f"route=develop · intent={intent} · 未精确命中任务集（自由文本），请选择任务或按新需求起草DDL{rec_summary}",
                     route=route, intent=intent, task_id=None, reason_code=code)
        else:
            session["stage"] = "exit"
            session["status"] = "exited"
            session["final"] = {
                "kind": "router_exit", "route": route, "intent": intent,
                "reason": rec.get("reason"), "exit": rec.get("exit"),
            }
            session["note"] = str((rec.get("reason") or {}).get("message") or "")
            _log(session, d, "Router", "route", "ok",
                 summary=f"route={route} · intent={intent} · {code}（出口结束，不产 SQL）",
                 route=route, intent=intent, reason_code=code)
        _save(session, d)
        return _detail(session, d)


def step_analyst(sid: str, *, task_id: str | None = None, new: bool = False,
                 console_dir: Path | str | None = None) -> dict:
    """② Analyst 起草DDL（不冻结）：已注册任务按任务集模板；新需求走 LLM 起草 + 严格校验。

    - ``task_id`` 给已注册单表任务 → 按任务集条目起草（不调模型）；
    - ``new=True`` → 按全新需求起草：**若 Router 已命中已有需求（推荐了已注册单表任务 / 命中任务）优先按命中任务
      的模板创建**（确定性、不调模型）；命中任务不可用或未命中时才让生成档模型从零起草新 spec
      （``spec.new_demand.draft_new_spec``：语义层白名单 + 校验 + Developer/用例预演 + 失败重试）；
      失败抛 WorkflowError（草案不落盘，会话停在 routed_develop）；
    - 都不给 → 若 Router 推荐了已上线表对应的已注册任务则优先采用该任务（优先推荐已有表）；
      否则用会话里 Router 精确命中的 ``session.task_id``；仍无 → 报错（请选任务或传 new=true）。
    """
    with _lock(sid):
        session, d = _load_for_update(sid, console_dir)
        _require_stage(session, "routed_develop", "Analyst 起草DDL")
        if new:
            text = session["input"]["text"]
            # 阶段 8.12：命中已有需求且用户执意按新需求起草 → 优先按命中任务模板创建（不调模型秒出）；
            # 模板不可用（非单表任务 / 校验失败）再退回 LLM 从零起草。
            rec = session.get("recommendation") or {}
            recm = rec.get("recommended") or {}
            hit_tid = (recm.get("task_id") or rec.get("task_id")) if rec.get("hit") else None
            hit_spec, hit_skip = None, ""
            if hit_tid:
                entry = _entries().get(str(hit_tid))
                if entry is not None and analyst.is_spec_task(entry):
                    try:
                        cand = analyst.draft_spec(entry)
                        analyst.assert_valid(cand)
                        hit_spec = cand
                    except Exception as exc:  # noqa: BLE001
                        hit_skip = f"{type(exc).__name__}: {exc}"
                else:
                    hit_skip = f"任务 {hit_tid} 不是可起草的单表任务"
            if hit_spec is not None:
                spec = hit_spec
                tid = str(hit_tid)
                session["task_id"] = tid
                session["spec"] = spec
                session["approval"] = None
                session["stage"] = "spec_draft"
                session["status"] = "active"
                session["draft_source"] = {
                    "kind": "registry", "task_id": tid, "via_recommend": False,
                    "from_new_request": True,
                }
                session["new_demand"] = {"text": text, "mode": "hit_task_first", "hit_task_id": tid}
                spec_sha = _sha(json.dumps(spec, ensure_ascii=False, sort_keys=True))
                _log(session, d, "Analyst", "draft_new_spec", "ok",
                     summary=(f"新需求起草 {tid}：命中已有任务，优先按任务 {tid} 模板创建（不调 LLM）："
                              f"目标 {spec['target']['table']} · 粒度 {spec['target']['grain']} · "
                              f"输出 {len(spec.get('output_columns') or [])} 列"
                              f"（草案未冻结，待人工审批）"),
                     task_id=tid, spec_sha256=spec_sha, draft_source="registry_hit_task")
                _save(session, d)
                return _detail(session, d)
            try:
                res = new_demand.draft_new_spec(text)
            except new_demand.NewDemandError as exc:
                raise WorkflowError(str(exc)) from exc
            except Exception as exc:  # noqa: BLE001
                raise WorkflowError(f"新需求起草失败：{type(exc).__name__}: {exc}") from exc
            spec = res["spec"]
            tid = spec["task_id"]
            session["task_id"] = tid
            session["spec"] = spec
            session["approval"] = None
            session["stage"] = "spec_draft"
            session["status"] = "active"
            session["draft_source"] = {
                "kind": "llm_new", "model": res.get("model"), "usage": res.get("usage"),
                "attempts": res.get("attempts"),
            }
            session["new_demand"] = {
                "text": text, "model": res.get("model"), "usage": res.get("usage"),
                "attempts": res.get("attempts"), "log": res.get("log") or [],
                "base_spec": copy.deepcopy(spec),
            }
            if hit_skip:
                session["new_demand"]["hit_task_skipped"] = hit_skip
            spec_sha = _sha(json.dumps(spec, ensure_ascii=False, sort_keys=True))
            _log(session, d, "Analyst", "draft_new_spec", "ok",
                 summary=(f"新需求 LLM 起草 {tid}（{res.get('model')}，第 {res.get('attempts')} 次通过校验）："
                          f"目标 {spec['target']['table']} · 粒度 {spec['target']['grain']} · "
                          f"输出 {len(spec.get('output_columns') or [])} 列 · "
                          f"验收 {len(spec.get('acceptance') or [])} 条（草案未冻结，待人工审批）"),
                 task_id=tid, spec_sha256=spec_sha, draft_source="llm_new",
                 model=res.get("model"), attempts=res.get("attempts"),
                 usage=res.get("usage"))
            _save(session, d)
            return _detail(session, d)

        tid = str(task_id or "").strip()
        rec = session.get("recommendation") or {}
        rec_task = (rec.get("recommended") or {}).get("task_id") if rec.get("hit") else None
        via_recommend = False
        if not tid and rec_task:
            tid = str(rec_task)
            via_recommend = True
        if not tid and session.get("task_id"):
            tid = str(session["task_id"])
        if not tid:
            raise WorkflowError(
                "未指定任务：请从候选任务中选择一条（task_id），或按新需求起草（new=true）")
        entry = _entries().get(tid)
        if entry is None:
            raise WorkflowError(f"未知任务：{tid}")
        if not analyst.is_spec_task(entry):
            raise WorkflowError(f"{tid} 不是单表开发任务（D 类出口 / C5 流程守卫不进DDL起草）")
        try:
            spec = analyst.draft_spec(entry)
            analyst.assert_valid(spec)
        except Exception as exc:  # noqa: BLE001
            raise WorkflowError(f"DDL起草失败：{exc}") from exc
        session["task_id"] = tid
        session["spec"] = spec
        session["approval"] = None
        session["stage"] = "spec_draft"
        session["status"] = "active"
        session["draft_source"] = {"kind": "registry", "task_id": tid, "via_recommend": via_recommend}
        if via_recommend:
            session["new_demand"] = None
        spec_sha = _sha(json.dumps(spec, ensure_ascii=False, sort_keys=True))
        _log(session, d, "Analyst", "draft_spec", "ok",
             summary=(f"起草 {tid} DDL：目标 {spec['target']['table']} · 粒度 {spec['target']['grain']} · "
                      f"指标 {len(spec.get('metrics') or [])} 个 · 验收 {len(spec.get('acceptance') or [])} 条"
                      + ("（采用已上线表推荐任务）" if via_recommend else "")
                      + "（草案未冻结，待人工审批）"),
             task_id=tid, spec_sha256=spec_sha)
        _save(session, d)
        return _detail(session, d)


_NL_NAME = r"[A-Za-z][A-Za-z0-9_]*"
_NL_SEP = r"(?:\s*(?:,|，|、|/|和|及|与)\s*)"
_NL_LIST = rf"({_NL_NAME}(?:{_NL_SEP}{_NL_NAME})*)"
_COL = r"(?:输出列|输出字段|结果列|结果字段|字段|列)"
_MET = r"(?:指标|度量)"
_ADD_V = r"(?:加上|新增|增加|添加|追加|补上|补充|补|加(?:个|一个)?|要有|包含|要|带|保留)"
_DEL_V = r"(?:删掉|删除|去掉|去除|移除|删|不要|拿掉|砍掉|剔除)"
_PREFIX = r"^(?:请|帮我|麻烦)?\s*(?:把|将)?\s*"
_SUFFIX = r"^(?:请|帮我|麻烦)?\s*"

_NL_SWITCH_RE = re.compile(
    r"^(?:请|帮我|麻烦)?\s*(?:把|将)?(?:当前|这个|现在的)?(?:任务|DDL|规格|需求|草稿)?\s*"
    r"(?:换成|换为|改成|改为|改用|换做|重做为|切到|切换到|转到|按|用|换)\s*([A-D][1-5])\s*"
    r"(?:吧|好了|的DDL|的规格|的草案|的默认草案|的版本|任务|DDL|规格|草案)?\s*"
    r"(?:重新起草|重新生成DDL|重新生成规格|重新生成|重新起草DDL|重新起草规格)?\s*$")
_NL_RESET_RE = re.compile(
    r"^(?:请|帮我)?\s*(?:重新起草|重新生成DDL|重新生成规格|重新生成|重置DDL|重置规格|重置|恢复默认DDL|恢复默认规格|恢复默认|还原默认)"
    r"(?:一下|吧|成默认)?\s*$")

# 每条正则只有 1 个捕获组（names）；多个正则覆盖正常语序 / 把字句 / 后置定语
_NL_COL_ADD_RES = [
    re.compile(rf"(?:{_COL}\s*{_ADD_V}|{_ADD_V}\s*{_COL})(?:里|中|内)?\s*[:：]?\s*{_NL_LIST}"),
    re.compile(rf"{_PREFIX}{_NL_LIST}\s*{_ADD_V}\s*(?:到|进|入|为|当作)?\s*{_COL}(?:里|中|内)?\s*$"),
    re.compile(rf"{_SUFFIX}{_ADD_V}\s*{_NL_LIST}\s*(?:这|这些)?(?:个|一个)?\s*{_COL}(?:了)?\s*$"),
]
_NL_COL_DEL_RES = [
    re.compile(rf"(?:{_COL}\s*(?:里|中|内)?\s*{_DEL_V}|{_DEL_V}\s*{_COL})(?:里|中|内)?\s*[:：]?\s*{_NL_LIST}"),
    re.compile(rf"{_PREFIX}{_NL_LIST}\s*(?:从\s*{_COL}\s*(?:里|中|内)?\s*)?{_DEL_V}\s*$"),
    re.compile(rf"{_SUFFIX}{_DEL_V}\s*{_NL_LIST}\s*(?:这|这些)?(?:个|一个)?\s*{_COL}(?:了)?\s*$"),
]
_NL_MET_ADD_RES = [
    re.compile(rf"(?:{_MET}\s*{_ADD_V}|{_ADD_V}\s*{_MET})(?:里|中|内)?\s*[:：]?\s*{_NL_LIST}"),
    re.compile(rf"{_PREFIX}{_NL_LIST}\s*{_ADD_V}\s*(?:到|进|入|为|当作)?\s*{_MET}(?:里|中|内)?\s*$"),
    re.compile(rf"{_SUFFIX}{_ADD_V}\s*{_NL_LIST}\s*(?:这|这些)?(?:个|一个)?\s*{_MET}(?:了)?\s*$"),
]
_NL_MET_DEL_RES = [
    re.compile(rf"(?:{_MET}\s*(?:里|中|内)?\s*{_DEL_V}|{_DEL_V}\s*{_MET})(?:里|中|内)?\s*[:：]?\s*{_NL_LIST}"),
    re.compile(rf"{_PREFIX}{_NL_LIST}\s*(?:从\s*{_MET}\s*(?:里|中|内)?\s*)?{_DEL_V}\s*$"),
    re.compile(rf"{_SUFFIX}{_DEL_V}\s*{_NL_LIST}\s*(?:这|这些)?(?:个|一个)?\s*{_MET}(?:了)?\s*$"),
]
_ACC_W = r"(?:验收判据|验收|判据|acceptance)"
_NL_ADD_ACC_RE = re.compile(
    rf"^(?:请|帮我|麻烦)?\s*(?:{_ACC_W}\s*(?:加上|新增|增加|添加|追加|补充|加一条|补一条|加|补上|补|再)"
    rf"|(?:加一条|追加一条|补充一条|再加一条|新增一条|补一条)\s*{_ACC_W})"
    rf"\s*(?:[:：]|为|是)?\s*(.+)$", re.IGNORECASE)
_NL_DEL_ACC_RE = re.compile(
    rf"^(?:请|帮我|麻烦)?\s*(?:{_ACC_W}\s*{_DEL_V}|{_DEL_V}\s*{_ACC_W})\s*(.+?)\s*$")
_NL_GRAIN_RE = re.compile(
    r"^(?:请|帮我|麻烦)?\s*(?:把|将)?\s*(?:改|调整|换)?\s*(?:目标表)?(?:的)?(?:表)?粒度\s*"
    r"(?:改为|改成|换成|调整为|调成|变成|为|是|=|:|：)?\s*(.+?)\s*$", re.IGNORECASE)


def _split_names(raw: str) -> list[str]:
    out: list[str] = []
    for tok in re.split(r"\s*(?:,|，|、|/|和|及|与)\s*", str(raw or "").strip()):
        t = tok.strip().lower()
        if t and t not in out:
            out.append(t)
    return out


def _metric_item(name: str, sem: dict) -> dict | None:
    """指标名 → spec.metrics 条目（支持 基础指标 或 基础指标_窗口 写法，须在 metrics.yaml 收录）。"""
    if name in sem["metrics"]:
        return {"name": name}
    m = re.match(r"^(.+?)_(24h|\d+d)$", name)
    if m and m.group(1) in sem["metrics"]:
        wins = [str(w) for w in (sem["metrics"][m.group(1)].get("windows") or [])]
        if m.group(2) in wins:
            return {"name": m.group(1), "window": m.group(2)}
    return None


def _metric_matches(item: dict, name: str) -> bool:
    base = item.get("name")
    if base == name:
        return True
    win = item.get("window")
    return bool(base and win and f"{base}_{win}" == name)


def _first_names(regexes: list[re.Pattern], seg: str) -> str | None:
    for rx in regexes:
        m = rx.search(seg)
        if m:
            return m.group(1)
    return None


def redraft_spec(sid: str, *, instruction: str = "", task_id: str | None = None,
                 by: str = DEFAULT_OPERATOR, console_dir: Path | str | None = None) -> dict:
    """【人工审批 1 辅助】按自然语言说明让 Analyst 重起草DDL草案（仍不冻结）。

    多条说明用分号 / 换行分隔，顺序执行，全部合法才落盘（任一条失败 → 草案不变）：
      - 换任务：``换成 A3`` / ``把DDL改成 B2`` / ``用 A1 重新起草`` / ``切到 C4``
      - 重置：``重新起草`` / ``重置DDL`` / ``恢复默认``
      - 输出列增删（仅无 build 计划的任务）：``输出列加上 ltv_total 和 principle_id`` /
        ``把 ltv_total 加到输出列`` / ``去掉输出列 principle_id`` / ``不要 principle_id 列``
      - 指标增删：``指标加上 roi_7d`` / ``删掉指标 ad_expo_cnt`` / ``把 roi_7d 加到指标里``
      - 追加验收判据：``验收加一条：沙箱建表后行数大于 0`` / ``加一条验收：…``
      - 删除验收判据：``删除验收第 2 条`` / ``去掉验收：xxx``（按序号或原文片段匹配）
    """
    with _lock(sid):
        session, d = _load_for_update(sid, console_dir)
        _require_stage(session, "spec_draft", "Analyst 重起草DDL")
        text = str(instruction or "").strip()
        if not text:
            raise WorkflowError("重起草需要修改说明（例：输出列加上 ltv_total；指标去掉 ad_expo_cnt）")
        spec = copy.deepcopy(session.get("spec") or {})
        if not isinstance(spec, dict) or not spec:
            raise WorkflowError("会话缺少DDL草案，无法重起草")
        tid = str(session.get("task_id") or "")
        sem = spec_validate.load_semantics()
        changes: list[str] = []

        def _switch(new_tid: str, *, reset: bool = False) -> dict:
            entry = _entries().get(new_tid)
            if entry is None:
                nd = session.get("new_demand") or {}
                if reset and new_tid == str(session.get("task_id") or "") \
                        and isinstance(nd.get("base_spec"), dict):
                    return copy.deepcopy(nd["base_spec"])
                raise WorkflowError(f"未知任务：{new_tid}")
            if not analyst.is_spec_task(entry):
                raise WorkflowError(f"{new_tid} 不是单表开发任务（D 类出口 / C5 流程守卫不进DDL起草）")
            return analyst.draft_spec(entry)

        # 显式 task_id 参数优先（等价于先换任务）
        want_tid = str(task_id or "").strip() or None
        if want_tid:
            spec = _switch(want_tid)
            tid = want_tid
            changes.append(f"切换任务 → {tid}")

        segments = [seg.strip() for seg in re.split(r"[；;\n]+", text) if seg.strip()]
        for seg in segments:
            m_gr = _NL_GRAIN_RE.match(seg)
            if m_gr:
                raw_grain = m_gr.group(1).strip()
                keys = [k.strip() for k in re.split(r"\s*[×xX*]\s*|\s+", raw_grain) if k.strip()]
                if not keys or any(not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", k) for k in keys):
                    raise WorkflowError(
                        f"粒度写法无法识别：{raw_grain!r}（例：粒度改为 group_id × principle_id × dt）")
                if "dt" not in keys:
                    keys.append("dt")
                keys = list(dict.fromkeys(keys))
                if not isinstance(spec.get("target"), dict):
                    raise WorkflowError("草案缺少 target，无法修改粒度")
                new_grain = " × ".join(keys)
                old_grain = str(spec["target"].get("grain") or "")
                spec["target"]["grain"] = new_grain
                changes.append(f"粒度 {old_grain} → {new_grain}")
                continue
            m_sw = _NL_SWITCH_RE.match(seg)
            if m_sw:
                new_tid = m_sw.group(1)
                spec = _switch(new_tid)
                tid = new_tid
                changes.append(f"切换任务 → {tid}")
                continue
            if _NL_RESET_RE.match(seg):
                if tid in _entries():
                    spec = _switch(tid)
                    changes.append("重置为默认草案")
                elif isinstance((session.get("new_demand") or {}).get("base_spec"), dict):
                    spec = _switch(tid, reset=True)
                    changes.append("重置为新需求初稿（LLM 起草）")
                else:
                    raise WorkflowError(f"任务 {tid} 没有可重置的默认草案")
                continue
            m = _NL_ADD_ACC_RE.match(seg)
            if m:
                acc_txt = m.group(1).strip()
                if not acc_txt:
                    raise WorkflowError("验收判据内容不能为空")
                acc = spec.setdefault("acceptance", [])
                if acc_txt in acc:
                    raise WorkflowError(f"验收判据已存在：{acc_txt}")
                acc.append(acc_txt)
                changes.append(f"追加验收：{acc_txt}")
                continue
            m = _NL_DEL_ACC_RE.match(seg)
            if m:
                arg = m.group(1).strip().strip("：: ")
                acc = spec.setdefault("acceptance", [])
                idx = None
                mm = re.match(r"^第?\s*(\d+)\s*(?:条)?$", arg)
                if mm:
                    idx = int(mm.group(1)) - 1
                elif arg:
                    idx = next((i for i, a in enumerate(acc)
                                if isinstance(a, str) and (a == arg or arg in a)), None)
                if idx is None or not (0 <= idx < len(acc)):
                    raise WorkflowError(f"验收判据里没有：{arg}")
                removed = acc.pop(idx)
                changes.append(f"删除验收：{removed}")
                continue
            names = _first_names(_NL_COL_ADD_RES, seg)
            if names is not None:
                if spec.get("build") is not None:
                    raise WorkflowError(
                        "该任务带显式 build 构建计划：输出列由 build.output_columns 决定，不能用自然语言增删"
                        "（可改指标 / 验收 / 换任务，或直接编辑 JSON）")
                ocs = spec.setdefault("output_columns", [])
                have = {c.get("name") for c in ocs if isinstance(c, dict)}
                for name in _split_names(names):
                    if name in have:
                        raise WorkflowError(f"输出列已存在：{name}")
                    if name in sem["pii_cols"]:
                        raise WorkflowError(f"{name} 是 PII 列，禁止进入DDL")
                    if name in sem["restricted_cols"]:
                        raise WorkflowError(
                            f"{name} 是 restricted 列：需在DDL restricted_columns 显式授权，不支持自然语言直接加列")
                    if name not in sem["query_cols"]:
                        raise WorkflowError(f"输出列 {name} 不在语义层可查询字段里")
                    ocs.append({"name": name, "type": sem["field_type"].get(name) or "string",
                                "cn": sem["field_cn"].get(name) or name})
                    have.add(name)
                    changes.append(f"加输出列 {name}")
                continue
            names = _first_names(_NL_COL_DEL_RES, seg)
            if names is not None:
                if spec.get("build") is not None:
                    raise WorkflowError(
                        "该任务带显式 build 构建计划：输出列由 build.output_columns 决定，不能用自然语言增删"
                        "（可改指标 / 验收 / 换任务，或直接编辑 JSON）")
                ocs = spec.get("output_columns") or []
                grain_keys = {x.strip() for x in re.split(
                    r"\s*×\s*", str((spec.get("target") or {}).get("grain") or "")) if x.strip()}
                for name in _split_names(names):
                    if name in grain_keys:
                        raise WorkflowError(f"{name} 是粒度键，不能从输出列删掉")
                    idx = next((i for i, c in enumerate(ocs)
                                if isinstance(c, dict) and c.get("name") == name), None)
                    if idx is None:
                        raise WorkflowError(f"输出列里没有：{name}")
                    ocs.pop(idx)
                    changes.append(f"删输出列 {name}")
                spec["output_columns"] = ocs
                continue
            names = _first_names(_NL_MET_ADD_RES, seg)
            if names is not None:
                ms = spec.setdefault("metrics", [])
                for name in _split_names(names):
                    item = _metric_item(name, sem)
                    if item is None:
                        raise WorkflowError(
                            f"指标 {name} 不在 semantic/metrics.yaml 已收录指标里"
                            "（C 类新增指标请编辑 JSON 标 new:true 并同步 metrics.yaml）")
                    if any(isinstance(x, dict) and _metric_matches(x, name) for x in ms):
                        raise WorkflowError(f"指标已存在：{name}")
                    ms.append(item)
                    changes.append(f"加指标 {name}")
                continue
            names = _first_names(_NL_MET_DEL_RES, seg)
            if names is not None:
                ms = spec.get("metrics") or []
                for name in _split_names(names):
                    idx = next((i for i, x in enumerate(ms)
                                if isinstance(x, dict) and _metric_matches(x, name)), None)
                    if idx is None:
                        raise WorkflowError(f"指标里没有：{name}")
                    ms.pop(idx)
                    changes.append(f"删指标 {name}")
                spec["metrics"] = ms
                continue
            raise WorkflowError(
                f"无法识别的重起草说明：{seg!r}（支持：换成 A3 / 用 A1 重新起草 / 重新起草 / "
                "输出列加上 xxx 和 yyy / 把 xxx 加到输出列 / 去掉输出列 xxx / 指标加上 xxx / "
                "删掉指标 xxx / 验收加一条：… / 删除验收第 N 条）")

        if not changes:
            raise WorkflowError("没有识别到任何重起草指令")
        # 模板任务改了表名 / 粒度 / 来源 → 另起新任务号（N...），按新表 / 新需求冻结与下游
        spec, detach_from, detach_changes = _detach_new_task(spec)
        if detach_changes:
            changes.extend(c for c in detach_changes if c not in changes)
        if detach_from:
            tid = str(spec.get("task_id") or "")
        try:
            analyst.assert_valid(spec)
        except analyst.SpecError as exc:
            raise WorkflowError(f"重起草后的DDL未通过校验：{exc}") from exc
        if spec.get("task_id") != tid:
            raise WorkflowError(
                f"DDL task_id={spec.get('task_id')!r} 与会话任务 {tid} 不一致，禁止落盘")
        by = str(by or "").strip() or DEFAULT_OPERATOR
        session["task_id"] = tid
        session["spec"] = spec
        session["approval"] = None
        session["stage"] = "spec_draft"
        session["status"] = "active"
        if detach_from:
            session["new_demand"] = {**(session.get("new_demand") or {
                "text": (session.get("input") or {}).get("text") or ""}),
                "mode": "derived_from_template", "derived_from": detach_from,
                "base_spec": copy.deepcopy(spec)}
            session["draft_source"] = {"kind": "derived", "task_id": tid,
                                       "based_on_task_id": detach_from, "edited_by": by}
        elif tid in _entries():
            session["draft_source"] = {"kind": "registry", "task_id": tid}
        elif isinstance(session.get("draft_source"), dict):
            session["draft_source"] = {**session["draft_source"], "edited_by": by}
        spec_sha = _sha(json.dumps(spec, ensure_ascii=False, sort_keys=True))
        _log(session, d, "Analyst", "redraft_spec", "ok",
             summary=(f"按说明重起草DDL草案（{len(changes)} 处改动：{'；'.join(changes)}；"
                      f"操作人 {by}）；仍未冻结，待人工审批①"),
             task_id=tid, changes=changes, instruction=text[:200], spec_sha256=spec_sha, by=by)
        _save(session, d)
        return _detail(session, d)


def approve_spec(sid: str, *, spec: dict | None = None, confirmed_by: str = DEFAULT_OPERATOR,
                 console_dir: Path | str | None = None) -> dict:
    """【人工审批 1】确认并冻结DDL：校验 → freeze（写 manifest 确认人/时间/sha256）→ 生成 tests.yaml。

    模板任务（命中已有需求 / 已注册任务起草）在审批① 改了表名 / 粒度 / 来源（或页面 ``ddl-sync`` 已
    另起新任务号）→ 自动按**新任务 N...** 冻结：不再受原任务集条目约束；Tester 的 ``tests.yaml`` 由
    冻结后的 spec 动态派生（表名 / 粒度 / 输出列 / 窗口都跟着新表走，不沿用任务集旧用例）。
    """
    with _lock(sid):
        session, d = _load_for_update(sid, console_dir)
        _require_stage(session, "spec_draft", "DDL审批确认")
        session_tid = str(session.get("task_id") or "")
        candidate = copy.deepcopy(spec if isinstance(spec, dict) else session.get("spec"))
        if not isinstance(candidate, dict):
            raise WorkflowError("缺少DDL草案，无法冻结")
        entries = _entries()
        c_tid = str(candidate.get("task_id") or "")
        detach_from, detach_changes = None, []
        if c_tid != session_tid:
            if spec_validate.NEW_TASK_RE.match(c_tid) and session_tid in entries:
                # 页面 ddl-sync 已为「基于任务模板改表 / 粒度」另建新任务号（无需再重分配）
                detach_from = session_tid
                detach_changes = [f"另建新任务 {session_tid} → {c_tid}（基于任务模板修改）"]
            else:
                raise WorkflowError(
                    f"DDL task_id={candidate.get('task_id')!r} 与会话任务 {session_tid} 不一致，禁止冻结")
        else:
            # 模板任务在审批① 直接改了表名 / 粒度 / 来源（JSON 或 ddl-preview）→ 另起新任务号
            candidate, detach_from, detach_changes = _detach_new_task(candidate)
            c_tid = str(candidate.get("task_id") or "")
        try:
            analyst.assert_valid(candidate)
        except analyst.SpecError as exc:
            raise WorkflowError(str(exc)) from exc
        by = str(confirmed_by or "").strip() or DEFAULT_OPERATOR
        tid = c_tid
        specs_dir, tests_dir = d / "specs", d / "tests"
        entry = None if detach_from else entries.get(tid)
        is_new = entry is None
        if is_new:
            nd = session.get("new_demand") or {}
            base = nd.get("base_spec") or {}
            if detach_from is None and (not isinstance(base, dict) or base.get("task_id") != tid):
                raise WorkflowError(f"未知任务：{tid}")
            # 新需求 / 模板改出的新表没有 tasks.yaml 条目：由冻结草案构造最小 entry 供 Tester 生成 tests.yaml
            entry = {
                "id": tid, "category": "N",
                "raw": str((candidate.get("raw") or {}).get("business_ask") or nd.get("text")
                           or (session.get("input") or {}).get("text") or ""),
                "target_table": (candidate.get("target") or {}).get("table"),
                "target_grain": (candidate.get("target") or {}).get("grain"),
                "source_tables": list(candidate.get("source_tables") or []),
                "refresh_range": candidate.get("refresh_range"),
                "acceptance": list(candidate.get("acceptance") or []),
                "label": "new_demand",
            }
        try:
            rec = analyst.freeze(candidate, specs_dir, confirm=True, confirmed_by=by)
            tpath = tester.generate_tests(tid, tests_dir, specs_dir, entry=entry)
        except Exception as exc:  # noqa: BLE001
            raise WorkflowError(f"冻结 / 生成用例失败：{exc}") from exc
        if detach_from:
            session["task_id"] = tid
            session["new_demand"] = {**(session.get("new_demand") or {
                "text": (session.get("input") or {}).get("text") or ""}),
                "mode": "derived_from_template", "derived_from": detach_from,
                "base_spec": copy.deepcopy(candidate)}
            session["draft_source"] = {"kind": "derived", "task_id": tid,
                                       "based_on_task_id": detach_from}
        session["spec"] = candidate
        session["approval"] = {
            "confirmed_by": rec.get("confirmed_by"),
            "confirmed_at": rec.get("confirmed_at"),
            "frozen_at": rec.get("frozen_at"),
            "sha256": rec.get("sha256"),
        }
        session["stage"] = "await_developer"
        session["status"] = "active"
        session["feedback"] = None
        session["last_reasons"] = []
        label = ("基于任务模板另建新任务（原 " + str(detach_from) + "）" if detach_from
                 else ("新需求（LLM 起草）" if is_new else f"任务 {tid}"))
        _log(session, d, "Human", "approve_spec", "ok",
             summary=(f"人工审批 ①：确认并冻结DDL（操作人 {by}，sha256 {str(rec.get('sha256'))[:12]}…）；"
                      + label
                      + f"；Tester 生成 tests.yaml（按冻结 spec 动态派生）→ {Path(tpath).name}"),
             confirmed_by=by, sha256=rec.get("sha256"), task_id=tid, new_demand=is_new,
             **({"derived_from": detach_from, "detach_changes": detach_changes} if detach_from else {}))
        _save(session, d)
        return _detail(session, d)


def reject_spec(sid: str, *, reason: str = "", confirmed_by: str = DEFAULT_OPERATOR,
                console_dir: Path | str | None = None) -> dict:
    """【人工审批 1】驳回终止：不冻结、不进 Developer。"""
    with _lock(sid):
        session, d = _load_for_update(sid, console_dir)
        _require_stage(session, "spec_draft", "驳回DDL")
        by = str(confirmed_by or "").strip() or DEFAULT_OPERATOR
        reason = str(reason or "").strip() or "人工审批不通过"
        session["stage"] = "spec_rejected"
        session["status"] = "rejected"
        session["final"] = {"kind": "spec_rejected", "reason": reason, "by": by}
        _log(session, d, "Human", "reject_spec", "rejected",
             summary=f"人工审批 ①：驳回DDL并终止（{reason}；操作人 {by}）",
             confirmed_by=by, reason=reason)
        _save(session, d)
        return _detail(session, d)


def step_developer(sid: str, *, console_dir: Path | str | None = None) -> dict:
    """③ Developer：读冻结DDL（审批校验）→ DDL + 装载 SQL → 静态校验 → 沙箱建表。

    生成完成后停在 ``await_developer_confirm``：由人工核对并可手工修改 DDL / 加工口径
    （LOAD SQL），确认后才进入 Tester（不下游自动跳步）。
    """
    with _lock(sid):
        session, d = _load_for_update(sid, console_dir)
        _require_stage(session, "await_developer", "Developer 生成")
        tid = session.get("task_id")
        att = int(session.get("attempt") or 0)
        specs_dir = d / "specs"
        try:
            analyst.load_frozen(tid, specs_dir)  # 校验审批记录 + sha256，未确认读不出
        except Exception as exc:  # noqa: BLE001
            raise WorkflowError(f"读取冻结DDL失败：{exc}") from exc
        a_dir = d / "attempts" / f"a{att}"
        a_dir.mkdir(parents=True, exist_ok=True)
        feedback = session.get("feedback") or None
        t0 = time.perf_counter()
        try:
            res = developer.run_frozen(tid, specs_dir, run_id=f"dev_a{att}",
                                       runs_dir=d / "sandboxes", feedback=feedback)
        except Exception as exc:  # noqa: BLE001
            dev_err = f"{type(exc).__name__}: {exc}"
            latency_ms = int((time.perf_counter() - t0) * 1000)
            reasons = [{"rule": "developer", "code": "DEVELOPER_ERROR",
                        "message": dev_err, "evidence": {}}]
            verdict = {
                "task_id": tid, "reviewer": "adquest.devagent.console", "verdict": "reject",
                "reasons": reasons, "rules": [],
                "summary": {"rules_total": 0, "rules_passed": 0, "violations": 1,
                            "rubric_enabled": False},
                "attempt": att, "status": "developer_error",
            }
            _write_json(a_dir / "verdict.json", verdict)
            rec = _attempt_rec(session, att)
            rec.update({"developer": "error", "error": dev_err, "reasons": reasons,
                        "reviewer": {"verdict": "reject", "rules_total": 0, "rules_passed": 0,
                                     "reasons_count": 1, "failed_rules": []},
                        "at": _now()})
            session["attempts_used"] = att + 1
            session["repairs_used"] = att
            session["last_reasons"] = reasons
            _write_json(a_dir / "feedback.json", {
                "task_id": tid, "attempt": att,
                "next_attempt": att + 1 if att < session["max_repairs"] else None,
                "will_retry": att < session["max_repairs"], "reasons": reasons,
            })
            if att < session["max_repairs"]:
                session["stage"] = "await_repair_decision"
                session["feedback"] = reasons
                summary = f"Developer 生成失败（静态校验/沙箱未过）：{dev_err[:160]}；等待人工决定是否打回重修"
            else:
                session["stage"] = "human_required"
                session["status"] = "human_required"
                session["feedback"] = None
                session["final"] = {"kind": "human_required",
                                    "message": f"Developer 失败且已用完 {session['max_repairs']} 次修复机会，转人工",
                                    "reasons": reasons}
                summary = f"Developer 生成失败：{dev_err[:160]}；修复次数已用完，转人工"
            _log(session, d, "Developer", "generate", "error", summary=summary,
                 attempt=att, error=dev_err, feedback_read=feedback is not None,
                 latency_ms=latency_ms)
            _save(session, d)
            return _detail(session, d)

        ddl_sql, load_sql = res["ddl_sql"], res["load_sql"]
        gen = res.get("generation") or {}
        (a_dir / "ddl.sql").write_text(ddl_sql, encoding="utf-8")
        (a_dir / "load.sql").write_text(load_sql, encoding="utf-8")
        latency_ms = int((time.perf_counter() - t0) * 1000)
        att_rec = _attempt_rec(session, att)
        att_rec.update({
            "developer": "ok", "rows": res.get("rows"), "window": res.get("window"),
            "generation": gen,
            "validation": res.get("validation"), "tester": None, "reviewer": None,
            "reasons": [], "at": _now(),
        })
        session["attempts_used"] = att + 1
        session["repairs_used"] = att
        session["feedback"] = None
        session["stage"] = "await_developer_confirm"
        win = res.get("window") or {}
        gen_txt = (f"LLM({gen.get('model')}·第{gen.get('attempts')}轮)" if gen.get("generated_by") == "llm"
                   else "确定性注入")
        _log(session, d, "Developer", "generate", "ok",
             summary=(f"生成建表 DDL + 加工口径（LOAD SQL，{gen_txt}）：建表 {res.get('rows')} 行 · 窗口 "
                      f"{win.get('start')}~{win.get('end')}（{win.get('mode')}）· "
                      f"静态校验通过（feedback_read={feedback is not None}）；待人工确认产物（可手工修改 DDL / SQL）"),
             attempt=att, feedback_read=feedback is not None,
             ddl_sha256=_sha(ddl_sql), load_sha256=_sha(load_sql), latency_ms=latency_ms)
        _save(session, d)
        return _detail(session, d)


def confirm_developer(sid: str, *, ddl_sql: str | None = None, load_sql: str | None = None,
                      by: str = DEFAULT_OPERATOR, console_dir: Path | str | None = None) -> dict:
    """【人工确认 ③】核对 Developer 产物：可手工修改建表 DDL / 加工口径（LOAD SQL）→ 确认后进入 ④ Tester。

    修改后的 SQL 必须过 ``developer.validate_output``（命名 / 方言 / R1–R19 / 写 dev schema /
    窗口过滤等）；校验不过保持当前阶段、返回 400 错误信息，便于页面保留编辑内容再改。
    """
    with _lock(sid):
        session, d = _load_for_update(sid, console_dir)
        _require_stage(session, "await_developer_confirm", "确认 Developer 产物")
        tid = session.get("task_id")
        att = int(session.get("attempt") or 0)
        a_dir = d / "attempts" / f"a{att}"
        ddl_p, load_p = a_dir / "ddl.sql", a_dir / "load.sql"
        if not (ddl_p.exists() and load_p.exists()):
            raise WorkflowError("缺少 Developer 产物（ddl.sql / load.sql）", code="stage")
        old_ddl = ddl_p.read_text(encoding="utf-8")
        old_load = load_p.read_text(encoding="utf-8")
        new_ddl = old_ddl if ddl_sql is None else str(ddl_sql).replace("\r\n", "\n")
        new_load = old_load if load_sql is None else str(load_sql).replace("\r\n", "\n")
        # 仅首尾空白差异视为未改动（保留生成时原文，避免无意义标记为人工修改）
        if new_ddl.strip() == old_ddl.strip():
            new_ddl = old_ddl
        if new_load.strip() == old_load.strip():
            new_load = old_load
        if not new_ddl.strip() or not new_load.strip():
            raise WorkflowError("建表 DDL 与加工口径（LOAD SQL）均不能为空")
        changed_ddl = new_ddl != old_ddl
        changed_load = new_load != old_load
        by = str(by or "").strip() or DEFAULT_OPERATOR
        rec = _attempt_rec(session, att)
        if changed_ddl or changed_load:
            try:
                spec = analyst.load_frozen(tid, d / "specs")
            except Exception as exc:  # noqa: BLE001
                raise WorkflowError(f"读取冻结 DDL 失败：{exc}") from exc
            try:
                plan = developer.plan_build(spec)
            except Exception as exc:  # noqa: BLE001
                raise WorkflowError(f"生成建表计划失败：{exc}") from exc
            window = rec.get("window")
            if not isinstance(window, dict) or not window.get("start"):
                raise WorkflowError("缺少本轮回刷窗口，无法校验修改后的 SQL", code="stage")
            errs = developer.validate_output(spec, plan, new_ddl, new_load, window)
            if errs:
                raise WorkflowError("手工修改后的 DDL / 加工口径未通过静态校验："
                                    + "；".join(errs[:8]))
            if changed_ddl:
                ddl_p.write_text(new_ddl if new_ddl.endswith("\n") else new_ddl + "\n",
                                 encoding="utf-8")
            if changed_load:
                load_p.write_text(new_load if new_load.endswith("\n") else new_load + "\n",
                                  encoding="utf-8")
            rec["edited"] = True
            rec["edited_by"] = by
            rec["edited_at"] = _now()
            rec["ddl_sha256"] = _sha(ddl_p.read_text(encoding="utf-8"))
            rec["load_sha256"] = _sha(load_p.read_text(encoding="utf-8"))
            if isinstance(rec.get("validation"), dict):
                rec["validation"] = {"ok": True, "violations": [], "repaired": False,
                                     "edited": True}
        rec["confirmed_by"] = by
        rec["confirmed_at"] = _now()
        rec["at"] = _now()
        session["stage"] = "await_tester"
        session["status"] = "active"
        changed = []
        if changed_ddl:
            changed.append("建表 DDL")
        if changed_load:
            changed.append("加工口径（LOAD SQL）")
        _log(session, d, "Human", "confirm_developer", "ok",
             summary=(f"人工确认 ③ Developer 产物（操作人 {by}）："
                      + (("手工修改 " + "、".join(changed) + " 并通过静态校验") if changed else "未修改")
                      + " → 进入 ④ Tester"),
             by=by, attempt=att, edited=bool(changed),
             edited_ddl=changed_ddl, edited_load=changed_load)
        _save(session, d)
        return _detail(session, d)


def step_tester(sid: str, *, console_dir: Path | str | None = None) -> dict:
    """④ Tester：独立沙箱重放 SQL + tests.yaml 全量用例 → report.json。"""
    with _lock(sid):
        session, d = _load_for_update(sid, console_dir)
        _require_stage(session, "await_tester", "Tester 运行测试")
        tid = session.get("task_id")
        att = int(session.get("attempt") or 0)
        a_dir = d / "attempts" / f"a{att}"
        ddl_p, load_p = a_dir / "ddl.sql", a_dir / "load.sql"
        if not (ddl_p.exists() and load_p.exists()):
            raise WorkflowError("缺少 Developer 产物（ddl.sql / load.sql），请先执行 Developer", code="stage")
        try:
            spec = analyst.load_frozen(tid, d / "specs")
        except Exception as exc:  # noqa: BLE001
            raise WorkflowError(f"读取冻结DDL失败：{exc}") from exc
        tests_p = d / "tests" / str(tid) / "tests.yaml"
        if not tests_p.exists():
            raise WorkflowError(f"找不到 tests.yaml：{tests_p}")
        tests = yaml.safe_load(tests_p.read_text(encoding="utf-8"))
        t0 = time.perf_counter()
        try:
            report = tester.evaluate(
                spec, tests, ddl_p.read_text(encoding="utf-8"), load_p.read_text(encoding="utf-8"),
                run_id=f"test_a{att}", runs_dir=d / "sandboxes",
                report_path=a_dir / "tester_report.json",
            )
        except Exception as exc:  # noqa: BLE001
            raise WorkflowError(f"Tester 执行异常：{exc}") from exc
        latency_ms = int((time.perf_counter() - t0) * 1000)
        _truncate_sandbox_dbs(d)
        summ = report.get("summary") or {}
        failed_cases = [c.get("id") for c in (report.get("cases") or []) if not c.get("passed")]
        att_rec = _attempt_rec(session, att)
        att_rec["tester"] = {
            "verdict": report.get("verdict"), "summary": summ,
            "exec_error": report.get("exec_error"), "failed_cases": failed_cases[:10],
        }
        session["stage"] = "await_tester_confirm"
        _log(session, d, "Tester", "evaluate",
             "pass" if report.get("verdict") == "pass" else "fail",
             summary=(f"Tester {report.get('verdict')}：{summ.get('passed', 0)}/{summ.get('total', 0)} 用例通过"
                      + (f"（执行错误：{report.get('exec_error')}）" if report.get("exec_error") else "")
                      + "；待人工确认测试结果"),
             attempt=att, report_verdict=report.get("verdict"), failed=len(failed_cases),
             failed_cases=failed_cases[:10], latency_ms=latency_ms)
        _save(session, d)
        return _detail(session, d)


def confirm_tester(sid: str, *, by: str = DEFAULT_OPERATOR,
                   console_dir: Path | str | None = None) -> dict:
    """【人工确认 ④】核对 Tester 报告后确认 → 进入 ⑤ Reviewer（不自动跳步）。"""
    with _lock(sid):
        session, d = _load_for_update(sid, console_dir)
        _require_stage(session, "await_tester_confirm", "确认 Tester 结果")
        att = int(session.get("attempt") or 0)
        report = _read_json(d / "attempts" / f"a{att}" / "tester_report.json")
        if not isinstance(report, dict):
            raise WorkflowError("缺少 Tester 报告，请先执行 Tester", code="stage")
        summ = report.get("summary") or {}
        by = str(by or "").strip() or DEFAULT_OPERATOR
        session["stage"] = "await_reviewer"
        session["status"] = "active"
        _log(session, d, "Human", "confirm_tester", "ok",
             summary=(f"人工确认 ④ Tester 结果（操作人 {by}）：{report.get('verdict')} · "
                      f"{summ.get('passed', 0)}/{summ.get('total', 0)} 用例通过 → 进入 ⑤ Reviewer"),
             by=by, attempt=att, verdict=report.get("verdict"))
        _save(session, d)
        return _detail(session, d)


def step_reviewer(sid: str, *, console_dir: Path | str | None = None) -> dict:
    """⑤ Reviewer：七类确定性规则 → verdict.json；通过等终审，打回等人工决定。"""
    with _lock(sid):
        session, d = _load_for_update(sid, console_dir)
        _require_stage(session, "await_reviewer", "Reviewer 审阅")
        tid = session.get("task_id")
        att = int(session.get("attempt") or 0)
        a_dir = d / "attempts" / f"a{att}"
        try:
            spec = analyst.load_frozen(tid, d / "specs")
        except Exception as exc:  # noqa: BLE001
            raise WorkflowError(f"读取冻结DDL失败：{exc}") from exc
        tests_p = d / "tests" / str(tid) / "tests.yaml"
        if not tests_p.exists():
            raise WorkflowError(f"找不到 tests.yaml：{tests_p}")
        tests = yaml.safe_load(tests_p.read_text(encoding="utf-8"))
        report = _read_json(a_dir / "tester_report.json")
        if not isinstance(report, dict):
            raise WorkflowError("缺少 Tester 报告，请先执行 Tester", code="stage")
        ddl_p, load_p = a_dir / "ddl.sql", a_dir / "load.sql"
        if not (ddl_p.exists() and load_p.exists()):
            raise WorkflowError("缺少 Developer 产物（ddl.sql / load.sql）", code="stage")
        t0 = time.perf_counter()
        try:
            verdict = reviewer.review(
                spec, ddl_p.read_text(encoding="utf-8"), load_p.read_text(encoding="utf-8"),
                tests, report, scan_budget=reviewer.DEFAULT_SCAN_BUDGET, rubric=None,
            )
        except Exception as exc:  # noqa: BLE001
            raise WorkflowError(f"Reviewer 执行异常：{exc}") from exc
        latency_ms = int((time.perf_counter() - t0) * 1000)
        verdict = dict(verdict)
        verdict["attempt"] = att
        verdict["reviewed_at"] = _now()
        _write_json(a_dir / "verdict.json", verdict)
        rules = verdict.get("rules") or []
        failed_rules = [r.get("rule") for r in rules if not r.get("passed")]
        rules_passed = sum(1 for r in rules if r.get("passed"))
        reasons = verdict.get("reasons") or []
        att_rec = _attempt_rec(session, att)
        att_rec["reviewer"] = {
            "verdict": verdict.get("verdict"), "rules_total": len(rules),
            "rules_passed": rules_passed, "reasons_count": len(reasons),
            "failed_rules": failed_rules,
        }
        att_rec["reasons"] = reasons
        session["stage"] = "await_reviewer_confirm"
        session["status"] = "active"
        if verdict.get("verdict") == "pass":
            session["feedback"] = None
            session["last_reasons"] = []
            _log(session, d, "Reviewer", "review", "ok",
                 summary=(f"Reviewer 放行：规则 {rules_passed}/{len(rules)} 通过，"
                          f"Tester {((report.get('summary') or {}).get('passed'))}/{((report.get('summary') or {}).get('total'))} 用例通过；"
                          f"待人工确认审阅结果"),
                 attempt=att, verdict="pass", rules_passed=rules_passed, rules_total=len(rules),
                 valid_rules=len(rules) == len(reviewer.RULES), latency_ms=latency_ms)
        else:
            session["last_reasons"] = reasons
            _write_json(a_dir / "feedback.json", {
                "task_id": tid, "attempt": att,
                "next_attempt": att + 1 if att < session["max_repairs"] else None,
                "will_retry": att < session["max_repairs"], "reasons": reasons,
            })
            _log(session, d, "Reviewer", "review", "fail",
                 summary=(f"Reviewer 打回：{len(reasons)} 条理由（失败规则 {', '.join(failed_rules) or '无'}）；"
                          + (f"待人工确认审阅结果后决定是否打回重修（已用修复 {att}/{session['max_repairs']}）"
                             if att < session["max_repairs"] else "修复次数已用完；待人工确认后转人工")),
                 attempt=att, verdict="reject", rules_passed=rules_passed, rules_total=len(rules),
                 failed_rules=failed_rules, reasons_count=len(reasons), latency_ms=latency_ms)
        _save(session, d)
        return _detail(session, d)


def confirm_reviewer(sid: str, *, by: str = DEFAULT_OPERATOR,
                     console_dir: Path | str | None = None) -> dict:
    """【人工确认 ⑤】核对 Reviewer 裁决后确认 → 通过则进终审放行；打回则进打回决策（或修复用尽转人工）。"""
    with _lock(sid):
        session, d = _load_for_update(sid, console_dir)
        _require_stage(session, "await_reviewer_confirm", "确认 Reviewer 结果")
        tid = session.get("task_id")
        att = int(session.get("attempt") or 0)
        a_dir = d / "attempts" / f"a{att}"
        verdict = _read_json(a_dir / "verdict.json")
        if not isinstance(verdict, dict):
            raise WorkflowError("缺少 Reviewer 裁决，请先执行 Reviewer", code="stage")
        by = str(by or "").strip() or DEFAULT_OPERATOR
        rules = verdict.get("rules") or []
        failed_rules = [r.get("rule") for r in rules if not r.get("passed")]
        rules_passed = sum(1 for r in rules if r.get("passed"))
        reasons = verdict.get("reasons") or []
        report = _read_json(a_dir / "tester_report.json") or {}
        if verdict.get("verdict") == "pass":
            session["stage"] = "await_final_approval"
            session["status"] = "active"
            session["feedback"] = None
            session["last_reasons"] = []
            _log(session, d, "Human", "confirm_reviewer", "ok",
                 summary=(f"人工确认 ⑤ Reviewer 放行（操作人 {by}）：规则 {rules_passed}/{len(rules)} 通过 · "
                          f"Tester {(report.get('summary') or {}).get('passed')}/{(report.get('summary') or {}).get('total')} 用例通过 → 进入终审放行"),
                 by=by, attempt=att, verdict="pass")
        elif att < int(session.get("max_repairs") or MAX_REPAIRS):
            session["stage"] = "await_repair_decision"
            session["status"] = "active"
            session["feedback"] = reasons
            session["last_reasons"] = reasons
            _log(session, d, "Human", "confirm_reviewer", "ok",
                 summary=(f"人工确认 ⑤ Reviewer 打回（操作人 {by}）：{len(reasons)} 条理由"
                          f"（失败规则 {', '.join(failed_rules) or '无'}）→ 待决定是否打回重修"
                          f"（已用修复 {att}/{session['max_repairs']}）"),
                 by=by, attempt=att, verdict="reject", reasons_count=len(reasons))
        else:
            session["stage"] = "human_required"
            session["status"] = "human_required"
            session["feedback"] = None
            session["final"] = {
                "kind": "human_required",
                "message": f"连续打回：已用完 {session['max_repairs']} 次修复机会（共 {att + 1} 次尝试）仍未放行，转人工裁决",
                "reasons": reasons,
            }
            _log(session, d, "Human", "escalate", "human_required",
                 summary=f"人工确认 ⑤ Reviewer 打回后转人工裁决：已用完 {session['max_repairs']} 次修复机会",
                 attempt=att, attempts_used=att + 1, by=by)
        _save(session, d)
        return _detail(session, d)


def step_back(sid: str, *, by: str = DEFAULT_OPERATOR,
              console_dir: Path | str | None = None) -> dict:
    """【人工】返回上一步：回到确定性前驱阶段，并清掉下游产物/状态（上游 DDL 与草稿保留）。

    终态（done / exit / spec_rejected / human_required）不支持返回。
    """
    with _lock(sid):
        session, d = _load_for_update(sid, console_dir)
        cur = session.get("stage")
        target = _back_target(session, d)
        if target is None:
            if cur in ("done", "exit", "spec_rejected", "human_required"):
                raise WorkflowError(f"终态（{cur}）不支持返回上一步", code="stage")
            raise WorkflowError(f"当前阶段 {cur} 没有可返回的上一步", code="stage")
        by = str(by or "").strip() or DEFAULT_OPERATOR
        att = int(session.get("attempt") or 0)
        a_dir = d / "attempts" / f"a{att}"
        rec = next((a for a in (session.get("attempts") or []) if a.get("attempt") == att), None)

        def _unlink(*names):
            for n in names:
                try:
                    (a_dir / n).unlink()
                except OSError:
                    pass

        def _reset_rec(**kw):
            if rec is not None:
                rec.update(kw)

        if target == "new":
            session.update({"router": None, "recommendation": None, "task_id": None,
                            "candidates": [], "spec": None, "approval": None,
                            "draft_source": None, "new_demand": None, "note": "",
                            "feedback": None, "last_reasons": [], "final": None})
        elif target == "routed_develop":
            session.update({"spec": None, "approval": None, "draft_source": None,
                            "new_demand": None, "feedback": None, "last_reasons": [],
                            "final": None})
        elif target == "spec_draft":
            # 解冻：删冻结 DDL 与 manifest 条目、删 tests.yaml，清空历次 attempt 产物
            tid = str(session.get("task_id") or "")
            specs_dir = d / "specs"
            man_p = specs_dir / "manifest.json"
            if man_p.exists():
                man = _read_json(man_p) or {}
                entries = man.get("entries") or {}
                entries.pop(tid, None)
                if entries:
                    man["entries"] = entries
                    _write_json(man_p, man)
                else:
                    try:
                        man_p.unlink()
                    except OSError:
                        pass
            for p in (specs_dir / f"{tid}.json", d / "tests" / tid / "tests.yaml"):
                try:
                    p.unlink()
                except OSError:
                    pass
            shutil.rmtree(d / "attempts", ignore_errors=True)
            session.update({"approval": None, "attempt": 0, "attempts_used": 0,
                            "repairs_used": 0, "attempts": [], "feedback": None,
                            "last_reasons": [], "final": None})
        elif target == "await_developer":
            _unlink("ddl.sql", "load.sql", "tester_report.json", "verdict.json", "feedback.json")
            _reset_rec(developer=None, tester=None, reviewer=None, reasons=[],
                       rows=None, window=None, validation=None, edited=None)
            if rec is not None:
                for k in ("error", "edited_by", "edited_at", "confirmed_by", "confirmed_at"):
                    rec.pop(k, None)
            session.update({"attempts_used": att, "repairs_used": att,
                            "feedback": None, "last_reasons": [], "final": None})
        elif target in ("await_developer_confirm", "await_tester"):
            _unlink("tester_report.json", "verdict.json", "feedback.json")
            _reset_rec(tester=None, reviewer=None, reasons=[])
            session.update({"feedback": None, "last_reasons": [], "final": None})
        elif target == "await_tester_confirm":
            _unlink("verdict.json", "feedback.json")
            _reset_rec(reviewer=None, reasons=[])
            session.update({"feedback": None, "last_reasons": [], "final": None})
        elif target == "await_reviewer":
            _unlink("verdict.json", "feedback.json")
            _reset_rec(reviewer=None, reasons=[])
            session.update({"feedback": None, "last_reasons": [], "final": None})
        elif target == "await_reviewer_confirm":
            _unlink("feedback.json")
            session.update({"feedback": None, "final": None})
        session["stage"] = target
        session["status"] = "active"
        _log(session, d, "Human", "step_back", "ok",
             summary=f"人工返回上一步：{cur} → {target}（操作人 {by}；已清除下游产物）",
             by=by, from_stage=cur, to_stage=target)
        _save(session, d)
        return _detail(session, d)


def decide_repair(sid: str, *, approve: bool = True, reason: str = "",
                  by: str = DEFAULT_OPERATOR, console_dir: Path | str | None = None) -> dict:
    """【人工审批 2/3】Reviewer 打回（或 Developer 失败）后：同意打回重修 / 转人工终止。"""
    with _lock(sid):
        session, d = _load_for_update(sid, console_dir)
        _require_stage(session, "await_repair_decision", "打回重修决策")
        by = str(by or "").strip() or DEFAULT_OPERATOR
        att = int(session.get("attempt") or 0)
        if approve:
            if att >= int(session.get("max_repairs") or MAX_REPAIRS):
                raise WorkflowError("修复次数已用完，不能继续打回重修", code="stage")
            session["attempt"] = att + 1
            session["stage"] = "await_developer"
            session["status"] = "active"
            _log(session, d, "Human", "approve_repair", "ok",
                 summary=(f"人工审批：同意打回重修（第 {att + 1} 次修复，Developer 携带本轮 "
                          f"{len(session.get('feedback') or [])} 条理由重生成；操作人 {by}）"),
                 by=by, next_attempt=att + 1, reasons_count=len(session.get("feedback") or []))
        else:
            reason = str(reason or "").strip() or "人工决定转人工处理"
            session["stage"] = "human_required"
            session["status"] = "human_required"
            session["feedback"] = None
            session["final"] = {"kind": "human_required", "message": reason,
                                "reasons": session.get("last_reasons") or []}
            _log(session, d, "Human", "escalate", "human_required",
                 summary=f"人工决定转人工终止（{reason}；操作人 {by}）", by=by, reason=reason)
        _save(session, d)
        return _detail(session, d)


_PUBLISH_LOCK = threading.RLock()


def _rewrite_sql_to_adadm(sql: str) -> str:
    """把沙箱 SQL（dev schema）改写为上线 SQL（adadm schema）：去掉 CREATE SCHEMA 语句、dev. → adadm.

    按语句删 `CREATE SCHEMA ...;` 而不是按行：P1-2 起 LLM 生成的 ddl.sql 是单行多语句
    （``CREATE SCHEMA IF NOT EXISTS dev; CREATE TABLE dev.x (...);``），按行匹配会把整行
    （连 CREATE TABLE 一起）当建 schema 跳过，导致发布时 INSERT 找不到目标表。
    """
    text = re.sub(r"\bCREATE\s+SCHEMA\b[^;]*;?", " ", sql, flags=re.I)
    text = re.sub(r"\bdev\.", "adadm.", text)
    return text.strip()


def publish_delivery(session: dict, d: Path, *, db_path: Path | str | None = None) -> dict:
    """交付放行后把目标表发布上线到底库 ``adadm.<target>``（用冻结产物 DDL + 加工口径重放）。

    - 幂等：``adadm.<target>`` 已有数据（已上线）则跳过，不覆盖已有物理表；
    - 自动登记语义库：发布到**真实底库**成功后再调用 ``semantic_register.register``，
      把交付表补进 ``data/*.csv`` / ``sql/schema.sql`` / ``semantic/tables.yaml`` 并重生成 Hive DDL，
      再跑 loader + check_naming 验证；登记失败不使发布回滚（表已上线，语义层未跟上只是「可查但未登记」）。
      ``db_path``（或 ``ADQUEST_BASE_DB``）指向临时副本库时不登记，避免污染真实语义层。
    - 发布失败不抛出，返回 ``error`` 记入 ``final.published``（交付本身不因发布回滚）。
    """
    spec = session.get("spec") or {}
    target = str((spec.get("target") or {}).get("table") or "")
    if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", target):
        return {"published": False, "table": target, "error": "DDL缺少合法目标表名"}
    db = demand._db_path(db_path)
    is_real_db = str(db.resolve()) == str(BASE_DB.resolve())
    if not db.exists():
        return {"published": False, "table": target, "error": f"底库不存在：{db}"}
    cur = demand.table_status(target, db_path=db)
    if cur["online"]:
        return {"published": False, "table": target, "already_online": True,
                "rows": cur["rows"], "at": _now(),
                "note": f"adadm.{target} 已上线，跳过重复发布"}
    att = int(session.get("attempt") or 0)
    a_dir = d / "attempts" / f"a{att}"
    ddl_p, load_p = a_dir / "ddl.sql", a_dir / "load.sql"
    if not (ddl_p.exists() and load_p.exists()):
        return {"published": False, "table": target,
                "error": "缺少 Developer 产物（ddl.sql / load.sql）"}
    ddl_sql = _rewrite_sql_to_adadm(ddl_p.read_text(encoding="utf-8"))
    load_sql = _rewrite_sql_to_adadm(load_p.read_text(encoding="utf-8"))
    try:
        con = duckdb.connect(str(db))
    except Exception as exc:  # noqa: BLE001
        return {"published": False, "table": target, "error": f"打开底库失败：{exc}"}
    try:
        con.execute("BEGIN")
        for stmt in [x.strip() for x in ddl_sql.split(";") if x.strip()]:
            con.execute(stmt)
        for stmt in [x.strip() for x in load_sql.split(";") if x.strip()]:
            con.execute(stmt)
        rows = int(con.execute(f"select count(*) from adadm.{target}").fetchone()[0])
        con.execute("COMMIT")
    except Exception as exc:  # noqa: BLE001
        try:
            con.execute("ROLLBACK")
        except Exception:  # noqa: BLE001
            pass
        return {"published": False, "table": target,
                "error": f"{type(exc).__name__}: {exc}"[:300]}
    finally:
        con.close()

    # 发布成功 → 真实底库自动登记语义库（临时副本库/单测注入的 db 不登记）
    reg = {"registered": False, "skipped": True}
    if is_real_db:
        try:
            from . import semantic_register
            with _PUBLISH_LOCK:
                reg = semantic_register.register(spec, db)
        except Exception as exc:  # noqa: BLE001
            reg = {"registered": False, "error": f"{type(exc).__name__}: {exc}"[:200]}
    note = f"adadm.{target} 已上线（{rows} 行）"
    if reg.get("registered"):
        note += f"；已登记语义库（{'/'.join(reg.get('steps', []))}）"
    elif reg.get("error"):
        note += f"；语义库登记失败：{str(reg.get('error'))[:120]}"
    return {"published": True, "table": target, "rows": rows, "at": _now(),
            "note": note, "registered": reg}


def republish_session(sid: str, *, console_dir: Path | str | None = None) -> dict:
    """终审已放行（done）但目标表上线失败的会话：按冻结产物重试发布上线（幂等）。

    成功/失败都更新 ``final.published`` 并记一条 Human/republish 日志；已上线或离线模式（``ADQUEST_NO_PUBLISH``）直接返回。
    """
    with _lock(sid):
        session, d = _load_for_update(sid, console_dir)
        _require_stage(session, "done", "重试发布上线")
        fin = session.setdefault("final", {})
        pub0 = fin.get("published") or {}
        if pub0.get("published") or pub0.get("already_online") or os.environ.get("ADQUEST_NO_PUBLISH"):
            return _detail(session, d)
        with _PUBLISH_LOCK:
            try:
                pub = publish_delivery(session, d)
            except Exception as exc:  # noqa: BLE001
                pub = {"published": False, "error": f"{type(exc).__name__}: {exc}"[:300]}
        fin["published"] = pub
        if pub.get("published"):
            note = f"；重试上线成功：目标表 adadm.{pub.get('table')}（{pub.get('rows')} 行）"
        elif pub.get("already_online"):
            note = f"；目标表 adadm.{pub.get('table')} 已上线（跳过）"
        elif pub.get("error"):
            note = f"；重试上线失败：{str(pub.get('error'))[:120]}"
        else:
            note = "；重试上线未执行"
        _log(session, d, "Human", "republish", "ok" if (pub.get("published") or pub.get("already_online")) else "error",
             summary=f"人工重试发布上线 ({sid}){note}", published=pub)
        _save(session, d)
        return _detail(session, d)


def final_approve(sid: str, *, by: str = DEFAULT_OPERATOR,
                  console_dir: Path | str | None = None) -> dict:
    """【人工审批 2】Reviewer 放行后的终审确认：验收交付 → done，并把目标表发布上线 adadm."""
    with _lock(sid):
        session, d = _load_for_update(sid, console_dir)
        _require_stage(session, "await_final_approval", "终审放行")
        by = str(by or "").strip() or DEFAULT_OPERATOR
        pub = {"published": False, "skipped": True}
        if not os.environ.get("ADQUEST_NO_PUBLISH"):
            with _PUBLISH_LOCK:
                try:
                    pub = publish_delivery(session, d)
                except Exception as exc:  # noqa: BLE001
                    pub = {"published": False, "error": f"{type(exc).__name__}: {exc}"[:300]}
        session["stage"] = "done"
        session["status"] = "done"
        session["final"] = {
            "kind": "done", "approved_by": by, "approved_at": _now(),
            "task_id": session.get("task_id"),
            "attempts_used": session.get("attempts_used"),
            "repairs_used": session.get("repairs_used"),
            "spec_sha256": (session.get("approval") or {}).get("sha256"),
            "published": pub,
        }
        pub_note = ""
        if pub.get("published"):
            pub_note = f"；目标表上线 adadm.{pub.get('table')}（{pub.get('rows')} 行）"
        elif pub.get("already_online"):
            pub_note = f"；目标表 adadm.{pub.get('table')} 已上线（跳过重复发布）"
        elif pub.get("error"):
            pub_note = f"；目标表上线失败：{str(pub.get('error'))[:80]}"
        _log(session, d, "Human", "final_approve", "ok",
             summary=(f"人工终审放行（{by}）→ 已交付 {session.get('task_id')}："
                      f"attempts={session.get('attempts_used')}，修复 {session.get('repairs_used')} 次"
                      f"{pub_note}"),
             by=by, task_id=session.get("task_id"), published=pub)
        _save(session, d)
        return _detail(session, d)
