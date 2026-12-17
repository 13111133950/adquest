#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""交付表上线后自动登记进语义库（P0-1，2026-12-17）。

问题：
  ``workflow.publish_delivery`` 交付放行会把目标表 CREATE+INSERT 进底库 ``adadm.<target>``，
  但这张表不在 ``sql/schema.sql``、``semantic/tables.yaml``、``data/*.csv`` 里，于是
  ``semantic/loader.py``（表集合 / 字段 / 唯一键）与 ``scripts/check_naming.py``（物理库 == DDL）
  双双变红 —— 不是语义层坏了，是交付表绕过了「DDL 单一来源是 schema.sql」这条纪律。

本模块在**真实底库**发布成功后把那三处补齐，让交付表成为语义层合法成员：
  1. ``data/<table>.csv``         —— 从真库导出交付表数据，供 ``scripts/load.py`` 全量重建；
  2. ``sql/schema.sql``           —— 追加 DuckDB DDL（去 PRIMARY KEY，风格与基线一致）；
  3. ``semantic/tables.yaml``     —— 追加表条目（列从真库实际结构派生，中文名优先用 spec 的
                                     output_columns，restricted 列标 exposure: restricted，
                                     唯一键取 grain 键并真库验唯一）；
  4. 重生成 ``sql/schema_hive.sql``（复用 ``scripts/gen_hive_ddl.py``）。

登记后跑 loader + check_naming 验证；任一不过则回滚本模块刚写的三处（**发布本身不回滚**——
表已上线本就是可修状态，语义层没跟上只是「可查但未被推荐」）。

不自动登记指标：交付表的新指标需要业务确认 grains / family / windows / assumption，
自动生成等于造假口径。表级登记已足够让交付表进白名单、被 ``demand.recommend`` 直查。

登记失败不抛异常（与 publish 同策略）：返回 ``{"registered": False, "error": ...}``。
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import duckdb

from .sandbox import ROOT

_GRAIN_SPLIT = re.compile(r"\s*×\s*|\s+[xX]\s+")
_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_LAYERS = ("mid", "adm", "dim")

_DB_TO_YAML = {
    "VARCHAR": "string", "STRING": "string", "DOUBLE": "double",
    "BIGINT": "bigint", "INTEGER": "int", "INT": "int",
    "DATE": "date", "BOOLEAN": "boolean",
}


def _yaml_type(data_type: str) -> str:
    dt = str(data_type or "").strip()
    m = re.match(r"(?i)(decimal|numeric)\s*\(\s*(\d+)\s*,\s*(\d+)\s*\)", dt)
    if m:
        return f"decimal({m.group(2)},{m.group(3)})"
    return _DB_TO_YAML.get(dt.upper(), dt.lower() or "string")


def _grain_keys(grain: str) -> list[str]:
    return [x.strip() for x in _GRAIN_SPLIT.split(str(grain or "")) if x.strip()]


def _db_shape(con, table: str) -> list[dict]:
    """真库 ``adadm.<table>`` 的实际列（名称 + 类型，按 ordinal 序）。"""
    rows = con.execute(
        "select column_name, data_type from information_schema.columns "
        "where table_schema = 'adadm' and table_name = ? order by ordinal_position",
        [table]).fetchall()
    return [{"name": r[0], "type": r[1]} for r in rows]


def _ddl_block(table: str, cols: list[dict]) -> str:
    lines = [f"CREATE OR REPLACE TABLE adadm.{table} ("]
    for c in cols:
        lines.append(f"    {c['name']:<20} {_hive_type(c['type'])},")
    lines[-1] = lines[-1].rstrip(",")
    lines.append(");\n")
    return "\n".join(lines)


def _hive_type(data_type: str) -> str:
    """schema.sql 里用的 DuckDB 类型写法（与库内 data_type 基本一致，统一大写）。"""
    dt = str(data_type or "").strip()
    m = re.match(r"(?i)(decimal|numeric)\s*\(\s*(\d+)\s*,\s*(\d+)\s*\)", dt)
    if m:
        return f"DECIMAL({m.group(2)},{m.group(3)})"
    up = dt.upper()
    return {"STRING": "VARCHAR", "INT": "INTEGER", "FLOAT": "DOUBLE"}.get(up, up or "VARCHAR")


def _yaml_entry(table: str, spec: dict, cols: list[dict]) -> str:
    """拼 tables.yaml 表条目文本。"""
    oc = {str(c.get("name")): str(c.get("cn") or c.get("name"))
          for c in (spec.get("output_columns") or [])}
    restricted = {str(x) for x in (spec.get("restricted_columns") or [])}
    target = spec.get("target") or {}
    grain_keys = _grain_keys(str(target.get("grain") or ""))
    layer = str(target.get("layer") or table.split("_", 1)[0])
    colset = {c["name"] for c in cols}

    col_lines = []
    for c in cols:
        cn = oc.get(c["name"], c["name"])
        exp = "restricted" if c["name"] in restricted else "query"
        ty = _yaml_type(c["type"])
        # flow mapping 里逗号是分隔符：decimal(18,2) 不加引号会被截成 type=decimal(18
        ty = f'"{ty}"' if "," in ty else ty
        if exp == "query":
            col_lines.append(
                f"      - {{n: {c['name']}, cn: {cn}, type: {ty}}}")
        else:
            col_lines.append(
                f"      - {{n: {c['name']}, cn: {cn}, type: {ty}, "
                f"exposure: {exp}}}")

    keys = [k for k in grain_keys if k in colset] or [c["name"] for c in cols if c["name"] != "dt"]
    keys_yaml = f"[[{', '.join(keys)}]]" if keys else "[]"

    return (
        f"\n  - name: {table}\n"
        f"    cn: devagent 交付表（{table}）\n"
        f"    layer: {layer}\n"
        f"    expose: true\n"
        f"    grain: {' × '.join(grain_keys) if grain_keys else table}\n"
        f"    unique_keys: {keys_yaml}\n"
        f"    refresh: devagent 交付上线（T+1，登记于自动语义层）\n"
        f"    columns:\n" + "\n".join(col_lines) + "\n"
    )


def _run(root: Path, args: list[str], timeout: int = 240) -> tuple[bool, str]:
    # Windows 下 webapp 子进程 stdout 被管道捕获时默认 locale 编码（GBK），校验脚本打印
    # 非 GBK 字符（✅/❌）会 UnicodeEncodeError 把「已通过」判成失败并回滚登记 —— 强制 UTF-8。
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    r = subprocess.run([sys.executable] + args, cwd=str(root), capture_output=True,
                       text=True, encoding="utf-8", errors="replace", timeout=timeout,
                       env=env)
    return r.returncode == 0, (r.stdout or "") + (r.stderr or "")


def register(spec: dict, db_path: str | Path, *, verify: bool = True,
             tables_yaml: str | Path | None = None,
             schema_sql: str | Path | None = None,
             data_dir: str | Path | None = None,
             root: str | Path | None = None) -> dict:
    """把已上线的交付表登记进语义库。返回 ``{"registered": bool, "table", "steps", "error"}``。"""
    spec = spec or {}
    target = str((spec.get("target") or {}).get("table") or "")
    if not _IDENT_RE.match(target):
        return {"registered": False, "table": target, "error": "spec 缺合法目标表名"}
    if target.split("_", 1)[0] not in _LAYERS:
        return {"registered": False, "table": target,
                "error": f"目标表 {target} 前缀不在 {_LAYERS}（命名守卫会拦），拒绝登记"}

    tables_yaml = Path(tables_yaml) if tables_yaml else ROOT / "semantic" / "tables.yaml"
    schema_sql = Path(schema_sql) if schema_sql else ROOT / "sql" / "schema.sql"
    data_dir = Path(data_dir) if data_dir else ROOT / "data"
    root = Path(root) if root else (tables_yaml.resolve().parents[1]
                                   if len(tables_yaml.resolve().parents) > 2 else ROOT)
    db = Path(db_path)

    if not db.exists():
        return {"registered": False, "table": target, "error": f"底库不存在：{db}"}

    # ---- 只读体检：不符合登记条件直接拒绝，不碰任何文件 ----
    con = duckdb.connect(str(db), read_only=True)
    try:
        hit = con.execute(
            "select count(*) from information_schema.tables "
            "where table_schema = 'adadm' and table_name = ?", [target]).fetchone()[0]
        if not hit:
            return {"registered": False, "table": target, "error": f"adadm.{target} 不在库里"}
        cols = _db_shape(con, target)
        if not cols:
            return {"registered": False, "table": target, "error": f"adadm.{target} 无列"}
        bad = [c["name"] for c in cols if not _IDENT_RE.match(str(c["name"]))]
        if bad:
            return {"registered": False, "table": target,
                    "error": f"目标表 {target} 有非法列名 {bad}，拒绝登记"}
        grain_keys = _grain_keys(str((spec.get("target") or {}).get("grain") or ""))
        keys = [c["name"] for c in cols if c["name"] in set(grain_keys)] or \
               [c["name"] for c in cols if c["name"] != "dt"]
        if keys:
            n, d = con.execute(
                f"select count(*), count(distinct ({', '.join(keys)})) from adadm.{target}"
            ).fetchone()
            if n and n != d:
                return {"registered": False, "table": target,
                        "error": f"目标表 {target} 按 unique_keys {keys} 不唯一"
                                 f"（{n} 行 {d} 键），拒绝登记"}
        n = int(con.execute(f"select count(*) from adadm.{target}").fetchone()[0])
        if n == 0:
            return {"registered": False, "table": target, "error": f"目标表 {target} 空表，拒绝登记"}
        null_cols = [c["name"] for c in cols
                     if con.execute(f"select count({c['name']}) from adadm.{target}")
                     .fetchone()[0] == 0]
        if null_cols:
            return {"registered": False, "table": target,
                    "error": f"目标表 {target} 存在全 NULL 列 {null_cols}，拒绝登记"
                             f"（加工口径漏了）"}
    finally:
        con.close()

    # ---- 落盘：先备份三份文本做回滚 ----
    yaml_orig = tables_yaml.read_text(encoding="utf-8") if tables_yaml.exists() else ""
    schema_orig = schema_sql.read_text(encoding="utf-8") if schema_sql.exists() else ""
    hive_p = root / "sql" / "schema_hive.sql"
    hive_orig = hive_p.read_text(encoding="utf-8") if hive_p.exists() else None
    csv_path = data_dir / f"{target}.csv"
    steps: list[str] = []

    def _restore():
        tables_yaml.write_text(yaml_orig, encoding="utf-8")
        schema_sql.write_text(schema_orig, encoding="utf-8")
        if csv_path.exists():
            csv_path.unlink()
        if hive_orig is not None:
            hive_p.write_text(hive_orig, encoding="utf-8")

    try:
        # 1. 导 CSV（供 load.py 全量重建）
        if not csv_path.exists():
            data_dir.mkdir(parents=True, exist_ok=True)
            con = duckdb.connect(str(db), read_only=True)
            try:
                con.execute(f"COPY adadm.{target} TO '{csv_path.as_posix()}' "
                            f"(FORMAT CSV, HEADER TRUE)")
            finally:
                con.close()
            steps.append("csv")

        # 2. 追加 schema.sql（已存在则跳过 → 幂等）
        if not re.search(rf"CREATE OR REPLACE TABLE adadm\.{target}\s*\(", schema_orig):
            with schema_sql.open("a", encoding="utf-8") as f:
                f.write("\n" + _ddl_block(target, cols))
            steps.append("schema")

        # 3. 追加 tables.yaml（在 joins: 之前插入；已存在则跳过）
        if not re.search(rf"^\s*-\s+name:\s+{target}\s*$", yaml_orig, re.M):
            entry = _yaml_entry(target, spec, cols)
            if re.search(r"^joins:", yaml_orig, re.M):
                yaml_new = re.sub(r"^joins:", entry + "joins:", yaml_orig, count=1, flags=re.M)
            else:
                yaml_new = yaml_orig.rstrip("\n") + "\n" + entry
            tables_yaml.write_text(yaml_new, encoding="utf-8")
            steps.append("tables")

        # 4. 重生成 Hive DDL
        if (root / "scripts" / "gen_hive_ddl.py").exists():
            ok, out = _run(root, ["scripts/gen_hive_ddl.py"])
            if not ok:
                _restore()
                return {"registered": False, "table": target,
                        "error": f"schema_hive 派生失败，已回滚：{out.strip()[-250:]}",
                        "steps": steps}
            steps.append("hive")

        # 5. 验证：loader + check_naming（任一不过回滚）
        if verify:
            for args in (["semantic/loader.py", "--db", str(db.resolve())],
                         ["scripts/check_naming.py"]):
                ok, out = _run(root, args)
                if not ok:
                    _restore()
                    return {"registered": False, "table": target,
                            "error": f"登记后校验未通过（{args[0]}），已回滚：{out.strip()[-300:]}",
                            "steps": steps}
            steps.append("verified")

        return {"registered": True, "table": target, "rows": n, "steps": steps,
                "columns": [c["name"] for c in cols]}
    except Exception as exc:  # noqa: BLE001
        _restore()
        return {"registered": False, "table": target,
                "error": f"{type(exc).__name__}: {exc}"[:300], "steps": steps}
