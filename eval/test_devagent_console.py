#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""阶段 8.5 自测：交互式研发工作台（逐环执行 + 人工审批）与 HTTP 接口。

覆盖：
  1. 任务目录 / 自由文本候选匹配（14 条已注册单表任务）
  2. Router 各类出口：D1 反问 / D2 拒答 / D5 转项目二 / 外部角色转人工 / C5 流程守卫
  3. Analyst 起草 → 人工审批①：否决非法编辑 / task_id 不一致 / 确认冻结写 manifest + 生成 tests.yaml
  3b. 人工审批① 自然语言重起草（redraft_spec）：多种口语写法 / 增删输出列与指标 / 增删验收 / 异常不落盘
  3c. 会话归档 / 取消归档 / 删除（默认列表隐藏归档，include_archived 可查）
  4. 单步推进 A1 全链路：Developer → Tester → Reviewer → 人工终审交付（attempts=1）
  5. 人工审批①驳回终止
  6. 打回重修：Reviewer 打回 → 人工同意重修（attempt+1）→ Developer 失败 → 再重修 → 通过交付
  7. 修复次数上限：连续 3 次打回后自动转人工（不超过 max_repairs=2）
  8. HTTP 服务：/api/console/tasks、sessions 增查、各动作端点、阶段不符 409、未知会话 404、
     未知动作 404、页面含交互工作台入口

用法：python eval/test_devagent_console.py
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
os.environ.setdefault("ADQUEST_NO_PUBLISH", "1")  # 单测不改真实 adadm 底库（上线发布另有专测）
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "eval"))
# P1-2：Developer 默认走 LLM；单测/离线基线注入确定性构建（不联网、可复现）
os.environ.setdefault("ADQUEST_DEV_MODE", "deterministic")

from adquest.devagent import reviewer, webapp, workflow  # noqa: E402
from adquest.devagent.spec import analyst  # noqa: E402

entries = {e["id"]: e for e in analyst.load_tasks()}


def _expect_error(fn, code: str | None = None):
    try:
        fn()
    except workflow.WorkflowError as exc:
        if code is not None and exc.code != code:
            return None
        return exc
    return None


def _fake_reject(spec: dict) -> dict:
    return {
        "task_id": spec.get("task_id"), "reviewer": "fake.reviewer", "verdict": "reject",
        "reasons": [{"rule": "naming", "code": "FAKE_RULE", "message": "测试打回：模拟规则未过",
                     "evidence": {"attempt": "fake"}}],
        "rules": [{"rule": r, "passed": r != "naming",
                   "violations": ([{"code": "FAKE_RULE", "message": "测试打回"}] if r == "naming" else []),
                   "detail": {}} for r in reviewer.RULES],
        "summary": {"rules_total": len(reviewer.RULES), "rules_passed": len(reviewer.RULES) - 1,
                    "violations": 1, "rubric_enabled": False},
    }


def _http(base: str, path: str, *, method: str = "GET", body=None):
    data = None
    headers = {}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(base + path, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            raw = r.read().decode("utf-8")
            try:
                return r.status, json.loads(raw)
            except Exception:  # noqa: BLE001
                return r.status, raw
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8")
        try:
            return e.code, json.loads(raw)
        except Exception:  # noqa: BLE001
            return e.code, raw


def main() -> int:
    ok = total = 0

    def chk(name: str, cond: bool, note: str = "") -> None:
        nonlocal ok, total
        total += 1
        ok += bool(cond)
        print(f"{'OK  ' if cond else 'FAIL'} {name}" + (f" — {note}" if note and not cond else ""))

    tmp = Path(tempfile.mkdtemp(prefix="console_test_"))
    cdir = tmp / "console"
    try:
        # ---------- 1. 任务目录 / 候选匹配 ----------
        cat = workflow.task_catalog()
        kinds = [t["kind"] for t in cat]
        chk("任务目录：20 条 = 14 单表 + 1 守卫 + 5 出口，is_spec 标注正确",
            len(cat) == 20 and kinds.count("sql_build") == 14 and kinds.count("process_guard") == 1
            and kinds.count("negative_route") == 5
            and next(t for t in cat if t["id"] == "A1")["is_spec"] is True
            and next(t for t in cat if t["id"] == "C5")["is_spec"] is False)
        cands = workflow.task_candidates("帮我建一张按投放单元看买量转化的日表")
        cands_exact = workflow.task_candidates(entries["A1"]["raw"])
        chk("候选匹配：自由文本 top1 = A1；原文精确匹配 score=1.0；只返回单表任务",
            bool(cands) and cands[0]["task_id"] == "A1" and 0 < cands[0]["score"] <= 1.0
            and cands_exact[0]["task_id"] == "A1" and cands_exact[0]["score"] == 1.0
            and all(c["task_id"] not in ("C5", "D1", "D2") for c in cands))

        chk("空需求被拒（bad_request）",
            _expect_error(lambda: workflow.create_session("  ", "data_engineer", console_dir=cdir),
                          "bad_request") is not None)

        # ---------- 2. Router 各类出口 ----------
        s = workflow.create_session(entries["D1"]["raw"], "data_engineer", console_dir=cdir)
        d1_id = s["id"]
        chk("新建会话：stage=new / status=active / 有 create_session 日志",
            s["stage"] == "new" and s["status"] == "active" and len(s["steps"]) == 1
            and s["steps"][0]["role"] == "Human")
        s = workflow.step_router(d1_id, console_dir=cdir)
        fin = s["final"] or {}
        chk("D1：Router 出口 clarify（反问 + 不产 SQL + 结束）",
            s["stage"] == "exit" and s["status"] == "exited" and s["router"]["route"] == "clarify"
            and fin.get("kind") == "router_exit" and fin.get("route") == "clarify"
            and len((fin.get("exit") or {}).get("questions") or []) >= 2
            and fin.get("exit", {}).get("sql") is None and s["router"]["sql"] is None)
        chk("出口会话不能继续 Analyst / Developer（stage 错误码）",
            _expect_error(lambda: workflow.step_analyst(d1_id, console_dir=cdir), "stage") is not None
            and _expect_error(lambda: workflow.step_developer(d1_id, console_dir=cdir), "stage") is not None)

        s = workflow.step_router(
            workflow.create_session(entries["D2"]["raw"], "data_engineer", console_dir=cdir)["id"],
            console_dir=cdir)
        chk("D2：Router 出口 refuse（拒答 + 给替代）",
            s["stage"] == "exit" and s["router"]["route"] == "refuse"
            and len(((s["final"] or {}).get("exit") or {}).get("alternatives") or []) >= 1
            and s["router"]["sql"] is None)
        d2_id = s["id"]

        s = workflow.step_router(
            workflow.create_session(entries["D5"]["raw"], "data_engineer", console_dir=cdir)["id"],
            console_dir=cdir)
        ex5 = (s["final"] or {}).get("exit") or {}
        chk("D5：Router 出口 project2（转项目二 + 入口可达）",
            s["stage"] == "exit" and s["router"]["route"] == "project2"
            and (ex5.get("entry") or {}).get("entry_reachable") is True)

        s = workflow.step_router(
            workflow.create_session("把昨天那张汇总表改一下", "product", console_dir=cdir)["id"],
            console_dir=cdir)
        chk("外部角色（product）：路由到 human 拦截，不进开发链路",
            s["stage"] == "exit" and s["router"]["route"] == "human"
            and s["router"]["gate"]["passed"] is False and s["router"]["enters_main_chain"] is False)

        s = workflow.step_router(
            workflow.create_session(entries["C5"]["raw"], "data_engineer", console_dir=cdir)["id"],
            console_dir=cdir)
        chk("C5：流程守卫型任务 → 出口说明（不产 spec / DDL）",
            s["stage"] == "exit" and (s["final"] or {}).get("kind") == "process_guard"
            and "流程守卫" in (s["note"] or "") and s["task_id"] == "C5"
            and _expect_error(lambda: workflow.step_analyst(s["id"], console_dir=cdir), "stage") is not None)

        s = workflow.step_router(
            workflow.create_session("随便写点什么看看", "boss", console_dir=cdir)["id"],
            console_dir=cdir)
        chk("未知角色：越权拒答 ROLE_UNAUTHORIZED",
            s["stage"] == "exit" and s["router"]["route"] == "refuse"
            and s["router"]["reason"]["code"] == "ROLE_UNAUTHORIZED")

        # ---------- 3. 自由文本 → 候选 → 起草 → 人工审批① ----------
        s = workflow.create_session("帮我建一张按投放单元看买量转化的日表", "data_engineer",
                                    console_dir=cdir)
        fid = s["id"]
        s = workflow.step_router(fid, console_dir=cdir)
        chk("自由文本 develop：未精确命中 → routed_develop + 候选任务（task_id=None）",
            s["stage"] == "routed_develop" and s["task_id"] is None and s["router"]["route"] == "develop"
            and len(s["candidates"]) == 3 and s["candidates"][0]["task_id"] == "A1")
        chk("自由文本未选任务直接起草 → 报错",
            _expect_error(lambda: workflow.step_analyst(fid, console_dir=cdir), "bad_request") is not None)
        chk("选非单表任务（C5）起草 → 报错",
            _expect_error(lambda: workflow.step_analyst(fid, task_id="C5", console_dir=cdir),
                          "bad_request") is not None)
        s = workflow.step_analyst(fid, task_id="A1", console_dir=cdir)
        d = cdir / fid
        chk("Analyst 起草 A1：stage=spec_draft，但未冻结（无 specs/A1.json、无 manifest）",
            s["stage"] == "spec_draft" and s["spec"]["target"]["table"] == "mid_buy_convert_group_1d"
            and not (d / "specs" / "A1.json").exists() and not (d / "specs" / "manifest.json").exists())
        pv = s.get("ddl_preview") or {}
        src_ddl = (pv.get("source_ddl") or [{}])[0].get("ddl", "")
        chk("审批① DDL 预览（HiveSQL）：目标表带分区字段 dt + 逐列 COMMENT，源表同样 HiveSQL 口径",
            pv.get("ok") is True
            and "CREATE TABLE IF NOT EXISTS adadm.mid_buy_convert_group_1d (" in (pv.get("target_ddl") or "")
            and "group_id STRING COMMENT '投放单元 ID'" in (pv.get("target_ddl") or "")
            and "ad_cost DECIMAL(18,2) COMMENT '投放消耗'" in (pv.get("target_ddl") or "")
            and "PARTITIONED BY (dt STRING COMMENT '分区日期（yyyyMMdd）')" in (pv.get("target_ddl") or "")
            and "STORED AS PARQUET;" in (pv.get("target_ddl") or "")
            and "PRIMARY KEY" not in (pv.get("target_ddl") or "")
            and "CREATE TABLE dev.mid_buy_convert_group_1d" in (pv.get("sandbox_ddl") or "")
            and "PRIMARY KEY (group_id, dt)" in (pv.get("sandbox_ddl") or "")
            and (pv.get("source_ddl") or [{}])[0].get("table") == "mid_buy_convert_1d"
            and "CREATE TABLE IF NOT EXISTS adadm.mid_buy_convert_1d (" in src_ddl
            and "pay_amt DECIMAL(18,2) COMMENT '付费金额 [restricted]'" in src_ddl
            and "PARTITIONED BY (dt STRING COMMENT" in src_ddl)
        # 审批① DDL 手工修改 → 反向同步 spec JSON（阶段 8.11）
        # A1 为最小闭环（无 build）：输出列 group_id / dt / principle_id 可改；ad_cost / pay_amt 等度量列由语义层自动派生、只读
        rt = workflow.ddl_sync(s["spec"], pv["target_ddl"])
        chk("ddl_sync 往返：原样 DDL → spec 不变（零改动）",
            rt["spec"] == s["spec"] and rt["changes"] == [] and rt["preview"]["ok"] is True)
        ddl_c = pv["target_ddl"].replace("COMMENT '投放单元 ID'", "COMMENT '投放单元编号'")
        syn_c = workflow.ddl_sync(s["spec"], ddl_c)
        oc_gid = next(c for c in syn_c["spec"]["output_columns"] if c["name"] == "group_id")
        chk("ddl_sync 改列 COMMENT：JSON output_columns.cn 同步，预演 DDL 带新注释",
            oc_gid["cn"] == "投放单元编号"
            and any("group_id 注释 投放单元 ID → 投放单元编号" in x for x in syn_c["changes"])
            and "COMMENT '投放单元编号'" in syn_c["preview"]["target_ddl"])
        ddl_t = pv["target_ddl"].replace("principle_id STRING", "principle_id BIGINT")
        syn_t = workflow.ddl_sync(s["spec"], ddl_t)
        chk("ddl_sync 改列类型：JSON output_columns.type 同步为 bigint",
            next(c for c in syn_t["spec"]["output_columns"] if c["name"] == "principle_id")["type"] == "bigint"
            and any("principle_id 类型 string → bigint" in x for x in syn_t["changes"])
            and "principle_id BIGINT COMMENT '委托人 ID'" in syn_t["preview"]["target_ddl"])
        ddl_del = "\n".join(l for l in pv["target_ddl"].splitlines()
                            if not l.strip().startswith("principle_id "))
        syn_d = workflow.ddl_sync(s["spec"], ddl_del)
        chk("ddl_sync 删列：未被依赖的输出列从 JSON 与预演 DDL 移除",
            not any(c["name"] == "principle_id" for c in syn_d["spec"]["output_columns"])
            and "principle_id" not in syn_d["preview"]["target_ddl"]
            and any("删除列 principle_id" in x for x in syn_d["changes"]))
        err_auto = str(_expect_error(
            lambda: workflow.ddl_sync(s["spec"], pv["target_ddl"].replace("pay_amt DECIMAL(18,2)", "pay_amt BIGINT")),
            "bad_request") or "")
        chk("ddl_sync 拒绝：无 build 任务的自动派生度量列（pay_amt）类型/COMMENT 不可改，提示可改的输出列",
            "自动派生" in err_auto and "可改输出列" in err_auto and "group_id" in err_auto)
        ddl_del_grain = "\n".join(l for l in pv["target_ddl"].splitlines() if not l.strip().startswith("group_id "))
        ddl_add = pv["target_ddl"].replace(
            "  principle_id STRING COMMENT '委托人 ID'",
            "  principle_id STRING COMMENT '委托人 ID',\n  new_col BIGINT COMMENT '新列'")
        err_grain = str(_expect_error(lambda: workflow.ddl_sync(s["spec"], ddl_del_grain), "bad_request") or "")
        err_add = str(_expect_error(lambda: workflow.ddl_sync(s["spec"], ddl_add), "bad_request") or "")
        chk("ddl_sync 拒绝：删粒度键 / 乱加列 / 非法 DDL / 空 spec → bad_request 且不改原 spec",
            "粒度键" in err_grain and "新增列" in err_add
            and _expect_error(lambda: workflow.ddl_sync(s["spec"], "hello"), "bad_request") is not None
            and _expect_error(lambda: workflow.ddl_sync(None, pv["target_ddl"]), "bad_request") is not None
            and workflow.get_session(fid, console_dir=cdir)["spec"] == s["spec"]
            and not (d / "specs" / "manifest.json").exists())
        # 非法编辑：改坏目标表 → 校验不过、不冻结
        bad_spec = json.loads(json.dumps(s["spec"]))
        bad_spec["target"]["table"] = ""
        err = _expect_error(lambda: workflow.approve_spec(fid, spec=bad_spec, console_dir=cdir), "bad_request")
        still = workflow.get_session(fid, console_dir=cdir)
        chk("人工审批①：非法编辑被判不合规、阶段不变、未写 manifest",
            err is not None and still["stage"] == "spec_draft" and not (d / "specs" / "manifest.json").exists())
        # task_id 不一致 → 拒绝冻结
        wrong = json.loads(json.dumps(s["spec"]))
        wrong["task_id"] = "A2"
        err2 = _expect_error(lambda: workflow.approve_spec(fid, spec=wrong, console_dir=cdir), "bad_request")
        chk("人工审批①：spec.task_id 与会话任务不一致 → 禁止冻结",
            err2 is not None and workflow.get_session(fid, console_dir=cdir)["stage"] == "spec_draft")

        # ---------- 3d. 阶段 8.16：模板草案允许改 DDL（改表名 / 粒度 / 指标）→ 另建新表新任务 ----------
        hs = workflow.create_session(entries["A1"]["raw"], console_dir=cdir)
        hsid = hs["id"]
        workflow.step_router(hsid, console_dir=cdir)
        hs = workflow.step_analyst(hsid, new=True, console_dir=cdir)
        hpv = hs.get("ddl_preview") or {}
        chk("命中已有需求按模板起草：仍挂 A1（registry·from_new_request）且可进审批①",
            hs["stage"] == "spec_draft" and hs["task_id"] == "A1"
            and (hs.get("draft_source") or {}).get("kind") == "registry"
            and (hs.get("draft_source") or {}).get("from_new_request") is True
            and hpv.get("ok") is True)
        hddl = (hpv.get("target_ddl") or "").replace(
            "mid_buy_convert_group_1d", "mid_buy_convert_group_alt_1d")
        hsyn = workflow.ddl_sync(hs["spec"], hddl)
        chk("模板任务改 DDL 目标表名（不再报已注册任务不可改）→ 自动另建新任务号 N… + 新表 + 预览通过",
            re.match(r"^N\d{6}_[a-z0-9]{4}$", hsyn["spec"]["task_id"] or "") is not None
            and hsyn["spec"]["task_id"] != "A1"
            and hsyn["spec"]["target"]["table"] == "mid_buy_convert_group_alt_1d"
            and any("另建新任务 A1 →" in x for x in hsyn["changes"])
            and (hsyn.get("preview") or {}).get("ok") is True
            and hs["spec"]["target"]["table"] == "mid_buy_convert_group_1d"
            and workflow.get_session(hsid, console_dir=cdir)["spec"]["task_id"] == "A1")
        hs2 = workflow.approve_spec(hsid, spec=hsyn["spec"], confirmed_by="李一飞", console_dir=cdir)
        hnew = hs2["task_id"]
        h_pub = cdir / hsid
        ht_txt = (h_pub / "tests" / hnew / "tests.yaml").read_text(encoding="utf-8")
        chk("模板改表冻结为新任务 N…：会话 task_id 切到新任务、specs/<N>.json + manifest 写入、draft_source=derived",
            hs2["stage"] == "await_developer" and hnew == hsyn["spec"]["task_id"]
            and (hs2.get("draft_source") or {}).get("kind") == "derived"
            and (hs2.get("draft_source") or {}).get("based_on_task_id") == "A1"
            and (h_pub / "specs" / f"{hnew}.json").exists()
            and hnew in json.loads((h_pub / "specs" / "manifest.json").read_text(encoding="utf-8"))["entries"]
            and not (h_pub / "specs" / "A1.json").exists()
            and any("基于任务模板另建新任务" in e.get("summary", "") for e in hs2["steps"]))
        chk("模板改表后 Tester tests.yaml 按新冻结 spec 动态派生：用例表名=新表、旧用例/旧表未沿用",
            "mid_buy_convert_group_alt_1d" in ht_txt
            and "mid_buy_convert_group_1d" not in ht_txt.replace("mid_buy_convert_group_alt_1d", "")
            and f"task_id: {hnew}" in ht_txt
            and not (h_pub / "tests" / "A1" / "tests.yaml").exists())

        # 改粒度（自然语言重起草）→ 另建新任务 + 改名新表 → 冻结后 tests.yaml 粒度键 / 表名 / 输出列全跟新 spec
        gs0 = workflow.create_session(entries["A1"]["raw"], console_dir=cdir)
        gsid = gs0["id"]
        workflow.step_router(gsid, console_dir=cdir)
        workflow.step_analyst(gsid, task_id="A1", console_dir=cdir)
        gs = workflow.redraft_spec(gsid, instruction="粒度改为 group_id × principle_id × dt", console_dir=cdir)
        chk("redraft「粒度改为 …」：target.grain 更新 + 自动另建新任务号（draft_source=derived）",
            gs["spec"]["target"]["grain"] == "group_id × principle_id × dt"
            and re.match(r"^N\d{6}_[a-z0-9]{4}$", gs["task_id"] or "") is not None
            and gs["task_id"] != "A1"
            and (gs.get("draft_source") or {}).get("kind") == "derived"
            and (gs.get("draft_source") or {}).get("based_on_task_id") == "A1"
            and "粒度 group_id × dt → group_id × principle_id × dt" in (gs["steps"][-1].get("changes") or []),
            str((gs.get("draft_source"), gs["steps"][-1].get("changes")))[:220])
        gpv = workflow.ddl_preview(gs["spec"])
        gsyn = workflow.ddl_sync(gs["spec"], (gpv["target_ddl"] or "").replace(
            "mid_buy_convert_group_1d", "mid_buy_convert_group_grain_1d"))
        gs2 = workflow.approve_spec(gsid, spec=gsyn["spec"], confirmed_by="李一飞", console_dir=cdir)
        gnew = gs2["task_id"]
        gt_txt = (cdir / gsid / "tests" / gnew / "tests.yaml").read_text(encoding="utf-8")
        chk("改粒度 + 改表名冻结后：Tester 用例动态更新（新表名 / 新粒度键 pk_unique / columns_present）",
            gs2["stage"] == "await_developer" and gnew == gs["task_id"]
            and "mid_buy_convert_group_grain_1d" in gt_txt
            and "name: 主键（group_id, principle_id, dt）唯一" in gt_txt
            and "name: 主键（group_id, principle_id, dt）无 NULL" in gt_txt
            and "name: 规格要求的输出列齐全（粒度键 + output_columns）" in gt_txt
            and gt_txt.count("- principle_id") >= 4,
            gt_txt[:200])
        # JSON 直接改粒度（不经过 redraft/ddl_sync）→ ddl-preview 按另建新任务试算通过，冻结时自动另建任务号
        js = workflow.create_session(entries["A1"]["raw"], console_dir=cdir)
        jsid = js["id"]
        workflow.step_router(jsid, console_dir=cdir)
        js = workflow.step_analyst(jsid, task_id="A1", console_dir=cdir)
        jmod = json.loads(json.dumps(js["spec"]))
        jmod["target"]["grain"] = "group_id × principle_id × dt"
        jmod["target"]["table"] = "mid_buy_convert_group_json_1d"
        jpv = workflow.ddl_preview(jmod)
        js2 = workflow.approve_spec(jsid, spec=jmod, confirmed_by="李一飞", console_dir=cdir)
        chk("审批① JSON 直接改表/粒度：ddl-preview 按另建新表试算通过（detached_preview），冻结自动分配新任务号 N…",
            jpv.get("ok") is True and jpv.get("detached_preview") is True
            and js2["stage"] == "await_developer" and js2["task_id"] != "A1"
            and re.match(r"^N\d{6}_[a-z0-9]{4}$", js2["task_id"] or "") is not None
            and js2["spec"]["target"]["grain"] == "group_id × principle_id × dt"
            and js2["spec"]["target"]["table"] == "mid_buy_convert_group_json_1d")

        # 合法确认冻结（带确认人）：写 manifest + 生成 tests.yaml；Developer 才能读
        edited = json.loads(json.dumps(s["spec"]))
        edited["acceptance"] = list(edited.get("acceptance") or []) + ["人工审批补充：上线前复核分区"]
        s = workflow.approve_spec(fid, spec=edited, confirmed_by="李一飞", console_dir=cdir)
        man = json.loads((d / "specs" / "manifest.json").read_text(encoding="utf-8"))
        rec = man["entries"]["A1"]
        ap = analyst.verify_approval("A1", d / "specs")
        chk("人工审批①：确认冻结 → await_developer，manifest 记确认人/时间/sha256，生成 tests.yaml",
            s["stage"] == "await_developer" and s["status"] == "active"
            and s["approval"]["confirmed_by"] == "李一飞" and rec["confirmed_by"] == "李一飞"
            and bool(rec["confirmed_at"]) and len(rec["sha256"]) == 64
            and ap["approved"] is True and ap["confirmed_by"] == "李一飞"
            and (d / "tests" / "A1" / "tests.yaml").exists()
            and json.loads((d / "specs" / "A1.json").read_text(encoding="utf-8"))["acceptance"][-1]
            == "人工审批补充：上线前复核分区")
        chk("冻结后重复审批 / 跳过环节 → stage 错误",
            _expect_error(lambda: workflow.approve_spec(fid, console_dir=cdir), "stage") is not None
            and _expect_error(lambda: workflow.step_tester(fid, console_dir=cdir), "stage") is not None
            and _expect_error(lambda: workflow.step_reviewer(fid, console_dir=cdir), "stage") is not None)

        # ---------- 4. A1 单步全链路 → 人工终审交付 ----------
        s = workflow.step_developer(fid, console_dir=cdir)
        art = s["artifacts"]
        cur = next(a for a in s["attempts"] if a["attempt"] == 0)
        chk("Developer：生成 DDL / 装载 SQL，沙箱建表 >0 行，窗口已解析；停在产物人工确认",
            s["stage"] == "await_developer_confirm" and "CREATE TABLE" in art["ddl_sql"].upper()
            and "adadm.mid_buy_convert_1d" in art["load_sql"] and cur["rows"] > 0
            and cur["developer"] == "ok" and cur["validation"]["ok"] is True
            and bool((cur.get("window") or {}).get("start")) and bool((cur.get("window") or {}).get("end"))
            and s.get("can_back") is True and s.get("back_to") == "await_developer")
        chk("Developer 产物落 attempts/a0/{ddl,load}.sql",
            (d / "attempts" / "a0" / "ddl.sql").exists() and (d / "attempts" / "a0" / "load.sql").exists())
        s = workflow.confirm_developer(fid, by="李一飞", console_dir=cdir)
        cur = next(a for a in s["attempts"] if a["attempt"] == 0)
        chk("人工确认 ③ Developer 产物（未修改）→ await_tester，记录 confirmed_by / edited 不置真",
            s["stage"] == "await_tester" and cur.get("confirmed_by") == "李一飞"
            and bool(cur.get("confirmed_at")) and cur.get("edited") is not True
            and any(e["role"] == "Human" and e["action"] == "confirm_developer" for e in s["steps"]))
        s = workflow.step_tester(fid, console_dir=cdir)
        rep = s["artifacts"]["tester_report"] or {}
        dbs = list((d / "sandboxes").glob("*/work.duckdb"))
        chk("Tester：报告 pass 且用例全过（total>0），沙箱 work.duckdb 已截断为 0 字节；停在结果人工确认",
            s["stage"] == "await_tester_confirm" and rep.get("verdict") == "pass"
            and rep["summary"]["total"] > 0 and rep["summary"]["passed"] == rep["summary"]["total"]
            and (d / "attempts" / "a0" / "tester_report.json").exists()
            and bool(dbs) and all(p.stat().st_size == 0 for p in dbs))
        s = workflow.confirm_tester(fid, by="李一飞", console_dir=cdir)
        chk("人工确认 ④ Tester 结果 → await_reviewer",
            s["stage"] == "await_reviewer"
            and any(e["role"] == "Human" and e["action"] == "confirm_tester" for e in s["steps"]))
        s = workflow.step_reviewer(fid, console_dir=cdir)
        vd = s["artifacts"]["verdict"] or {}
        chk("Reviewer：七规则全过，停在裁决人工确认（await_reviewer_confirm，不自动交付）",
            s["stage"] == "await_reviewer_confirm" and vd.get("verdict") == "pass"
            and vd["summary"]["rules_total"] == len(reviewer.RULES)
            and vd["summary"]["rules_passed"] == len(reviewer.RULES)
            and not (vd.get("reasons") or []) and s["status"] == "active")
        s = workflow.confirm_reviewer(fid, by="李一飞", console_dir=cdir)
        chk("人工确认 ⑤ Reviewer 放行 → await_final_approval",
            s["stage"] == "await_final_approval"
            and any(e["role"] == "Human" and e["action"] == "confirm_reviewer" for e in s["steps"]))
        s = workflow.final_approve(fid, by="李一飞", console_dir=cdir)
        trace_lines = [x for x in (d / "trace.jsonl").read_text(encoding="utf-8").splitlines() if x.strip()]
        chk("人工终审放行：stage=done / status=done，attempts=1、修复 0，日志与 trace 对齐",
            s["stage"] == "done" and s["status"] == "done"
            and s["final"]["approved_by"] == "李一飞" and s["attempts_used"] == 1
            and s["repairs_used"] == 0 and len(s["steps"]) == 11 and len(trace_lines) == 11
            and any(e["role"] == "Human" and e["action"] == "approve_spec" for e in s["steps"])
            and any(e["role"] == "Human" and e["action"] == "final_approve" for e in s["steps"]))
        chk("终态后继续操作 → stage 错误；会话详情带 artifacts / files",
            _expect_error(lambda: workflow.step_developer(fid, console_dir=cdir), "stage") is not None
            and _expect_error(lambda: workflow.final_approve(fid, console_dir=cdir), "stage") is not None
            and s["files"]["tests_yaml"].endswith("tests.yaml") and bool(s["files"]["specs_dir"]))
        chk("get_session：未知 / 非法 ID 返回 None；list_sessions 含本会话",
            workflow.get_session("nope1234", console_dir=cdir) is None
            and workflow.get_session("../evil", console_dir=cdir) is None
            and any(r["id"] == fid and r["stage"] == "done"
                    for r in workflow.list_sessions(console_dir=cdir, limit=50)))

        # ---------- 4b. 人工审批① 辅助：自然语言重起草（redraft_spec） ----------
        s = workflow.create_session(entries["A1"]["raw"], "data_engineer", console_dir=cdir)
        rd_id = s["id"]
        workflow.step_router(rd_id, console_dir=cdir)
        workflow.step_analyst(rd_id, console_dir=cdir)
        d_rd = cdir / rd_id
        chk("重起草：空说明被拒（bad_request）",
            _expect_error(lambda: workflow.redraft_spec(rd_id, instruction="  ", console_dir=cdir),
                          "bad_request") is not None)
        s = workflow.redraft_spec(
            rd_id,
            instruction="输出列加上 ltv_total；指标去掉 ad_expo_cnt；验收加一条：建表后行数大于 0",
            by="李一飞", console_dir=cdir)
        new_col = next((c for c in s["spec"]["output_columns"] if c["name"] == "ltv_total"), None)
        chk("重起草（自然语言）：加输出列 + 删指标 + 追加验收 → 仍 spec_draft 未冻结，写 Analyst/redraft_spec 日志",
            s["stage"] == "spec_draft" and s["status"] == "active" and s["approval"] is None
            and new_col is not None and new_col.get("type") and new_col.get("cn")
            and "ad_expo_cnt" not in [m["name"] for m in s["spec"]["metrics"]]
            and s["spec"]["acceptance"][-1] == "建表后行数大于 0"
            and not (d_rd / "specs" / "manifest.json").exists()
            and any(e["role"] == "Analyst" and e["action"] == "redraft_spec"
                    and e.get("by") == "李一飞" for e in s["steps"]))
        err_col = _expect_error(
            lambda: workflow.redraft_spec(rd_id, instruction="输出列加上 not_a_real_col", console_dir=cdir),
            "bad_request")
        err_grain = _expect_error(
            lambda: workflow.redraft_spec(rd_id, instruction="去掉输出列 group_id", console_dir=cdir),
            "bad_request")
        chk("重起草异常：未知列 / 删粒度键 → bad_request 且草案不变",
            err_col is not None and err_grain is not None and "粒度键" in str(err_grain)
            and [c["name"] for c in workflow.get_session(rd_id, console_dir=cdir)["spec"]["output_columns"]][-1]
            == "ltv_total")
        s = workflow.redraft_spec(rd_id, instruction="换成 A3", console_dir=cdir)
        chk("重起草：换成 A3 → task_id / target 切到 A3 默认草案并校验通过",
            s["task_id"] == "A3" and s["spec"]["task_id"] == "A3"
            and s["spec"]["target"]["table"] == entries["A3"]["target_table"]
            and s["stage"] == "spec_draft")
        s = workflow.redraft_spec(rd_id, instruction="指标加上 roi_7d", console_dir=cdir)
        chk("重起草：带窗口指标 roi_7d → {name: roi, window: 7d}",
            {"name": "roi", "window": "7d"} in s["spec"]["metrics"])
        err_unknown = _expect_error(
            lambda: workflow.redraft_spec(rd_id, instruction="随便改改", console_dir=cdir), "bad_request")
        err_dup = _expect_error(
            lambda: workflow.redraft_spec(rd_id, instruction="指标加上 ad_cost", console_dir=cdir), "bad_request")
        err_build = _expect_error(
            lambda: workflow.redraft_spec(rd_id, instruction="输出列加上 ltv_total", console_dir=cdir),
            "bad_request")
        after_err = workflow.get_session(rd_id, console_dir=cdir)
        chk("重起草异常：无法识别 / 重复指标 / 带 build 任务增删输出列 → bad_request，草案不变",
            err_unknown is not None and err_dup is not None and err_build is not None
            and "build" in str(err_build)
            and after_err["spec"]["task_id"] == "A3"
            and {"name": "roi", "window": "7d"} in after_err["spec"]["metrics"])
        chk("重起草：非 spec_draft 阶段（出口会话）→ stage 错误",
            _expect_error(lambda: workflow.redraft_spec(d1_id, instruction="换成 A1", console_dir=cdir),
                          "stage") is not None)
        s = workflow.approve_spec(rd_id, confirmed_by="李一飞", console_dir=cdir)
        frozen_a3 = json.loads((d_rd / "specs" / "A3.json").read_text(encoding="utf-8"))
        chk("重起草后确认冻结：冻结的是重起草后的草案（含 roi_7d），冻结后不能再重起草",
            s["stage"] == "await_developer"
            and {"name": "roi", "window": "7d"} in frozen_a3["metrics"]
            and _expect_error(lambda: workflow.redraft_spec(rd_id, instruction="换成 A1", console_dir=cdir),
                              "stage") is not None)

        # ---------- 4c. 重起草：更自然的口语写法 + 删除验收 ----------
        s = workflow.create_session(entries["A1"]["raw"], "data_engineer", console_dir=cdir)
        nat_id = s["id"]
        workflow.step_router(nat_id, console_dir=cdir)
        workflow.step_analyst(nat_id, console_dir=cdir)
        s = workflow.redraft_spec(nat_id, instruction="把规格改成 A3", console_dir=cdir)
        chk("重起草口语写法：把规格改成 A3 → 切到 A3 并重置草案",
            s["task_id"] == "A3" and s["spec"]["task_id"] == "A3"
            and s["spec"]["target"]["table"] == entries["A3"]["target_table"])
        s = workflow.redraft_spec(nat_id, instruction="用 A1 重新起草", console_dir=cdir)
        chk("重起草口语写法：把 A1 重新起草 → 切回 A1",
            s["task_id"] == "A1" and s["spec"]["task_id"] == "A1")
        s = workflow.redraft_spec(
            nat_id,
            instruction="把 ltv_total 加到输出列；加上 roi_7d 这个指标；加一条验收：沙箱建表后行数大于 0",
            console_dir=cdir)
        chk("重起草口语写法：把字句加输出列 / 后置定语加指标 / 加一条验收",
            any(c["name"] == "ltv_total" for c in s["spec"]["output_columns"])
            and {"name": "roi", "window": "7d"} in s["spec"]["metrics"]
            and s["spec"]["acceptance"][-1] == "沙箱建表后行数大于 0")
        n_acc = len(s["spec"]["acceptance"])
        s = workflow.redraft_spec(
            nat_id, instruction="不要 ltv_total 列；删掉指标 roi_7d；删除验收第 " + str(n_acc) + " 条",
            console_dir=cdir)
        chk("重起草口语写法：不要 xxx 列 / 删掉指标 / 删除验收第 N 条",
            all(c["name"] != "ltv_total" for c in s["spec"]["output_columns"])
            and all(not (m.get("name") == "roi" and m.get("window") == "7d")
                    for m in s["spec"]["metrics"])
            and len(s["spec"]["acceptance"]) == n_acc - 1)
        bad_acc = _expect_error(
            lambda: workflow.redraft_spec(nat_id, instruction="删除验收第 99 条", console_dir=cdir),
            "bad_request")
        chk("重起草异常：删除不存在的验收条目 → bad_request 且草案不变",
            bad_acc is not None and "验收" in str(bad_acc)
            and len(workflow.get_session(nat_id, console_dir=cdir)["spec"]["acceptance"]) == n_acc - 1)

        # ---------- 4d. 会话归档 / 取消归档 / 删除 ----------
        s = workflow.archive_session(nat_id, archived=True, console_dir=cdir)
        chk("归档会话：archived=True + archived_at + 日志；默认列表隐藏、include_archived 可见",
            s["archived"] is True and bool(s.get("archived_at"))
            and any(e["action"] == "archive_session" for e in s["steps"])
            and all(r["id"] != nat_id
                    for r in workflow.list_sessions(console_dir=cdir, limit=100))
            and any(r["id"] == nat_id and r["archived"] is True
                    for r in workflow.list_sessions(console_dir=cdir, limit=100,
                                                    include_archived=True)))
        s = workflow.archive_session(nat_id, archived=False, console_dir=cdir)
        chk("取消归档：archived=False，重新出现在默认会话列表",
            s["archived"] is False and s.get("archived_at") is None
            and any(r["id"] == nat_id
                    for r in workflow.list_sessions(console_dir=cdir, limit=100)))
        deleted = workflow.delete_session(nat_id, console_dir=cdir)
        chk("删除会话：目录移除、get_session 返回 None、重复删除报 not_found",
            deleted.get("ok") is True and deleted.get("deleted") == nat_id
            and not (cdir / nat_id).exists()
            and workflow.get_session(nat_id, console_dir=cdir) is None
            and _expect_error(lambda: workflow.delete_session("nope1234", console_dir=cdir),
                              "not_found") is not None)

        # ---------- 5. 人工审批① 驳回终止 ----------
        s = workflow.create_session(entries["A2"]["raw"], "data_engineer", console_dir=cdir)
        rej_id = s["id"]
        workflow.step_router(rej_id, console_dir=cdir)
        workflow.step_analyst(rej_id, console_dir=cdir)
        s = workflow.reject_spec(rej_id, reason="口径与业务不符", confirmed_by="李一飞", console_dir=cdir)
        chk("人工审批① 驳回：spec_rejected / rejected，不冻结、不可再审批或继续链路",
            s["stage"] == "spec_rejected" and s["status"] == "rejected"
            and s["final"]["reason"] == "口径与业务不符"
            and not (cdir / rej_id / "specs" / "manifest.json").exists()
            and _expect_error(lambda: workflow.approve_spec(rej_id, console_dir=cdir), "stage") is not None
            and _expect_error(lambda: workflow.step_developer(rej_id, console_dir=cdir), "stage") is not None)

        # ---------- 6. 打回重修：Reviewer 打回 → 同意重修 → Developer 失败 → 再重修 → 通过 ----------
        s = workflow.create_session(entries["A1"]["raw"], "data_engineer", console_dir=cdir)
        rp_id = s["id"]
        workflow.step_router(rp_id, console_dir=cdir)
        workflow.step_analyst(rp_id, console_dir=cdir)
        workflow.approve_spec(rp_id, console_dir=cdir)
        workflow.step_developer(rp_id, console_dir=cdir)
        workflow.confirm_developer(rp_id, console_dir=cdir)
        workflow.step_tester(rp_id, console_dir=cdir)
        workflow.confirm_tester(rp_id, console_dir=cdir)

        orig_review = reviewer.review
        orig_dev = workflow.developer.run_frozen
        try:
            reviewer.review = lambda spec, ddl_sql, load_sql, tests=None, report=None, **kw: _fake_reject(spec)
            s = workflow.step_reviewer(rp_id, console_dir=cdir)
            s_conf = s
            s = workflow.confirm_reviewer(rp_id, by="李一飞", console_dir=cdir)
        finally:
            reviewer.review = orig_review
        chk("Reviewer 打回：先停在 await_reviewer_confirm，人工确认后才进 await_repair_decision（不自动重修）",
            s_conf["stage"] == "await_reviewer_confirm"
            and s["stage"] == "await_repair_decision" and s["status"] == "active"
            and len(s["last_reasons"]) == 1 and s["last_reasons"][0]["code"] == "FAKE_RULE"
            and s["attempt"] == 0 and s["feedback"]
            and (cdir / rp_id / "attempts" / "a0" / "feedback.json").exists()
            and _expect_error(lambda: workflow.step_developer(rp_id, console_dir=cdir), "stage") is not None)

        s = workflow.decide_repair(rp_id, approve=True, by="李一飞", console_dir=cdir)
        chk("人工审批②：同意打回重修 → attempt+1、回到 await_developer，Developer 收到 feedback",
            s["stage"] == "await_developer" and s["attempt"] == 1 and s["status"] == "active"
            and len(s["feedback"]) == 1
            and any(e["action"] == "approve_repair" for e in s["steps"]))

        # 第二轮 Developer 失败（模拟静态校验不过）→ 仍走人工审批②
        def _boom(*a, **kw):
            raise RuntimeError("模拟：静态校验未通过 R3")
        try:
            workflow.developer.run_frozen = _boom
            s = workflow.step_developer(rp_id, console_dir=cdir)
        finally:
            workflow.developer.run_frozen = orig_dev
        v_err = s["artifacts"]["verdict"] or {}
        chk("Developer 失败：落 DEVELOPER_ERROR 裁决 → await_repair_decision（不崩、可重修）",
            s["stage"] == "await_repair_decision"
            and s["last_reasons"][0]["rule"] == "developer"
            and s["last_reasons"][0]["code"] == "DEVELOPER_ERROR"
            and "模拟：静态校验未通过" in s["last_reasons"][0]["message"]
            and v_err.get("verdict") == "reject" and s["attempts"][-1]["developer"] == "error")

        s = workflow.decide_repair(rp_id, approve=True, console_dir=cdir)
        chk("再次同意重修 → attempt=2（上限内）", s["attempt"] == 2 and s["stage"] == "await_developer")
        s = workflow.step_developer(rp_id, console_dir=cdir)
        s = workflow.confirm_developer(rp_id, console_dir=cdir)
        s = workflow.step_tester(rp_id, console_dir=cdir)
        s = workflow.confirm_tester(rp_id, console_dir=cdir)
        s = workflow.step_reviewer(rp_id, console_dir=cdir)
        s = workflow.confirm_reviewer(rp_id, console_dir=cdir)
        s = workflow.final_approve(rp_id, by="李一飞", console_dir=cdir)
        chk("第 3 次尝试通过 → 终审交付：attempts=3、修复 2，尝试历史完整",
            s["stage"] == "done" and s["attempts_used"] == 3 and s["repairs_used"] == 2
            and len(s["attempts"]) == 3
            and s["attempts"][0]["reviewer"]["verdict"] == "reject"
            and s["attempts"][1]["developer"] == "error"
            and s["attempts"][2]["reviewer"]["verdict"] == "pass")

        # ---------- 7. 修复次数上限：连续打回 → 自动转人工 ----------
        s = workflow.create_session(entries["A1"]["raw"], "data_engineer", console_dir=cdir)
        lim_id = s["id"]
        workflow.step_router(lim_id, console_dir=cdir)
        workflow.step_analyst(lim_id, console_dir=cdir)
        workflow.approve_spec(lim_id, console_dir=cdir)
        try:
            reviewer.review = lambda spec, ddl_sql, load_sql, tests=None, report=None, **kw: _fake_reject(spec)
            workflow.step_developer(lim_id, console_dir=cdir)
            workflow.confirm_developer(lim_id, console_dir=cdir)
            workflow.step_tester(lim_id, console_dir=cdir)
            workflow.confirm_tester(lim_id, console_dir=cdir)
            s = workflow.step_reviewer(lim_id, console_dir=cdir)
            chk("第 1 次打回：Reviewer 停在 await_reviewer_confirm，确认后 await_repair_decision",
                s["stage"] == "await_reviewer_confirm"
                and workflow.confirm_reviewer(lim_id, console_dir=cdir)["stage"] == "await_repair_decision")
            workflow.decide_repair(lim_id, approve=True, console_dir=cdir)
            workflow.step_developer(lim_id, console_dir=cdir)
            workflow.confirm_developer(lim_id, console_dir=cdir)
            workflow.step_tester(lim_id, console_dir=cdir)
            workflow.confirm_tester(lim_id, console_dir=cdir)
            s = workflow.step_reviewer(lim_id, console_dir=cdir)
            chk("第 2 次打回（已用修复 1/2）：仍 await_repair_decision",
                s["stage"] == "await_reviewer_confirm"
                and workflow.confirm_reviewer(lim_id, console_dir=cdir)["stage"] == "await_repair_decision")
            workflow.decide_repair(lim_id, approve=True, console_dir=cdir)
            workflow.step_developer(lim_id, console_dir=cdir)
            workflow.confirm_developer(lim_id, console_dir=cdir)
            workflow.step_tester(lim_id, console_dir=cdir)
            workflow.confirm_tester(lim_id, console_dir=cdir)
            s = workflow.step_reviewer(lim_id, console_dir=cdir)
            s = workflow.confirm_reviewer(lim_id, console_dir=cdir)
        finally:
            reviewer.review = orig_review
        chk("第 3 次打回（修复已用尽 2/2）：自动 human_required，不再给重修按钮，转人工有日志",
            s["stage"] == "human_required" and s["status"] == "human_required"
            and s["attempts_used"] == 3 and s["repairs_used"] == 2
            and (s["final"] or {}).get("kind") == "human_required"
            and "修复机会" in (s["final"] or {}).get("message", "")
            and any(e["role"] == "Human" and e["action"] == "escalate" for e in s["steps"])
            and _expect_error(lambda: workflow.decide_repair(lim_id, approve=True, console_dir=cdir),
                              "stage") is not None
            and _expect_error(lambda: workflow.final_approve(lim_id, console_dir=cdir), "stage") is not None)

        # 人工选择转人工终止（await_repair_decision）
        s = workflow.create_session(entries["A3"]["raw"], "data_engineer", console_dir=cdir)
        esc_id = s["id"]
        workflow.step_router(esc_id, console_dir=cdir)
        workflow.step_analyst(esc_id, console_dir=cdir)
        workflow.approve_spec(esc_id, console_dir=cdir)
        try:
            reviewer.review = lambda spec, ddl_sql, load_sql, tests=None, report=None, **kw: _fake_reject(spec)
            workflow.step_developer(esc_id, console_dir=cdir)
            workflow.confirm_developer(esc_id, console_dir=cdir)
            workflow.step_tester(esc_id, console_dir=cdir)
            workflow.confirm_tester(esc_id, console_dir=cdir)
            workflow.step_reviewer(esc_id, console_dir=cdir)
            workflow.confirm_reviewer(esc_id, console_dir=cdir)
        finally:
            reviewer.review = orig_review
        s = workflow.decide_repair(esc_id, approve=False, reason="修复方向需人工定夺", by="李一飞",
                                   console_dir=cdir)
        chk("人工审批②：选择转人工终止 → human_required / human_required，记录理由",
            s["stage"] == "human_required" and s["status"] == "human_required"
            and s["final"]["kind"] == "human_required" and "人工定夺" in s["final"]["message"])

        # ---------- 8. HTTP 服务（port=0） ----------
        srv = webapp.make_server("127.0.0.1", 0, report_path=tmp / "report.json",
                                 runs_dir=tmp / "runs", specs_dir=tmp / "specs",
                                 tests_dir=tmp / "tests", single_dir=tmp / "single",
                                 console_dir=cdir)
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        try:
            st, html = _http(base, "/")
            chk("GET /：页面含交互工作台入口（需求输入 / 人工审批 / 会话记录）与旧看板、重起草入口与 toast/回车提交、推荐已有表 / 新需求起草入口",
                st == 200 and isinstance(html, str) and "交互工作台" in html
                and "人工审批" in html and "api/console/sessions" in html and "api/run/" in html
                and "redraft-spec" in html and "spec-instruction" in html
                and 'id="toast"' in html and "keydown" in html
                and 'id="btn-new"' in html and 'id="btn-archive"' in html
                and 'id="btn-delete"' in html and 'id="show-archived"' in html
                and 'id="req-role"' not in html and "数据研发工程师" in html
                and "renderDdlPreview" in html and "ddl-preview" in html
                and "推荐已有表" in html and "按新需求起草" in html
                and "query_sql" in html and "btn-draft-new" in html and "new: true" in html
                and 'id="side-sessions"' in html and "会话管理" in html
                and "renderSideSessions" in html and "fmtSql" in html and "side-flow" not in html
                and "Agent 编队" not in html and "工作台不调用" not in html
                and "HiveSQL" in html and "PARTITIONED BY" not in html
                and "加工口径（LOAD SQL）" in html and "固定判据" in html and "用例明细" in html
                and "核查依据" in html and "ruleEvidence" in html and "RULE_DESC" in html
                and 'id="approver-name"' not in html and "引擎在线" not in html
                and "side-foot" not in html and "终审人" not in html)
            chk("GET /（1.4.2）：返回上一步按钮 / 推荐主按钮复制 SQL / 新建入口折叠 / 三个确认面板可编辑 SQL / 无「规格」字样",
                'id="btn-back"' in html and "doAction('back'" in html
                and 'id="btn-copy-sql-main"' in html and "复制查询 SQL 直接取数" in html
                and '<details class="new-build">' in html and "仍要新建表 / 重新开发" in html
                and 'id="btn-draft-new">✨ 按新需求起草新 DDL（LLM）</button>' in html
                and 'id="dev-ddl"' in html and 'id="dev-load"' in html
                and 'id="btn-confirm-dev"' in html and "confirm-developer" in html
                and 'id="btn-confirm-tester"' in html and "confirm-tester" in html
                and 'id="btn-confirm-reviewer"' in html and "confirm-reviewer" in html
                and "await_developer_confirm" in html and "await_tester_confirm" in html
                and "await_reviewer_confirm" in html
                and "规格" not in html)
            chk("GET /（1.4.3）：右上角工作区切换 / 侧栏 SVG 动态流程图 / 审批① 可改 DDL + JSON 折叠 + ddl-sync / ④⑤ 报告内嵌确认框",
                'id="ws-tabs"' in html and 'class="ws-tab' in html and "工作区选择" in html
                and "会话管理 · SESSIONS" in html and "数据梦工厂" in html
                and "sess-item" in html and "renderSideSessions" in html
                and "side-flow" not in html and "renderSideFlow" not in html and "ADQUEST" not in html
                and 'id="spec-ddl-edit"' in html and 'class="spec-json-fold"' in html
                and "ddl-sync" in html and "spec-json-fold" in html
                and 'id="spec-ddl-edit"' in html and "JSON 已同步" in html
                and "testerReportInner" in html and "reviewerVerdictInner" in html
                and "hcheck-report" in html and "hcheck-btn" in html
                and "nb-opt" not in html and "btn-use-rec" not in html
                and "复用任务模板" not in html and "LLM 全新起草" not in html)
            chk("GET /（1.5.0）：左上「数据梦工厂」+ 左侧改会话管理（无 Agent 工作流/侧栏 SVG、无主区 session-bar）+ 审批① 重新起草按钮不抢高亮 + ③ 核心产物=加工口径（SQL 格式化 fmtSql）",
                "数据梦工厂" in html and "ADQUEST" not in html
                and 'id="side-sessions"' in html and "会话管理" in html and "renderSideSessions" in html
                and "side-flow" not in html and "renderSideFlow" not in html and "sideFlowModel" not in html
                and "flow-canvas" not in html and "ff-loop" not in html and "flowGrad" not in html
                and 'class="session-bar card"' not in html and 'id="session-select"' not in html
                and "session-select" not in html and "btn-open" not in html
                and 'class="btn" id="btn-redraft"' in html and 'class="btn primary" id="btn-redraft"' not in html
                and "function fmtSql(" in html and "fmtSql(art.load_sql)" in html and "fmtSql(art.ddl_sql)" in html
                and "③ Developer 产出 · 加工口径（LOAD SQL）" in html
                and "本步核心产物 = 加工口径（LOAD SQL）" in html and "核心产物</span>" in html
                and "生成方式：" in html
                and "renderSideSessions();" in html and "openSession(it.dataset.sid)" in html
                and 'id="btn-republish"' in html and "重试发布上线" in html
                and "doAction('republish'" in html and "正在重新发布上线…" in html
                and 'id="spec-grain-edit"' in html and "表粒度" in html
                and "另建新任务" in html and "按新 spec 动态生成" in html
                and "-webkit-line-clamp: 2" in html and "padding: 8px 14px" in html
                and "width: 244px; flex: 0 0 244px" in html
                and 'sess-time' in html and 'sess-meta' not in html and 'class="sess-id"' not in html)

            chk("GET /（1.4.5）：推荐卡主操作区只留复制 SQL、LLM 起草按钮收进折叠且旧两张说明卡移除 / 执行确认后滚回执行链路顶部 scrollToExecHead",
                html.index('id="btn-copy-sql-main"') < html.index('<details class="new-build"')
                and html.index('<details class="new-build"') < html.index('id="btn-draft-new"')
                and "命中已有任务优先按模板创建" in html
                and "按新需求起草 · 命中已有任务优先按模板创建" in html
                and "function scrollToExecHead" in html and "scrollToExecHead();" in html
                and 'id="bench-exec-head"' in html
                and "keepViewport" not in html
                and "bench-flow-hint" in html)

            st, tj = _http(base, "/api/console/tasks")
            chk("GET /api/console/tasks：20 条任务目录（14 is_spec）",
                st == 200 and len(tj["tasks"]) == 20
                and sum(1 for t in tj["tasks"] if t["is_spec"]) == 14)

            st, rj = _http(base, "/api/console/sessions", method="POST",
                           body={"text": "  ", "role": "data_engineer"})
            chk("POST /api/console/sessions：空需求 → 400 ok=False",
                st == 400 and rj["ok"] is False and "需求" in rj["error"])

            st, rj = _http(base, "/api/console/sessions", method="POST",
                           body={"text": entries["D2"]["raw"], "role": "data_engineer"})
            sid2 = rj["session"]["id"]
            chk("POST 创建会话（D2）→ 200 session/new",
                st == 200 and rj["ok"] is True and rj["session"]["stage"] == "new"
                and rj["session"]["input"]["role"] == "data_engineer")

            st, rj = _http(base, f"/api/console/sessions/{sid2}/router", method="POST", body={})
            chk("POST router（D2）→ 出口 refuse",
                st == 200 and rj["session"]["stage"] == "exit"
                and rj["session"]["router"]["route"] == "refuse")

            st, rj = _http(base, f"/api/console/sessions/{sid2}/developer", method="POST", body={})
            chk("POST 阶段不符（出口会话点 developer）→ 409 code=stage",
                st == 409 and rj["ok"] is False and rj.get("code") == "stage")
            st, rj = _http(base, f"/api/console/sessions/{sid2}/redraft-spec", method="POST",
                           body={"instruction": "换成 A1"})
            chk("POST 阶段不符（出口会话点 redraft-spec）→ 409 code=stage",
                st == 409 and rj["ok"] is False and rj.get("code") == "stage")
            st, rj = _http(base, "/api/console/sessions", method="POST",
                           body={"text": entries["A1"]["raw"], "role": "data_engineer"})
            rid = rj["session"]["id"]
            _http(base, f"/api/console/sessions/{rid}/router", method="POST", body={})
            _http(base, f"/api/console/sessions/{rid}/analyst", method="POST", body={})
            st, rj = _http(base, f"/api/console/sessions/{rid}/ddl-preview", method="POST", body={})
            pv0 = (rj or {}).get("preview") or {}
            chk("POST ddl-preview（当前草案）→ 200，带目标表 HiveSQL DDL 预览（分区 + COMMENT）",
                st == 200 and rj.get("ok") is True and pv0.get("ok") is True
                and "CREATE TABLE IF NOT EXISTS adadm.mid_buy_convert_group_1d (" in (pv0.get("target_ddl") or "")
                and "PARTITIONED BY (dt STRING COMMENT" in (pv0.get("target_ddl") or "")
                and "COMMENT '投放消耗'" in (pv0.get("target_ddl") or "")
                and "CREATE TABLE dev." in (pv0.get("sandbox_ddl") or "")
                and "PRIMARY KEY" in (pv0.get("sandbox_ddl") or ""))
            cur_spec = workflow.get_session(rid, console_dir=cdir)["spec"]
            ddl_edit = pv0["target_ddl"].replace("COMMENT '投放单元 ID'", "COMMENT '投放单元编号-HTTP改'")
            st, rj = _http(base, f"/api/console/sessions/{rid}/ddl-sync", method="POST",
                           body={"spec": cur_spec, "ddl": ddl_edit})
            chk("POST ddl-sync：手工改 DDL → 200，返回同步后的 spec（cn 更新 + changes）与预览，不落盘会话草案",
                st == 200 and rj.get("ok") is True
                and next(c for c in rj["spec"]["output_columns"] if c["name"] == "group_id")["cn"] == "投放单元编号-HTTP改"
                and any("投放单元编号-HTTP改" in x for x in (rj.get("changes") or []))
                and "COMMENT '投放单元编号-HTTP改'" in ((rj.get("preview") or {}).get("target_ddl") or "")
                and workflow.get_session(rid, console_dir=cdir)["spec"] == cur_spec
                and workflow.get_session(rid, console_dir=cdir)["stage"] == "spec_draft")
            st, rj = _http(base, f"/api/console/sessions/{rid}/ddl-sync", method="POST",
                           body={"spec": cur_spec, "ddl": "not a ddl"})
            chk("POST ddl-sync 非法 DDL → 400 code=bad_request",
                st == 400 and rj["ok"] is False and rj.get("code") == "bad_request"
                and "解析失败" in (rj.get("error") or ""))
            st, rj = _http(base, f"/api/console/sessions/{rid}/redraft-spec", method="POST",
                           body={"instruction": "瞎改一通"})
            chk("POST redraft-spec 无法识别的说明 → 400 code=bad_request",
                st == 400 and rj["ok"] is False and rj.get("code") == "bad_request")
            st, rj = _http(base, f"/api/console/sessions/{rid}/redraft-spec", method="POST",
                           body={"instruction": "输出列加上 ltv_total", "by": "HTTP测试员"})
            chk("POST redraft-spec 合法说明 → 200，草案输出列新增 ltv_total 且仍未冻结",
                st == 200 and rj["ok"] is True
                and any(c["name"] == "ltv_total" for c in rj["session"]["spec"]["output_columns"])
                and rj["session"]["approval"] is None and rj["session"]["stage"] == "spec_draft")
            st, rj = _http(base, f"/api/console/sessions/{rid}/ddl-preview", method="POST", body={})
            pv1 = (rj or {}).get("preview") or {}
            chk("POST ddl-preview（重起草后草案）→ 预览 ok=False 并指出 ltv_total 不在源表（确认前先暴露）",
                st == 200 and rj.get("ok") is True and pv1.get("ok") is False
                and "ltv_total" in (pv1.get("error") or ""))
            st, rj = _http(base, "/api/console/sessions/nope9999/router", method="POST", body={})
            chk("POST 未知会话 → 404 code=not_found",
                st == 404 and rj["ok"] is False and rj.get("code") == "not_found")
            st, rj = _http(base, f"/api/console/sessions/{sid2}/bogus", method="POST", body={})
            chk("POST 未知动作 → 404", st == 404 and rj["ok"] is False)
            st, rj = _http(base, "/api/console/sessions/nope9999")
            chk("GET 未知会话详情 → 404", st == 404 and rj["ok"] is False)

            st, rj = _http(base, "/api/console/sessions", method="POST",
                           body={"text": entries["A1"]["raw"], "role": "data_engineer"})
            hid = rj["session"]["id"]
            steps = [("router", {}), ("analyst", {}),
                     ("redraft-spec", {"instruction": "重新起草", "by": "HTTP测试员"}),
                     ("approve-spec", {}), ("developer", {}), ("confirm-developer", {}),
                     ("tester", {}), ("confirm-tester", {}),
                     ("reviewer", {}), ("confirm-reviewer", {})]
            last = None
            for act, body in steps:
                st, rj = _http(base, f"/api/console/sessions/{hid}/{act}", method="POST", body=body)
                last = (st, rj)
                if not (st == 200 and rj["ok"]):
                    break
            chk("HTTP 逐环推进 A1：router→analyst→redraft-spec→approve-spec→developer→confirm-developer→tester→confirm-tester→reviewer→confirm-reviewer 全 200（未传确认人默认数据研发工程师）",
                last is not None and last[0] == 200 and last[1]["session"]["stage"] == "await_final_approval"
                and last[1]["session"]["artifacts"]["verdict"]["verdict"] == "pass"
                and last[1]["session"]["approval"]["confirmed_by"] == "数据研发工程师",
                str(last)[:180])
            st, rj = _http(base, f"/api/console/sessions/{hid}/final-approve", method="POST",
                           body={"by": "HTTP测试员"})
            chk("POST final-approve → done，终审人写入 final",
                st == 200 and rj["session"]["stage"] == "done"
                and rj["session"]["final"]["approved_by"] == "HTTP测试员")
            st, rj = _http(base, f"/api/console/sessions/{hid}")
            sess = rj.get("session") or {}
            chk("GET 会话详情：带 artifacts（DDL / 报告 / 裁决）与 files，日志含 HTTP 重起草记录",
                st == 200 and rj["ok"] is True and bool(sess["artifacts"]["ddl_sql"])
                and sess["artifacts"]["tester_report"]["verdict"] == "pass"
                and any(e.get("action") == "redraft_spec" and e.get("by") == "HTTP测试员"
                        for e in sess["steps"])
                and sess["files"]["session_json"].endswith("session.json"))
            st, rj = _http(base, "/api/console/sessions")
            chk("GET 会话列表：包含已完成 HTTP 会话",
                st == 200 and rj["ok"] is True
                and any(r["id"] == hid and r["stage"] == "done" for r in rj["sessions"]))
            st, rj = _http(base, f"/api/console/sessions/{sid2}/archive", method="POST",
                           body={"archived": True})
            st2, rl = _http(base, "/api/console/sessions")
            st3, rl2 = _http(base, "/api/console/sessions?include_archived=1")
            chk("POST archive / GET 列表过滤：归档后默认列表隐藏，include_archived=1 仍可见",
                st == 200 and rj["session"]["archived"] is True
                and all(r["id"] != sid2 for r in rl["sessions"])
                and any(r["id"] == sid2 and r["archived"] is True for r in rl2["sessions"]))
            st, rj = _http(base, f"/api/console/sessions/{sid2}/archive", method="POST",
                           body={"archived": False})
            chk("POST archive archived=False → 取消归档", st == 200 and rj["session"]["archived"] is False)
            st, rj = _http(base, f"/api/console/sessions/{sid2}/delete", method="POST", body={})
            st2, rj2 = _http(base, f"/api/console/sessions/{sid2}")
            st3, rj3 = _http(base, f"/api/console/sessions/{sid2}/delete", method="POST", body={})
            chk("POST delete → 删除会话目录，GET 详情 404，重复删除 404",
                st == 200 and rj.get("ok") is True and rj.get("deleted") == sid2
                and st2 == 404 and st3 == 404 and rj3["ok"] is False)

            # ---------- 8b. HTTP：③ 产物人工修改 + 返回上一步 ----------
            st, rj = _http(base, "/api/console/sessions", method="POST",
                           body={"text": entries["A1"]["raw"], "role": "data_engineer"})
            eid = rj["session"]["id"]
            for act, body in [("router", {}), ("analyst", {}), ("approve-spec", {}), ("developer", {})]:
                st, rj = _http(base, f"/api/console/sessions/{eid}/{act}", method="POST", body=body)
            ed = cdir / eid
            orig_load = (ed / "attempts" / "a0" / "load.sql").read_text(encoding="utf-8")
            bad_load = orig_load.replace("adadm.mid_buy_convert_1d", "adadm.mid_not_exist_1d")
            st, rj = _http(base, f"/api/console/sessions/{eid}/confirm-developer", method="POST",
                           body={"load_sql": bad_load, "by": "HTTP测试员"})
            st_after = workflow.get_session(eid, console_dir=cdir)
            chk("HTTP confirm-developer 非法修改 → 400，提示静态校验失败，阶段与产物不变",
                st == 400 and rj["ok"] is False and "静态校验" in (rj.get("error") or "")
                and st_after["stage"] == "await_developer_confirm"
                and (ed / "attempts" / "a0" / "load.sql").read_text(encoding="utf-8") == orig_load)
            good_load = orig_load.rstrip("\n") + "\n-- 人工核对：口径无误\n"
            st, rj = _http(base, f"/api/console/sessions/{eid}/confirm-developer", method="POST",
                           body={"load_sql": good_load, "by": "HTTP测试员"})
            att0 = next(a for a in (rj.get("session") or {}).get("attempts", []) if a.get("attempt") == 0)
            chk("HTTP confirm-developer 合法修改 → 200 await_tester，产物文件更新且 attempts[0].edited=True",
                st == 200 and rj["session"]["stage"] == "await_tester"
                and att0.get("edited") is True and att0.get("edited_by") == "HTTP测试员"
                and att0.get("confirmed_by") == "HTTP测试员"
                and "-- 人工核对：口径无误" in (ed / "attempts" / "a0" / "load.sql").read_text(encoding="utf-8")
                and any(e["action"] == "confirm_developer" and e.get("edited") is True
                        for e in rj["session"]["steps"]))
            st, rj = _http(base, f"/api/console/sessions/{eid}/back", method="POST", body={"by": "HTTP测试员"})
            chk("HTTP back：await_tester → await_developer_confirm，保留 ddl/load 产物",
                st == 200 and rj["session"]["stage"] == "await_developer_confirm"
                and (ed / "attempts" / "a0" / "load.sql").exists()
                and any(e["action"] == "step_back" and e.get("by") == "HTTP测试员"
                        for e in rj["session"]["steps"]))
            st, rj = _http(base, f"/api/console/sessions/{eid}/back", method="POST", body={})
            chk("HTTP back：await_developer_confirm → await_developer，清掉 ddl/load 等产物",
                st == 200 and rj["session"]["stage"] == "await_developer"
                and not (ed / "attempts" / "a0" / "load.sql").exists()
                and not (ed / "attempts" / "a0" / "ddl.sql").exists())
            st, rj = _http(base, f"/api/console/sessions/{eid}/back", method="POST", body={})
            chk("HTTP back：await_developer → spec_draft，解冻 DDL（删 spec / manifest 条目 / tests.yaml / attempts）",
                st == 200 and rj["session"]["stage"] == "spec_draft"
                and rj["session"]["approval"] is None
                and not (ed / "specs" / "A1.json").exists()
                and not (ed / "tests" / "A1" / "tests.yaml").exists()
                and not (ed / "attempts").exists()
                and rj["session"]["spec"] is not None)
            st, rj = _http(base, f"/api/console/sessions/{eid}/back", method="POST", body={})
            chk("HTTP back：spec_draft → routed_develop，清 DDL 草案与 draft_source",
                st == 200 and rj["session"]["stage"] == "routed_develop"
                and rj["session"]["spec"] is None and rj["session"]["draft_source"] is None)
            st, rj = _http(base, f"/api/console/sessions/{eid}/back", method="POST", body={})
            chk("HTTP back：routed_develop → new，清路由结论与推荐",
                st == 200 and rj["session"]["stage"] == "new"
                and rj["session"]["router"] is None and rj["session"]["recommendation"] is None)
            st, rj = _http(base, f"/api/console/sessions/{eid}/back", method="POST", body={})
            st_done, _ = _http(base, f"/api/console/sessions/{hid}/back", method="POST", body={})
            chk("HTTP back：初始阶段 new 再返回 → 409 code=stage；已完成会话 hid 返回 → 409",
                st == 409 and rj["ok"] is False and rj.get("code") == "stage" and st_done == 409)
            st, rj = _http(base, f"/api/console/sessions/{eid}/confirm-developer", method="POST", body={})
            chk("HTTP confirm-developer 阶段不符（new）→ 409 code=stage",
                st == 409 and rj["ok"] is False and rj.get("code") == "stage")
        finally:
            srv.shutdown()
            srv.server_close()
            th.join(timeout=5)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print(f"\n{ok} / {total} 通过")
    return 0 if ok == total else 1


if __name__ == "__main__":
    raise SystemExit(main())
