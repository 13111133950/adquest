#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""阶段 5：有限次修复循环（Analyst 只跑 1 次 → Developer ↔ Tester ↔ Reviewer，限 2 次打回转人工）。

核心纪律：
  1. **Analyst 只跑 1 次**：进入循环前从冻结目录读一次 spec（``analyst.load_frozen``），
     之后每轮复用同一份 spec 对象；打回只回 Developer，**不重跑 Analyst**。
     trace 里 role=Analyst 永远只有 1 条事件（state.analyst_calls=1）。
  2. **只重跑失败节点**：打回后 Developer 重生成（拿上一轮 reasons）、Tester 复跑、
     Reviewer 再判；每轮产物落独立沙箱目录，不覆写历史。
  3. **限 2 次超限转人工**：初始 1 次 + 最多 ``max_repairs``（默认 2）次修复；
     仍不放行则停在 ``status=human_required``，最终 verdict.json 为 reject 并写明超限理由，
     绝不无限自修。
  4. **下一轮 Developer 只读最新理由**：每次打回把 reasons 写进 ``feedback.json``（只有本轮理由，
     不含整段历史）；下一轮 Developer 只收到这份 reasons 列表。state.json 记状态摘要（attempts 计数），
     整份 verdict 落 ``attempts/a<n>/verdict.json``。
  5. **结论写 verdict.json**：run 根目录 ``verdict.json`` = 最终结论（pass / reject + 理由），
     每次尝试的 verdict 在 ``attempts/a<n>/verdict.json``；``state.json`` 状态文件、
     ``trace.jsonl`` 逐事件留痕（role / action / attempt / status / 文件 sha）。

产物布局（runs/<run_id>/）：
    verdict.json                最终结论
    state.json                  运行状态（status / attempts / repairs_used / analyst_calls / ...）
    feedback.json               最近一次打回的理由（只含本轮 reasons，下一轮 Developer 读它）
    trace.jsonl                 逐事件 trace（含 Analyst 仅 1 条）
    attempts/a<n>/              verdict.json、tester_report.json
    sandboxes/dev_a<n>/         Developer 沙箱产物（files/ddl.sql、load.sql、work.duckdb）
    sandboxes/test_a<n>/        Tester 独立沙箱副本（不含 Developer 对话）

用法：
    python -m adquest.devagent.loop --task A1 --run-id stage5_A1
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path

import yaml

from . import developer, reviewer, tester
from .sandbox import RUNS
from .spec import analyst

MAX_REPAIRS = 2
DEFAULT_SCAN_BUDGET = reviewer.DEFAULT_SCAN_BUDGET


class LoopError(Exception):
    """循环前置条件不满足（spec / tests 读不到等）。"""


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _write_json(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


class _Trace:
    """逐事件 JSONL trace。"""

    def __init__(self, path: Path):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text("", encoding="utf-8")
        self.events: list[dict] = []

    def add(self, role: str, action: str, status: str = "ok", **fields) -> dict:
        ev = {
            "seq": len(self.events) + 1,
            "ts": _now(),
            "role": role,
            "action": action,
            "status": status,
        }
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
             base_db: Path | str | None = None) -> dict:
    """跑一条任务的受限评审修复循环。返回最终结论摘要（同时落盘 verdict/state/trace）。"""
    if max_repairs < 0:
        raise LoopError(f"max_repairs 必须 ≥ 0：{max_repairs}")
    specs_root = Path(specs_dir) if specs_dir else analyst.DEFAULT_OUT
    tests_root = Path(tests_dir) if tests_dir else tester.DEFAULT_TESTS
    runs_root = Path(runs_dir) if runs_dir else RUNS
    loop_id = run_id or f"stage5_{task_id}"
    loop_dir = runs_root / loop_id

    # 幂等：清理本 run 的旧产物（不动别的 run）
    if loop_dir.exists():
        for sub in ("attempts", "sandboxes"):
            d = loop_dir / sub
            if d.is_dir():
                shutil.rmtree(d)
        for fn in ("verdict.json", "state.json", "feedback.json", "trace.jsonl"):
            p = loop_dir / fn
            if p.exists():
                p.unlink()
    loop_dir.mkdir(parents=True, exist_ok=True)
    sandbox_runs = loop_dir / "sandboxes"
    sandbox_runs.mkdir(parents=True, exist_ok=True)
    attempts_dir = loop_dir / "attempts"
    attempts_dir.mkdir(parents=True, exist_ok=True)

    trace = _Trace(loop_dir / "trace.jsonl")
    state_path = loop_dir / "state.json"
    feedback_path = loop_dir / "feedback.json"
    final_verdict_path = loop_dir / "verdict.json"

    # ---------- Analyst：全程只跑这 1 次 ----------
    analyst_fn = analyst_fn or analyst.load_frozen
    try:
        spec = analyst_fn(task_id, str(specs_root))
    except Exception as e:  # noqa: BLE001
        trace.add("Analyst", "load_frozen", "error", attempt=None,
                  error=f"{type(e).__name__}: {e}")
        raise LoopError(f"Analyst 冻结规格读取失败：{e}") from e
    spec_text = json.dumps(spec, ensure_ascii=False, sort_keys=True)
    spec_sha = _sha(spec_text)
    trace.add("Analyst", "load_frozen", "ok", attempt=None, call_index=1,
              spec_sha256=spec_sha)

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

    state = {
        "task_id": task_id,
        "run_id": loop_id,
        "status": "running",
        "analyst_calls": 1,
        "spec_sha256": spec_sha,
        "tests_sha256": _sha(tests_text),
        "max_repairs": max_repairs,
        "repairs_used": 0,
        "attempts_used": 0,
        "attempts": [],
        "last_feedback_file": None,
        "human_escalation": False,
        "final_verdict": None,
        "trace_path": str(loop_dir / "trace.jsonl"),
        "verdict_path": str(final_verdict_path),
    }
    _write_json(state_path, state)

    feedback: list[dict] | None = None
    feedback_sha: str | None = None
    final: dict | None = None
    attempts_total = 0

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

        # ---------- Developer ----------
        dev_run_id = f"dev_a{attempt}"
        dev_ctx = {
            "spec": spec, "attempt": attempt, "run_id": dev_run_id,
            "runs_dir": sandbox_runs, "feedback": feedback,
            "task_id": task_id, "specs_dir": specs_root,
        }
        dev_error: str | None = None
        ddl_sql = load_sql = None
        try:
            if developer_fn is None:
                dev_res = _default_developer(**dev_ctx)
            else:
                dev_res = developer_fn(**dev_ctx)
            ddl_sql = dev_res.get("ddl_sql")
            load_sql = dev_res.get("load_sql")
            if not isinstance(ddl_sql, str) or not isinstance(load_sql, str):
                raise LoopError("Developer 返回缺少 ddl_sql / load_sql")
        except Exception as e:  # noqa: BLE001
            dev_error = f"{type(e).__name__}: {e}"

        if dev_error is not None:
            trace.add("Developer", "generate", "error", attempt=attempt,
                      error=dev_error, feedback_read=feedback is not None,
                      feedback_sha256=feedback_sha)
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
            trace.add("Developer", "generate", "ok", attempt=attempt,
                      feedback_read=feedback is not None,
                      feedback_sha256=feedback_sha,
                      ddl_sha256=_sha(ddl_sql), load_sha256=_sha(load_sql))

            # ---------- Tester（复跑） ----------
            test_ctx = {
                "spec": spec, "tests": tests, "ddl_sql": ddl_sql, "load_sql": load_sql,
                "run_id": f"test_a{attempt}", "runs_dir": sandbox_runs,
                "report_path": report_path,
            }
            tester_error: str | None = None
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
            _write_json(report_path, report)
            failed_cases = [c.get("id") for c in (report.get("cases") or []) if not c.get("passed")]
            trace.add("Tester", "evaluate",
                      "pass" if report.get("verdict") == "pass" and not tester_error else "fail",
                      attempt=attempt,
                      report_verdict=report.get("verdict"),
                      failed=len(failed_cases),
                      failed_cases=failed_cases[:10],
                      report_sha256=_sha(json.dumps(report, ensure_ascii=False, sort_keys=True)),
                      error=tester_error)

            # ---------- Reviewer ----------
            try:
                if reviewer_fn is None:
                    verdict = _default_reviewer(
                        spec=spec, ddl_sql=ddl_sql, load_sql=load_sql, tests=tests,
                        report=report, scan_budget=scan_budget, rubric=rubric)
                else:
                    verdict = reviewer_fn(
                        spec=spec, ddl_sql=ddl_sql, load_sql=load_sql, tests=tests,
                        report=report, scan_budget=scan_budget, rubric=rubric)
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
                      reason_codes=[r.get("code") for r in (review_verdict.get("reasons") or [])][:10])

        # ---------- 结论分支 ----------
        state["attempts_used"] = attempts_total
        state["repairs_used"] = attempt
        state["attempts"].append({
            "attempt": attempt,
            "developer": "error" if dev_error else "ok",
            "reviewer_verdict": review_verdict.get("verdict"),
            "rules_failed": [r.get("rule") for r in (review_verdict.get("rules") or [])
                             if not r.get("passed")],
            "reasons_count": len(review_verdict.get("reasons") or []),
            "verdict_path": str(attempt_dir / "verdict.json"),
        })

        if review_verdict.get("verdict") == "pass":
            final = dict(review_verdict)
            final.update({
                "run_id": loop_id,
                "status": "passed",
                "escalated_to_human": False,
                "attempts_used": attempts_total,
                "repairs_used": attempt,
                "analyst_calls": 1,
                "trace_path": str(loop_dir / "trace.jsonl"),
                "state_path": str(state_path),
            })
            _write_json(final_verdict_path, final)
            state["status"] = "passed"
            state["final_verdict"] = "pass"
            _write_json(state_path, state)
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
                "trace_path": str(loop_dir / "trace.jsonl"),
                "state_path": str(state_path),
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
            break

        state["status"] = "retrying"
        _write_json(state_path, state)
        trace.add("Harness", "retry", "ok", attempt=attempt, next_attempt=attempt + 1,
                  reasons_count=len(reasons),
                  reason_codes=[r.get("code") for r in reasons][:10])

    if final is None:  # pragma: no cover  循环必然在 pass 或超限分支收敛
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
        "feedback_path": str(feedback_path) if feedback_path.exists() else None,
        "reasons": final.get("reasons") or [],
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="阶段5 有限次修复循环：Analyst 一次 → Developer↔Tester↔Reviewer（≤2 次打回转人工）")
    ap.add_argument("--task", required=True, help="任务 ID（如 A1）")
    ap.add_argument("--specs-dir", default=str(analyst.DEFAULT_OUT))
    ap.add_argument("--tests-dir", default=str(tester.DEFAULT_TESTS))
    ap.add_argument("--runs-dir", default=None)
    ap.add_argument("--run-id", default=None)
    ap.add_argument("--max-repairs", type=int, default=MAX_REPAIRS)
    ap.add_argument("--scan-budget", type=int, default=DEFAULT_SCAN_BUDGET)
    args = ap.parse_args(argv)
    try:
        res = run_loop(args.task, specs_dir=args.specs_dir, tests_dir=args.tests_dir,
                       runs_dir=args.runs_dir, run_id=args.run_id,
                       max_repairs=args.max_repairs, scan_budget=args.scan_budget)
    except (LoopError, analyst.SpecError) as e:
        print(f"FAIL {e}")
        return 1
    print(json.dumps({
        "task_id": res["task_id"], "run_id": res["run_id"], "status": res["status"],
        "verdict": res["verdict"], "attempts_used": res["attempts_used"],
        "repairs_used": res["repairs_used"], "analyst_calls": res["analyst_calls"],
        "escalated_to_human": res["escalated_to_human"],
        "verdict_path": res["verdict_path"], "trace_path": res["trace_path"],
        "reasons": [f"{r.get('rule')}:{r.get('code')}" for r in res["reasons"][:8]],
    }, ensure_ascii=False, indent=2))
    return 0 if res["status"] == "passed" else 2


if __name__ == "__main__":
    raise SystemExit(main())
