#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""阶段 3 扩展自测：A 类执行覆盖（多源汇聚 / 滚动窗口 / 比率 / 过滤聚合 / 维表链 / 星型 join）。

A1 走最小闭环（单源 + 可加列 SUM）；其余 14 条单表任务靠冻结 spec 的可选 `build` 块声明构建计划：
  · A3 两跳维表链（game→principle→industry）+ 行业×dt 度量星型 join，UV 类取 MAX；
  · A4 game_type 枚举两侧分别过滤聚合后 add_columns 相加（ltv_total=ltv_iaa+ltv_iap），pay_uv 取 MAX；
  · A5 dim_policy_df 维表 join 带 settle_cycle + payout_cnt=count_distinct(settle_id)，并与参考表对账（mode=report，差异只报告不拦）；
  · B1/B2/B5 滚动窗口（1d/7d/30d + 7d 日均），B3 两源合并 + 比率，B4 按 attrib_window 过滤聚合展开 5 列；
  · C1/C4 星型 join 回填 ltv 窗口并按新口径算 roi，C2 三源星型 + 点击归因 1d，C3 7d 滚动 + 新指标 pay_rate_7d。
Tester 从同一份计划派生可复算/对账/维表查表/枚举齐全/字面量/语义层同步用例，闭环可跑通。

用法：python eval/test_devagent_bc.py
"""

from __future__ import annotations

import copy
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
# P1-2：Developer 默认走 LLM；单测/离线基线注入确定性构建（不联网、可复现）
os.environ.setdefault("ADQUEST_DEV_MODE", "deterministic")

import duckdb  # noqa: E402
import yaml  # noqa: E402

from adquest.devagent import developer, loop, tester  # noqa: E402
from adquest.devagent.spec import analyst, validate  # noqa: E402

sem = validate.load_semantics()
entries = {e["id"]: e for e in analyst.load_tasks()}
BUILD_TASKS = ("A3", "A4", "A5", "B1", "B2", "B3", "B4", "B5",
               "C1", "C2", "C3", "C4")
EXPECT_ROWS = {"A3": 800, "A4": 16800, "A5": 4,
               "B1": 4800, "B2": 8000, "B3": 2400, "B4": 4000,
               "B5": 800, "C1": 2000, "C2": 2000, "C3": 2000, "C4": 300}


def main() -> int:
    ok = total = 0

    def chk(name: str, cond: bool, note: str = "") -> None:
        nonlocal ok, total
        total += 1
        ok += bool(cond)
        print(f"{'OK  ' if cond else 'FAIL'} {name}" + (f" — {note}" if note and not cond else ""))

    drafts = {}
    for e in entries.values():
        if analyst.is_spec_task(e):
            s = analyst.draft_spec(e, sem)
            drafts[e["id"]] = s

    # ---------- 1. build 计划与规格校验 ----------
    chk("14 份 spec 全部通过校验（含 build 计划语义层对照）",
        len(drafts) == 14 and all(not validate.validate_spec(s) for s in drafts.values()),
        str({k: validate.validate_spec(v)[:2] for k, v in drafts.items() if validate.validate_spec(v)}))
    chk("B1–B5 与 C1–C4 带显式 build 计划；A1 仍走最小闭环（无 build）",
        all("build" in drafts[t] for t in BUILD_TASKS) and "build" not in drafts["A1"])
    b3 = drafts["B3"]["build"]
    chk("B3 build：两源 + 合并 + 比率 revisit_rate=revisit_uv/active_uv",
        {s["table"] for s in b3["sources"]} == {"mid_revisit_1d", "mid_traffic_1d"}
        and b3["ratio_columns"] == [{"name": "revisit_rate", "num": "revisit_uv", "den": "active_uv"}])
    b1 = drafts["B1"]["build"]
    chk("B1 build：三窗 1d/7d/30d + 7d_avg 日均",
        [w["name"] for w in b1["window_columns"]] ==
        ["media_revenue_1d", "media_revenue_7d", "media_revenue_30d", "media_revenue_7d_avg"]
        and b1["window_columns"][-1].get("avg") is True)
    bad = dict(drafts["B1"])
    bad["build"] = {**drafts["B1"]["build"], "ratio_columns": [{"name": "x", "num": "nope", "den": "also_nope"}]}
    chk("build 校验反向：引用不存在的列被 validate 拦下",
        any("ratio_columns" in e or "num" in e for e in validate.validate_spec(bad)))

    # B4：按窗口过滤聚合展开 5 列（pay_uv 用 MAX 去重）
    b4 = drafts["B4"]["build"]
    b4_cols = {c["name"]: c for c in b4["day_columns"]}
    chk("B4 build：5 个窗口列按 attrib_window 过滤聚合 + pay_uv 取 MAX（additive=False）",
        all(b4_cols[n]["filter"] == {"attrib_window": w} and b4_cols[n]["col"] == "ltv_amt"
            for n, w in (("ltv_total_1d", "1d"), ("ltv_total_7d", "7d"),
                         ("ltv_total_30d", "30d"), ("ltv_total_90d", "90d"),
                         ("ltv_total_180d", "180d")))
        and b4_cols["pay_uv"]["filter"] == {"attrib_window": "7d"}
        and b4_cols["pay_uv"].get("agg") == "max"
        and b4["window_columns"] == [] and b4["ratio_columns"] == [] and b4["joins"] == [])

    # C1/C4：星型 join（基线 c=adm_custom_disclose_ds ⋈ 右表 l=mid_ltv_1d）
    for tid in ("C1", "C4"):
        bc = drafts[tid]["build"]
        chk(f"{tid} build：星型 LEFT JOIN 两源按 (principle_id, dt) + roi 比率 NULLIF 保护",
            {s["table"] for s in bc["sources"]} == {"adm_custom_disclose_ds", "mid_ltv_1d"}
            and bc["joins"] == [{"left": "c", "right": "l",
                                 "keys": ["principle_id", "dt"], "how": "left"}]
            and {r["name"] for r in bc["ratio_columns"]} == {"roi_7d", "roi_30d"})

    # C2：三源星型 join（归因 1d 点击 + 总激活），C3：7d 滚动 + 新指标 pay_rate_7d
    c2 = drafts["C2"]["build"]
    chk("C2 build：三源星型 LEFT JOIN + 点击归因 1d 过滤 + 归因率",
        {s["table"] for s in c2["sources"]} ==
        {"adm_buy_attrib_summary_ds", "mid_attrib_1d", "mid_buy_convert_1d"}
        and [(j["left"], j["right"]) for j in c2["joins"]] == [("b", "a"), ("b", "c")]
        and {c["name"]: c for c in c2["day_columns"]}["attrib_activate_cnt"]["filter"] ==
        {"attrib_type": "点击", "attrib_window": "1d"}
        and c2["ratio_columns"] == [{"name": "attrib_rate", "num": "attrib_activate_cnt",
                                     "den": "activate_cnt"}])
    c3 = drafts["C3"]["build"]
    chk("C3 build：7d 滚动（activate_cnt/pay_cnt）+ 新指标 pay_rate_7d",
        [w["name"] for w in c3["window_columns"]] == ["activate_cnt_7d", "pay_cnt_7d"]
        and all(w["days"] == 7 for w in c3["window_columns"])
        and c3["ratio_columns"] == [{"name": "pay_rate_7d", "num": "pay_cnt_7d",
                                     "den": "activate_cnt_7d"}])

    # A3：两跳维表链 + 行业×dt 度量星型 join；new_uv / revisit_uv 取 MAX
    a3 = drafts["A3"]["build"]
    chk("A3 build：两跳维表链（game→principle→industry）+ 行业×dt 度量星型 join，UV 取 MAX",
        [(j["left"], j["right"], j["keys"], j.get("columns")) for j in a3["joins"]] ==
        [("t", "g", ["game_id"], ["principle_id"]),
         ("t", "p", ["principle_id"], ["industry_id"]),
         ("t", "m", ["industry_id", "dt"], None)]
        and {c["name"]: c.get("agg") for c in a3["day_columns"]}["new_uv"] == "max"
        and {c["name"]: c.get("agg") for c in a3["day_columns"]}["revisit_uv"] == "max")

    # A4：枚举两侧分别过滤聚合 + pay_uv MAX + add_columns 相加
    a4 = drafts["A4"]["build"]
    a4_cols = {c["name"]: c for c in a4["day_columns"]}
    chk("A4 build：game_type 枚举两侧各判一份（IAA/IAP）+ pay_uv MAX + ltv_total=ltv_iaa+ltv_iap",
        a4_cols["ltv_iaa"]["filter"] == {"game_type": "IAA"}
        and a4_cols["ltv_iap"]["filter"] == {"game_type": "IAP"}
        and a4_cols["pay_uv"].get("agg") == "max"
        and a4["add_columns"] == [{"name": "ltv_total", "terms": ["ltv_iaa", "ltv_iap"]}]
        and a4["joins"] == [])

    # A5：维表 join 带 settle_cycle + count_distinct + 对账声明（report）
    a5 = drafts["A5"]["build"]
    a5_cols = {c["name"]: c for c in a5["day_columns"]}
    chk("A5 build：dim_policy_df 维表 join 带 settle_cycle + payout_cnt=count_distinct + 对账 mode=report",
        a5["joins"] == [{"left": "d", "right": "p", "keys": ["policy_id"],
                         "how": "left", "columns": ["settle_cycle"]}]
        and a5_cols["payout_cnt"]["agg"] == "count_distinct"
        and a5["reconcile_columns"] == [{"name": "payout_cnt", "table": "adm_policy_settle_ds",
                                         "col": "payout_cnt", "keys": ["policy_id", "dt"],
                                         "mode": "report"}])

    # build 校验反向：维表 join keys 不覆盖 unique_keys / 维表 join 排在度量 join 之后 / add_columns 引用未知列
    bad_a5 = copy.deepcopy(drafts["A5"])
    bad_a5["build"]["joins"][0]["keys"] = ["settle_cycle"]
    chk("build 校验反向：维表 join keys 不覆盖右表 unique_keys 被拦",
        any("唯一键" in e for e in validate.validate_spec(bad_a5, sem=sem)))
    bad_a3 = copy.deepcopy(drafts["A3"])
    bad_a3["build"]["joins"] = [bad_a3["build"]["joins"][2],
                                bad_a3["build"]["joins"][1],
                                bad_a3["build"]["joins"][0]]
    chk("build 校验反向：维表 join 排在度量 join 之后被拦",
        any("维表 join 必须排在度量 join 之前" in e for e in validate.validate_spec(bad_a3, sem=sem)))
    bad_a4 = copy.deepcopy(drafts["A4"])
    bad_a4["build"]["add_columns"][0]["terms"].append("nope")
    chk("build 校验反向：add_columns 引用不存在的列被拦",
        any("terms 必须引用" in e for e in validate.validate_spec(bad_a4, sem=sem)))

    # 冻结 + 生成 tests.yaml，再跑 Developer / Tester / Reviewer 闭环
    with tempfile.TemporaryDirectory() as td:
        p = Path(td)
        specs = p / "specs"
        tests_dir = p / "tests"
        runs = p / "runs"
        for tid, s in drafts.items():
            analyst.freeze(s, specs, confirm=True, frozen_at="2026-12-16T00:00:00+08:00")
        tester.generate_all(tests_dir, specs)

        # ---------- 2. 12 个 A/B/C 任务：Developer → Tester → Reviewer 闭环 ----------
        for tid in BUILD_TASKS:
            doc = yaml.safe_load((tests_dir / tid / "tests.yaml").read_text(encoding="utf-8"))
            manual = [f["id"] for f in doc["fixed_criteria"] if f["status"] != "covered"]
            chk(f"{tid} tests.yaml 固定判据全 covered（0 manual，不再是 manual 卡 Reviewer）",
                manual == [], str(manual))

        devs = {}
        for tid in BUILD_TASKS:
            dev = developer.run_frozen(tid, specs, run_id=f"dev_{tid}", runs_dir=runs)
            devs[tid] = dev
            chk(f"{tid} Developer 建表装载成功：rows={EXPECT_ROWS[tid]}",
                dev["rows"] == EXPECT_ROWS[tid], str(dev["rows"]))
            chk(f"{tid} 装载 SQL 过静态校验（R1–R19 + 方言，0 违规）",
                dev["validation"]["ok"] and dev["validation"]["violations"] == [])

        # ---------- 3. SQL 形态与数值正确性 ----------
        b1_sql = devs["B1"]["load_sql"]
        chk("B1 装载 SQL 为滚动窗口：1d/7d/30d 帧 + 日均 ÷7",
            "ROWS BETWEEN 0 PRECEDING AND CURRENT ROW" in b1_sql
            and "ROWS BETWEEN 6 PRECEDING AND CURRENT ROW" in b1_sql
            and "ROWS BETWEEN 29 PRECEDING AND CURRENT ROW" in b1_sql
            and "/ 7)" in b1_sql)
        b3_sql = devs["B3"]["load_sql"]
        chk("B3 装载 SQL 多源合并（UNION ALL 两源，不写 JOIN）+ 比率 NULLIF 保护",
            "adadm.mid_revisit_1d" in b3_sql and "adadm.mid_traffic_1d" in b3_sql
            and "UNION ALL" in b3_sql and "JOIN" not in b3_sql.upper()
            and "NULLIF(active_uv, 0)" in b3_sql)

        # B1 数值：目标表内按 ad_pos_id 分区自复算 7d/30d/avg，0 行不符
        con = duckdb.connect(devs["B1"]["work_db"], read_only=True)
        bad7 = con.execute("""
            SELECT COUNT(*) FROM (
              SELECT media_revenue_7d,
                     SUM(media_revenue_1d) OVER (PARTITION BY ad_pos_id ORDER BY dt
                         ROWS BETWEEN 6 PRECEDING AND CURRENT ROW) AS exp
              FROM dev.adm_media_monetize_ds) t
            WHERE ABS(CAST(media_revenue_7d AS DOUBLE) - exp) > 1e-3""").fetchone()[0]
        bada = con.execute("""
            SELECT COUNT(*) FROM dev.adm_media_monetize_ds
            WHERE ABS(CAST(media_revenue_7d_avg AS DOUBLE)
                      - CAST(media_revenue_7d AS DOUBLE) / 7) > 1e-3""").fetchone()[0]
        con.close()
        chk("B1 数值：7d 滚动合计与均值 ÷7 逐行复算 0 行不符",
            bad7 == 0 and bada == 0, f"bad7={bad7} bada={bada}")

        # B3 数值：比率一致；分母 0 行为 NULL
        con = duckdb.connect(devs["B3"]["work_db"], read_only=True)
        badr = con.execute("""
            SELECT COUNT(*) FROM dev.adm_game_revisit_ds
            WHERE active_uv IS NOT NULL AND active_uv <> 0 AND revisit_uv IS NOT NULL
              AND (revisit_rate IS NULL
                   OR ABS(CAST(revisit_rate AS DOUBLE)
                          - CAST(revisit_uv AS DOUBLE) / active_uv) > 1e-3)""").fetchone()[0]
        zeron = con.execute(
            "SELECT COUNT(*) FROM dev.adm_game_revisit_ds WHERE active_uv = 0").fetchone()[0]
        zbad = con.execute(
            "SELECT COUNT(*) FROM dev.adm_game_revisit_ds WHERE active_uv = 0 AND revisit_rate IS NOT NULL"
        ).fetchone()[0]
        con.close()
        chk("B3 数值：revisit_rate = revisit_uv ÷ active_uv 逐行一致", badr == 0, f"bad={badr}")
        chk("B3 分母为 0 的行复查（当前数据无零分母；有则必须 NULL）", zbad == 0, f"zero={zeron}")

        # B2 数值：ad_cost 7d_avg = 7d ÷ 7
        con = duckdb.connect(devs["B2"]["work_db"], read_only=True)
        b2bad = con.execute("""
            SELECT COUNT(*) FROM dev.adm_buy_convert_group_ds
            WHERE ABS(CAST(ad_cost_7d_avg AS DOUBLE) - CAST(ad_cost_7d AS DOUBLE) / 7) > 1e-3
               OR ABS(CAST(activate_cnt_7d_avg AS DOUBLE) - CAST(activate_cnt_7d AS DOUBLE) / 7) > 1e-3
        """).fetchone()[0]
        con.close()
        chk("B2 数值：ad_cost / activate_cnt 的 7d_avg 均 = 7d ÷ 7", b2bad == 0, f"bad={b2bad}")

        # B4 SQL 形态：按 attrib_window 过滤聚合（sum ELSE 0 / max 去重），无 JOIN 无 UNION
        b4_sql = devs["B4"]["load_sql"]
        chk("B4 装载 SQL 过滤聚合：5 个 SUM(CASE WHEN attrib_window=…) + pay_uv 用 MAX(CASE WHEN …)",
            all(f"a{'ttrib_window'} = '{w}'" in b4_sql
                for w in ("1d", "7d", "30d", "90d", "180d"))
            and "ELSE 0 END) AS ltv_total_7d" in b4_sql
            and "MAX(CASE WHEN attrib_window = '7d' THEN pay_uv END) AS pay_uv" in b4_sql
            and "JOIN" not in b4_sql.upper() and "UNION" not in b4_sql.upper())

        # C1/C4 SQL 形态：星型 LEFT JOIN + 右表按 join keys 先聚合（防扇出）+ 比率 NULLIF
        c1_sql = devs["C1"]["load_sql"]
        chk("C1 装载 SQL 星型 LEFT JOIN（c 基线 ⋈ l 聚合）且 roi 走 NULLIF 保护",
            "adadm.adm_custom_disclose_ds" in c1_sql and "adadm.mid_ltv_1d" in c1_sql
            and "LEFT JOIN" in c1_sql.upper() and "NULLIF(ad_cost_1d, 0)" in c1_sql
            and "UNION ALL" not in c1_sql.upper())
        c2_sql = devs["C2"]["load_sql"]
        chk("C2 装载 SQL 三源星型 LEFT JOIN（2 个 join）+ 点击归因 1d 过滤 + NULLIF 比率",
            c2_sql.upper().count("LEFT JOIN") == 2 and "attrib_type = '点击'" in c2_sql
            and "attrib_window = '1d'" in c2_sql and "NULLIF(activate_cnt, 0)" in c2_sql)
        c3_sql = devs["C3"]["load_sql"]
        chk("C3 装载 SQL 7d 滚动 + pay_rate_7d = pay_cnt_7d / activate_cnt_7d（NULLIF）",
            "ROWS BETWEEN 6 PRECEDING AND CURRENT ROW" in c3_sql
            and "NULLIF(activate_cnt_7d, 0)" in c3_sql)
        c4_sql = devs["C4"]["load_sql"]
        chk("C4 装载 SQL 与 C1 同口径但只投影 4 列（roi_7d / roi_30d）",
            "LEFT JOIN" in c4_sql.upper() and "NULLIF(ad_cost_1d, 0)" in c4_sql
            and "roi_7d" in devs["C4"]["ddl_sql"] and "roi_30d" in devs["C4"]["ddl_sql"]
            and "ad_cost_1d" not in devs["C4"]["ddl_sql"])

        # C2 数值：mid_attrib_1d 只覆盖近 60 天（20261014 起），更早分区归因列必须 NULL 不编数
        con = duckdb.connect(devs["C2"]["work_db"], read_only=True)
        c2_leak = con.execute("""
            SELECT COUNT(*) FROM dev.adm_buy_attrib_summary_ds
            WHERE dt < '20261014' AND (attrib_activate_cnt IS NOT NULL OR attrib_rate IS NOT NULL)
        """).fetchone()[0]
        c2_gap = con.execute("""
            SELECT COUNT(*) FROM dev.adm_buy_attrib_summary_ds
            WHERE dt < '20261014' AND activate_cnt IS NOT NULL
        """).fetchone()[0]
        con.close()
        chk("C2 数值：近 60 天外（dt < 20261014）归因列为 NULL，总激活照常落值（不编数）",
            c2_leak == 0 and c2_gap > 0, f"leak={c2_leak} gap={c2_gap}")

        # C3 数值：7d 滚动逐行回源复算（activate_cnt_7d / pay_cnt_7d → pay_rate_7d），0 行不符
        con = duckdb.connect(devs["C3"]["work_db"], read_only=True)
        c3_bad = con.execute("""
            WITH s AS (
              SELECT principle_id, dt, SUM(activate_cnt) AS a, SUM(pay_cnt) AS p
              FROM adadm.mid_buy_convert_1d GROUP BY 1, 2),
            r AS (
              SELECT principle_id, dt,
                     SUM(a) OVER (PARTITION BY principle_id ORDER BY dt
                                  ROWS BETWEEN 6 PRECEDING AND CURRENT ROW) AS a7,
                     SUM(p) OVER (PARTITION BY principle_id ORDER BY dt
                                  ROWS BETWEEN 6 PRECEDING AND CURRENT ROW) AS p7
              FROM s)
            SELECT COUNT(*) FROM dev.adm_buy_attrib_summary_ds t
            JOIN r USING (principle_id, dt)
            WHERE t.activate_cnt_7d IS NULL
               OR ABS(CAST(t.activate_cnt_7d AS DOUBLE) - r.a7) > 1e-3
               OR (r.a7 <> 0 AND t.pay_rate_7d IS NOT NULL
                   AND ABS(CAST(t.pay_rate_7d AS DOUBLE) - CAST(r.p7 AS DOUBLE) / r.a7) > 1e-3)
        """).fetchone()[0]
        con.close()
        chk("C3 数值：activate_cnt_7d 与 pay_rate_7d 逐行回源复算 0 行不符", c3_bad == 0, f"bad={c3_bad}")

        # C4 数值：30 天窗口行数与首末分区
        con = duckdb.connect(devs["C4"]["work_db"], read_only=True)
        c4_rng = con.execute("""
            SELECT MIN(dt), MAX(dt) FROM dev.adm_custom_disclose_ds
        """).fetchone()
        con.close()
        chk("C4 数值：自回刷窗口为最近 30 天（20261113–20261212）",
            tuple(c4_rng) == ("20261113", "20261212"), str(c4_rng))

        # A3 SQL 形态与数值：两跳维表链 + 度量星型 join；UV 按行业×dt 取 MAX
        a3_sql = devs["A3"]["load_sql"]
        chk("A3 装载 SQL 两跳维表链（dim_game_df → dim_principle_df）+ 度量星型 join（3 个 LEFT JOIN）",
            "adadm.mid_traffic_1d" in a3_sql and "adadm.dim_game_df" in a3_sql
            and "adadm.dim_principle_df" in a3_sql and "adadm.mid_game_1d" in a3_sql
            and a3_sql.upper().count("LEFT JOIN") == 3
            and "MAX(s0.new_uv)" in a3_sql
            and "GROUP BY dj2.industry_id, s0.dt" in a3_sql)
        con = duckdb.connect(devs["A3"]["work_db"], read_only=True)
        a3_shape = con.execute(
            "SELECT COUNT(*), COUNT(DISTINCT industry_id), COUNT(DISTINCT dt) "
            "FROM dev.mid_industry_cost_1d").fetchone()
        a3_bad_nv = con.execute("""
            WITH g AS (SELECT game_id, ANY_VALUE(principle_id) AS p FROM adadm.dim_game_df GROUP BY 1),
                 p AS (SELECT principle_id, ANY_VALUE(industry_id) AS i FROM adadm.dim_principle_df GROUP BY 1),
                 e AS (SELECT p.i AS industry_id, s.dt AS dt, MAX(s.new_uv) AS nv
                       FROM adadm.mid_traffic_1d s
                       JOIN g ON s.game_id = g.game_id
                       JOIN p ON g.p = p.principle_id
                       GROUP BY 1, 2)
            SELECT COUNT(*) FROM dev.mid_industry_cost_1d t JOIN e USING (industry_id, dt)
            WHERE t.new_uv <> e.nv
        """).fetchone()[0]
        a3_bad_rv = con.execute("""
            WITH e AS (SELECT industry_id, dt, MAX(revisit_uv) AS rv
                       FROM adadm.mid_game_1d GROUP BY 1, 2)
            SELECT COUNT(*) FROM dev.mid_industry_cost_1d t JOIN e USING (industry_id, dt)
            WHERE t.revisit_uv <> e.rv
        """).fetchone()[0]
        con.close()
        chk("A3 数值：800 行（4 行业 × 200 天），new_uv / revisit_uv 按行业×dt 取 MAX 逐行复算 0 行不符",
            tuple(a3_shape) == (800, 4, 200) and a3_bad_nv == 0 and a3_bad_rv == 0,
            f"shape={a3_shape} nv_bad={a3_bad_nv} rv_bad={a3_bad_rv}")

        # A4 SQL 形态与数值：枚举两侧各判一份 + ltv_total 相加 + pay_uv MAX
        a4_sql = devs["A4"]["load_sql"]
        chk("A4 装载 SQL：game_type='IAA'/'IAP' 两侧各自 SUM(CASE…) + (ltv_iaa + ltv_iap) 派生 + MAX(pay_uv)",
            "game_type = 'IAA'" in a4_sql and "game_type = 'IAP'" in a4_sql
            and "(ltv_iaa + ltv_iap) AS ltv_total" in a4_sql
            and "MAX(pay_uv) AS pay_uv" in a4_sql
            and "JOIN" not in a4_sql.upper() and "UNION" not in a4_sql.upper())
        con = duckdb.connect(devs["A4"]["work_db"], read_only=True)
        a4_wins = [r[0] for r in con.execute(
            "SELECT DISTINCT attrib_window FROM dev.mid_ltv_game_1d ORDER BY 1").fetchall()]
        a4_bad = con.execute("""
            WITH s AS (
              SELECT game_id, attrib_window, dt,
                     SUM(CASE WHEN game_type = 'IAA' THEN ltv_amt ELSE 0 END) AS iaa,
                     SUM(CASE WHEN game_type = 'IAP' THEN ltv_amt ELSE 0 END) AS iap,
                     MAX(pay_uv) AS pv
              FROM adadm.mid_ltv_1d GROUP BY 1, 2, 3)
            SELECT COUNT(*) FROM dev.mid_ltv_game_1d t JOIN s USING (game_id, attrib_window, dt)
            WHERE ABS(CAST(t.ltv_total AS DOUBLE) - (CAST(s.iaa AS DOUBLE) + CAST(s.iap AS DOUBLE))) > 1e-3
               OR t.pay_uv IS DISTINCT FROM s.pv
        """).fetchone()[0]
        a4_rows = con.execute("SELECT COUNT(*) FROM dev.mid_ltv_game_1d").fetchone()[0]
        con.close()
        chk("A4 数值：7 个归因窗口齐全、16800 行；ltv_total=iaa+iap 与 pay_uv=MAX 逐行复算 0 行不符",
            a4_rows == 16800 and len(a4_wins) == 7 and a4_bad == 0,
            f"rows={a4_rows} wins={a4_wins} bad={a4_bad}")

        # A5 SQL 形态与数值：维表 join 带 settle_cycle + count(distinct)；差异只报告不拦
        a5_sql = devs["A5"]["load_sql"]
        chk("A5 装载 SQL：dim_policy_df 维表 LEFT JOIN 带入 settle_cycle + COUNT(DISTINCT s0.settle_id)",
            "adadm.mid_settle_detail_1d" in a5_sql and "adadm.dim_policy_df" in a5_sql
            and "LEFT JOIN" in a5_sql.upper()
            and "COUNT(DISTINCT s0.settle_id) AS payout_cnt" in a5_sql
            and "GROUP BY s0.policy_id, dj1.settle_cycle, s0.dt" in a5_sql)
        con = duckdb.connect(devs["A5"]["work_db"], read_only=True)
        a5_rows = con.execute(
            "SELECT policy_id, settle_cycle, dt, payout_cnt FROM dev.mid_settle_policy_1d ORDER BY policy_id"
        ).fetchall()
        a5_src = con.execute(
            "SELECT policy_id, COUNT(DISTINCT settle_id) FROM adadm.mid_settle_detail_1d "
            "GROUP BY 1 ORDER BY 1").fetchall()
        a5_ref = con.execute(
            "SELECT policy_id, payout_cnt FROM adadm.adm_policy_settle_ds ORDER BY policy_id").fetchall()
        con.close()
        chk("A5 数值：4 行（POL01–04，settle_cycle=季度）；payout_cnt 真口径与源复算一致、与参考表差异如实存在（report 不拦）",
            [r[0] for r in a5_rows] == ["POL01", "POL02", "POL03", "POL04"]
            and all(r[1] == "季度" for r in a5_rows)
            and [(r[0], r[3]) for r in a5_rows] == [(r[0], r[1]) for r in a5_src]
            and [(r[0], r[3]) for r in a5_rows] != [(r[0], r[1]) for r in a5_ref],
            f"rows={a5_rows} src={a5_src} ref={a5_ref}")

        # ---------- 4. Tester 负例：坏 SQL 必挂 ----------
        tests_b1 = yaml.safe_load((tests_dir / "B1" / "tests.yaml").read_text(encoding="utf-8"))
        bad_sql = devs["B1"]["load_sql"].replace(
            "ROWS BETWEEN 6 PRECEDING AND CURRENT ROW", "ROWS BETWEEN 5 PRECEDING AND CURRENT ROW")
        rep_bad = tester.evaluate(drafts["B1"], tests_b1, devs["B1"]["ddl_sql"], bad_sql,
                                  run_id="neg_b1", runs_dir=runs,
                                  report_path=p / "neg_b1_report.json")
        failed_ids = [c["id"] for c in rep_bad["cases"] if not c["passed"]]
        chk("Tester 负例：B1 把 7d 窗口改错 1 天 → verdict=fail 且命中 window_recompute.media_revenue_7d",
            rep_bad["verdict"] == "fail" and "window_recompute.media_revenue_7d" in failed_ids,
            str(failed_ids[:6]))

        tests_b3 = yaml.safe_load((tests_dir / "B3" / "tests.yaml").read_text(encoding="utf-8"))
        bad_b3 = devs["B3"]["load_sql"].replace(
            "NULLIF(active_uv, 0)", "NULLIF(active_uv, 0) * 1.01")
        rep_b3 = tester.evaluate(drafts["B3"], tests_b3, devs["B3"]["ddl_sql"], bad_b3,
                                 run_id="neg_b3", runs_dir=runs,
                                 report_path=p / "neg_b3_report.json")
        b3_failed = [c["id"] for c in rep_b3["cases"] if not c["passed"]]
        chk("Tester 负例：B3 比率算错 1% → verdict=fail 且命中 ratio_safe.revisit_rate",
            rep_b3["verdict"] == "fail" and "ratio_safe.revisit_rate" in b3_failed,
            str(b3_failed[:6]))

        tests_c2 = yaml.safe_load((tests_dir / "C2" / "tests.yaml").read_text(encoding="utf-8"))
        bad_c2 = devs["C2"]["load_sql"].replace("attrib_type = '点击'", "attrib_type = '曝光'")
        rep_c2 = tester.evaluate(drafts["C2"], tests_c2, devs["C2"]["ddl_sql"], bad_c2,
                                 run_id="neg_c2", runs_dir=runs,
                                 report_path=p / "neg_c2_report.json")
        c2_failed = [c["id"] for c in rep_c2["cases"] if not c["passed"]]
        chk("Tester 负例：C2 把归因类型改错 → verdict=fail 且命中 source_recompute.attrib_activate_cnt",
            rep_c2["verdict"] == "fail"
            and "source_recompute.attrib_activate_cnt" in c2_failed,
            str(c2_failed[:6]))

        tests_c1 = yaml.safe_load((tests_dir / "C1" / "tests.yaml").read_text(encoding="utf-8"))
        bad_c1 = devs["C1"]["load_sql"].replace(
            "NULLIF(ad_cost_1d, 0)", "NULLIF(ad_cost_1d, 0) * 1.01")
        rep_c1 = tester.evaluate(drafts["C1"], tests_c1, devs["C1"]["ddl_sql"], bad_c1,
                                 run_id="neg_c1", runs_dir=runs,
                                 report_path=p / "neg_c1_report.json")
        c1_failed = [c["id"] for c in rep_c1["cases"] if not c["passed"]]
        chk("Tester 负例：C1 把 roi 算错 1% → verdict=fail 且命中 ratio_safe.roi_7d / roi_30d",
            rep_c1["verdict"] == "fail" and "ratio_safe.roi_7d" in c1_failed
            and "ratio_safe.roi_30d" in c1_failed,
            str(c1_failed[:6]))

        tests_a3 = yaml.safe_load((tests_dir / "A3" / "tests.yaml").read_text(encoding="utf-8"))
        bad_a3 = devs["A3"]["load_sql"].replace("MAX(s0.new_uv)", "SUM(s0.new_uv)")
        rep_a3 = tester.evaluate(drafts["A3"], tests_a3, devs["A3"]["ddl_sql"], bad_a3,
                                 run_id="neg_a3", runs_dir=runs,
                                 report_path=p / "neg_a3_report.json")
        a3_failed = [c["id"] for c in rep_a3["cases"] if not c["passed"]]
        chk("Tester 负例：A3 把行业级 new_uv 从 MAX 改成 SUM → verdict=fail 且命中 source_recompute.new_uv",
            rep_a3["verdict"] == "fail" and "source_recompute.new_uv" in a3_failed,
            str(a3_failed[:6]))

        tests_a4 = yaml.safe_load((tests_dir / "A4" / "tests.yaml").read_text(encoding="utf-8"))
        bad_a4 = devs["A4"]["load_sql"].replace("game_type = 'IAA'", "game_type = 'IAP'")
        rep_a4 = tester.evaluate(drafts["A4"], tests_a4, devs["A4"]["ddl_sql"], bad_a4,
                                 run_id="neg_a4", runs_dir=runs,
                                 report_path=p / "neg_a4_report.json")
        a4_failed = [c["id"] for c in rep_a4["cases"] if not c["passed"]]
        chk("Tester 负例：A4 把 IAA 侧过滤改错 → verdict=fail 且命中 source_recompute.ltv_total + static.filter_literals",
            rep_a4["verdict"] == "fail" and "source_recompute.ltv_total" in a4_failed
            and "static.filter_literals" in a4_failed,
            str(a4_failed[:8]))

        tests_a5 = yaml.safe_load((tests_dir / "A5" / "tests.yaml").read_text(encoding="utf-8"))
        bad_a5 = devs["A5"]["load_sql"].replace(
            "COUNT(DISTINCT s0.settle_id)", "COUNT(DISTINCT s0.settle_id) + 1")
        rep_a5 = tester.evaluate(drafts["A5"], tests_a5, devs["A5"]["ddl_sql"], bad_a5,
                                 run_id="neg_a5", runs_dir=runs,
                                 report_path=p / "neg_a5_report.json")
        a5_failed = [c["id"] for c in rep_a5["cases"] if not c["passed"]]
        chk("Tester 负例：A5 把 payout_cnt 多算 1 → verdict=fail 且命中 source_recompute.payout_cnt",
            rep_a5["verdict"] == "fail" and "source_recompute.payout_cnt" in a5_failed,
            str(a5_failed[:8]))

        bad_a5_dim = devs["A5"]["load_sql"].replace(
            "dj1.settle_cycle AS settle_cycle", "'X' AS settle_cycle")
        rep_a5d = tester.evaluate(drafts["A5"], tests_a5, devs["A5"]["ddl_sql"], bad_a5_dim,
                                  run_id="neg_a5d", runs_dir=runs,
                                  report_path=p / "neg_a5d_report.json")
        a5d_failed = [c["id"] for c in rep_a5d["cases"] if not c["passed"]]
        chk("Tester 负例：A5 不取 dim_policy_df 的 settle_cycle 硬写常量 → verdict=fail 且命中 dim_lookup.settle_cycle",
            rep_a5d["verdict"] == "fail" and "dim_lookup.settle_cycle" in a5d_failed,
            str(a5d_failed[:8]))

        mem = duckdb.connect()
        mem.execute("CREATE SCHEMA dev")
        mem.execute("CREATE TABLE dev.t (num BIGINT, den BIGINT, rate DECIMAL(18,4))")
        mem.execute("INSERT INTO dev.t VALUES (10, 2, 5.0), (7, 0, NULL)")
        r_good = tester._check_ratio_safe(
            {"table": "t", "col": "rate", "num": "num", "den": "den"}, mem, {})
        mem.execute("INSERT INTO dev.t VALUES (7, 0, 0.0)")
        r_zero = tester._check_ratio_safe(
            {"table": "t", "col": "rate", "num": "num", "den": "den"}, mem, {})
        mem.execute("DELETE FROM dev.t WHERE den = 0 AND rate = 0.0")
        mem.execute("INSERT INTO dev.t VALUES (10, 2, 4.9)")
        r_val = tester._check_ratio_safe(
            {"table": "t", "col": "rate", "num": "num", "den": "den"}, mem, {})
        mem.close()
        chk("ratio_safe 单测：正确行通过 / 分母 0 非 NULL 必挂 / 比率偏差必挂",
            r_good["passed"] and not r_zero["passed"]
            and r_zero["actual"]["zero_denominator_non_null"] == 1
            and r_zero["passed"] is False
            and not r_val["passed"] and r_val["actual"]["value_mismatch"] == 1)

        # ---------- 5. 闭环：阶段 5 Reviewer 七规则 + 有限次修复全部通过 ----------
        for tid in BUILD_TASKS:
            res = loop.run_loop(tid, specs_dir=specs, tests_dir=tests_dir,
                                runs_dir=runs, run_id=f"loop_{tid}")
            chk(f"{tid} 阶段 5 闭环：verdict=pass / attempts=1 / Analyst 只跑 1 次",
                res["status"] == "passed" and res["verdict"] == "pass"
                and res["attempts_used"] == 1 and res["analyst_calls"] == 1,
                str({k: res.get(k) for k in ("status", "verdict", "attempts_used", "reasons")}))
        # B3 Reviewer 明细：lineage 两源齐 / scan_volume 9600 行有界
        import json
        v3 = json.loads((runs / "loop_B3" / "attempts" / "a0" / "verdict.json").read_text(encoding="utf-8"))
        lin = next(r for r in v3["rules"] if r["rule"] == "lineage")
        scan = next(r for r in v3["rules"] if r["rule"] == "scan_volume")
        chk("B3 Reviewer：lineage 两源齐（不多不少）、scan_volume 有界 9600 行",
            lin["passed"] and set(lin["detail"]["referenced_sources"]) ==
            {"mid_revisit_1d", "mid_traffic_1d"}
            and scan["passed"] and scan["detail"]["bounded"] is True
            and scan["detail"]["scanned_rows"] == 9600,
            f"scan={scan['detail']}")

    print(f"\n{ok} / {total} 通过")
    return 0 if ok == total else 1


if __name__ == "__main__":
    raise SystemExit(main())
