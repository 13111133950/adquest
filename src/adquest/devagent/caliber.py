#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""数据口径核验器（阶段 8.6）：把一个 DuckDB 库与语义层逐项对账。

用途有两层：
  1. 合成库自洽：默认核验 `adquest.duckdb`（语义层 22 表 / 字段顺序与类型 /
     唯一键 count distinct / dt 连续覆盖 / known_gaps 全 NULL 对账 / 指标字段与窗口）；
  2. 真实库接入：门禁传 `--prod-db <path>`（或环境变量 `ADQUEST_PROD_DB`）时，
     对生产库跑同一套口径核验——表结构、粒度唯一键、日期覆盖与数据缺口对得上才算通过。
     **不修改库**（read_only 打开），不写 build/ 产物。

返回结构：
    {ok, db, scope, checks: [{key, name, ok, detail}], passed, total, failed: [...]}
"""

from __future__ import annotations

import argparse
import json
import re
from datetime import datetime
from pathlib import Path

import duckdb
import yaml

ROOT = Path(__file__).resolve().parents[3]
TABLES_YAML = ROOT / "semantic" / "tables.yaml"
METRICS_YAML = ROOT / "semantic" / "metrics.yaml"
DEFAULT_DB = ROOT / "adquest.duckdb"

SQL_WORDS = {
    "sum", "count", "distinct", "where", "group", "by", "and", "or", "case", "when",
    "then", "else", "end", "null", "as", "cast", "coalesce", "nullif", "round",
    "max", "min", "avg", "from", "select", "over", "partition", "div", "desc", "asc",
}


def _norm_type(t: str) -> str:
    t = str(t or "").strip().lower()
    t = re.sub(r"\bvarchar\b", "string", t)
    t = re.sub(r"\bbigint\b", "bigint", t)
    t = re.sub(r"\binteger\b|\bint\b", "int", t)
    t = re.sub(r"\bdecimal\b", "decimal", t)
    return re.sub(r"\s+", "", t)


def _db_shape(con, schema: str) -> dict[str, list[tuple[str, str]]]:
    tabs = [r[0] for r in con.execute(
        "select table_name from information_schema.tables "
        "where table_schema = ? order by 1", [schema]).fetchall()]
    shape: dict[str, list[tuple[str, str]]] = {}
    for t in tabs:
        cols = con.execute(
            "select column_name, data_type from information_schema.columns "
            "where table_schema = ? and table_name = ? order by ordinal_position",
            [schema, t]).fetchall()
        shape[t] = [(c, _norm_type(dt)) for c, dt in cols]
    return shape


def check_db(db_path: Path | str | None = None, *,
             tables_yaml: Path | str | None = None,
             metrics_yaml: Path | str | None = None) -> dict:
    """对目标库做口径核验（只读）。目标库可为合成库或生产库快照。"""
    db_path = Path(db_path) if db_path else DEFAULT_DB
    tables_yaml = Path(tables_yaml) if tables_yaml else TABLES_YAML
    metrics_yaml = Path(metrics_yaml) if metrics_yaml else METRICS_YAML
    out: dict = {"ok": False, "db": str(db_path), "scope": "unknown",
                 "checks": [], "passed": 0, "total": 0, "failed": []}
    if not db_path.exists():
        out["checks"] = [{"key": "db", "name": "数据库可读", "ok": False,
                          "detail": f"文件不存在：{db_path}"}]
        out["total"] = 1
        out["failed"] = [f"数据库可读：文件不存在：{db_path}"]
        return out
    if not tables_yaml.exists():
        out["checks"] = [{"key": "yaml", "name": "语义层可读", "ok": False,
                          "detail": f"缺语义层：{tables_yaml}"}]
        out["total"] = 1
        out["failed"] = [f"语义层可读：缺语义层：{tables_yaml}"]
        return out

    tables_doc = yaml.safe_load(tables_yaml.read_text(encoding="utf-8"))
    metrics_doc = yaml.safe_load(metrics_yaml.read_text(encoding="utf-8")) \
        if metrics_yaml.exists() else {"metrics": []}
    schema = (tables_doc.get("meta") or {}).get("database", "adadm")
    tbls = {t["name"]: t for t in (tables_doc.get("tables") or [])}
    metrics = metrics_doc.get("metrics") or []

    try:
        con = duckdb.connect(str(db_path), read_only=True)
        shape = _db_shape(con, schema)
    except Exception as exc:  # noqa: BLE001
        out["checks"] = [{"key": "db", "name": "数据库可读", "ok": False,
                          "detail": f"{type(exc).__name__}: {exc}"}]
        out["total"] = 1
        out["failed"] = [f"数据库可读：{type(exc).__name__}: {exc}"]
        return out

    checks: list[dict] = []

    def add(key: str, name: str, ok: bool, detail: str) -> None:
        checks.append({"key": key, "name": name, "ok": bool(ok), "detail": detail})

    try:
        # 1. 表集合：语义层声明的表必须都在库里（缺表 = 失败）；库内另有未登记语义层的表
        #    （工作台交付上线的新表 / 生产库里的未建模表）只在详情里提示，不判失败。
        missing = sorted(set(tbls) - set(shape))
        extra = sorted(set(shape) - set(tbls))
        ok = not missing
        if ok and not extra:
            detail = f"{len(tbls)} 张表"
        elif ok:
            detail = f"{len(tbls)} 张语义层表齐全；另有 {len(extra)} 张未登记语义层的表：{extra}"
        else:
            detail = f"缺表 {missing}" + (f"；另有未登记表 {extra}" if extra else "")
        add("tables", "表集合（语义层 ↔ 物理库）", ok, detail)

        # 2. 字段名称 / 顺序 / 类型
        mismatches: list[str] = []
        n_cols = 0
        for name in sorted(set(shape) & set(tbls)):
            want = tbls[name].get("columns") or []
            got = shape[name]
            wn = [c["n"] for c in want]
            gn = [c[0] for c in got]
            if wn != gn:
                mismatches.append(f"{name} 字段名/顺序不一致")
                continue
            for yc, (dn, dt) in zip(want, got):
                n_cols += 1
                if _norm_type(yc.get("type", "")) != dt:
                    mismatches.append(f"{name}.{dn} 类型 YAML={yc.get('type')} DB={dt}")
        add("columns", "字段名称 / 顺序 / 类型", not mismatches,
            f"{n_cols} 个字段一致" if not mismatches else "；".join(mismatches[:6]))

        # 3. 唯一键：拿真库 count(*) vs count(distinct key) 验（粒度不唯一会放大 join 数值）
        key_bad: list[str] = []
        n_keys = 0
        for t in tbls.values():
            if not t.get("expose", True):
                continue
            keys = t.get("unique_keys")
            if not keys or t["name"] not in shape:
                continue
            cols = {c[0] for c in shape[t["name"]]}
            for k in keys:
                k = [str(x) for x in k]
                if not k or any(c not in cols for c in k):
                    key_bad.append(f"{t['name']} 唯一键 {k} 引用了不存在的列")
                    continue
                sel = ", ".join(k)
                try:
                    n, d = con.execute(
                        f"select count(*), count(distinct ({sel})) from {schema}.{t['name']}"
                    ).fetchone()
                except Exception as exc:  # noqa: BLE001
                    key_bad.append(f"{t['name']} 唯一键 {k} 无法验证：{str(exc)[:80]}")
                    continue
                if n != d:
                    key_bad.append(f"{t['name']} 唯一键 {k} 不唯一：{n} 行 / {d} 个键")
                else:
                    n_keys += 1
        add("unique_keys", "粒度唯一键（count distinct 对账）", not key_bad,
            f"{n_keys} 条唯一键在真库唯一" if not key_bad else "；".join(key_bad[:6]))

        # 4. 日期覆盖：有 dt 的暴露表必须非空且分区连续无缺天
        date_bad: list[str] = []
        spans: list[tuple[str, str]] = []
        for t in tbls.values():
            if not t.get("expose", True) or t["name"] not in shape:
                continue
            cols = [c[0] for c in shape[t["name"]]]
            if "dt" not in cols:
                continue
            try:
                rows, lo, hi, nd = con.execute(
                    f"select count(*), min(dt), max(dt), count(distinct dt) "
                    f"from {schema}.{t['name']}").fetchone()
            except Exception as exc:  # noqa: BLE001
                date_bad.append(f"{t['name']} 日期覆盖查询失败：{str(exc)[:60]}")
                continue
            if not rows:
                date_bad.append(f"{t['name']} 是空表")
                continue
            try:
                span = (datetime.strptime(str(hi), "%Y%m%d")
                        - datetime.strptime(str(lo), "%Y%m%d")).days + 1
            except ValueError:
                date_bad.append(f"{t['name']} dt 非 yyyyMMdd：{lo}~{hi}")
                continue
            if int(nd) != span:
                date_bad.append(f"{t['name']} dt 缺天：覆盖 {span} 天但只有 {nd} 个分区")
            else:
                spans.append((str(lo), str(hi)))
        detail_date = "无带 dt 的暴露表"
        if spans:
            g_lo = min(x[0] for x in spans)
            g_hi = max(x[1] for x in spans)
            detail_date = f"{len(spans)} 张表 dt 连续（库内覆盖 {g_lo}~{g_hi}）"
            if date_bad:
                detail_date = "；".join(date_bad[:6])
        elif date_bad:
            detail_date = "；".join(date_bad[:6])
        add("date_coverage", "日期覆盖（dt 非空且连续无缺天）", not date_bad, detail_date)

        # 5. known_gaps：全 NULL 列必须登记；登记的缺口已补齐则要删登记
        all_null: set[tuple[str, str]] = set()
        scan_bad: list[str] = []
        for t in tbls.values():
            if not t.get("expose", True) or t["name"] not in shape:
                continue
            cols = [c[0] for c in shape[t["name"]]]
            if not cols:
                continue
            sql = ("select count(*), " + ", ".join(f"count({c})" for c in cols)
                   + f" from {schema}.{t['name']}")
            try:
                row = con.execute(sql).fetchone()
            except Exception as exc:  # noqa: BLE001
                scan_bad.append(f"{t['name']} 全 NULL 扫描失败：{str(exc)[:60]}")
                continue
            total, counts = row[0], row[1:]
            if not total:
                continue
            for c, k in zip(cols, counts):
                if k == 0:
                    all_null.add((t["name"], c))
        gap_decl = {(g.get("table"), g.get("column")): g
                    for g in (tables_doc.get("known_gaps") or [])}
        gap_bad = list(scan_bad)
        for tb, col in sorted(all_null):
            if (tb, col) not in gap_decl:
                gap_bad.append(f"{tb}.{col} 全 NULL 但未登记 known_gaps")
        for tb, col in sorted(gap_decl):
            if (tb, col) not in all_null:
                gap_bad.append(f"known_gaps 登记的 {tb}.{col} 已有值 → 删掉该登记")
        add("known_gaps", "数据缺口（known_gaps ↔ 全 NULL 对账）", not gap_bad,
            f"全 NULL 列 {len(all_null)} 个，均已登记" if not gap_bad else "；".join(gap_bad[:6]))

        # 6. 指标口径：formal 且非跨表指标的字段 / 窗口在库中存在
        m_bad: list[str] = []
        m_ok = m_skip = 0
        ident = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
        for m in metrics:
            tname = m.get("table")
            if m.get("formal") is False or m.get("cross_table"):
                m_skip += 1
                continue
            if tname not in shape:
                m_bad.append(f"指标 {m.get('name')} 的表 {tname} 不存在")
                continue
            cols = {c[0] for c in shape[tname]}
            windows = [str(w) for w in (m.get("windows") or [])]
            unresolved: list[str] = []
            expr = re.sub(r"'[^']*'", " ", str(m.get("expr", "")))
            for tok in ident.findall(expr):
                if tok.lower() in SQL_WORDS or tok in cols:
                    continue
                if tok.endswith("_w"):
                    base = tok[:-2]
                    if not windows:
                        m_bad.append(f"指标 {m.get('name')} 用了 {tok} 但未声明 windows")
                        continue
                    if not all(f"{base}_{w}" in cols for w in windows):
                        unresolved.append(tok)
                    continue
                unresolved.append(tok)
            if unresolved:
                m_bad.append(f"指标 {m.get('name')} 字段在 {tname} 不存在：{sorted(set(unresolved))}")
            else:
                m_ok += 1
        add("metrics", "指标口径（表 / 字段 / 窗口可解析）", not m_bad,
            f"{m_ok} 个可校验指标全部可解析（跨表/待形式化 {m_skip} 个）"
            if not m_bad else "；".join(m_bad[:6]))

        # 7. 指标粒度声明与表列一致（grains 与 *_id 列）
        dim_keys = {str(t["grain"])[:-3] for t in tbls.values()
                    if t.get("layer") == "dim" and str(t.get("grain", "")).endswith("_id")}
        g_bad: list[str] = []
        g_ok = 0
        for m in metrics:
            tname = m.get("table")
            if tname not in tbls or not tbls[tname].get("expose", True):
                continue
            expect = sorted(
                c[0][:-3] for c in shape.get(tname, [])
                if c[0].endswith("_id") and c[0][:-3] in dim_keys)
            got = [str(x) for x in (m.get("grains") or [])]
            if not got or set(got) != set(expect):
                g_bad.append(f"指标 {m.get('name')} grains={got} 应为 {expect}")
            else:
                g_ok += 1
        add("grains", "指标粒度声明（grains ↔ 表 *_id 列）", not g_bad,
            f"{g_ok} 个指标 grains 与表列一致" if not g_bad else "；".join(g_bad[:6]))
    finally:
        try:
            con.close()
        except Exception:  # noqa: BLE001
            pass

    passed = sum(1 for c in checks if c["ok"])
    failed = [f"{c['name']}：{c['detail']}" for c in checks if not c["ok"]]
    out.update({
        "ok": len(failed) == 0,
        "schema": schema,
        "scope": "synthetic" if db_path.resolve() == DEFAULT_DB.resolve() else "external",
        "checks": checks, "passed": passed, "total": len(checks), "failed": failed,
        "at": datetime.now().astimezone().isoformat(timespec="seconds"),
    })
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="数据口径核验（语义层 ↔ DuckDB 逐项对账）")
    ap.add_argument("--db", default=str(DEFAULT_DB),
                    help="待核验 DuckDB 路径（默认合成库 adquest.duckdb；生产库快照可传路径）")
    ap.add_argument("--json", action="store_true", help="输出 JSON")
    args = ap.parse_args(argv)
    res = check_db(args.db)
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(f"=== 口径核验 · {res['db']} ===")
        for c in res["checks"]:
            print(f"{'✅' if c['ok'] else '❌'} {c['name']}：{c['detail']}")
        print(f"\n结论：{'通过' if res['ok'] else '未通过'}（{res['passed']}/{res['total']} 项）")
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
