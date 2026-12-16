#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""已有需求相似度命中 + 已上线表推荐（阶段 8.7）。

工作台在 Router 分诊后、Analyst 起草前先问一句：这条业务需求是不是已经在任务集里
（相似度 > 90%），或者明确点名了一张已上线的表？
  - 命中已有需求且目标表已在库里（``adadm.<target>`` 有数据）→ **优先推荐已有表**，
    并直接给出可执行的查询 SQL（按最近 7 个分区 / 最多 200 行实测跑过再返回）；
  - 命中已有需求但目标表尚未上线 → 不推荐直查（表都还没有，给 SQL 是假的），
    提示「可按该任务起草 DDL 开发」；
  - 未命中但文本点名了语义层里已上线的物理表（expose=true 且 adadm 有数据）→
    推荐该表 + 查询 SQL；
  - 都不命中 → 交给 ``spec.new_demand`` 按全新需求起草（LLM + 校验器 + 审批冻结）。

相似度口径（可解释、不调模型）：
  - 归一化（去空白 / 标点、转小写）后的字符序列相似度（difflib.SequenceMatcher）；
  - 目标表名精确出现在需求里 / Router 精确命中任务 → 记 1.0；
  - 阈值 ``SIMILARITY_THRESHOLD = 0.90``（严格大于）。
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from difflib import SequenceMatcher
from pathlib import Path

import duckdb

from .sandbox import base_db_path
from .spec import analyst, validate as spec_validate

SIMILARITY_THRESHOLD = 0.90
QUERY_DAYS = 7
QUERY_LIMIT = 200
SAMPLE_ROWS = 3

_NORM_RE = re.compile(r"[\s\u3000,，。.;；:：、!！?？()（）\[\]【】\"'“”‘’《》<>/\-—_]+")
_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class DemandError(Exception):
    """推荐计算前置条件不满足（非法表名等）。"""


def normalize(text: str) -> str:
    return _NORM_RE.sub("", str(text or "")).lower()


def similarity(text: str, raw: str) -> float:
    """归一化字符序列相似度（0~1，保留 4 位小数）。"""
    a, b = normalize(text), normalize(raw)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    return round(SequenceMatcher(None, a, b).ratio(), 4)


def _jsonable(v):
    if v is None or isinstance(v, (int, float, bool, str)):
        return v
    return str(v)


def _ident(name: str) -> str:
    if not isinstance(name, str) or not _IDENT_RE.match(name):
        raise DemandError(f"非法标识符：{name!r}")
    return name


def _db_path(db_path: Path | str | None = None) -> Path:
    return Path(db_path) if db_path else base_db_path()


def table_status(table: str, *, db_path: Path | str | None = None) -> dict:
    """目标物理表是否已上线：``adadm.<table>`` 存在且有数据（只读打开，不写库）。"""
    table = str(table or "")
    out = {"table": table, "online": False, "rows": 0, "dt_min": None, "dt_max": None,
           "columns": [], "reason": ""}
    if not _IDENT_RE.match(table):
        out["reason"] = "表名不合规"
        return out
    p = _db_path(db_path)
    if not p.exists():
        out["reason"] = f"库文件不存在：{p}"
        return out
    try:
        con = duckdb.connect(str(p), read_only=True)
    except Exception as exc:  # noqa: BLE001
        out["reason"] = f"打开库失败：{exc}"
        return out
    try:
        hit = con.execute(
            "select count(*) from information_schema.tables "
            "where table_schema = 'adadm' and table_name = ?", [table]).fetchone()[0]
        if not hit:
            out["reason"] = f"adadm.{table} 不在库里（尚未上线）"
            return out
        cols = [r[0] for r in con.execute(
            "select column_name from information_schema.columns "
            "where table_schema = 'adadm' and table_name = ? order by ordinal_position",
            [table]).fetchall()]
        out["columns"] = cols
        rows = con.execute(f"select count(*) from adadm.{_ident(table)}").fetchone()[0]
        out["rows"] = int(rows)
        if "dt" in cols:
            lo, hi = con.execute(
                f"select min(dt), max(dt) from adadm.{_ident(table)}").fetchone()
            if lo and hi:
                out["dt_min"], out["dt_max"] = str(lo), str(hi)
        out["online"] = rows > 0
        if not rows:
            out["reason"] = f"adadm.{table} 存在但无数据（0 行，不算上线）"
        return out
    finally:
        con.close()


def _grain_keys(spec: dict) -> list[str]:
    grain = str((spec.get("target") or {}).get("grain") or "")
    return [x.strip() for x in re.split(r"\s*×\s*|\s+[xX]\s+", grain) if x.strip()]


def build_query_sql(table: str, columns: list[str], *, grain: list[str] | None = None,
                    dt_max: str | None = None, days: int = QUERY_DAYS,
                    limit: int = QUERY_LIMIT) -> str:
    """生成查已有表的 SQL：按最近 days 个 dt 分区过滤、按 dt 倒序 + 粒度键排序、LIMIT。"""
    table = _ident(table)
    cols = [_ident(c) for c in columns]
    if not cols:
        raise DemandError("查询 SQL 需要至少一列")
    sql = f"SELECT {', '.join(cols)}\nFROM adadm.{table}"
    if dt_max:
        end = datetime.strptime(dt_max, "%Y%m%d")
        start = (end - timedelta(days=max(int(days), 1) - 1)).strftime("%Y%m%d")
        sql += f"\nWHERE dt BETWEEN '{start}' AND '{dt_max}'"
    order = []
    if dt_max:
        order.append("dt DESC")
    for k in (grain or []):
        if k != "dt":
            order.append(f"{_ident(k)}")
    if order:
        sql += "\nORDER BY " + ", ".join(order)
    sql += f"\nLIMIT {int(limit)};"
    return sql


def _run_query(sql: str, *, db_path: Path | str | None = None) -> dict:
    """在只读连接上实测执行查询 SQL，返回是否可执行 + 前几行样例。"""
    p = _db_path(db_path)
    out = {"query_ok": False, "query_rows": 0, "sample_columns": [], "sample_rows": [],
           "error": ""}
    if not p.exists():
        out["error"] = f"库文件不存在：{p}"
        return out
    try:
        con = duckdb.connect(str(p), read_only=True)
    except Exception as exc:  # noqa: BLE001
        out["error"] = f"打开库失败：{exc}"
        return out
    try:
        cur = con.execute(sql)
        cols = [d[0] for d in (cur.description or [])]
        rows = cur.fetchall()
        out["query_ok"] = True
        out["query_rows"] = len(rows)
        out["sample_columns"] = cols
        out["sample_rows"] = [[_jsonable(v) for v in row] for row in rows[:SAMPLE_ROWS]]
        return out
    except Exception as exc:  # noqa: BLE001
        out["error"] = str(exc)
        return out
    finally:
        con.close()


def _task_entries(sem: dict) -> list[dict]:
    return [e for e in analyst.load_tasks() if analyst.is_spec_task(e)]


def _physical_names(db_path: Path | str | None = None) -> list[tuple]:
    """底库 adadm schema 下的物理表名（只读）。"""
    p = _db_path(db_path)
    if not p.exists():
        return []
    try:
        con = duckdb.connect(str(p), read_only=True)
    except Exception:  # noqa: BLE001
        return []
    try:
        return con.execute(
            "select table_name from information_schema.tables "
            "where table_schema = 'adadm' order by table_name").fetchall()
    except Exception:  # noqa: BLE001
        return []
    finally:
        con.close()


def _recommend_payload(*, task_id: str | None, table: str, similarity_value: float,
                       basis: str, status: dict, spec: dict | None = None,
                       sem: dict | None = None, db_path: Path | str | None = None) -> dict:
    """组装推荐结果：选列 + 生成查询 SQL + 实测执行。

    查询 SQL 只选 exposure=query 的列（restricted / pii 列不直接带给用户）。
    """
    tab = ((sem or {}).get("tables") or {}).get(table) or {}
    query_cols = {c["n"] for c in (tab.get("columns") or [])
                  if c.get("exposure", "query") == "query"}
    cols_physical = [c for c in (status.get("columns") or []) if not query_cols or c in query_cols]
    pick: list[str] = []
    grain: list[str] = []
    if tab.get("grain"):
        grain = [x.strip() for x in re.split(r"\s*×\s*|\s+[xX]\s+", str(tab["grain"])) if x.strip()]
    if spec:
        grain = _grain_keys(spec) or grain
        if tab:  # 目标表在语义层时才按 DDL 输出列精简选列；已上线交付表（无语义条目）直接选全部物理列
            for oc in (spec.get("output_columns") or []):
                n = oc.get("name")
                if n in cols_physical and n not in pick:
                    pick.append(n)
    if not pick:
        pick = cols_physical[:24]
    sql = build_query_sql(table, pick, grain=grain, dt_max=status.get("dt_max"))
    q = _run_query(sql, db_path=db_path)
    pct = f"{similarity_value * 100:.1f}%"
    title = f"命中已有需求 {task_id}" if task_id else f"点名已上线表 {table}"
    reason = (f"{title}（相似度 {pct}）；adadm.{table} 已上线（{status.get('rows', 0)} 行"
              + (f"，dt {status.get('dt_min')}~{status.get('dt_max')}" if status.get("dt_max") else "")
              + "），可直接查询")
    return {
        "kind": "registered_task" if task_id else "online_table",
        "task_id": task_id,
        "table": table,
        "online": bool(status.get("online")),
        "rows": status.get("rows", 0),
        "dt_min": status.get("dt_min"),
        "dt_max": status.get("dt_max"),
        "similarity": similarity_value,
        "basis": basis,
        "query_sql": sql,
        "query_ok": q["query_ok"],
        "query_rows": q["query_rows"],
        "sample_columns": q["sample_columns"],
        "sample_rows": q["sample_rows"],
        "error": q["error"],
        "reason": reason,
    }


def recommend(text: str, *, task_id: str | None = None,
              db_path: Path | str | None = None,
              threshold: float = SIMILARITY_THRESHOLD, top: int = 3) -> dict:
    """业务需求 → 已有需求命中 / 已上线表推荐（含查询 SQL）。

    ``task_id``：Router 精确命中的已注册任务（相似度记 1.0，basis=task_id）。
    """
    text = str(text or "").strip()
    sem = spec_validate.load_semantics()
    entries = _task_entries(sem)
    out: dict = {
        "threshold": threshold, "text": text, "hit": False, "task_id": None,
        "similarity": 0.0, "basis": "none", "candidates": [], "recommended": None,
        "note": "",
    }
    if not text:
        out["note"] = "需求为空"
        return out

    scored: list[tuple[float, str, str, dict]] = []
    for e in entries:
        eid = e["id"]
        table = str(e.get("target_table") or "")
        if task_id and eid == task_id:
            sim, basis = 1.0, "task_id"
        elif table and table in text:
            sim, basis = 1.0, "table_name"
        else:
            sim, basis = similarity(text, str(e.get("raw") or "")), "raw_similarity"
        scored.append((sim, eid, basis, e))
    scored.sort(key=lambda x: (-x[0], x[1]))
    best_sim, best_id, best_basis, best_entry = scored[0]

    # 候选列表（带目标表上线状态）
    cands = []
    for sim, eid, basis, e in scored[:max(int(top), 1)]:
        st = table_status(str(e.get("target_table") or ""), db_path=db_path)
        cands.append({"task_id": eid, "similarity": sim, "basis": basis,
                      "target_table": st["table"], "table_online": st["online"],
                      "rows": st["rows"], "physical_rows": st["rows"]})
    out["candidates"] = cands

    if best_sim > threshold:
        out["hit"] = True
        out["task_id"] = best_id
        out["similarity"] = best_sim
        out["basis"] = best_basis
        table = str(best_entry.get("target_table") or "")
        st = table_status(table, db_path=db_path)
        pct = f"{best_sim * 100:.1f}%"
        if st["online"]:
            spec = analyst.draft_spec(best_entry, sem)
            out["recommended"] = _recommend_payload(
                task_id=best_id, table=table, similarity_value=best_sim,
                basis=best_basis, status=st, spec=spec, sem=sem, db_path=db_path)
        else:
            out["note"] = (f"命中已有需求 {best_id}（相似度 {pct}），但目标表 adadm.{table} "
                           f"尚未上线（{st.get('reason') or '未上线'}），不能直接查询；"
                           f"可按任务 {best_id} 起草 DDL 进入开发。")
        return out

    # 未命中已有需求：文本明确点名已上线表 → 推荐该表直查（长表名优先，避免子串误命中）
    # 候选 = 语义层表 ∪ 底库里已上线的物理表（含新需求交付后发布上线、尚未登记语义层的 adadm 表）
    names = []
    for tname, tab in (sem.get("tables") or {}).items():
        if tab.get("expose", True) is False:
            continue
        if tname in text:
            names.append(tname)
    try:
        phys = [r[0] for r in _physical_names(db_path)]
    except Exception:  # noqa: BLE001
        phys = []
    for tname in phys:
        if tname not in (sem.get("tables") or {}) and tname in text:
            names.append(tname)
    names = sorted(set(names), key=len, reverse=True)
    for tname in names:
        st = table_status(tname, db_path=db_path)
        if st["online"]:
            out["hit"] = True
            out["task_id"] = None
            out["similarity"] = 1.0
            out["basis"] = "table_name"
            out["recommended"] = _recommend_payload(
                task_id=None, table=tname, similarity_value=1.0,
                basis="table_name", status=st, spec=None, sem=sem, db_path=db_path)
            return out

    if best_sim > threshold - 0.15:
        out["note"] = (f"与已注册任务 {best_id} 相似度 {best_sim * 100:.1f}%（未超过 "
                       f"{threshold * 100:.0f}% 阈值），按新需求起草")
    else:
        out["note"] = "未命中已有需求，可按全新需求起草 DDL"
    return out


if __name__ == "__main__":  # pragma: no cover
    import argparse
    import json

    ap = argparse.ArgumentParser(description="已有需求相似度命中 + 已上线表推荐")
    ap.add_argument("text")
    ap.add_argument("--task-id", default=None)
    ap.add_argument("--db", default=None)
    args = ap.parse_args()
    print(json.dumps(recommend(args.text, task_id=args.task_id, db_path=args.db),
                     ensure_ascii=False, indent=2))
