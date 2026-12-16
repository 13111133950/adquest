#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Reviewer（阶段 5）：规则层 + rubric 接口 → verdict.json（pass / reject + 理由）。

边界：只评审产物（冻结 spec + ddl.sql / load.sql + tests.yaml + Tester report.json），
不看 Developer 对话、不改 SQL、不执行写操作。能用程序断言的一律走确定性规则，
rubric 只留给「语义是否满足需求」一项（见 ``rubric.py``，裁判异族 + 换序双判）。

七类规则（全部可判 pass/fail，violations 带 code / message / evidence）：
  1. naming        表名合规（mid_/adm_/dim_ + _1d/_ds/_df）、层前缀与规格一致、列名合法不重复
  2. dialect       禁用方言（QUALIFY / nvl / :: / 日期函数等）与不可解析 SQL
  3. write_scope   写只落工作 schema dev；DDL = CREATE SCHEMA dev + CREATE TABLE dev.<target>；
                   装载 = 单条 INSERT INTO dev.<target>；禁 DROP/ALTER/UPDATE/DELETE 与写 adadm
  4. scan_volume   装载 SQL 必须有完整 dt 区间过滤（分区裁剪），并估算扫描行数 ≤ 预算
  5. permission    PII 列永不出现；restricted 列须在冻结 spec.restricted_columns 显式授权；
                    含 restricted 列的表禁 SELECT *；未暴露表不可读
  6. lineage       只引用规格内源表（不缺不多）、库名全限定；目标表只能是 dev.<target>
  7. test_coverage 固定判据逐字未改且 mutable=false、全部有 covered_by；Tester report 通过、
                    失败数 0、sql_sha256 与当前 ddl/load 一致（防拿着旧报告放行）

用法：
    python -m adquest.devagent.reviewer --task A1 --run-dir runs/stage3_A1 \\
        --tests-dir build/devagent/tests --specs-dir build/devagent/specs
    python -m adquest.devagent.reviewer --task A1 --run-dir runs/stage5_A1/attempts/a0 \\
        --report runs/stage5_A1/attempts/a0/tester_report.json --out runs/stage5_A1/verdict.json
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path

import duckdb
import sqlglot
import yaml
from sqlglot import exp

from .sandbox import BASE_DB, WORK_SCHEMA
from .spec import analyst, validate as spec_validate

ROOT = Path(__file__).resolve().parents[3]
READONLY_SCHEMA = "adadm"
DEFAULT_SCAN_BUDGET = 200_000

RULES = ("naming", "dialect", "write_scope", "scan_volume",
         "permission", "lineage", "test_coverage")

NAME_TABLE_RE = re.compile(r"^(mid|adm|dim)_[a-z0-9_]+(_1d|_ds|_df)$")
IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
DATE8_RE = re.compile(r"^\d{8}$")

WRITE_NODES = tuple(
    getattr(exp, name) for name in
    ("Insert", "Update", "Delete", "Drop", "Alter", "Create")
    if hasattr(exp, name)
)
CMP_NODES = tuple(
    getattr(exp, name) for name in ("EQ", "GT", "GTE", "LT", "LTE")
    if hasattr(exp, name)
)


class ReviewerError(Exception):
    """评审前置条件不满足（spec / 报告读不到、无法解析等）。"""


# --------------------------------------------------------------------------- #
# 工具
# --------------------------------------------------------------------------- #
def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _violation(code: str, message: str, **evidence) -> dict:
    return {"code": code, "message": message,
            "evidence": {k: v for k, v in evidence.items() if v not in (None, "", [], {})}}


def _parse(sql: str, label: str) -> list:
    if not isinstance(sql, str) or not sql.strip():
        raise ReviewerError(f"{label} 为空")
    try:
        stmts = [s for s in sqlglot.parse(sql, read="hive") if s is not None]
    except Exception as e:  # noqa: BLE001
        raise ReviewerError(f"{label} 无法解析：{str(e).splitlines()[0]}") from e
    if not stmts:
        raise ReviewerError(f"{label} 无有效语句")
    return stmts


def _parse_safe(sql: str, label: str) -> tuple[list | None, dict | None]:
    try:
        return _parse(sql, label), None
    except ReviewerError as e:
        return None, _violation("PARSE_ERROR", str(e))


def _dialect_lint(sql: str) -> list[str]:
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    try:
        from scripts.check_dialect import lint  # type: ignore
        return list(lint(sql))
    except Exception:  # noqa: BLE001
        return []


def _table_parts(node) -> tuple[str, str]:
    """exp.Table → (db, name) 小写；无则空串。"""
    if not isinstance(node, exp.Table):
        return "", ""
    return ((node.db or "").lower(), (node.name or "").lower())


def _create_table_node(create):
    this = create.this
    if isinstance(this, exp.Schema):
        this = this.this
    return this if isinstance(this, exp.Table) else None


def _target_of_insert(stmt):
    node = stmt.this
    if isinstance(node, exp.Schema):
        node = node.this
    return node if isinstance(node, exp.Table) else None


def _literal(node) -> str | None:
    if isinstance(node, exp.Literal):
        return str(node.this)
    if isinstance(node, exp.Cast) and isinstance(node.this, exp.Literal):
        return str(node.this.this)
    return None


def _exposure() -> dict:
    """从语义层实时读：暴露表 / 隐藏表 / PII 列 / restricted 列 / 含 restricted 的表。"""
    sem = spec_validate.load_semantics()
    tables = sem["tables"].values() if isinstance(sem["tables"], dict) else sem["tables"]
    exposed: set[str] = set()
    hidden: set[str] = set()
    pii: set[str] = set()
    restricted: set[str] = set()
    restricted_tables: set[str] = set()
    for t in tables:
        name = t["name"].lower()
        if t.get("expose", True):
            exposed.add(name)
        else:
            hidden.add(name)
        for c in t["columns"]:
            exposure = c.get("exposure", "query")
            cname = c["n"].lower()
            if exposure == "pii":
                pii.add(cname)
            elif exposure == "restricted":
                restricted.add(cname)
                restricted_tables.add(name)
    return {"sem": sem, "exposed": exposed, "hidden": hidden, "pii": pii,
            "restricted": restricted, "restricted_tables": restricted_tables}


# --------------------------------------------------------------------------- #
# 七类确定性规则：每个函数返回 (violations, detail)
# --------------------------------------------------------------------------- #
def _rule_naming(spec: dict, ctx: dict) -> tuple[list[dict], dict]:
    errs: list[dict] = []
    stmts, perr = _parse_safe(ctx["ddl_sql"], "ddl.sql")
    if perr:
        return [perr], {}
    creates = [s for s in stmts if isinstance(s, exp.Create)
               and (s.args.get("kind") or "").upper() == "TABLE"]
    if len(creates) != 1:
        return [_violation("NAME_TABLE", f"DDL 必须有且只有一条 CREATE TABLE，得到 {len(creates)}")], {}
    tbl_node = _create_table_node(creates[0])
    if tbl_node is None:
        return [_violation("NAME_TABLE", "CREATE TABLE 目标表无法解析")], {}
    db, table = _table_parts(tbl_node)
    target = spec["target"]["table"].lower()
    layer = spec["target"]["layer"].lower()
    if db != WORK_SCHEMA:
        errs.append(_violation("NAME_SCHEMA", f"目标表必须落工作 schema {WORK_SCHEMA}，得到 {db or '<无>'}",
                               table=f"{db}.{table}" if db else table))
    if table != target:
        errs.append(_violation("NAME_TARGET", f"表名与冻结规格不一致：{table} != {target}",
                               actual=table, expected=target))
    if not NAME_TABLE_RE.match(table):
        errs.append(_violation("NAME_TABLE", f"表名不合规（应 mid_/adm_/dim_ + _1d/_ds/_df）：{table}",
                               table=table))
    if table and table.split("_")[0] not in ("mid", "adm", "dim"):
        errs.append(_violation("NAME_LAYER", f"表名前缀不在层集合 mid/adm/dim：{table}", table=table))
    if table and table.split("_")[0] != layer:
        errs.append(_violation("NAME_LAYER", f"表名层前缀与规格 layer={layer} 不一致：{table}",
                               table=table, expected_layer=layer))

    schema = creates[0].this if isinstance(creates[0].this, exp.Schema) else None
    columns = [e.name.lower() for e in (schema.expressions if schema is not None else [])
               if isinstance(e, exp.ColumnDef) and e.name]
    for col in columns:
        if not IDENT_RE.match(col):
            errs.append(_violation("NAME_COLUMN", f"列名非法：{col}", column=col))
    dups = sorted({c for c in columns if columns.count(c) > 1})
    if dups:
        errs.append(_violation("NAME_COLUMN", f"列名重复：{dups}", columns=dups))
    return errs, {"table": f"{db}.{table}", "columns": columns}


def _rule_dialect(spec: dict, ctx: dict) -> tuple[list[dict], dict]:
    errs: list[dict] = []
    total_hits = 0
    for label in ("ddl_sql", "load_sql"):
        sql = ctx[label]
        hits = _dialect_lint(sql)
        total_hits += len(hits)
        for h in hits:
            errs.append(_violation("DIALECT_BANNED", f"{label}: {h}", source=label))
        _, perr = _parse_safe(sql, label)
        if perr:
            errs.append(perr)
    return errs, {"banned_hits": total_hits}


def _rule_write_scope(spec: dict, ctx: dict) -> tuple[list[dict], dict]:
    errs: list[dict] = []
    target = spec["target"]["table"].lower()
    ddl_stmts, perr = _parse_safe(ctx["ddl_sql"], "ddl.sql")
    if perr:
        errs.append(perr)
        ddl_stmts = []
    load_stmts, perr = _parse_safe(ctx["load_sql"], "load.sql")
    if perr:
        errs.append(perr)
        load_stmts = []

    # ---- DDL：只许 CREATE SCHEMA dev + CREATE TABLE dev.<target> ----
    ddl_tables: list[str] = []
    for st in ddl_stmts:
        if not isinstance(st, exp.Create):
            errs.append(_violation("WRITE_FORBIDDEN",
                                   f"DDL 只允许 CREATE SCHEMA/TABLE，出现 {type(st).__name__}：{st.sql()[:80]}",
                                   statement=st.sql()[:120]))
            continue
        kind = (st.args.get("kind") or "").upper()
        if kind == "SCHEMA":
            node = st.this
            schema_name = (node.db or node.name or "").lower() if isinstance(node, exp.Table) else ""
            if schema_name != WORK_SCHEMA:
                errs.append(_violation("WRITE_SCHEMA", f"只允许 CREATE SCHEMA {WORK_SCHEMA}，得到 {schema_name or st.sql()[:60]}",
                                       schema=schema_name))
        elif kind == "TABLE":
            tbl = _create_table_node(st)
            db, name = _table_parts(tbl) if tbl is not None else ("", "")
            if db != WORK_SCHEMA:
                errs.append(_violation("WRITE_SCHEMA",
                                       f"建表必须落工作 schema {WORK_SCHEMA}：{db or '<无>'}.{name}",
                                       schema=db, table=name))
            elif name != target:
                errs.append(_violation("WRITE_TARGET", f"建表目标必须是 {target}，得到 {name}",
                                       actual=name, expected=target))
            ddl_tables.append(f"{db}.{name}")
        else:
            errs.append(_violation("WRITE_FORBIDDEN", f"DDL 不允许 CREATE {kind or '?'}：{st.sql()[:80]}",
                                   statement=st.sql()[:120]))

    # ---- 装载：单条 INSERT INTO dev.<target>，不许其它写语句 / 写 adadm ----
    insert_targets: list[str] = []
    if len(load_stmts) != 1 or not isinstance(load_stmts[0], exp.Insert):
        kinds = [type(s).__name__ for s in load_stmts]
        errs.append(_violation("WRITE_FORBIDDEN",
                               f"装载必须是单条 INSERT INTO {WORK_SCHEMA}.{target}，得到 {kinds}",
                               statements=kinds))
    else:
        ins = load_stmts[0]
        tbl = _target_of_insert(ins)
        if tbl is None:
            errs.append(_violation("WRITE_TARGET", "INSERT 目标表无法解析"))
        else:
            db, name = _table_parts(tbl)
            if db != WORK_SCHEMA:
                errs.append(_violation("WRITE_SCHEMA",
                                       f"写入必须落工作 schema {WORK_SCHEMA}：{db or '<无>'}.{name}（adadm 只读）",
                                       schema=db, table=name))
            elif name != target:
                errs.append(_violation("WRITE_TARGET", f"写入目标必须是 {target}，得到 {name}",
                                       actual=name, expected=target))
            insert_targets.append(f"{db}.{name}")
        # INSERT 内部再嵌写节点（CTE 里藏 DROP/UPDATE 等）一律拒
        for node in ins.find_all(*WRITE_NODES):
            if node is ins:
                continue
            errs.append(_violation("WRITE_FORBIDDEN",
                                   f"装载语句内嵌写操作 {type(node).__name__}：{node.sql()[:80]}",
                                   statement=node.sql()[:120]))
            break

    return errs, {"ddl_tables": ddl_tables, "insert_targets": insert_targets,
                  "expected_target": f"{WORK_SCHEMA}.{target}"}


def _dt_bounds(stmts: list) -> tuple[str | None, str | None, bool]:
    """从 AST 抽取 dt 区间：返回 (lo, hi, has_dt_predicate)。"""
    lo: str | None = None
    hi: str | None = None
    has_pred = False

    def _upd(low: str | None, high: str | None):
        nonlocal lo, hi
        if low:
            lo = low if lo is None or low > lo else lo
        if high:
            hi = high if hi is None or high < hi else hi

    def _is_dt(node) -> bool:
        return isinstance(node, exp.Column) and (node.name or "").lower() == "dt"

    for st in stmts:
        for node in st.find_all(exp.Between):
            if not _is_dt(node.this):
                continue
            lv = _literal(node.args.get("low"))
            hv = _literal(node.args.get("high"))
            if lv or hv:
                has_pred = True
                _upd(lv, hv)
        for node in st.find_all(*CMP_NODES):
            left, right = node.this, node.expression
            dt_left, dt_right = _is_dt(left), _is_dt(right)
            if not (dt_left or dt_right):
                continue
            if dt_left and dt_right:
                continue
            lit = _literal(right if dt_left else left)
            if not lit:
                continue
            has_pred = True
            name = type(node).__name__
            if name == "EQ":
                _upd(lit, lit)
            elif name == "GT":
                # dt > lit：下界取字面量即可（估算偏保守）
                _upd(lit, None)
            elif name == "GTE":
                _upd(lit, None)
            elif name == "LT":
                _upd(None, lit)
            elif name == "LTE":
                _upd(None, lit)
        for node in st.find_all(exp.In):
            if not _is_dt(node.this):
                continue
            vals = [_literal(x) for x in (node.expressions or [])]
            vals = [v for v in vals if v]
            if vals:
                has_pred = True
                _upd(min(vals), max(vals))
    return lo, hi, has_pred


def _rule_scan_volume(spec: dict, ctx: dict) -> tuple[list[dict], dict]:
    errs: list[dict] = []
    stmts, perr = _parse_safe(ctx["load_sql"], "load.sql")
    if perr:
        return [perr], {}
    sources: set[str] = set()
    for st in stmts:
        for t in st.find_all(exp.Table):
            db, name = _table_parts(t)
            if db == READONLY_SCHEMA and name:
                sources.add(name)
    if not sources:
        return [_violation("SCAN_NO_SOURCE", "装载 SQL 未引用任何 adadm 源表")], {}

    lo, hi, has_pred = _dt_bounds(stmts)
    bounded = bool(has_pred and lo and hi and DATE8_RE.match(lo) and DATE8_RE.match(hi))
    if not has_pred:
        errs.append(_violation("SCAN_UNBOUNDED",
                               "装载 SQL 缺 dt 分区过滤（整表扫描 / 无法做分区裁剪）",
                               sources=sorted(sources)))
    elif not bounded:
        bad_vals = [v for v in (lo, hi) if v and not DATE8_RE.match(v)]
        if bad_vals:
            errs.append(_violation("SCAN_DT_INVALID",
                                   f"dt 边界必须是 8 位 yyyyMMdd：{bad_vals}", values=bad_vals))
        else:
            errs.append(_violation("SCAN_UNBOUNDED",
                                   f"dt 过滤缺少完整起止边界（lo={lo}, hi={hi}），无法确认分区上限",
                                   lo=lo, hi=hi))

    rows_by_table: dict[str, int] = {}
    total_scanned = 0
    base_db = Path(ctx.get("base_db") or BASE_DB)
    sem_tables = ((ctx.get("exposure") or {}).get("sem") or {}).get("tables") or {}
    if isinstance(sem_tables, list):
        sem_tables = {t.get("name"): t for t in sem_tables}
    if base_db.exists():
        con = duckdb.connect(str(base_db), read_only=True)
        try:
            for name in sorted(sources):
                try:
                    cols = {c.get("n") for c in (sem_tables.get(name) or {}).get("columns") or []}
                    if bounded and "dt" in cols:
                        n = con.execute(
                            f"SELECT COUNT(*) FROM {READONLY_SCHEMA}.{name} "
                            f"WHERE dt BETWEEN ? AND ?", [lo, hi]).fetchone()[0]
                    else:
                        # 无 dt 的维表按整表行数计入（不按 dt 过滤）
                        n = con.execute(
                            f"SELECT COUNT(*) FROM {READONLY_SCHEMA}.{name}").fetchone()[0]
                except Exception as e:  # noqa: BLE001
                    errs.append(_violation("SCAN_TABLE_MISSING",
                                           f"源表 {READONLY_SCHEMA}.{name} 无法统计扫描量：{str(e).splitlines()[0]}",
                                           table=name))
                    continue
                rows_by_table[name] = int(n)
                total_scanned += int(n)
        finally:
            con.close()
    budget = int(ctx.get("scan_budget") or DEFAULT_SCAN_BUDGET)
    if total_scanned > budget:
        errs.append(_violation("SCAN_BUDGET_EXCEEDED",
                               f"预计扫描 {total_scanned} 行超过预算 {budget} 行",
                               scanned_rows=total_scanned, budget=budget,
                               rows_by_table=rows_by_table))
    return errs, {
        "bounded": bounded,
        "window": [lo, hi] if (lo or hi) else None,
        "rows_by_table": rows_by_table,
        "scanned_rows": total_scanned,
        "budget": budget,
    }


def _rule_permission(spec: dict, ctx: dict) -> tuple[list[dict], dict]:
    errs: list[dict] = []
    pol = ctx["exposure"]
    pii, restricted = pol["pii"], pol["restricted"]
    restricted_tables = pol["restricted_tables"]
    hidden = pol["hidden"]
    authorized = {str(x).lower() for x in (spec.get("restricted_columns") or [])}
    used_restricted: set[str] = set()

    for label in ("ddl_sql", "load_sql"):
        stmts, perr = _parse_safe(ctx[label], label)
        if perr:
            errs.append(perr)
            continue
        for st in stmts:
            for t in st.find_all(exp.Table):
                db, name = _table_parts(t)
                if db == READONLY_SCHEMA and (name in hidden or name not in pol["exposed"]):
                    errs.append(_violation("PERMISSION_HIDDEN_TABLE",
                                           f"表 {READONLY_SCHEMA}.{name} 未暴露，禁止读取",
                                           table=name))
            for c in st.find_all(exp.Column):
                cname = (c.name or "").lower()
                if not cname:
                    continue
                if cname in pii:
                    errs.append(_violation("PERMISSION_PII",
                                           f"PII 列禁止出现在 SQL：{cname}（永久拒绝）",
                                           column=cname, source=label))
                elif cname in restricted:
                    used_restricted.add(cname)
                    if cname not in authorized:
                        errs.append(_violation("PERMISSION_RESTRICTED_UNAUTHORIZED",
                                               f"restricted 列未授权：{cname}（须在冻结规格 restricted_columns 显式授权）",
                                               column=cname, source=label))
            for sel in st.find_all(exp.Select):
                has_star = any(
                    isinstance(e, exp.Star)
                    or (isinstance(e, exp.Column) and isinstance(e.this, exp.Star))
                    for e in (sel.expressions or [])
                )
                if not has_star:
                    continue
                for t in sel.find_all(exp.Table):
                    db, name = _table_parts(t)
                    if db == READONLY_SCHEMA and name in restricted_tables:
                        errs.append(_violation("PERMISSION_STAR_RESTRICTED",
                                               f"表 {name} 含 restricted 列，禁止 SELECT *，必须显式列列名",
                                               table=name, source=label))
    return errs, {
        "authorized_restricted": sorted(authorized),
        "used_restricted": sorted(used_restricted),
        "pii_hits": len({e.get("evidence", {}).get("column") for e in errs
                         if e.get("code") == "PERMISSION_PII"} - {None}),
    }


def _rule_lineage(spec: dict, ctx: dict) -> tuple[list[dict], dict]:
    errs: list[dict] = []
    expected = {str(x).lower() for x in (spec.get("source_tables") or [])}
    target = spec["target"]["table"].lower()
    referenced: set[str] = set()
    target_refs: set[str] = set()
    unqualified: list[str] = []
    unknown_schema: list[str] = []

    def _scan(sql: str, label: str):
        stmts, perr = _parse_safe(sql, label)
        if perr:
            errs.append(perr)
            return
        for st in stmts:
            for t in st.find_all(exp.Table):
                db, name = _table_parts(t)
                if not db:
                    unqualified.append(name or t.sql())
                    continue
                if db == READONLY_SCHEMA:
                    if name:
                        referenced.add(name)
                elif db == WORK_SCHEMA:
                    if name:
                        target_refs.add(name)
                else:
                    unknown_schema.append(f"{db}.{name}")

    _scan(ctx["ddl_sql"], "ddl.sql")
    _scan(ctx["load_sql"], "load.sql")

    extra = sorted(referenced - expected)
    missing = sorted(expected - referenced)
    if extra:
        errs.append(_violation("LINEAGE_EXTRA_TABLE",
                               f"引用了规格外源表：{extra}（只许 {sorted(expected)}）",
                               extra=extra, expected=sorted(expected)))
    if missing:
        errs.append(_violation("LINEAGE_MISSING_SOURCE",
                               f"规格内源表未引用：{missing}（要求 {sorted(expected)}）",
                               missing=missing, expected=sorted(expected)))
    if unqualified:
        errs.append(_violation("LINEAGE_UNQUALIFIED",
                               f"表引用必须带库名前缀：{sorted(set(unqualified))}",
                               tables=sorted(set(unqualified))))
    if unknown_schema:
        errs.append(_violation("LINEAGE_UNKNOWN_SCHEMA",
                               f"引用了未知 / 越界库名：{sorted(set(unknown_schema))}",
                               tables=sorted(set(unknown_schema))))
    extra_targets = sorted(target_refs - {target})
    if target not in target_refs:
        errs.append(_violation("LINEAGE_TARGET_MISSING",
                               f"产物未引用目标表 {WORK_SCHEMA}.{target}", target=target))
    if extra_targets:
        errs.append(_violation("LINEAGE_EXTRA_TARGET",
                               f"引用了规格外目标表：{extra_targets}", extra=extra_targets))
    return errs, {
        "expected_sources": sorted(expected),
        "referenced_sources": sorted(referenced),
        "extra": extra,
        "missing": missing,
        "target_table": f"{WORK_SCHEMA}.{target}",
    }


def _rule_test_coverage(spec: dict, ctx: dict) -> tuple[list[dict], dict]:
    errs: list[dict] = []
    tests = ctx.get("tests")
    report = ctx.get("report")
    acceptance = [str(x) for x in (spec.get("acceptance") or [])]
    detail: dict = {"criteria_total": len(acceptance), "covered": [], "manual": []}

    if not isinstance(tests, dict):
        errs.append(_violation("TEST_COVERAGE_MISSING", "缺少 tests.yaml（无法核对测试覆盖）"))
        return errs, detail

    # ---- tests.yaml：固定判据逐字未改、mutable=false、全部有 covered_by ----
    fixed = tests.get("fixed_criteria")
    if not isinstance(fixed, list) or not fixed:
        errs.append(_violation("TEST_CRITERIA_MISSING", "tests.yaml 缺 fixed_criteria"))
        fixed = []
    else:
        texts = [str(f.get("text", "")) for f in fixed]
        if texts != acceptance:
            errs.append(_violation("TEST_CRITERIA_MUTATED",
                                   "fixed_criteria 未逐字对应冻结规格 acceptance（可能被改写 / 增删）",
                                   expected=acceptance, actual=texts))
        for f in fixed:
            fid = f.get("id", "?")
            if f.get("mutable") is not False:
                errs.append(_violation("TEST_CRITERIA_MUTABLE",
                                       f"固定判据 {fid} 必须 mutable=false，得到 {f.get('mutable')!r}",
                                       criterion=fid))
    case_ids = {str(c.get("id")) for c in (tests.get("cases") or []) if c.get("id")}
    covered_ids: set[str] = set()
    for f in fixed:
        fid = str(f.get("id", "?"))
        covers = [str(x) for x in (f.get("covered_by") or [])]
        missing_cases = [x for x in covers if x not in case_ids]
        status = f.get("status")
        if not covers:
            detail["manual"].append(fid)
            errs.append(_violation("TEST_COVERAGE_MANUAL",
                                   f"固定判据 {fid} 没有自动用例覆盖（status={status or 'manual'}）",
                                   criterion=fid, text=f.get("text", "")))
        elif missing_cases:
            errs.append(_violation("TEST_COVERAGE_DANGLING",
                                   f"固定判据 {fid} 的 covered_by 引用了不存在的用例：{missing_cases}",
                                   criterion=fid, missing=missing_cases))
        elif status != "covered":
            detail["manual"].append(fid)
            errs.append(_violation("TEST_COVERAGE_MANUAL",
                                   f"固定判据 {fid} 标为 {status!r} 而非 covered",
                                   criterion=fid))
        else:
            covered_ids.add(fid)
    detail["covered"] = sorted(covered_ids)

    # ---- Tester report：通过、失败 0、与当前 SQL 同 sha（防旧报告）----
    if not isinstance(report, dict):
        errs.append(_violation("TEST_REPORT_MISSING", "缺少 Tester report.json"))
        return errs, detail

    if report.get("task_id") != spec.get("task_id"):
        errs.append(_violation("TEST_REPORT_TASK_MISMATCH",
                               f"report.task_id={report.get('task_id')!r} 与任务 {spec.get('task_id')} 不一致",
                               actual=report.get("task_id")))
    if report.get("verdict") != "pass":
        errs.append(_violation("TEST_REPORT_FAILED",
                               f"Tester verdict={report.get('verdict')!r}，未通过",
                               verdict=report.get("verdict")))
    if report.get("exec_error"):
        errs.append(_violation("TEST_EXEC_ERROR",
                               f"Tester 执行错误：{report.get('exec_error')}",
                               exec_error=report.get("exec_error")))
    summary = report.get("summary") or {}
    failed = int(summary.get("failed") or 0)
    total = int(summary.get("total") or 0)
    passed = int(summary.get("passed") or 0)
    if failed != 0:
        failed_cases = [c.get("id") for c in (report.get("cases") or []) if not c.get("passed")]
        errs.append(_violation("TEST_REPORT_FAILED",
                               f"Tester 有 {failed} 条用例失败：{failed_cases[:8]}",
                               failed=failed, failed_cases=failed_cases[:8]))
    if total != passed + failed:
        errs.append(_violation("TEST_REPORT_INCONSISTENT",
                               f"report.summary 自相矛盾：total={total}, passed={passed}, failed={failed}"))
    report_cases = report.get("cases") or []
    not_passed = [c.get("id") for c in report_cases if not c.get("passed")]
    if not_passed and failed == 0:
        errs.append(_violation("TEST_REPORT_FAILED",
                               f"report.cases 中有未过用例但 summary.failed=0：{not_passed[:8]}",
                               failed_cases=not_passed[:8]))

    sha_block = report.get("sql_sha256") or {}
    actual_sha = {"ddl": _sha(ctx["ddl_sql"]), "load": _sha(ctx["load_sql"])}
    for k in ("ddl", "load"):
        if sha_block.get(k) != actual_sha[k]:
            errs.append(_violation("TEST_REPORT_STALE",
                                   f"report.sql_sha256.{k} 与当前 {k}.sql 不一致（报告过期 / 产物被改后未复测）",
                                   part=k, report_sha=sha_block.get(k), actual_sha=actual_sha[k]))

    rep_fixed = report.get("fixed_criteria") or []
    if len(rep_fixed) != len(acceptance):
        errs.append(_violation("TEST_REPORT_COVERAGE_MISMATCH",
                               f"report.fixed_criteria 条数 {len(rep_fixed)} != 规格 acceptance 条数 {len(acceptance)}",
                               expected=len(acceptance), actual=len(rep_fixed)))
    not_covered = [str(f.get("id")) for f in rep_fixed
                   if str(f.get("status")) != "covered" or not (f.get("covered_by") or [])]
    if not_covered:
        errs.append(_violation("TEST_REPORT_NOT_COVERED",
                               f"report 固定判据未全部 covered：{not_covered}",
                               not_covered=not_covered))
    detail.update({
        "report_verdict": report.get("verdict"),
        "report_summary": summary,
        "sha_match": {k: sha_block.get(k) == actual_sha[k] for k in ("ddl", "load")},
    })
    return errs, detail


RULE_FUNCS = {
    "naming": _rule_naming,
    "dialect": _rule_dialect,
    "write_scope": _rule_write_scope,
    "scan_volume": _rule_scan_volume,
    "permission": _rule_permission,
    "lineage": _rule_lineage,
    "test_coverage": _rule_test_coverage,
}


# --------------------------------------------------------------------------- #
# 评审入口
# --------------------------------------------------------------------------- #
def review(spec: dict, ddl_sql: str, load_sql: str, tests: dict | None = None,
           report: dict | None = None, *, scan_budget: int | None = None,
           rubric: dict | None = None, base_db: Path | str | None = None,
           rules: tuple[str, ...] | list[str] | None = None) -> dict:
    """确定性规则层评审，返回 verdict 字典（不写文件）。"""
    ctx = {
        "ddl_sql": ddl_sql,
        "load_sql": load_sql,
        "tests": tests,
        "report": report,
        "scan_budget": int(scan_budget or DEFAULT_SCAN_BUDGET),
        "base_db": base_db,
        "exposure": _exposure(),
    }
    rule_results: list[dict] = []
    reasons: list[dict] = []
    for name in (rules or RULES):
        fn = RULE_FUNCS.get(name)
        if fn is None:
            raise ReviewerError(f"未知规则：{name}（可选 {RULES}）")
        try:
            violations, detail = fn(spec, ctx)
        except Exception as e:  # noqa: BLE001  单条规则异常 → 该规则不通过（不让整份评审崩掉）
            violations = [_violation("RULE_EXCEPTION", f"{name} 规则异常：{type(e).__name__}: {e}")]
            detail = {}
        passed = not violations
        rule_results.append({
            "rule": name,
            "passed": passed,
            "violations": violations,
            "detail": detail,
        })
        for v in violations:
            reasons.append({
                "rule": name,
                "code": v.get("code"),
                "message": v.get("message"),
                "evidence": v.get("evidence") or {},
            })

    rubric_block = dict(rubric) if isinstance(rubric, dict) else {
        "enabled": False,
        "passed": None,
        "reason": "未启用语义 rubric（仅确定性规则层；rubric 由 rubric.py 异族+换序双判注入）",
    }
    if rubric_block.get("enabled") and not rubric_block.get("passed", False):
        reasons.append({
            "rule": "rubric",
            "code": "RUBRIC_REJECT",
            "message": rubric_block.get("reason") or "语义 rubric 未通过（异族/换序双判未一致放行）",
            "evidence": {"judges": rubric_block.get("judges", [])},
        })

    verdict = "pass" if not reasons else "reject"
    return {
        "task_id": spec.get("task_id"),
        "reviewer": "adquest.devagent.reviewer",
        "verdict": verdict,
        "reasons": reasons,
        "rules": rule_results,
        "summary": {
            "rules_total": len(rule_results),
            "rules_passed": sum(1 for r in rule_results if r["passed"]),
            "violations": len(reasons),
            "rubric_enabled": bool(rubric_block.get("enabled")),
        },
        "rubric": rubric_block,
        "sql_sha256": {"ddl": _sha(ddl_sql or ""), "load": _sha(load_sql or "")},
        "scan_budget": ctx["scan_budget"],
    }


def write_verdict(verdict: dict, path: Path | str) -> Path:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(verdict, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return p


def review_run(task_id: str, run_dir: Path | str, *,
               specs_dir: Path | str | None = None,
               tests_dir: Path | str | None = None,
               report_path: Path | str | None = None,
               out_path: Path | str | None = None,
               scan_budget: int | None = None,
               rubric: dict | None = None,
               base_db: Path | str | None = None) -> dict:
    """从磁盘读冻结规格 + Developer 产物 + Tester 报告，评审并写 verdict.json。"""
    specs_root = Path(specs_dir) if specs_dir else analyst.DEFAULT_OUT
    tests_root = Path(tests_dir) if tests_dir else ROOT / "build" / "devagent" / "tests"
    root = Path(run_dir)
    files = root / "files" if (root / "files").is_dir() else root
    ddl_path, load_path = files / "ddl.sql", files / "load.sql"
    if not ddl_path.exists() or not load_path.exists():
        raise ReviewerError(f"找不到 Developer 产物：{ddl_path} / {load_path}")
    tests_path = tests_root / task_id / "tests.yaml"
    if not tests_path.exists():
        raise ReviewerError(f"找不到 tests.yaml：{tests_path}")
    spec = analyst.load_frozen(task_id, specs_root)
    ddl_sql = ddl_path.read_text(encoding="utf-8")
    load_sql = load_path.read_text(encoding="utf-8")
    tests = yaml.safe_load(tests_path.read_text(encoding="utf-8"))

    report = None
    if report_path is not None:
        rp = Path(report_path)
    elif (root / "tester_report.json").exists():
        rp = root / "tester_report.json"
    else:
        rp = tests_root / task_id / "report.json"
    if rp.exists():
        try:
            report = json.loads(rp.read_text(encoding="utf-8"))
        except Exception as e:  # noqa: BLE001
            raise ReviewerError(f"report 无法解析：{rp}（{e}）") from e

    verdict = review(spec, ddl_sql, load_sql, tests, report,
                     scan_budget=scan_budget, rubric=rubric, base_db=base_db)
    verdict["run_dir"] = str(root)
    verdict["report_path"] = str(rp) if report is not None else None
    write_verdict(verdict, Path(out_path) if out_path else root / "verdict.json")
    return verdict


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Reviewer：规则评审 Developer 产物 + Tester 报告 → verdict.json")
    ap.add_argument("--task", required=True, help="任务 ID（如 A1）")
    ap.add_argument("--run-dir", required=True, help="Developer 产物目录（含 files/ddl.sql、load.sql）")
    ap.add_argument("--specs-dir", default=str(analyst.DEFAULT_OUT))
    ap.add_argument("--tests-dir", default=str(ROOT / "build" / "devagent" / "tests"))
    ap.add_argument("--report", default=None, help="Tester report.json 路径")
    ap.add_argument("--out", default=None, help="verdict.json 输出路径（默认 run-dir/verdict.json）")
    ap.add_argument("--scan-budget", type=int, default=DEFAULT_SCAN_BUDGET)
    args = ap.parse_args(argv)
    try:
        v = review_run(args.task, args.run_dir, specs_dir=args.specs_dir,
                       tests_dir=args.tests_dir, report_path=args.report,
                       out_path=args.out, scan_budget=args.scan_budget)
    except (ReviewerError, analyst.SpecError) as e:
        print(f"FAIL {e}")
        return 1
    print(json.dumps({
        "task_id": v["task_id"], "verdict": v["verdict"],
        "summary": v["summary"],
        "rules": {r["rule"]: r["passed"] for r in v["rules"]},
        "reasons": [f"{r['rule']}:{r['code']}" for r in v["reasons"]],
    }, ensure_ascii=False, indent=2))
    return 0 if v["verdict"] == "pass" else 1


if __name__ == "__main__":
    raise SystemExit(main())
