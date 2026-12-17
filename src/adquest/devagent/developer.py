#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Developer（阶段 3）：冻结 spec → DDL + 加工 SQL → 静态校验 → 沙箱执行。

输入只有两样（不拿 Analyst 对话）：
  1. **冻结规格** ``spec.json``（必须经 ``analyst.load_frozen``，校验和不对直接拒）；
  2. **按规格检索到的语义层单元**（复用项目二 202 单元混合检索；向量不可用退回 BM25）。

**SQL 由生成档模型写（P1-2，2026-12-17）**：``run_spec`` 默认 ``ADQUEST_DEV_MODE=llm`` ——
把冻结规格 + 建表计划 + 源表结构 + 窗口交给 ``qwen4-35b-a3b`` 写 ``ddl_sql`` / ``load_sql``
（temperature=0，绝不放升级档 Max）；静态校验或沙箱执行不过就把错误清单回喂重写（≤2 轮）。
``ADQUEST_DEV_MODE=deterministic`` 只用于单测 / 离线基线注入（``build_ddl`` / ``build_load_sql``
确定性构建保留为注入路径，不再默认生效）；LLM 失败不静默退回确定性。

产物落文件不靠上下文传递：``runs/<run_id>/files/ddl.sql`` 与 ``load.sql``。
生成后先过静态校验；模型不是判据，校验器与沙箱才是：
  · R1–R19：复用 ``adquest.generation.validate.check_sql``（含 R19 窗口越界）；
  · 命名：复用 ``scripts/check_naming.py`` 的 TABLE_RE / LAYERS 判 mid_/adm_/dim_；
  · 方言：复用 ``scripts/check_dialect.py`` 的 lint（禁 QUALIFY / :: / nvl / 日期函数）；
  · 列权限：只能使用规格 ``restricted_columns`` 显式授权的受限列（如 A1 的 pay_amt），
    PII 永不出现；未授权交给静态校验 R4 + 沙箱双重拦截。

窗口「最近 N 天」按源表**真实分区**取末 N 个（``resolve_window(..., partitions=...)``），
不按日历天相减（分区有断档就错）。

用法：
    python -m adquest.devagent.developer --task A1 --specs build/devagent/specs
    python -m adquest.devagent.developer --task A1 --specs <dir> --run-id dev_A1_try
"""

from __future__ import annotations

import argparse
import copy
import json
import os
import re
import sys
from datetime import datetime, timedelta
from pathlib import Path

import sqlglot
from sqlglot import exp

from .sandbox import Sandbox, WORK_SCHEMA
from .spec import analyst, validate as spec_validate
from ..generation import llm
from ..generation.validate import check_sql
from ..retrieval import build_units, corpus_text, load_schema
from ..retrieval.hybrid import HybridSearcher

ROOT = Path(__file__).resolve().parents[3]
TABLES_YAML = ROOT / "semantic" / "tables.yaml"
NUMERIC_TYPES = ("bigint", "int", "integer", "decimal", "numeric", "double", "float", "hugeint")


class DeveloperError(Exception):
    """规格不支持 / 静态校验不过 / 沙箱执行失败。"""


# --------------------------------------------------------------------------- #
# 命名与方言守卫（复用项目二现成件）
# --------------------------------------------------------------------------- #
def _naming_rules():
    """复用 scripts/check_naming.py 的表名正则与分层集合。"""
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    try:
        from scripts.check_naming import LAYERS, TABLE_RE  # type: ignore
        return TABLE_RE, LAYERS
    except Exception:  # noqa: BLE001  脚本不可导入时等价兜底（并仍由 validate 校验命名）
        return re.compile(r"CREATE (?:OR REPLACE )?TABLE (?:IF NOT EXISTS )?([\w.]+) \("), {"mid", "adm", "dim"}


def _dialect_lint(sql: str) -> list[str]:
    """复用 scripts/check_dialect.py 的禁用方言词表。"""
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    try:
        from scripts.check_dialect import lint  # type: ignore
        return lint(sql)
    except Exception:  # noqa: BLE001
        return []


# --------------------------------------------------------------------------- #
# 语义层片段检索（Developer 只拿 spec + 检索到的单元）
# --------------------------------------------------------------------------- #
def retrieve_context(spec: dict, top_k: int = 8) -> dict:
    """按规格检索语义层单元；向量不可用时退回 BM25 并如实标 backend。"""
    query = " ".join([
        spec["raw"]["business_ask"],
        spec["target"]["table"],
        spec["target"]["grain"],
        " ".join(spec.get("source_tables") or []),
    ])
    schema = load_schema(ROOT)
    units = build_units(schema)
    texts = corpus_text(units)
    backend = "hybrid"
    ranked: list[tuple[int, float]] = []
    try:
        searcher = HybridSearcher(units, texts)
        ranked = searcher.search(query, n=top_k)
    except (Exception, SystemExit):  # noqa: BLE001  缺 key / 缓存缺失 → BM25 兜底
        from ..retrieval.bm25 import BM25
        backend = "bm25-only"
        scores = BM25(texts).scores(query)
        ranked = sorted(enumerate(scores), key=lambda kv: (-kv[1], kv[0]))[:top_k]
    hits = []
    for idx, score in ranked:
        u = units[idx]
        hits.append({
            "unit": u.id, "kind": u.kind, "name": u.name, "table": u.table,
            "score": round(float(score), 6),
        })
    return {"backend": backend, "query": query, "units": hits}


# --------------------------------------------------------------------------- #
# 规格 → 建表计划
# --------------------------------------------------------------------------- #
def _grain_keys(spec: dict) -> list[str]:
    grain = spec["target"]["grain"]
    keys = [x.strip() for x in re.split(r"\s*×\s*|\s+[xX]\s+", grain) if x.strip()]
    if "dt" not in keys:
        raise DeveloperError(f"粒度不含 dt：{grain!r}（建表必须按 dt 分区）")
    return keys


def _sql_type(t: str) -> str:
    t = (t or "").strip().lower()
    if t.startswith("varchar") or t in ("string", "text", "char"):
        return "VARCHAR"
    if t.startswith("decimal") or t.startswith("numeric"):
        m = re.match(r"(?:decimal|numeric)\((\d+)\s*,\s*(\d+)\)", t)
        return f"DECIMAL({m.group(1)},{m.group(2)})" if m else "DECIMAL(18,2)"
    if t in ("bigint", "int8", "long"):
        return "BIGINT"
    if t in ("int", "integer", "int4"):
        return "INTEGER"
    if t in ("double", "float8"):
        return "DOUBLE"
    return "VARCHAR"


def _plan_from_build(spec: dict, sem: dict) -> dict:
    """冻结的 build 计划 → 建表/装载计划（多源合并 / 滚动窗口 / 比率派生）。

    只按冻结计划生成，不推列、不猜口径；build.joins 显式 join 暂不支持（多源用 UNION ALL 合并）。
    """
    b = spec["build"]
    grain_keys = _grain_keys(spec)
    ocs = spec.get("output_columns") or []
    if not ocs:
        raise DeveloperError("build 计划缺 output_columns（无法定目标表列）")
    names = [c["name"] for c in ocs]
    if set(grain_keys) - set(names):
        raise DeveloperError(f"输出列缺粒度键：{set(grain_keys) - set(names)}")
    allowed_restricted = set(spec.get("restricted_columns") or [])
    columns = []
    for oc in ocs:
        name = oc["name"]
        t = (oc.get("type") or "string").lower()
        columns.append({"name": name, "type": _sql_type(t), "agg": None,
                        "cn": oc.get("cn", name)})
    sources = [s["table"] for s in b["sources"]]
    if set(sources) != set(spec.get("source_tables") or []):
        raise DeveloperError(f"build.sources 与 source_tables 不一致：{sources} vs {spec.get('source_tables')}")
    for src_t in sources:
        if src_t not in sem["tables"]:
            raise DeveloperError(f"源表不在语义层：{src_t}")
    return {
        "mode": "build",
        "target": spec["target"]["table"],
        "layer": spec["target"]["layer"],
        "source": sources[0] if len(sources) == 1 else ",".join(sources),
        "sources": sources,
        "grain_keys": grain_keys,
        "group_cols": list(grain_keys),
        "measures": [c["name"] for c in columns],
        "columns": columns,
        "allowed_restricted": sorted(allowed_restricted),
        "build": b,
    }


def plan_build(spec: dict, sem: dict | None = None) -> dict:
    """最小闭环计划：单源表 + 粒度分组 + 可加数值列 SUM；有 build 块走声明式构建计划。

    留白/不支持的形态一律抛 DeveloperError，不猜、不静默丢列。
    """
    sem = sem or spec_validate.load_semantics()
    if spec.get("build"):
        return _plan_from_build(spec, sem)
    sources = list(spec.get("source_tables") or [])
    if len(sources) != 1:
        raise DeveloperError(f"最小闭环只支持单源表，得到 {sources!r}（多源须有显式 build 计划：UNION ALL 或星型 join）")
    source = sources[0]
    if source not in sem["tables"]:
        raise DeveloperError(f"源表不在语义层：{source}")
    src_tab = sem["tables"][source]
    if not src_tab.get("expose", True):
        raise DeveloperError(f"源表未暴露，禁止读取：{source}")
    src_cols = {c["n"]: c for c in src_tab["columns"]}

    grain_keys = _grain_keys(spec)
    for k in grain_keys:
        if k not in src_cols:
            raise DeveloperError(f"粒度键 {k} 不在源表 {source}")

    allowed_restricted = set(spec.get("restricted_columns") or [])
    target = spec["target"]["table"]
    layer = spec["target"]["layer"]

    # 非聚合输出列：粒度键 + 规格 output_columns 里其余的字段列（如 principle_id）
    group_cols: list[str] = list(grain_keys)
    for oc in spec.get("output_columns") or []:
        name = oc["name"]
        if name in grain_keys:
            continue
        if name not in src_cols:
            raise DeveloperError(f"输出列 {name} 不在源表 {source}（最小闭环不做派生列）")
        if name not in group_cols:
            group_cols.append(name)

    # 可加数值列：源表里参与 SUM 的度量；非可加列若被规格点名则明确拒绝
    metric_names = {m["name"] for m in (spec.get("metrics") or [])}
    measures: list[str] = []
    for name, c in src_cols.items():
        if name in group_cols:
            continue
        exposure = c.get("exposure", "query")
        if exposure == "pii":
            continue
        if c.get("type", "").lower().split("(")[0] in NUMERIC_TYPES:
            if c.get("additive", True) is False:
                if name in metric_names:
                    raise DeveloperError(
                        f"{name} 为不可加（additive: false），需先定去重口径，不进最小闭环")
                continue
            if exposure == "restricted" and name not in allowed_restricted:
                raise DeveloperError(
                    f"受限列 {name} 未在规格 restricted_columns 授权，拒绝纳入 {target}")
            measures.append(name)

    if not measures:
        raise DeveloperError(f"源表 {source} 没有可加数值列，无法生成建表计划")

    columns: list[dict] = []
    spec_out = {oc["name"]: oc for oc in (spec.get("output_columns") or [])}
    for name in group_cols:
        meta = spec_out.get(name) or {}
        src_c = src_cols[name]
        # 输出列以规格（审批① 冻结的 output_columns）为准：改 DDL 注释/类型后同步 JSON，预演须随之更新；
        # 未在 output_columns 里的度量列（自动派生）仍取语义层。
        columns.append({
            "name": name,
            "type": _sql_type(meta.get("type") or src_c.get("type", "string")),
            "agg": None,
            "cn": meta.get("cn") or src_c.get("cn", name),
        })
    for name in measures:
        columns.append({
            "name": name,
            "type": _sql_type(src_cols[name].get("type", "bigint")),
            "agg": "SUM",
            "cn": src_cols[name].get("cn", name),
        })

    return {
        "target": target,
        "layer": layer,
        "source": source,
        "grain_keys": grain_keys,
        "group_cols": group_cols,
        "measures": measures,
        "columns": columns,
        "allowed_restricted": sorted(allowed_restricted),
    }


# --------------------------------------------------------------------------- #
# 窗口与 SQL 生成
# --------------------------------------------------------------------------- #
def resolve_window(refresh_range: dict, data_span: tuple[str, str],
                   partitions: list[str] | None = None) -> dict:
    """回刷范围 → (start_dt, end_dt)。full = 源表全跨度；last_n = 末 N 个分区；range 原样。

    ``last_n`` 的**取法决定口径对不对**（2026-12-17 修）：
      传了 ``partitions``（源表真实 dt 分区清单）→ 取**末 N 个真实分区**，缺失日期不影响结果；
      没传 → 退化成「max_dt 往前减 N-1 个日历日」并标 ``basis=calendar``。
    旧实现一律用日历天相减，只要中间有断档（周更表、补数延迟、节假日不产数），
    「最近 7 天」实际覆盖的分区数就不是 7，结果既不报错也不稳定 —— 这类错最难发现。
    """
    min_dt, max_dt = data_span
    mode = refresh_range.get("mode")
    if mode == "full":
        start, end, basis = min_dt, max_dt, "span"
    elif mode == "last_n":
        n = int(refresh_range.get("n") or 0)
        if n <= 0:
            raise DeveloperError(f"last_n 的 n 非法：{refresh_range!r}")
        if partitions:
            parts = sorted({str(p) for p in partitions if p})
            if n > len(parts):
                raise DeveloperError(
                    f"last_n={n} 超出源表可用分区数 {len(parts)}（{parts[0]}–{parts[-1]}，推不出边界应反问）")
            start, end, basis = parts[-n], parts[-1], "partitions"
        else:
            end = max_dt
            start = (datetime.strptime(max_dt, "%Y%m%d") - timedelta(days=n - 1)).strftime("%Y%m%d")
            if start < min_dt:
                raise DeveloperError(f"last_n={n} 超出源表数据起点 {min_dt}（推不出边界应反问）")
            basis = "calendar"
    elif mode == "range":
        start, end, basis = refresh_range.get("start_dt"), refresh_range.get("end_dt"), "explicit"
        if not (re.fullmatch(r"\d{8}", str(start or "")) and re.fullmatch(r"\d{8}", str(end or ""))):
            raise DeveloperError(f"range 模式缺合法 start_dt/end_dt：{refresh_range!r}")
        if start > end:
            raise DeveloperError(f"range 起止颠倒：{start} > {end}")
    else:
        raise DeveloperError(f"refresh_range.mode 不支持：{mode!r}")
    return {"start": start, "end": end, "mode": mode, "basis": basis}


def recent_partitions(fetch, sources: list[str], *, limit: int = 400) -> list[str]:
    """取若干源表的全部 dt 分区（并集，升序）。

    ``fetch(sql) -> rows`` 由调用方注入（Developer 走沙箱、Tester 走只读连接），
    这样「末 N 个真实分区」只有一个实现，不会两边各算一套。
    """
    seen: set[str] = set()
    for s in sources:
        _ident_sql(s, "源表名")
        try:
            for row in fetch(f"SELECT DISTINCT dt FROM adadm.{s} ORDER BY dt DESC LIMIT {int(limit)}"):
                if row and row[0] is not None:
                    seen.add(str(row[0]))
        except Exception:  # noqa: BLE001  维表无 dt / 表不存在：跳过，边界由 span 计算报错
            continue
    return sorted(seen)


def build_ddl(plan: dict) -> str:
    lines = [
        f"CREATE SCHEMA IF NOT EXISTS {WORK_SCHEMA};",
        "",
        f"CREATE TABLE {WORK_SCHEMA}.{plan['target']} (",
    ]
    for col in plan["columns"]:
        lines.append(f"  {col['name']} {col['type']},")
    lines.append(f"  PRIMARY KEY ({', '.join(plan['grain_keys'])})")
    lines.append(");")
    return "\n".join(lines) + "\n"


def _indent(sql: str, n: int = 2) -> str:
    pad = " " * n
    return "\n".join(pad + line if line.strip() else line for line in sql.splitlines())


def _cast_null_sql(col_type: str) -> str:
    """UNION ALL 占位 NULL：按列类型 CAST，避免 DuckDB 推断成 INTEGER/unknown 冲突。"""
    return f"CAST(NULL AS {_sql_type(col_type)})"


_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _ident_sql(name, what: str = "标识符") -> str:
    if not isinstance(name, str) or not _IDENT_RE.match(name):
        raise DeveloperError(f"{what} 非法：{name!r}")
    return name


def _lit(v) -> str:
    return "'" + str(v).replace("'", "''") + "'"


def _day_expr(d: dict, col_expr: str | None = None, resolve=None) -> str:
    """day_columns 单项 → 聚合表达式（支持 filter 条件聚合 / max 去重 / count_distinct）。"""
    name = _ident_sql(d["name"], "day_columns.name")
    col = _ident_sql(d["col"], "day_columns.col")
    res = resolve or (lambda x: _ident_sql(x, "day_columns 列"))
    c = col_expr or res(col)
    agg = d.get("agg", "sum")
    flt = d.get("filter") or {}
    if flt:
        cond = " AND ".join(f"{res(_ident_sql(k, 'filter 列'))} = {_lit(v)}" for k, v in flt.items())
        if agg == "max":
            return f"MAX(CASE WHEN {cond} THEN {c} END) AS {name}"
        if agg == "sum":
            return f"SUM(CASE WHEN {cond} THEN {c} ELSE 0 END) AS {name}"
        if agg == "count_distinct":
            return f"COUNT(DISTINCT CASE WHEN {cond} THEN {c} END) AS {name}"
        raise DeveloperError(f"day_columns agg 不支持：{agg!r}")
    if agg == "max":
        return f"MAX({c}) AS {name}"
    if agg == "sum":
        return f"SUM({c}) AS {name}"
    if agg == "count_distinct":
        return f"COUNT(DISTINCT {c}) AS {name}"
    raise DeveloperError(f"day_columns agg 不支持：{agg!r}")


def _daily_sql_with_dims(plan: dict, window: dict, base: str,
                         dim_joins: list[dict], measure_joins: list[dict],
                         alias_table: dict[str, str], by_alias: dict[str, list[dict]],
                         keys: list[str], st: str, en: str) -> str:
    """基线 + 维表带列 join（按右表唯一键，不放大行数）→ 基线按粒度键聚合 → 度量星型 join。"""
    sem = spec_validate.load_semantics()
    base_table = alias_table[base]
    base_sem = sem["tables"].get(base_table)
    if base_sem is None:
        raise DeveloperError(f"基线表不在语义层：{base_table}")
    base_cols = [c["n"] for c in base_sem["columns"]]
    if "dt" not in base_cols:
        raise DeveloperError(f"基线表 {base_table} 缺 dt 分区列")
    available: dict[str, str] = {c: f"s0.{c}" for c in base_cols}
    from_parts = [f"FROM adadm.{_ident_sql(base_table)} s0"]
    for idx, j in enumerate(dim_joins, 1):
        r = j.get("right")
        if r not in alias_table:
            raise DeveloperError(f"build.joins 右表 alias 未定义：{r!r}")
        rtable = alias_table[r]
        rsem = sem["tables"].get(rtable)
        if rsem is None:
            raise DeveloperError(f"维表不在语义层：{rtable}")
        rcol_names = [c["n"] for c in rsem["columns"]]
        jkeys = [_ident_sql(k, "join key") for k in (j.get("keys") or [])]
        bring = [_ident_sql(c, "join columns") for c in (j.get("columns") or [])]
        if not jkeys or not bring:
            raise DeveloperError(f"维表 join 到 {r} 需要 keys 与 columns")
        for k in jkeys:
            if k not in available:
                raise DeveloperError(f"维表 join 键 {k} 不在基线/已带入列中")
            if k not in rcol_names:
                raise DeveloperError(f"维表 join 键 {k} 不在右表 {rtable}")
        for c in bring:
            if c not in rcol_names:
                raise DeveloperError(f"带入列 {c} 不在右表 {rtable}")
            if c in available:
                raise DeveloperError(f"带入列 {c} 与基线/已有列重名，无法消歧")
        sel = list(jkeys)
        for c in bring:
            if c in jkeys:
                continue
            sel.append(f"ANY_VALUE({c}) AS {c}")
        rsel = ", ".join(sel)
        jks = ", ".join(jkeys)
        rsql = f"SELECT {rsel}\nFROM adadm.{_ident_sql(rtable)}"
        if "dt" in rcol_names:
            rsql += f"\nWHERE dt BETWEEN {_lit(st)} AND {_lit(en)}"
        rsql += f"\nGROUP BY {jks}"
        on = " AND ".join(f"{available[k]} = dj{idx}.{k}" for k in jkeys)
        from_parts.append(f"LEFT JOIN (\n{_indent(rsql)}\n) dj{idx} ON {on}")
        for c in bring:
            available[c] = f"dj{idx}.{c}"
    for k in keys:
        if k not in available:
            raise DeveloperError(f"粒度键 {k} 不在基线表/维表带入列中")
    base_days = by_alias.get(base) or []
    if not base_days:
        raise DeveloperError(f"build.joins 基线 alias {base} 没有 day_columns")

    def resolve(name: str) -> str:
        if name not in available:
            raise DeveloperError(f"列 {name} 不在基线表/维表带入列中")
        return available[name]

    sel_parts = [f"{available[k]} AS {_ident_sql(k)}" for k in keys]
    sel_parts += [_day_expr(d, resolve=resolve) for d in base_days]
    group_exprs = [available[k] for k in keys]
    base_sql = ("SELECT " + ", ".join(sel_parts) + "\n" + "\n".join(from_parts)
                + f"\nWHERE s0.dt BETWEEN {_lit(st)} AND {_lit(en)}"
                + f"\nGROUP BY {', '.join(group_exprs)}")
    if not measure_joins:
        return base_sql

    out_parts = [f"b.{_ident_sql(k)}" for k in keys] + [f"b.{d['name']}" for d in base_days]
    join_parts: list[str] = []
    seen_right: set[str] = set()
    for idx, j in enumerate(measure_joins, 1):
        r = j.get("right")
        if r not in alias_table:
            raise DeveloperError(f"build.joins 右表 alias 未定义：{r!r}")
        if r in seen_right:
            raise DeveloperError(f"build.joins 右表 alias 重复：{r!r}")
        seen_right.add(r)
        rtable = alias_table[r]
        rsem = sem["tables"].get(rtable)
        if rsem is None:
            raise DeveloperError(f"右表不在语义层：{rtable}")
        rcols = {c["n"] for c in rsem["columns"]}
        jkeys = [_ident_sql(k, "join key") for k in (j.get("keys") or [])]
        if not jkeys:
            raise DeveloperError(f"build.joins 到 {r} 缺 join keys")
        if "dt" in rcols and "dt" not in jkeys:
            raise DeveloperError(f"build.joins 到 {r} 的 keys 必须包含 dt：{jkeys!r}")
        rdays = by_alias.get(r) or []
        if not rdays:
            raise DeveloperError(f"build.joins 右表 alias {r} 没有 day_columns（无法提供度量）")
        jks = ", ".join(jkeys)
        rparts = list(jkeys) + [_day_expr(d) for d in rdays]
        rsql = f"SELECT {', '.join(rparts)}\nFROM adadm.{_ident_sql(rtable)}"
        if "dt" in rcols:
            rsql += f"\nWHERE dt BETWEEN {_lit(st)} AND {_lit(en)}"
        rsql += f"\nGROUP BY {jks}"
        on = " AND ".join(f"b.{k} = j{idx}.{k}" for k in jkeys)
        join_parts.append(f"LEFT JOIN (\n{_indent(rsql)}\n) j{idx} ON {on}")
        out_parts += [f"j{idx}.{d['name']}" for d in rdays]
    idle = [a for a in by_alias if a != base and a not in seen_right and
            a not in {j.get("right") for j in dim_joins}]
    if idle:
        raise DeveloperError(f"day_columns 的 alias 未参与 join：{idle}")
    return ("SELECT " + ", ".join(out_parts) + f"\nFROM (\n{_indent(base_sql)}\n) b\n"
            + "\n".join(join_parts))


def _daily_sql(plan: dict, window: dict) -> str:
    """日层：单源/多源 UNION ALL（同粒度键并排）/星型 LEFT JOIN（右表按 join keys 聚合）。"""
    b = plan["build"]
    keys = list(plan["grain_keys"])
    non_dt = [k for k in keys if k != "dt"]
    ks = ", ".join(keys)
    st, en = window["start"], window["end"]
    day_cols = list(b.get("day_columns") or [])
    if not day_cols:
        raise DeveloperError("build.day_columns 为空")
    alias_table = {s["alias"]: s["table"] for s in b.get("sources") or []}
    by_alias: dict[str, list[dict]] = {}
    for d in day_cols:
        by_alias.setdefault(d["alias"], []).append(d)
    for a in by_alias:
        if a not in alias_table:
            raise DeveloperError(f"day_columns 引用未定义 alias：{a!r}")

    joins = list(b.get("joins") or [])
    if joins:
        if not non_dt:
            raise DeveloperError("build.joins 需要除 dt 外的粒度键")
        base = joins[0].get("left")
        if base not in alias_table:
            raise DeveloperError(f"build.joins 基线 alias 未定义：{base!r}")
        if any(j.get("left") != base for j in joins):
            raise DeveloperError("build.joins 仅支持星型/基线扩展（所有 left 必须同一基线 alias）")
        dim_joins = [j for j in joins if j.get("columns") is not None]
        measure_joins = [j for j in joins if j.get("columns") is None]
        if dim_joins:
            return _daily_sql_with_dims(plan, window, base, dim_joins, measure_joins,
                                        alias_table, by_alias, keys, st, en)
        base_days = by_alias.get(base) or []
        base_parts = list(keys) + [_day_expr(d) for d in base_days]
        base_sql = (f"SELECT {', '.join(base_parts)}\nFROM adadm.{_ident_sql(alias_table[base])}\n"
                    f"WHERE dt BETWEEN {_lit(st)} AND {_lit(en)}\nGROUP BY {ks}")
        sel_parts = [f"b.{k}" for k in keys] + [f"b.{d['name']}" for d in base_days]
        join_parts: list[str] = []
        seen_right: set[str] = set()
        idx = 0
        for j in measure_joins:
            idx += 1
            r = j.get("right")
            if r not in alias_table:
                raise DeveloperError(f"build.joins 右表 alias 未定义：{r!r}")
            if r in seen_right:
                raise DeveloperError(f"build.joins 右表 alias 重复：{r!r}")
            seen_right.add(r)
            jkeys = [_ident_sql(k, "join key") for k in (j.get("keys") or [])]
            if not jkeys or "dt" not in jkeys:
                raise DeveloperError(f"build.joins 到 {r} 的 keys 必须包含 dt：{jkeys!r}")
            rdays = by_alias.get(r) or []
            if not rdays:
                raise DeveloperError(f"build.joins 右表 alias {r} 没有 day_columns（无法提供度量）")
            jks = ", ".join(jkeys)
            rparts = list(jkeys) + [_day_expr(d) for d in rdays]
            rsql = (f"SELECT {', '.join(rparts)}\nFROM adadm.{_ident_sql(alias_table[r])}\n"
                    f"WHERE dt BETWEEN {_lit(st)} AND {_lit(en)}\nGROUP BY {jks}")
            on = " AND ".join(f"b.{k} = j{idx}.{k}" for k in jkeys)
            join_parts.append(f"LEFT JOIN (\n{_indent(rsql)}\n) j{idx} ON {on}")
            sel_parts += [f"j{idx}.{d['name']}" for d in rdays]
        idle = [a for a in by_alias if a != base and a not in seen_right]
        if idle:
            raise DeveloperError(f"day_columns 的 alias 未参与 join：{idle}")
        return ("SELECT " + ", ".join(sel_parts) + f"\nFROM (\n{_indent(base_sql)}\n) b\n"
                + "\n".join(join_parts))

    if len(alias_table) == 1:
        alias, table = next(iter(alias_table.items()))
        ds = by_alias.get(alias) or []
        if not ds:
            raise DeveloperError(f"源 alias {alias} 没有 day_columns")
        sel = ", ".join([*keys] + [_day_expr(d) for d in ds])
        return (f"SELECT {sel}\nFROM adadm.{_ident_sql(table)}\n"
                f"WHERE dt BETWEEN {_lit(st)} AND {_lit(en)}\nGROUP BY {ks}")

    # 多源：UNION ALL 合并每个源的单日聚合（同粒度键上各源列并排）
    branches = []
    sem = spec_validate.load_semantics()
    for alias, table in alias_table.items():
        own = by_alias.get(alias)
        if not own:
            raise DeveloperError(f"多源 build 的 alias {alias} 没有 day_columns（无法合并空分支）")
        parts = list(keys)
        for d in day_cols:
            if d["alias"] == alias:
                parts.append(_day_expr(d))
            else:
                tab = sem["tables"][alias_table[d["alias"]]]
                c = next(x for x in tab["columns"] if x["n"] == d["col"])
                parts.append(f"{_cast_null_sql(c.get('type') or 'bigint')} AS {d['name']}")
        branches.append(
            f"SELECT {', '.join(parts)}\nFROM adadm.{_ident_sql(table)}\n"
            f"WHERE dt BETWEEN {_lit(st)} AND {_lit(en)}\nGROUP BY {ks}"
        )
    union_sql = "\nUNION ALL\n".join(branches)
    day_names = [d["name"] for d in day_cols]
    outer = ", ".join([*keys] + [f"SUM({n}) AS {n}" for n in day_names])
    return f"SELECT {outer}\nFROM (\n{_indent(union_sql)}\n) u\nGROUP BY {ks}"


def _build_load_complex(plan: dict, window: dict) -> str:
    """build 计划 → 装载 SQL。

    形态：
      day 层：单源按粒度键聚合；多源 UNION ALL 并排；星型 LEFT JOIN（右表按 join keys 聚合后挂基线，
              不写无声明连接键的 JOIN）；day 列支持 filter（CASE WHEN 聚合）与 agg=max（去重列不硬加）；
      窗口层：SUM(day) OVER (PARTITION BY 非 dt 键 ORDER BY dt ROWS BETWEEN N-1 PRECEDING AND CURRENT ROW)
              （avg 列再 ÷ 天数，日均 = N 日合计 ÷ N）；
      比率层：CAST(num AS DOUBLE) / NULLIF(den, 0)（分母 0 返回 NULL 不报错）；
      最终投影：按冻结 output_columns 顺序输出。
    """
    b = plan["build"]
    keys = list(plan["grain_keys"])
    non_dt = [k for k in keys if k != "dt"]
    day_cols = list(b.get("day_columns") or [])
    day_names = [d["name"] for d in day_cols]
    day_sql = _daily_sql(plan, window)

    wins = list(b.get("window_columns") or [])
    win_names = [w["name"] for w in wins]
    if wins:
        if not non_dt:
            raise DeveloperError("窗口派生需要除 dt 外的粒度键（否则无法按分区滚动）")
        part = ", ".join(non_dt)
        win_parts = []
        for w in wins:
            base = w["base"]
            days = int(w["days"])
            frame = f"ROWS BETWEEN {days - 1} PRECEDING AND CURRENT ROW"
            expr = (f"SUM({base}) OVER (PARTITION BY {part} ORDER BY dt {frame})")
            if w.get("avg"):
                expr = f"({expr} / {days})"
            win_parts.append(f"{expr} AS {w['name']}")
        l1_cols = [*keys, *day_names, *win_parts]
        level1 = (f"SELECT {', '.join(l1_cols)}\n"
                  f"FROM (\n{_indent(day_sql)}\n) d")
        rel_sql, rel_cols = level1, set(keys) | set(day_names) | set(win_names)
    else:
        rel_sql, rel_cols = day_sql, set(keys) | set(day_names)

    ratio_map = {r["name"]: r for r in (b.get("ratio_columns") or [])}
    add_map = {a["name"]: a for a in (b.get("add_columns") or [])}
    proj_parts = []
    for c in plan["columns"]:
        name = c["name"]
        if name in ratio_map:
            r = ratio_map[name]
            proj_parts.append(
                f"CAST({r['num']} AS DOUBLE) / NULLIF({r['den']}, 0) AS {name}")
        elif name in add_map:
            a = add_map[name]
            for t in a.get("terms") or []:
                if t not in rel_cols:
                    raise DeveloperError(f"加法派生列 {name} 的项 {t} 不在 day/window 列中")
            proj_parts.append(f"({' + '.join(a['terms'])}) AS {name}")
        elif name in rel_cols:
            proj_parts.append(name)
        else:
            raise DeveloperError(f"输出列 {name} 在 build 计划里没有来源（既非键/日列/窗口列/比率列/加法列）")
    names = [c["name"] for c in plan["columns"]]
    return (
        f"INSERT INTO {WORK_SCHEMA}.{plan['target']} ({', '.join(names)})\n"
        f"SELECT " + ",\n  ".join(proj_parts) + "\n"
        f"FROM (\n{_indent(rel_sql)}\n) b\n"
    )


def build_load_sql(plan: dict, window: dict) -> str:
    if plan.get("mode") == "build":
        return _build_load_complex(plan, window)
    names = [c["name"] for c in plan["columns"]]
    select_parts = []
    for col in plan["columns"]:
        if col["agg"] == "SUM":
            select_parts.append(f"  SUM({col['name']}) AS {col['name']}")
        else:
            select_parts.append(f"  {col['name']}")
    return (
        f"INSERT INTO {WORK_SCHEMA}.{plan['target']} ({', '.join(names)})\n"
        f"SELECT\n" + ",\n".join(select_parts) + "\n"
        f"FROM adadm.{plan['source']}\n"
        f"WHERE dt BETWEEN '{window['start']}' AND '{window['end']}'\n"
        f"GROUP BY {', '.join(plan['group_cols'])}\n"
    )


# --------------------------------------------------------------------------- #
# LLM 生成（P1-2）：Developer 默认走生成档模型，确定性构建只在测试注入时启用
# --------------------------------------------------------------------------- #
SQLGEN_ENV = "ADQUEST_DEV_MODE"
LLM_MAX_ATTEMPTS = 2
LLM_MAX_TOKENS = 3000


def sqlgen_mode() -> str:
    """生成模式：默认 ``llm``（真调生成档模型）；``ADQUEST_DEV_MODE=deterministic`` 仅测试/离线基线注入。"""
    mode = (os.environ.get(SQLGEN_ENV) or "llm").strip().lower()
    if mode not in ("llm", "deterministic"):
        raise DeveloperError(f"{SQLGEN_ENV} 只认 llm / deterministic，得到 {mode!r}")
    return mode


_GEN_SYSTEM = """你是数仓数据研发（Developer）。只根据给定的冻结规格与建表计划写两条 SQL，输出一个 JSON 对象：
{"ddl_sql": "...", "load_sql": "..."}

硬约束（任一违反都会被静态校验打回，你要按错误清单重写）：
1. ddl_sql：DuckDB 建表语句，建到沙箱工作 schema dev（可带 CREATE SCHEMA IF NOT EXISTS dev;）：
   CREATE TABLE dev.<目标表> (列名 类型, ..., PRIMARY KEY (<粒度键>));
   - 列必须与「建表计划.output_columns」完全一致（名称、类型、一个不多一个不少）；dt 用 VARCHAR；
   - PRIMARY KEY 必须覆盖全部粒度键。
2. load_sql：DuckDB 装载语句：
   INSERT INTO dev.<目标表> (<目标列，按 output_columns 顺序>) SELECT ... FROM adadm.<源表> ...;
3. 只能引用「源表结构」里列出的列；restricted 列只有出现在「已授权受限列」里才可用；PII 永不出现。
4. 必须用 WHERE 把 dt 限定在给定窗口内（8 位 yyyyMMdd 字面量），不许用日期函数。
5. 禁用：QUALIFY、:: 类型转换（用 CAST(x AS type)）、nvl（用 coalesce）、LATERAL VIEW。
6. 建表计划语义：
   - 简单计划（无 build）：输出列里的粒度键与其余键列 GROUP BY，agg=SUM 的列写 SUM(col)；
   - build 计划按声明逐项实现：
     · sources 多张源表 → 各自按粒度和 day_columns 汇总后 UNION ALL（列名/类型对齐）；
     · joins（星型挂载）：先把左表按关联键聚合为子查询（别名 b），每张右表**先按 join keys
       GROUP BY 聚合成子查询 jN**，再 `LEFT JOIN 子查询 jN ON b.k = jN.k AND ...`；
       不要直接 JOIN 原始源表（语义层 join 图只认声明过的连接键，直接连原始表会报 R11_JOIN_KEY）；
     · 维表（dim_*）挂载同理：先把它按连接键 GROUP BY（其余要用到的列用 ANY_VALUE/MAX 带出），
       如 `(SELECT game_id, ANY_VALUE(principle_id) AS principle_id, ANY_VALUE(industry_id)
       AS industry_id FROM adadm.dim_game_df GROUP BY game_id) dj ON s.game_id = dj.game_id`，
       直接 JOIN 维表原始表会报 R12_JOIN_FANOUT；
     · day_columns：按 dt 聚合，agg=sum → SUM(col)、agg=max → MAX(col)、
       agg=count_distinct → COUNT(DISTINCT col)；带 filter 时用 CASE WHEN 条件 THEN col END
       （sum 加 ELSE 0）；
     · window_columns：在 (非 dt 粒度键) 分区、dt 排序的滚动窗口上 SUM(base) OVER (
       PARTITION BY <非dt键> ORDER BY dt ROWS BETWEEN days-1 PRECEDING AND CURRENT ROW)，avg=true 再 ÷ days；
     · ratio_columns：CAST(num AS DOUBLE) / NULLIF(den, 0)；add_columns：terms 逐项相加。
7. 窗口 start/end 已由代码算好，照抄，不许自己改。
只输出 JSON，不要解释文字。"""


def _source_brief(plan: dict, sem: dict) -> str:
    """源表列清单（名 + 类型 + exposure 标记），只给计划里声明的源表。"""
    sources = plan.get("sources") or [plan["source"]]
    lines = []
    for s in sources:
        tab = sem["tables"].get(s) or {}
        cols = []
        for c in tab.get("columns") or []:
            exp = c.get("exposure", "query")
            mark = f"[{exp}]" if exp != "query" else ""
            cols.append(f"{c['n']} {c.get('type', '')}{mark}")
        lines.append(f"- adadm.{s}: " + ", ".join(cols))
    return "\n".join(lines)


def _plan_brief(plan: dict, window: dict) -> dict:
    brief = {
        "target_schema": WORK_SCHEMA,
        "target_table": plan["target"],
        "layer": plan["layer"],
        "grain_keys": plan["grain_keys"],
        "sources": plan.get("sources") or [plan["source"]],
        "output_columns": [
            {"name": c["name"], "type": c["type"], "agg": c.get("agg") or "key"}
            for c in plan["columns"]
        ],
        "window": {"start_dt": window["start"], "end_dt": window["end"],
                   "mode": window.get("mode")},
    }
    if plan.get("mode") == "build":
        brief["build"] = plan["build"]
    return brief


def _llm_messages(plan: dict, window: dict, spec: dict, sem: dict, *,
                  errors: list[str] | None = None,
                  feedback: list[dict] | None = None) -> list[dict]:
    """Developer 只看：冻结规格 + 建表计划 + 源表结构 + 上一轮错误/打回理由（不读对话历史）。"""
    spec_brief = {k: spec.get(k) for k in
                  ("task_id", "target", "source_tables", "metrics", "refresh_range",
                   "build", "output_columns", "restricted_columns") if k in spec}
    spec_brief["business_ask"] = str((spec.get("raw") or {}).get("business_ask") or "")
    parts = [
        "## 冻结规格（唯一依据，不得改口径）\n" + json.dumps(spec_brief, ensure_ascii=False, indent=2),
        "## 建表计划\n" + json.dumps(_plan_brief(plan, window), ensure_ascii=False, indent=2),
        "## 源表结构（只能引用这些列；[restricted]=受限列，[pii]=永不可用）\n" + _source_brief(plan, sem),
        "## 已授权受限列\n" + json.dumps(sorted(spec.get("restricted_columns") or []),
                                    ensure_ascii=False),
    ]
    if feedback:
        fb = [f"- [{r.get('rule')}] {r.get('message')}"
              for r in feedback if isinstance(r, dict) and r.get("message")]
        if fb:
            parts.append("## 上一轮被评审打回的理由（逐条解决后再重写）\n" + "\n".join(fb[:12]))
    if errors:
        parts.append("## 上一轮产物的静态校验错误（逐条修掉后再重写）\n"
                     + "\n".join(f"- {e}" for e in errors[:20]))
    parts.append('输出格式：只输出一个 JSON 对象 {"ddl_sql": "…", "load_sql": "…"}，'
                 '两段完整可执行 SQL，不要额外文字。')
    return [
        {"role": "system", "content": _GEN_SYSTEM},
        {"role": "user", "content": "\n\n".join(parts)},
    ]


def _extract_sql_json(text: str) -> tuple[str, str]:
    raw = str(text or "").strip()
    m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", raw, re.S)
    if m:
        raw = m.group(1)
    else:
        i, j = raw.find("{"), raw.rfind("}")
        if i >= 0 and j > i:
            raw = raw[i:j + 1]
    try:
        doc = json.loads(raw)
    except Exception as exc:  # noqa: BLE001
        raise DeveloperError(f"模型输出不是合法 JSON：{exc}") from exc
    if not isinstance(doc, dict):
        raise DeveloperError("模型输出 JSON 顶层不是对象")
    ddl = doc.get("ddl_sql") or doc.get("ddl")
    load = doc.get("load_sql") or doc.get("load")
    if not (isinstance(ddl, str) and ddl.strip() and isinstance(load, str) and load.strip()):
        raise DeveloperError("模型输出 JSON 缺 ddl_sql / load_sql 字符串")
    return ddl, load


def _llm_usage(reply, model: str) -> dict:
    """与批量对照口径一致的 usage（含 tokens 合计与按 config/models.yaml 单价算的元）。"""
    pt = int(getattr(reply, "prompt_tokens", 0) or 0)
    ct = int(getattr(reply, "completion_tokens", 0) or 0)
    cached = int(getattr(reply, "cached_tokens", 0) or 0)
    cost = 0.0
    try:
        from .batch import _cost_cny  # 单价唯一源（config/models.yaml），延迟导入避免循环
        cost = _cost_cny(pt, ct, cached)
    except Exception:  # noqa: BLE001
        pass
    return {
        "model": getattr(reply, "model", model),
        "prompt_tokens": pt,
        "completion_tokens": ct,
        "cached_tokens": cached,
        "reasoning_tokens": int(getattr(reply, "reasoning_tokens", 0) or 0),
        "latency_ms": int(getattr(reply, "latency_ms", 0) or 0),
        "tokens": pt + ct,
        "cost_cny": cost,
    }


def llm_generate(plan: dict, window: dict, spec: dict, *,
                 errors: list[str] | None = None,
                 feedback: list[dict] | None = None,
                 chat_fn=None, model: str | None = None,
                 max_attempts: int = LLM_MAX_ATTEMPTS,
                 execute_fn=None) -> dict:
    """生成档模型写 ddl.sql + load.sql；静态校验/沙箱执行不过就带着错误清单重写（≤max_attempts 轮）。

    白名单 / 禁方言 / restricted 授权 / 窗口越界 / 命名 / 主键覆盖粒度都由
    ``validate_output`` 兜底；``execute_fn(ddl, load) -> rows`` 传了才在沙箱真跑
    （执行期错误如 BinderException 同样回喂重写）——模型不是判据，校验器与沙箱才是。
    """
    chat_fn = chat_fn or llm.chat
    use_model = model or llm.PRIMARY_MODEL
    if use_model == llm.ESCALATE_MODEL:
        raise DeveloperError(
            f"Developer 禁止使用升级档 {llm.ESCALATE_MODEL}（需用户明确确认；默认用 {llm.PRIMARY_MODEL}）")
    if use_model != llm.PRIMARY_MODEL:
        raise DeveloperError(f"Developer 只许用生成档 {llm.PRIMARY_MODEL}，得到 {use_model}")
    sem = spec_validate.load_semantics()
    errs = list(errors or [])
    log: list[dict] = []
    attempts = max(int(max_attempts), 1)
    for attempt in range(1, attempts + 1):
        messages = _llm_messages(plan, window, spec, sem, errors=errs, feedback=feedback)
        try:
            reply = chat_fn(messages, model=use_model, temperature=0.0,
                            max_tokens=LLM_MAX_TOKENS)
        except llm.NeedsApproval:
            raise
        except Exception as exc:  # noqa: BLE001
            raise DeveloperError(
                f"调用模型失败：{type(exc).__name__}: {exc}") from exc
        usage = _llm_usage(reply, use_model)
        rows = None
        try:
            ddl_sql, load_sql = _extract_sql_json(reply.text)
            errs = validate_output(spec, plan, ddl_sql, load_sql, window)
        except DeveloperError as exc:
            ddl_sql = load_sql = None
            errs = [str(exc)]
        except Exception as exc:  # noqa: BLE001
            ddl_sql = load_sql = None
            errs = [f"{type(exc).__name__}: {exc}"]
        if not errs and execute_fn is not None:
            try:
                rows = int(execute_fn(ddl_sql, load_sql))
            except Exception as exc:  # noqa: BLE001
                errs = [f"[SANDBOX] 沙箱执行失败：{type(exc).__name__}: {exc}"[:400]]
        log.append({"attempt": attempt, "ok": not errs, "errors": errs[:14], "usage": usage})
        if not errs:
            return {"ddl_sql": ddl_sql, "load_sql": load_sql, "generated_by": "llm",
                    "model": usage["model"], "attempts": attempt, "usage": usage,
                    "rows": rows, "log": log, "errors": []}
    raise DeveloperError(
        f"LLM 生成未通过校验/执行（已尝试 {attempts} 轮）：" + "；".join(errs[:8]))


# --------------------------------------------------------------------------- #
# 静态校验（命名 / 方言 / R1–R19）
# --------------------------------------------------------------------------- #
def validate_ddl(spec: dict, plan: dict, ddl_sql: str) -> list[str]:
    errs: list[str] = []
    errs += [f"[DIALECT] {x}" for x in _dialect_lint(ddl_sql)]
    try:
        stmts = [s for s in sqlglot.parse(ddl_sql, read="hive") if s is not None]
    except Exception as e:  # noqa: BLE001
        return errs + [f"[DDL] 无法解析：{str(e).splitlines()[0]}"]
    creates = [s for s in stmts if isinstance(s, exp.Create)]
    other = [s for s in creates if (s.args.get("kind") or "").upper() != "SCHEMA"]
    table_creates = [s for s in other if (s.args.get("kind") or "").upper() == "TABLE"]
    for sc in creates:
        if (sc.args.get("kind") or "").upper() == "SCHEMA":
            node = sc.this
            if not (isinstance(node, exp.Table) and (node.db or node.name or "").lower() == WORK_SCHEMA):
                errs.append(f"[DDL] 只允许 CREATE SCHEMA {WORK_SCHEMA}：{sc.sql()[:60]}")
    if len(other) != 1 or len(table_creates) != 1:
        errs.append("[DDL] 必须有且只有一条 CREATE TABLE（可带 CREATE SCHEMA）")
        return errs
    create = table_creates[0]
    this = create.this
    if isinstance(this, exp.Schema):
        this = this.this
    if not isinstance(this, exp.Table):
        errs.append("[DDL] CREATE TABLE 目标无法解析")
        return errs
    db, table = (this.db or "").lower(), (this.name or "").lower()
    if db != WORK_SCHEMA:
        errs.append(f"[DDL] 建表必须落工作 schema {WORK_SCHEMA}，得到 {db or '<无>'}")
    if table != spec["target"]["table"]:
        errs.append(f"[DDL] 表名与冻结规格不一致：{table} != {spec['target']['table']}")
    _dt_re, layers = _naming_rules()
    if not re.match(r"^(mid|adm|dim)_[a-z0-9_]+(_1d|_ds|_df)$", table):
        errs.append(f"[NAME] 表名不合规（check_naming）：{table}（应 mid_/adm_/dim_ + _1d/_ds/_df）")
    if table.split("_")[0] not in layers:
        errs.append(f"[NAME] 表名前缀不在层集合 {sorted(layers)}：{table}")
    if table.split("_")[0] != spec["target"]["layer"]:
        errs.append(f"[NAME] 表名层前缀与规格 layer={spec['target']['layer']} 不一致：{table}")

    schema = create.this if isinstance(create.this, exp.Schema) else None
    coldefs = [e for e in (schema.expressions if schema is not None else []) if isinstance(e, exp.ColumnDef)]
    col_types = {e.name.lower(): e.kind.sql().upper() if e.kind else "" for e in coldefs}
    if "dt" not in col_types:
        errs.append("[DDL] 缺分区列 dt")
    elif not col_types["dt"].startswith(("VARCHAR", "STRING", "TEXT", "CHAR")):
        errs.append(f"[DDL] 分区列 dt 必须是字符串类型（yyyyMMdd），得到 {col_types['dt']}")
    want_cols = {c["name"] for c in plan["columns"]}
    got_cols = set(col_types)
    extra = got_cols - want_cols
    if extra:
        errs.append(f"[DDL] 出现计划外列：{sorted(extra)}")
    missing = want_cols - got_cols
    if missing:
        errs.append(f"[DDL] 缺少计划内列：{sorted(missing)}")
    # 主键必须覆盖粒度键（保证主键唯一可执行）
    pk = None
    for e in (schema.expressions if schema is not None else []):
        if isinstance(e, exp.PrimaryKey):
            pk = [c.name.lower() for c in e.expressions if hasattr(c, "name") and c.name]
            break
    if pk is None:
        errs.append("[DDL] 缺 PRIMARY KEY 约束（主键唯一须由表约束保证）")
    elif not set(plan["grain_keys"]) <= set(pk):
        errs.append(f"[DDL] 主键 {pk} 未覆盖粒度键 {plan['grain_keys']}")
    return errs


def _extended_schema_and_whitelist(plan: dict, authorized: set[str] | None = None) -> tuple[dict, dict]:
    """把目标表临时登记进 schema / 白名单，供 R1–R19 校验建表 SQL 引用目标表。

    ``build/whitelist.json`` 只收 exposure=query 列；devagent 冻结规格可通过 ``restricted_columns``
    显式授权受限列（能算数、不点名）。这类列 R4 由 ``allowed_restricted`` 放行，但 R3 的列白名单
    原本没有它们 —— 带别名前缀的 SQL（`s0.pay_amt`）或派生表里的无前缀列（`principle_name`）
    会被误报「不在该表白名单」（2026-12-17 会话 N261217_dda9 实测）。这里把规格授权、且确实存在于
    源表 schema 的受限列补进对应表白名单（仅 devagent 校验用，不改 build/whitelist.json）。
    """
    schema = copy.deepcopy(load_schema(ROOT))
    schema["tables"].append({
        "name": plan["target"],
        "cn": f"{plan['target']}（沙箱目标表）",
        "layer": plan["layer"],
        "expose": True,
        "grain": " × ".join(plan["grain_keys"]),
        "unique_keys": [plan["grain_keys"]],
        "columns": [
            {"n": c["name"], "cn": c["cn"], "type": c["type"].lower(),
             "additive": True}
            for c in plan["columns"]
        ],
    })
    wl = copy.deepcopy(json.loads((ROOT / "build" / "whitelist.json").read_text(encoding="utf-8")))
    if plan["target"] not in wl["allowed_tables"]:
        wl["allowed_tables"].append(plan["target"])
    target_cols = [c["name"] for c in plan["columns"]]
    if plan["target"] in wl.get("tables", {}):
        # 自回刷任务（C4）目标表与源表同名：白名单取「源表全部可查列 ∪ 目标输出列」，
        # 不能直接覆盖掉源表列，否则合法写法 `c.ad_cost_1d` 会被 R3 误报不在白名单。
        merged = list(wl["tables"][plan["target"]])
        merged += [c for c in target_cols if c not in merged]
        wl["tables"][plan["target"]] = merged
    else:
        wl["tables"][plan["target"]] = target_cols
    authorized = set(authorized or ())
    if authorized and isinstance(wl.get("tables"), dict):
        for tab in schema["tables"]:
            tname = tab.get("name")
            if tname not in wl["tables"]:
                continue
            cols = {c.get("n") for c in (tab.get("columns") or [])}
            extra = [c for c in sorted(authorized) if c in cols]
            if not extra:
                continue
            cur = list(wl["tables"].get(tname) or [])
            cur += [c for c in extra if c not in cur]
            wl["tables"][tname] = cur
    return schema, wl


def validate_load_sql(spec: dict, plan: dict, load_sql: str, window: dict) -> list[str]:
    authorized = set(spec.get("restricted_columns") or [])
    schema, wl = _extended_schema_and_whitelist(plan, authorized)
    res = check_sql(
        load_sql, schema, whitelist=wl,
        question=spec["raw"]["business_ask"],
        window=(window["start"], window["end"]),
        allowed_restricted=authorized,
        allowed_schemas={WORK_SCHEMA},
    )
    errs = [f"[{v.code}] {v.msg}" for v in res.violations]
    errs += [f"[DIALECT] {x}" for x in _dialect_lint(load_sql)]
    return errs


def validate_output(spec: dict, plan: dict, ddl_sql: str, load_sql: str, window: dict) -> list[str]:
    return validate_ddl(spec, plan, ddl_sql) + validate_load_sql(spec, plan, load_sql, window)


def repair_once(sql: str, violations: list[str]) -> str | None:
    """有错先修一轮：只修确定性方言写法（nvl→coalesce、`col::type`→CAST）。

    窗口越界 / 命名 / 语义错误不自动改——静默改日期或表名是在掩盖错误。修不动返回 None。
    """
    if not violations:
        return None
    fixed = re.sub(r"\bnvl\s*\(", "coalesce(", sql, flags=re.I)
    fixed = re.sub(r"([A-Za-z_][\w.]*)::([A-Za-z_][\w()]*)", r"CAST(\1 AS \2)", fixed)
    return fixed if fixed != sql else None


# --------------------------------------------------------------------------- #
# 主流程
# --------------------------------------------------------------------------- #
def _split_statements(script: str) -> list[str]:
    return [s.strip() for s in script.split(";") if s.strip()]


def run_spec(spec: dict, *, run_id: str | None = None,
             runs_dir: Path | str | None = None,
             feedback: list[dict] | None = None,
             chat_fn=None) -> dict:
    """对一份已冻结（已校验）的 spec 跑 Developer 闭环。

    ``feedback`` 只带上一轮被打回的理由（最新一轮的 reasons，不读整段历史）；
    LLM 生成把 feedback 与上一轮校验错误一起喂给下一轮重写；
    ``chat_fn`` 仅供单测注入假模型（默认 ``llm.chat``）。
    """
    errs = spec_validate.validate_spec(spec)
    if errs:
        raise DeveloperError("spec 不合规：" + "；".join(errs[:5]))
    plan = plan_build(spec)
    rid = run_id or f"stage3_{spec['task_id']}"
    sandbox = Sandbox(rid, runs_dir=runs_dir,
                      allowed_restricted=set(spec.get("restricted_columns") or []))
    span_sources = plan.get("sources") or [plan["source"]]
    sem = spec_validate.load_semantics()
    dated_sources = []
    for src in span_sources:
        tab = sem["tables"].get(src) or {}
        if any(c["n"] == "dt" for c in tab.get("columns", [])):
            dated_sources.append(src)
    if not dated_sources:
        raise DeveloperError(f"源表均不含 dt 分区列，无法确定回刷窗口：{span_sources}")
    span_mins, span_maxs = [], []
    for src in dated_sources:
        row = sandbox.execute_sql(
            f"SELECT MIN(dt) AS min_dt, MAX(dt) AS max_dt FROM adadm.{src}"
        )["rows"][0]
        if not row[0] or not row[1]:
            raise DeveloperError(f"源表 adadm.{src} 无数据，无法确定回刷窗口")
        span_mins.append(str(row[0]))
        span_maxs.append(str(row[1]))
    span = (min(span_mins), max(span_maxs))
    # 传真实分区清单：last_n 才能取「末 N 个真实分区」，而不是减 N-1 个日历日
    window = resolve_window(spec["refresh_range"], (str(span[0]), str(span[1])),
                            partitions=recent_partitions(
                                lambda q: sandbox.execute_sql(q)["rows"], dated_sources))
    context = retrieve_context(spec)

    # P1-2：默认真调生成档模型写 SQL（校验/执行不过带错误清单重写）；确定性构建只在显式注入时启用
    mode = sqlgen_mode()
    repaired = False
    if mode == "llm":
        sandbox.close()  # 让出 work.duckdb：每轮由新 Sandbox 从底库重拷一份干净副本
        holder: dict = {}

        def _execute(ddl_try: str, load_try: str) -> int:
            sb = Sandbox(rid, runs_dir=runs_dir,
                         allowed_restricted=set(spec.get("restricted_columns") or []))
            try:
                for stmt in _split_statements(ddl_try):
                    sb.execute_sql(stmt)
                sb.execute_sql(load_try)
                n = int(sb.execute_sql(
                    f"SELECT COUNT(*) AS n FROM {WORK_SCHEMA}.{plan['target']}"
                )["rows"][0][0])
                if not n:
                    raise DeveloperError(f"建表成功但装载 0 行：{plan['target']}")
            except Exception:
                sb.close()
                raise
            holder["sandbox"] = sb
            return n

        gen_res = llm_generate(plan, window, spec, feedback=feedback, chat_fn=chat_fn,
                               execute_fn=_execute)
        sandbox = holder["sandbox"]
        ddl_sql, load_sql = gen_res["ddl_sql"], gen_res["load_sql"]
        rows = int(gen_res["rows"])
        sandbox.write_file("ddl.sql", ddl_sql)
        sandbox.write_file("load.sql", load_sql)
        generation = {"generated_by": "llm", "model": gen_res["model"],
                      "attempts": gen_res["attempts"], "usage": gen_res["usage"]}
    else:
        ddl_sql = build_ddl(plan)
        load_sql = build_load_sql(plan, window)
        violations = validate_output(spec, plan, ddl_sql, load_sql, window)
        if violations:
            fixed = repair_once(load_sql, violations)
            if fixed is not None:
                violations = validate_output(spec, plan, ddl_sql, fixed, window)
                repaired = True
                load_sql = fixed
        if violations:
            raise DeveloperError("静态校验未通过：" + "；".join(violations[:8]))
        generation = {"generated_by": "deterministic"}
        sandbox.write_file("ddl.sql", ddl_sql)
        sandbox.write_file("load.sql", load_sql)
        for stmt in _split_statements(ddl_sql):
            sandbox.execute_sql(stmt)
        sandbox.execute_sql(load_sql)
        rows = sandbox.execute_sql(
            f"SELECT COUNT(*) AS n FROM {WORK_SCHEMA}.{plan['target']}")["rows"][0][0]
        if not rows:
            raise DeveloperError(f"建表成功但装载 0 行：{plan['target']}")
        rows = int(rows)

    return {
        "task_id": spec["task_id"],
        "run_id": rid,
        "run_dir": str(sandbox.run_dir),
        "work_db": str(sandbox.work_db),
        "files": {"ddl": "ddl.sql", "load": "load.sql"},
        "ddl_sql": ddl_sql,
        "load_sql": load_sql,
        "window": window,
        "rows": int(rows),
        "generation": generation,
        "usage": generation.get("usage"),
        "validation": {"ok": True, "violations": [], "repaired": repaired},
        "context": context,
        "feedback": list(feedback or []),
        "feedback_used": bool(feedback),
    }


def run_frozen(task_id: str, specs_dir: Path | str | None = None, *,
               run_id: str | None = None, runs_dir: Path | str | None = None,
               feedback: list[dict] | None = None) -> dict:
    """下游入口：只从冻结目录读（manifest sha256 校验），草稿/被改文件一律拒绝。"""
    specs = Path(specs_dir) if specs_dir else analyst.DEFAULT_OUT
    spec = analyst.load_frozen(task_id, specs)
    return run_spec(spec, run_id=run_id, runs_dir=runs_dir, feedback=feedback)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Developer：冻结 spec → DDL + SQL → 静态校验 → 沙箱执行")
    ap.add_argument("--task", required=True, help="任务 ID（如 A1）")
    ap.add_argument("--specs", default=str(analyst.DEFAULT_OUT), help="冻结规格目录")
    ap.add_argument("--run-id", default=None)
    ap.add_argument("--runs-dir", default=None)
    args = ap.parse_args(argv)
    try:
        res = run_frozen(args.task, args.specs, run_id=args.run_id, runs_dir=args.runs_dir)
    except (DeveloperError, analyst.SpecError) as e:
        print(f"FAIL {e}")
        return 1
    print(json.dumps({
        "task_id": res["task_id"], "run_id": res["run_id"],
        "files": res["files"], "window": res["window"], "rows": res["rows"],
        "validation": res["validation"], "context_backend": res["context"]["backend"],
        "context_units": [u["unit"] for u in res["context"]["units"]],
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
