#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""阶段 4 自测：Tester（只拿 SQL + 规格 + 沙箱，生成测试 YAML、独立执行、结构化报告）。

覆盖飞书阶段 4 验收项：
  1. 20 条任务各产 tests.yaml（单表 14 条 + C5 流程守卫 + D 类 5 条出口）
  2. 固定判据逐字抄自 spec.acceptance（mutable: false），用例只补 covers，不覆盖；
     挂不上的判据标 manual，不假装自动验证
  3. 对 A1 好 SQL 全过：Tester 自建沙箱副本重放 DDL / 装载，19 条用例全绿，
     report.json 记录期望 / 实际 / 证据 SQL / 差异行样例
  4. 注入 5 类坏 SQL 必挂：漏过滤 / 跨天 sum / 粒度垮塌 / 除零 / 漏 join
  5. 静态守卫：未授权 restricted 列被拦、PII 列被拦、未保护除法被拦；
     有 NULLIF 保护则静态通过（再由口径复算抓语义错）
  6. 执行失败（表不存在 / 语法错）也产出结构化 failure 报告，不抛栈

用法：python eval/test_devagent_stage4.py
"""

from __future__ import annotations

import copy
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
# P1-2：Developer 默认走 LLM；单测/离线基线注入确定性构建（不联网、可复现）
os.environ.setdefault("ADQUEST_DEV_MODE", "deterministic")

import yaml  # noqa: E402

from adquest.devagent import developer, tester  # noqa: E402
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

    with tempfile.TemporaryDirectory() as td:
        td_path = Path(td)
        specs = td_path / "specs"
        tests_dir = td_path / "tests"
        runs = td_path / "runs"

        # 冻结全部 14 份单表 spec（自测自包含，不依赖 build/ 里的产物）
        drafts = {}
        for e in entries.values():
            if analyst.is_spec_task(e):
                s = analyst.draft_spec(e, sem)
                drafts[e["id"]] = s
                analyst.freeze(s, specs, confirm=True, frozen_at="2026-12-16T00:00:00+08:00")

        # ---------- 1. 20 条任务各产 tests.yaml ----------
        paths = tester.generate_all(tests_dir, specs)
        chk("20 条任务各产一份 tests.yaml", len(paths) == 20 and all(p.exists() for p in paths),
            f"{len(paths)} paths")
        docs = {}
        for e in entries.values():
            p = tests_dir / e["id"] / "tests.yaml"
            docs[e["id"]] = yaml.safe_load(p.read_text(encoding="utf-8"))
        chk("每份 tests.yaml 可解析且 task_id 与目录一致",
            all(docs[tid]["task_id"] == tid for tid in entries))
        chk("每份都有 cases（≥2）且 source=derived",
            all(len(d["cases"]) >= 2 and d.get("source") == "derived" for d in docs.values()))

        # 固定判据：逐字一致、不可改、不丢
        all_fixed_ok = True
        all_ids_unique = True
        covers_valid = True
        for tid, e in entries.items():
            d = docs[tid]
            acc = list(e.get("acceptance") or [])
            fixed = d.get("fixed_criteria") or []
            if [f["text"] for f in fixed] != acc or any(f.get("mutable") is not False for f in fixed):
                all_fixed_ok = False
            ids = [c["id"] for c in d["cases"]]
            if len(ids) != len(set(ids)):
                all_ids_unique = False
            idset = set(ids)
            for f in fixed:
                if any(cid not in idset for cid in (f.get("covered_by") or [])):
                    covers_valid = False
                if f.get("status") not in ("covered", "manual"):
                    covers_valid = False
        chk("固定判据逐字抄自 acceptance 且 mutable=false（20 条全量）", all_fixed_ok)
        chk("用例 id 不重复、covers 只引用存在的固定判据", all_ids_unique and covers_valid)

        # A1 明细
        a1 = docs["A1"]
        a1_ids = {c["id"] for c in a1["cases"]}
        expected_ids = {
            "table_exists", "columns_present", "pk_unique", "pk_not_null", "dt_in_window",
            "dt_coverage", "row_count", "non_null", "value_range", "static.source_tables",
            "static.restricted", "static.no_unguarded_division", "static.dialect",
            "metric_sum.ad_cost", "metric_sum.ad_expo_cnt", "metric_sum.ad_clk_cnt",
            "metric_sum.activate_cnt", "metric_sum.pay_cnt", "metric_sum.pay_amt",
        }
        chk("A1 tests.yaml 覆盖 19 条用例（结构 + 6 项度量复算 + 静态守卫）",
            a1_ids == expected_ids, f"diff={sorted(a1_ids ^ expected_ids)}")
        chk("A1 窗口=full 全跨度 20260527–20261212",
            a1["window"] == {"mode": "full", "start": "20260527", "end": "20261212",
                             "basis": "span"},
            str(a1["window"]))
        chk("A1 四条固定判据全部有自动用例覆盖（无 manual）",
            [f["status"] for f in a1["fixed_criteria"]] == ["covered"] * 4
            and len(a1["fixed_criteria"]) == 4,
            str([(f["id"], f["status"]) for f in a1["fixed_criteria"]]))

        # 其他类别形态
        chk("B3 tests.yaml 的 source_tables 用例声明两张源表（mid_revisit_1d + mid_traffic_1d）",
            next(c for c in docs["B3"]["cases"] if c["id"] == "static.source_tables")["params"]["sources"]
            == ["mid_revisit_1d", "mid_traffic_1d"])
        chk("B3（build 计划扩展后）固定判据全部有自动用例覆盖（0 manual）",
            all(f["status"] == "covered" for f in docs["B3"]["fixed_criteria"]))
        chk("B4 / C1–C4（build 计划扩展后）固定判据全部有自动用例覆盖（0 manual）",
            all(all(f["status"] == "covered" for f in docs[t]["fixed_criteria"])
                for t in ("B4", "C1", "C2", "C3", "C4")))
        chk("A4（build 计划扩展后）固定判据全部有自动用例覆盖（0 manual）",
            all(f["status"] == "covered" for f in docs["A4"]["fixed_criteria"]))
        a2_ids = {c["id"] for c in docs["A2"]["cases"]}
        chk("A2（审核后 build 计划）不落 show_uv、不硬加 UV；三列度量复算且判据全 covered",
            "metric_sum.show_uv" not in a2_ids
            and {"metric_sum.media_expo_cnt", "metric_sum.ad_show_cnt",
                 "metric_sum.media_revenue"} <= a2_ids
            and all(f["status"] == "covered" for f in docs["A2"]["fixed_criteria"]),
            str(sorted(a2_ids)))
        chk("C5 = process_guard（loader / naming / 反向自测 3 条）",
            docs["C5"]["kind"] == "process_guard"
            and {c["id"] for c in docs["C5"]["cases"]}
            == {"guard.loader", "guard.naming", "guard.reverse_selftest"})
        d_kinds = {tid: docs[tid]["kind"] for tid in ("D1", "D2", "D3", "D4", "D5")}
        chk("D1–D5 = negative_route 且每条都带 no_sql 用例",
            all(v == "negative_route" for v in d_kinds.values())
            and all("route.no_sql" in {c["id"] for c in docs[t]["cases"]}
                    for t in ("D1", "D2", "D3", "D4", "D5")))
        d_expect = {t: next(c for c in docs[t]["cases"] if c["id"] == "route.decision")["params"]
                    for t in ("D1", "D2", "D3", "D4", "D5")}
        chk("D1 clarify / D2–D4 refuse / D5 route→项目二",
            d_expect["D1"]["expect"] == "clarify"
            and all(d_expect[t]["expect"] == "refuse" for t in ("D2", "D3", "D4"))
            and d_expect["D5"]["expect"] == "route"
            and d_expect["D5"].get("route_to") == "项目二", str(d_expect))

        # ---------- 2. A1 好 SQL 全过（Tester 独立沙箱） ----------
        dev = developer.run_frozen("A1", specs, run_id="stage3_A1", runs_dir=runs)
        chk("Developer 产出 ddl.sql / load.sql（前置）",
            (runs / "stage3_A1" / "files" / "ddl.sql").exists()
            and (runs / "stage3_A1" / "files" / "load.sql").exists())
        ddl_a1, load_a1 = dev["ddl_sql"], dev["load_sql"]
        dev_files_before = {
            "ddl": (runs / "stage3_A1" / "files" / "ddl.sql").read_bytes(),
            "load": (runs / "stage3_A1" / "files" / "load.sql").read_bytes(),
        }

        report = tester.run_run_dir(
            "A1", runs / "stage3_A1", specs_dir=specs, tests_dir=tests_dir,
            runs_dir=runs, run_id="stage4_A1")
        chk("A1 好 SQL：Tester 判 pass，19/19 全过",
            report["verdict"] == "pass"
            and report["summary"] == {"total": 19, "passed": 19, "failed": 0},
            f"{report['verdict']} {report['summary']} "
            f"{[c['id'] for c in report['cases'] if not c['passed']]}")
        chk("report.json 落盘且含 verdict / summary / fixed_criteria / cases",
            (tests_dir / "A1" / "report.json").exists()
            and json.loads((tests_dir / "A1" / "report.json").read_text(encoding="utf-8"))["verdict"]
            == "pass")
        chk("A1 报告四条固定判据全 covered",
            all(f["status"] == "covered" for f in report["fixed_criteria"])
            and len(report["fixed_criteria"]) == 4)
        chk("每条用例都带期望 / 实际 / 证据 SQL",
            all({"id", "type", "passed", "expected", "actual", "sql"} <= set(c)
                and len(c["sql"]) >= 1 for c in report["cases"]))
        chk("好 SQL 无差异行样例（diff_sample 全空）",
            all(not c.get("diff_sample") for c in report["cases"] if c["passed"]))
        m_cost = next(c for c in report["cases"] if c["id"] == "metric_sum.ad_cost")
        chk("metric_sum.ad_cost 期望=实际（源表合计 49107793.63）",
            m_cost["passed"] and abs(float(m_cost["expected"]["sum"])
                                     - float(m_cost["actual"]["sum"])) <= 1e-3
            and abs(float(m_cost["actual"]["sum"]) - 49107793.63) <= 0.01,
            f"{m_cost['expected']} vs {m_cost['actual']}")
        rc = next(c for c in report["cases"] if c["id"] == "row_count")
        chk("行数守恒 8000 = 源表 (group_id, dt) 分组数", rc["passed"]
            and rc["expected"]["row_count"] == rc["actual"]["row_count"] == 8000)
        chk("Tester 用自己新建的沙箱副本（runs/stage4_A1），不覆写 Developer 产物",
            (runs / "stage4_A1" / "work.duckdb").exists()
            and dev_files_before["ddl"] == (runs / "stage3_A1" / "files" / "ddl.sql").read_bytes()
            and dev_files_before["load"] == (runs / "stage3_A1" / "files" / "load.sql").read_bytes())

        # ---------- 3. 注入 5 类坏 SQL 必挂 ----------
        spec_a1 = drafts["A1"]
        tests_a1 = a1

        # 3a. 漏过滤：窄窗口（20260601–20260630）下删掉 WHERE dt 过滤
        narrow = copy.deepcopy(spec_a1)
        narrow["refresh_range"] = {"mode": "range", "start_dt": "20260601", "end_dt": "20260630"}
        tests_narrow = tester.derive_tests(narrow, sem=sem)
        good_narrow = load_a1.replace("'20260527'", "'20260601'").replace("'20261212'", "'20260630'")
        rep_good_n = tester.evaluate(narrow, tests_narrow, ddl_a1, good_narrow,
                                     run_id="t_narrow_good", runs_dir=runs)
        chk("对照：窄窗口正确过滤的 SQL 在窄 spec 下全过",
            rep_good_n["verdict"] == "pass", str(rep_good_n["summary"]))
        bad_filter = good_narrow.replace("WHERE dt BETWEEN '20260601' AND '20260630'\n", "")
        rep_filter = tester.evaluate(narrow, tests_narrow, ddl_a1, bad_filter,
                                     run_id="t_bad_filter", runs_dir=runs)
        failed_filter = {c["id"] for c in rep_filter["cases"] if not c["passed"]}
        chk("坏 SQL① 漏过滤（无 dt 窗口过滤）必挂：dt_in_window + row_count + 度量合计",
            rep_filter["verdict"] == "fail"
            and {"dt_in_window", "row_count"} <= failed_filter
            and any(cid.startswith("metric_sum.") for cid in failed_filter),
            str(sorted(failed_filter)))
        dt_case = next(c for c in rep_filter["cases"] if c["id"] == "dt_in_window")
        chk("漏过滤报告带差异行样例（窗口外行 ≤5 条）",
            isinstance(dt_case["diff_sample"], list) and len(dt_case["diff_sample"]) > 0,
            str(dt_case["diff_sample"])[:120])

        # 3b. 跨天 sum：每行都拿全窗口合计（重复计入多天）
        bad_cross = load_a1.replace(
            "SUM(ad_cost) AS ad_cost",
            "(SELECT SUM(ad_cost) FROM adadm.mid_buy_convert_1d) AS ad_cost")
        rep_cross = tester.evaluate(spec_a1, tests_a1, ddl_a1, bad_cross,
                                    run_id="t_bad_crossday", runs_dir=runs)
        failed_cross = {c["id"] for c in rep_cross["cases"] if not c["passed"]}
        cross_case = next(c for c in rep_cross["cases"] if c["id"] == "metric_sum.ad_cost")
        chk("坏 SQL② 跨天 sum（全窗口合计写进每天）必挂：metric_sum.ad_cost",
            rep_cross["verdict"] == "fail" and "metric_sum.ad_cost" in failed_cross,
            str(sorted(failed_cross)))
        chk("跨天 sum 差异样例按粒度键给出源/目标差值（≤5 行）",
            len(cross_case["diff_sample"]) > 0
            and {"group_id", "dt", "src_value", "tgt_value"} <= set(cross_case["diff_sample"][0]),
            str(cross_case["diff_sample"])[:160])

        # 3c. 粒度垮塌：GROUP BY 丢掉 dt，只保留 MIN(dt)
        bad_grain = (load_a1.replace("  dt,\n", "  MIN(dt) AS dt,\n")
                     .replace("GROUP BY group_id, dt, principle_id",
                              "GROUP BY group_id, principle_id"))
        rep_grain = tester.evaluate(spec_a1, tests_a1, ddl_a1, bad_grain,
                                    run_id="t_bad_grain", runs_dir=runs)
        failed_grain = {c["id"] for c in rep_grain["cases"] if not c["passed"]}
        chk("坏 SQL③ 粒度垮塌（丢掉 dt 粒度）必挂：row_count + dt_coverage",
            rep_grain["verdict"] == "fail" and {"row_count", "dt_coverage"} <= failed_grain,
            str(sorted(failed_grain)))

        # 3d. 除零：未保护除法必被静态守卫拦；加 NULLIF 后静态通过（语义错再被复算抓）
        bad_div = load_a1.replace(
            "SUM(pay_cnt) AS pay_cnt", "SUM(pay_cnt) / SUM(ad_clk_cnt) AS pay_cnt")
        rep_div = tester.evaluate(spec_a1, tests_a1, ddl_a1, bad_div,
                                  run_id="t_bad_div", runs_dir=runs)
        failed_div = {c["id"] for c in rep_div["cases"] if not c["passed"]}
        chk("坏 SQL④ 除零（无 NULLIF 保护）必挂：static.no_unguarded_division",
            rep_div["verdict"] == "fail" and "static.no_unguarded_division" in failed_div,
            str(sorted(failed_div)))
        guarded_div = load_a1.replace(
            "SUM(pay_cnt) AS pay_cnt",
            "SUM(pay_cnt) / NULLIF(SUM(ad_clk_cnt), 0) AS pay_cnt")
        rep_guarded = tester.evaluate(spec_a1, tests_a1, ddl_a1, guarded_div,
                                      run_id="t_div_guarded", runs_dir=runs)
        div_static = next(c for c in rep_guarded["cases"]
                          if c["id"] == "static.no_unguarded_division")
        chk("NULLIF 保护后静态除零用例通过（不误报），口径复算仍抓语义错",
            div_static["passed"]
            and not next(c for c in rep_guarded["cases"]
                         if c["id"] == "metric_sum.pay_cnt")["passed"])

        # 3e. 漏 join：B3 需要 mid_revisit_1d ⋈ mid_traffic_1d，SQL 只读一张必挂
        spec_b3 = drafts["B3"]
        tests_b3 = docs["B3"]
        bad_join = (
            "INSERT INTO dev.adm_game_revisit_ds (game_id, dt, revisit_uv, active_uv, new_uv) "
            "SELECT game_id, dt, SUM(revisit_uv), NULL, NULL FROM adadm.mid_revisit_1d "
            "WHERE dt BETWEEN '20260527' AND '20261212' GROUP BY game_id, dt")
        sr_bad = {r["id"]: r for r in tester.run_static_cases(spec_b3, tests_b3, bad_join)}
        chk("坏 SQL⑤ 漏 join（只引用 mid_revisit_1d，漏 mid_traffic_1d）必挂",
            not sr_bad["static.source_tables"]["passed"]
            and "mid_traffic_1d" in sr_bad["static.source_tables"]["actual"]["missing"],
            str(sr_bad["static.source_tables"]["actual"]))
        good_join = (
            "INSERT INTO dev.adm_game_revisit_ds (game_id, dt, revisit_uv, active_uv, new_uv) "
            "SELECT a.game_id, a.dt, SUM(a.revisit_uv), SUM(b.active_uv), SUM(b.new_uv) "
            "FROM adadm.mid_revisit_1d a JOIN adadm.mid_traffic_1d b "
            "ON a.game_id = b.game_id AND a.dt = b.dt "
            "WHERE a.dt BETWEEN '20260527' AND '20261212' GROUP BY a.game_id, a.dt")
        sr_good = {r["id"]: r for r in tester.run_static_cases(spec_b3, tests_b3, good_join)}
        chk("对照：两张源表都 join 到的 SQL 通过 source_tables 静态用例",
            sr_good["static.source_tables"]["passed"], str(sr_good["static.source_tables"]["actual"]))

        # ---------- 4. 静态守卫：未授权 restricted / PII ----------
        tests_no_auth = copy.deepcopy(tests_a1)
        for c in tests_no_auth["cases"]:
            if c["id"] == "static.restricted":
                c["params"]["allowed"] = []
        res_no_auth = {r["id"]: r for r in tester.run_static_cases(spec_a1, tests_no_auth, load_a1)}
        chk("未授权 restricted 列 pay_amt 被 static.restricted 拦下",
            not res_no_auth["static.restricted"]["passed"]
            and any("pay_amt" in v for v in res_no_auth["static.restricted"]["actual"]["violations"]),
            str(res_no_auth["static.restricted"]["actual"]))
        pii_sql = ("INSERT INTO dev.x (user_id) SELECT user_id FROM adadm.mid_user_tag_1d "
                   "WHERE dt BETWEEN '20260527' AND '20261212'")
        res_pii = {r["id"]: r for r in tester.run_static_cases(spec_a1, tests_a1, pii_sql)}
        chk("PII 列 user_id 被 static.restricted 拦下（永不出现）",
            not res_pii["static.restricted"]["passed"]
            and any("PII" in v and "user_id" in v
                    for v in res_pii["static.restricted"]["actual"]["violations"]),
            str(res_pii["static.restricted"]["actual"]))
        dialect_bad = load_a1.replace("FROM adadm.mid_buy_convert_1d", "FROM adadm.mid_buy_convert_1d QUALIFY 1=1")
        res_dialect = {r["id"]: r for r in tester.run_static_cases(spec_a1, tests_a1, dialect_bad)}
        chk("禁用方言 QUALIFY 被 static.dialect 拦下",
            not res_dialect["static.dialect"]["passed"],
            str(res_dialect["static.dialect"]["actual"]))

        # ---------- 5. 执行失败也产出结构化失败报告 ----------
        bad_exec = "SELECT * FROM adadm.no_such_table_xyz"
        rep_exec = tester.evaluate(spec_a1, tests_a1, ddl_a1, bad_exec,
                                   run_id="t_bad_exec", runs_dir=runs)
        chk("装载 SQL 执行失败 → verdict=fail、exec_error 记录、data 用例标记未执行",
            rep_exec["verdict"] == "fail" and rep_exec["exec_error"]
            and any(c["id"] == "exec.sql" and not c["passed"] for c in rep_exec["cases"])
            and all(("exec_error" not in str(c) or c["passed"] is False)
                    for c in rep_exec["cases"]))
        chk("summary 自洽：total = passed + failed",
            all(r["summary"]["total"] == r["summary"]["passed"] + r["summary"]["failed"]
                for r in (report, rep_filter, rep_cross, rep_grain, rep_div, rep_exec)))

    print(f"\n{ok} / {total} 通过")
    return 0 if ok == total else 1


if __name__ == "__main__":
    raise SystemExit(main())
