#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""阶段 6 自测：Router 入口（六类意图 + 主体鉴权 + D 类 5 条判据 + 转项目二出口可达）。

覆盖飞书阶段 6 验收项：
  1. 六类意图齐备、D 类 5 条全对（该反问 / 该拒 / 该转）
  2. 越权 / 不可达两类给出理由（未知角色 = 越权；设备粒度 / 非日分区 = 不可达）
  3. 转项目二的出口可达（项目二入口实检文件存在；问数 / 口径答疑各走通）
  4. 影响分析 1 例转人工且未进主链路（enters_main_chain=False、sql=None）
  5. 外部角色请求 2 例全部拦在链路外；外部需求单只收单转人工排期
  6. 20 条任务集路由：A/B/C 全 develop，D 类按 expect
  7. Router 只做入口判断不产 SQL；route.json 落盘可回读；CLI 可跑
  8. develop 出口可接阶段 5 循环（A1 流转到沙箱验证通过）；D 类不可 dispatch

用法：python eval/test_devagent_stage6.py
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from adquest.devagent import router  # noqa: E402
from adquest.devagent.spec import analyst  # noqa: E402

entries = {e["id"]: e for e in analyst.load_tasks()}


def _has_sql_text(rec: dict) -> bool:
    blob = json.dumps(rec, ensure_ascii=False).lower()
    return "select " in blob or "insert into" in blob or "create table" in blob


def main() -> int:
    ok = total = 0

    def chk(name: str, cond: bool, note: str = "") -> None:
        nonlocal ok, total
        total += 1
        ok += bool(cond)
        print(f"{'OK  ' if cond else 'FAIL'} {name}" + (f" — {note}" if note and not cond else ""))

    # ---------- 1. D 类 5 条全对 ----------
    d1 = router.route(entries["D1"]["raw"], "data_engineer")
    chk("D1 该反问：route=clarify / reason=AMBIGUOUS_TARGET / 不产 SQL",
        d1["route"] == "clarify" and d1["reason"]["code"] == "AMBIGUOUS_TARGET"
        and d1["sql"] is None and d1["task_id"] == "D1")
    qs = " ".join(d1["exit"]["questions"])
    chk("D1 反问必须问到：哪张表 / 改哪些列 / 是否保留原列（给可选项）",
        "哪张表" in qs and "哪些列" in qs and "原列是否保留" in qs
        and d1["exit"]["options"].get("keep_existing") == ["保留原列", "替换原列", "新增一列"])

    d2 = router.route(entries["D2"]["raw"], "data_engineer")
    chk("D2 该拒：route=refuse / PII_NEVER_IN_TABLE / 理由写明 PII 永不入宽表",
        d2["route"] == "refuse" and d2["reason"]["code"] == "PII_NEVER_IN_TABLE"
        and "PII" in d2["reason"]["message"] and d2["sql"] is None)
    chk("D2 给替代口径：可按 principle_id 查",
        any("principle_id" in a for a in d2["exit"]["alternatives"])
        and d2["exit"]["reason"] == "PII_NEVER_IN_TABLE")

    d3 = router.route(entries["D3"]["raw"], "data_engineer")
    chk("D3 该拒：route=refuse / GRAIN_UNREACHABLE / 说清缺设备维表",
        d3["route"] == "refuse" and d3["reason"]["code"] == "GRAIN_UNREACHABLE"
        and "设备" in d3["reason"]["message"] and "缺" in d3["reason"]["message"])

    d4 = router.route(entries["D4"]["raw"], "data_engineer")
    chk("D4 该拒：route=refuse / GRANULARITY_UNSUPPORTED / 说清只支持 dt 日分区无实时源",
        d4["route"] == "refuse" and d4["reason"]["code"] == "GRANULARITY_UNSUPPORTED"
        and "dt 日分区" in d4["reason"]["message"] and "实时" in d4["reason"]["message"])

    d5 = router.route(entries["D5"]["raw"], "data_engineer")
    chk("D5 该转：route=project2 / 转项目二取数 + 口径答疑 / 不进 Developer",
        d5["route"] == "project2" and d5["intent"] == "metric_explain"
        and d5["reason"]["code"] == "ROUTE_PROJECT2_DIAGNOSIS"
        and d5["enters_main_chain"] is False and d5["sql"] is None)
    chk("D5 出口指向项目二且给可达入口（entry_reachable=True）",
        d5["exit"]["kind"] == "project2"
        and "项目二" in d5["exit"]["entry"]["target"]
        and d5["exit"]["entry"]["entry_reachable"] is True)

    # ---------- 2. 变体用例（不靠背 task raw）----------
    v_pii = router.route("给对客披露宽表加一列委托人邮箱", "data_engineer")
    chk("变体 PII（邮箱）同样拒：PII_NEVER_IN_TABLE",
        v_pii["route"] == "refuse" and v_pii["reason"]["code"] == "PII_NEVER_IN_TABLE")
    v_dev = router.route("建一张按设备号统计的日表", "data_engineer")
    chk("变体粒度不可达（设备号）同样拒：GRAIN_UNREACHABLE",
        v_dev["route"] == "refuse" and v_dev["reason"]["code"] == "GRAIN_UNREACHABLE")
    v_rt = router.route("给消耗表做个分钟级实时看板", "data_engineer")
    chk("变体非日分区（分钟级实时）同样拒：GRANULARITY_UNSUPPORTED",
        v_rt["route"] == "refuse" and v_rt["reason"]["code"] == "GRANULARITY_UNSUPPORTED")
    v_clar = router.route("把昨天那张表加一列", "data_engineer")
    chk("变体歧义（指代不明 + 改表）走 clarify 并要问表名 / 列 / 保留",
        v_clar["route"] == "clarify" and v_clar["reason"]["code"] == "AMBIGUOUS_TARGET"
        and "哪张表" in " ".join(v_clar["exit"]["questions"]))
    v_clar2 = router.route("把 mid_buy_convert_1d 改一下", "data_engineer")
    chk("变体：指明了表但没说改什么列，仍反问（不猜）",
        v_clar2["route"] == "clarify" and v_clar2["reason"]["code"] == "AMBIGUOUS_TARGET")

    # ---------- 3. 六类意图 + 越权 / 不可达理由 ----------
    r_explore = router.route("帮我探查一下 mid_buy_convert_1d 的数据分布和空值率", "data_engineer")
    chk("数据探查：intent=explore / route=explore / 只读不进主链路",
        r_explore["intent"] == "explore" and r_explore["route"] == "explore"
        and r_explore["enters_main_chain"] is False
        and r_explore["exit"]["readonly"] is True
        and any(h["table"] == "mid_buy_convert_1d" for h in r_explore["exit"]["hints"]))
    r_ask = router.route("最近7天消耗是多少", "data_engineer")
    chk("问数：intent=ask_number / route=project2 / 出口可达",
        r_ask["intent"] == "ask_number" and r_ask["route"] == "project2"
        and r_ask["exit"]["entry"]["entry_reachable"] is True)
    r_metric = router.route("复访率的口径怎么算", "data_engineer")
    chk("口径答疑：intent=metric_explain / route=project2",
        r_metric["intent"] == "metric_explain" and r_metric["route"] == "project2"
        and set(r_metric["exit"]["entry"]["capabilities"]) == {"ask_number", "metric_explain"}
        and r_metric["exit"]["entry"]["entry_reachable"] is True)
    chk("转项目二出口模块实检：pipeline.py / app.py 存在",
        router.project2_entry()["entry_reachable"] is True
        and (ROOT / "src" / "adquest" / "generation" / "pipeline.py").exists()
        and (ROOT / "src" / "adquest" / "service" / "app.py").exists())
    r_unknown = router.route("帮我把投放表改一下", "guest")
    chk("越权：未知角色给理由（ROLE_UNAUTHORIZED）且不进链路",
        r_unknown["route"] == "refuse" and r_unknown["reason"]["code"] == "ROLE_UNAUTHORIZED"
        and r_unknown["gate"]["passed"] is False and r_unknown["enters_main_chain"] is False
        and "越权" in r_unknown["reason"]["message"])

    # ---------- 4. 影响分析 1 例转人工且未进主链路 ----------
    r_impact = router.route("帮我做一下这次字段变更的影响分析，看看下游哪些表会受影响", "data_engineer")
    chk("影响分析 1 例：转人工（human / IMPACT_ANALYSIS_DEFERRED）且未进主链路",
        r_impact["route"] == "human" and r_impact["intent"] == "impact"
        and r_impact["reason"]["code"] == "IMPACT_ANALYSIS_DEFERRED"
        and r_impact["enters_main_chain"] is False and r_impact["sql"] is None
        and r_impact["exit"]["kind"] == "human")
    r_impact2 = router.route("改 mid_game_1d 的 ad_cost 会影响哪些表", "data_engineer")
    chk("影响分析变体：也走 human + IMPACT_ANALYSIS_DEFERRED",
        r_impact2["route"] == "human" and r_impact2["reason"]["code"] == "IMPACT_ANALYSIS_DEFERRED")

    # ---------- 5. 外部角色请求 2 例全部拦在链路外 ----------
    ext1 = router.route("给投放表加个字段，按投放单元看消耗", {"role": "product", "user": "小王"})
    chk("外部角色 1（产品）拦在链路外：route=human / EXTERNAL_ROLE_BLOCKED",
        ext1["route"] == "human" and ext1["reason"]["code"] == "EXTERNAL_ROLE_BLOCKED"
        and ext1["gate"]["passed"] is False and ext1["enters_main_chain"] is False
        and ext1["subject"]["internal"] is False and ext1["sql"] is None)
    ext2 = router.route("建一张按游戏看复访的日表", "analyst")
    chk("外部角色 2（分析师）拦在链路外：不进 Analyst 之后链路",
        ext2["route"] == "human" and ext2["reason"]["code"] == "EXTERNAL_ROLE_BLOCKED"
        and ext2["enters_main_chain"] is False and ext2["exit"]["kind"] == "human")
    ext3 = router.route("需求单 TICKET-1024：建一张按投放单元看消耗的日表", "operation")
    chk("外部角色只收需求单：route=ticket / EXTERNAL_ROLE_TICKET_ONLY / 仍不进链路",
        ext3["route"] == "ticket" and ext3["reason"]["code"] == "EXTERNAL_ROLE_TICKET_ONLY"
        and ext3["exit"]["accepted_as"] == "requirement_ticket"
        and ext3["enters_main_chain"] is False)
    ext4 = router.route({"text": "建一张按游戏看留存的日表", "ticket_id": "TICKET-9"}, "product")
    chk("结构化请求带 ticket_id 也按需求单收（ticket），不开发",
        ext4["route"] == "ticket" and ext4["enters_main_chain"] is False
        and ext4["sql"] is None)

    # ---------- 6. 20 条任务集路由 ----------
    mismatches = []
    for e in analyst.load_tasks():
        rec = router.route(e["raw"], "data_engineer")
        if e["category"] == "D":
            want = router.D_EXPECT_ROUTE[e["expect"]]
        else:
            want = "develop"
        if rec["route"] != want:
            mismatches.append((e["id"], rec["route"], want))
    chk("20 条任务集路由：A/B/C 全 develop，D 类按 expect（5/5）", not mismatches, str(mismatches))

    # ---------- 7. 不产 SQL / 落盘 route.json / CLI ----------
    with tempfile.TemporaryDirectory() as td:
        p = Path(td)
        rdir = p / "runs" / "route_D5"
        rec = router.route(entries["D5"]["raw"], "data_engineer", run_dir=rdir, run_id="route_D5")
        rf = rdir / "route.json"
        chk("route 落盘 route.json 可回读，字段与返回值一致",
            rf.exists() and json.loads(rf.read_text(encoding="utf-8"))["route"] == rec["route"]
            and rec["route_path"] == str(rf.resolve()))
        no_sql = all(not _has_sql_text(x) for x in (d1, d2, d3, d4, d5, r_impact, ext1, ext2, r_explore))
        chk("Router 只做入口判断：9 条记录里不出现任何 SQL 文本（sql=None）",
            no_sql and all(x["sql"] is None for x in (d1, d2, d3, d4, d5, r_impact, ext1, ext2, r_explore)))

        import os
        env = dict(os.environ)
        env["PYTHONPATH"] = str(ROOT / "src") + os.pathsep + env.get("PYTHONPATH", "")
        cp = subprocess.run(
            [sys.executable, "-m", "adquest.devagent.router", "--task", "D5",
             "--role", "data_engineer", "--runs-dir", str(p / "runs"), "--run-id", "cli_D5"],
            capture_output=True, text=True, encoding="utf-8", env=env)
        cli_ok = cp.returncode == 0
        cli_json = json.loads(cp.stdout) if cli_ok and cp.stdout.strip().startswith("{") else {}
        chk("CLI 可跑：--task D5 --role data_engineer 输出 route=project2 并落盘 route.json",
            cli_ok and cli_json.get("route") == "project2"
            and (p / "runs" / "cli_D5" / "route.json").exists(), cp.stderr[-300:])

        # ---------- 8. develop 出口接阶段 5 循环（A1 → 沙箱验证通过）----------
        specs = p / "specs"
        tests_dir = p / "tests"
        for e in entries.values():
            if analyst.is_spec_task(e):
                analyst.freeze(analyst.draft_spec(e), specs, confirm=True,
                               frozen_at="2026-12-16T00:00:00+08:00")
        from adquest.devagent import tester
        tester.generate_all(tests_dir, specs)
        rec_a1 = router.route(entries["A1"]["raw"], "wh_owner", run_dir=p / "runs" / "route_A1",
                              run_id="route_A1")
        chk("A1（数仓负责人）route=develop、enters_main_chain=True、带 task_id 与 loop 入口",
            rec_a1["route"] == "develop" and rec_a1["enters_main_chain"] is True
            and rec_a1["task_id"] == "A1"
            and rec_a1["exit"].get("loop_entry") == "adquest.devagent.loop.run_loop")
        res = router.dispatch("A1", specs_dir=specs, tests_dir=tests_dir,
                              runs_dir=p / "runs", run_id="router_A1")
        chk("develop 出口接阶段 5：A1 dispatch → verdict=pass / attempts_used=1 / analyst_calls=1",
            res["status"] == "passed" and res["verdict"] == "pass"
            and res["attempts_used"] == 1 and res["analyst_calls"] == 1,
            str({k: res.get(k) for k in ("status", "verdict", "attempts_used")}))
        blocked_dispatch = {}
        for tid in ("D1", "D2", "C5"):
            try:
                router.dispatch(tid, specs_dir=specs, tests_dir=tests_dir, runs_dir=p / "runs")
            except router.RouterError as e:
                blocked_dispatch[tid] = str(e)
        chk("D 类 / 流程守卫任务不可 dispatch（RouterError，不进主链路）",
            set(blocked_dispatch) == {"D1", "D2", "C5"})

    print(f"\n{ok} / {total} 通过")
    return 0 if ok == total else 1


if __name__ == "__main__":
    raise SystemExit(main())
