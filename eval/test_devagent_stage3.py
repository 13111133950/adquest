#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""阶段 3 自测：Developer 单角色最小闭环（冻结 spec → DDL + SQL → 静态校验 → 沙箱执行）。

覆盖飞书阶段 3 验收项：
  1. 单条任务（A1）DDL + 加工 SQL 在沙箱执行成功：建表、行数、主键唯一、逐列对账一致
  2. 产物落文件（runs/<run_id>/files/ddl.sql / load.sql），不靠上下文传递
  3. 静态校验 0 违规：R1–R19（复用 check_sql）+ check_naming + check_dialect
  4. 反例必拦：命名不合规 / 方言禁用写法 / 窗口越界（各 1 例以上）
  5. 只读冻结规格：未冻结 / 冻结文件被改都拒绝；未授权 restricted 列被拦
  6. 超出最小闭环形态（B1 多窗口派生列）显式抛错，不硬写一条看起来对的 SQL

用法：python eval/test_devagent_stage3.py
"""

from __future__ import annotations

import copy
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import duckdb  # noqa: E402

from adquest.devagent import developer  # noqa: E402
from adquest.devagent.sandbox import WORK_SCHEMA  # noqa: E402
from adquest.devagent.spec import analyst, validate  # noqa: E402

sem = validate.load_semantics()
entries = {e["id"]: e for e in analyst.load_tasks()}

def main() -> int:
    ok = total = 0

    def chk(name: str, cond: bool, note: str = "") -> None:
        nonlocal ok, total
        total += 1
        ok += bool(cond)
        print(f"{'OK  ' if cond else 'FAIL'} {name}" + (f" — {note}" if note and not cond else ""))

    # ---------- 1. A1 草案与冻结 ----------
    spec_a1 = analyst.draft_spec(entries["A1"], sem)
    chk("A1 草案过规格校验且显式授权 pay_amt（restricted_columns）",
        validate.validate_spec(spec_a1, sem=sem) == []
        and spec_a1.get("restricted_columns") == ["pay_amt"],
        str(spec_a1.get("restricted_columns")))

    with tempfile.TemporaryDirectory() as td:
        td_path = Path(td)
        specs = td_path / "specs"
        runs = td_path / "runs"
        analyst.freeze(spec_a1, specs, confirm=True, frozen_at="2026-12-16T00:00:00+08:00")

        # 只拿冻结 spec：未冻结（只有 json 无 manifest）必须拒
        draft_only = td_path / "draft_only"
        draft_only.mkdir()
        (draft_only / "A1.json").write_text(
            json.dumps(spec_a1, ensure_ascii=False), encoding="utf-8")
        unfrozen_blocked = False
        try:
            developer.run_frozen("A1", draft_only, run_id="should_fail", runs_dir=runs)
        except analyst.SpecError:
            unfrozen_blocked = True
        chk("未冻结的 spec 被 Developer 拒绝（只读冻结目录）", unfrozen_blocked)

        # 冻结文件被改一字节也必须拒（Developer 入口再验一次）
        tampered = td_path / "tampered"
        analyst.freeze(spec_a1, tampered, confirm=True)
        p = tampered / "A1.json"
        p.write_text(p.read_text(encoding="utf-8").replace("5000", "5001") +
                     "\n", encoding="utf-8")
        tamper_blocked = False
        try:
            developer.run_frozen("A1", tampered, run_id="should_fail2", runs_dir=runs)
        except analyst.SpecError:
            tamper_blocked = True
        chk("冻结文件被改后被 Developer 拒绝（校验和不符）", tamper_blocked)

        # ---------- 2. 最小闭环执行 ----------
        res = developer.run_frozen("A1", specs, run_id="stage3_A1", runs_dir=runs)
        chk("A1 闭环返回成功且静态校验 0 违规",
            res["validation"]["ok"] and res["validation"]["violations"] == [])
        chk("回刷窗口=full 取源表全跨度（20260527–20261212）",
            res["window"] == {"start": "20260527", "end": "20261212", "mode": "full"},
            str(res["window"]))
        chk("产物落文件 ddl.sql / load.sql（runs/stage3_A1/files/）",
            (runs / "stage3_A1" / "files" / "ddl.sql").exists()
            and (runs / "stage3_A1" / "files" / "load.sql").exists())
        chk("文件内容与返回的 SQL 一致",
            (runs / "stage3_A1" / "files" / "ddl.sql").read_text(encoding="utf-8") == res["ddl_sql"]
            and (runs / "stage3_A1" / "files" / "load.sql").read_text(encoding="utf-8") == res["load_sql"])
        chk("规格检索片段非空且命中源表单元（混合或 BM25 兜底）",
            res["context"]["backend"] in ("hybrid", "bm25-only")
            and any(u["unit"] == "field:mid_buy_convert_1d.group_id" for u in res["context"]["units"]),
            f"{res['context']['backend']} / {[u['unit'] for u in res['context']['units']][:3]}")
        chk("目标表 DDL 含 dt 字符串分区 + 主键(group_id, dt)",
            "dt VARCHAR" in res["ddl_sql"] and "PRIMARY KEY (group_id, dt)" in res["ddl_sql"])

        # ---------- 3. 执行结果验收（在 run 的工作副本上查） ----------
        con = duckdb.connect(res["work_db"], read_only=True)
        try:
            tables = [r[0] for r in con.execute(
                "select table_name from information_schema.tables where table_schema = ?",
                [WORK_SCHEMA]).fetchall()]
            chk("沙箱工作 schema dev 中建出目标表",
                tables == ["mid_buy_convert_group_1d"], str(tables))

            rows = con.execute(
                "select count(*) from dev.mid_buy_convert_group_1d").fetchone()[0]
            expect_rows = con.execute(
                "select count(*) from (select group_id, dt from adadm.mid_buy_convert_1d "
                "group by 1, 2)").fetchone()[0]
            chk("装载行数 = 底表按 (group_id, dt) 分组数", rows == expect_rows and rows > 0,
                f"{rows} vs {expect_rows}")

            dup = con.execute(
                "select count(*) from (select group_id, dt from dev.mid_buy_convert_group_1d "
                "group by 1, 2 having count(*) > 1)").fetchone()[0]
            chk("主键（group_id, dt）唯一", dup == 0, f"重复组 {dup}")

            null_pk = con.execute(
                "select count(*) from dev.mid_buy_convert_group_1d "
                "where group_id is null or dt is null").fetchone()[0]
            chk("主键列无 NULL", null_pk == 0)

            null_principle = con.execute(
                "select count(*) from dev.mid_buy_convert_group_1d where principle_id is null"
            ).fetchone()[0]
            chk("输出保留 principle_id 且非空", null_principle == 0)

            src_agg = con.execute(
                "select round(sum(ad_cost),2), sum(ad_expo_cnt), sum(ad_clk_cnt), "
                "sum(activate_cnt), sum(pay_cnt), round(sum(pay_amt),2) "
                "from adadm.mid_buy_convert_1d").fetchone()
            tgt_agg = con.execute(
                "select round(sum(ad_cost),2), sum(ad_expo_cnt), sum(ad_clk_cnt), "
                "sum(activate_cnt), sum(pay_cnt), round(sum(pay_amt),2) "
                "from dev.mid_buy_convert_group_1d").fetchone()
            chk("六项度量逐列对账一致（消耗/曝光/点击/激活/付费笔数/付费金额）",
                src_agg == tgt_agg, f"{src_agg} vs {tgt_agg}")

            per_key_src = con.execute(
                "select group_id, dt, round(sum(ad_cost),2) s from adadm.mid_buy_convert_1d "
                "group by 1,2 order by 1,2 limit 5").fetchall()
            per_key_tgt = con.execute(
                "select group_id, dt, round(ad_cost,2) s from dev.mid_buy_convert_group_1d "
                "order by 1,2 limit 5").fetchall()
            chk("逐组抽样对账一致（前 5 组 ad_cost）", per_key_src == per_key_tgt)
        finally:
            con.close()

        # ---------- 4. 反例：命名 / 方言 / 窗口越界必须被拦 ----------
        ddl_bad_name = res["ddl_sql"].replace(
            "dev.mid_buy_convert_group_1d", "dev.mid_buy_convert_group")
        errs = developer.validate_ddl(spec_a1, developer.plan_build(spec_a1, sem), ddl_bad_name)
        chk("命名不合规（缺 _1d 后缀）被 check_naming 规则拦下",
            any("[NAME]" in e or "[DDL]" in e for e in errs), str(errs[:2]))

        ddl_bad_layer = res["ddl_sql"].replace(
            "dev.mid_buy_convert_group_1d", "dev.adm_buy_convert_group_1d")
        errs = developer.validate_ddl(spec_a1, developer.plan_build(spec_a1, sem), ddl_bad_layer)
        chk("表名层前缀与规格不一致被拦下",
            any("不一致" in e for e in errs), str(errs[:2]))

        plan_a1 = developer.plan_build(spec_a1, sem)
        load_nvl = res["load_sql"].replace("SUM(ad_cost) AS ad_cost", "SUM(nvl(ad_cost, 0)) AS ad_cost")
        errs = developer.validate_load_sql(spec_a1, plan_a1, load_nvl, res["window"])
        chk("方言禁用写法 nvl( 被静态校验拦下（check_dialect + R5）",
            any("DIALECT" in e or "R5_DIALECT" in e for e in errs), str(errs[:2]))

        load_bad_window = res["load_sql"].replace("'20261212'", "'20261213'")
        errs = developer.validate_load_sql(spec_a1, plan_a1, load_bad_window, res["window"])
        chk("窗口越界（dt=20261213 超出 20260527–20261212）被 R19 拦下",
            any("R19_DT_OUT_OF_WINDOW" in e for e in errs), str(errs[:2]))

        # 修正验证：窗口内（落在窗口内但非默认值）不误报
        load_in_window = res["load_sql"].replace("'20260527'", "'20260601'")
        errs = developer.validate_load_sql(spec_a1, plan_a1, load_in_window, res["window"])
        chk("窗口内改写 dt 起止不误报（判据是越界不是不许改）", errs == [], str(errs[:2]))

        # 窗口规则：last_n=30 与越界拒绝
        w30 = developer.resolve_window({"mode": "last_n", "n": 30}, ("20260527", "20261212"))
        chk("last_n=30 计算正确（20261113–20261212）",
            w30["start"] == "20261113" and w30["end"] == "20261212", str(w30))
        too_wide = False
        try:
            developer.resolve_window({"mode": "last_n", "n": 500}, ("20260527", "20261212"))
        except developer.DeveloperError:
            too_wide = True
        chk("last_n 超出源表数据起点被拒（推不出边界不硬算）", too_wide)

        # ---------- 5. 列权限：未授权 restricted 必须被拦 ----------
        spec_no_auth = copy.deepcopy(spec_a1)
        spec_no_auth.pop("restricted_columns", None)
        errs = developer.validate_load_sql(spec_no_auth, plan_a1, res["load_sql"], res["window"])
        chk("未授权 restricted 列 pay_amt 被 R4_RESTRICTED 拦下",
            any("R4_RESTRICTED" in e and "pay_amt" in e for e in errs), str(errs[:2]))
        plan_blocked = False
        try:
            developer.plan_build(spec_no_auth, sem)
        except developer.DeveloperError:
            plan_blocked = True
        chk("计划阶段就拒绝未授权的 restricted 列（不先生成再拦）", plan_blocked)

        # ---------- 6. 修复一轮：只修确定性方言，不静默改窗口 ----------
        repaired = developer.repair_once(load_nvl, ["[DIALECT] NVL("])
        chk("repair_once 把 nvl( 修为 coalesce( 且复校通过",
            repaired is not None and "coalesce(" in repaired
            and developer.validate_load_sql(spec_a1, plan_a1, repaired, res["window"]) == [])
        chk("repair_once 不修窗口越界（不静默改日期）",
            developer.repair_once(load_bad_window, ["[R19_DT_OUT_OF_WINDOW] x"]) is None)

        # ---------- 7. 超出最小闭环形态显式抛错 ----------
        spec_multi = copy.deepcopy(spec_a1)
        spec_multi["source_tables"] = ["mid_traffic_1d", "mid_game_1d"]
        spec_multi.pop("build", None)
        multi_blocked = False
        try:
            developer.plan_build(spec_multi, sem)
        except developer.DeveloperError:
            multi_blocked = True
        chk("多源但未声明 build 计划（不在最小闭环）→ 显式抛错，不硬写错 SQL", multi_blocked)

    print(f"\n{ok} / {total} 通过")
    return 0 if ok == total else 1


if __name__ == "__main__":
    raise SystemExit(main())
