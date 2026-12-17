#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""命名守卫：库名 adadm、表名 mid_/adm_/dim_ 前缀、全限定引用，任一处漂移即失败。

为什么需要：
  改名是一次性的，守住是长期的。一旦有人手写回旧前缀（或新表漏了库名），
  本地能跑、Hive 侧却落到默认库，错误要到生产才暴露。所以把命名做成门禁。

校验项（全部 fail 级）：
  1. schema.sql：每张表必须是 adadm.<表名>，且表名首段属 {mid, adm, dim}
  2. schema_hive.sql：必须有 CREATE DATABASE IF NOT EXISTS adadm，表名同样全限定
  3. 物理库：所有表都在 schema adadm 下，且表集合 == DDL 集合
  4. 语义层：tables.yaml 的表名 == 物理库表名（无前缀、无库名）
  5. 残留扫描：源码/文档里不得再出现旧前缀 adm_ant / _indm_，也不得出现未限定建表

用法：
  python scripts/check_naming.py            # 正常校验
  python scripts/check_naming.py --selftest  # 反向自测：3 类破坏必须被拦下
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

import duckdb
import yaml

ROOT = Path(__file__).resolve().parents[1]
SCHEMA = "adadm"
LAYERS = {"mid", "adm", "dim"}
DB = ROOT / "adquest.duckdb"
OLD_PREFIXES = ("adm_ant_ad", "_indm_")

TABLE_RE = re.compile(r"CREATE (?:OR REPLACE )?TABLE (?:IF NOT EXISTS )?([\w.]+) \(")


def check_texts(schema_sql: str, hive_sql: str, db_tables, yaml_tables, scanned: dict):
    """纯函数：输入各文本，返回错误列表（便于自测注入破坏样本）。"""
    errors = []

    # ---- 1. DuckDB DDL ----
    names = TABLE_RE.findall(schema_sql)
    if not names:
        errors.append("schema.sql 未解析到任何建表语句")
    for n in names:
        if not n.startswith(SCHEMA + "."):
            errors.append(f"schema.sql 表名未限定库名：{n}（应 {SCHEMA}.{n}）")
            continue
        base = n.split(".", 1)[1]
        if "." in base:
            errors.append(f"schema.sql 表名层级过深：{n}")
        if base.split("_")[0] not in LAYERS:
            errors.append(f"schema.sql 表名前缀非法：{base}（应 mid_/adm_/dim_）")

    ddl_tables = {n.split(".", 1)[1] for n in names if "." in n}

    # ---- 2. Hive DDL ----
    if f"CREATE DATABASE IF NOT EXISTS {SCHEMA};" not in hive_sql:
        errors.append(f"schema_hive.sql 缺 CREATE DATABASE IF NOT EXISTS {SCHEMA};")
    hnames = TABLE_RE.findall(hive_sql)
    for n in hnames:
        if not n.startswith(SCHEMA + "."):
            errors.append(f"schema_hive.sql 表名未限定库名：{n}")
    hive_tables = {n.split(".", 1)[1] for n in hnames if "." in n}
    if hive_tables != ddl_tables:
        errors.append(f"DuckDB 与 Hive 表集合不一致：仅 DuckDB {sorted(ddl_tables - hive_tables)}，"
                      f"仅 Hive {sorted(hive_tables - ddl_tables)}")

    # ---- 3. 物理库 ----
    if db_tables is not None:
        if set(db_tables) != ddl_tables:
            errors.append(f"物理库表与 DDL 不一致：库多 {sorted(set(db_tables) - ddl_tables)}，"
                          f"DDL 多 {sorted(ddl_tables - set(db_tables))}")

    # ---- 4. 语义层 ----
    if yaml_tables is not None and set(yaml_tables) != ddl_tables:
        errors.append(f"语义层表名与 DDL 不一致：YAML 多 {sorted(set(yaml_tables) - ddl_tables)}，"
                      f"缺 {sorted(ddl_tables - set(yaml_tables))}")
    for t in (yaml_tables or []):
        if "." in t:
            errors.append(f"语义层表名不应带库名：{t}（库名由 meta.database 声明）")

    # ---- 5. 残留扫描 ----
    for path, text in scanned.items():
        for p in OLD_PREFIXES:
            if p in text:
                errors.append(f"{path} 残留旧前缀 {p}")
        for n in TABLE_RE.findall(text):
            if "." not in n and path.endswith(".sql"):
                errors.append(f"{path} 出现未限定库名的建表：{n}")
    return errors


def load_inputs():
    schema_sql = (ROOT / "sql" / "schema.sql").read_text(encoding="utf-8")
    hive_sql = (ROOT / "sql" / "schema_hive.sql").read_text(encoding="utf-8")
    yaml_doc = yaml.safe_load((ROOT / "semantic" / "tables.yaml").read_text(encoding="utf-8"))
    yaml_tables = [t["name"] for t in yaml_doc["tables"]]

    db_tables = None
    if DB.exists():
        con = duckdb.connect(str(DB), read_only=True)
        db_tables = [r[0] for r in con.execute(
            "select table_name from information_schema.tables where table_schema = ? "
            "order by 1", [SCHEMA]).fetchall()]
        stray = [f"{s}.{t}" for s, t in con.execute(
            "select table_schema, table_name from information_schema.tables "
            "where table_schema <> ? and table_schema not in ('information_schema','pg_catalog')",
            [SCHEMA]).fetchall()]
        con.close()
        if stray:
            raise SystemExit(f"库里有不在 {SCHEMA} 下的表：{stray}")

    scanned = {}
    for rel in ["sql/schema.sql", "sql/schema_hive.sql", "sql/dialect.md",
                "semantic/tables.yaml", "semantic/metrics.yaml", "semantic/loader.py",
                "scripts/gen_hive_ddl.py", "scripts/load.py", "scripts/check_dialect.py",
                "config/models.yaml", "README.md", "HANDOFF.md"]:
        p = ROOT / rel
        if p.exists():
            scanned[rel] = p.read_text(encoding="utf-8")
    return schema_sql, hive_sql, db_tables, yaml_tables, scanned


def selftest():
    """故意破坏 3 类，必须全部被拦下；原始输入必须通过。"""
    schema_sql, hive_sql, db_tables, yaml_tables, scanned = load_inputs()
    base = check_texts(schema_sql, hive_sql, db_tables, yaml_tables, scanned)
    ok = fail = 0
    if base:
        print("FAIL 原始输入本应通过，却报错：", base[:3])
        fail += 1
    else:
        print("OK   原始输入：通过")
        ok += 1

    cases = [
        ("表名写回旧前缀",
         dict(schema_sql=schema_sql.replace("adadm.mid_buy_convert_1d",
                                            "adm_ant_ad_indm_game_mid_buy_convert_1d", 1))),
        ("Hive 缺 CREATE DATABASE",
         dict(hive_sql=hive_sql.replace(f"CREATE DATABASE IF NOT EXISTS {SCHEMA};", "", 1))),
        ("语义层带库名",
         dict(yaml_tables=yaml_tables[:-1] + [f"{SCHEMA}.{yaml_tables[-1]}"])),
        ("源码残留旧前缀",
         dict(scanned={**scanned, "README.md": scanned["README.md"] + "\nadm_ant_ad_indm_game_x\n"})),
    ]
    for name, patch in cases:
        args = dict(schema_sql=schema_sql, hive_sql=hive_sql, db_tables=db_tables,
                    yaml_tables=yaml_tables, scanned=scanned)
        args.update(patch)
        got = check_texts(**args)
        caught = bool(got)
        print(f"{'OK  ' if caught else 'FAIL'} {name}：{'已拦下' if caught else '竟然通过（守卫有漏洞）'}")
        ok += caught
        fail += (not caught)

    print(f"\n{ok} / {ok + fail} 通过")
    return 0 if fail == 0 else 1


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args()
    if args.selftest:
        return selftest()

    errors = check_texts(*load_inputs())
    print("=== 命名守卫 ===")
    print(f"库名 {SCHEMA}｜表名前缀 {'/'.join(sorted(LAYERS))}_")
    if errors:
        print(f"\n[FAIL] 失败 {len(errors)} 项：")
        for e in errors:
            print("  -", e)
        return 1
    print("\n[OK] 命名一致：DDL / Hive / 物理库 / 语义层 四处对齐，无旧前缀残留")
    return 0


if __name__ == "__main__":
    sys.exit(main())
