#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""阶段 5 自测：Reviewer 规则层 + rubric 接口 + 有限次修复循环。

覆盖飞书阶段 5 验收项：
  1. Reviewer 七类规则：命名 / 方言 / 写入范围 / 全表扫描量 / 权限 / 血缘 / 测试覆盖；
     A1 好产物全绿并落 verdict.json（pass + 空理由）
  2. 注入 5+ 类缺陷全部被拦（verdict=reject 且命中对应规则与 code）
  3. 构造死循环失败 → 恰好 2 次修复后转人工（attempts_used=3 / repairs_used=2）
  4. trace 证明 Analyst 只跑 1 次（含两次修复轮）；修复只重跑 Developer / Tester
  5. 下一轮 Developer 只读最新打回理由（feedback.json 只含本轮 reasons，无历史）
  6. 修复成功路径：1 次打回后 Developer 按理由改对 → Tester 复跑 → Reviewer 放行
  7. rubric 异族 + 换序双判：同族拒绝 / 换序不一致判 flipped / 双裁都过才放行

用法：python eval/test_devagent_stage5.py
"""

from __future__ import annotations

import copy
import hashlib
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

from adquest.devagent import developer, loop, reviewer, rubric, tester  # noqa: E402
from adquest.devagent.spec import analyst, validate  # noqa: E402

sem = validate.load_semantics()
entries = {e["id"]: e for e in analyst.load_tasks()}


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _rule(v: dict, name: str) -> dict:
    return next(r for r in v["rules"] if r["rule"] == name)


def _codes(v: dict, name: str) -> list[str]:
    return [x["code"] for x in _rule(v, name)["violations"]]


def _all_codes(v: dict) -> list[str]:
    return [r["code"] for r in v["reasons"]]


def _trace_events(path: str | Path) -> list[dict]:
    return [json.loads(line) for line in Path(path).read_text(encoding="utf-8").splitlines() if line.strip()]


def main() -> int:
    ok = total = 0

    def chk(name: str, cond: bool, note: str = "") -> None:
        nonlocal ok, total
        total += 1
        ok += bool(cond)
        print(f"{'OK  ' if cond else 'FAIL'} {name}" + (f" — {note}" if note and not cond else ""))

    with tempfile.TemporaryDirectory() as td:
        p = Path(td)
        specs = p / "specs"
        tests_dir = p / "tests"
        runs = p / "runs"

        # ---------- 准备：冻结 14 份 spec、生成 20 份 tests.yaml、造一份 A1 好产物 ----------
        drafts = {}
        for e in entries.values():
            if analyst.is_spec_task(e):
                s = analyst.draft_spec(e, sem)
                drafts[e["id"]] = s
                analyst.freeze(s, specs, confirm=True, frozen_at="2026-12-16T00:00:00+08:00")
        tester.generate_all(tests_dir, specs)
        spec_a1 = drafts["A1"]
        tests_a1 = yaml.safe_load((tests_dir / "A1" / "tests.yaml").read_text(encoding="utf-8"))

        base_runs = p / "base_runs"
        dev_res = developer.run_frozen("A1", specs, run_id="base_a1", runs_dir=base_runs)
        ddl, load = dev_res["ddl_sql"], dev_res["load_sql"]
        base_dir = base_runs / "base_a1"
        report_path = base_dir / "tester_report.json"
        report_ok = tester.evaluate(spec_a1, tests_a1, ddl, load,
                                    run_id="base_a1_tester", runs_dir=base_runs,
                                    report_path=report_path)
        chk("准备：A1 好产物沙箱执行通过（19/19）",
            report_ok["verdict"] == "pass" and report_ok["summary"]["failed"] == 0,
            str(report_ok["summary"]))

        # ---------- 1. Reviewer 规则层：好产物全绿 ----------
        v_ok = reviewer.review(spec_a1, ddl, load, tests_a1, report_ok, scan_budget=200_000)
        chk("Reviewer 七类规则齐全且 A1 好产物 verdict=pass / reasons=[]",
            v_ok["verdict"] == "pass" and v_ok["reasons"] == []
            and [r["rule"] for r in v_ok["rules"]] == list(reviewer.RULES)
            and all(r["passed"] for r in v_ok["rules"]),
            str([(r["rule"], r["passed"]) for r in v_ok["rules"]]))
        chk("naming 规则登记目标表 dev.mid_buy_convert_group_1d 与列",
            _rule(v_ok, "naming")["detail"]["table"] == "dev.mid_buy_convert_group_1d"
            and "group_id" in _rule(v_ok, "naming")["detail"]["columns"])
        scan_detail = _rule(v_ok, "scan_volume")["detail"]
        chk("scan_volume 有界且估算扫描行数 = 源表窗口内 24000 行 ≤ 预算",
            scan_detail["bounded"] is True
            and scan_detail["window"] == ["20260527", "20261212"]
            and scan_detail["rows_by_table"] == {"mid_buy_convert_1d": 24000}
            and scan_detail["scanned_rows"] == 24000
            and scan_detail["budget"] == 200_000,
            str(scan_detail))
        chk("permission 记录授权 restricted=pay_amt 且实际用到",
            _rule(v_ok, "permission")["detail"]["authorized_restricted"] == ["pay_amt"]
            and _rule(v_ok, "permission")["detail"]["used_restricted"] == ["pay_amt"])
        lin_detail = _rule(v_ok, "lineage")["detail"]
        chk("lineage 只引规格内源表 mid_buy_convert_1d",
            lin_detail["referenced_sources"] == ["mid_buy_convert_1d"]
            and lin_detail["expected_sources"] == ["mid_buy_convert_1d"]
            and not lin_detail["extra"] and not lin_detail["missing"])
        cov_detail = _rule(v_ok, "test_coverage")["detail"]
        chk("test_coverage 4 条固定判据全部 covered、报告 sha 与当前 SQL 一致",
            cov_detail["criteria_total"] == 4 and len(cov_detail["covered"]) == 4
            and cov_detail["manual"] == []
            and cov_detail["sha_match"] == {"ddl": True, "load": True})
        chk("离线 review 的 rubric 块如实标 enabled=False（未注入裁判）",
            v_ok["rubric"]["enabled"] is False and v_ok["summary"]["rubric_enabled"] is False)

        # review_run 从磁盘写 verdict.json
        out_v = base_dir / "verdict.json"
        v_disk = reviewer.review_run("A1", base_dir, specs_dir=specs, tests_dir=tests_dir,
                                     report_path=report_path, out_path=out_v)
        saved_v = json.loads(out_v.read_text(encoding="utf-8"))
        chk("review_run 从磁盘读产物 → 写 verdict.json（pass + 空理由）",
            out_v.exists() and saved_v["verdict"] == "pass" and saved_v["reasons"] == []
            and v_disk["sql_sha256"] == {"ddl": _sha(ddl), "load": _sha(load)})
        chk("Reviewer CLI 好产物返回 0 并写 --out",
            reviewer.main(["--task", "A1", "--run-dir", str(base_dir),
                           "--specs-dir", str(specs), "--tests-dir", str(tests_dir),
                           "--report", str(report_path), "--out", str(base_dir / "cli_v.json")]) == 0
            and json.loads((base_dir / "cli_v.json").read_text(encoding="utf-8"))["verdict"] == "pass")

        # ---------- 2. 注入缺陷：七类规则全部能拦 ----------
        # 2a 命名
        spec_bad_name = copy.deepcopy(spec_a1)
        spec_bad_name["target"]["table"] = "buy_convert_group"
        ddl_bn = ddl.replace("mid_buy_convert_group_1d", "buy_convert_group")
        load_bn = load.replace("mid_buy_convert_group_1d", "buy_convert_group")
        v_bn = reviewer.review(spec_bad_name, ddl_bn, load_bn, tests_a1, report_ok)
        chk("缺陷① 命名不合规必拦（规则 naming → NAME_TABLE / NAME_LAYER）",
            v_bn["verdict"] == "reject" and not _rule(v_bn, "naming")["passed"]
            and {"NAME_TABLE", "NAME_LAYER"} <= set(_codes(v_bn, "naming")),
            f"{_codes(v_bn, 'naming')}")

        # 2b 方言
        load_dialect = load.replace("SUM(pay_amt) AS pay_amt", "nvl(SUM(pay_amt), 0) AS pay_amt")
        v_dia = reviewer.review(spec_a1, ddl, load_dialect, tests_a1, report_ok)
        chk("缺陷② 禁用方言必拦（规则 dialect → DIALECT_BANNED）",
            v_dia["verdict"] == "reject" and not _rule(v_dia, "dialect")["passed"]
            and "DIALECT_BANNED" in _codes(v_dia, "dialect"),
            f"{_codes(v_dia, 'dialect')}")

        # 2c 写入范围：对只读库 DROP / 写入 adadm
        load_drop = load + "\nDROP TABLE adadm.mid_buy_convert_1d;\n"
        v_drop = reviewer.review(spec_a1, ddl, load_drop, tests_a1, report_ok)
        chk("缺陷③ 写入范围越界必拦：装载里夹 DROP adadm（write_scope → WRITE_FORBIDDEN）",
            v_drop["verdict"] == "reject" and not _rule(v_drop, "write_scope")["passed"]
            and "WRITE_FORBIDDEN" in _codes(v_drop, "write_scope"),
            f"{_codes(v_drop, 'write_scope')}")
        load_write_adm = load.replace("INSERT INTO dev.mid_buy_convert_group_1d",
                                      "INSERT INTO adadm.mid_buy_convert_group_1d")
        v_wa = reviewer.review(spec_a1, ddl, load_write_adm, tests_a1, report_ok)
        chk("缺陷③b 直接写 adadm 必拦（write_scope → WRITE_SCHEMA）",
            v_wa["verdict"] == "reject" and "WRITE_SCHEMA" in _codes(v_wa, "write_scope"),
            f"{_codes(v_wa, 'write_scope')}")

        # 2d 全表扫描量
        load_no_where = load.replace("WHERE dt BETWEEN '20260527' AND '20261212'\n", "")
        v_scan = reviewer.review(spec_a1, ddl, load_no_where, tests_a1, report_ok)
        chk("缺陷④ 全表扫描必拦：删掉 dt 窗口过滤（scan_volume → SCAN_UNBOUNDED）",
            v_scan["verdict"] == "reject" and not _rule(v_scan, "scan_volume")["passed"]
            and "SCAN_UNBOUNDED" in _codes(v_scan, "scan_volume"),
            f"{_codes(v_scan, 'scan_volume')}")
        v_budget = reviewer.review(spec_a1, ddl, load, tests_a1, report_ok, scan_budget=1_000)
        chk("缺陷④b 扫描量超预算必拦（scan_volume → SCAN_BUDGET_EXCEEDED，24000 > 1000）",
            v_budget["verdict"] == "reject" and "SCAN_BUDGET_EXCEEDED" in _codes(v_budget, "scan_volume")
            and _rule(v_budget, "scan_volume")["detail"]["scanned_rows"] == 24000
            and [r["rule"] for r in v_budget["reasons"]] == ["scan_volume"],
            f"{_all_codes(v_budget)}")

        # 2e 权限
        load_pii = load.replace("SUM(pay_amt) AS pay_amt", "SUM(user_id) AS pay_amt")
        v_pii = reviewer.review(spec_a1, ddl, load_pii, tests_a1, report_ok)
        chk("缺陷⑤ 权限越界必拦：PII 列 user_id（permission → PERMISSION_PII）",
            v_pii["verdict"] == "reject" and not _rule(v_pii, "permission")["passed"]
            and "PERMISSION_PII" in _codes(v_pii, "permission"),
            f"{_codes(v_pii, 'permission')}")
        spec_no_auth = copy.deepcopy(spec_a1)
        spec_no_auth["restricted_columns"] = []
        v_unauth = reviewer.review(spec_no_auth, ddl, load, tests_a1, report_ok)
        chk("缺陷⑤b 未授权 restricted 列 pay_amt 必拦（PERMISSION_RESTRICTED_UNAUTHORIZED）",
            v_unauth["verdict"] == "reject"
            and "PERMISSION_RESTRICTED_UNAUTHORIZED" in _codes(v_unauth, "permission"),
            f"{_codes(v_unauth, 'permission')}")
        load_star = ("INSERT INTO dev.mid_buy_convert_group_1d SELECT * FROM adadm.mid_buy_convert_1d "
                     "WHERE dt BETWEEN '20260527' AND '20261212'")
        v_star = reviewer.review(spec_a1, ddl, load_star, tests_a1, report_ok)
        chk("缺陷⑤c 含 restricted 列的表 SELECT * 必拦（PERMISSION_STAR_RESTRICTED）",
            v_star["verdict"] == "reject"
            and "PERMISSION_STAR_RESTRICTED" in _codes(v_star, "permission"),
            f"{_codes(v_star, 'permission')}")

        # 2f 血缘
        load_extra = load.replace("FROM adadm.mid_buy_convert_1d",
                                  "FROM adadm.mid_buy_convert_1d JOIN adadm.mid_traffic_1d b ON 1=1")
        v_lin = reviewer.review(spec_a1, ddl, load_extra, tests_a1, report_ok)
        chk("缺陷⑥ 血缘越界必拦：多引规格外源表 mid_traffic_1d（lineage → LINEAGE_EXTRA_TABLE）",
            v_lin["verdict"] == "reject" and not _rule(v_lin, "lineage")["passed"]
            and "LINEAGE_EXTRA_TABLE" in _codes(v_lin, "lineage")
            and "mid_traffic_1d" in _rule(v_lin, "lineage")["detail"]["extra"],
            f"{_codes(v_lin, 'lineage')}")
        spec_b3, tests_b3 = drafts["B3"], yaml.safe_load(
            (tests_dir / "B3" / "tests.yaml").read_text(encoding="utf-8"))
        ddl_b3 = (
            "CREATE SCHEMA IF NOT EXISTS dev;\n"
            "CREATE TABLE dev.adm_game_revisit_ds (\n"
            "  game_id BIGINT,\n  dt VARCHAR,\n  revisit_uv BIGINT,\n"
            "  active_uv BIGINT,\n  new_uv BIGINT,\n  PRIMARY KEY (game_id, dt)\n);\n")
        load_b3_missing = (
            "INSERT INTO dev.adm_game_revisit_ds (game_id, dt, revisit_uv, active_uv, new_uv) "
            "SELECT game_id, dt, SUM(revisit_uv), NULL, NULL FROM adadm.mid_revisit_1d "
            "WHERE dt BETWEEN '20260527' AND '20261212' GROUP BY game_id, dt")
        v_b3_miss = reviewer.review(spec_b3, ddl_b3, load_b3_missing, tests_b3, None)
        chk("缺陷⑥b 漏引规格内源表必拦（B3 缺 mid_traffic_1d → LINEAGE_MISSING_SOURCE）",
            v_b3_miss["verdict"] == "reject" and not _rule(v_b3_miss, "lineage")["passed"]
            and "LINEAGE_MISSING_SOURCE" in _codes(v_b3_miss, "lineage")
            and "mid_traffic_1d" in _rule(v_b3_miss, "lineage")["detail"]["missing"],
            f"{_codes(v_b3_miss, 'lineage')}")
        load_b3_good = (
            "INSERT INTO dev.adm_game_revisit_ds (game_id, dt, revisit_uv, active_uv, new_uv) "
            "SELECT a.game_id, a.dt, SUM(a.revisit_uv), SUM(b.active_uv), SUM(b.new_uv) "
            "FROM adadm.mid_revisit_1d a JOIN adadm.mid_traffic_1d b "
            "ON a.game_id = b.game_id AND a.dt = b.dt "
            "WHERE a.dt BETWEEN '20260527' AND '20261212' GROUP BY a.game_id, a.dt")
        v_b3_lin = reviewer.review(spec_b3, ddl_b3, load_b3_good, tests_b3, None)
        chk("对照：两张规格内源表都 join 到的 B3 SQL 通过 lineage 规则",
            _rule(v_b3_lin, "lineage")["passed"],
            str(_rule(v_b3_lin, "lineage")["violations"]))

        # 2g 测试覆盖
        v_norep = reviewer.review(spec_a1, ddl, load, tests_a1, None)
        chk("缺陷⑦ 测试覆盖：缺 Tester 报告必拦（test_coverage → TEST_REPORT_MISSING）",
            v_norep["verdict"] == "reject" and not _rule(v_norep, "test_coverage")["passed"]
            and "TEST_REPORT_MISSING" in _codes(v_norep, "test_coverage"),
            f"{_codes(v_norep, 'test_coverage')}")
        rep_fail = copy.deepcopy(report_ok)
        rep_fail["verdict"] = "fail"
        rep_fail["summary"]["failed"] = 1
        rep_fail["summary"]["passed"] = report_ok["summary"]["total"] - 1
        rep_fail["cases"][0]["passed"] = False
        v_repf = reviewer.review(spec_a1, ddl, load, tests_a1, rep_fail)
        chk("缺陷⑦b Tester 报告 fail 必拦（TEST_REPORT_FAILED）",
            v_repf["verdict"] == "reject" and "TEST_REPORT_FAILED" in _codes(v_repf, "test_coverage"),
            f"{_codes(v_repf, 'test_coverage')}")
        v_stale = reviewer.review(spec_a1, ddl, load + "\n-- tampered after test\n", tests_a1, report_ok)
        chk("缺陷⑦c 产物被改后拿着旧报告必拦（TEST_REPORT_STALE，sha 对不上）",
            v_stale["verdict"] == "reject" and "TEST_REPORT_STALE" in _codes(v_stale, "test_coverage")
            and _rule(v_stale, "test_coverage")["detail"]["sha_match"] == {"ddl": True, "load": False},
            f"{_codes(v_stale, 'test_coverage')}")
        tests_mut = copy.deepcopy(tests_a1)
        tests_mut["fixed_criteria"][0]["text"] = "改写了固定判据"
        tests_mut["fixed_criteria"][1]["mutable"] = True
        v_mut = reviewer.review(spec_a1, ddl, load, tests_mut, report_ok)
        chk("缺陷⑦d 固定判据被改写 / 改为可改必拦（TEST_CRITERIA_MUTATED + MUTABLE）",
            v_mut["verdict"] == "reject"
            and {"TEST_CRITERIA_MUTATED", "TEST_CRITERIA_MUTABLE"} <= set(_codes(v_mut, "test_coverage")),
            f"{_codes(v_mut, 'test_coverage')}")
        tests_manual = copy.deepcopy(tests_a1)
        tests_manual["fixed_criteria"][0]["covered_by"] = []
        tests_manual["fixed_criteria"][0]["status"] = "manual"
        v_man = reviewer.review(spec_a1, ddl, load, tests_manual, report_ok)
        chk("缺陷⑦e 固定判据无自动用例覆盖（manual）必拦（TEST_COVERAGE_MANUAL）",
            v_man["verdict"] == "reject" and "TEST_COVERAGE_MANUAL" in _codes(v_man, "test_coverage"),
            f"{_codes(v_man, 'test_coverage')}")
        tests_a4 = yaml.safe_load((tests_dir / "A4" / "tests.yaml").read_text(encoding="utf-8"))
        tests_a4_manual = copy.deepcopy(tests_a4)
        tests_a4_manual["fixed_criteria"][0]["covered_by"] = []
        tests_a4_manual["fixed_criteria"][0]["status"] = "manual"
        v_a4 = reviewer.review(drafts["A4"], ddl, load, tests_a4_manual, None)
        chk("A4 固定判据全 covered（build 扩展后）；强行改 manual 仍被 TEST_COVERAGE_MANUAL 拦下",
            all(f["status"] == "covered" for f in tests_a4["fixed_criteria"])
            and "TEST_COVERAGE_MANUAL" in _codes(v_a4, "test_coverage"),
            f"{_codes(v_a4, 'test_coverage')}")

        # ---------- 3. 有限次修复循环：一条通过 ----------
        res_ok = loop.run_loop("A1", specs_dir=specs, tests_dir=tests_dir,
                               runs_dir=runs, run_id="loop_ok", scan_budget=200_000)
        chk("循环正常路径：一次通过（status=passed / verdict=pass / attempts_used=1 / repairs=0）",
            res_ok["status"] == "passed" and res_ok["verdict"] == "pass"
            and res_ok["attempts_used"] == 1 and res_ok["repairs_used"] == 0
            and res_ok["escalated_to_human"] is False and res_ok["analyst_calls"] == 1,
            str({k: res_ok[k] for k in ("status", "verdict", "attempts_used", "repairs_used")}))
        loop_dir = Path(res_ok["run_dir"])
        v_final = json.loads((loop_dir / "verdict.json").read_text(encoding="utf-8"))
        chk("最终 verdict.json 落盘：pass + 空理由 + 七条规则全过 + status=passed",
            v_final["verdict"] == "pass" and v_final["reasons"] == []
            and len(v_final["rules"]) == 7 and all(r["passed"] for r in v_final["rules"])
            and v_final["status"] == "passed" and v_final["escalated_to_human"] is False)
        ev_ok = _trace_events(res_ok["trace_path"])
        roles_ok = [e["role"] for e in ev_ok]
        chk("正常路径 trace：Analyst=1 / Developer=1 / Tester=1 / Reviewer=1",
            roles_ok.count("Analyst") == 1 and roles_ok.count("Developer") == 1
            and roles_ok.count("Tester") == 1 and roles_ok.count("Reviewer") == 1,
            str(roles_ok))
        chk("正常路径产物布局：attempts/a0/{verdict,tester_report}.json 与沙箱产物存在",
            (loop_dir / "attempts" / "a0" / "verdict.json").exists()
            and (loop_dir / "attempts" / "a0" / "tester_report.json").exists()
            and (loop_dir / "sandboxes" / "dev_a0" / "files" / "ddl.sql").exists()
            and (loop_dir / "sandboxes" / "test_a0" / "work.duckdb").exists())
        state_ok = json.loads((loop_dir / "state.json").read_text(encoding="utf-8"))
        chk("state.json：status=passed / analyst_calls=1 / attempts 长度 1 / final_verdict=pass",
            state_ok["status"] == "passed" and state_ok["analyst_calls"] == 1
            and state_ok["attempts_used"] == 1 and len(state_ok["attempts"]) == 1
            and state_ok["final_verdict"] == "pass"
            and state_ok["spec_sha256"] and state_ok["tests_sha256"])

        # ---------- 4. 死循环失败：恰好 2 次修复后转人工，Analyst 仍只 1 次 ----------
        bad_load = load.replace("WHERE dt BETWEEN '20260527' AND '20261212'\n", "")
        dead_calls = {"dev": 0, "feedback": []}

        def dead_dev(**kw):
            dead_calls["dev"] += 1
            dead_calls["feedback"].append(kw["feedback"])
            return {"ddl_sql": ddl, "load_sql": bad_load}

        res_dead = loop.run_loop("A1", specs_dir=specs, tests_dir=tests_dir,
                                 runs_dir=runs, run_id="loop_dead", max_repairs=2,
                                 developer_fn=dead_dev)
        chk("死循环：恰好 2 次修复后转人工（attempts_used=3 / repairs_used=2 / status=human_required）",
            res_dead["status"] == "human_required" and res_dead["verdict"] == "reject"
            and res_dead["attempts_used"] == 3 and res_dead["repairs_used"] == 2
            and res_dead["escalated_to_human"] is True and res_dead["analyst_calls"] == 1,
            str({k: res_dead[k] for k in ("status", "attempts_used", "repairs_used")}))
        chk("死循环：Developer 恰跑 3 次（首轮 + 2 次修复），首次无理由、后两次收到理由",
            dead_calls["dev"] == 3 and dead_calls["feedback"][0] is None
            and len(dead_calls["feedback"][1]) > 0 and len(dead_calls["feedback"][2]) > 0
            and all({"rule", "code", "message"} <= set(r) for r in dead_calls["feedback"][1]),
            str(dead_calls["dev"]))
        chk("Developer 收到的理由只有本轮 reasons（无历史、无 attempts 键）",
            isinstance(dead_calls["feedback"][1], list)
            and all("history" not in r and "attempts" not in r for r in dead_calls["feedback"][1]))

        dead_dir = Path(res_dead["run_dir"])
        v_dead = json.loads((dead_dir / "verdict.json").read_text(encoding="utf-8"))
        chk("死循环最终 verdict.json：reject + status=human_required + escalation 信息 + REPAIR_LIMIT_EXCEEDED",
            v_dead["verdict"] == "reject" and v_dead["status"] == "human_required"
            and v_dead["escalated_to_human"] is True
            and v_dead["escalation"]["max_repairs"] == 2
            and v_dead["escalation"]["repairs_used"] == 2
            and v_dead["escalation"]["attempts_used"] == 3
            and "转人工" in v_dead["escalation"]["reason"]
            and "REPAIR_LIMIT_EXCEEDED" in _all_codes(v_dead)
            and v_dead["reasons"][-1]["rule"] == "harness",
            str(v_dead.get("escalation")))
        state_dead = json.loads((dead_dir / "state.json").read_text(encoding="utf-8"))
        chk("死循环 state.json：human_escalation=true / analyst_calls=1 / attempts 长度 3",
            state_dead["status"] == "human_required" and state_dead["human_escalation"] is True
            and state_dead["analyst_calls"] == 1 and state_dead["repairs_used"] == 2
            and len(state_dead["attempts"]) == 3
            and state_dead["final_verdict"] == "reject"
            and state_dead["last_feedback_file"] == str(dead_dir / "feedback.json"))
        chk("死循环 feedback.json 只含最新一轮 reasons（可回溯、不含整段历史）",
            (dead_dir / "feedback.json").exists()
            and set(json.loads((dead_dir / "feedback.json").read_text(encoding="utf-8")))
            == {"task_id", "run_id", "attempt", "next_attempt", "will_retry", "reasons"}
            and len(json.loads((dead_dir / "feedback.json").read_text(encoding="utf-8"))["reasons"]) > 0)
        ev_dead = _trace_events(res_dead["trace_path"])
        ana_dead = [e for e in ev_dead if e["role"] == "Analyst"]
        dev_dead = [e for e in ev_dead if e["role"] == "Developer"]
        rev_dead = [e for e in ev_dead if e["role"] == "Reviewer"]
        human_dead = [e for e in ev_dead if e["role"] == "Human"]
        chk("trace 证明 Analyst 只跑 1 次（死循环全程仅 1 条 Analyst 事件、call_index=1）",
            len(ana_dead) == 1 and ana_dead[0]["call_index"] == 1
            and ana_dead[0]["action"] == "load_frozen"
            and sum(1 for e in ev_dead if e["role"] == "Analyst") == res_dead["analyst_calls"] == 1)
        chk("trace：Developer 3 次（attempt 0/1/2，feedback_read=false/true/true）、Reviewer 3 次全 reject",
            [e["attempt"] for e in dev_dead] == [0, 1, 2]
            and [e["feedback_read"] for e in dev_dead] == [False, True, True]
            and [e["attempt"] for e in rev_dead] == [0, 1, 2]
            and all(e["verdict"] == "reject" for e in rev_dead)
            and rev_dead[0]["rules_failed"] and "scan_volume" in rev_dead[0]["rules_failed"])
        chk("trace：转人工事件 1 条（role=Human / status=human_required）",
            len(human_dead) == 1 and human_dead[0]["status"] == "human_required"
            and human_dead[0]["attempts_used"] == 3 and human_dead[0]["max_repairs"] == 2)
        chk("trace 每条带 role/action/status/attempt/文件或报告 sha",
            all({"seq", "ts", "role", "action", "status"} <= set(e) for e in ev_dead)
            and all("ddl_sha256" in e and "load_sha256" in e for e in dev_dead)
            and all("report_sha256" in e for e in ev_dead if e["role"] == "Tester"))

        # ---------- 5. 修复成功：1 次打回后按理由改对 → Tester 复跑 → Reviewer 放行 ----------
        fix_calls = {"dev": 0, "feedback": []}

        def fixing_dev(**kw):
            fix_calls["dev"] += 1
            fix_calls["feedback"].append(kw["feedback"])
            if kw["feedback"]:
                return {"ddl_sql": ddl, "load_sql": load}
            return {"ddl_sql": ddl, "load_sql": bad_load}

        res_fix = loop.run_loop("A1", specs_dir=specs, tests_dir=tests_dir,
                                runs_dir=runs, run_id="loop_fix", developer_fn=fixing_dev)
        chk("修复成功：1 次打回后改对（status=passed / verdict=pass / attempts_used=2 / repairs_used=1）",
            res_fix["status"] == "passed" and res_fix["verdict"] == "pass"
            and res_fix["attempts_used"] == 2 and res_fix["repairs_used"] == 1
            and res_fix["escalated_to_human"] is False and res_fix["analyst_calls"] == 1,
            str({k: res_fix[k] for k in ("status", "attempts_used", "repairs_used")}))
        fix_dir = Path(res_fix["run_dir"])
        ev_fix = _trace_events(res_fix["trace_path"])
        chk("修复 trace：Analyst 仍只有 1 次；Developer/Tester/Reviewer 各 2 次（只重跑失败节点）",
            sum(1 for e in ev_fix if e["role"] == "Analyst") == 1
            and sum(1 for e in ev_fix if e["role"] == "Developer") == 2
            and sum(1 for e in ev_fix if e["role"] == "Tester") == 2
            and sum(1 for e in ev_fix if e["role"] == "Reviewer") == 2,
            str([e["role"] for e in ev_fix]))
        rev_fix = [e for e in ev_fix if e["role"] == "Reviewer"]
        chk("修复 trace：Reviewer 第 1 轮 reject、第 2 轮 pass；第 2 轮 Developer feedback_read=true",
            [e["verdict"] for e in rev_fix] == ["reject", "pass"]
            and [e["feedback_read"] for e in ev_fix if e["role"] == "Developer"] == [False, True])
        fb_path = fix_dir / "feedback.json"
        dev_fix = [e for e in ev_fix if e["role"] == "Developer"]
        chk("下一轮 Developer 读到的正是 feedback.json 字节（trace feedback_sha256 一致），且文件只含最新 reasons",
            fb_path.exists()
            and dev_fix[1]["feedback_sha256"] == _sha(fb_path.read_text(encoding="utf-8"))
            and set(json.loads(fb_path.read_text(encoding="utf-8"))["reasons"][0]) ==
            {"rule", "code", "message", "evidence"})
        v_fix = json.loads((fix_dir / "verdict.json").read_text(encoding="utf-8"))
        chk("修复成功最终 verdict.json：pass + 7 规则全过 + repaired_attempt/attempts_used 记录",
            v_fix["verdict"] == "pass" and v_fix["reasons"] == []
            and all(r["passed"] for r in v_fix["rules"])
            and v_fix["attempts_used"] == 2 and v_fix["repairs_used"] == 1
            and v_fix["analyst_calls"] == 1)

        # ---------- 6. Developer 首轮异常 → 重跑 Developer 成功（只重跑失败节点） ----------
        err_calls = {"dev": 0}

        def flaky_dev(**kw):
            err_calls["dev"] += 1
            if kw["attempt"] == 0:
                raise developer.DeveloperError("模拟首轮生成异常")
            return {"ddl_sql": ddl, "load_sql": load}

        res_err = loop.run_loop("A1", specs_dir=specs, tests_dir=tests_dir,
                                runs_dir=runs, run_id="loop_dev_error", developer_fn=flaky_dev)
        ev_err = _trace_events(res_err["trace_path"])
        chk("Developer 首轮异常：不跑 Tester/Reviewer，带理由重跑 Developer 后通过",
            res_err["status"] == "passed" and res_err["attempts_used"] == 2
            and res_err["repairs_used"] == 1 and err_calls["dev"] == 2
            and sum(1 for e in ev_err if e["role"] == "Analyst") == 1
            and [e["status"] for e in ev_err if e["role"] == "Developer"] == ["error", "ok"]
            and sum(1 for e in ev_err if e["role"] == "Tester") == 1
            and sum(1 for e in ev_err if e["role"] == "Reviewer") == 1
            and json.loads((Path(res_err["run_dir"]) / "attempts" / "a0" / "verdict.json")
                           .read_text(encoding="utf-8"))["reasons"][0]["code"] == "DEVELOPER_ERROR",
            str([(e["role"], e["status"]) for e in ev_err]))

        # ---------- 7. rubric：异族 + 换序双判 ----------
        judges = rubric.load_judges()
        chk("rubric 裁判两名且异族（config/models.yaml judging: glm-5.3 + sensenova-6.8-flash-lite）",
            len(judges) == 2 and len({j["family"] for j in judges}) == 2
            and {j["model"] for j in judges} == {"glm-5.3", "sensenova-6.8-flash-lite"},
            str([(j["model"], j["family"]) for j in judges]))
        m_spec = rubric.build_messages(spec_a1, ddl, load, order="spec_first")[1]["content"]
        m_sql = rubric.build_messages(spec_a1, ddl, load, order="sql_first")[1]["content"]
        chk("build_messages 换序只换材料先后（spec_first 规格在前；sql_first SQL 在前）",
            m_spec.index("## 需求规格") < m_spec.index("## 候选交付 SQL")
            and m_sql.index("## 候选交付 SQL") < m_sql.index("## 需求规格")
            and spec_a1["raw"]["business_ask"] in m_spec
            and "CREATE TABLE" in m_spec and "INSERT INTO" in m_sql)

        seen_calls = []

        def ask_pass(judge, messages):
            seen_calls.append((judge["model"], judge["family"], messages[1]["content"]))
            return json.dumps({"verdict": "pass", "reason": "满足规格"}, ensure_ascii=False)

        r_pass = rubric.rubric_double_judge(spec_a1, ddl, load, ask=ask_pass)
        chk("rubric 双裁换序：2 裁判 × 2 顺序 = 4 次调用，全过 → passed=true",
            r_pass["enabled"] is True and r_pass["passed"] is True
            and len(seen_calls) == 4 and len({c[0] for c in seen_calls}) == 2
            and all(c[2].index("## 候选交付 SQL") >= 0 for c in seen_calls)
            and [j["orders"] for j in r_pass["judges"]]
            == [{"spec_first": "pass", "sql_first": "pass"},
                {"spec_first": "pass", "sql_first": "pass"}],
            str(r_pass.get("reason")))
        chk("rubric 每个裁判的 spec_first / sql_first prompt 顺序确实相反（换序两次）",
            all(
                any(c[0] == j["model"] and c[2].index("## 需求规格") < c[2].index("## 候选交付 SQL")
                    for c in seen_calls)
                and any(c[0] == j["model"] and c[2].index("## 候选交付 SQL") < c[2].index("## 需求规格")
                        for c in seen_calls)
                for j in judges
            ))

        def ask_flip(judge, messages):
            content = messages[1]["content"]
            if judge["model"] == judges[0]["model"] and \
                    content.index("## 需求规格") < content.index("## 候选交付 SQL"):
                return '{"verdict":"fail","reason":"换序后判不通过"}'
            return '{"verdict":"pass","reason":"满足规格"}'

        r_flip = rubric.rubric_double_judge(spec_a1, ddl, load, ask=ask_flip)
        chk("rubric 换序不一致：该裁判 flipped=true，整体 passed=false",
            r_flip["passed"] is False and r_flip["flipped"] is True
            and r_flip["judges"][0]["flipped"] is True
            and r_flip["judges"][0]["orders"] == {"spec_first": "fail", "sql_first": "pass"},
            str(r_flip["reason"]))

        def ask_fail(judge, messages):
            if judge["model"] == judges[1]["model"]:
                return "不通过：口径与需求不符"
            return '{"verdict":"pass","reason":"ok"}'

        r_fail = rubric.rubric_double_judge(spec_a1, ddl, load, ask=ask_fail)
        chk("rubric 双裁未一致：一名裁判判不通过（不 flipped）→ passed=false",
            r_fail["passed"] is False and r_fail["flipped"] is False
            and r_fail["judges"][1]["passed"] is False
            and r_fail["judges"][1]["orders"] == {"spec_first": "fail", "sql_first": "fail"},
            str(r_fail["reason"]))

        same_family_blocked = False
        try:
            rubric.rubric_double_judge(
                spec_a1, ddl, load, ask=ask_pass,
                judges=[judges[0], {**judges[1], "family": judges[0]["family"]}])
        except rubric.RubricError:
            same_family_blocked = True
        chk("rubric 同族裁判配置被拒（RubricError，不允许自己同意自己）", same_family_blocked)

        v_with_rubric_bad = reviewer.review(spec_a1, ddl, load, tests_a1, report_ok, rubric=r_flip)
        chk("Reviewer 接入 rubric 未过：verdict=reject，理由带 rule=rubric / RUBRIC_REJECT",
            v_with_rubric_bad["verdict"] == "reject"
            and any(r["rule"] == "rubric" and r["code"] == "RUBRIC_REJECT"
                    for r in v_with_rubric_bad["reasons"])
            and v_with_rubric_bad["summary"]["rubric_enabled"] is True,
            f"{_all_codes(v_with_rubric_bad)}")
        v_with_rubric_ok = reviewer.review(spec_a1, ddl, load, tests_a1, report_ok, rubric=r_pass)
        chk("Reviewer 接入 rubric 通过：规则全过 + rubric 过 → verdict=pass",
            v_with_rubric_ok["verdict"] == "pass" and v_with_rubric_ok["rubric"]["passed"] is True)

    print(f"\n{ok} / {total} 通过")
    return 0 if ok == total else 1


if __name__ == "__main__":
    raise SystemExit(main())
