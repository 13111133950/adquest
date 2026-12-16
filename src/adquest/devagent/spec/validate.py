#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""任务规格 spec.json 校验器（阶段 1）。

判据先行：规格契约不冻结，后面每个 Agent 都会把歧义往下传；而「冻结」不能只是一句话——
本文件把 spec.schema.json 的字段约束 + 与语义层 / 任务集的对照写成可执行断言，
任一条不满足即拒绝推进（validate_spec 返回非空错误列表）：

  1. 字段齐全且无多余字段（required / additionalProperties: false）
  2. 表名命名合规（mid_/adm_/dim_ 前缀 + _1d/_ds/_df 后缀）且与目标层一致
  3. 引用的上游表必须存在于 semantic/tables.yaml
  4. 指标引用只允许 semantic/metrics.yaml 已收录的指标名；C 类新增指标须标 new: true 并同步语义层
  5. refresh_range 形状合法（full / last_n / range）且与任务集缺省规则一致
  6. restricted_columns 只能列真 real 的 restricted 列（PII 永不允许出现）
  7. 与 eval/tasks.yaml 对照：task_id 存在、raw 原文一致、目标表 / 粒度 / 回刷一致
  8. mapping（原话 → 语义层）里的 target 必须能在语义层查到

用法：python -m adquest.devagent.spec.validate <spec.json> [...]
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[4]
SEMANTIC = ROOT / "semantic"
TASKS = Path(__file__).resolve().parents[1] / "eval" / "tasks.yaml"

SCHEMA_VERSION = "1"
TASK_ID_RE = re.compile(r"^(?:[A-D][1-5]|N\d{6}_[a-z0-9]{4})$")
NEW_TASK_RE = re.compile(r"^N\d{6}_[a-z0-9]{4}$")
TABLE_RE = re.compile(r"^(mid|adm|dim)_[a-z0-9_]+(_1d|_ds|_df)$")
LAYERS = {"mid", "adm", "dim"}
DT_RE = re.compile(r"^\d{8}$")

TOP_KEYS = {
    "schema_version", "task_id", "raw", "target", "partition", "source_tables",
    "joins", "metrics", "output_columns", "refresh_range", "restricted_columns",
    "acceptance", "mapping", "build",
}
REQUIRED_TOP = {"schema_version", "task_id", "raw", "target", "refresh_range", "acceptance"}


def load_semantics() -> dict:
    """从 semantic/{tables,metrics}.yaml 建校验所需的索引（每次现读，保持单一真相源）。"""
    t = yaml.safe_load((SEMANTIC / "tables.yaml").read_text(encoding="utf-8"))
    m = yaml.safe_load((SEMANTIC / "metrics.yaml").read_text(encoding="utf-8"))
    tables = {}
    query_cols, restricted_cols, pii_cols = set(), set(), set()
    field_type = {}
    field_cn = {}
    for tab in t["tables"]:
        tables[tab["name"]] = tab
        for c in tab["columns"]:
            n = c["n"]
            field_type[(tab["name"], n)] = c.get("type", "")
            field_type.setdefault(n, c.get("type", ""))
            field_cn[n] = c.get("cn", "")
            lv = c.get("exposure", "query")
            (restricted_cols if lv == "restricted" else pii_cols if lv == "pii" else query_cols).add(n)
    metrics = {x["name"]: x for x in m["metrics"]}
    return {
        "tables": tables,
        "metrics": metrics,
        "query_cols": query_cols,
        "restricted_cols": restricted_cols,
        "pii_cols": pii_cols,
        "field_type": field_type,
        "field_cn": field_cn,
    }


def load_tasks() -> dict:
    """tasks.yaml 的 entries 以 id 为键（缺失时返回空，便于独立校验单份 spec）。"""
    path = TASKS
    if not path.exists():
        return {}
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return {e["id"]: e for e in data.get("entries", [])}


def _is_nonempty_str(v) -> bool:
    return isinstance(v, str) and bool(v.strip())


def _refresh_of_task(entry: dict) -> dict | None:
    rr = entry.get("refresh_range")
    if rr == "full":
        return {"mode": "full"}
    if isinstance(rr, dict):
        return dict(rr)
    return None


def validate_spec(spec, *, sem: dict | None = None, tasks: dict | None = None) -> list[str]:
    """返回错误列表，空表示通过。"""
    if not isinstance(spec, dict):
        return ["spec 不是 JSON 对象"]
    sem = sem or load_semantics()
    tasks = tasks if tasks is not None else load_tasks()
    errs: list[str] = []

    # ---- 顶层字段 ----
    extra = set(spec) - TOP_KEYS
    if extra:
        errs.append(f"顶层出现未定义字段：{sorted(extra)}")
    missing = REQUIRED_TOP - set(spec)
    if missing:
        errs.append(f"缺必填字段：{sorted(missing)}")
        return errs  # 缺核心字段后面对照无意义

    if spec.get("schema_version") != SCHEMA_VERSION:
        errs.append(f"schema_version 必须为 '1'，得到 {spec.get('schema_version')!r}")

    tid = spec.get("task_id")
    if not isinstance(tid, str) or not TASK_ID_RE.match(tid):
        errs.append(f"task_id 不合规：{tid!r}（应匹配 ^[A-D][1-5]$ 或新需求 N<yymmdd>_<4位hex>）")
        tid = None

    # ---- raw ----
    raw = spec.get("raw")
    if not isinstance(raw, dict):
        errs.append("raw 必须是对象")
    else:
        if set(raw) - {"business_ask", "source"}:
            errs.append(f"raw 出现未定义字段：{sorted(set(raw) - {'business_ask', 'source'})}")
        for k in ("business_ask", "source"):
            if not _is_nonempty_str(raw.get(k)):
                errs.append(f"raw.{k} 必须是非空字符串")

    # ---- target ----
    target = spec.get("target")
    layer = None
    if not isinstance(target, dict):
        errs.append("target 必须是对象")
    else:
        if set(target) - {"layer", "table", "grain"}:
            errs.append(f"target 出现未定义字段：{sorted(set(target) - {'layer', 'table', 'grain'})}")
        layer = target.get("layer")
        table = target.get("table")
        if layer not in LAYERS:
            errs.append(f"target.layer 非法：{layer!r}（应 {'/'.join(sorted(LAYERS))}）")
        if not isinstance(table, str) or not TABLE_RE.match(table):
            errs.append(f"target.table 命名不合规：{table!r}（应 (mid|adm|dim)_xxx_1d|_ds|_df）")
        elif layer in LAYERS and not table.startswith(layer + "_"):
            errs.append(f"target.table 前缀与层不一致：layer={layer} table={table}")
        if not _is_nonempty_str(target.get("grain")):
            errs.append("target.grain 必须是非空字符串")

    # ---- partition ----
    part = spec.get("partition")
    if part is not None:
        if not isinstance(part, dict):
            errs.append("partition 必须是对象")
        else:
            if set(part) - {"column", "format"}:
                errs.append(f"partition 出现未定义字段：{sorted(set(part) - {'column', 'format'})}")
            if part.get("column") != "dt":
                errs.append(f"partition.column 必须是 dt，得到 {part.get('column')!r}")
            if part.get("format") != "yyyyMMdd":
                errs.append(f"partition.format 必须是 yyyyMMdd，得到 {part.get('format')!r}")

    # ---- source_tables ----
    st = spec.get("source_tables")
    if st is not None:
        if not isinstance(st, list) or not all(isinstance(x, str) for x in st):
            errs.append("source_tables 必须是字符串数组")
        else:
            miss = [x for x in st if x not in sem["tables"]]
            if miss:
                errs.append(f"source_tables 引用了语义层不存在的表：{miss}")

    # ---- joins ----
    joins = spec.get("joins")
    if joins is not None:
        if not isinstance(joins, list):
            errs.append("joins 必须是数组")
        else:
            for i, j in enumerate(joins):
                if not isinstance(j, dict) or set(j) != {"left", "right", "on"}:
                    errs.append(f"joins[{i}] 必须且只能有 left/right/on")
                elif not all(_is_nonempty_str(j.get(k)) for k in ("left", "right", "on")):
                    errs.append(f"joins[{i}] 的 left/right/on 必须是非空字符串")

    # ---- metrics ----
    category = None
    if tid and tid in tasks:
        category = tasks[tid].get("category")
    metric_items = spec.get("metrics")
    new_metric_names: set[str] = set()
    if metric_items is not None:
        if not isinstance(metric_items, list):
            errs.append("metrics 必须是数组")
        else:
            for i, m in enumerate(metric_items):
                if not isinstance(m, dict):
                    errs.append(f"metrics[{i}] 必须是对象")
                    continue
                bad_keys = set(m) - {"name", "window", "new"}
                if bad_keys:
                    errs.append(f"metrics[{i}] 出现未定义字段：{sorted(bad_keys)}")
                name = m.get("name")
                if not _is_nonempty_str(name):
                    errs.append(f"metrics[{i}].name 必须是非空字符串")
                    continue
                if m.get("new") is True:
                    if category != "C":
                        errs.append(f"metrics[{i}]：只有 C 类新增指标任务允许 new: true（当前任务类别 {category}）")
                    if name in sem["metrics"]:
                        errs.append(f"metrics[{i}]：{name} 已存在于 metrics.yaml，不应标 new: true")
                    new_metric_names.add(name)
                elif name not in sem["metrics"]:
                    errs.append(f"metrics[{i}]：指标 {name!r} 不在 semantic/metrics.yaml 已收录指标里")
                if "window" in m and not _is_nonempty_str(m.get("window")):
                    errs.append(f"metrics[{i}].window 必须是非空字符串")
                if "new" in m and not isinstance(m.get("new"), bool):
                    errs.append(f"metrics[{i}].new 必须是布尔值")

    # ---- output_columns ----
    ocs = spec.get("output_columns")
    if ocs is not None:
        if not isinstance(ocs, list):
            errs.append("output_columns 必须是数组")
        else:
            for i, c in enumerate(ocs):
                if not isinstance(c, dict) or not {"name", "type"} <= set(c):
                    errs.append(f"output_columns[{i}] 必须包含 name/type")
                    continue
                if set(c) - {"name", "type", "cn", "note"}:
                    errs.append(f"output_columns[{i}] 出现未定义字段")
                if not _is_nonempty_str(c.get("name")) or not _is_nonempty_str(c.get("type")):
                    errs.append(f"output_columns[{i}] name/type 必须是非空字符串")

    # ---- refresh_range ----
    rr = spec.get("refresh_range")
    if not isinstance(rr, dict):
        errs.append("refresh_range 必须是对象")
    else:
        if set(rr) - {"mode", "n", "start_dt", "end_dt"}:
            errs.append(f"refresh_range 出现未定义字段：{sorted(set(rr) - {'mode', 'n', 'start_dt', 'end_dt'})}")
        mode = rr.get("mode")
        if mode not in {"full", "last_n", "range"}:
            errs.append(f"refresh_range.mode 非法：{mode!r}")
        elif mode == "full":
            if set(rr) - {"mode"}:
                errs.append("refresh_range mode=full 时不应带 n/start_dt/end_dt")
        elif mode == "last_n":
            n = rr.get("n")
            if not isinstance(n, int) or isinstance(n, bool) or n < 1:
                errs.append(f"refresh_range mode=last_n 需要正整数 n，得到 {n!r}")
            if "start_dt" in rr or "end_dt" in rr:
                errs.append("refresh_range mode=last_n 不应带 start_dt/end_dt")
        elif mode == "range":
            sd, ed = rr.get("start_dt"), rr.get("end_dt")
            if not (isinstance(sd, str) and DT_RE.match(sd)):
                errs.append(f"refresh_range mode=range 需要 8 位 start_dt，得到 {sd!r}")
            if not (isinstance(ed, str) and DT_RE.match(ed)):
                errs.append(f"refresh_range mode=range 需要 8 位 end_dt，得到 {ed!r}")
            if isinstance(sd, str) and isinstance(ed, str) and DT_RE.match(sd) and DT_RE.match(ed) and sd > ed:
                errs.append(f"refresh_range start_dt 晚于 end_dt：{sd} > {ed}")
            if "n" in rr:
                errs.append("refresh_range mode=range 不应带 n")

    # ---- restricted_columns ----
    rcols = spec.get("restricted_columns")
    if rcols is not None:
        if not isinstance(rcols, list) or not all(isinstance(x, str) for x in rcols):
            errs.append("restricted_columns 必须是字符串数组")
        else:
            for x in rcols:
                if x in sem["pii_cols"]:
                    errs.append(f"restricted_columns 出现 PII 列：{x}（PII 永不允许进 DDL / SQL）")
                elif x not in sem["restricted_cols"]:
                    errs.append(f"restricted_columns 里的 {x!r} 不是语义层声明的 restricted 列")

    # ---- acceptance ----
    acc = spec.get("acceptance")
    if not isinstance(acc, list) or not acc:
        errs.append("acceptance 必须是非空数组")
    else:
        for i, x in enumerate(acc):
            if not _is_nonempty_str(x):
                errs.append(f"acceptance[{i}] 必须是非空字符串")

    # ---- mapping ----
    mp = spec.get("mapping")
    if mp is not None:
        if not isinstance(mp, list):
            errs.append("mapping 必须是数组")
        else:
            for i, x in enumerate(mp):
                if not isinstance(x, dict) or set(x) != {"term", "kind", "target"}:
                    errs.append(f"mapping[{i}] 必须且只能有 term/kind/target")
                    continue
                if x.get("kind") not in {"table", "field", "metric"}:
                    errs.append(f"mapping[{i}].kind 非法：{x.get('kind')!r}")
                    continue
                tgt = x.get("target")
                if x["kind"] == "table" and tgt not in sem["tables"]:
                    errs.append(f"mapping[{i}] 指向不存在的表：{tgt!r}")
                elif x["kind"] == "field" and tgt not in sem["query_cols"]:
                    errs.append(f"mapping[{i}] 指向不存在或不可查询的字段：{tgt!r}")
                elif x["kind"] == "metric" and tgt not in sem["metrics"]:
                    errs.append(f"mapping[{i}] 指向不存在的指标：{tgt!r}")
                if not _is_nonempty_str(x.get("term")):
                    errs.append(f"mapping[{i}].term 必须是非空字符串")

    # ---- build（阶段 3 扩展：可选构建计划）----
    build = spec.get("build")
    if build is not None:
        errs.extend(_validate_build(spec, sem, build))

    # ---- 与任务集 tasks.yaml 对照 ----
    if tid and tid in tasks:
        task = tasks[tid]
        if isinstance(raw, dict) and _is_nonempty_str(task.get("raw")) and raw.get("business_ask") != task["raw"]:
            errs.append(f"raw.business_ask 与 tasks.yaml[{tid}].raw 不一致（原文留档必须逐字可回溯）")
        if isinstance(target, dict):
            want_table = task.get("target_table")
            if isinstance(want_table, str) and TABLE_RE.match(want_table) and target.get("table") != want_table:
                errs.append(f"target.table 与 tasks.yaml[{tid}] 不一致：{target.get('table')!r} != {want_table!r}")
            if _is_nonempty_str(task.get("target_grain")) and target.get("grain") != task["target_grain"]:
                errs.append(f"target.grain 与 tasks.yaml[{tid}] 不一致：{target.get('grain')!r} != {task['target_grain']!r}")
        if isinstance(st, list) and task.get("source_tables") is not None and st != task["source_tables"]:
            errs.append(f"source_tables 与 tasks.yaml[{tid}] 不一致：{st} != {task['source_tables']}")
        want_rr = _refresh_of_task(task)
        if want_rr is not None and isinstance(rr, dict):
            if {k: v for k, v in rr.items()} != want_rr:
                errs.append(f"refresh_range 与 tasks.yaml[{tid}] 不一致：{rr} != {want_rr}")
    elif tid and tasks and not NEW_TASK_RE.match(tid):
        errs.append(f"task_id {tid} 不在 tasks.yaml 里")

    return errs


def _validate_build(spec: dict, sem: dict, build) -> list[str]:
    """build 构建计划：多源合并 / 滚动窗口 / 比率与加法派生 / 星型与维表 join。只做结构 + 语义层对照，不猜列。"""
    errs: list[str] = []
    if not isinstance(build, dict):
        return ["build 必须是对象"]
    allowed = {"sources", "joins", "day_columns", "window_columns", "ratio_columns",
               "add_columns", "reconcile_columns", "output_columns"}
    extra = set(build) - allowed
    if extra:
        errs.append(f"build 出现未定义字段：{sorted(extra)}")
    required = {"sources", "day_columns", "output_columns"}
    miss = required - set(build)
    if miss:
        return errs + [f"build 缺必填字段：{sorted(miss)}"]

    grain = [x.strip() for x in re.split(r"\s*×\s*|\s+[xX]\s+", str((spec.get("target") or {}).get("grain") or "")) if x.strip()]
    st = set(spec.get("source_tables") or [])
    auth_restricted = set(spec.get("restricted_columns") or [])

    # sources
    aliases: dict[str, str] = {}
    sources = build.get("sources")
    if not isinstance(sources, list) or not sources:
        errs.append("build.sources 必须是非空数组")
        sources = []
    for i, src in enumerate(sources):
        if not isinstance(src, dict) or set(src) != {"alias", "table"}:
            errs.append(f"build.sources[{i}] 必须且只能有 alias/table")
            continue
        alias, table = src.get("alias"), src.get("table")
        if not _is_nonempty_str(alias) or not _is_nonempty_str(table):
            errs.append(f"build.sources[{i}] alias/table 必须非空")
            continue
        if alias in aliases:
            errs.append(f"build.sources alias 重复：{alias}")
        aliases[alias] = table
        if table not in sem["tables"]:
            errs.append(f"build.sources[{i}] 表不在语义层：{table!r}")
        elif table not in st:
            errs.append(f"build.sources[{i}] 表 {table} 未在 source_tables 声明")

    # joins（可选）：
    #   · 带 columns → 维表 join（按右表唯一键连接，把列带入基线；不放大行数；右表无 dt 时 keys 不带 dt）
    #   · 不带 columns → 度量星型 join（右表先按 keys 聚合再挂回基线；keys ⊆ 粒度键且包含 dt）
    joins = build.get("joins")
    join_entries: list[dict] = []
    if joins is not None:
        if not isinstance(joins, list):
            errs.append("build.joins 必须是数组")
        else:
            for i, j in enumerate(joins):
                if not isinstance(j, dict) or not {"left", "right", "keys"} <= set(j) or set(j) - {"left", "right", "keys", "how", "columns"}:
                    errs.append(f"build.joins[{i}] 字段非法（只允许 left/right/keys/how/columns）")
                    continue
                if j.get("left") not in aliases or j.get("right") not in aliases:
                    errs.append(f"build.joins[{i}] 引用了未定义 alias：{j.get('left')!r}/{j.get('right')!r}")
                    continue
                keys = j.get("keys")
                if not isinstance(keys, list) or not keys or not all(_is_nonempty_str(k) for k in keys):
                    errs.append(f"build.joins[{i}].keys 必须是非空字符串数组：{keys!r}")
                    continue
                if "how" in j and j.get("how") not in {"full", "left"}:
                    errs.append(f"build.joins[{i}].how 非法：{j.get('how')!r}")
                cols = j.get("columns")
                is_dim = cols is not None
                if is_dim and (not isinstance(cols, list) or not cols
                               or not all(_is_nonempty_str(c) for c in cols)):
                    errs.append(f"build.joins[{i}].columns 必须是非空字符串数组")
                    continue
                join_entries.append({"idx": i, "left": j.get("left"), "right": j.get("right"),
                                     "keys": list(keys), "columns": list(cols) if is_dim else None})
            if join_entries:
                base_alias = join_entries[0].get("left")
                rights = [j.get("right") for j in join_entries]
                if any(j.get("left") != base_alias for j in join_entries):
                    errs.append(f"build.joins 仅支持星型/基线扩展：所有 left 必须同一基线 alias（{base_alias}）")
                if len(set(rights)) != len(rights):
                    errs.append(f"build.joins 右表 alias 重复：{rights}")
                idle = [a for a in aliases if a != base_alias and a not in rights]
                if idle:
                    errs.append(f"build.sources 的 alias 未参与 join（既非基线也非右表）：{idle}")
                base_table = aliases.get(base_alias)
                available: set[str] = set()
                if base_table in sem["tables"]:
                    available = {c["n"] for c in sem["tables"][base_table]["columns"]}
                saw_measure = False
                for j in join_entries:
                    i = j["idx"]
                    r, rtable, keys, cols = j["right"], aliases.get(j["right"]), j["keys"], j["columns"]
                    is_dim = cols is not None
                    if is_dim:
                        if saw_measure:
                            errs.append(f"build.joins[{i}] 维表 join 必须排在度量 join 之前")
                    else:
                        saw_measure = True
                    miss_left = [k for k in keys if k not in available]
                    if miss_left:
                        errs.append(f"build.joins[{i}].keys {miss_left} 在基线表/已带入列中不存在")
                    if rtable not in sem["tables"]:
                        continue
                    rcols = {c["n"]: c for c in sem["tables"][rtable]["columns"]}
                    miss_right = [k for k in keys if k not in rcols]
                    if miss_right:
                        errs.append(f"build.joins[{i}] 右表 {rtable} 缺 join 键 {miss_right}")
                    if is_dim:
                        for c in cols:
                            cm = rcols.get(c)
                            if cm is None:
                                errs.append(f"build.joins[{i}] 带入列 {c} 不在右表 {rtable}")
                            elif cm.get("exposure") == "pii":
                                errs.append(f"build.joins[{i}] 带入 PII 列永不允许：{c}")
                            elif cm.get("exposure") == "restricted" and c not in auth_restricted:
                                errs.append(f"build.joins[{i}] 带入 restricted 列 {c} 未在 restricted_columns 授权")
                        uks = sem["tables"][rtable].get("unique_keys") or []
                        if uks and not any(set(uk) <= set(keys) for uk in uks):
                            errs.append(f"build.joins[{i}] 维表 join 右表 {rtable} 未被 keys 覆盖唯一键（可能放大行数）")
                        if "dt" in rcols and "dt" not in keys:
                            errs.append(f"build.joins[{i}] 维表 join 右表 {rtable} 含 dt 分区列，keys 必须包含 dt")
                    else:
                        if not set(keys) <= set(grain):
                            errs.append(f"build.joins[{i}].keys 必须是粒度键的子集：{keys!r}")
                        if "dt" in rcols and "dt" not in keys:
                            errs.append(f"build.joins[{i}].keys 到 {r} 必须包含 dt")
                    if cols:
                        available |= set(cols)
                if base_table in sem["tables"]:
                    miss_grain = [k for k in grain if k not in available]
                    if miss_grain:
                        errs.append(f"build.joins 基线表/维表带入列缺粒度键 {miss_grain}")
    if not join_entries:
        # 无 join：每个源都要有全部粒度键（UNION ALL 合并）
        for i, src in enumerate(sources):
            if not isinstance(src, dict):
                continue
            table = src.get("table")
            if table in sem["tables"]:
                tcols = {c["n"] for c in sem["tables"][table]["columns"]}
                missing_grain = [k for k in grain if k not in tcols]
                if missing_grain:
                    errs.append(f"build.sources[{i}] 表 {table} 缺粒度键 {missing_grain}")

    # day_columns
    day_names: list[str] = []
    day_cols = build.get("day_columns")
    if not isinstance(day_cols, list) or not day_cols:
        errs.append("build.day_columns 必须是非空数组")
        day_cols = []
    for i, d in enumerate(day_cols):
        if not isinstance(d, dict) or not {"name", "alias", "col"} <= set(d) or set(d) - {"name", "alias", "col", "filter", "agg"}:
            errs.append(f"build.day_columns[{i}] 字段非法（必须含 name/alias/col，可选 filter/agg）")
            continue
        name, alias, col = d.get("name"), d.get("alias"), d.get("col")
        if not all(_is_nonempty_str(x) for x in (name, alias, col)):
            errs.append(f"build.day_columns[{i}] name/alias/col 必须非空")
            continue
        if name in day_names or name in grain:
            errs.append(f"build.day_columns[{i}] 名字重复或与粒度键冲突：{name}")
        day_names.append(name)
        agg = d.get("agg", "sum")
        if agg not in {"sum", "max", "count_distinct"}:
            errs.append(f"build.day_columns[{i}].agg 只允许 sum/max/count_distinct：{agg!r}")
        table = aliases.get(alias)
        if table is None:
            errs.append(f"build.day_columns[{i}] alias 未定义：{alias!r}")
            continue
        if table in sem["tables"]:
            cols = {c["n"]: c for c in sem["tables"][table]["columns"]}
            c = cols.get(col)
            if c is None:
                errs.append(f"build.day_columns[{i}] 列 {col} 不在表 {table}")
            else:
                if c.get("exposure") == "pii":
                    errs.append(f"build.day_columns[{i}] PII 列永不允许：{col}")
                elif c.get("exposure") == "restricted" and col not in auth_restricted:
                    errs.append(f"build.day_columns[{i}] restricted 列 {col} 未在 restricted_columns 授权")
            flt = d.get("filter")
            if flt is not None:
                if not isinstance(flt, dict) or not flt or not all(
                        _is_nonempty_str(k) and _is_nonempty_str(v) for k, v in flt.items()):
                    errs.append(f"build.day_columns[{i}].filter 必须是非空对象（列名 → 字符串字面量）")
                else:
                    for k, v in flt.items():
                        fc = cols.get(k)
                        if fc is None:
                            errs.append(f"build.day_columns[{i}].filter 列 {k} 不在表 {table}")
                        elif fc.get("exposure") == "pii":
                            errs.append(f"build.day_columns[{i}].filter 不允许用 PII 列：{k}")

    # window_columns
    win_names: list[str] = []
    wins = build.get("window_columns") or []
    if not isinstance(wins, list):
        errs.append("build.window_columns 必须是数组")
        wins = []
    for i, w in enumerate(wins):
        if not isinstance(w, dict) or not {"name", "base", "days"} <= set(w) or set(w) - {"name", "base", "days", "avg"}:
            errs.append(f"build.window_columns[{i}] 字段非法（只允许 name/base/days/avg）")
            continue
        name, base, days = w.get("name"), w.get("base"), w.get("days")
        if not (_is_nonempty_str(name) and _is_nonempty_str(base)):
            errs.append(f"build.window_columns[{i}] name/base 必须非空")
            continue
        if name in win_names or name in day_names or name in grain:
            errs.append(f"build.window_columns[{i}] 名字重复：{name}")
        win_names.append(name)
        if base not in day_names:
            errs.append(f"build.window_columns[{i}].base 必须引用 day_columns：{base!r}")
        if not isinstance(days, int) or isinstance(days, bool) or days < 1:
            errs.append(f"build.window_columns[{i}].days 必须是 ≥1 的整数：{days!r}")
        if "avg" in w and not isinstance(w.get("avg"), bool):
            errs.append(f"build.window_columns[{i}].avg 必须是布尔值")

    # ratio_columns
    ratio_names: list[str] = []
    ratios = build.get("ratio_columns") or []
    if not isinstance(ratios, list):
        errs.append("build.ratio_columns 必须是数组")
        ratios = []
    available = set(day_names) | set(win_names)
    for i, r in enumerate(ratios):
        if not isinstance(r, dict) or set(r) != {"name", "num", "den"}:
            errs.append(f"build.ratio_columns[{i}] 必须且只能有 name/num/den")
            continue
        name, num, den = r.get("name"), r.get("num"), r.get("den")
        if not all(_is_nonempty_str(x) for x in (name, num, den)):
            errs.append(f"build.ratio_columns[{i}] name/num/den 必须非空")
            continue
        if name in ratio_names or name in available or name in grain:
            errs.append(f"build.ratio_columns[{i}] 名字重复：{name}")
        ratio_names.append(name)
        for label, ref in (("num", num), ("den", den)):
            if ref not in available:
                errs.append(f"build.ratio_columns[{i}].{label} 必须引用 day/window 列：{ref!r}")
            elif label == "num" and ref in win_names and any(
                    w.get("name") == ref and w.get("avg") for w in wins if isinstance(w, dict)):
                errs.append(f"build.ratio_columns[{i}].num 不应引用 avg 列：{ref!r}")

    # add_columns（加法派生：IAA + IAP 等分侧过滤聚合后相加）
    add_names: list[str] = []
    adds = build.get("add_columns") or []
    if not isinstance(adds, list):
        errs.append("build.add_columns 必须是数组")
        adds = []
    for i, a in enumerate(adds):
        if not isinstance(a, dict) or set(a) != {"name", "terms"}:
            errs.append(f"build.add_columns[{i}] 必须且只能有 name/terms")
            continue
        name, terms = a.get("name"), a.get("terms")
        if not _is_nonempty_str(name) or not isinstance(terms, list) or not terms \
                or not all(_is_nonempty_str(t) for t in terms):
            errs.append(f"build.add_columns[{i}] name/terms 必须非空")
            continue
        if name in add_names or name in available or name in ratio_names or name in grain:
            errs.append(f"build.add_columns[{i}] 名字重复：{name}")
        add_names.append(name)
        for t in terms:
            if t not in available:
                errs.append(f"build.add_columns[{i}].terms 必须引用 day/window 列：{t!r}")

    # output_columns
    outs = build.get("output_columns")
    if not isinstance(outs, list) or not outs or not all(_is_nonempty_str(x) for x in outs):
        errs.append("build.output_columns 必须是非空字符串数组")
    else:
        if len(set(outs)) != len(outs):
            errs.append("build.output_columns 出现重复列名")
        unknown = [x for x in outs if x not in grain and x not in available
                   and x not in ratio_names and x not in add_names]
        if unknown:
            errs.append(f"build.output_columns 出现未定义列：{unknown}")
        miss_keys = [k for k in grain if k not in outs]
        if miss_keys:
            errs.append(f"build.output_columns 缺粒度键：{miss_keys}")
        ocs = spec.get("output_columns")
        if isinstance(ocs, list):
            actual = [c.get("name") for c in ocs if isinstance(c, dict)]
            if actual != outs:
                errs.append(f"spec.output_columns 与 build.output_columns 不一致：{actual} != {outs}")

    # reconcile_columns（显式对账声明：与参考表按 keys 比对，report=差异只报告不拦 / zero=必须 0 差异）
    recs = build.get("reconcile_columns") or []
    if not isinstance(recs, list):
        errs.append("build.reconcile_columns 必须是数组")
        recs = []
    out_names = set(outs) if isinstance(outs, list) else set()
    for i, r in enumerate(recs):
        if not isinstance(r, dict) or not {"name", "table", "col", "keys"} <= set(r) \
                or set(r) - {"name", "table", "col", "keys", "mode"}:
            errs.append(f"build.reconcile_columns[{i}] 字段非法（需 name/table/col/keys，可选 mode）")
            continue
        name, table, col, keys = r.get("name"), r.get("table"), r.get("col"), r.get("keys")
        mode = r.get("mode", "report")
        if not all(_is_nonempty_str(x) for x in (name, table, col)):
            errs.append(f"build.reconcile_columns[{i}] name/table/col 必须非空")
            continue
        if mode not in {"report", "zero"}:
            errs.append(f"build.reconcile_columns[{i}].mode 非法：{mode!r}")
        if name not in out_names:
            errs.append(f"build.reconcile_columns[{i}].name 必须是 build 输出列：{name!r}")
        if not isinstance(keys, list) or not keys or not all(_is_nonempty_str(k) for k in keys):
            errs.append(f"build.reconcile_columns[{i}].keys 必须是非空字符串数组")
            continue
        if table not in sem["tables"]:
            errs.append(f"build.reconcile_columns[{i}] 对账表不在语义层：{table!r}")
            continue
        tcols = {c["n"] for c in sem["tables"][table]["columns"]}
        if col not in tcols:
            errs.append(f"build.reconcile_columns[{i}] 列 {col} 不在表 {table}")
        bad_keys = [k for k in keys if k not in tcols or k not in grain]
        if bad_keys:
            errs.append(f"build.reconcile_columns[{i}].keys 必须是目标粒度键且在对账表中：{bad_keys}")
    return errs


def validate_file(path: Path, *, sem: dict | None = None, tasks: dict | None = None) -> list[str]:
    try:
        spec = json.loads(path.read_text(encoding="utf-8"))
    except Exception as e:  # noqa: BLE001
        return [f"JSON 解析失败：{e}"]
    return validate_spec(spec, sem=sem, tasks=tasks)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="校验任务规格 spec.json")
    ap.add_argument("paths", nargs="*", type=Path)
    args = ap.parse_args(argv)
    if not args.paths:
        print("用法：python -m adquest.devagent.spec.validate <spec.json> [...]")
        return 2
    sem, tasks = load_semantics(), load_tasks()
    bad = 0
    for p in args.paths:
        errs = validate_file(p, sem=sem, tasks=tasks)
        if errs:
            bad += 1
            print(f"FAIL {p}")
            for e in errs:
                print("  -", e)
        else:
            print(f"PASS {p}")
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
