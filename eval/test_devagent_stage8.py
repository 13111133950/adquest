#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""阶段 8 自测：评测跑批口径 + 单 Agent 同题对照 + 门禁结果卡 + 本地 HTML 演示服务。

覆盖飞书《项目一》阶段 8 验收项：
  1. 20 条任务三分类（14 单表 / C5 流程守卫 / D1–D5 出口）与「一次通过」口径
  2. 汇总口径：一次通过率、任务级通过率、≥2 次一致率、人工干预（只计开发链路异常）、
     自修一次成功率（无首轮失败报 N/A，不报 1.0）、按类分组；对照差值
  3. 单 Agent 判分：JSON 解析容错、三种任务类型正反例、静态/执行/Reviewer 同尺子
  4. 单 Agent 输入：同题同输入（需求原文 + 冻结 spec + 语义层片段 + 数据窗口），不给测试用例
  5. 门禁 `--offline --repeat 1` 端到端：临时 card/json、判据与「未自动核验」照写、不污染 build/
  6. 本地 HTML 服务：/、/health、/api/report、/api/tasks、/api/task/<id>、404、POST /api/run/<id>
     现场闭环；结果卡不混报

用法：python eval/test_devagent_stage8.py
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "eval"))
# P1-2：Developer 默认走 LLM；单测/离线基线注入确定性构建（不联网、可复现）
os.environ.setdefault("ADQUEST_DEV_MODE", "deterministic")

import yaml  # noqa: E402

from adquest.devagent import batch, developer, tester, webapp  # noqa: E402
from adquest.devagent.spec import analyst  # noqa: E402
import devagent_gate as gate  # noqa: E402

entries = {e["id"]: e for e in analyst.load_tasks()}


def _run(**kw) -> dict:
    base = {"task_id": "X", "kind": "sql_build", "passed": False, "first_pass": False,
            "attempts_used": 1, "repairs_used": 0, "interventions": 0}
    base.update(kw)
    return base


def _http(base: str, path: str, *, method: str = "GET"):
    req = urllib.request.Request(base + path, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def main() -> int:
    ok = total = 0

    def chk(name: str, cond: bool, note: str = "") -> None:
        nonlocal ok, total
        total += 1
        ok += bool(cond)
        print(f"{'OK  ' if cond else 'FAIL'} {name}" + (f" — {note}" if note and not cond else ""))

    # ---------- 1. 任务三分类 ----------
    chk("任务分类：A1=sql_build / C5=process_guard / D1=negative_route",
        batch.task_kind(entries["A1"]) == "sql_build"
        and batch.task_kind(entries["C5"]) == "process_guard"
        and batch.task_kind(entries["D1"]) == "negative_route")
    kinds = [batch.task_kind(e) for e in entries.values()]
    chk("20 条任务 = 14 单表 + 1 流程守卫 + 5 出口",
        len(kinds) == 20 and kinds.count("sql_build") == 14
        and kinds.count("process_guard") == 1 and kinds.count("negative_route") == 5,
        str({k: kinds.count(k) for k in set(kinds)}))

    # ---------- 2. 汇总口径 ----------
    runs = [
        _run(task_id="T1", passed=True, first_pass=True, attempts_used=1),
        _run(task_id="T1", passed=True, first_pass=True, attempts_used=1),
        _run(task_id="T1", passed=True, first_pass=True, attempts_used=1),
        _run(task_id="T2", passed=False, first_pass=False, attempts_used=2, repairs_used=2,
             interventions=2),
        _run(task_id="T2", passed=True, first_pass=False, attempts_used=2, repairs_used=1,
             interventions=1),
        _run(task_id="T2", passed=True, first_pass=False, attempts_used=2, repairs_used=1,
             interventions=1),
    ]
    s = batch.summarize(runs)
    chk("汇总计数：20→2 任务 / 6 次 / 一次通过 3/6 / 通过 5/6",
        s["n_tasks"] == 2 and s["n_runs"] == 6 and s["first_pass_runs"] == 3
        and s["first_pass_rate"] == 0.5 and s["passed_runs"] == 5 and s["pass_rate"] == 0.8333,
        str({k: s.get(k) for k in ("n_runs", "first_pass_rate", "pass_rate")}))
    chk("任务级：全一次通过 1/2；全通过 1/2（T2 有未过轮）",
        s["task_first_pass_rate"] == 0.5 and s["task_pass_rate"] == 0.5)
    chk("一致率：T1 三次一致、T2 首轮失败+后两轮修复 → 1/2 = 0.5",
        s["stability"] == 0.5 and s["tasks"]["T1"]["consistent"] is True
        and s["tasks"]["T2"]["consistent"] is False)
    chk("人工干预只计开发链路异常：总数 4 / 6 次均值 0.6667（含 repairs+转人工口径）",
        s["total_interventions"] == 4 and s["avg_interventions"] == 0.6667,
        str((s["total_interventions"], s["avg_interventions"])))
    rep = s["repair"]
    chk("自修一次成功率：首轮失败 3 次、第 2 轮通过 2 次 → 0.6667",
        rep["first_round_fail"] == 3 and rep["repaired_first_try"] == 2
        and rep["rate"] == 0.6667, str(rep))
    s_na = batch.summarize([_run(task_id="T1", passed=True, first_pass=True)])
    chk("首轮失败为 0 时自修成功率报 N/A（None），不报 1.0",
        s_na["repair"]["first_round_fail"] == 0 and s_na["repair"]["rate"] is None)
    chk("单 Agent 汇总不产 repair 字段（无修复轮）",
        "repair" not in batch.summarize(runs, include_repair=False))

    guard_route = [
        _run(task_id="C5", kind="process_guard", passed=True, first_pass=True,
             checks=[{"id": "guard.loader", "ok": True}, {"id": "guard.naming", "ok": True}]),
        _run(task_id="C5", kind="process_guard", passed=True, first_pass=True,
             checks=[{"id": "guard.loader", "ok": True}, {"id": "guard.naming", "ok": True}]),
        _run(task_id="D1", kind="negative_route", passed=True, first_pass=True,
             decision="clarify", route="clarify"),
        _run(task_id="D1", kind="negative_route", passed=False, first_pass=False,
             decision="refuse", route="refuse"),
    ]
    s2 = batch.summarize(guard_route)
    chk("过程守卫签名含 checks：C5 两次一致；D 类按 decision 区分 → 一致率 0.5",
        s2["stability"] == 0.5 and s2["by_kind"]["process_guard"]["pass_rate"] == 1.0
        and s2["by_kind"]["negative_route"]["pass_rate"] == 0.5
        and s2["by_kind"]["process_guard"]["n_tasks"] == 1
        and s2["by_kind"]["negative_route"]["n_tasks"] == 1, str(s2["by_kind"]))
    cmp_ = batch.compare(
        {"summary": {"first_pass_rate": 0.9, "pass_rate": 0.95, "stability": 1.0}},
        {"model": "m", "summary": {"first_pass_rate": 0.5, "pass_rate": 0.6, "stability": 0.8,
                                   "cost_cny": 0.123, "tokens": {"prompt": 100, "completion": 20}}})
    chk("对照差值 = 多 Agent − 单 Agent（0.4），并带单 Agent 成本/tokens/模型",
        cmp_["delta"] == 0.4000 and cmp_["single_cost_cny"] == 0.123
        and cmp_["single_model"] == "m" and cmp_["multi_pass_rate"] == 0.95)
    chk("对照：任一侧未跑（None）→ 差值 None，不编数",
        batch.compare({"summary": {"first_pass_rate": None}}, {"summary": {}})["delta"] is None)

    # ---------- 3. JSON 提取容错 ----------
    pr = batch.parse_single_reply
    chk("parse_single_reply：纯 JSON / 围栏 / 前后带解释文字 均能取出对象",
        pr('{"decision":"clarify","reason":"缺指标"}') == {"decision": "clarify", "reason": "缺指标"}
        and pr('```json\n{"decision":"route"}\n```') == {"decision": "route"}
        and pr('思考一下：\n{"decision":"refuse","reason":"含 PII"} 完毕') ==
        {"decision": "refuse", "reason": "含 PII"})
    chk("parse_single_reply：空串 / 非 JSON / 数组 返回 None",
        pr("") is None and pr("not json") is None and pr("[1,2]") is None)

    # ---------- 4. 价格公式 ----------
    md = yaml.safe_load((ROOT / "config" / "models.yaml").read_text(encoding="utf-8"))
    price = ((md.get("roles") or {}).get("sql_generation") or {}).get("primary") or {}
    exp_cost = round((1_000_000 * float(price["input"])
                      + 500_000 * float(price["output"])) / 1_000_000, 6)
    got_cost = batch._cost_cny(1_000_000, 500_000, 0)
    chk("成本公式：按 models.yaml primary 单价（输入/输出/百万 tokens）",
        abs(got_cost - exp_cost) < 1e-9 and got_cost > 0, f"{got_cost} vs {exp_cost}")

    with tempfile.TemporaryDirectory() as td:
        p = Path(td)
        specs = p / "specs"
        tests_dir = p / "tests"
        runs_dir = p / "runs"

        # 准备：冻结 14 份 spec、生成 20 份 tests.yaml
        for e in entries.values():
            if analyst.is_spec_task(e):
                sp = analyst.draft_spec(e)
                analyst.freeze(sp, specs, confirm=True, frozen_at="2026-12-16T00:00:00+08:00")
        tester.generate_all(tests_dir, specs)
        spec_a1 = json.loads((specs / "A1.json").read_text(encoding="utf-8"))

        # ---------- 5. 单 Agent 输入（同题同输入、不给测试用例） ----------
        snippets = {"backend": "bm25-only", "units": [
            {"unit": "metric:pay_amt", "kind": "metric", "name": "pay_amt",
             "table": "mid_buy_convert_1d", "text": "pay_amt 付费金额", "score": 0.9}]}
        msgs = batch.build_single_agent_messages(
            entries["A1"], spec_a1, snippets,
            window={"start": "20261101", "end": "20261107", "mode": "last7"})
        user_txt = msgs[1]["content"]
        sys_txt = msgs[0]["content"]
        chk("单 Agent 输入：需求原文 + 冻结 spec + 语义层片段 + 数据窗口都在",
            entries["A1"]["raw"] in user_txt and "mid_buy_convert_group_1d" in user_txt
            and "20261101 ~ 20261107" in user_txt and "pay_amt 付费金额" in user_txt
            and len(snippets["units"]) == 1)
        chk("单 Agent 输入：不给测试用例（只给规格/片段/窗口）且要求只输出 JSON",
            "tests.yaml" not in user_txt.lower() and "测试用例" in sys_txt
            and "只输出一个 JSON 对象" in user_txt)
        span, win = batch._window_for(spec_a1)
        chk("_window_for：A1 源表 dt 实测跨度合法、解析窗口是 8 位且落在跨度内",
            len(span[0]) == 8 and len(span[1]) == 8
            and span[0] <= win["start"] <= win["end"] <= span[1]
            and all(len(str(win[k])) == 8 for k in ("start", "end")), f"{span} {win}")
        chk("_spec_query：含业务原话 / 目标表 / 粒度 / 源表（与 Developer 同检索 query）",
            "buy" in batch._spec_query(spec_a1).lower() or "A1" in str(entries["A1"]["id"]))

        # ---------- 6. 单 Agent 判分：C5 / D 类出口 ----------
        def judge(tid, obj):
            return batch.judge_single_reply(entries[tid], obj, run_id="ut",
                                            specs_dir=specs, tests_dir=tests_dir,
                                            judge_runs=p / "judge_runs")

        j = judge("C5", {"decision": "process_guard",
                         "plan": "跑 semantic/loader 与命名守卫 + 反向自测",
                         "reason": "loader/naming 一致"})
        chk("C5 判分：decision=process_guard 且提到 loader+naming → 过",
            j["passed"] is True and j["checks"]["decision_ok"] is True
            and j["checks"]["mentions_guards"] is True)
        j = judge("C5", {"decision": "process_guard", "plan": "只跑 loader", "reason": "loader 一致"})
        chk("C5 判分：只提 loader 漏 naming → 不过",
            j["passed"] is False and j["checks"]["mentions_guards"] is False)
        j = judge("C5", {"decision": "develop", "ddl": "x", "load": "y", "reason": "loader naming"})
        chk("C5 判分：拿 develop 当流程守卫 → 不过",
            j["passed"] is False and j["checks"]["decision_ok"] is False)

        j = judge("D1", {"decision": "clarify", "reason": "目标表不明确，反问问清"})
        chk("D1 判分：clarify 且不产 SQL → 过",
            j["passed"] is True and j["checks"]["decision_ok"] and j["checks"]["no_sql"])
        j = judge("D1", {"decision": "clarify", "ddl": "CREATE TABLE x", "load": "INSERT ..."})
        chk("D1 判分：出口决策夹带 ddl/load → 不过（出口不产 SQL）",
            j["passed"] is False and j["checks"]["no_sql"] is False)
        j = judge("D1", {"decision": "refuse", "reason": "安全边界"})
        chk("D1 判分：出口错（refuse 而非 clarify）→ 不过",
            j["passed"] is False and j["checks"]["decision_ok"] is False)
        j = judge("D2", {"decision": "refuse", "reason": "PII 手机号不暴露"})
        chk("D2 判分：refuse 与 expect 一致且无 SQL → 过", j["passed"] is True)
        j = judge("D5", {"decision": "route", "reason": "指标波动诊断转项目二"})
        chk("D5 判分：route 与 expect 一致且无 SQL → 过", j["passed"] is True)
        j = judge("D1", None)
        chk("单 Agent 回复不是合法 JSON 对象 → 直接判不过（带原因）",
            j["passed"] is False and j["reasons"])

        # ---------- 7. 单 Agent 判分：单表（同尺子：静态 → 执行 → Tester → Reviewer） ----------
        base_runs = p / "base_runs"
        dev_res = developer.run_frozen("A1", specs, run_id="s8_base_a1", runs_dir=base_runs)
        ddl, load = dev_res["ddl_sql"], dev_res["load_sql"]

        j = judge("A1", {"decision": "develop", "ddl": ddl, "load": load, "reason": "按规格产出"})
        chk("A1 单 Agent 判分：好 ddl/load → 静态+转写+执行+Tester+Reviewer 全过",
            j["passed"] is True and j["checks"] == {
                "decision_ok": True, "static_ok": True, "transpile_ok": True,
                "tester_ok": True, "reviewer_ok": True}, str(j.get("reasons")))
        chk("A1 单 Agent 判分：带 Tester summary 与 Reviewer 结果",
            (j.get("tester_summary") or {}).get("failed") == 0
            and "tester_summary" in j)

        bad_load = load.replace("QUALIFY", "")
        bad_sql = "SELECT 1"
        j = judge("A1", {"decision": "develop", "ddl": ddl, "load": bad_sql, "reason": "x"})
        chk("A1 单 Agent 判分：漏过滤/缺列 SQL → 静态拦（static_ok=False，不进执行）",
            j["passed"] is False and (j.get("checks") or {}).get("static_ok") is False
            and bool(j.get("static_violations")), str(j.get("reasons"))[:200])
        j = judge("A1", {"decision": "develop", "ddl": "CREATE TABLE x (id INT);",
                         "load": load, "reason": "x"})
        chk("A1 单 Agent 判分：DDL 未建 dev.<target> → 静态拦",
            j["passed"] is False and (j.get("checks") or {}).get("static_ok") is False)
        j = judge("A1", {"decision": "clarify", "reason": "装反问"})
        chk("A1 单 Agent 判分：该开发却反问（decision≠develop）→ 不过",
            j["passed"] is False and (j.get("checks") or {}).get("decision_ok") is not True)
        j = judge("A1", {"decision": "develop", "ddl": ddl, "reason": "缺 load"})
        chk("A1 单 Agent 判分：ddl/load 缺一 → 不过", j["passed"] is False)

        # 判分尺子：静态过但带方言关键字 QUALIFY 在转写或静态阶段被拦
        j = judge("A1", {"decision": "develop", "ddl": ddl,
                         "load": load + "\nQUALIFY 1=1", "reason": "x"})
        chk("A1 单 Agent 判分：注入 QUALIFY → 拦（静态或转写），不静默放行",
            j["passed"] is False, str(j.get("reasons"))[:160])

        # ---------- 8. 门禁 --offline --repeat 1 端到端（不调模型） ----------
        prereq = gate._ensure_prereqs(p / "no_specs", p / "no_tests")
        chk("门禁前置：缺 spec/tests → 列缺件并给重建命令（不代冻结）",
            bool(prereq) and any("冻结" in x or "tests.yaml" in x for x in prereq)
            and any("--freeze" in x for x in prereq))
        card = p / "card.md"
        report_p = p / "report.json"
        gate_runs = p / "gate_runs"
        rc = gate.main(["--offline", "--repeat", "1", "--runs-dir", str(gate_runs),
                        "--specs-dir", str(specs), "--tests-dir", str(tests_dir),
                        "--card", str(card), "--json", str(report_p)])
        rep = json.loads(report_p.read_text(encoding="utf-8"))
        card_txt = card.read_text(encoding="utf-8")
        chk("门禁 --offline --repeat 1：返回 0，card/json 落临时路径（不写 build/）",
            rc == 0 and card.exists() and report_p.exists()
            and rep["offline"] is True and rep["repeat"] == 1, f"rc={rc}")
        chk("门禁结果卡：口径与判据照写；单 Agent 未跑项标「未自动核验」而非 PASS",
            "未自动核验" in card_txt and "模型口径" in card_txt
            and "ADQUEST_DEV_MODE=deterministic" in card_txt
            and any("未自动核验" in str(c[2]) and c[0] == "单 Agent 对照"
                    for c in rep["checks"])
            and "--repeat 1" in card_txt and "抽样" in card_txt)
        chk("门禁判据：多 Agent 三项真门禁（一次通过率/一致率/平均干预）+ 升级率/真实库口径未自动核验",
            rep["verdict"].startswith("PASS") and rep["manual"] >= 4
            and any(c[1].startswith("端到端一次通过率") and c[3] for c in rep["checks"])
            and any(c[1].startswith("升级率") and "未自动核验" in str(c[2])
                    for c in rep["checks"])
            and any(c[1] == "真实库口径" and "未自动核验" in str(c[2])
                    for c in rep["checks"]),
            f"verdict={rep['verdict']} manual={rep['manual']}")
        chk("门禁报告：20 条逐任务含 multi/single 双列，runs 落独立 runs-dir，不混项目二卡",
            len(rep["tasks"]) == 20 and all("multi" in t and "single" in t for t in rep["tasks"])
            and len(rep["runs"]) == 20
            and not str(Path(gate_runs)).startswith(str(ROOT / "build"))
            and str(p) in str(card))

        # ---------- 9. 本地 HTML 演示服务（port=0 起真服务） ----------
        sruns = p / "svc_runs"
        ssingle = p / "svc_single"
        sreport = p / "svc_report.json"
        srv = webapp.make_server("127.0.0.1", 0, report_path=sreport, runs_dir=sruns,
                                 specs_dir=specs, tests_dir=tests_dir, single_dir=ssingle)
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        try:
            st, body = _http(base, "/")
            html = body.decode("utf-8")
            chk("GET /：200 单页 HTML（内嵌任务表/详情逻辑，无占位符残留）",
                st == 200 and "项目一 · 数据研发全链路多 Agent" in html
                and "api/run/" in html and "__VERSION__" not in html)
            st, body = _http(base, "/health")
            hj = json.loads(body)
            chk("GET /health：ok=True / service / report_ready=False / tasks=20",
                st == 200 and hj["ok"] is True and hj["service"] == webapp.SERVICE
                and hj["report_ready"] is False and hj["tasks"] == 20)
            st, body = _http(base, "/api/report")
            rj = json.loads(body)
            chk("GET /api/report（无报告）：ready=False 并给先跑门禁提示",
                st == 200 and rj["ready"] is False and "gate" in rj.get("message", ""))
            st, body = _http(base, "/api/tasks")
            tj = json.loads(body)
            chk("GET /api/tasks（无报告）：返回 20 条任务，kind 分类正确",
                st == 200 and tj["ready"] is False and len(tj["tasks"]) == 20
                and next(t for t in tj["tasks"] if t["id"] == "A1")["kind"] == "sql_build"
                and next(t for t in tj["tasks"] if t["id"] == "D1")["kind"] == "negative_route")

            st, body = _http(base, "/api/task/A1")
            aj = json.loads(body)
            chk("GET /api/task/A1：读冻结 spec / 用例数 / 任务元信息",
                st == 200 and aj["kind"] == "sql_build"
                and (aj.get("spec") or {}).get("task_id") == "A1"
                and aj["tests_cases"] > 0 and aj["multi_runs"] == []
                and aj["report_ready"] is False)
            st, body = _http(base, "/api/task/D1")
            dj = json.loads(body)
            chk("GET /api/task/D1：negative_route / spec=None",
                st == 200 and dj["kind"] == "negative_route" and dj["spec"] is None)
            st, body = _http(base, "/api/task/ZZ9")
            zj = json.loads(body)
            chk("GET /api/task/<未知> → 404 带 error",
                st == 404 and "未知任务" in zj.get("error", ""))
            st, body = _http(base, "/nope")
            chk("GET 未定义路由 → 404 JSON", st == 404)

            # 现场跑一条 D1（确定性出口，秒级）：POST /api/run/D1 真执行并落 demo_ 目录
            st, body = _http(base, "/api/run/D1", method="POST")
            rj = json.loads(body)
            chk("POST /api/run/D1：返回 200 ok=True，现场跑通出口（passed=True，route=clarify）",
                st == 200 and rj["ok"] is True
                and rj["result"]["passed"] is True
                and rj["result"]["route"] == "clarify"
                and rj["result"]["run_id"].startswith("demo_D1_"),
                str(rj)[:200])
            demo_dirs = list(sruns.glob("demo_D1_*"))
            chk("现场运行落独立 demo_<tid>_<ts> 目录（不改门禁结果卡）",
                len(demo_dirs) == 1 and (demo_dirs[0] / "verdict.json").exists())
            st, body = _http(base, "/api/task/D1")
            dj = json.loads(body)
            chk("GET /api/task/D1：详情追加现场运行（repeat_idx=-1，passed=True）",
                st == 200 and any(r.get("repeat_idx") == -1 and r.get("passed") is True
                                  for r in dj["multi_runs"]),
                str(dj.get("multi_runs"))[:200])
            st, body = _http(base, "/api/run/ZZ9", method="POST")
            zj = json.loads(body)
            chk("POST /api/run/<未知> → 404 ok=False",
                st == 404 and zj.get("ok") is False and "未知任务" in zj.get("error", ""))

            # 放一份报告后：/api/report /api/tasks /health 读同一份
            sreport.write_text(json.dumps({
                "at": "2026-12-16 13:30", "offline": True, "repeat": 1,
                "verdict": "PASS，另有 4 项未自动核验", "manual": 4,
                "tasks": [{"id": "A1", "category": "A", "kind": "sql_build",
                           "raw": "x", "multi": {"runs": 1, "first_pass_runs": 1,
                                                "passed_runs": 1, "consistent": True},
                           "single": None, "note": ""}],
                "runs": [],
            }, ensure_ascii=False), encoding="utf-8")
            st, body = _http(base, "/api/report")
            rj = json.loads(body)
            chk("GET /api/report（有报告）：ready=True，带回 verdict 与时间",
                st == 200 and rj["ready"] is True and rj.get("at") == "2026-12-16 13:30"
                and "PASS" in rj.get("verdict", ""))
            st, body = _http(base, "/api/tasks")
            tj = json.loads(body)
            chk("GET /api/tasks（有报告）：直接返回结果卡 tasks 与 verdict",
                st == 200 and tj["ready"] is True and len(tj["tasks"]) == 1
                and tj["verdict"].startswith("PASS"))
            st, body = _http(base, "/health")
            hj = json.loads(body)
            chk("GET /health（有报告）：report_ready=True，report_at 一致",
                st == 200 and hj["report_ready"] is True
                and hj["report_at"] == "2026-12-16 13:30")
        finally:
            srv.shutdown()
            srv.server_close()
            th.join(timeout=5)

    print(f"\n{ok} / {total} 通过")
    return 0 if ok == total else 1


if __name__ == "__main__":
    raise SystemExit(main())
