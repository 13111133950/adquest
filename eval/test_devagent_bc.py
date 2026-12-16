#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""阶段 3 扩展自测：B 类执行覆盖（多源合并 / 滚动窗口 / 比率派生）。

背景：阶段 3 最小闭环只支持「单源 + 可加列 SUM」（A1）。B/C 类任务里：
  · B1/B2/B5 要滚动窗口（1d/7d/30d + 7d 日均）；
  · B3 要跨 mid_revisit_1d + mid_traffic_1d 多源合并 + 比率（分母 0 返回 NULL）。
本阶段用冻结 spec 的可选 `build` 块显式声明构建计划（多源用 UNION ALL 合并，
避免无声明连接键的 JOIN 扇出），Tester 从同一份计划派生可复算用例，闭环可跑通。
B4（跨 attrib_window pivot）与 C 类（改口径 / 新指标 / 自回刷）仍未覆盖，显式拒绝。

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
BUILD_TASKS = ("B1", "B2", "B3", "B5")
EXPECT_ROWS = {"B1": 4800, "B2": 8000, "B3": 2400, "B5": 800}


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
    chk("B1/B2/B3/B5 带显式 build 计划；A1 仍走最小闭环（无 build）",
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
        for tid in ("B4", "C1", "C2", "C3", "C4"):
            try:
                developer.run_frozen(tid, specs, run_id=f"x_{tid}", runs_dir=runs)
            except developer.DeveloperError as e:
                unsupported[tid] = str(e)
        chk("B4 / C1–C4 显式 DeveloperError（未覆盖形态不猜、不静默产错 SQL）",
            set(unsupported) == {"B4", "C1", "C2", "C3", "C4"},
            str({k: unsupported.get(k) for k in ("B4", "C1", "C2", "C3", "C4")}))

        # ---------- 2. 四个 B 任务：Developer → Tester → Reviewer 闭环 ----------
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
