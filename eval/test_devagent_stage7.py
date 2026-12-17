#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""阶段 7 自测：Harness 运行时加固（显式状态图 / 检查点续跑 / 上下文契约 / trace 记账 / 预算硬上限 / 读前审批）。

覆盖飞书《项目一》阶段 7 验收项：
  1. 显式状态图：节点 / 转移 / 终态；非法转移抛 GraphError（控制流不藏在 prompt 里）
  2. 上下文契约：每角色只拿契约声明的输入；多收或收到对话性键（messages / history）抛 ContextError；
     trace 事件记录 inputs，证明上下文隔离
  3. trace 每步带 role / model / tokens / latency_ms / cost_cny / ok / 产物 sha256；
     replay_trace / CLI --replay / --graph / --totals 能逐跳回放
  4. 检查点：每节点原子落盘；passed 后 checkpoint.json 的 completed / artifacts sha256 与磁盘一致
  5. kill 后续跑：同 run_id 跳过 Analyst / Developer 等已完成节点（调用计数与 trace 证明不重跑），
     trace seq 连续；检查点产物被改 → 拒绝续跑（LoopError）
  6. 预算硬上限：steps / tokens / cost_cny 超限即停并给原因码（status=budget_exhausted，不再往下跑）
  7. HITL 读前审批：confirmed_by / confirmed_at 缺失或时间不合法 → ApprovalError / LoopError（不进链路）

用法：python eval/test_devagent_stage7.py
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
# P1-2：Developer 默认走 LLM；单测/离线基线注入确定性构建（不联网、可复现）
os.environ.setdefault("ADQUEST_DEV_MODE", "deterministic")

import yaml  # noqa: E402

from adquest.devagent import developer, harness, loop, reviewer, tester  # noqa: E402
from adquest.devagent.spec import analyst  # noqa: E402

entries = {e["id"]: e for e in analyst.load_tasks()}


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _events(path: str | Path) -> list[dict]:
    return [json.loads(line) for line in Path(path).read_text(encoding="utf-8").splitlines()
            if line.strip()]


def _roles(events: list[dict], role: str) -> list[dict]:
    return [e for e in events if e.get("role") == role]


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
        drafts = {}
        for e in entries.values():
            if analyst.is_spec_task(e):
                s = analyst.draft_spec(e)
                drafts[e["id"]] = s
                analyst.freeze(s, specs, confirm=True, frozen_at="2026-12-16T00:00:00+08:00")
        tester.generate_all(tests_dir, specs)
        spec_a1 = drafts["A1"]
        tests_a1 = yaml.safe_load((tests_dir / "A1" / "tests.yaml").read_text(encoding="utf-8"))

        base_runs = p / "base_runs"
        dev_res = developer.run_frozen("A1", specs, run_id="base_a1", runs_dir=base_runs)
        ddl, load = dev_res["ddl_sql"], dev_res["load_sql"]
        base_dir = base_runs / "base_a1"
        report_good = tester.evaluate(spec_a1, tests_a1, ddl, load,
                                      run_id="base_t", runs_dir=base_runs,
                                      report_path=base_dir / "tester_report.json")
        chk("准备：A1 好产物沙箱执行通过（19/19）",
            report_good["verdict"] == "pass" and report_good["summary"]["failed"] == 0,
            str(report_good["summary"]))

        # ---------- 1. 显式状态图 ----------
        harness.validate_graph()
        chk("状态图合法：7 节点 / 3 终态 / analyst 可达 passed 与 human_required",
            {"analyst", "developer", "tester", "reviewer", "passed", "human_required",
             "budget_exhausted"} == set(harness.NODES)
            and harness.TERMINALS == {"passed", "human_required", "budget_exhausted"}
            and harness.validate_graph() is None)
        chk("状态转移逐条写死（ok / error_retry / done / pass / reject_retry / reject_exhausted / budget）",
            harness.transition("analyst", "ok") == "developer"
            and harness.transition("developer", "ok") == "tester"
            and harness.transition("developer", "error_retry") == "developer"
            and harness.transition("tester", "done") == "reviewer"
            and harness.transition("reviewer", "pass") == "passed"
            and harness.transition("reviewer", "reject_retry") == "developer"
            and harness.transition("reviewer", "reject_exhausted") == "human_required"
            and all(harness.transition(n, "budget") == "budget_exhausted"
                    for n in ("analyst", "developer", "tester", "reviewer")))
        bad = []
        for node, outcome in (("passed", "ok"), ("analyst", "nope"), ("ghost", "ok")):
            try:
                harness.transition(node, outcome)
            except harness.GraphError:
                bad.append((node, outcome))
        chk("非法转移抛 GraphError：终态不可转移 / 无此 outcome / 未知节点",
            len(bad) == 3, str(bad))

        # ---------- 2. 上下文契约 ----------
        contract_inputs = {r: set(c["inputs"]) for r, c in harness.CONTEXT_CONTRACT.items()}
        chk("上下文契约：Developer 只 spec+feedback；Tester spec/tests/ddl/load；Reviewer 加 report",
            contract_inputs["Developer"] == {"spec", "feedback"}
            and contract_inputs["Tester"] == {"spec", "tests", "ddl_sql", "load_sql"}
            and contract_inputs["Reviewer"] == {"spec", "ddl_sql", "load_sql", "tests", "report"}
            and harness.check_context("Developer", ["spec", "feedback"])["inputs"]
            == ["feedback", "spec"])
        ctx_errs = []
        for role, keys, why in (
            ("Developer", ["spec", "messages"], "对话键"),
            ("Developer", ["spec", "report"], "多收报告"),
            ("Tester", ["spec", "history"], "历史键"),
            ("Reviewer", ["spec", "verdict"], "多收裁决"),
        ):
            try:
                harness.check_context(role, keys)
            except harness.ContextError:
                ctx_errs.append(why)
        chk("上下文越界必拒：对话性键（messages/history）/ 上游多给（report/verdict）→ ContextError",
            len(ctx_errs) == 4, str(ctx_errs))
        forb = False
        try:
            harness.assert_no_forbidden({"spec", "messages"})
        except harness.ContextError:
            forb = True
        chk("实参检查：含 messages 抛 ContextError；正常实参通过",
            forb and harness.assert_no_forbidden({"spec", "feedback"}) is None)

        # ---------- 3. 正常路径：trace 字段 + 检查点 ----------
        res_ok = loop.run_loop("A1", specs_dir=specs, tests_dir=tests_dir, runs_dir=runs,
                               run_id="s7_ok", scan_budget=200_000)
        chk("正常路径一次通过：status=passed / attempts_used=1 / resumed=False",
            res_ok["status"] == "passed" and res_ok["verdict"] == "pass"
            and res_ok["attempts_used"] == 1 and res_ok["repairs_used"] == 0
            and res_ok["resumed"] is False and res_ok["analyst_calls"] == 1,
            str({k: res_ok[k] for k in ("status", "attempts_used", "resumed")}))
        ok_dir = Path(res_ok["run_dir"])
        ev = _events(res_ok["trace_path"])
        chk("trace 角色计数：Analyst=1 / Developer=1 / Tester=1 / Reviewer=1",
            [len(_roles(ev, r)) for r in ("Analyst", "Developer", "Tester", "Reviewer")]
            == [1, 1, 1, 1], str([(e["role"], e["action"]) for e in ev]))
        req = {"seq", "ts", "role", "action", "status", "model", "tokens", "latency_ms",
               "cost_cny", "ok"}
        chk("trace 每条带 role/model/tokens/latency_ms/cost_cny/ok（阶段 7 记账字段齐全）",
            all(req <= set(e) for e in ev)
            and all(isinstance(e["tokens"], int) and isinstance(e["latency_ms"], int)
                    and isinstance(e["cost_cny"], float) for e in ev)
            and all("model" in e and e["model"] for e in ev),
            str([sorted(req - set(e)) for e in ev]))
        dev_model = yaml.safe_load((ROOT / "config" / "models.yaml").read_text(encoding="utf-8"))
        dev_model = dev_model["roles"]["sql_generation"]["primary"]["model"]
        ana_ev = _roles(ev, "Analyst")[0]
        dev_ev = _roles(ev, "Developer")[0]
        tes_ev = _roles(ev, "Tester")[0]
        rev_ev = _roles(ev, "Reviewer")[0]
        chk("trace inputs 按上下文契约记录（隔离可审计）：Analyst/Developer/Tester/Reviewer 各只拿自己输入",
            ana_ev["inputs"] == ["frozen_spec", "task_entry"]
            and dev_ev["inputs"] == ["feedback", "spec"]
            and tes_ev["inputs"] == ["ddl_sql", "load_sql", "spec", "tests"]
            and rev_ev["inputs"] == ["ddl_sql", "load_sql", "report", "spec", "tests"],
            str([e.get("inputs") for e in (ana_ev, dev_ev, tes_ev, rev_ev)]))
        chk("trace model 取配置 / 规则标签：Developer=qwen 主模型、Analyst=rules:analyst",
            dev_ev["model"] == dev_model and ana_ev["model"] == "rules:analyst",
            f"{dev_ev['model']} / {ana_ev['model']}")
        chk("trace 文件 sha：Developer ddl/load、Reviewer verdict_sha256 与磁盘一致；Tester report_sha256 可复算",
            dev_ev["ddl_sha256"] == _sha((ok_dir / "attempts" / "a0" / "ddl.sql").read_text(encoding="utf-8"))
            and dev_ev["load_sha256"] == _sha((ok_dir / "attempts" / "a0" / "load.sql").read_text(encoding="utf-8"))
            and rev_ev["verdict_sha256"] == harness.sha_file(ok_dir / "attempts" / "a0" / "verdict.json")
            and tes_ev["report_sha256"] == _sha(json.dumps(
                json.loads((ok_dir / "attempts" / "a0" / "tester_report.json").read_text(encoding="utf-8")),
                ensure_ascii=False, sort_keys=True)),
            "sha 对不上")
        cp_file = ok_dir / "checkpoint.json"
        cp_data = json.loads(cp_file.read_text(encoding="utf-8")) if cp_file.exists() else {}
        chk("checkpoint.json：status=passed / completed=4 节点 / node=passed / budget.steps_used=4",
            cp_data.get("schema_version") == 1 and cp_data.get("status") == "passed"
            and cp_data.get("completed") == ["analyst", "developer@0", "tester@0", "reviewer@0"]
            and cp_data.get("node") == "passed" and cp_data.get("attempt") == 0
            and cp_data.get("budget", {}).get("steps_used") == 4,
            str({k: cp_data.get(k) for k in ("status", "completed", "node", "budget")}))
        chk("checkpoint artifacts 5 件齐全且 sha256 与磁盘一致（verify 通过）",
            set(cp_data.get("artifacts", {})) == {"analyst.spec", "a0.ddl", "a0.load",
                                                  "a0.report", "a0.verdict"}
            and all(harness.sha_file(
                (ok_dir / rec["path"]) if not Path(rec["path"]).is_absolute() else Path(rec["path"]))
                == rec["sha256"] for rec in cp_data.get("artifacts", {}).values())
            and cp_data.get("updated_at") is not None,
            str(sorted(cp_data.get("artifacts", {}))))
        st_ok = json.loads((ok_dir / "state.json").read_text(encoding="utf-8"))
        chk("state.json 落审批记录 / 状态图 / 上下文契约 / 预算",
            st_ok["approval"]["confirmed_by"] == "owner"
            and st_ok["approval"]["approved"] is True
            and bool(st_ok["approval"]["confirmed_at"])
            and st_ok["graph"]["nodes"]["tester"]["role"] == "Tester"
            and len(st_ok["graph"]["edges"]) == len(harness.EDGES)
            and st_ok["context_contract"]["Developer"]["inputs"] == ["spec", "feedback"]
            and st_ok["budget"]["steps_used"] == 4
            and st_ok["resumed"] is False)
        chk("Analyst trace 带审批字段（confirmed_by / confirmed_at / approval_ok）",
            ana_ev.get("approval_ok") is True and ana_ev.get("confirmed_by") == "owner"
            and bool(ana_ev.get("confirmed_at")))

        # ---------- 4. 逐跳回放 ----------
        rows = harness.replay_trace(res_ok["trace_path"])
        chk("replay_trace 逐跳回放：行数 = 事件数，首跳 Analyst，字段齐（seq/role/model/inputs/artifacts）",
            len(rows) == len(ev) and rows[0]["role"] == "Analyst"
            and all({"seq", "role", "action", "status", "model", "tokens", "latency_ms",
                     "cost_cny", "ok", "inputs", "artifacts"} <= set(r) for r in rows)
            and rows[1]["artifacts"].get("ddl_sha256") == dev_ev["ddl_sha256"],
            str(rows[0]))
        txt = harness.format_replay(rows)
        chk("format_replay 每跳一行带序 / 角色 / 模型 / tokens / 时延 / 成本",
            all(f"#{str(e['seq']).zfill(2)}" in txt and e["role"] in txt for e in ev)
            and "model=" in txt and "tokens=" in txt and "ms" in txt and "¥" in txt)
        chk("Harness CLI：--graph / --replay / --totals 均可跑返回 0",
            harness.main(["--graph"]) == 0
            and harness.main(["--replay", str(res_ok["trace_path"])]) == 0
            and harness.main(["--totals", str(res_ok["trace_path"])]) == 0)
        tt = harness.trace_totals(res_ok["trace_path"])
        chk("trace_totals 汇总与逐事件一致（事件数 / 各角色次数 / tokens / 成本）",
            tt["events"] == len(ev) and tt["by_role"] == {"Analyst": 1, "Developer": 1,
                                                          "Tester": 1, "Reviewer": 1}
            and tt["tokens"] == sum(e["tokens"] for e in ev)
            and tt["cost_cny"] == round(sum(e["cost_cny"] for e in ev), 6),
            str(tt))

        # ---------- 5. kill 后续跑：跳过已完成节点，Analyst / Developer 不重跑 ----------
        counts = {"analyst": 0, "dev": 0, "tester": 0}

        def ana_count(task_id, out_dir, **kw):
            counts["analyst"] += 1
            return analyst.load_frozen(task_id, out_dir)

        def dev_stub(**kw):
            counts["dev"] += 1
            return {"ddl_sql": ddl, "load_sql": load}

        def tester_kill(**kw):
            counts["tester"] += 1
            if counts["tester"] == 1:
                raise SystemExit("模拟进程在中途被杀")
            return copy.deepcopy(report_good)

        killed = False
        try:
            loop.run_loop("A1", specs_dir=specs, tests_dir=tests_dir, runs_dir=runs,
                          run_id="s7_resume", analyst_fn=ana_count,
                          developer_fn=dev_stub, tester_fn=tester_kill)
        except SystemExit:
            killed = True
        resume_dir = runs / "s7_resume"
        cp_mid = json.loads((resume_dir / "checkpoint.json").read_text(encoding="utf-8"))
        ev_mid = _events(resume_dir / "trace.jsonl")
        chk("kill 现场：SystemExit 抛出，checkpoint status=running / completed 仅 analyst+developer@0",
            killed and cp_mid["status"] == "running"
            and cp_mid["completed"] == ["analyst", "developer@0"]
            and cp_mid["node"] == "developer"
            and [len(_roles(ev_mid, r)) for r in ("Analyst", "Developer", "Tester", "Reviewer")]
            == [1, 1, 0, 0],
            str(cp_mid.get("completed")))
        chk("kill 现场：Analyst / Developer 各只调用 1 次，Tester 调 1 次即被杀",
            counts == {"analyst": 1, "dev": 1, "tester": 1}, str(counts))

        res_res = loop.run_loop("A1", specs_dir=specs, tests_dir=tests_dir, runs_dir=runs,
                                run_id="s7_resume", analyst_fn=ana_count,
                                developer_fn=dev_stub, tester_fn=tester_kill)
        chk("续跑：resumed=True / status=passed；Analyst 与 Developer 不重跑（调用计数仍 1），Tester 补跑到 2",
            res_res["resumed"] is True and res_res["status"] == "passed"
            and res_res["verdict"] == "pass" and res_res["attempts_used"] == 1
            and counts == {"analyst": 1, "dev": 1, "tester": 2}, str(counts))
        ev_res = _events(res_res["trace_path"])
        chk("续跑 trace：Analyst 仍 1 条 / Developer 仍 1 条 / Tester 1 / Reviewer 1 / Harness resume 1 条",
            [len(_roles(ev_res, r)) for r in ("Analyst", "Developer", "Tester", "Reviewer")]
            == [1, 1, 1, 1]
            and len([e for e in _roles(ev_res, "Harness") if e["action"] == "resume"]) == 1,
            str([(e["seq"], e["role"], e["action"]) for e in ev_res]))
        chk("续跑 trace seq 连续（1..N）且 resume 事件记录已完成节点",
            [e["seq"] for e in ev_res] == list(range(1, len(ev_res) + 1))
            and _roles(ev_res, "Harness")[0]["completed"] == ["analyst", "developer@0"])
        cp_end = json.loads((resume_dir / "checkpoint.json").read_text(encoding="utf-8"))
        st_res = json.loads((resume_dir / "state.json").read_text(encoding="utf-8"))
        chk("续跑结束：checkpoint status=passed / 4 节点齐；budget 步数接续计数（=4，不重算）",
            cp_end["status"] == "passed"
            and cp_end["completed"] == ["analyst", "developer@0", "tester@0", "reviewer@0"]
            and cp_end["budget"]["steps_used"] == 4 and len(st_res["attempts"]) == 1
            and st_res["resumed"] is True and st_res["attempts_used"] == 1,
            str((cp_end.get("budget"), st_res.get("attempts"))))

        # ---------- 6. 检查点产物被改 → 拒绝续跑 ----------
        counts2 = {"tester": 0}

        def tester_kill2(**kw):
            counts2["tester"] += 1
            if counts2["tester"] == 1:
                raise SystemExit("模拟被杀")
            return copy.deepcopy(report_good)

        try:
            loop.run_loop("A1", specs_dir=specs, tests_dir=tests_dir, runs_dir=runs,
                          run_id="s7_tamper", developer_fn=dev_stub, tester_fn=tester_kill2)
        except SystemExit:
            pass
        t_dir = runs / "s7_tamper"
        (t_dir / "attempts" / "a0" / "ddl.sql").write_text(
            (t_dir / "attempts" / "a0" / "ddl.sql").read_text(encoding="utf-8") + "\n-- tampered\n",
            encoding="utf-8")
        err_msg = ""
        try:
            loop.run_loop("A1", specs_dir=specs, tests_dir=tests_dir, runs_dir=runs,
                          run_id="s7_tamper", developer_fn=dev_stub, tester_fn=tester_kill2)
        except loop.LoopError as exc:
            err_msg = str(exc)
        chk("检查点产物被改（attempts/a0/ddl.sql 追加字节）→ 续跑拒绝（LoopError 含 检查点校验失败 / 被改）",
            "检查点校验失败" in err_msg and "被改" in err_msg, err_msg)
        bad_cp_dir = runs / "s7_badcp"
        bad_cp_dir.mkdir(parents=True, exist_ok=True)
        (bad_cp_dir / "checkpoint.json").write_text("{not json", encoding="utf-8")
        err_cp = ""
        try:
            loop.run_loop("A1", specs_dir=specs, tests_dir=tests_dir, runs_dir=runs,
                          run_id="s7_badcp")
        except loop.LoopError as exc:
            err_cp = str(exc)
        chk("检查点文件损坏 → 不静默重跑而是报错（LoopError 检查点校验失败）",
            "检查点校验失败" in err_cp, err_cp)

        # ---------- 7. 预算硬上限：steps / tokens / cost ----------
        b_direct = harness.Budget(max_steps=2, max_tokens=100, max_cost_cny=1.0)
        v_step = b_direct.before_step("developer")
        b_direct.before_step("tester")
        v_step2 = b_direct.before_step("reviewer")
        v_tok = b_direct.charge("reviewer", {"tokens": 150, "cost_cny": 0.5})
        chk("Budget 单元：第 3 步超 max_steps=2 → BUDGET_STEPS_EXCEEDED；tokens 150 > 100 → BUDGET_TOKENS_EXCEEDED",
            v_step is None and v_step2 and v_step2["code"] == "BUDGET_STEPS_EXCEEDED"
            and v_tok and v_tok["code"] == "BUDGET_TOKENS_EXCEEDED"
            and b_direct.to_dict()["steps_used"] == 2)
        v_cost = harness.Budget(max_steps=5, max_tokens=1000, max_cost_cny=1.0).charge(
            "developer", {"tokens": 10, "cost_cny": 1.5})
        bad_budget = False
        try:
            harness.Budget(max_steps=0)
        except harness.HarnessError:
            bad_budget = True
        chk("Budget 单元：成本超限 → BUDGET_COST_EXCEEDED；非法 max_steps=0 抛 HarnessError",
            v_cost and v_cost["code"] == "BUDGET_COST_EXCEEDED" and bad_budget)

        res_bs = loop.run_loop("A1", specs_dir=specs, tests_dir=tests_dir, runs_dir=runs,
                               run_id="s7_budget_steps", max_steps=2)
        bs_dir = Path(res_bs["run_dir"])
        ev_bs = _events(res_bs["trace_path"])
        chk("步数预算：max_steps=2 → 停且给原因 BUDGET_STEPS_EXCEEDED（status=budget_exhausted / verdict=reject / attempts=1）",
            res_bs["status"] == "budget_exhausted" and res_bs["verdict"] == "reject"
            and res_bs["stopped_reason"] == "BUDGET_STEPS_EXCEEDED"
            and res_bs["reasons"][0]["code"] == "BUDGET_STEPS_EXCEEDED"
            and res_bs["attempts_used"] == 1 and res_bs["escalated_to_human"] is False
            and res_bs["budget"]["steps_used"] == 2,
            str({k: res_bs[k] for k in ("status", "stopped_reason", "budget")}))
        chk("步数预算：停后不再跑 Tester / Reviewer（未执行节点无 trace 事件）",
            len(_roles(ev_bs, "Analyst")) == 1 and len(_roles(ev_bs, "Developer")) == 1
            and len(_roles(ev_bs, "Tester")) == 0 and len(_roles(ev_bs, "Reviewer")) == 0
            and any(e["role"] == "Harness" and e["action"] == "budget_stop"
                    and e["code"] == "BUDGET_STEPS_EXCEEDED" for e in ev_bs))
        cp_bs = json.loads((bs_dir / "checkpoint.json").read_text(encoding="utf-8"))
        v_bs = json.loads((bs_dir / "verdict.json").read_text(encoding="utf-8"))
        st_bs = json.loads((bs_dir / "state.json").read_text(encoding="utf-8"))
        chk("步数预算落盘：verdict/state/checkpoint 三处状态一致（budget_exhausted + 原因码）",
            v_bs["status"] == "budget_exhausted" and v_bs["reasons"][0]["code"] == "BUDGET_STEPS_EXCEEDED"
            and v_bs["reasons"][0]["rule"] == "harness"
            and st_bs["status"] == "budget_exhausted"
            and st_bs["stopped_reason"] == "BUDGET_STEPS_EXCEEDED"
            and cp_bs["status"] == "budget_exhausted")

        def dev_usage_tokens(**kw):
            return {"ddl_sql": ddl, "load_sql": load,
                    "usage": {"tokens": 500, "cost_cny": 0.1}}

        res_bt = loop.run_loop("A1", specs_dir=specs, tests_dir=tests_dir, runs_dir=runs,
                               run_id="s7_budget_tokens", developer_fn=dev_usage_tokens,
                               max_tokens=100)
        ev_bt = _events(res_bt["trace_path"])
        dev_bt = _roles(ev_bt, "Developer")[0]
        chk("token 预算：Developer 报 500 tokens > 上限 100 → 停 BUDGET_TOKENS_EXCEEDED，Tester 不跑",
            res_bt["status"] == "budget_exhausted"
            and res_bt["stopped_reason"] == "BUDGET_TOKENS_EXCEEDED"
            and res_bt["reasons"][0]["evidence"]["used"] == 500
            and res_bt["budget"]["tokens_used"] == 500
            and dev_bt["tokens"] == 500 and len(_roles(ev_bt, "Tester")) == 0,
            str({k: res_bt[k] for k in ("status", "stopped_reason", "budget")}))

        def dev_usage_cost(**kw):
            return {"ddl_sql": ddl, "load_sql": load,
                    "usage": {"tokens": 10, "cost_cny": 1.5}}

        res_bc = loop.run_loop("A1", specs_dir=specs, tests_dir=tests_dir, runs_dir=runs,
                               run_id="s7_budget_cost", developer_fn=dev_usage_cost,
                               max_cost_cny=1.0)
        ev_bc = _events(res_bc["trace_path"])
        chk("成本预算：产用 ¥1.5 > 上限 ¥1.0 → 停 BUDGET_COST_EXCEEDED，成本记入 trace / state",
            res_bc["status"] == "budget_exhausted"
            and res_bc["stopped_reason"] == "BUDGET_COST_EXCEEDED"
            and res_bc["budget"]["cost_cny_used"] == 1.5
            and len(_roles(ev_bc, "Tester")) == 0
            and _roles(ev_bc, "Developer")[0]["cost_cny"] == 1.5,
            str({k: res_bc[k] for k in ("status", "stopped_reason", "budget")}))

        # ---------- 8. HITL 读前审批：confirmed_by / confirmed_at 校验 ----------
        ap = analyst.verify_approval("A1", specs)
        chk("verify_approval：A1 审批记录齐全（confirmed_by=owner / confirmed_at / sha256）",
            ap["approved"] is True and ap["confirmed_by"] == "owner"
            and bool(ap["confirmed_at"]) and len(ap["sha256"]) == 64)
        no_app = p / "specs_no_approval"
        shutil.copytree(specs, no_app)
        mf_path = no_app / "manifest.json"
        mf = json.loads(mf_path.read_text(encoding="utf-8"))
        mf["entries"]["A1"].pop("confirmed_by", None)
        mf_path.write_text(json.dumps(mf, ensure_ascii=False, indent=2), encoding="utf-8")
        e1 = e2 = False
        try:
            analyst.verify_approval("A1", no_app)
        except analyst.ApprovalError as exc:
            e1 = "confirmed_by" in str(exc)
        try:
            analyst.load_frozen("A1", no_app)
        except analyst.ApprovalError:
            e2 = True
        chk("缺 confirmed_by → verify_approval / load_frozen 均抛 ApprovalError（没有审批不许读）",
            e1 and e2)
        mf["entries"]["A1"]["confirmed_by"] = "owner"
        mf["entries"]["A1"]["confirmed_at"] = "not-a-date"
        mf_path.write_text(json.dumps(mf, ensure_ascii=False, indent=2), encoding="utf-8")
        e3 = False
        try:
            analyst.verify_approval("A1", no_app)
        except analyst.ApprovalError as exc:
            e3 = "ISO" in str(exc)
        mf["entries"]["A1"]["confirmed_at"] = ""
        mf_path.write_text(json.dumps(mf, ensure_ascii=False, indent=2), encoding="utf-8")
        e4 = False
        try:
            analyst.verify_approval("A1", no_app)
        except analyst.ApprovalError as exc:
            e4 = "confirmed_at" in str(exc)
        chk("confirmed_at 不合法 / 缺失 → ApprovalError（时间格式与必填都校验）", e3 and e4)
        empty_dir = p / "specs_empty"
        empty_dir.mkdir()
        e5 = False
        try:
            analyst.load_frozen("A1", empty_dir)
        except analyst.ApprovalError:
            e5 = True
        chk("目录里无冻结 / 无 manifest 记录 → 读前审批拒绝（ApprovalError）", e5)
        loop_msg = ""
        try:
            loop.run_loop("A1", specs_dir=no_app, tests_dir=tests_dir, runs_dir=runs,
                          run_id="s7_no_approval")
        except loop.LoopError as exc:
            loop_msg = str(exc)
        no_app_ev = _events(runs / "s7_no_approval" / "trace.jsonl")
        chk("循环读前审批：未过审 → LoopError（读前审批校验失败），trace 记 Analyst approval_check error，不进 Developer",
            "读前审批校验失败" in loop_msg
            and any(e["role"] == "Analyst" and e["action"] == "approval_check"
                    and e["status"] == "error" for e in no_app_ev)
            and not (runs / "s7_no_approval" / "attempts" / "a0").exists(),
            loop_msg)

    print(f"\n{ok} / {total} 通过")
    return 0 if ok == total else 1


if __name__ == "__main__":
    raise SystemExit(main())
