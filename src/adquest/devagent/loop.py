#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""阶段 5 + 阶段 7：有限次修复循环（Analyst 只跑 1 次 → Developer ↔ Tester ↔ Reviewer，限 2 次打回转人工）。

核心纪律：
  1. **Analyst 只跑 1 次**：进入循环前过读前审批校验（``analyst.verify_approval``：manifest 里
     必须有 confirmed_by / confirmed_at）并读一次冻结 spec，之后每轮复用同一份 spec 对象；
     打回只回 Developer，**不重跑 Analyst**。trace 里 role=Analyst 永远只有 1 条事件。
  2. **只重跑失败节点**：打回后 Developer 重生成（拿上一轮 reasons）、Tester 复跑、
     Reviewer 再判；每轮产物落独立沙箱目录，不覆写历史。
  3. **限 2 次超限转人工**：初始 1 次 + 最多 ``max_repairs``（默认 2）次修复；
     仍不放行则停在 ``status=human_required``，最终 verdict.json 为 reject 并写明超限理由，
     绝不无限自修。
  4. **下一轮 Developer 只读最新理由**：每次打回把 reasons 写进 ``feedback.json``（只有本轮理由，
     不含整段历史）；下一轮 Developer 只收到这份 reasons 列表。state.json 记状态摘要（attempts 计数），
     整份 verdict 落 ``attempts/a<n>/verdict.json``。
  5. **阶段 7 运行时加固（harness.py）**：显式状态图；checkpoint.json 每节点落盘（原子写），
     中断后同 run_id 续跑跳过已完成节点（先校验产物 sha256）；上下文契约校验；
     trace 每事件补 model / tokens / latency_ms / cost_cny / ok / inputs；
     steps / tokens / cost_cny 预算硬上限，超限即停给原因码（status=budget_exhausted）。

产物布局（runs/<run_id>/）：
    verdict.json                最终结论
    state.json                  运行状态（status / attempts / repairs_used / analyst_calls / approval / graph / budget）
    checkpoint.json             阶段 7 节点级检查点（completed / artifacts sha256 / node / attempt）
    feedback.json               最近一次打回的理由（只含本轮 reasons，下一轮 Developer 读它）
    trace.jsonl                 逐事件 trace（含 Analyst 仅 1 条）
    attempts/a<n>/              verdict.json、tester_report.json、ddl.sql、load.sql
    sandboxes/dev_a<n>/         Developer 沙箱产物（files/ddl.sql、load.sql、work.duckdb）
    sandboxes/test_a<n>/        Tester 独立沙箱副本（不含 Developer 对话）

用法：
    python -m adquest.devagent.loop --task A1 --run-id stage7_A1
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import yaml

from . import developer, harness, reviewer, tester
from .sandbox import RUNS
from .spec import analyst

MAX_REPAIRS = 2
DEFAULT_SCAN_BUDGET = reviewer.DEFAULT_SCAN_BUDGET


class LoopError(Exception):
    """循环前置条件不满足（spec / tests 读不到、检查点校验失败等）。"""


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _write_json(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _usage_fields(usage: dict | None) -> dict:
    usage = usage or {}
    return {"tokens": int(usage.get("tokens") or 0),
            "cost_cny": float(usage.get("cost_cny") or 0.0)}


class _Trace:
    """逐事件 JSONL trace（续跑时接着已有事件写，seq 连续；公共字段自动补齐）。"""

    def __init__(self, path: Path, resume: bool = False):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.events: list[dict] = []
        if resume and self.path.exists():
            for line in self.path.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    self.events.append(json.loads(line))
        else:
            self.path.write_text("", encoding="utf-8")

    def add(self, role: str, action: str, status: str = "ok", **fields) -> dict:
        ev = {
            "seq": len(self.events) + 1,
            "ts": _now(),
            "role": role,
            "action": action,
            "status": status,
        }
        ev.update(harness.event_meta(role, status))
        ev.update(fields)
        self.events.append(ev)
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(ev, ensure_ascii=False) + "\n")
        return ev


def _default_developer(*, spec, attempt, run_id, runs_dir, feedback, task_id, specs_dir):
    return developer.run_frozen(task_id, specs_dir, run_id=run_id, runs_dir=runs_dir,
                                feedback=feedback)


def _default_tester(*, spec, tests, ddl_sql, load_sql, run_id, runs_dir, report_path):
    return tester.evaluate(spec, tests, ddl_sql, load_sql, run_id=run_id,
                           runs_dir=runs_dir, report_path=report_path)


def _default_reviewer(*, spec, ddl_sql, load_sql, tests, report, scan_budget, rubric):
    return reviewer.review(spec, ddl_sql, load_sql, tests, report,
                           scan_budget=scan_budget, rubric=rubric)


def run_loop(task_id: str, *, specs_dir: Path | str | None = None,
             tests_dir: Path | str | None = None,
             runs_dir: Path | str | None = None,
             run_id: str | None = None,
             max_repairs: int = MAX_REPAIRS,
             scan_budget: int | None = DEFAULT_SCAN_BUDGET,
             rubric: dict | None = None,
             analyst_fn=None, developer_fn=None, tester_fn=None, reviewer_fn=None,
             base_db: Path | str | None = None,
             resume: bool = True,
             max_steps: int = harness.DEFAULT_MAX_STEPS,
             max_tokens: int = harness.DEFAULT_MAX_TOKENS,
             max_cost_cny: float = harness.DEFAULT_MAX_COST_CNY) -> dict:
    """跑一条任务的受限评审修复循环。返回最终结论摘要（同时落盘 verdict/state/checkpoint/trace）。"""
    if max_repairs < 0:
        raise LoopError(f"max_repairs 必须 ≥ 0：{max_repairs}")
    try:
        budget_obj = harness.Budget(max_steps=max_steps, max_tokens=max_tokens,
                                    max_cost_cny=max_cost_cny)
    except harness.HarnessError as exc:
        raise LoopError(str(exc)) from exc

    specs_root = Path(specs_dir) if specs_dir else analyst.DEFAULT_OUT
    tests_root = Path(tests_dir) if tests_dir else tester.DEFAULT_TESTS
    runs_root = Path(runs_dir) if runs_dir else RUNS
    loop_id = run_id or f"stage5_{task_id}"
    loop_dir = runs_root / loop_id
    cp = harness.Checkpoint(loop_dir, loop_id, task_id)

    # ---------- 续跑判定：只有 status=running 的检查点可续；其余情况清场重跑 ----------
    resuming = False
    if resume and cp.path.exists():
        try:
            cp_data = cp.load()
        except harness.CheckpointError as exc:
            raise LoopError(f"检查点校验失败：{exc}") from exc
        if cp_data.get("status") == "running":
            resuming = True
    if not resuming:
        if loop_dir.exists():
            for sub in ("attempts", "sandboxes"):
                d = loop_dir / sub
                if d.is_dir():
                    shutil.rmtree(d)
            for fn in ("verdict.json", "state.json", "feedback.json", "trace.jsonl",
                       "checkpoint.json"):
                p = loop_dir / fn
                if p.exists():
                    p.unlink()
    loop_dir.mkdir(parents=True, exist_ok=True)
    sandbox_runs = loop_dir / "sandboxes"
    sandbox_runs.mkdir(parents=True, exist_ok=True)
    attempts_dir = loop_dir / "attempts"
    attempts_dir.mkdir(parents=True, exist_ok=True)

    trace = _Trace(loop_dir / "trace.jsonl", resume=resuming)
    state_path = loop_dir / "state.json"
    feedback_path = loop_dir / "feedback.json"
    final_verdict_path = loop_dir / "verdict.json"

    if resuming:
        try:
            cp.verify()
        except harness.CheckpointError as exc:
            raise LoopError(f"检查点校验失败：{exc}") from exc
        budget_obj.load_used(cp.data.get("budget") or {})

    # ---------- 测试 YAML 读一次（Tester 的输入，不重跑 Analyst） ----------
    tests_path = tests_root / task_id / "tests.yaml"
    if not tests_path.exists():
        try:
            tester.generate_all(tests_root, specs_root)
        except Exception as e:  # noqa: BLE001
            raise LoopError(f"tests.yaml 生成失败：{e}") from e
        if not tests_path.exists():
            raise LoopError(f"找不到 tests.yaml：{tests_path}")
    tests_text = tests_path.read_text(encoding="utf-8")
    tests = yaml.safe_load(tests_text)
    tests_sha = _sha(tests_text)

    # ---------- Analyst：读前审批校验 + 全程只跑这 1 次 ----------
    approval: dict
    spec: dict
    spec_sha: str
    analyst_skipped = False
    if resuming and cp.has("analyst") and "analyst.spec" in cp.data.get("artifacts", {}):
        # 续跑：Analyst 不重跑（不调用 analyst_fn、不再写 Analyst 事件），只按检查点读冻结规格
        if cp.data.get("tests_sha256") not in (None, tests_sha):
            raise LoopError("检查点校验失败：tests.yaml 与检查点不一致，不可续跑")
        try:
            spec = analyst.load_frozen(task_id, str(specs_root))
        except Exception as exc:  # noqa: BLE001
            raise LoopError(f"续跑读取冻结规格失败：{exc}") from exc
        spec_sha = _sha(json.dumps(spec, ensure_ascii=False, sort_keys=True))
        if spec_sha != cp.data.get("spec_sha256"):
            raise LoopError("检查点校验失败：冻结规格与检查点 spec_sha256 不一致")
        approval = cp.data.get("approval") or {}
        analyst_skipped = True
        trace.add("Harness", "resume", "ok", attempt=cp.data.get("attempt"),
                  node=cp.data.get("node"),
                  completed=list(cp.data.get("completed") or []))
    else:
        budget_obj.before_step("analyst")
        try:
            approval = analyst.verify_approval(task_id, str(specs_root))
        except Exception as exc:  # noqa: BLE001
            trace.add("Analyst", "approval_check", "error", attempt=None,
                      error=f"{type(exc).__name__}: {exc}")
            raise LoopError(f"读前审批校验失败：{exc}") from exc
        analyst_fn = analyst_fn or analyst.load_frozen
        try:
            spec = analyst_fn(task_id, str(specs_root))
        except Exception as exc:  # noqa: BLE001
            trace.add("Analyst", "load_frozen", "error", attempt=None,
                      error=f"{type(exc).__name__}: {exc}")
            raise LoopError(f"Analyst 冻结规格读取失败：{exc}") from exc
        spec_sha = _sha(json.dumps(spec, ensure_ascii=False, sort_keys=True))
        analyst_inputs = harness.check_context("Analyst", ["frozen_spec", "task_entry"])["inputs"]
        trace.add("Analyst", "load_frozen", "ok", attempt=None, call_index=1,
                  spec_sha256=spec_sha, inputs=analyst_inputs,
                  approval_ok=True, confirmed_by=approval["confirmed_by"],
                  confirmed_at=approval["confirmed_at"])

    # 状态初始化 / 续跑恢复
    if resuming and state_path.exists():
        try:
            state = json.loads(state_path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            raise LoopError(f"state.json 损坏：{exc}") from exc
        state["resumed"] = True
    elif resuming:
        state = {
            "task_id": task_id, "run_id": loop_id, "status": "running",
            "analyst_calls": 1, "spec_sha256": spec_sha, "tests_sha256": tests_sha,
            "max_repairs": max_repairs, "repairs_used": 0, "attempts_used": 0,
            "attempts": [], "last_feedback_file": None, "human_escalation": False,
            "final_verdict": None, "trace_path": str(loop_dir / "trace.jsonl"),
            "verdict_path": str(final_verdict_path), "resumed": True,
        }
    else:
        state = {
            "task_id": task_id,
            "run_id": loop_id,
            "status": "running",
            "analyst_calls": 1,
            "spec_sha256": spec_sha,
            "tests_sha256": tests_sha,
            "max_repairs": max_repairs,
            "repairs_used": 0,
            "attempts_used": 0,
            "attempts": [],
            "last_feedback_file": None,
            "human_escalation": False,
            "final_verdict": None,
            "trace_path": str(loop_dir / "trace.jsonl"),
            "verdict_path": str(final_verdict_path),
            "approval": approval,
            "resumed": False,
        }
    state.update({
        "approval": approval,
        "checkpoint_path": str(cp.path),
        "graph": harness.graph_dict(),
        "context_contract": harness.CONTEXT_CONTRACT,
        "budget": budget_obj.to_dict(),
    })
    state.setdefault("attempts", [])

    if not resuming:
        cp.create(spec_sha256=spec_sha, tests_sha256=tests_sha, approval=approval,
                  budget=budget_obj.to_dict())
    if not analyst_skipped:
        cp.mark("analyst",
                artifacts={"analyst.spec": specs_root / f"{task_id}.json"},
                node="analyst", attempt=0, budget=budget_obj.to_dict())
    _write_json(state_path, state)

    final: dict | None = None
    feedback: list[dict] | None = None
    feedback_sha: str | None = None
    attempts_total = 0

    def _budget_stop(viol: dict, attempt: int, attempts_used: int) -> dict:
        budget_dict = budget_obj.to_dict()
        verdict = {
            "task_id": task_id,
            "reviewer": "adquest.devagent.harness",
            "verdict": "reject",
            "reasons": [{
                "rule": "harness", "code": viol["code"],
                "message": viol["message"], "evidence": viol["evidence"],
            }],
            "rules": [],
            "summary": {"rules_total": 0, "rules_passed": 0, "violations": 1,
                        "rubric_enabled": False},
            "attempt": attempt,
            "attempts_used": attempts_used,
            "repairs_used": attempt,
            "analyst_calls": 1,
            "status": "budget_exhausted",
            "budget": budget_dict,
            "stopped_reason": viol["code"],
        }
        _write_json(final_verdict_path, verdict)
        state["status"] = "budget_exhausted"
        state["final_verdict"] = "reject"
        state["budget"] = budget_dict
        state["stopped_reason"] = viol["code"]
        state["attempts_used"] = attempts_used
        _write_json(state_path, state)
        cp.mark(status="budget_exhausted", node=viol["evidence"]["node"], attempt=attempt,
                budget=budget_dict)
        trace.add("Harness", "budget_stop", "budget_exhausted", attempt=attempt,
                  code=viol["code"], message=viol["message"], budget=budget_dict)
        return verdict

    for attempt in range(max_repairs + 1):
        attempts_total = attempt + 1
        attempt_dir = attempts_dir / f"a{attempt}"
        attempt_dir.mkdir(parents=True, exist_ok=True)
        report_path = attempt_dir / "tester_report.json"

        # 修复轮：Developer 只读上一轮写进 feedback.json 的 reasons（不读历史）
        if attempt > 0 and feedback_path.exists():
            fb_text = feedback_path.read_text(encoding="utf-8")
            feedback = json.loads(fb_text).get("reasons") or []
            feedback_sha = _sha(fb_text)
        else:
            feedback = None
            feedback_sha = None

        dev_key = f"developer@{attempt}"
        tester_key = f"tester@{attempt}"
        reviewer_key = f"reviewer@{attempt}"
        stop: dict | None = None
        dev_error: str | None = None
        tester_error: str | None = None
        ddl_sql = load_sql = None
        report: dict | None = None
        review_verdict: dict | None = None

        # ---------- Developer ----------
        if cp.has(dev_key) and f"a{attempt}.ddl" in cp.data["artifacts"]:
            try:
                ddl_sql = cp.artifact_path(f"a{attempt}.ddl").read_text(encoding="utf-8")
                load_sql = cp.artifact_path(f"a{attempt}.load").read_text(encoding="utf-8")
            except OSError as exc:
                raise LoopError(f"检查点产物读取失败：{exc}") from exc
        else:
            stop = budget_obj.before_step("developer")
            if stop is None:
                dev_inputs = harness.check_context("Developer", ["spec", "feedback"])["inputs"]
                dev_run_id = f"dev_a{attempt}"
                dev_ctx = {
                    "spec": spec, "attempt": attempt, "run_id": dev_run_id,
                    "runs_dir": sandbox_runs, "feedback": feedback,
                    "task_id": task_id, "specs_dir": specs_root,
                }
                harness.assert_no_forbidden(dev_ctx)
                dev_usage = None
                t0 = time.perf_counter()
                try:
                    if developer_fn is None:
                        dev_res = _default_developer(**dev_ctx)
                    else:
                        dev_res = developer_fn(**dev_ctx)
                    ddl_sql = dev_res.get("ddl_sql")
                    load_sql = dev_res.get("load_sql")
                    dev_usage = dev_res.get("usage")
                    if not isinstance(ddl_sql, str) or not isinstance(load_sql, str):
                        raise LoopError("Developer 返回缺少 ddl_sql / load_sql")
                except Exception as e:  # noqa: BLE001
                    dev_error = f"{type(e).__name__}: {e}"
                latency_ms = int((time.perf_counter() - t0) * 1000)
                if dev_error is not None:
                    trace.add("Developer", "generate", "error", attempt=attempt,
                              error=dev_error, feedback_read=feedback is not None,
                              feedback_sha256=feedback_sha, inputs=dev_inputs,
                              latency_ms=latency_ms)
                else:
                    trace.add("Developer", "generate", "ok", attempt=attempt,
                              feedback_read=feedback is not None,
                              feedback_sha256=feedback_sha,
                              ddl_sha256=_sha(ddl_sql), load_sha256=_sha(load_sql),
                              inputs=dev_inputs, latency_ms=latency_ms,
                              **_usage_fields(dev_usage))
                    if dev_usage is not None:
                        stop = budget_obj.charge("developer", dev_usage)
            if stop is not None:
                final = _budget_stop(stop, attempt, attempts_total)
                break

        if dev_error is not None:
            verdict = {
                "task_id": task_id,
                "reviewer": "adquest.devagent.loop",
                "verdict": "reject",
                "reasons": [{
                    "rule": "developer", "code": "DEVELOPER_ERROR",
                    "message": dev_error, "evidence": {},
                }],
                "rules": [],
                "summary": {"rules_total": 0, "rules_passed": 0,
                            "violations": 1, "rubric_enabled": False},
                "attempt": attempt,
            }
            _write_json(attempt_dir / "verdict.json", verdict)
            review_verdict = verdict
        else:
            # 落 Developer 产物（检查点/续跑以这里为准）
            if not cp.has(dev_key) or f"a{attempt}.ddl" not in cp.data["artifacts"]:
                _write_text(attempt_dir / "ddl.sql", ddl_sql)
                _write_text(attempt_dir / "load.sql", load_sql)
                cp.mark(dev_key,
                        artifacts={f"a{attempt}.ddl": attempt_dir / "ddl.sql",
                                   f"a{attempt}.load": attempt_dir / "load.sql"},
                        node="developer", attempt=attempt, budget=budget_obj.to_dict())

            # ---------- Tester（复跑） ----------
            if cp.has(tester_key) and f"a{attempt}.report" in cp.data["artifacts"]:
                try:
                    report = json.loads(cp.artifact_path(f"a{attempt}.report")
                                        .read_text(encoding="utf-8"))
                except Exception as exc:  # noqa: BLE001
                    raise LoopError(f"检查点报告读取失败：{exc}") from exc
            else:
                stop = budget_obj.before_step("tester")
                if stop is None:
                    test_inputs = harness.check_context(
                        "Tester", ["spec", "tests", "ddl_sql", "load_sql"])["inputs"]
                    test_ctx = {
                        "spec": spec, "tests": tests, "ddl_sql": ddl_sql,
                        "load_sql": load_sql, "run_id": f"test_a{attempt}",
                        "runs_dir": sandbox_runs, "report_path": report_path,
                    }
                    harness.assert_no_forbidden(test_ctx)
                    t0 = time.perf_counter()
                    try:
                        if tester_fn is None:
                            report = _default_tester(**test_ctx)
                        else:
                            report = tester_fn(**test_ctx)
                        if not isinstance(report, dict):
                            raise LoopError("Tester 未返回 report 字典")
                    except Exception as e:  # noqa: BLE001
                        tester_error = f"{type(e).__name__}: {e}"
                        report = {
                            "task_id": task_id,
                            "run_id": f"test_a{attempt}",
                            "runner": "adquest.devagent.loop",
                            "verdict": "fail",
                            "summary": {"total": 0, "passed": 0, "failed": 1},
                            "exec_error": tester_error,
                            "sql_sha256": {"ddl": _sha(ddl_sql), "load": _sha(load_sql)},
                            "fixed_criteria": [],
                            "cases": [],
                        }
                    latency_ms = int((time.perf_counter() - t0) * 1000)
                    _write_json(report_path, report)
                    failed_cases = [c.get("id") for c in (report.get("cases") or [])
                                    if not c.get("passed")]
                    tester_usage = report.get("usage") if isinstance(report, dict) else None
                    trace.add("Tester", "evaluate",
                              "pass" if report.get("verdict") == "pass" and not tester_error
                              else "fail",
                              attempt=attempt,
                              report_verdict=report.get("verdict"),
                              failed=len(failed_cases),
                              failed_cases=failed_cases[:10],
                              report_sha256=_sha(json.dumps(report, ensure_ascii=False,
                                                            sort_keys=True)),
                              error=tester_error, inputs=test_inputs,
                              latency_ms=latency_ms, **_usage_fields(tester_usage))
                    if tester_usage is not None:
                        stop = budget_obj.charge("tester", tester_usage)
                    if stop is None:
                        cp.mark(tester_key,
                                artifacts={f"a{attempt}.report": report_path},
                                node="tester", attempt=attempt,
                                budget=budget_obj.to_dict())
                if stop is not None:
                    final = _budget_stop(stop, attempt, attempts_total)
                    break

            # ---------- Reviewer ----------
            if cp.has(reviewer_key) and f"a{attempt}.verdict" in cp.data["artifacts"]:
                try:
                    review_verdict = json.loads(cp.artifact_path(f"a{attempt}.verdict")
                                                .read_text(encoding="utf-8"))
                except Exception as exc:  # noqa: BLE001
                    raise LoopError(f"检查点裁决读取失败：{exc}") from exc
            else:
                stop = budget_obj.before_step("reviewer")
                if stop is None:
                    review_inputs = harness.check_context(
                        "Reviewer", ["spec", "ddl_sql", "load_sql", "tests", "report"])["inputs"]
                    rev_ctx = {
                        "spec": spec, "ddl_sql": ddl_sql, "load_sql": load_sql,
                        "tests": tests, "report": report, "scan_budget": scan_budget,
                        "rubric": rubric,
                    }
                    harness.assert_no_forbidden(rev_ctx)
                    t0 = time.perf_counter()
                    try:
                        if reviewer_fn is None:
                            verdict = _default_reviewer(**rev_ctx)
                        else:
                            verdict = reviewer_fn(**rev_ctx)
                        if not isinstance(verdict, dict) or verdict.get("verdict") not in ("pass", "reject"):
                            raise LoopError("Reviewer 返回缺少 verdict=pass/reject")
                    except Exception as e:  # noqa: BLE001
                        err = f"{type(e).__name__}: {e}"
                        verdict = {
                            "task_id": task_id,
                            "reviewer": "adquest.devagent.loop",
                            "verdict": "reject",
                            "reasons": [{
                                "rule": "reviewer", "code": "REVIEWER_ERROR",
                                "message": err, "evidence": {},
                            }],
                            "rules": [],
                            "summary": {"rules_total": 0, "rules_passed": 0,
                                        "violations": 1, "rubric_enabled": False},
                            "attempt": attempt,
                        }
                    latency_ms = int((time.perf_counter() - t0) * 1000)
                    verdict = dict(verdict)
                    verdict["attempt"] = attempt
                    _write_json(attempt_dir / "verdict.json", verdict)
                    review_verdict = verdict
                    failed_rules = [r.get("rule") for r in (review_verdict.get("rules") or [])
                                    if not r.get("passed")]
                    trace.add("Reviewer", "review", "ok", attempt=attempt,
                              verdict=review_verdict.get("verdict"),
                              rules_failed=failed_rules,
                              reasons_count=len(review_verdict.get("reasons") or []),
                              reason_codes=[r.get("code") for r in
                                            (review_verdict.get("reasons") or [])][:10],
                              verdict_sha256=harness.sha_file(attempt_dir / "verdict.json"),
                              inputs=review_inputs, latency_ms=latency_ms)
                    cp.mark(reviewer_key,
                            artifacts={f"a{attempt}.verdict": attempt_dir / "verdict.json"},
                            node="reviewer", attempt=attempt,
                            budget=budget_obj.to_dict())
                if stop is not None:
                    final = _budget_stop(stop, attempt, attempts_total)
                    break

        # ---------- 结论分支 ----------
        assert review_verdict is not None
        state["attempts_used"] = attempts_total
        state["repairs_used"] = attempt
        state["budget"] = budget_obj.to_dict()
        att_rec = {
            "attempt": attempt,
            "developer": "error" if dev_error else "ok",
            "reviewer_verdict": review_verdict.get("verdict"),
            "rules_failed": [r.get("rule") for r in (review_verdict.get("rules") or [])
                             if not r.get("passed")],
            "reasons_count": len(review_verdict.get("reasons") or []),
            "verdict_path": str(attempt_dir / "verdict.json"),
        }
        existing_idx = next((i for i, a in enumerate(state["attempts"])
                             if a.get("attempt") == attempt), None)
        if existing_idx is None:
            state["attempts"].append(att_rec)
        else:
            state["attempts"][existing_idx] = att_rec

        if review_verdict.get("verdict") == "pass":
            final = dict(review_verdict)
            final.update({
                "run_id": loop_id,
                "status": "passed",
                "escalated_to_human": False,
                "attempts_used": attempts_total,
                "repairs_used": attempt,
                "analyst_calls": 1,
                "approval": approval,
                "budget": budget_obj.to_dict(),
                "trace_path": str(loop_dir / "trace.jsonl"),
                "state_path": str(state_path),
                "checkpoint_path": str(cp.path),
            })
            _write_json(final_verdict_path, final)
            state["status"] = "passed"
            state["final_verdict"] = "pass"
            _write_json(state_path, state)
            cp.mark(status="passed", node="passed", attempt=attempt,
                    budget=budget_obj.to_dict())
            break

        # reject：写回最新理由（只含本轮 reasons，不含历史）
        reasons = list(review_verdict.get("reasons") or [])
        will_retry = attempt < max_repairs
        _write_json(feedback_path, {
            "task_id": task_id,
            "run_id": loop_id,
            "attempt": attempt,
            "next_attempt": attempt + 1 if will_retry else None,
            "will_retry": will_retry,
            "reasons": reasons,
        })
        state["last_feedback_file"] = str(feedback_path)
        feedback = reasons  # 下一轮 Developer 只拿这份 reasons（attempt 回环开头会从文件再读一次）

        if not will_retry:
            final = dict(review_verdict)
            escalation_reason = (
                f"连续打回：已用完 {max_repairs} 次修复机会（共 {attempts_total} 次尝试）"
                f"仍未放行，转人工裁决（不许无限自修）"
            )
            final["reasons"] = reasons + [{
                "rule": "harness",
                "code": "REPAIR_LIMIT_EXCEEDED",
                "message": escalation_reason,
                "evidence": {"max_repairs": max_repairs, "attempts_used": attempts_total},
            }]
            final.update({
                "run_id": loop_id,
                "status": "human_required",
                "escalated_to_human": True,
                "escalation": {
                    "reason": escalation_reason,
                    "max_repairs": max_repairs,
                    "repairs_used": attempt,
                    "attempts_used": attempts_total,
                },
                "attempts_used": attempts_total,
                "repairs_used": attempt,
                "analyst_calls": 1,
                "approval": approval,
                "budget": budget_obj.to_dict(),
                "trace_path": str(loop_dir / "trace.jsonl"),
                "state_path": str(state_path),
                "checkpoint_path": str(cp.path),
            })
            _write_json(final_verdict_path, final)
            state["status"] = "human_required"
            state["final_verdict"] = "reject"
            state["human_escalation"] = True
            state["escalation"] = final["escalation"]
            _write_json(state_path, state)
            trace.add("Human", "escalate", "human_required", attempt=attempt,
                      attempts_used=attempts_total, repairs_used=attempt,
                      max_repairs=max_repairs, reason=escalation_reason)
            cp.mark(status="human_required", node="human_required", attempt=attempt,
                    budget=budget_obj.to_dict())
            break

        state["status"] = "retrying"
        _write_json(state_path, state)
        trace.add("Harness", "retry", "ok", attempt=attempt, next_attempt=attempt + 1,
                  reasons_count=len(reasons),
                  reason_codes=[r.get("code") for r in reasons][:10])
        cp.mark(node="developer", attempt=attempt + 1, budget=budget_obj.to_dict())

    if final is None:  # pragma: no cover  循环必然在 pass / 超限 / 预算分支收敛
        raise LoopError("循环未产出结论")

    return {
        "task_id": task_id,
        "run_id": loop_id,
        "run_dir": str(loop_dir),
        "status": final.get("status"),
        "verdict": final.get("verdict"),
        "escalated_to_human": bool(final.get("escalated_to_human")),
        "attempts_used": final.get("attempts_used"),
        "repairs_used": final.get("repairs_used"),
        "analyst_calls": final.get("analyst_calls", 1),
        "verdict_path": str(final_verdict_path),
        "state_path": str(state_path),
        "trace_path": str(loop_dir / "trace.jsonl"),
        "checkpoint_path": str(cp.path),
        "feedback_path": str(feedback_path) if feedback_path.exists() else None,
        "resumed": resuming,
        "budget": budget_obj.to_dict(),
        "stopped_reason": state.get("stopped_reason"),
        "reasons": final.get("reasons") or [],
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="阶段5/7 有限次修复循环 + harness 加固")
    ap.add_argument("--task", required=True, help="任务 ID（如 A1）")
    ap.add_argument("--specs-dir", default=str(analyst.DEFAULT_OUT))
    ap.add_argument("--tests-dir", default=str(tester.DEFAULT_TESTS))
    ap.add_argument("--runs-dir", default=None)
    ap.add_argument("--run-id", default=None)
    ap.add_argument("--max-repairs", type=int, default=MAX_REPAIRS)
    ap.add_argument("--scan-budget", type=int, default=DEFAULT_SCAN_BUDGET)
    ap.add_argument("--max-steps", type=int, default=harness.DEFAULT_MAX_STEPS)
    ap.add_argument("--max-tokens", type=int, default=harness.DEFAULT_MAX_TOKENS)
    ap.add_argument("--max-cost-cny", type=float, default=harness.DEFAULT_MAX_COST_CNY)
    ap.add_argument("--no-resume", action="store_true", help="忽略检查点，清场重跑")
    args = ap.parse_args(argv)
    try:
        res = run_loop(args.task, specs_dir=args.specs_dir, tests_dir=args.tests_dir,
                       runs_dir=args.runs_dir, run_id=args.run_id,
                       max_repairs=args.max_repairs, scan_budget=args.scan_budget,
                       resume=not args.no_resume,
                       max_steps=args.max_steps, max_tokens=args.max_tokens,
                       max_cost_cny=args.max_cost_cny)
    except (LoopError, analyst.SpecError) as e:
        print(f"FAIL {e}")
        return 1
    print(json.dumps({
        "task_id": res["task_id"], "run_id": res["run_id"], "status": res["status"],
        "verdict": res["verdict"], "attempts_used": res["attempts_used"],
        "repairs_used": res["repairs_used"], "analyst_calls": res["analyst_calls"],
        "escalated_to_human": res["escalated_to_human"],
        "resumed": res["resumed"],
        "budget": res["budget"],
        "stopped_reason": res["stopped_reason"],
        "verdict_path": res["verdict_path"], "trace_path": res["trace_path"],
        "checkpoint_path": res["checkpoint_path"],
        "reasons": [f"{r.get('rule')}:{r.get('code')}" for r in res["reasons"][:8]],
    }, ensure_ascii=False, indent=2))
    return 0 if res["status"] == "passed" else 2


if __name__ == "__main__":
    raise SystemExit(main())
