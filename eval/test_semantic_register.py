#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""P0-1 自测：交付表上线后自动登记语义库（``semantic_register.register``，2026-12-17）。

要求（用户 2026-12-17）：交付表发布上线后必须**自动**成为语义库合法成员——
补 ``data/<table>.csv``、``sql/schema.sql``、``semantic/tables.yaml``、重生成 ``sql/schema_hive.sql``，
并跑 ``semantic/loader.py`` + ``scripts/check_naming.py`` 验证；验证不过回滚（发布本身不回滚）。

全部在临时克隆仓库里跑真校验链（不碰真实底库 / 语义层文件）。

用法：python eval/test_semantic_register.py
"""
from __future__ import annotations

import copy
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
os.environ.setdefault("ADQUEST_NO_PUBLISH", "1")

import duckdb  # noqa: E402
import yaml  # noqa: E402

from adquest.devagent import semantic_register as sr  # noqa: E402

_CLONE_FILES = [
    "semantic/tables.yaml", "semantic/metrics.yaml", "semantic/loader.py",
    "sql/schema.sql", "sql/schema_hive.sql",
    "scripts/gen_hive_ddl.py", "scripts/check_naming.py", "adquest.duckdb",
]

_SPEC = {
    "target": {"table": "mid_demo_delivery_1d", "layer": "mid", "grain": "group_id × dt"},
    "output_columns": [
        {"name": "group_id", "cn": "投放单元 ID", "type": "string"},
        {"name": "principle_id", "cn": "委托人 ID", "type": "string"},
        {"name": "dt", "cn": "分区日期", "type": "string"},
        {"name": "ad_cost", "cn": "投放消耗", "type": "decimal"},
        {"name": "pay_amt", "cn": "付费金额", "type": "decimal"},
    ],
    "restricted_columns": ["pay_amt"],
}


def _clone(tmp: Path, name: str = "repo") -> Path:
    repo = tmp / name
    for rel in _CLONE_FILES:
        dst = repo / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / rel, dst)
    (repo / "data").mkdir(exist_ok=True)
    return repo


def _kw(repo: Path) -> dict:
    return {"root": repo,
            "tables_yaml": repo / "semantic/tables.yaml",
            "schema_sql": repo / "sql/schema.sql",
            "data_dir": repo / "data"}


def _make_delivery(db: Path) -> None:
    con = duckdb.connect(str(db))
    con.execute(
        "CREATE OR REPLACE TABLE adadm.mid_demo_delivery_1d ("
        "group_id VARCHAR, principle_id VARCHAR, dt VARCHAR, "
        "ad_cost DECIMAL(18,2), pay_amt DECIMAL(18,2))")
    con.execute(
        "INSERT INTO adadm.mid_demo_delivery_1d VALUES "
        "('g1','p1','20261212',10.50,3.20),"
        "('g2','p1','20261212',7.00,NULL),"
        "('g3','p2','20261213',1.00,2.00)")
    con.close()


def main() -> int:
    ok = total = 0

    def chk(name: str, cond: bool, note: str = "") -> None:
        nonlocal ok, total
        total += 1
        ok += bool(cond)
        print(f"{'OK  ' if cond else 'FAIL'} {name}" + (f" — {note}" if note and not cond else ""))

    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)

        # ---------- 1. 正常登记：DDL / CSV / YAML / Hive 四处补齐 + 真校验链通过 ----------
        repo = _clone(tmp, "ok")
        db = repo / "adquest.duckdb"
        _make_delivery(db)
        res = sr.register(_SPEC, db, **_kw(repo))
        chk("登记成功：steps = csv/schema/tables/hive/verified（真实 loader + check_naming 跑过）",
            res.get("registered") is True
            and res.get("steps") == ["csv", "schema", "tables", "hive", "verified"]
            and res.get("rows") == 3,
            str(res)[:240])
        entry = [t for t in yaml.safe_load(
            (repo / "semantic/tables.yaml").read_text(encoding="utf-8"))["tables"]
            if t["name"] == "mid_demo_delivery_1d"]
        e = entry[0] if entry else {}
        colmap = {c["n"]: c for c in e.get("columns") or []}
        chk("tables.yaml 条目：grain/唯一键取规格，受限列标 exposure=restricted，中文名取 output_columns",
            len(entry) == 1 and e.get("expose") is True and e.get("layer") == "mid"
            and e.get("grain") == "group_id × dt"
            and e.get("unique_keys") == [["group_id", "dt"]]
            and colmap.get("pay_amt", {}).get("exposure") == "restricted"
            and colmap.get("ad_cost", {}).get("type") == "decimal(18,2)"
            and colmap.get("ad_cost", {}).get("cn") == "投放消耗"
            and colmap.get("group_id", {}).get("cn") == "投放单元 ID",
            str(e)[:200])
        schema_txt = (repo / "sql/schema.sql").read_text(encoding="utf-8")
        hive_txt = (repo / "sql/schema_hive.sql").read_text(encoding="utf-8")
        csv_lines = (repo / "data/mid_demo_delivery_1d.csv").read_text(
            encoding="utf-8").strip().splitlines()
        chk("schema.sql / schema_hive.sql 追加目标表 DDL，data/*.csv 落 3 行 + 表头",
            schema_txt.count("CREATE OR REPLACE TABLE adadm.mid_demo_delivery_1d") == 1
            and "PRIMARY KEY" not in schema_txt.split("mid_demo_delivery_1d")[-1]
            and "CREATE TABLE IF NOT EXISTS adadm.mid_demo_delivery_1d" in hive_txt
            and "PARTITIONED BY (dt string)" in hive_txt.split("mid_demo_delivery_1d")[1]
            and csv_lines[0] == "group_id,principle_id,dt,ad_cost,pay_amt"
            and len(csv_lines) == 4,
            f"csv={csv_lines[:2]}")

        # ---------- 2. 幂等：重复登记不重复追加 ----------
        res2 = sr.register(_SPEC, db, **_kw(repo))
        chk("重复登记幂等：schema / yaml 仍各 1 处，不产生重复条目",
            res2.get("registered") is True
            and (repo / "sql/schema.sql").read_text(encoding="utf-8").count(
                "CREATE OR REPLACE TABLE adadm.mid_demo_delivery_1d") == 1
            and sum(1 for t in yaml.safe_load(
                (repo / "semantic/tables.yaml").read_text(encoding="utf-8"))["tables"]
                if t["name"] == "mid_demo_delivery_1d") == 1,
            str(res2)[:200])

        # ---------- 2.5 Windows GBK 代码页（webapp 子进程）下仍登记成功 ----------
        # 复现 2026-12-17 12:41 故障：loader.py 打印非 GBK 字符 → UnicodeEncodeError 被判失败回滚。
        repo_g = _clone(tmp, "gbk")
        dbg = repo_g / "adquest.duckdb"
        _make_delivery(dbg)
        old_io, old_utf8 = os.environ.get("PYTHONIOENCODING"), os.environ.get("PYTHONUTF8")
        os.environ["PYTHONIOENCODING"] = "gbk"
        os.environ.pop("PYTHONUTF8", None)
        try:
            r_gbk = sr.register(_SPEC, dbg, **_kw(repo_g))
        finally:
            if old_io is None:
                os.environ.pop("PYTHONIOENCODING", None)
            else:
                os.environ["PYTHONIOENCODING"] = old_io
            if old_utf8 is None:
                os.environ.pop("PYTHONUTF8", None)
            else:
                os.environ["PYTHONUTF8"] = old_utf8
        chk("外部 PYTHONIOENCODING=gbk（Windows webapp 子进程）→ 子进程强制 UTF-8，登记仍成功不回滚",
            r_gbk.get("registered") is True
            and "UnicodeEncodeError" not in str(r_gbk.get("error")),
            str(r_gbk)[:200])

        # ---------- 3. 拒绝登记（不碰任何文件）：全 NULL 列 / 唯一键不唯一 / 非法前缀 ----------
        repo_n = _clone(tmp, "nullcol")
        dbn = repo_n / "adquest.duckdb"
        con = duckdb.connect(str(dbn))
        con.execute("CREATE OR REPLACE TABLE adadm.mid_null_1d "
                    "(group_id VARCHAR, dt VARCHAR, bad_col BIGINT)")
        con.execute("INSERT INTO adadm.mid_null_1d VALUES ('g1','20261212',NULL)")
        con.close()
        y0 = (repo_n / "semantic/tables.yaml").read_text(encoding="utf-8")
        s0 = (repo_n / "sql/schema.sql").read_text(encoding="utf-8")
        r_null = sr.register({"target": {"table": "mid_null_1d", "layer": "mid",
                                         "grain": "group_id × dt"}}, dbn, **_kw(repo_n))
        chk("全 NULL 列 → 拒绝登记（加工口径漏列）且语义层 / schema / data 全未动",
            r_null.get("registered") is False and "全 NULL" in str(r_null.get("error"))
            and (repo_n / "semantic/tables.yaml").read_text(encoding="utf-8") == y0
            and (repo_n / "sql/schema.sql").read_text(encoding="utf-8") == s0
            and not (repo_n / "data/mid_null_1d.csv").exists(),
            str(r_null)[:160])

        repo_d = _clone(tmp, "dupkey")
        dbd = repo_d / "adquest.duckdb"
        con = duckdb.connect(str(dbd))
        con.execute("CREATE OR REPLACE TABLE adadm.mid_dup_1d (group_id VARCHAR, dt VARCHAR)")
        con.execute("INSERT INTO adadm.mid_dup_1d VALUES ('g1','20261212'),('g1','20261212')")
        con.close()
        r_dup = sr.register({"target": {"table": "mid_dup_1d", "layer": "mid",
                                        "grain": "group_id × dt"}}, dbd, **_kw(repo_d))
        chk("grain 键不唯一 → 拒绝登记（连上去会放大数值）",
            r_dup.get("registered") is False and "不唯一" in str(r_dup.get("error"))
            and not (repo_d / "data/mid_dup_1d.csv").exists(),
            str(r_dup)[:160])

        r_pref = sr.register({"target": {"table": "tmp_scratch_1d", "layer": "tmp",
                                         "grain": "group_id × dt"}}, db,
                             **{**_kw(repo), "tables_yaml": repo / "semantic/tables.yaml"})
        chk("表名前缀不在 mid/adm/dim → 拒绝登记（命名守卫会拦）",
            r_pref.get("registered") is False and "前缀" in str(r_pref.get("error")),
            str(r_pref)[:160])

        # ---------- 4. 下游失败必须回滚（三份文本 + csv 恢复原状） ----------
        repo_r = _clone(tmp, "rollback")
        dbr = repo_r / "adquest.duckdb"
        con = duckdb.connect(str(dbr))
        con.execute("CREATE OR REPLACE TABLE adadm.mid_rb_1d (group_id VARCHAR, dt VARCHAR)")
        con.execute("INSERT INTO adadm.mid_rb_1d VALUES ('g1','20261212')")
        con.close()
        (repo_r / "scripts/gen_hive_ddl.py").write_text("raise SystemExit('boom')\n",
                                                         encoding="utf-8")
        before = {p: (repo_r / p).read_text(encoding="utf-8")
                  for p in ("semantic/tables.yaml", "sql/schema.sql", "sql/schema_hive.sql")}
        r_rb = sr.register({"target": {"table": "mid_rb_1d", "layer": "mid",
                                       "grain": "group_id × dt"}}, dbr, **_kw(repo_r))
        after = {p: (repo_r / p).read_text(encoding="utf-8") for p in before}
        chk("Hive 派生失败 → 目录文本逐字节回滚、csv 不留，返回 error 不抛异常",
            r_rb.get("registered") is False and "回滚" in str(r_rb.get("error"))
            and before == after and not (repo_r / "data/mid_rb_1d.csv").exists(),
            str(r_rb)[:160])

        # ---------- 5. 工作流接线：副本库发布不登记语义层（只在真实底库登记） ----------
        wf_src = (ROOT / "src/adquest/devagent/workflow.py").read_text(encoding="utf-8")
        chk("publish_delivery 已接线：发布成功后调 semantic_register.register，且仅真实底库触发"
            "（副本库 skipped）",
            "semantic_register.register(spec, db)" in wf_src
            and "is_real_db" in wf_src
            and 'reg = {"registered": False, "skipped": True}' in wf_src)

    print(f"\n{ok} / {total} 通过")
    return 0 if ok == total else 1


if __name__ == "__main__":
    raise SystemExit(main())
