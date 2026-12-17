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


def _resolve_window(refresh_range: dict, span: tuple[str, str],
                    partitions: list[str] | None = None) -> dict:
    """回刷范围 → (start, end)。

    2026-12-17：改为委托 ``developer.resolve_window``，本函数只做**异常类型转换**（DeveloperError →
    TesterError）。原因：两份独立实现一旦对「最近 N 天」取法不一致，Tester 就会拿另一个窗口去
    验收 Developer 的产物，判「行数不对」时根本分不清是谁错——口径只能有一份。
    """
    from . import developer
    try:
        return developer.resolve_window(refresh_range, span, partitions=partitions)
    except developer.DeveloperError as exc:
        raise TesterError(str(exc)) from None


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


def _partitions(sources: list[str], sem: dict) -> list[str]:
    """源表真实 dt 分区清单（只读连接），供 last_n 取「末 N 个真实分区」。"""
    from . import developer

    def _fetch(sql: str):
        con = duckdb.connect(str(BASE_DB), read_only=True)
        try:
            return con.execute(sql).fetchall()
        finally:
            con.close()

    return developer.recent_partitions(_fetch, [
        s for s in sources
        if any(c["n"] == "dt" for c in (sem["tables"].get(s) or {}).get("columns", []))
    ])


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
            add(lambda c: c == "static.no_unguarded_division"
                or c.startswith(("ratio_safe.", "source_ratio.")))
        if "主键" in text or "唯一" in text:
            add(lambda c: c in ("pk_unique", "pk_not_null"))
        if "建表" in text:
            add(lambda c: c == "table_exists")
        if "保留" in text:
            add(lambda c: c == "columns_present")
        if "落列" in text:
            add(lambda c: c == "columns_present"
                or c.startswith(("source_recompute.", "source_ratio.", "metric_sum.")))
        if any(k in text for k in ("对账", "复算", "一致", "对齐", "逐字")):
            add(lambda c: (c.startswith(("metric_sum.", "window_recompute.", "avg_recompute.",
                                         "ratio_safe.", "source_recompute.", "source_ratio.",
                                         "reconcile_source."))
                           or c in ("row_count", "join_row_count", "dt_coverage",
                                    "columns_present")))
        if "日均" in text or "÷" in text:
            add(lambda c: c.startswith(("avg_recompute.", "ratio_safe.", "source_ratio.")))
        if any(k in text for k in ("跨度", "8 位", "yyyyMMdd", "窗口起止")):
            add(lambda c: c in ("dt_coverage", "dt_in_window", "join_row_count"))
        if "分区" in text:
            add(lambda c: c in ("dt_coverage", "dt_in_window", "row_count"))
        if "NULL" in text and not divish:
            add(lambda c: c in ("pk_not_null", "non_null"))
        if any(k in text for k in ("行数", "join", "不放大")):
            add(lambda c: c in ("row_count", "join_row_count", "join_fanout",
                                "static.source_tables"))
        if "覆盖" in text:
            add(lambda c: c in ("columns_present", "pk_not_null", "dt_coverage"))
        if "差异" in text:
            add(lambda c: c.startswith("diff_source."))
        if "去重" in text:
            add(lambda c: c.startswith("source_recompute."))
        if any(k in text for k in ("窗口齐全", "口径引用", "合并", "来源链路", "链路",
                                    "汇聚", "相加", "各判一份", "不混算")):
            add(lambda c: c.startswith("source_recompute."))
        if "齐全" in text:
            add(lambda c: c.startswith("value_coverage."))
        if any(k in text for k in ("枚举", "各判一份", "不混算")):
            add(lambda c: c == "static.filter_literals")
        if any(k in text for k in ("取自", "维表")):
            add(lambda c: c.startswith("dim_lookup."))
        if any(k in text for k in ("metrics.yaml", "tables.yaml", "语义层", "同步")):
            add(lambda c: c.startswith("semantic.metric_sync"))
        if "loader" in text:
            add(lambda c: c.startswith("semantic.loader_shape"))
        out.append({
            "id": f"F{i + 1}",
            "text": text,
            "mutable": False,
            "covered_by": hit,
            "status": "covered" if hit else "manual",
        })
    return out


def _build_cases(spec: dict, sem: dict, grain: list[str], window: dict) -> list[dict]:
    """build 计划的数据用例：全部从冻结 build 计划推，不猜。

    覆盖形态：单源/多源 UNION ALL / 星型 join / 维表带列 join（含多跳维表链路） /
    day 列 filter 条件聚合、max 与 count_distinct / 加法派生 / 滚动窗口 / 比率 /
    枚举齐全 / 对账报告。
    """
    b = spec["build"]
    table = spec["target"]["table"]
    outs = [oc["name"] for oc in (spec.get("output_columns") or [])]
    out_set = set(outs)
    alias_table = {s["alias"]: s["table"] for s in b.get("sources") or []}
    day = list(b.get("day_columns") or [])
    wins = list(b.get("window_columns") or [])
    ratios = list(b.get("ratio_columns") or [])
    joins = list(b.get("joins") or [])
    adds = list(b.get("add_columns") or [])
    recs = list(b.get("reconcile_columns") or [])
    sources = list(alias_table.values())
    cases: list[dict] = []
    st, en = window["start"], window["end"]

    base_alias = None
    dim_joins: list[dict] = []
    if joins:
        base_alias = joins[0]["left"]
        for j in joins:
            if j.get("columns") is not None:
                dim_joins.append({"table": alias_table[j["right"]],
                                  "keys": list(j["keys"]),
                                  "columns": list(j["columns"])})

    def _with_dims(params: dict, dims: list[dict]) -> dict:
        if dims:
            params = {**params, "dims": dims}
        return params

    if joins:
        src_keys = {base_alias: list(grain)}
        for j in joins:
            src_keys[j["right"]] = list(j["keys"])
    else:
        src_keys = {a: list(grain) for a in alias_table}

    day_by_name = {d["name"]: d for d in day}
    win_by_name = {w["name"]: w for w in wins}

    def _source_info(d: dict) -> dict:
        return {
            "source": alias_table[d["alias"]],
            "col": d["col"],
            "agg": d.get("agg", "sum"),
            "filter": dict(d.get("filter") or {}),
        }

    def _dims_for_alias(alias: str) -> list[dict]:
        return dim_joins if (joins and alias == base_alias) else []

    def _operand_desc(name: str) -> dict | None:
        if name in day_by_name:
            d = day_by_name[name]
            return {**_source_info(d), "keys": src_keys[d["alias"]], "window_days": 0}
        if name in win_by_name:
            w = win_by_name[name]
            if w.get("avg"):
                return None
            base = _operand_desc(w["base"])
            if base is None:
                return None
            out = dict(base)
            out["window_days"] = int(w["days"])
            return out
        return None

    # 行数守恒：星型/维表 join 看基线表（按粒度键分组，维表只补列不放大）；多源 UNION ALL 数并集
    if joins:
        params = {"table": table, "source": alias_table[base_alias], "keys": grain,
                  "start": st, "end": en}
        cases.append({
            "id": "row_count", "type": "sql_data", "check": "row_count",
            "name": "行数守恒（星型/维表 join）：目标表行数 = 基线表窗口内按粒度键分组数",
            "params": _with_dims(params, dim_joins),
        })
        if dim_joins:
            cases.append({
                "id": "join_fanout", "type": "sql_data", "check": "join_fanout",
                "name": "维表 join 不放大行数：基线 ⋈ 维表后行数 = 基线行数",
                "params": {"source": alias_table[base_alias], "dims": dim_joins,
                           "start": st, "end": en},
            })
    elif len(sources) == 1:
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

    # 维表带列 join 且带入列落输出 → 目标列取值必须与维表一致（取自维表，不编值）
    if joins:
        for j in joins:
            cols = j.get("columns")
            if not cols:
                continue
            if not set(j["keys"]) <= set(grain):
                continue
            for c in cols:
                if c not in out_set:
                    continue
                cases.append({
                    "id": f"dim_lookup.{c}", "type": "sql_data", "check": "dim_lookup",
                    "name": f"维表取值：{c} 取自 {alias_table[j['right']]}（按 {', '.join(j['keys'])}）",
                    "params": {"table": table, "keys": list(j["keys"]), "col": c,
                               "dim": alias_table[j["right"]], "dim_col": c},
                })

    # 暴露的日列：带 filter/agg 或 join 的列逐键回源复算；普通 SUM 列走 metric_sum
    for d in day:
        if d["name"] not in out_set:
            continue
        src = alias_table[d["alias"]]
        if joins or d.get("filter") or d.get("agg", "sum") != "sum":
            params = {"table": table, "target_col": d["name"], "source": src,
                      "col": d["col"], "agg": d.get("agg", "sum"),
                      "filter": dict(d.get("filter") or {}),
                      "keys": src_keys[d["alias"]], "start": st, "end": en}
            cases.append({
                "id": f"source_recompute.{d['name']}", "type": "sql_data",
                "check": "source_recompute",
                "name": f"口径复算：{d['name']} = {src}.{d['col']} 条件/去重聚合（逐键对账）",
                "params": _with_dims(params, _dims_for_alias(d["alias"])),
            })
        else:
            cases.append({
                "id": f"metric_sum.{d['name']}", "type": "sql_data", "check": "metric_sum",
                "name": f"口径复算：{d['name']} 与源表 {src}.{d['col']} 窗口内合计一致",
                "params": {"table": table, "source": src, "col": d["col"],
                           "target_col": d["name"], "keys": grain, "start": st, "end": en},
            })

    # 加法派生列（IAA + IAP）：每项分别过滤聚合后逐键相加，回源复算
    for a in adds:
        name = a.get("name")
        if name not in out_set:
            continue
        terms = []
        for t in a.get("terms") or []:
            d = day_by_name.get(t)
            if d is None:
                terms = []
                break
            terms.append(_source_info(d))
        if not terms:
            continue
        cases.append({
            "id": f"source_recompute.{name}", "type": "sql_data", "check": "source_recompute",
            "name": f"加法口径复算：{name} = {' + '.join(a['terms'])}（分侧过滤后逐键对账）",
            "params": {"table": table, "target_col": name, "keys": grain,
                       "terms": terms, "start": st, "end": en},
        })

    # 滚动窗口：以同 base 的 1d 列（= 单日值）为锚，在目标表内自复算；无锚点时回源复算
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
        else:
            desc = _operand_desc(base)
            if desc is None:
                raise TesterError(f"窗口列 {name} 的 base {base} 无法回源定位")
            bd = day_by_name[base]
            params = {"table": table, "target_col": name, "source": desc["source"],
                      "col": desc["col"], "agg": desc["agg"], "filter": desc["filter"],
                      "keys": desc["keys"], "window_days": days, "start": st, "end": en}
            cases.append({
                "id": f"source_recompute.{name}", "type": "sql_data",
                "check": "source_recompute",
                "name": f"窗口复算：{name} = {desc['source']}.{desc['col']} 近 {days} 天滚动合计（回源逐键）",
                "params": _with_dims(params, _dims_for_alias(bd["alias"])),
            })

    # 比率列：分母为 0 必须 NULL，非 0 必须等于 num/den（容差 1e-3，列按 4 位小数落表）
    for r in ratios:
        if r["name"] not in out_set:
            continue
        if r["num"] in out_set and r["den"] in out_set:
            cases.append({
                "id": f"ratio_safe.{r['name']}", "type": "sql_data", "check": "ratio_safe",
                "name": f"比率口径：{r['name']} = {r['num']} ÷ {r['den']}，分母为 0 返回 NULL 不报错",
                "params": {"table": table, "col": r["name"], "num": r["num"], "den": r["den"]},
            })
            continue
        dn, dd = _operand_desc(r["num"]), _operand_desc(r["den"])
        if dn is None or dd is None:
            raise TesterError(f"比率列 {r['name']} 的操作数无法回源定位：{r['num']}/{r['den']}")
        if dn["keys"] != dd["keys"]:
            raise TesterError(f"比率列 {r['name']} 的分子/分母聚合键不一致：{dn['keys']} vs {dd['keys']}")
        strip = lambda o: {k: o[k] for k in ("source", "col", "agg", "filter", "window_days")}
        cases.append({
            "id": f"source_ratio.{r['name']}", "type": "sql_data", "check": "source_ratio",
            "name": f"比率口径（回源）：{r['name']} = {r['num']} ÷ {r['den']}，分母 0 返回 NULL",
            "params": {"table": table, "col": r["name"], "keys": dn["keys"],
                       "num": strip(dn), "den": strip(dd), "start": st, "end": en},
        })

    # 枚举齐全（如 A4 的 7 个归因窗口）：目标列取值集合 = 源表窗口内取值集合
    acc_text = " ".join(str(x) for x in (spec.get("acceptance") or []))
    if "齐全" in acc_text:
        for k in grain:
            if k == "dt":
                continue
            for alias, tab in alias_table.items():
                tabdef = sem["tables"].get(tab)
                if not tabdef:
                    continue
                cm = next((c for c in tabdef["columns"] if c["n"] == k), None)
                if not cm or not cm.get("enum"):
                    continue
                if any(str(v) in acc_text for v in cm["enum"]):
                    cases.append({
                        "id": f"value_coverage.{k}", "type": "sql_data", "check": "value_coverage",
                        "name": f"枚举齐全：{k} 取值集合与 {tab} 一致",
                        "params": {"table": table, "col": k, "source": tab,
                                   "start": st, "end": en},
                    })
                    break

    # 显式对账声明（与参考表比较；report=差异只报告不拦 / zero=必须 0 差异）
    for r in recs:
        if r.get("name") not in out_set:
            continue
        cases.append({
            "id": f"reconcile_source.{r['name']}", "type": "sql_data", "check": "reconcile_source",
            "name": f"对账：{r['name']} 对 {r['table']}.{r['col']}（mode={r.get('mode', 'report')}）",
            "params": {"table": table, "col": r["name"], "source": r["table"],
                       "source_col": r["col"], "keys": list(r["keys"]),
                       "mode": r.get("mode", "report"), "start": st, "end": en},
        })
    return cases


def derive_tests(spec: dict, entry: dict | None = None, sem: dict | None = None) -> dict:
    """从冻结 spec + 语义层派生一份 tests.yaml 文档（不调模型、不联网）。"""
    sem = sem or spec_validate.load_semantics()
    task_id = spec["task_id"]
    grain = _grain_keys(spec)
    sources = list(spec.get("source_tables") or [])
    span = _source_span(sources, sem)
    window = _resolve_window(spec["refresh_range"], span, partitions=_partitions(sources, sem))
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
        flt_pairs: list[tuple[str, str]] = []
        for d in spec["build"].get("day_columns") or []:
            for k, v in (d.get("filter") or {}).items():
                pair = (str(k), str(v))
                if pair not in flt_pairs:
                    flt_pairs.append(pair)
        if flt_pairs:
            cases.append({
                "id": "static.filter_literals", "type": "sql_static", "check": "filter_literals",
                "name": "过滤条件字面量逐个出现在装载 SQL（枚举各判一份，不混算）",
                "params": {"filters": [{"col": k, "value": v} for k, v in flt_pairs]},
            })

    # 改口径任务的「新旧值差异行数可列」：与目标表现存旧列对账（仅 output 里可定位旧列时加）
    acc_texts = [str(x) for x in (spec.get("acceptance") or [])]
    acc_join = " ".join(acc_texts)
    if spec.get("build") and any("跨度" in a for a in acc_texts):
        src = next((t for t in sources if t in acc_join), sources[0])
        cases.append({
            "id": "dt_coverage", "type": "sql_data", "check": "dt_coverage",
            "name": f"dt 跨度与 {src} 一致（窗口内分区覆盖齐全）",
            "params": {"table": spec["target"]["table"], "source": src, "col": "dt",
                       "start": window["start"], "end": window["end"]},
        })
    if spec.get("build") and any("差异" in a for a in acc_texts):
        b = spec["build"]
        alias_table = {s["alias"]: s["table"] for s in b.get("sources") or []}
        joins = list(b.get("joins") or [])
        base_table = (alias_table[joins[0]["left"]] if joins
                      else (sources[0] if len(sources) == 1 else None))
        if base_table and base_table in sem["tables"]:
            base_cols = {c["n"] for c in sem["tables"][base_table]["columns"]}
            for oc in spec.get("output_columns") or []:
                cn = oc["name"]
                if cn in grain:
                    continue
                old = cn if cn in base_cols else (
                    f"{cn}_1d" if f"{cn}_1d" in base_cols else None)
                if old is None:
                    continue
                mode = "zero" if cn.startswith("roi_") else "report"
                cases.append({
                    "id": f"diff_source.{cn}", "type": "sql_data", "check": "diff_source",
                    "name": f"新旧值差异行数可列：{cn} 对 {base_table}.{old}（旧值）",
                    "params": {"table": spec["target"]["table"], "col": cn,
                               "source": base_table, "old_col": old, "keys": grain,
                               "start": window["start"], "end": window["end"], "mode": mode},
                })

    # 语义层同步 / loader 形状（C3 这类「指标落语义层 + 落列」的判据挂真实静态检查）
    if any(("metrics.yaml" in a or "tables.yaml" in a or "loader" in a) for a in acc_texts):
        metric_hits = [name for name in sem["metrics"]
                       if re.search(r"(?<![A-Za-z0-9_])" + re.escape(name) + r"(?![A-Za-z0-9_])",
                                    acc_join)]
        skip_words = {"sum", "case", "when", "then", "else", "end", "where", "null",
                      "and", "or", "as", "double", "cast"}
        for name in metric_hits:
            m = sem["metrics"][name]
            expr = str(m.get("expr") or "")
            fields = sorted(set(re.findall(r"[a-z][a-z0-9_]+", expr)) - skip_words)
            cols = sorted(set(fields) | {name})
            cases.append({
                "id": f"semantic.metric_sync.{name}", "type": "sql_static",
                "check": "semantic_metric_sync",
                "name": f"语义层同步：metrics.yaml 收录 {name}（expr={expr}）且 tables.yaml 落列齐全",
                "params": {"metric": name, "table": m.get("table") or spec["target"]["table"],
                           "columns": cols, "expr": expr},
            })
        if any("loader" in a for a in acc_texts):
            cases.append({
                "id": "semantic.loader_shape", "type": "sql_static",
                "check": "semantic_loader_shape",
                "name": "loader 形状一致：目标表在 tables.yaml 与物理库 adadm 的列/类型逐一对上",
                "params": {"table": spec["target"]["table"], "metrics": metric_hits},
            })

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
                   specs_dir: Path | str | None = None,
                   entry: dict | None = None) -> Path:
    """生成单条任务的 tests.yaml；单表任务只从冻结规格读。

    ``entry``：新需求（task_id 为 N<yymmdd>_<hex>，不在 tasks.yaml 里）由调用方传入最小条目
    （id / category / raw / target_table / target_grain / source_tables / refresh_range / acceptance），
    其余校验与用例派生仍只读冻结 spec + 语义层。
    """
    entries = {e["id"]: e for e in analyst.load_tasks()}
    entry = entries.get(task_id) or entry
    if entry is None:
        raise TesterError(f"未知任务：{task_id}")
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


def _norm_sem_type(t: str) -> str:
    t = str(t or "").strip().lower()
    t = re.sub(r"\bvarchar\b", "string", t)
    t = re.sub(r"\bbigint\b", "bigint", t)
    t = re.sub(r"\binteger\b|\bint\b", "int", t)
    t = re.sub(r"\bdecimal\b", "decimal", t)
    return re.sub(r"\s+", "", t)


def _semantic_yamls() -> tuple[dict, dict]:
    metrics = yaml.safe_load((ROOT / "semantic" / "metrics.yaml").read_text(encoding="utf-8"))
    tables = yaml.safe_load((ROOT / "semantic" / "tables.yaml").read_text(encoding="utf-8"))
    return ({m["name"]: m for m in metrics.get("metrics", [])},
            {t["name"]: t for t in tables.get("tables", [])})


def _static_semantic_metric_sync(p: dict, load_sql: str, spec: dict) -> dict:
    metrics, tables = _semantic_yamls()
    errs: list[str] = []
    metric = p.get("metric")
    m = metrics.get(metric)
    if not m:
        errs.append(f"metrics.yaml 未收录指标 {metric!r}")
    else:
        if p.get("expr") and " ".join(str(m.get("expr", "")).split()) != " ".join(str(p["expr"]).split()):
            errs.append(f"metrics.yaml[{metric}].expr={m.get('expr')!r} 与期望 {p.get('expr')!r} 不一致")
        if p.get("table") and m.get("table") != p["table"]:
            errs.append(f"metrics.yaml[{metric}].table={m.get('table')!r} 与目标表 {p['table']!r} 不一致")
    tab = tables.get(p.get("table"))
    cols = {c["n"] for c in (tab or {}).get("columns", [])}
    missing = [c for c in (p.get("columns") or []) if c not in cols]
    if missing:
        errs.append(f"tables.yaml[{p.get('table')}] 缺列：{missing}")
    spec_cols = {oc.get("name") for oc in (spec.get("output_columns") or [])}
    if metric not in spec_cols:
        errs.append(f"spec.output_columns 未落列 {metric!r}")
    return {
        "expected": {"metric": metric, "table": p.get("table"), "columns": p.get("columns")},
        "actual": {"metric_expr": (m or {}).get("expr"), "missing_columns": missing,
                   "errors": errs},
        "passed": not errs,
        "sql": ["<semantic/metrics.yaml + semantic/tables.yaml + spec.output_columns>"],
        "diff_sample": [{"error": e} for e in errs],
    }


def _static_semantic_loader_shape(p: dict, load_sql: str, spec: dict) -> dict:
    metrics, tables = _semantic_yamls()
    table = p.get("table")
    tab = tables.get(table)
    errs: list[str] = []
    yaml_cols: list[tuple[str, str]] = []
    db_cols: list[tuple[str, str]] = []
    if tab is None:
        errs.append(f"tables.yaml 无目标表 {table!r}")
    else:
        yaml_cols = [(c["n"], _norm_sem_type(c.get("type", ""))) for c in tab.get("columns", [])]
        con = duckdb.connect(str(BASE_DB), read_only=True)
        try:
            rows = con.execute(
                "SELECT column_name, data_type FROM information_schema.columns "
                "WHERE table_schema = ? AND table_name = ? ORDER BY ordinal_position",
                ["adadm", table]).fetchall()
            db_cols = [(r[0], _norm_sem_type(r[1])) for r in rows]
        finally:
            con.close()
        if yaml_cols != db_cols:
            errs.append("tables.yaml 与物理库 adadm 的列/类型/顺序不一致")
        tcols = {n for n, _ in yaml_cols}
        skip = {"sum", "case", "when", "then", "else", "end", "where", "null", "and", "or",
                "as", "double", "cast"}
        for name in (p.get("metrics") or []):
            m = metrics.get(name)
            if not m:
                errs.append(f"metrics.yaml 缺指标 {name!r}")
                continue
            if m.get("table") != table:
                errs.append(f"metrics.yaml[{name}].table={m.get('table')!r} != {table!r}")
            fields = set(re.findall(r"[a-z][a-z0-9_]+", str(m.get("expr", "")))) - skip
            miss = sorted(f for f in fields if f not in tcols)
            if miss:
                errs.append(f"metrics.yaml[{name}].expr 引用不存在的列：{miss}")
    return {
        "expected": {"table": table, "yaml_cols": len(yaml_cols), "db_cols": len(db_cols)},
        "actual": {"yaml_cols": yaml_cols, "db_cols": db_cols, "errors": errs},
        "passed": not errs,
        "sql": ["<tables.yaml vs adadm information_schema.columns + metrics.yaml expr fields>"],
        "diff_sample": [{"error": e} for e in errs],
    }


def _static_filter_literals(p: dict, load_sql: str, spec: dict) -> dict:
    want = [(str(f.get("col")), str(f.get("value"))) for f in (p.get("filters") or [])]
    seen: set[tuple[str, str]] = set()
    try:
        stmts = _parse_sql(load_sql)
    except TesterError as e:
        return {"expected": want, "actual": str(e), "passed": False, "sql": ["<parse>"],
                "diff_sample": []}
    for st in stmts:
        for eq in st.find_all(exp.EQ):
            a, b = eq.this, eq.expression
            for col_node, lit_node in ((a, b), (b, a)):
                if isinstance(col_node, exp.Column) and isinstance(lit_node, exp.Literal):
                    seen.add((col_node.name.lower(), str(lit_node.this)))
    missing = [{"col": c, "value": v} for c, v in want
               if (c.lower(), v) not in seen]
    return {
        "expected": {"filter_literals": [{"col": c, "value": v} for c, v in want]},
        "actual": {"missing": missing},
        "passed": not missing,
        "sql": ["<AST: exp.EQ(column, literal)>"],
        "diff_sample": missing,
    }


STATIC_CHECKS = {
    "source_tables": _static_source_tables,
    "restricted": _static_restricted,
    "no_unguarded_division": _static_no_unguarded_division,
    "dialect": _static_dialect,
    "semantic_metric_sync": _static_semantic_metric_sync,
    "semantic_loader_shape": _static_semantic_loader_shape,
    "filter_literals": _static_filter_literals,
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
    dims = p.get("dims") or []
    ks = ", ".join(keys)
    if dims:
        from_sql, resolve, where_sql = _dim_chain(source, dims, start, end)
        ksel = ", ".join(f"{resolve(k)} AS {k}" for k in keys)
        kgrp = ", ".join(resolve(k) for k in keys)
        exp_sql = (f"SELECT COUNT(*) FROM (SELECT {ksel} {from_sql} WHERE {where_sql} "
                   f"GROUP BY {kgrp})")
        missing_group = f"SELECT {ksel} {from_sql} WHERE {where_sql} GROUP BY {kgrp}"
    else:
        exp_sql = (f"SELECT COUNT(*) FROM (SELECT {ks} FROM adadm.{source} "
                   f"WHERE dt BETWEEN {_q(start)} AND {_q(end)} GROUP BY {ks})")
        missing_group = (f"SELECT {ks} FROM adadm.{source} WHERE dt BETWEEN "
                         f"{_q(start)} AND {_q(end)} GROUP BY {ks}")
    act_sql = f"SELECT COUNT(*) FROM {WORK_SCHEMA}.{table}"
    expected = int(_scalar(con, exp_sql) or 0)
    actual = int(_scalar(con, act_sql) or 0)
    passed = expected == actual and expected > 0
    diff_rows: list[dict] = []
    if not passed:
        missing_sql = (f"SELECT * FROM ({missing_group}) EXCEPT SELECT {ks} FROM "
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


def _agg_expr_sql(agg: str, col: str, flt: dict | None, resolve=None) -> str:
    res = resolve or _ident
    col = _ident(col)
    c = res(col)
    agg = (agg or "sum").lower()
    cond = " AND ".join(f"{res(_ident(k))} = {_q(v)}" for k, v in (flt or {}).items())
    if cond:
        if agg == "max":
            return f"MAX(CASE WHEN {cond} THEN {c} END)"
        if agg == "sum":
            return f"SUM(CASE WHEN {cond} THEN {c} ELSE 0 END)"
        if agg == "count_distinct":
            return f"COUNT(DISTINCT CASE WHEN {cond} THEN {c} END)"
    else:
        if agg == "max":
            return f"MAX({c})"
        if agg == "sum":
            return f"SUM({c})"
        if agg == "count_distinct":
            return f"COUNT(DISTINCT {c})"
    raise TesterError(f"不支持的聚合：{agg!r}")


def _dim_chain(source: str, dims: list[dict], start: str, end: str):
    """生成基线表 LEFT JOIN 维表（按 keys 聚合去重，不放大行数）的 FROM/条件及列解析器。"""
    source = _ident(source)
    brought: dict[str, str] = {}

    def resolve(name: str) -> str:
        n = _ident(name)
        return brought.get(n, f"s0.{n}")

    joins_sql: list[str] = []
    for i, dm in enumerate(dims, 1):
        alias = f"dj{i}"
        tab = _ident(dm["table"])
        dkeys = [_ident(k) for k in dm["keys"]]
        dcols = [_ident(c) for c in dm["columns"]]
        sel: list[str] = list(dkeys)
        for c in dcols:
            if c not in dkeys:
                sel.append(f"ANY_VALUE({c}) AS {c}")
        rsql = f"SELECT {', '.join(sel)} FROM adadm.{tab} GROUP BY {', '.join(dkeys)}"
        on = " AND ".join(f"{resolve(k)} = {alias}.{k}" for k in dkeys)
        joins_sql.append(f"LEFT JOIN ({rsql}) {alias} ON {on}")
        for c in dcols:
            brought[c] = f"{alias}.{c}"
    from_sql = f"FROM adadm.{source} s0 " + " ".join(joins_sql) if joins_sql else f"FROM adadm.{source} s0"
    where_sql = f"s0.dt BETWEEN {_q(_date(start))} AND {_q(_date(end))}"
    return from_sql, resolve, where_sql


def _rolling_wrap(base_sql: str, keys: list[str], days: int) -> str:
    part = ", ".join(k for k in keys if k != "dt")
    if not part:
        raise TesterError(f"滚动窗口需要除 dt 外的键：{keys!r}")
    ks = ", ".join(keys)
    frame = f"ROWS BETWEEN {days - 1} PRECEDING AND CURRENT ROW"
    return (f"SELECT {ks}, SUM(v) OVER (PARTITION BY {part} ORDER BY dt {frame}) AS v "
            f"FROM ({base_sql}) w")


def _source_agg_sql(desc: dict, keys: list[str], start: str, end: str,
                    dims: list[dict] | None = None) -> str:
    source = _ident(desc["source"])
    dims = dims or desc.get("dims") or []
    if dims:
        from_sql, resolve, where_sql = _dim_chain(source, dims, start, end)
        ksel = ", ".join(f"{resolve(k)} AS {k}" for k in keys)
        kgrp = ", ".join(resolve(k) for k in keys)
        agg_sql = _agg_expr_sql(desc.get("agg") or "sum", desc["col"],
                                desc.get("filter"), resolve=resolve)
        base = (f"SELECT {ksel}, {agg_sql} AS v\n{from_sql}\nWHERE {where_sql}\n"
                f"GROUP BY {kgrp}")
    else:
        ks = ", ".join(keys)
        base = (f"SELECT {ks}, {_agg_expr_sql(desc.get('agg') or 'sum', desc['col'], desc.get('filter'))} "
                f"AS v FROM adadm.{source} WHERE dt BETWEEN {_q(start)} AND {_q(end)} GROUP BY {ks}")
    days = int(desc.get("window_days") or 0)
    return _rolling_wrap(base, keys, days) if days else base


def _check_source_recompute(p: dict, con, spec: dict) -> dict:
    table, tcol = _ident(p["table"]), _ident(p["target_col"])
    keys = [_ident(k) for k in p["keys"]]
    if "dt" not in keys:
        raise TesterError("source_recompute 的 keys 必须包含 dt")
    start, end = _date(p["start"]), _date(p["end"])
    tol = float(p.get("tolerance", 1e-3))
    dims = p.get("dims") or []
    terms = p.get("terms")
    if terms:
        term_sqls = [_source_agg_sql(dict(t), keys, start, end, dims) for t in terms]
        if len(term_sqls) == 1:
            exp = term_sqls[0]
        else:
            frm_parts = [f"(\n  {term_sqls[0]}\n) a0"]
            for i in range(1, len(term_sqls)):
                on_i = " AND ".join(f"a0.{k} = a{i}.{k}" for k in keys)
                frm_parts.append(f"JOIN (\n  {term_sqls[i]}\n) a{i} ON {on_i}")
            ksel = ", ".join(f"a0.{k} AS {k}" for k in keys)
            vexpr = " + ".join(f"a{i}.v" for i in range(len(term_sqls)))
            exp = f"SELECT {ksel}, ({vexpr}) AS v\nFROM " + "\n".join(frm_parts)
        expected_info = {"terms": terms, "keys": keys, "mismatch_rows": 0}
    else:
        exp = _source_agg_sql(p, keys, start, end, dims)
        expected_info = {"source": _ident(p["source"]), "col": _ident(p["col"]),
                         "agg": p.get("agg", "sum"), "filter": p.get("filter") or {},
                         "window_days": int(p.get("window_days") or 0), "mismatch_rows": 0}
        if dims:
            expected_info["dims"] = dims
    on = " AND ".join(f"t.{k} = e.{k}" for k in keys)
    cond = (f"((e.v IS NULL AND t.{tcol} IS NOT NULL) OR (e.v IS NOT NULL AND "
            f"(t.{tcol} IS NULL OR ABS(CAST(t.{tcol} AS DOUBLE) - CAST(e.v AS DOUBLE)) > {tol})))")
    sql = f"SELECT COUNT(*) FROM {WORK_SCHEMA}.{table} t LEFT JOIN ({exp}) e ON {on} WHERE {cond}"
    n = int(_scalar(con, sql) or 0)
    diff = []
    if n:
        diff = _sample(con, f"SELECT t.*, e.v AS expected FROM {WORK_SCHEMA}.{table} t "
                            f"LEFT JOIN ({exp}) e ON {on} WHERE {cond} LIMIT 5")
    return {
        "expected": expected_info,
        "actual": {"mismatch_rows": n},
        "passed": n == 0,
        "sql": [sql],
        "diff_sample": diff,
    }


def _check_source_ratio(p: dict, con, spec: dict) -> dict:
    table, col = _ident(p["table"]), _ident(p["col"])
    keys = [_ident(k) for k in p["keys"]]
    if "dt" not in keys:
        raise TesterError("source_ratio 的 keys 必须包含 dt")
    start, end = _date(p["start"]), _date(p["end"])
    tol = float(p.get("tolerance", 1e-3))
    num_sql = _source_agg_sql(p["num"], keys, start, end)
    den_sql = _source_agg_sql(p["den"], keys, start, end)
    ks = ", ".join(keys)
    on_nd = " AND ".join(f"n.{k} = d.{k}" for k in keys)
    nk = ", ".join(f"n.{k} AS {k}" for k in keys)
    exp = (f"SELECT {nk}, CAST(n.v AS DOUBLE) / NULLIF(d.v, 0) AS v "
           f"FROM ({num_sql}) n JOIN ({den_sql}) d ON {on_nd}")
    on = " AND ".join(f"t.{k} = e.{k}" for k in keys)
    cond = (f"((e.v IS NULL AND t.{col} IS NOT NULL) OR (e.v IS NOT NULL AND "
            f"(t.{col} IS NULL OR ABS(CAST(t.{col} AS DOUBLE) - e.v) > {tol})))")
    sql = f"SELECT COUNT(*) FROM {WORK_SCHEMA}.{table} t LEFT JOIN ({exp}) e ON {on} WHERE {cond}"
    n = int(_scalar(con, sql) or 0)
    diff = []
    if n:
        diff = _sample(con, f"SELECT t.*, e.v AS expected FROM {WORK_SCHEMA}.{table} t "
                            f"LEFT JOIN ({exp}) e ON {on} WHERE {cond} LIMIT 5")
    return {
        "expected": {"formula": f"{col} = {p['num'].get('col')} / NULLIF({p['den'].get('col')}, 0)",
                     "num": p["num"], "den": p["den"], "mismatch_rows": 0},
        "actual": {"mismatch_rows": n},
        "passed": n == 0,
        "sql": [sql],
        "diff_sample": diff,
    }


def _check_diff_source(p: dict, con, spec: dict) -> dict:
    table, col = _ident(p["table"]), _ident(p["col"])
    source, old_col = _ident(p["source"]), _ident(p["old_col"])
    keys = [_ident(k) for k in p["keys"]]
    start, end = _date(p["start"]), _date(p["end"])
    tol = float(p.get("tolerance", 1e-4))
    on = " AND ".join(f"t.{k} = s.{k}" for k in keys)
    base_where = f"s.dt BETWEEN {_q(start)} AND {_q(end)}"
    cond = (f"((t.{col} IS NULL AND s.{old_col} IS NOT NULL) OR (t.{col} IS NOT NULL AND s.{old_col} IS NULL) "
            f"OR (t.{col} IS NOT NULL AND s.{old_col} IS NOT NULL AND "
            f"ABS(CAST(t.{col} AS DOUBLE) - CAST(s.{old_col} AS DOUBLE)) > {tol}))")
    total_sql = (f"SELECT COUNT(*) FROM {WORK_SCHEMA}.{table} t JOIN adadm.{source} s ON {on} "
                 f"WHERE {base_where}")
    diff_sql = (f"SELECT COUNT(*) FROM {WORK_SCHEMA}.{table} t JOIN adadm.{source} s ON {on} "
                f"WHERE {base_where} AND {cond}")
    total = int(_scalar(con, total_sql) or 0)
    n = int(_scalar(con, diff_sql) or 0)
    mode = p.get("mode", "report")
    passed = (n == 0) if mode == "zero" else True
    diff = []
    if n:
        diff = _sample(con, f"SELECT t.*, s.{old_col} AS old_value FROM {WORK_SCHEMA}.{table} t "
                            f"JOIN adadm.{source} s ON {on} WHERE {base_where} AND {cond} LIMIT 5")
    return {
        "expected": {"compare": f"{col} vs {source}.{old_col}", "mode": mode,
                     "mismatch_rows": 0 if mode == "zero" else "report"},
        "actual": {"compared_rows": total, "mismatch_rows": n},
        "passed": passed,
        "sql": [total_sql, diff_sql],
        "diff_sample": diff,
    }


def _check_join_fanout(p: dict, con, spec: dict) -> dict:
    source = _ident(p["source"])
    dims = list(p.get("dims") or [])
    start, end = _date(p["start"]), _date(p["end"])
    base_sql = (f"SELECT COUNT(*) FROM adadm.{source} "
                f"WHERE dt BETWEEN {_q(start)} AND {_q(end)}")
    from_sql, resolve, where_sql = _dim_chain(source, dims, start, end)
    join_sql = f"SELECT COUNT(*) {from_sql} WHERE {where_sql}"
    base_n = int(_scalar(con, base_sql) or 0)
    join_n = int(_scalar(con, join_sql) or 0)
    passed = base_n == join_n and base_n > 0
    diff = []
    if not passed:
        diff = [{"base_rows": base_n, "joined_rows": join_n}]
    return {
        "expected": {"base_rows": base_n, "joined_rows": base_n, "dims": dims},
        "actual": {"base_rows": base_n, "joined_rows": join_n},
        "passed": passed,
        "sql": [base_sql, join_sql],
        "diff_sample": diff,
    }


def _check_dim_lookup(p: dict, con, spec: dict) -> dict:
    table, col = _ident(p["table"]), _ident(p["col"])
    keys = [_ident(k) for k in p["keys"]]
    dim, dim_col = _ident(p["dim"]), _ident(p["dim_col"])
    sel = ", ".join(dict.fromkeys(keys + [dim_col]))
    dim_sql = f"SELECT {sel} FROM adadm.{dim} GROUP BY {sel}"
    on = " AND ".join(f"t.{k} = d.{k}" for k in keys)
    cond = f"(d.{dim_col} IS NULL OR t.{col} IS NULL OR t.{col} <> d.{dim_col})"
    sql = (f"SELECT COUNT(*) FROM {WORK_SCHEMA}.{table} t "
           f"LEFT JOIN ({dim_sql}) d ON {on} WHERE {cond}")
    n = int(_scalar(con, sql) or 0)
    total = int(_scalar(con, f"SELECT COUNT(*) FROM {WORK_SCHEMA}.{table}") or 0)
    passed = n == 0 and total > 0
    diff = []
    if n:
        diff = _sample(con, f"SELECT t.*, d.{dim_col} AS dim_value FROM {WORK_SCHEMA}.{table} t "
                            f"LEFT JOIN ({dim_sql}) d ON {on} WHERE {cond} LIMIT 5")
    return {
        "expected": {"col": col, "from_dim": f"{dim}.{dim_col}", "keys": keys, "mismatch_rows": 0},
        "actual": {"mismatch_rows": n, "target_rows": total},
        "passed": passed,
        "sql": [sql],
        "diff_sample": diff,
    }


def _check_value_coverage(p: dict, con, spec: dict) -> dict:
    table, col = _ident(p["table"]), _ident(p["col"])
    source = _ident(p["source"])
    start, end = _date(p["start"]), _date(p["end"])
    exp_sql = (f"SELECT DISTINCT CAST({col} AS VARCHAR) FROM adadm.{source} "
               f"WHERE dt BETWEEN {_q(start)} AND {_q(end)} ORDER BY 1")
    act_sql = f"SELECT DISTINCT CAST({col} AS VARCHAR) FROM {WORK_SCHEMA}.{table} ORDER BY 1"
    expected = [str(x[0]) for x in con.execute(exp_sql).fetchall()]
    actual = [str(x[0]) for x in con.execute(act_sql).fetchall()]
    passed = bool(expected) and expected == actual
    diff = [] if passed else [{"expected": expected, "actual": actual}]
    return {
        "expected": {"col": col, "values": expected, "source": source},
        "actual": {"col": col, "values": actual},
        "passed": passed,
        "sql": [exp_sql, act_sql],
        "diff_sample": diff,
    }


def _check_reconcile_source(p: dict, con, spec: dict) -> dict:
    table, col = _ident(p["table"]), _ident(p["col"])
    source, source_col = _ident(p["source"]), _ident(p["source_col"])
    keys = [_ident(k) for k in p["keys"]]
    start, end = _date(p["start"]), _date(p["end"])
    tol = float(p.get("tolerance", 1e-4))
    on = " AND ".join(f"t.{k} = s.{k}" for k in keys)
    dt_cond = "s.dt BETWEEN %s AND %s" % (_q(start), _q(end))
    cond = (f"((t.{col} IS NULL AND s.{source_col} IS NOT NULL) OR "
            f"(t.{col} IS NOT NULL AND s.{source_col} IS NULL) OR "
            f"(t.{col} IS NOT NULL AND s.{source_col} IS NOT NULL AND "
            f"ABS(CAST(t.{col} AS DOUBLE) - CAST(s.{source_col} AS DOUBLE)) > {tol}))")
    total_sql = (f"SELECT COUNT(*) FROM {WORK_SCHEMA}.{table} t JOIN adadm.{source} s ON {on} "
                 f"WHERE {dt_cond}")
    diff_sql = (f"SELECT COUNT(*) FROM {WORK_SCHEMA}.{table} t JOIN adadm.{source} s ON {on} "
                f"WHERE {dt_cond} AND {cond}")
    total = int(_scalar(con, total_sql) or 0)
    n = int(_scalar(con, diff_sql) or 0)
    mode = p.get("mode", "report")
    passed = (n == 0) if mode == "zero" else (total > 0)
    diff = []
    if n:
        diff = _sample(con, f"SELECT t.*, s.{source_col} AS reconcile_value FROM {WORK_SCHEMA}.{table} t "
                            f"JOIN adadm.{source} s ON {on} WHERE {dt_cond} AND {cond} LIMIT 5")
    return {
        "expected": {"compare": f"{col} vs {source}.{source_col}", "mode": mode,
                     "keys": keys, "mismatch_rows": 0 if mode == "zero" else "report"},
        "actual": {"compared_rows": total, "mismatch_rows": n},
        "passed": passed,
        "sql": [total_sql, diff_sql],
        "diff_sample": diff,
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
    "source_recompute": _check_source_recompute,
    "source_ratio": _check_source_ratio,
    "diff_source": _check_diff_source,
    "join_fanout": _check_join_fanout,
    "dim_lookup": _check_dim_lookup,
    "value_coverage": _check_value_coverage,
    "reconcile_source": _check_reconcile_source,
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
