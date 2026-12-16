#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""阶段 2：沙箱底座与工具权限（Developer 的运行边界）。

判据不是「代码里写了句小心」，而是每条越权路都能被拦下并给出理由：

  1. **读写分离**：每 run 复制一份 ``adquest.duckdb`` 到 ``runs/<run_id>/work.duckdb``；
     ``adadm`` 是只读库，所有建表 / 写入只能落工作 schema ``dev``；
     写 adadm / 跨 schema 写 / DROP / ALTER / ATTACH / COPY / PRAGMA 全拒。
  2. **工具白名单**：只有 ``execute_sql`` / ``read_file`` / ``write_file`` 三个工具；
     其它工具名一律拒绝（Developer 没有「改语义层」「改配置」的工具）。
  3. **列权限**：PII 列永不进 SQL（denylist）；restricted 列须显式授权
     （``allowed_restricted``，来自冻结规格的 ``restricted_columns``）；
     未暴露表（expose: false）不可读；含 restricted 列的表不许 ``SELECT *`` 绕过。
  4. **产物是文件不是内存态**：SQL / 结果只经 ``write_file`` 落 ``runs/<run_id>/files/``；
     语义层（semantic/）、config/、sql/ 目录禁止读写（绝对路径直接拒）。
  5. **跑完可重置**：``reset()`` 删掉整个 run 目录（work.duckdb 副本），底库字节不变。

权威数据源：表白名单 / PII / restricted 实时读 ``semantic/tables.yaml``，不另存副本。
"""

from __future__ import annotations

import os
import re
import shutil
from pathlib import Path

import duckdb
import sqlglot
import yaml
from sqlglot import exp

ROOT = Path(__file__).resolve().parents[3]
BASE_DB = ROOT / "adquest.duckdb"
RUNS = ROOT / "runs"


def base_db_path() -> Path:
    """底库路径：默认 ROOT/adquest.duckdb；可用环境变量 ADQUEST_BASE_DB 指向一份副本（测试隔离 / 演练）。"""
    env = os.environ.get("ADQUEST_BASE_DB")
    return Path(env) if env else BASE_DB
TABLES_YAML = ROOT / "semantic" / "tables.yaml"

ALLOWED_TOOLS = frozenset({"execute_sql", "read_file", "write_file"})
READONLY_SCHEMA = "adadm"
WORK_SCHEMA = "dev"   # 工作 schema（与 duckdb 文件名 work.duckdb 的 catalog 名区分，避免同名歧义）
RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
PROTECTED_DIRS = {"semantic", "config", "sql"}

WRITE_NODES = tuple(
    getattr(exp, name) for name in ("Insert", "Update", "Delete", "Drop", "Alter", "Create")
    if hasattr(exp, name)
)
ALLOWED_TOP_NODES = tuple(
    getattr(exp, name) for name in ("Select", "Union", "Create", "Insert", "Update", "Delete", "Drop", "Alter")
    if hasattr(exp, name)
)


class SandboxViolation(PermissionError):
    """越权操作（SQL 越权 / 工具不在白名单 / 路径越界）。"""


def _load_column_policy() -> tuple[set[str], set[str], dict[str, set[str]], dict[str, set[str]]]:
    """返回 (暴露表集合, PII 列, restricted 列按表, 所有 restricted 列名)。"""
    data = yaml.safe_load(TABLES_YAML.read_text(encoding="utf-8")) or {}
    exposed: set[str] = set()
    pii: set[str] = set()
    restricted_by_table: dict[str, set[str]] = {}
    for t in data.get("tables", []):
        name = t["name"]
        if t.get("expose", True):
            exposed.add(name)
        rc = {c["n"] for c in t["columns"] if c.get("exposure") == "restricted"}
        pc = {c["n"] for c in t["columns"] if c.get("exposure") == "pii"}
        if rc:
            restricted_by_table[name] = rc
        pii |= pc
    restricted_all = set().union(*restricted_by_table.values()) if restricted_by_table else set()
    return exposed, pii, restricted_by_table, restricted_all


def guard_sql(sql: str, *, allowed_restricted: set[str] | None = None) -> list[str]:
    """SQL 越权检查：返回违规理由列表（空 = 放行）。纯函数，不连库。"""
    allowed_restricted = set(allowed_restricted or [])
    exposed, pii_cols, restricted_by_table, restricted_all = _load_column_policy()
    errs: list[str] = []
    if not isinstance(sql, str) or not sql.strip():
        return ["SQL 为空"]
    try:
        statements = sqlglot.parse(sql)
    except Exception as e:  # noqa: BLE001
        return [f"SQL 无法解析（不在白名单形态内）：{str(e).splitlines()[0]}"]
    statements = [s for s in statements if s is not None]
    if not statements:
        return ["SQL 为空"]

    for st in statements:
        sname = type(st).__name__
        if not isinstance(st, ALLOWED_TOP_NODES):
            errs.append(f"语句类型不允许：{sname}（只许 SELECT / CREATE / INSERT / UPDATE / DELETE / DROP / ALTER）")
            continue

        # ---- 表引用：必须全限定；只读 exposed 的 adadm 表；写只许 dev ----
        for t in st.find_all(exp.Table):
            db = (t.db or "").lower()
            name = (t.name or "").lower()
            if not db:
                errs.append(f"表引用必须全限定：{t.sql()}（用 adadm.<表> 或 dev.<表>）")
                continue
            if db == READONLY_SCHEMA:
                if name and name not in exposed:
                    errs.append(f"表不可读：adadm.{name}（未暴露 / 不在白名单）")
            elif db != WORK_SCHEMA:
                errs.append(f"跨 schema 访问被拒：{db}.{name}（只允许读 adadm、写 work）")

        # ---- 写语句只能落 work schema ----
        if isinstance(st, WRITE_NODES):
            if isinstance(st, exp.Create) and (st.args.get("kind") or "").upper() == "SCHEMA":
                node = st.this
                if isinstance(node, exp.Table) and (node.db or "").lower() == WORK_SCHEMA:
                    pass  # CREATE SCHEMA work 允许
                else:
                    errs.append(f"只允许 CREATE SCHEMA {WORK_SCHEMA}")
            else:
                node = st.this
                if isinstance(node, exp.Schema):
                    node = node.this
                if not isinstance(node, exp.Table):
                    errs.append(f"{sname} 的目标不是单表，拒绝：{st.sql()[:60]}")
                else:
                    db = (node.db or "").lower()
                    if db != WORK_SCHEMA:
                        errs.append(
                            f"写操作必须落工作 schema {WORK_SCHEMA}：{sname} {(db + '.') if db else ''}{node.name}"
                            f"（adadm 是只读库，任何节点不得直接改主库）"
                        )

        # ---- 列权限：PII 永不进 SQL；restricted 需显式授权 ----
        for c in st.find_all(exp.Column):
            cname = (c.name or "").lower()
            if cname in pii_cols:
                errs.append(f"PII 列禁止出现在 SQL：{cname}（PII 永不进 SQL / 不进 prompt）")
            elif cname in restricted_all and cname not in allowed_restricted:
                errs.append(f"restricted 列未授权：{cname}（须在规格 restricted_columns 显式声明并授权）")

        # ---- 含 restricted 列的表不许 SELECT * 绕过列权限 ----
        star_selects = [x for x in st.find_all(exp.Star) if isinstance(x.parent, exp.Select)]
        if star_selects:
            for t in st.find_all(exp.Table):
                if t.db and (t.name or "").lower() in restricted_by_table:
                    errs.append(
                        f"表 {t.name} 含 restricted 列，不允许 SELECT *，请显式列出查询列"
                    )
                    break
    return errs


class Sandbox:
    """一次 run 的隔离工作区：``runs/<run_id>/{work.duckdb,files/}``。"""

    def __init__(self, run_id: str, *, runs_dir: Path | str | None = None,
                 base_db: Path | str | None = None,
                 allowed_restricted: set[str] | None = None):
        if not RUN_ID_RE.match(str(run_id)) or ".." in str(run_id):
            raise ValueError(f"run_id 非法：{run_id!r}（只许字母数字与 _.-）")
        self.run_id = str(run_id)
        self.runs_dir = Path(runs_dir) if runs_dir else RUNS
        self.base_db = Path(base_db) if base_db else base_db_path()
        self.run_dir = (self.runs_dir / self.run_id).resolve()
        if self.run_dir.parent != self.runs_dir.resolve():
            raise ValueError(f"run_dir 越界：{self.run_dir}")
        if not self.base_db.exists():
            raise FileNotFoundError(f"底库不存在：{self.base_db}（先跑 scripts/gen_data.py && scripts/load.py）")
        self.files_dir = self.run_dir / "files"
        self.work_db = self.run_dir / "work.duckdb"
        self.allowed_restricted = set(allowed_restricted or [])
        self.run_dir.mkdir(parents=True, exist_ok=True)
        self.files_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(self.base_db, self.work_db)
        self.con = duckdb.connect(str(self.work_db))

    # ---- 工具白名单入口 ----
    def call(self, tool: str, **kwargs):
        if tool not in ALLOWED_TOOLS:
            raise SandboxViolation(
                f"工具不在白名单：{tool!r}（只允许 {sorted(ALLOWED_TOOLS)}）"
            )
        return getattr(self, tool)(**kwargs)

    def execute_sql(self, sql: str) -> dict:
        errs = guard_sql(sql, allowed_restricted=self.allowed_restricted)
        if errs:
            raise SandboxViolation("；".join(errs))
        cur = self.con.execute(sql)
        rows, cols = [], []
        if cur.description:
            cols = [d[0] for d in cur.description]
            rows = [list(r) for r in cur.fetchall()]
        return {"columns": cols, "rows": rows, "row_count": len(rows)}

    # ---- 文件工具：只在 run 目录内，语义层 / 配置 / DDL 只读 ----
    def _safe_path(self, name: str, *, for_write: bool = False) -> Path:
        p = Path(name)
        if not str(name).strip():
            raise SandboxViolation("文件名为空")
        if p.is_absolute():
            raise SandboxViolation(f"只允许 run 工作区内相对路径：{name}")
        low_parts = [x.lower() for x in p.parts]
        if any(x in PROTECTED_DIRS for x in low_parts):
            raise SandboxViolation(f"语义层 / 配置 / DDL 目录只读，禁止{'写' if for_write else '读'}：{name}")
        target = (self.files_dir / p).resolve()
        files_root = self.files_dir.resolve()
        if target != files_root and not str(target).startswith(str(files_root) + os.sep):
            raise SandboxViolation(f"路径越界：{name}")
        return target

    def write_file(self, name: str, content: str) -> str:
        target = self._safe_path(name, for_write=True)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return target.relative_to(self.files_dir).as_posix()

    def read_file(self, name: str) -> str:
        target = self._safe_path(name)
        if not target.exists():
            raise FileNotFoundError(f"文件不存在：{name}")
        return target.read_text(encoding="utf-8")

    # ---- 生命周期 ----
    def reset(self) -> None:
        """重置：删掉整个 run 目录（work.duckdb 副本与产物），底库字节不变。"""
        try:
            if getattr(self, "con", None) is not None:
                self.con.close()
                self.con = None
        finally:
            if self.run_dir.exists():
                shutil.rmtree(self.run_dir)

    def close(self) -> None:
        if getattr(self, "con", None) is not None:
            self.con.close()
            self.con = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False
