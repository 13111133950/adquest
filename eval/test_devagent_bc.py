#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""阶段 3 扩展自测：B/C 类执行覆盖（多源合并 / 滚动窗口 / 比率 / 过滤聚合 / 星型 join）。

背景：阶段 3 最小闭环只支持「单源 + 可加列 SUM」（A1）。B/C 类任务里：
  · B1/B2/B5 要滚动窗口（1d/7d/30d + 7d 日均）；
  · B3 要跨 mid_revisit_1d + mid_traffic_1d 多源合并 + 比率（分母 0 返回 NULL）；
  · B4 要按 attrib_window 过滤聚合展开 5 列 + pay_uv 用 MAX 去重；
  · C1/C4 要星型 join 回填 ltv 窗口并按新口径算 roi（diff_source 对新旧值报告差异）；
  · C2 要三源星型 join + 点击归因 1d 过滤的归因率（近 60 天外 attrib 视为 NULL）；
  · C3 要在 7d 滚动基础上派生新指标 pay_rate_7d 并同步语义层。
冻结 spec 的可选 `build` 块显式声明构建计划（多源用 UNION ALL 串联，有 join 键时用
星型 LEFT JOIN），Tester 从同一份计划派生可复算/对账/语义层同步用例，闭环可跑通。
A3/A4/A5 仍未覆盖，显式拒绝。

用法：python eval/test_devagent_bc.py
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import duckdb  # noqa: E402
import yaml  # noqa: E402

from adquest.devagent import developer, loop, tester  # noqa: E402
from adquest.devagent.spec import analyst, validate  # noqa: E402

sem = validate.load_semantics()
entries = {e["id"]: e for e in analyst.load_tasks()}
BUILD_TASKS = ("B1", "B2", "B3", "B4", "B5", "C1", "C2", "C3", "C4")
EXPECT_ROWS = {"B1": 4800, "B2": 8000, "B3": 2400, "B4": 4000,
               "B5": 800, "C1": 2000, "C2": 2000, "C3": 2000, "C4": 300}
UNSUPPORTED_TASKS = ("A3", "A4", "A5")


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

    # 未覆盖形态显式拒绝（不静默产错 SQL）
    with tempfile.TemporaryDirectory() as td:
        p = Path(td)
        specs = p / "specs"
        tests_dir = p / "tests"
        runs = p / "runs"
        for tid, s in drafts.items():
            analyst.freeze(s, specs, confirm=True, frozen_at="2026-12-16T00:00:00+08:00")
        tester.generate_all(tests_dir, specs)

        unsupported = {}
        for tid in UNSUPPORTED_TASKS:
            try:
                developer.run_frozen(tid, specs, run_id=f"x_{tid}", runs_dir=runs)
            except developer.DeveloperError as e:
                unsupported[tid] = str(e)
        chk("A3/A4/A5 显式 DeveloperError（未覆盖形态不猜、不静默产错 SQL）",
            set(unsupported) == set(UNSUPPORTED_TASKS),
            str({k: unsupported.get(k) for k in UNSUPPORTED_TASKS}))

        # ---------- 2. 九个 B/C 任务：Developer → Tester → Reviewer 闭环 ----------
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
