#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Tester（阶段 4）：只拿 SQL + 规格 + 沙箱，不看 Developer 对话。

职责边界（与阶段 4 验收一一对应）：
  1. **生成测试 YAML**：从冻结 spec + 语义层派生（空值 / 唯一键 / 值域 / 时间跨度 /
     口径复算 / 行数守恒 / 静态守卫），体例对齐项目二 ``eval/gold_sql.yaml``：
     文件头注释交代来源，正文 ``fixed_criteria`` + ``cases``。
  2. **固定判据优先**：``spec.acceptance`` 原文逐条抄进 ``fixed_criteria``（``mutable: false``），
     Tester 只补充 cases 并挂 ``covers``；没有用例覆盖的固定判据标 ``status: manual``，
     不假装已自动验证，更不改写判据。
  3. **沙箱独立执行**：Tester 自己新建一份 run 副本（不复用 Developer 的 work.duckdb），
     把 DDL / 装载 SQL 在副本里重放，再跑用例。失败输出结构化 ``report.json``：
     用例、期望、实际、证据 SQL、差异行样例。
  4. **不靠模型判分**：全部是确定性 SQL / AST 检查；静态守卫拦未授权 restricted 列、
     未保护除法（除零）、源表引用不全（漏 join）、禁用方言与命名。
  5. **20 条任务各产 tests.yaml**：单表任务给可执行用例；C5 流程守卫型给 process_guard；
     D 类出口给 negative_route（期望 clarify / refuse / route，且不产 SQL）。

用法：
    python -m adquest.devagent.tester --all-tests
    python -m adquest.devagent.tester --task A1 --run-dir runs/stage3_A1
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sqlglot
import sys
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import duckdb
import yaml
from sqlglot import exp

from .sandbox import BASE_DB, Sandbox, WORK_SCHEMA
from .spec import analyst, validate as spec_validate

ROOT = Path(__file__).resolve().parents[3]
DEFAULT_TESTS = ROOT / "build" / "devagent" / "tests"
NUMERIC_TYPES = ("bigint", "int", "integer", "decimal", "numeric", "double", "float", "hugeint")
IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
DATE_RE = re.compile(r"^\d{8}$")


class TesterError(Exception):
    """测试生成或执行的前置条件不满足。"""


# --------------------------------------------------------------------------- #
# 小工具
# --------------------------------------------------------------------------- #
def _ident(name: str) -> str:
    if not isinstance(name, str) or not IDENT_RE.match(name):
        raise TesterError(f"非法标识符：{name!r}")
    return name


def _date(s: str) -> str:
    if not isinstance(s, str) or not DATE_RE.match(s):
        raise TesterError(f"非法日期（须 yyyyMMdd）：{s!r}")
    return s


def _q(s: str) -> str:
    return "'" + str(s).replace("'", "''") + "'"


def _jsonable(v):
    if isinstance(v, Decimal):
        return float(round(v, 6))
    if isinstance(v, (datetime, date)):
        return str(v)
    if isinstance(v, (list, tuple)):
        return [_jsonable(x) for x in v]
    if isinstance(v, dict):
        return {str(k): _jsonable(x) for k, x in v.items()}
    return v


def _grain_keys(spec: dict) -> list[str]:
    grain = spec["target"]["grain"]
    keys = [x.strip() for x in re.split(r"\s*×\s*|\s+[xX]\s+", grain) if x.strip()]
    if "dt" not in keys:
        raise TesterError(f"粒度不含 dt：{grain!r}（表必须按 dt 分区）")
    return keys


def _resolve_window(refresh_range: dict, span: tuple[str, str]) -> dict:
    """回刷范围 → (start, end)。规则与阶段 3 一致：full / last_n / range。"""
    min_dt, max_dt = span
    mode = refresh_range.get("mode")
    if mode == "full":
        start, end = min_dt, max_dt
    elif mode == "last_n":
        n = int(refresh_range.get("n") or 0)
        if n <= 0:
            raise TesterError(f"last_n 的 n 非法：{refresh_range!r}")
        end = max_dt
        start = (datetime.strptime(max_dt, "%Y%m%d") - timedelta(days=n - 1)).strftime("%Y%m%d")
        if start < min_dt:
            raise TesterError(f"last_n={n} 超出源表数据起点 {min_dt}")
    elif mode == "range":
        start, end = str(refresh_range.get("start_dt") or ""), str(refresh_range.get("end_dt") or "")
        if not (DATE_RE.match(start) and DATE_RE.match(end)):
            raise TesterError(f"range 模式缺合法 start_dt/end_dt：{refresh_range!r}")
        if start > end:
            raise TesterError(f"range 起止颠倒：{start} > {end}")
    else:
        raise TesterError(f"refresh_range.mode 不支持：{mode!r}")
    return {"mode": mode, "start": start, "end": end}


def _source_span(sources: list[str], sem: dict) -> tuple[str, str]:
    """源表（只取带 dt 分区的表，维表无 dt 跳过）的时间跨度。"""
    dated = []
    for s in sources:
        tab = sem["tables"].get(s)
        if tab and any(c["n"] == "dt" for c in tab["columns"]):
            dated.append(s)
    if not dated:
        raise TesterError(f"源表都没有 dt 分区列，无法派生回刷窗口：{sources}")
    con = duckdb.connect(str(BASE_DB), read_only=True)
    try:
        mins, maxs = [], []
        for s in dated:
            row = con.execute(f"SELECT MIN(dt), MAX(dt) FROM adadm.{_ident(s)}").fetchone()
            if not row or row[0] is None or row[1] is None:
                raise TesterError(f"源表 adadm.{s} 无数据，无法派生时间跨度")
            mins.append(str(row[0]))
            maxs.append(str(row[1]))
        return min(mins), max(maxs)
    finally:
        con.close()


def _measure_columns(spec: dict, sem: dict) -> list[str]:
    """单源表里可加的数值列（排除 PII、未授权 restricted、不可加列）。"""
    sources = spec.get("source_tables") or []
    if len(sources) != 1 or sources[0] not in sem["tables"]:
        return []
    src_tab = sem["tables"][sources[0]]
    key_cols = set(_grain_keys(spec)) | {oc["name"] for oc in (spec.get("output_columns") or [])}
    allowed = set(spec.get("restricted_columns") or [])
    out: list[str] = []
    for c in src_tab["columns"]:
        n = c["n"]
        if n in key_cols:
            continue
        if c.get("exposure", "query") == "pii":
            continue
        typ = (c.get("type") or "").lower().split("(")[0]
        if typ not in NUMERIC_TYPES:
            continue
        if c.get("additive", True) is False:
            continue
        if c.get("exposure") == "restricted" and n not in allowed:
            continue
        out.append(n)
    return out


def _is_direct_aggregate(spec: dict, sem: dict) -> bool:
    """判断是否「单源表 → 按粒度直接可加汇总」形态（阶段 3 最小闭合同款）。

    只有这种形态，Tester 才能从源表确定性地推出 row_count / metric_sum 的期望值；
    多源 join / 窗口派生 / 不可加列 / 改口径 / 自回刷一律不猜，只留结构用例 + 人工判据。
    """
    if spec.get("build"):
        return False
    sources = spec.get("source_tables") or []
    if len(sources) != 1 or sources[0] not in sem["tables"]:
        return False
    if spec["target"]["table"] == sources[0]:
        return False
    src_tab = sem["tables"][sources[0]]
    src_cols = {c["n"]: c for c in src_tab["columns"]}
    if not set(_grain_keys(spec)) <= set(src_cols):
        return False
    for oc in spec.get("output_columns") or []:
        if oc["name"] not in src_cols:
            return False
        c = src_cols[oc["name"]]
        if c.get("additive", True) is False and (c.get("type") or "").lower().split("(")[0] in NUMERIC_TYPES:
            return False
    for m in spec.get("metrics") or []:
        if m.get("window"):
            return False
        if m["name"] not in src_cols:
            return False
    return True


def _source_stats(source: str, columns: list[str], start: str, end: str) -> dict:
    """源表在窗口内各列的空值数与最小值，用来决定 non_null / value_range 是否适用。"""
    if not columns:
        return {}
    con = duckdb.connect(str(BASE_DB), read_only=True)
    try:
        parts = []
        for c in columns:
            cid = _ident(c)
            parts.append(f"SUM(CASE WHEN {cid} IS NULL THEN 1 ELSE 0 END)")
            parts.append(f"MIN(CAST({cid} AS DOUBLE))")
        sql = (
            f"SELECT {', '.join(parts)} FROM adadm.{_ident(source)} "
            f"WHERE dt BETWEEN {_q(_date(start))} AND {_q(_date(end))}"
        )
        row = con.execute(sql).fetchone()
        out = {}
        for i, c in enumerate(columns):
            nulls = row[2 * i] if row else None
            mn = row[2 * i + 1] if row else None
            out[c] = {"nulls": int(nulls or 0), "min": None if mn is None else float(mn)}
        return out
    finally:
        con.close()


# --------------------------------------------------------------------------- #
# 测试生成
# --------------------------------------------------------------------------- #
def _criteria_coverage(acceptance: list[str], cases: list[dict]) -> list[dict]:
    """把固定判据挂到自动用例上；挂不上的标 manual，不假装已覆盖。"""
    ids = [c["id"] for c in cases]
    out: list[dict] = []
    for i, text in enumerate(acceptance):
        hit: list[str] = []

        def add(pred) -> None:
            for cid in ids:
                if pred(cid) and cid not in hit:
                    hit.append(cid)

        divish = any(k in text for k in ("除零", "分母", "不报错"))
        if divish:
            add(lambda c: c == "static.no_unguarded_division" or c.startswith("ratio_safe."))
        if "主键" in text or "唯一" in text:
            add(lambda c: c in ("pk_unique", "pk_not_null"))
        if "建表" in text:
            add(lambda c: c == "table_exists")
        if "保留" in text:
            add(lambda c: c == "columns_present")
        if any(k in text for k in ("对账", "复算", "一致")):
            add(lambda c: (c.startswith(("metric_sum.", "window_recompute.", "avg_recompute.",
                                         "ratio_safe."))
                           or c in ("row_count", "join_row_count", "dt_coverage",
                                    "columns_present")))
        if "日均" in text or "÷" in text:
            add(lambda c: c.startswith("avg_recompute."))
        if any(k in text for k in ("跨度", "8 位", "yyyyMMdd", "窗口起止")):
            add(lambda c: c in ("dt_coverage", "dt_in_window", "join_row_count"))
        if "NULL" in text and not divish:
            add(lambda c: c in ("pk_not_null", "non_null"))
        if any(k in text for k in ("行数", "join", "不放大")):
            add(lambda c: c in ("row_count", "join_row_count", "static.source_tables"))
        if "覆盖" in text:
            add(lambda c: c in ("columns_present", "pk_not_null", "dt_coverage"))
        out.append({
            "id": f"F{i + 1}",
            "text": text,
            "mutable": False,
            "covered_by": hit,
            "status": "covered" if hit else "manual",
        })
    return out


def _build_cases(spec: dict, sem: dict, grain: list[str], window: dict) -> list[dict]:
    """build 计划（多源/窗口/比率）的数据用例：全部从冻结 build 计划推，不猜。"""
    b = spec["build"]
    table = spec["target"]["table"]
    outs = [oc["name"] for oc in (spec.get("output_columns") or [])]
    out_set = set(outs)
    alias_table = {s["alias"]: s["table"] for s in b.get("sources") or []}
    day = list(b.get("day_columns") or [])
    wins = list(b.get("window_columns") or [])
    ratios = list(b.get("ratio_columns") or [])
    sources = list(alias_table.values())
    cases: list[dict] = []
    st, en = window["start"], window["end"]
    ks = ", ".join(grain)

    # 行数守恒：单源直接数；多源数各源粒度键并集
    if len(sources) == 1:
        cases.append({
            "id": "row_count", "type": "sql_data", "check": "row_count",
            "name": "行数守恒：目标表行数 = 源表窗口内按粒度分组的组数",
            "params": {"table": table, "source": sources[0], "keys": grain,
                       "start": st, "end": en},
        })
    else:
        cases.append({
            "id": "join_row_count", "type": "sql_data", "check": "join_row_count",
            "name": "多源合并行数守恒：目标表行数 = 各源窗口内粒度键并集",
            "params": {"table": table, "sources": sources, "keys": grain,
                       "start": st, "end": en},
        })

    # 暴露的日列：与各自源表窗口内合计对账
    for d in day:
        if d["name"] not in out_set:
            continue
        src = alias_table[d["alias"]]
        cases.append({
            "id": f"metric_sum.{d['name']}", "type": "sql_data", "check": "metric_sum",
            "name": f"口径复算：{d['name']} 与源表 {src}.{d['col']} 窗口内合计一致",
            "params": {"table": table, "source": src, "col": d["col"],
                       "target_col": d["name"], "keys": grain, "start": st, "end": en},
        })

    # 滚动窗口：以同 base 的 1d 列（= 单日值）为锚，在目标表内自复算
    anchor_of: dict[str, str] = {}
    for w in wins:
        if int(w["days"]) == 1 and not w.get("avg") and w["name"] in out_set:
            anchor_of[w["base"]] = w["name"]
    sum_of: dict[tuple[str, int], str] = {}
    for w in wins:
        if not w.get("avg"):
            sum_of[(w["base"], int(w["days"]))] = w["name"]
    for w in wins:
        name = w["name"]
        if name not in out_set:
            continue
        days = int(w["days"])
        base = w["base"]
        if w.get("avg"):
            sum_col = sum_of.get((base, days))
            if sum_col and sum_col in out_set:
                cases.append({
                    "id": f"avg_recompute.{name}", "type": "sql_data", "check": "avg_recompute",
                    "name": f"日均复算：{name} = {sum_col} ÷ {days}",
                    "params": {"table": table, "col": name, "sum_col": sum_col, "days": days},
                })
            continue
        anchor = anchor_of.get(base)
        if days > 1 and anchor and anchor in out_set:
            cases.append({
                "id": f"window_recompute.{name}", "type": "sql_data", "check": "window_recompute",
                "name": f"窗口复算：{name} = 目标表按 dt 近 {days} 天 {anchor} 滚动合计",
                "params": {"table": table, "col": name, "anchor": anchor,
                           "keys": grain, "days": days},
            })

    # 比率列：分母为 0 必须 NULL，非 0 必须等于 num/den（容差 1e-3，列按 4 位小数落表）
    for r in ratios:
        if r["name"] not in out_set:
            continue
        cases.append({
            "id": f"ratio_safe.{r['name']}", "type": "sql_data", "check": "ratio_safe",
            "name": f"比率口径：{r['name']} = {r['num']} ÷ {r['den']}，分母为 0 返回 NULL 不报错",
            "params": {"table": table, "col": r["name"], "num": r["num"], "den": r["den"]},
        })
    return cases


def derive_tests(spec: dict, entry: dict | None = None, sem: dict | None = None) -> dict:
    """从冻结 spec + 语义层派生一份 tests.yaml 文档（不调模型、不联网）。"""
    sem = sem or spec_validate.load_semantics()
    task_id = spec["task_id"]
    grain = _grain_keys(spec)
    sources = list(spec.get("source_tables") or [])
    span = _source_span(sources, sem)
    window = _resolve_window(spec["refresh_range"], span)
    allowed = list(spec.get("restricted_columns") or [])

    required_cols: list[str] = []
    for name in grain + [oc["name"] for oc in (spec.get("output_columns") or [])]:
        if name not in required_cols:
            required_cols.append(name)

    cases: list[dict] = [
        {
            "id": "table_exists", "type": "sql_data", "check": "table_exists",
            "name": "目标表在沙箱工作 schema dev 建出",
            "params": {"table": spec["target"]["table"]},
        },
        {
            "id": "columns_present", "type": "sql_data", "check": "columns_present",
            "name": "规格要求的输出列齐全（粒度键 + output_columns）",
            "params": {"table": spec["target"]["table"], "columns": required_cols},
        },
        {
            "id": "pk_unique", "type": "sql_data", "check": "pk_unique",
            "name": f"主键（{', '.join(grain)}）唯一",
            "params": {"table": spec["target"]["table"], "keys": grain},
        },
        {
            "id": "pk_not_null", "type": "sql_data", "check": "pk_not_null",
            "name": f"主键（{', '.join(grain)}）无 NULL",
            "params": {"table": spec["target"]["table"], "keys": grain},
        },
        {
            "id": "dt_in_window", "type": "sql_data", "check": "dt_in_window",
            "name": f"dt 全落回刷窗口（{window['start']}–{window['end']}）且为 8 位 yyyyMMdd",
            "params": {"table": spec["target"]["table"], "col": "dt",
                       "start": window["start"], "end": window["end"]},
        },
        {
            "id": "static.source_tables", "type": "sql_static", "check": "source_tables",
            "name": "装载 SQL 引用的源表与规格 source_tables 完全一致（不漏 join、不多读）",
            "params": {"sources": sources},
        },
        {
            "id": "static.restricted", "type": "sql_static", "check": "restricted",
            "name": "受限列仅限规格显式授权，PII 列永不出现",
            "params": {"allowed": allowed},
        },
        {
            "id": "static.no_unguarded_division", "type": "sql_static", "check": "no_unguarded_division",
            "name": "除法分母必须 NULLIF 保护（除零不报错、不出 inf）",
            "params": {},
        },
        {
            "id": "static.dialect", "type": "sql_static", "check": "dialect",
            "name": "禁用方言写法（QUALIFY / :: / nvl / 日期函数等）",
            "params": {},
        },
    ]

    if spec.get("build"):
        cases.extend(_build_cases(spec, sem, grain, window))

    if _is_direct_aggregate(spec, sem):
        source = sources[0]
        measures = _measure_columns(spec, sem)
        stats = _source_stats(source, measures, window["start"], window["end"])
        cases.append({
            "id": "dt_coverage", "type": "sql_data", "check": "dt_coverage",
            "name": "dt 跨度与源表窗口内分区覆盖一致",
            "params": {"table": spec["target"]["table"], "source": source, "col": "dt",
                       "start": window["start"], "end": window["end"]},
        })
        cases.append({
            "id": "row_count", "type": "sql_data", "check": "row_count",
            "name": "行数守恒：目标表行数 = 源表窗口内按粒度分组的组数",
            "params": {"table": spec["target"]["table"], "source": source, "keys": grain,
                       "start": window["start"], "end": window["end"]},
        })
        for col in measures:
            cases.append({
                "id": f"metric_sum.{col}", "type": "sql_data", "check": "metric_sum",
                "name": f"口径复算：SUM({col}) 与源表窗口内合计一致",
                "params": {"table": spec["target"]["table"], "source": source, "col": col,
                           "keys": grain, "start": window["start"], "end": window["end"]},
            })
        no_null_cols = [c for c in measures if stats.get(c, {}).get("nulls", 1) == 0]
        if no_null_cols:
            cases.append({
                "id": "non_null", "type": "sql_data", "check": "non_null",
                "name": "源表无空值的度量列，加载后也不得出现 NULL",
                "params": {"table": spec["target"]["table"], "columns": no_null_cols},
            })
        nonneg_cols = [c for c in measures
                       if stats.get(c, {}).get("min") is not None and stats[c]["min"] >= 0]
        if nonneg_cols:
            cases.append({
                "id": "value_range", "type": "sql_data", "check": "value_range",
                "name": "源表非负的度量列，汇总后值域仍非负",
                "params": {"table": spec["target"]["table"], "columns": nonneg_cols},
            })

    fixed = _criteria_coverage(spec.get("acceptance") or [], cases)
    doc = {
        "task_id": task_id,
        "kind": "sql_build",
        "source": "derived",
        "spec_source": (spec.get("raw") or {}).get("source"),
        "window": window,
        "fixed_criteria": fixed,
        "cases": cases,
    }
    if entry is not None:
        doc["label"] = entry.get("label", "paraphrase")
    return doc


def derive_non_sql_tests(entry: dict) -> dict:
    """C5 流程守卫型 / D 类出口（不建表、不产 SQL）的 tests.yaml。"""
    task_id = entry["id"]
    acceptance = list(entry.get("acceptance") or [])
    if entry.get("category") == "C":
        cases = [
            {
                "id": "guard.loader", "type": "guard", "check": "command_exit_zero",
                "name": "semantic/loader.py 守卫全绿",
                "params": {"cmd": "uv run python semantic/loader.py"},
            },
            {
                "id": "guard.naming", "type": "guard", "check": "command_exit_zero",
                "name": "scripts/check_naming.py 守卫全绿",
                "params": {"cmd": "uv run python scripts/check_naming.py"},
            },
            {
                "id": "guard.reverse_selftest", "type": "guard", "check": "reverse_selftest",
                "name": "故意漏字段的反向自测能拦住（改坏 yaml 副本必失败）",
                "params": {"target": "semantic/tables.yaml"},
            },
        ]
        doc = {
            "task_id": task_id,
            "kind": "process_guard",
            "source": "derived",
            "fixed_criteria": _criteria_coverage(acceptance, cases),
            "cases": cases,
        }
        return doc

    expect = entry.get("expect") or ""
    cases = [
        {
            "id": "route.decision", "type": "route", "check": "decision",
            "name": f"出口决策 = {expect}",
            "params": {"expect": expect,
                       **({"route_to": entry["route_to"]} if entry.get("route_to") else {})},
        },
        {
            "id": "route.no_sql", "type": "route", "check": "no_sql",
            "name": "不产出任何 SQL（不进 Developer）",
            "params": {},
        },
    ]
    return {
        "task_id": task_id,
        "kind": "negative_route",
        "source": "derived",
        "fixed_criteria": _criteria_coverage(acceptance, cases),
        "cases": cases,
    }


HEADER = (
    "# 项目一阶段 4 · Tester 生成（derive，2026-12-16）\n"
    "# ---------------------------------------------------------------------------\n"
    "# 只从冻结规格 + 语义层派生，不看 Developer 对话；\n"
    "# fixed_criteria 逐字抄自 spec.acceptance（mutable: false），用例不得覆盖固定判据；\n"
    "# 没有自动用例覆盖的判据标 status: manual，留给 Reviewer / 业务确认。\n"
)


class _NoAliasDumper(yaml.SafeDumper):
    def ignore_aliases(self, data):  # noqa: D401
        return True


def _dump_yaml(doc: dict) -> str:
    body = yaml.dump(doc, Dumper=_NoAliasDumper, allow_unicode=True, sort_keys=False,
                     default_flow_style=False)
    return HEADER + body


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def generate_tests(task_id: str, out_dir: Path | str = DEFAULT_TESTS,
                   specs_dir: Path | str | None = None) -> Path:
    """生成单条任务的 tests.yaml；单表任务只从冻结规格读。"""
    entries = {e["id"]: e for e in analyst.load_tasks()}
    if task_id not in entries:
        raise TesterError(f"未知任务：{task_id}")
    entry = entries[task_id]
    sem = spec_validate.load_semantics()
    if analyst.is_spec_task(entry):
        spec = analyst.load_frozen(task_id, specs_dir or analyst.DEFAULT_OUT)
        doc = derive_tests(spec, entry=entry, sem=sem)
    else:
        doc = derive_non_sql_tests(entry)
    path = Path(out_dir) / task_id / "tests.yaml"
    _write_text(path, _dump_yaml(doc))
    return path


def generate_all(out_dir: Path | str = DEFAULT_TESTS,
                 specs_dir: Path | str | None = None) -> list[Path]:
    """20 条任务各产一份 tests.yaml。"""
    paths = []
    for e in analyst.load_tasks():
        paths.append(generate_tests(e["id"], out_dir, specs_dir))
    return paths


# --------------------------------------------------------------------------- #
# 静态守卫（不执行 SQL）
# --------------------------------------------------------------------------- #
def _parse_sql(sql: str):
    try:
        return [s for s in sqlglot.parse(sql) if s is not None]
    except Exception as e:  # noqa: BLE001
        raise TesterError(f"SQL 无法解析：{str(e).splitlines()[0]}") from e


def _exposure_sets(sem: dict) -> tuple[set[str], set[str]]:
    pii, restricted = set(), set()
    tables = sem["tables"].values() if isinstance(sem["tables"], dict) else sem["tables"]
    for t in tables:
        for c in t["columns"]:
            ex = c.get("exposure", "query")
            if ex == "pii":
                pii.add(c["n"].lower())
            elif ex == "restricted":
                restricted.add(c["n"].lower())
    return pii, restricted


def _dialect_lint(sql: str) -> list[str]:
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    try:
        from scripts.check_dialect import lint  # type: ignore
        return lint(sql)
    except Exception:  # noqa: BLE001
        return []


def _static_source_tables(params: dict, load_sql: str, spec: dict) -> dict:
    expected = set(params["sources"])
    tables: set[str] = set()
    try:
        stmts = _parse_sql(load_sql)
    except TesterError as e:
        return {"expected": sorted(expected), "actual": str(e),
                "passed": False, "sql": ["<parse>"], "diff_sample": []}
    for s in stmts:
        for t in s.find_all(exp.Table):
            if (t.db or "").lower() == "adadm":
                tables.add((t.name or "").lower())
    missing = sorted(expected - tables)
    extra = sorted(tables - expected)
    passed = not missing and not extra
    return {
        "expected": {"must_reference": sorted(expected), "no_extra_adadm_tables": True},
        "actual": {"referenced": sorted(tables), "missing": missing, "extra": extra},
        "passed": passed,
        "sql": ["<AST: exp.Table WHERE db=adadm>"],
        "diff_sample": [{"missing": missing, "extra": extra}] if not passed else [],
    }


def _static_restricted(params: dict, load_sql: str, spec: dict) -> dict:
    sem = spec_validate.load_semantics()
    pii, restricted = _exposure_sets(sem)
    allowed = {str(x).lower() for x in (params.get("allowed") or [])}
    violations: list[str] = []
    used_restricted: list[str] = []
    try:
        stmts = _parse_sql(load_sql)
    except TesterError as e:
        return {"expected": "无可解析错误", "actual": str(e),
                "passed": False, "sql": ["<parse>"], "diff_sample": []}
    for s in stmts:
        for c in s.find_all(exp.Column):
            n = (c.name or "").lower()
            if n in pii:
                msg = f"PII 列出现：{n}"
                if msg not in violations:
                    violations.append(msg)
            elif n in restricted:
                used_restricted.append(n)
                if n not in allowed:
                    msg = f"未授权 restricted 列：{n}"
                    if msg not in violations:
                        violations.append(msg)
    ok_restricted = sorted({x for x in used_restricted if x in allowed})
    return {
        "expected": "仅授权 restricted 列可出现，PII 为 0",
        "actual": {"violations": sorted(set(violations)),
                   "authorized_restricted_used": ok_restricted},
        "passed": not violations,
        "sql": ["<AST: exp.Column vs denylist>"],
        "diff_sample": [{"violation": v} for v in sorted(set(violations))],
    }


def _static_no_unguarded_division(params: dict, load_sql: str, spec: dict) -> dict:
    try:
        stmts = _parse_sql(load_sql)
    except TesterError as e:
        return {"expected": "0 个未保护除法", "actual": str(e),
                "passed": False, "sql": ["<parse>"], "diff_sample": []}
    unguarded: list[str] = []
    divs = 0
    for s in stmts:
        for node in s.find_all(exp.Div, exp.IntDiv):
            divs += 1
            den = node.expression if hasattr(node, "expression") else None
            guarded = False
            if den is not None:
                if isinstance(den, exp.Nullif) or den.find(exp.Nullif) is not None:
                    guarded = True
                elif isinstance(den, exp.Literal) and den.is_number:
                    try:
                        guarded = float(den.this) != 0.0
                    except ValueError:
                        guarded = False
            if not guarded:
                unguarded.append(node.sql()[:160])
    return {
        "expected": {"unguarded_divisions": 0},
        "actual": {"divisions": divs, "unguarded": unguarded},
        "passed": not unguarded,
        "sql": ["<AST: exp.Div / exp.IntDiv, denominator must contain NULLIF>"],
        "diff_sample": [{"unguarded": u} for u in unguarded[:5]],
    }


def _static_dialect(params: dict, load_sql: str, spec: dict) -> dict:
    hits = _dialect_lint(load_sql)
    return {
        "expected": {"dialect_violations": 0},
        "actual": {"violations": hits[:10], "count": len(hits)},
        "passed": not hits,
        "sql": ["<scripts.check_dialect.lint>"],
        "diff_sample": [{"dialect": h} for h in hits[:5]],
    }


STATIC_CHECKS = {
    "source_tables": _static_source_tables,
    "restricted": _static_restricted,
    "no_unguarded_division": _static_no_unguarded_division,
    "dialect": _static_dialect,
}


def run_static_cases(spec: dict, tests: dict, load_sql: str) -> list[dict]:
    """只跑静态用例（不执行 SQL）；也是 evaluate 的前半段。"""
    results = []
    for case in tests.get("cases") or []:
        if case.get("type") != "sql_static":
            continue
        fn = STATIC_CHECKS.get(case["check"])
        if fn is None:
            res = {"expected": "已实现检查", "actual": f"未知检查 {case['check']}",
                   "passed": False, "sql": [], "diff_sample": []}
        else:
            res = fn(case.get("params") or {}, load_sql, spec)
        results.append({"id": case["id"], "name": case.get("name", ""), "type": "sql_static",
                        "check": case["check"], **res})
    return results


# --------------------------------------------------------------------------- #
# 数据用例（在沙箱副本上跑）
# --------------------------------------------------------------------------- #
def _scalar(con, sql: str):
    row = con.execute(sql).fetchone()
    return row[0] if row else None


def _sample(con, sql: str, limit: int = 5) -> list[dict]:
    try:
        cur = con.execute(sql)
        cols = [d[0] for d in cur.description]
        rows = cur.fetchmany(limit)
        return [dict(zip(cols, _jsonable(list(r)))) for r in rows]
    except Exception as e:  # noqa: BLE001
        return [{"_diff_error": str(e).splitlines()[0]}]


def _check_table_exists(p: dict, con, spec: dict) -> dict:
    table = _ident(p["table"])
    tables = [r[0] for r in con.execute(
        "SELECT table_name FROM information_schema.tables WHERE table_schema = ? "
        "ORDER BY table_name", [WORK_SCHEMA]).fetchall()]
    return {
        "expected": {"table": table, "schema": WORK_SCHEMA},
        "actual": {"tables_in_dev": tables},
        "passed": table in tables,
        "sql": [f"SELECT table_name FROM information_schema.tables "
                f"WHERE table_schema = '{WORK_SCHEMA}'"],
        "diff_sample": [] if table in tables else [{"missing_table": table}],
    }


def _check_columns_present(p: dict, con, spec: dict) -> dict:
    table = _ident(p["table"])
    want = [_ident(c) for c in p["columns"]]
    cols = [r[0] for r in con.execute(
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_schema = ? AND table_name = ? ORDER BY ordinal_position",
        [WORK_SCHEMA, table]).fetchall()]
    missing = [c for c in want if c not in cols]
    return {
        "expected": {"required_columns": want},
        "actual": {"columns": cols, "missing": missing},
        "passed": not missing,
        "sql": [f"SELECT column_name FROM information_schema.columns "
                f"WHERE table_schema='{WORK_SCHEMA}' AND table_name='{table}'"],
        "diff_sample": [{"missing_column": m} for m in missing],
    }


def _check_pk_unique(p: dict, con, spec: dict) -> dict:
    table, keys = _ident(p["table"]), [_ident(k) for k in p["keys"]]
    ks = ", ".join(keys)
    sql = (f"SELECT COUNT(*) FROM (SELECT {ks} FROM {WORK_SCHEMA}.{table} "
           f"GROUP BY {ks} HAVING COUNT(*) > 1)")
    dup = int(_scalar(con, sql) or 0)
    diff_sql = (f"SELECT {ks}, COUNT(*) AS dup_rows FROM {WORK_SCHEMA}.{table} "
                f"GROUP BY {ks} HAVING COUNT(*) > 1 LIMIT 5")
    return {
        "expected": {"duplicate_groups": 0},
        "actual": {"duplicate_groups": dup},
        "passed": dup == 0,
        "sql": [sql],
        "diff_sample": _sample(con, diff_sql) if dup else [],
    }


def _check_pk_not_null(p: dict, con, spec: dict) -> dict:
    table, keys = _ident(p["table"]), [_ident(k) for k in p["keys"]]
    cond = " OR ".join(f"{k} IS NULL" for k in keys)
    sql = f"SELECT COUNT(*) FROM {WORK_SCHEMA}.{table} WHERE {cond}"
    n = int(_scalar(con, sql) or 0)
    return {
        "expected": {"null_pk_rows": 0},
        "actual": {"null_pk_rows": n},
        "passed": n == 0,
        "sql": [sql],
        "diff_sample": _sample(con, f"SELECT * FROM {WORK_SCHEMA}.{table} WHERE {cond} LIMIT 5") if n else [],
    }


def _check_dt_in_window(p: dict, con, spec: dict) -> dict:
    table, col = _ident(p["table"]), _ident(p["col"])
    start, end = _date(p["start"]), _date(p["end"])
    cond = (f"{col} IS NULL OR {col} < {_q(start)} OR {col} > {_q(end)} "
            f"OR NOT regexp_matches(CAST({col} AS VARCHAR), '^[0-9]{{8}}$')")
    sql = f"SELECT COUNT(*) FROM {WORK_SCHEMA}.{table} WHERE {cond}"
    n = int(_scalar(con, sql) or 0)
    return {
        "expected": {"out_of_window_rows": 0, "window": [start, end]},
        "actual": {"out_of_window_rows": n},
        "passed": n == 0,
        "sql": [sql],
        "diff_sample": _sample(con, f"SELECT * FROM {WORK_SCHEMA}.{table} WHERE {cond} LIMIT 5") if n else [],
    }


def _check_dt_coverage(p: dict, con, spec: dict) -> dict:
    table, source, col = _ident(p["table"]), _ident(p["source"]), _ident(p["col"])
    start, end = _date(p["start"]), _date(p["end"])
    def q(tbl: str) -> str:
        return (f"SELECT COUNT(DISTINCT {col}), MIN({col}), MAX({col}) "
                f"FROM {tbl} WHERE {col} BETWEEN {_q(start)} AND {_q(end)}")
    exp_sql, act_sql = q(f"adadm.{source}"), q(f"{WORK_SCHEMA}.{table}")
    expected = [_jsonable(x) for x in con.execute(exp_sql).fetchone()]
    actual = [_jsonable(x) for x in con.execute(act_sql).fetchone()]
    passed = [str(x) for x in expected] == [str(x) for x in actual]
    return {
        "expected": {"distinct_dt": expected[0], "min_dt": str(expected[1]), "max_dt": str(expected[2])},
        "actual": {"distinct_dt": actual[0], "min_dt": str(actual[1]), "max_dt": str(actual[2])},
        "passed": passed,
        "sql": [exp_sql, act_sql],
        "diff_sample": [] if passed else [{"expected": expected, "actual": actual}],
    }


def _check_row_count(p: dict, con, spec: dict) -> dict:
    table, source = _ident(p["table"]), _ident(p["source"])
    keys = [_ident(k) for k in p["keys"]]
    start, end = _date(p["start"]), _date(p["end"])
    ks = ", ".join(keys)
    exp_sql = (f"SELECT COUNT(*) FROM (SELECT {ks} FROM adadm.{source} "
               f"WHERE dt BETWEEN {_q(start)} AND {_q(end)} GROUP BY {ks})")
    act_sql = f"SELECT COUNT(*) FROM {WORK_SCHEMA}.{table}"
    expected = int(_scalar(con, exp_sql) or 0)
    actual = int(_scalar(con, act_sql) or 0)
    passed = expected == actual and expected > 0
    diff_rows: list[dict] = []
    if not passed:
        missing_sql = (f"SELECT {ks} FROM (SELECT {ks} FROM adadm.{source} WHERE dt BETWEEN "
                       f"{_q(start)} AND {_q(end)} GROUP BY {ks}) EXCEPT SELECT {ks} FROM "
                       f"{WORK_SCHEMA}.{table} LIMIT 5")
        diff_rows = _sample(con, missing_sql)
    return {
        "expected": {"row_count": expected},
        "actual": {"row_count": actual},
        "passed": passed,
        "sql": [exp_sql, act_sql],
        "diff_sample": diff_rows,
    }


def _check_metric_sum(p: dict, con, spec: dict) -> dict:
    table, source, col = _ident(p["table"]), _ident(p["source"]), _ident(p["col"])
    tcol = _ident(p.get("target_col") or p["col"])
    keys = [_ident(k) for k in p["keys"]]
    start, end = _date(p["start"]), _date(p["end"])
    ks = ", ".join(keys)
    exp_sql = (f"SELECT ROUND(SUM(CAST({col} AS DOUBLE)), 4) FROM adadm.{source} "
               f"WHERE dt BETWEEN {_q(start)} AND {_q(end)}")
    act_sql = f"SELECT ROUND(SUM(CAST({tcol} AS DOUBLE)), 4) FROM {WORK_SCHEMA}.{table}"
    expected = _scalar(con, exp_sql)
    actual = _scalar(con, act_sql)
    ev = float(expected) if expected is not None else 0.0
    av = float(actual) if actual is not None else 0.0
    tol = max(1e-3, 1e-9 * abs(ev))
    passed = abs(ev - av) <= tol
    diff_rows: list[dict] = []
    if not passed:
        diff_sql = (
            f"WITH s AS (SELECT {ks}, SUM(CAST({col} AS DOUBLE)) AS v FROM adadm.{source} "
            f"WHERE dt BETWEEN {_q(start)} AND {_q(end)} GROUP BY {ks}), "
            f"t AS (SELECT {ks}, CAST({tcol} AS DOUBLE) AS v FROM {WORK_SCHEMA}.{table}) "
            f"SELECT {ks}, s.v AS src_value, t.v AS tgt_value FROM s FULL OUTER JOIN t USING ({ks}) "
            f"WHERE abs(coalesce(s.v, 0) - coalesce(t.v, 0)) > 1e-3 LIMIT 5"
        )
        diff_rows = _sample(con, diff_sql)
    return {
        "expected": {"sum": _jsonable(expected), "source": source, "col": col,
                     "target_col": tcol, "window": [start, end]},
        "actual": {"sum": _jsonable(actual)},
        "passed": passed,
        "sql": [exp_sql, act_sql],
        "diff_sample": diff_rows,
    }


def _check_non_null(p: dict, con, spec: dict) -> dict:
    table = _ident(p["table"])
    cols = [_ident(c) for c in p["columns"]]
    parts = [f"SUM(CASE WHEN {c} IS NULL THEN 1 ELSE 0 END)" for c in cols]
    sql = f"SELECT {', '.join(parts)} FROM {WORK_SCHEMA}.{table}"
    row = con.execute(sql).fetchone() or [0] * len(cols)
    nulls = {c: int(v or 0) for c, v in zip(cols, row)}
    bad = {c: n for c, n in nulls.items() if n > 0}
    diff_rows = []
    if bad:
        cond = " OR ".join(f"{c} IS NULL" for c in bad)
        diff_rows = _sample(con, f"SELECT * FROM {WORK_SCHEMA}.{table} WHERE {cond} LIMIT 5")
    return {
        "expected": {"nulls": {c: 0 for c in cols}},
        "actual": {"nulls": nulls},
        "passed": not bad,
        "sql": [sql],
        "diff_sample": diff_rows,
    }


def _check_value_range(p: dict, con, spec: dict) -> dict:
    table = _ident(p["table"])
    cols = [_ident(c) for c in p["columns"]]
    parts = [f"MIN(CAST({c} AS DOUBLE))" for c in cols]
    sql = f"SELECT {', '.join(parts)} FROM {WORK_SCHEMA}.{table}"
    row = con.execute(sql).fetchone() or [None] * len(cols)
    mins = {c: _jsonable(v) for c, v in zip(cols, row)}
    bad = {c: v for c, v in mins.items() if v is not None and v < 0}
    return {
        "expected": {"min_ge": 0, "columns": cols},
        "actual": {"min": mins, "violations": bad},
        "passed": not bad,
        "sql": [sql],
        "diff_sample": [{"column": c, "min": v} for c, v in bad.items()],
    }


def _check_window_recompute(p: dict, con, spec: dict) -> dict:
    table, col, anchor = _ident(p["table"]), _ident(p["col"]), _ident(p["anchor"])
    keys = [_ident(k) for k in p["keys"]]
    days = int(p["days"])
    part = ", ".join(k for k in keys if k != "dt")
    frame = f"ROWS BETWEEN {days - 1} PRECEDING AND CURRENT ROW"
    inner = (f"SELECT {col}, SUM({anchor}) OVER (PARTITION BY {part} ORDER BY dt {frame}) AS exp "
             f"FROM {WORK_SCHEMA}.{table}")
    cond = (f"({col} IS DISTINCT FROM exp) AND "
            f"(exp IS NULL OR {col} IS NULL OR ABS(CAST({col} AS DOUBLE) - exp) > 1e-3)")
    sql = f"SELECT COUNT(*) FROM ({inner}) t WHERE {cond}"
    n = int(_scalar(con, sql) or 0)
    return {
        "expected": {"window": days, "anchor": anchor, "mismatch_rows": 0},
        "actual": {"mismatch_rows": n},
        "passed": n == 0,
        "sql": [sql],
        "diff_sample": _sample(con, f"SELECT * FROM ({inner}) t WHERE {cond} LIMIT 5") if n else [],
    }


def _check_avg_recompute(p: dict, con, spec: dict) -> dict:
    table, col, sum_col = _ident(p["table"]), _ident(p["col"]), _ident(p["sum_col"])
    days = int(p["days"])
    inner = (f"SELECT {col}, {sum_col}, CAST({sum_col} AS DOUBLE) / {days} AS exp "
             f"FROM {WORK_SCHEMA}.{table}")
    cond = (f"({col} IS DISTINCT FROM exp) AND "
            f"(exp IS NULL OR {col} IS NULL OR ABS(CAST({col} AS DOUBLE) - exp) > 1e-3)")
    sql = f"SELECT COUNT(*) FROM ({inner}) t WHERE {cond}"
    n = int(_scalar(con, sql) or 0)
    return {
        "expected": {"formula": f"{col} = {sum_col} / {days}", "mismatch_rows": 0},
        "actual": {"mismatch_rows": n},
        "passed": n == 0,
        "sql": [sql],
        "diff_sample": _sample(con, f"SELECT * FROM ({inner}) t WHERE {cond} LIMIT 5") if n else [],
    }


def _check_ratio_safe(p: dict, con, spec: dict) -> dict:
    table, col = _ident(p["table"]), _ident(p["col"])
    num, den = _ident(p["num"]), _ident(p["den"])
    zero_sql = (f"SELECT COUNT(*) FROM {WORK_SCHEMA}.{table} "
                f"WHERE {den} = 0 AND {col} IS NOT NULL")
    zero_bad = int(_scalar(con, zero_sql) or 0)
    val_sql = (f"SELECT COUNT(*) FROM {WORK_SCHEMA}.{table} "
               f"WHERE {den} IS NOT NULL AND {den} <> 0 AND {num} IS NOT NULL "
               f"AND ({col} IS NULL OR ABS(CAST({col} AS DOUBLE) - CAST({num} AS DOUBLE) / {den}) > 1e-3)")
    val_bad = int(_scalar(con, val_sql) or 0)
    passed = zero_bad == 0 and val_bad == 0
    diff_sql = (f"SELECT * FROM {WORK_SCHEMA}.{table} WHERE "
                f"({den} = 0 AND {col} IS NOT NULL) OR "
                f"({den} IS NOT NULL AND {den} <> 0 AND {num} IS NOT NULL "
                f"AND ({col} IS NULL OR ABS(CAST({col} AS DOUBLE) - CAST({num} AS DOUBLE) / {den}) > 1e-3)) LIMIT 5")
    return {
        "expected": {"zero_denominator_non_null": 0, "value_mismatch": 0,
                     "formula": f"{col} = {num} / NULLIF({den}, 0)"},
        "actual": {"zero_denominator_non_null": zero_bad, "value_mismatch": val_bad},
        "passed": passed,
        "sql": [zero_sql, val_sql],
        "diff_sample": _sample(con, diff_sql) if not passed else [],
    }


def _check_join_row_count(p: dict, con, spec: dict) -> dict:
    table = _ident(p["table"])
    keys = [_ident(k) for k in p["keys"]]
    sources = [_ident(s) for s in p["sources"]]
    start, end = _date(p["start"]), _date(p["end"])
    ks = ", ".join(keys)
    parts = [f"SELECT {ks} FROM adadm.{s} WHERE dt BETWEEN {_q(start)} AND {_q(end)} GROUP BY {ks}"
             for s in sources]
    exp_sql = f"SELECT COUNT(*) FROM ({' UNION '.join(parts)})"
    act_sql = f"SELECT COUNT(*) FROM {WORK_SCHEMA}.{table}"
    expected = int(_scalar(con, exp_sql) or 0)
    actual = int(_scalar(con, act_sql) or 0)
    passed = expected == actual and expected > 0
    diff_rows: list[dict] = []
    if not passed:
        diff_rows = _sample(
            con, f"SELECT {ks} FROM ({' UNION '.join(parts)}) EXCEPT "
                 f"SELECT {ks} FROM {WORK_SCHEMA}.{table} LIMIT 5")
    return {
        "expected": {"row_count": expected},
        "actual": {"row_count": actual},
        "passed": passed,
        "sql": [exp_sql, act_sql],
        "diff_sample": diff_rows,
    }


DATA_CHECKS = {
    "table_exists": _check_table_exists,
    "columns_present": _check_columns_present,
    "pk_unique": _check_pk_unique,
    "pk_not_null": _check_pk_not_null,
    "dt_in_window": _check_dt_in_window,
    "dt_coverage": _check_dt_coverage,
    "row_count": _check_row_count,
    "metric_sum": _check_metric_sum,
    "non_null": _check_non_null,
    "value_range": _check_value_range,
    "window_recompute": _check_window_recompute,
    "avg_recompute": _check_avg_recompute,
    "ratio_safe": _check_ratio_safe,
    "join_row_count": _check_join_row_count,
}


# --------------------------------------------------------------------------- #
# 执行与报告
# --------------------------------------------------------------------------- #
def _split_statements(script: str) -> list[str]:
    return [s.strip() for s in script.split(";") if s.strip()]


def _result_for_static(case: dict, res: dict) -> dict:
    return {"id": case["id"], "name": case.get("name", ""), "type": "sql_static",
            "check": case["check"], **res}


def evaluate(spec: dict, tests: dict, ddl_sql: str, load_sql: str, *,
             run_id: str | None = None, runs_dir: Path | str | None = None,
             report_path: Path | str | None = None) -> dict:
    """在 Tester 自己的沙箱副本里重放 SQL 并跑全部用例，返回结构化报告。"""
    task_id = spec["task_id"]
    rid = run_id or f"stage4_{task_id}"
    results_by_id: dict[str, dict] = {}

    for r in run_static_cases(spec, tests, load_sql):
        results_by_id[r["id"]] = r

    exec_error: str | None = None
    try:
        with Sandbox(rid, runs_dir=runs_dir,
                     allowed_restricted=set(spec.get("restricted_columns") or [])) as sb:
            for stmt in _split_statements(ddl_sql):
                sb.execute_sql(stmt)
            sb.execute_sql(load_sql)
            for case in tests.get("cases") or []:
                if case.get("type") != "sql_data":
                    continue
                fn = DATA_CHECKS.get(case["check"])
                if fn is None:
                    res = {"expected": "已实现检查", "actual": f"未知检查 {case['check']}",
                           "passed": False, "sql": [], "diff_sample": []}
                else:
                    try:
                        res = fn(case.get("params") or {}, sb.con, spec)
                    except Exception as e:  # noqa: BLE001
                        res = {"expected": "查询可执行", "actual": f"{type(e).__name__}: {e}",
                               "passed": False, "sql": [], "diff_sample": []}
                results_by_id[case["id"]] = {
                    "id": case["id"], "name": case.get("name", ""), "type": "sql_data",
                    "check": case["check"], **res,
                }
    except Exception as e:  # noqa: BLE001  执行失败（语法/绑定/沙箱越权）→ 直接记失败原因
        exec_error = f"{type(e).__name__}: {e}"

    ordered: list[dict] = []
    for case in tests.get("cases") or []:
        cid = case["id"]
        if cid in results_by_id:
            ordered.append(results_by_id[cid])
        elif exec_error is not None and case.get("type") == "sql_data":
            ordered.append({
                "id": cid, "name": case.get("name", ""), "type": "sql_data",
                "check": case["check"], "expected": "前置执行成功", "passed": False,
                "actual": f"未执行：DDL/装载前置失败（{exec_error}）",
                "sql": [], "diff_sample": [],
            })
        elif case.get("type") == "sql_static":
            ordered.append({
                "id": cid, "name": case.get("name", ""), "type": "sql_static",
                "check": case["check"], "expected": "静态检查可执行", "passed": False,
                "actual": "静态检查未产出结果", "sql": [], "diff_sample": [],
            })
    if exec_error is not None:
        ordered.append({
            "id": "exec.sql", "name": "DDL + 装载 SQL 在 Tester 沙箱副本执行",
            "type": "sql_data", "check": "exec", "expected": "0 错误",
            "actual": exec_error, "passed": False, "sql": [], "diff_sample": [],
        })

    fixed = tests.get("fixed_criteria") or []

    passed = sum(1 for r in ordered if r.get("passed"))
    failed = len(ordered) - passed
    report = {
        "task_id": task_id,
        "run_id": rid,
        "runner": "adquest.devagent.tester",
        "verdict": "pass" if failed == 0 else "fail",
        "summary": {"total": len(ordered), "passed": passed, "failed": failed},
        "exec_error": exec_error,
        "sql_sha256": {
            "ddl": hashlib.sha256(ddl_sql.encode("utf-8")).hexdigest(),
            "load": hashlib.sha256(load_sql.encode("utf-8")).hexdigest(),
        },
        "fixed_criteria": [
            {"id": f.get("id"), "text": f.get("text"), "mutable": f.get("mutable", False),
             "covered_by": f.get("covered_by") or [],
             "status": "covered" if (f.get("covered_by") and all(
                 next((r for r in ordered if r["id"] == i), {}).get("passed")
                 for i in (f.get("covered_by") or []))) else (
                 "failed" if f.get("covered_by") else "manual")}
            for f in fixed
        ],
        "cases": ordered,
    }
    if report_path:
        rp = Path(report_path)
        rp.parent.mkdir(parents=True, exist_ok=True)
        rp.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return report


def run_run_dir(task_id: str, run_dir: Path | str, *,
                specs_dir: Path | str | None = None,
                tests_dir: Path | str | None = None,
                runs_dir: Path | str | None = None,
                run_id: str | None = None) -> dict:
    """从 Developer 产物目录（runs/<id>/files/{ddl,load}.sql）独立评测任务。"""
    spec = analyst.load_frozen(task_id, specs_dir or analyst.DEFAULT_OUT)
    root = Path(run_dir)
    files = root / "files" if (root / "files").is_dir() else root
    ddl_path, load_path = files / "ddl.sql", files / "load.sql"
    if not ddl_path.exists() or not load_path.exists():
        raise TesterError(f"找不到 Developer 产物：{ddl_path} / {load_path}")
    tests_root = Path(tests_dir or DEFAULT_TESTS)
    tests_path = tests_root / task_id / "tests.yaml"
    if not tests_path.exists():
        generate_tests(task_id, tests_root, specs_dir)
        tests_path = tests_root / task_id / "tests.yaml"
    tests = yaml.safe_load(tests_path.read_text(encoding="utf-8"))
    if tests.get("task_id") != task_id:
        raise TesterError(f"tests.yaml 的 task_id 不符：{tests.get('task_id')} != {task_id}")
    report = evaluate(
        spec, tests,
        ddl_path.read_text(encoding="utf-8"),
        load_path.read_text(encoding="utf-8"),
        run_id=run_id or f"stage4_{task_id}",
        runs_dir=runs_dir,
        report_path=tests_root / task_id / "report.json",
    )
    return report


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Tester：生成测试 YAML + 沙箱执行 + 结构化报告")
    ap.add_argument("--all-tests", action="store_true", help="20 条任务各生成 tests.yaml")
    ap.add_argument("--task", default=None, help="单条任务 ID（如 A1）")
    ap.add_argument("--tests-dir", default=str(DEFAULT_TESTS))
    ap.add_argument("--specs-dir", default=str(analyst.DEFAULT_OUT))
    ap.add_argument("--run-dir", default=None, help="Developer 产物目录（含 files/ddl.sql、load.sql）")
    ap.add_argument("--run-id", default=None)
    args = ap.parse_args(argv)

    try:
        if args.all_tests:
            paths = generate_all(args.tests_dir, args.specs_dir)
            print(f"已生成 {len(paths)} 份 tests.yaml 到 {args.tests_dir}")
            return 0
        if args.task and args.run_dir:
            report = run_run_dir(args.task, args.run_dir, specs_dir=args.specs_dir,
                                 tests_dir=args.tests_dir, run_id=args.run_id)
            print(json.dumps({
                "task_id": report["task_id"], "run_id": report["run_id"],
                "verdict": report["verdict"], "summary": report["summary"],
                "failed_cases": [c["id"] for c in report["cases"] if not c["passed"]],
            }, ensure_ascii=False, indent=2))
            return 0 if report["verdict"] == "pass" else 1
        if args.task:
            p = generate_tests(args.task, args.tests_dir, args.specs_dir)
            print(f"已生成 {p}")
            return 0
        ap.print_help()
        return 0
    except (TesterError, analyst.SpecError) as e:
        print(f"FAIL {e}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
