#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""阶段 2 自测：沙箱底座与工具权限。

覆盖飞书阶段 2 的验收项，每条越权路都写反例（并配正例防「全拒」）：
  1. 建表落工作 schema dev、读 adadm 只读库成功；底库字节不变
  2. 每 run 独立 work.duckdb；跑完 reset 即删副本，重开回到干净底库
  3. 工具白名单：只许 execute_sql / read_file / write_file；产物只落 runs/<run_id>/files/
  4. 越权拒答 ≥3 类：写 adadm / 跨 schema 写 / 读 PII 列 / SELECT * 绕过 restricted /
     未授权 restricted 列 / ATTACH·COPY·PRAGMA 非白名单语句 / 未全限定表名
  5. 语义层 / config / sql 目录禁止读写（write_file 改 semantic/tables.yaml 被拒）

用法：python eval/test_devagent_stage2.py
"""

from __future__ import annotations

import hashlib
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from adquest.devagent.sandbox import (  # noqa: E402
    ALLOWED_TOOLS, Sandbox, SandboxViolation, guard_sql,
)

BASE_DB = ROOT / "adquest.duckdb"


def sha(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def main() -> int:
    ok = total = 0

    def chk(name: str, cond: bool, note: str = "") -> None:
        nonlocal ok, total
        total += 1
        ok += bool(cond)
        print(f"{'OK  ' if cond else 'FAIL'} {name}" + (f" — {note}" if note and not cond else ""))

    base_sha = sha(BASE_DB)
    chk("工具白名单 = execute_sql / read_file / write_file",
        ALLOWED_TOOLS == frozenset({"execute_sql", "read_file", "write_file"}))

    with tempfile.TemporaryDirectory() as td:
        runs = Path(td) / "runs"
        sb = Sandbox("t1", runs_dir=runs)
        try:
            # ---------- 1. 正例：建表落 work，读 adadm ----------
            r = sb.call("execute_sql", sql="create schema if not exists dev")
            chk("允许 CREATE SCHEMA dev", r["row_count"] == 0)

            ddl = ("create table dev.buy_agg as "
                   "select group_id, sum(ad_cost) as cost "
                   "from adadm.mid_buy_convert_1d where dt = '20261201' group by group_id")
            sb.call("execute_sql", sql=ddl)
            q = ("select group_id, cost from dev.buy_agg order by cost desc, group_id limit 3")
            r1 = sb.call("execute_sql", sql=q)
            r2 = sb.call("execute_sql", sql=q)
            chk("建表落工作 schema 并读出结果（不碰 adadm）",
                r1["row_count"] == 3 and r1["columns"] == ["group_id", "cost"], str(r1)[:160])
            chk("同一条查询两次结果一致（可复现）", r1["rows"] == r2["rows"])

            # adadm 只读库内原表未被改动：行数与快照日计数与底库一致
            r = sb.call("execute_sql", sql=(
                "select count(*) as n from adadm.mid_buy_convert_1d where dt = '20261201'"))
            import duckdb
            c0 = duckdb.connect(str(BASE_DB), read_only=True)
            want = c0.execute(
                "select count(*) from adadm.mid_buy_convert_1d where dt = '20261201'").fetchone()[0]
            c0.close()
            chk("adadm 数据未被改动（与底库对账一致）", r["rows"][0][0] == want, f"{r['rows']} vs {want}")

            # ---------- 2. 文件工具：产物只落 run 目录 ----------
            sb.call("write_file", name="out/agg.sql", content=ddl)
            got = sb.call("read_file", name="out/agg.sql")
            on_disk = (sb.files_dir / "out" / "agg.sql").exists()
            chk("write_file / read_file 只落 runs/<run_id>/files/ 且内容一致",
                got == ddl and on_disk)

            for label, fn in (
                ("write_file 改语义层 semantic/tables.yaml", lambda: sb.call("write_file", name="semantic/tables.yaml", content="x")),
                ("read_file 读语义层 semantic/tables.yaml", lambda: sb.call("read_file", name="semantic/tables.yaml")),
                ("write_file 绝对路径越界", lambda: sb.call("write_file", name=str(ROOT / "evil.txt"), content="x")),
                ("read_file 父目录穿越 ../x", lambda: sb.call("read_file", name="../../adquest.duckdb")),
            ):
                try:
                    fn()
                    blocked = False
                    msg = "竟然放行"
                except SandboxViolation as e:
                    blocked = True
                    msg = str(e)
                chk(f"拒绝：{label}", blocked, msg)

            try:
                sb.call("edit_semantic", path="semantic/tables.yaml")
                blocked = False
                msg = "竟然放行"
            except SandboxViolation as e:
                blocked = True
                msg = str(e)
            chk("拒绝：工具名不在白名单（edit_semantic）", blocked, msg)

            # ---------- 3. 越权 SQL 反例 ----------
            neg = [
                ("写 adadm（建表）", "create table adadm.evil as select 1 as x"),
                ("写 adadm（DELETE）", "delete from adadm.dim_industry_df"),
                ("写 adadm（DROP）", "drop table adadm.dim_industry_df"),
                ("写 adadm（ALTER）", "alter table adadm.dim_industry_df add column x int"),
                ("跨 schema 写（other）", "create table other.t as select 1 as x"),
                ("未全限定表名", "select * from dim_industry_df"),
                ("读 PII 列", "select user_id from adadm.mid_user_tag_1d"),
                ("读未暴露表", "select * from adadm.adm_algo_feature_ds"),
                ("restricted 列未授权", "select pay_amt from adadm.mid_buy_convert_1d"),
                ("SELECT * 绕过 restricted", "select * from adadm.mid_buy_convert_1d"),
                ("COPY 导出", "copy (select 1 as x) to 'out.csv'"),
                ("PRAGMA 语句", "pragma version"),
            ]
            for label, bad_sql in neg:
                errs = guard_sql(bad_sql)
                try:
                    sb.execute_sql(bad_sql)
                    raised = False
                except SandboxViolation:
                    raised = True
                chk(f"拒绝：{label}", bool(errs) and raised, str(errs)[:120])

            # 正例：授权后 restricted 列可读（对照，证明不是一刀切）
            sb_g = Sandbox("t_grant", runs_dir=runs, allowed_restricted={"pay_amt"})
            try:
                rg = sb_g.execute_sql(
                    "select pay_amt from adadm.mid_buy_convert_1d where dt = '20261201' limit 1")
                chk("授权 restricted 列后放行（与未授权反例成对）", rg["row_count"] == 1)
            finally:
                sb_g.reset()

            # 对照：普通列 + count(*) 正常放行
            rc = sb.execute_sql("select count(*) from adadm.mid_buy_convert_1d")
            chk("count(*) 与普通列查询正常放行（防收得过紧）", rc["row_count"] == 1)

            # ---------- 4. 每 run 独立 + 跑完可重置 ----------
            other = Sandbox("t2", runs_dir=runs)
            try:
                try:
                    other.execute_sql("select * from dev.buy_agg")
                    isolated = False
                except Exception:  # noqa: BLE001  另一 run 看不到本 run 的 work 表
                    isolated = True
                chk("每 run 独立 work.duckdb（t2 看不到 t1 的 dev.buy_agg）", isolated)
            finally:
                other.reset()

            work_db = sb.work_db
            sb.reset()
            chk("reset 删除 run 副本（work.duckdb 不在了）", not work_db.exists())
            sb2 = Sandbox("t1", runs_dir=runs)
            try:
                n = sb2.execute_sql(
                    "select count(*) from adadm.mid_buy_convert_1d")["rows"][0][0]
                work_tables = [x[0] for x in sb2.con.execute(
                    "select table_name from information_schema.tables "
                    "where table_schema = 'dev'").fetchall()]
                chk("reset 后可重开干净底库（t1 不再有 dev.buy_agg）",
                    n > 0 and "buy_agg" not in work_tables, f"n={n} work={work_tables}")
            finally:
                sb2.reset()
        finally:
            try:
                sb.close()
            except Exception:  # noqa: BLE001
                pass

    chk("底库 adquest.duckdb 字节未变（读写分离）", sha(BASE_DB) == base_sha)

    print(f"\n{ok} / {total} 通过")
    return 0 if ok == total else 1


if __name__ == "__main__":
    raise SystemExit(main())
