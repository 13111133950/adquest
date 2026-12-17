#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""阶段 8 + 8.5：项目一演示服务（真实本地 HTML 服务，后续可做云端化）。

零外部依赖（标准库 http.server + 内嵌单页 webapp_page.py），两块能力：
  1) 交互工作台（阶段 8.5，默认页签）：输入业务需求 → 逐环点击执行 + 人工审批
       POST /api/console/sessions                    —— 新建会话 {text, role?}（页面默认 data_engineer，全流程权限）
       GET  /api/console/sessions                    —— 会话列表（默认隐藏已归档；?include_archived=1 含归档）
       GET  /api/console/sessions/<sid>              —— 会话详情（含当前轮产物 + spec 的 DDL 预览 + 已有表推荐 recommendation）
       POST /api/console/sessions/<sid>/router       —— ① Router 分诊（develop 后算已有需求相似度命中 / 已上线表推荐 + 查询 SQL）
       POST /api/console/sessions/<sid>/analyst      —— ② Analyst 起草 DDL {task_id?} 或 {new: true} 走新需求 LLM 起草
       POST /api/console/sessions/<sid>/ddl-preview  —— 审批① 辅助：按传入/当前 spec 生成 HiveSQL 建表 DDL 预览 {spec?}
       POST /api/console/sessions/<sid>/ddl-sync     —— 审批① 辅助：手工修改 DDL → 反向同步 spec JSON {spec?, ddl}（改注释/类型/顺序/改名/删列）
       POST /api/console/sessions/<sid>/approve-spec —— 人工审批① 确认冻结 {spec?, confirmed_by?}（省略记数据研发工程师）
       POST /api/console/sessions/<sid>/redraft-spec —— 人工审批① 按自然语言重起草草案 {instruction, task_id?, by?}
       POST /api/console/sessions/<sid>/reject-spec  —— 人工审批① 驳回终止 {reason?}
       POST /api/console/sessions/<sid>/developer    —— ③ Developer 生成建表 DDL + 加工口径（LOAD SQL）+ 沙箱建表（停在产物待确认）
       POST /api/console/sessions/<sid>/confirm-developer —— 人工核对 ③ 产物：可手工修改 DDL / 加工口径（静态校验）→ 进入 ④ Tester
       POST /api/console/sessions/<sid>/tester       —— ④ Tester 独立沙箱跑 tests.yaml（停在测试结果待确认）
       POST /api/console/sessions/<sid>/confirm-tester —— 人工确认 ④ 测试结果 → 进入 ⑤ Reviewer
       POST /api/console/sessions/<sid>/reviewer     —— ⑤ Reviewer 七规则审阅（停在审阅结果待确认）
       POST /api/console/sessions/<sid>/confirm-reviewer —— 人工确认 ⑤ 审阅结果 → 终审放行 / 打回决策
       POST /api/console/sessions/<sid>/repair       —— 人工审批② 打回重修 / 转人工 {approve}
       POST /api/console/sessions/<sid>/back         —— 返回上一步（回到前驱阶段并清掉下游产物；终态不支持）
       POST /api/console/sessions/<sid>/final-approve —— 人工审批③ 终审放行 {by?}（放行后目标表发布上线 adadm）
       POST /api/console/sessions/<sid>/archive      —— 归档 / 取消归档 {archived?: true}
       POST /api/console/sessions/<sid>/delete       —— 删除会话（删会话目录）
       GET  /api/console/tasks                       —— 20 条任务目录（含 kind / is_spec）
  2) 评测看板（阶段 8）：
       GET  /                  —— 单页：交互工作台 + 评测看板两页签
       GET  /health            —— 存活探针（云端部署用）
       GET  /api/report        —— 读 build/devagent_gate_report.json（门禁结果）
       GET  /api/tasks         —— 20 条任务汇总
       GET  /api/task/<id>     —— 单条任务详情（冻结 spec / 多 Agent 产物 / trace / 单 Agent 对照）
       POST /api/run/<id>      —— 现场跑一条多 Agent 闭环（真实执行，返回结论与新产物）

交互会话产物落 runs/console/<sid>/，不写 build/devagent/ 下的冻结 DDL 与结果卡。

启动：
    uv run python -m adquest.devagent.webapp               # http://127.0.0.1:8760
    uv run python -m adquest.devagent.webapp --port 9000
云端映射（后续）：把 host 绑到 0.0.0.0 / 读 $PORT；会话落盘 + 按需运行，
容器化见 docs/devagent-demo.md。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from .webapp_page import PAGE_HTML

ROOT = Path(__file__).resolve().parents[3]
BUILD = ROOT / "build"
DEFAULT_REPORT = BUILD / "devagent_gate_report.json"
DEFAULT_RUNS = ROOT / "runs"
DEFAULT_SPECS = BUILD / "devagent" / "specs"
DEFAULT_TESTS = BUILD / "devagent" / "tests"
DEFAULT_SINGLE = ROOT / "runs" / "stage8_single"
DEFAULT_CONSOLE = ROOT / "runs" / "console"
SERVICE = "adquest-devagent-demo"
VERSION = "1.5.2"


def _read_json(path: Path, default=None):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return default


def _entries() -> dict[str, dict]:
    from .spec import analyst
    return {e["id"]: e for e in analyst.load_tasks()}


def _load_report(report_path: Path) -> dict | None:
    doc = _read_json(report_path)
    if not isinstance(doc, dict):
        return None
    doc = dict(doc)
    doc["ready"] = True
    doc["report_path"] = str(report_path)
    return doc


def _single_runs_for(tid: str, report: dict | None, single_dir: Path) -> list[dict]:
    runs: list[dict] = []
    if report and report.get("single_runs"):
        runs = [r for r in report["single_runs"] if r.get("task_id") == tid]
    if not runs and single_dir.is_dir():
        for p in sorted(single_dir.glob(f"{tid}_r*.json")):
            d = _read_json(p)
            if isinstance(d, dict):
                runs.append(d)
    runs.sort(key=lambda r: int(r.get("repeat_idx") or 0))
    return runs


def _multi_runs_for(tid: str, report: dict | None, runs_dir: Path) -> list[dict]:
    runs: list[dict] = []
    if report and report.get("runs"):
        runs = [r for r in report["runs"] if r.get("task_id") == tid]
    if not runs and runs_dir.is_dir():
        for rdir in sorted(runs_dir.glob(f"s8_{tid}_r*")):
            vp = rdir / "verdict.json"
            # 没有报告时退化为最少信息（仅目录名与 verdict 是否存在）
            runs.append({"task_id": tid, "repeat_idx": int(rdir.name.rsplit("_r", 1)[-1] or 0),
                         "run_id": rdir.name, "run_dir": str(rdir),
                         "passed": None, "verdict_exists": vp.exists()})
    # 现场运行（POST /api/run/<id>）产生的 demo_<tid>_* 目录追加展示（不混入门禁结果卡）
    if runs_dir.is_dir():
        for rdir in sorted(runs_dir.glob(f"demo_{tid}_*")):
            st = _read_json(rdir / "state.json") or {}
            vd = _read_json(rdir / "verdict.json") or {}
            passed = vd.get("verdict") == "pass"
            runs.append({
                "task_id": tid, "repeat_idx": -1, "run_id": rdir.name, "run_dir": str(rdir),
                "passed": passed,
                "first_pass": bool(passed and st.get("attempts_used") == 1),
                "attempts_used": st.get("attempts_used"),
                "repairs_used": st.get("repairs_used"),
                "interventions": int(st.get("repairs_used") or 0),
                "verdict_path": str(rdir / "verdict.json"),
                "checks": st.get("checks"),
                "route": st.get("route"),
                "route_record": st.get("route_record"),
                "expect": st.get("expect"),
                "note": st.get("note"),
                "status": st.get("status"),
            })
    # 批跑 r0..rN 在前按轮次排，现场运行（repeat_idx=-1）排最后 → multi_latest 展示现场结果
    runs.sort(key=lambda r: (1 if int(r.get("repeat_idx") or 0) < 0 else 0,
                             int(r.get("repeat_idx") or 0),
                             str(r.get("run_id") or "")))
    return runs


def task_detail(tid: str, *, report_path: Path, runs_dir: Path,
                specs_dir: Path, tests_dir: Path, single_dir: Path) -> dict | None:
    entries = _entries()
    entry = entries.get(tid)
    if not entry:
        return None
    from . import batch
    kind = batch.task_kind(entry)
    report = _load_report(report_path)
    spec = _read_json(specs_dir / f"{tid}.json") if kind == "sql_build" else None
    tests = None
    tp = tests_dir / tid / "tests.yaml"
    if tp.exists():
        try:
            import yaml
            tests = yaml.safe_load(tp.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            tests = None

    multi_runs = _multi_runs_for(tid, report, runs_dir)
    single_runs = _single_runs_for(tid, report, single_dir)

    latest = None
    if multi_runs:
        r = multi_runs[-1]
        latest = {"run": r}
        rdir = Path(r.get("run_dir") or "")
        if kind == "sql_build" and rdir.is_dir():
            att = max(int(r.get("attempts_used") or 1) - 1, 0)
            adir = rdir / "attempts" / f"a{att}"
            ddl_p, load_p = adir / "ddl.sql", adir / "load.sql"
            latest["ddl_sql"] = ddl_p.read_text(encoding="utf-8") if ddl_p.exists() else ""
            latest["load_sql"] = load_p.read_text(encoding="utf-8") if load_p.exists() else ""
            latest["verdict"] = _read_json(Path(r.get("verdict_path") or rdir / "verdict.json"))
            latest["tester_report"] = _read_json(adir / "tester_report.json")
            trace_p = rdir / "trace.jsonl"
            trace = []
            if trace_p.exists():
                for line in trace_p.read_text(encoding="utf-8").splitlines()[-30:]:
                    if line.strip():
                        try:
                            trace.append(json.loads(line))
                        except Exception:  # noqa: BLE001
                            pass
            latest["trace"] = trace
        elif kind == "process_guard":
            latest["checks"] = r.get("checks") or []
        elif kind == "negative_route":
            latest["route_record"] = r.get("route_record")

    single_latest = None
    if single_runs:
        sr = single_runs[-1]
        single_latest = {
            "decision": sr.get("decision"), "passed": sr.get("passed"),
            "checks": sr.get("checks"), "reasons": sr.get("reasons"),
            "raw": sr.get("raw"), "tokens": sr.get("tokens"),
            "latency_ms": sr.get("latency_ms"), "cost_cny": sr.get("cost_cny"),
            "model": sr.get("model"),
        }

    return {
        "task": entry, "kind": kind, "spec": spec,
        "tests_cases": len((tests or {}).get("cases") or []),
        "multi_runs": multi_runs, "multi_latest": latest,
        "single_runs": single_runs, "single_latest": single_latest,
        "report_ready": bool(report),
    }


def run_task_now(tid: str, *, runs_dir: Path, specs_dir: Path, tests_dir: Path) -> dict:
    """现场跑一条多 Agent 闭环（真实执行；只新增一个 run_id 目录，不影响历史批跑产物）。"""
    entries = _entries()
    entry = entries.get(tid)
    if not entry:
        return {"ok": False, "error": f"未知任务：{tid}"}
    from . import batch
    rid = f"demo_{tid}_{int(time.time())}"
    res = batch.run_multi_agent_once(entry, run_id=rid, runs_dir=runs_dir,
                                     specs_dir=specs_dir, tests_dir=tests_dir,
                                     cleanup=True)
    # 出口 / 流程守卫类任务没有 loop 目录：补一份 demo 记录，详情页方能展示现场运行结果
    rdir = Path(runs_dir) / rid
    if not (rdir / "state.json").exists():
        try:
            rdir.mkdir(parents=True, exist_ok=True)
            (rdir / "state.json").write_text(json.dumps({
                "task_id": tid, "run_id": rid,
                "status": "passed" if res.get("passed") else "rejected",
                "attempts_used": res.get("attempts_used"),
                "repairs_used": res.get("repairs_used"),
                "checks": res.get("checks"), "route": res.get("route"),
                "route_record": res.get("route_record"), "expect": res.get("expect"),
                "note": res.get("note"),
            }, ensure_ascii=False, indent=2), encoding="utf-8")
            (rdir / "verdict.json").write_text(json.dumps({
                "task_id": tid, "run_id": rid,
                "verdict": "pass" if res.get("passed") else "reject",
            }, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError:
            pass
    return {"ok": True, "result": res}


class Handler(BaseHTTPRequestHandler):
    server_version = f"{SERVICE}/{VERSION}"

    def log_message(self, fmt, *args):  # noqa: A003  安静一点，减少刷屏
        if getattr(self.server, "verbose", False):
            super().log_message(fmt, *args)

    # 配置挂在 server 上（ThreadingHTTPServer(addr, Handler) 后设置属性）
    @property
    def cfg(self) -> dict:
        return self.server.cfg  # type: ignore[attr-defined]

    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code: int = 200) -> None:
        data = json.dumps(obj, ensure_ascii=False, default=str).encode("utf-8")
        self._send(code, data, "application/json; charset=utf-8")

    def _html(self, html: str, code: int = 200) -> None:
        self._send(code, html.encode("utf-8"), "text/html; charset=utf-8")

    def _body(self) -> dict:
        """读取 JSON 请求体（空 / 非法 JSON → {}）。"""
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            n = 0
        if n <= 0:
            return {}
        try:
            doc = json.loads(self.rfile.read(n).decode("utf-8"))
        except Exception:  # noqa: BLE001
            return {}
        return doc if isinstance(doc, dict) else {}

    def _console_error(self, exc) -> None:
        code = getattr(exc, "code", "bad_request")
        status = {"not_found": 404, "stage": 409}.get(code, 400)
        self._json({"ok": False, "error": str(exc), "code": code}, code=status)

    def do_GET(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        cfg = self.cfg
        if path in ("/", "/index.html"):
            self._html(PAGE_HTML.replace("__VERSION__", VERSION))
            return
        if path == "/health":
            rep = _load_report(cfg["report_path"])
            self._json({"ok": True, "service": SERVICE, "version": VERSION,
                        "report_ready": bool(rep),
                        "report_at": (rep or {}).get("at"),
                        "tasks": 20, "console": True})
            return
        if path == "/api/console/tasks":
            from . import workflow
            self._json({"tasks": workflow.task_catalog()})
            return
        if path == "/api/console/sessions":
            from . import workflow
            q = parse_qs(urlparse(self.path).query)
            inc = str((q.get("include_archived") or ["0"])[0]).lower() in ("1", "true", "yes")
            try:
                limit = int((q.get("limit") or ["50"])[0])
            except (TypeError, ValueError):
                limit = 50
            self._json({"ok": True,
                        "sessions": workflow.list_sessions(
                            console_dir=cfg["console_dir"], limit=limit,
                            include_archived=inc)})
            return
        if path.startswith("/api/console/sessions/"):
            from . import workflow
            sid = unquote(path[len("/api/console/sessions/"):]).strip("/")
            sess = workflow.get_session(sid, console_dir=cfg["console_dir"])
            if sess is None:
                self._json({"ok": False, "error": f"会话不存在：{sid}"}, code=404)
            else:
                self._json({"ok": True, "session": sess})
            return
        if path == "/api/report":
            rep = _load_report(cfg["report_path"])
            if rep is None:
                self._json({"ready": False,
                            "message": "尚无结果卡：先运行 uv run python eval/devagent_gate.py"})
            else:
                self._json(rep)
            return
        if path == "/api/tasks":
            rep = _load_report(cfg["report_path"])
            if rep and rep.get("tasks"):
                self._json({"ready": True, "tasks": rep["tasks"],
                            "report_at": rep.get("at"), "verdict": rep.get("verdict")})
            else:
                from . import batch
                entries = _entries()
                self._json({"ready": False,
                            "tasks": [{"id": e["id"], "category": e.get("category"),
                                       "kind": batch.task_kind(e),
                                       "raw": e.get("raw"), "target_table": e.get("target_table"),
                                       "expect": e.get("expect"), "multi": {}, "single": None,
                                       "note": ""} for e in entries.values()]})
            return
        if path.startswith("/api/task/"):
            tid = unquote(path[len("/api/task/"):]).strip("/")
            d = task_detail(tid, report_path=cfg["report_path"], runs_dir=cfg["runs_dir"],
                            specs_dir=cfg["specs_dir"], tests_dir=cfg["tests_dir"],
                            single_dir=cfg["single_dir"])
            if d is None:
                self._json({"error": f"未知任务：{tid}"}, code=404)
            else:
                self._json(d)
            return
        self._json({"error": "not found", "path": path}, code=404)

    def do_POST(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        cfg = self.cfg
        if path == "/api/console/sessions":
            from . import workflow
            body = self._body()
            try:
                sess = workflow.create_session(
                    body.get("text", ""), body.get("role", "data_engineer"),
                    console_dir=cfg["console_dir"])
            except workflow.WorkflowError as exc:
                self._console_error(exc)
                return
            except Exception as exc:  # noqa: BLE001
                self._json({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, code=500)
                return
            self._json({"ok": True, "session": sess})
            return
        if path.startswith("/api/console/sessions/"):
            from . import workflow
            rest = path[len("/api/console/sessions/"):].strip("/")
            if "/" not in rest:
                self._json({"ok": False, "error": "缺少动作（/api/console/sessions/<sid>/<action>）"},
                           code=404)
                return
            sid, action = rest.split("/", 1)
            sid = unquote(sid)
            body = self._body()
            cd = cfg["console_dir"]
            try:
                if action == "router":
                    sess = workflow.step_router(sid, console_dir=cd)
                elif action == "analyst":
                    sess = workflow.step_analyst(
                        sid, task_id=body.get("task_id"), new=bool(body.get("new")),
                        console_dir=cd)
                elif action == "approve-spec":
                    sess = workflow.approve_spec(
                        sid, spec=body.get("spec"),
                        confirmed_by=body.get("confirmed_by") or workflow.DEFAULT_OPERATOR, console_dir=cd)
                elif action == "redraft-spec":
                    sess = workflow.redraft_spec(
                        sid, instruction=body.get("instruction") or "",
                        task_id=body.get("task_id"), by=body.get("by") or workflow.DEFAULT_OPERATOR,
                        console_dir=cd)
                elif action == "reject-spec":
                    sess = workflow.reject_spec(
                        sid, reason=body.get("reason") or "",
                        confirmed_by=body.get("confirmed_by") or workflow.DEFAULT_OPERATOR, console_dir=cd)
                elif action == "developer":
                    sess = workflow.step_developer(sid, console_dir=cd)
                elif action == "confirm-developer":
                    sess = workflow.confirm_developer(
                        sid, ddl_sql=body.get("ddl_sql"), load_sql=body.get("load_sql"),
                        by=body.get("by") or workflow.DEFAULT_OPERATOR, console_dir=cd)
                elif action == "tester":
                    sess = workflow.step_tester(sid, console_dir=cd)
                elif action == "confirm-tester":
                    sess = workflow.confirm_tester(
                        sid, by=body.get("by") or workflow.DEFAULT_OPERATOR, console_dir=cd)
                elif action == "reviewer":
                    sess = workflow.step_reviewer(sid, console_dir=cd)
                elif action == "confirm-reviewer":
                    sess = workflow.confirm_reviewer(
                        sid, by=body.get("by") or workflow.DEFAULT_OPERATOR, console_dir=cd)
                elif action == "back":
                    sess = workflow.step_back(
                        sid, by=body.get("by") or workflow.DEFAULT_OPERATOR, console_dir=cd)
                elif action == "repair":
                    sess = workflow.decide_repair(
                        sid, approve=bool(body.get("approve", True)),
                        reason=body.get("reason") or "", by=body.get("by") or workflow.DEFAULT_OPERATOR,
                        console_dir=cd)
                elif action == "final-approve":
                    sess = workflow.final_approve(
                        sid, by=body.get("by") or workflow.DEFAULT_OPERATOR, console_dir=cd)
                elif action == "republish":
                    sess = workflow.republish_session(sid, console_dir=cd)
                elif action == "archive":
                    sess = workflow.archive_session(
                        sid, archived=bool(body.get("archived", True)), console_dir=cd)
                elif action == "ddl-preview":
                    cur = workflow.get_session(sid, console_dir=cd)
                    if cur is None:
                        self._json({"ok": False, "error": f"会话不存在：{sid}"}, code=404)
                        return
                    spec = body.get("spec") if "spec" in body else cur.get("spec")
                    self._json({"ok": True, "preview": workflow.ddl_preview(spec)})
                    return
                elif action == "ddl-sync":
                    cur = workflow.get_session(sid, console_dir=cd)
                    if cur is None:
                        self._json({"ok": False, "error": f"会话不存在：{sid}"}, code=404)
                        return
                    spec = body.get("spec") if "spec" in body else cur.get("spec")
                    res = workflow.ddl_sync(spec, body.get("ddl") or "")
                    self._json({"ok": True, "spec": res["spec"], "preview": res["preview"],
                                "changes": res["changes"]})
                    return
                elif action == "delete":
                    self._json(workflow.delete_session(sid, console_dir=cd))
                    return
                else:
                    self._json({"ok": False, "error": f"未知动作：{action}"}, code=404)
                    return
            except workflow.WorkflowError as exc:
                self._console_error(exc)
                return
            except Exception as exc:  # noqa: BLE001
                self._json({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, code=500)
                return
            self._json({"ok": True, "session": sess})
            return
        if path.startswith("/api/run/"):
            tid = unquote(path[len("/api/run/"):]).strip("/")
            try:
                res = run_task_now(tid, runs_dir=cfg["runs_dir"], specs_dir=cfg["specs_dir"],
                                   tests_dir=cfg["tests_dir"])
            except Exception as e:  # noqa: BLE001
                self._json({"ok": False, "error": f"{type(e).__name__}: {e}"}, code=500)
                return
            self._json(res, code=200 if res.get("ok") else 404)
            return
        self._json({"error": "not found", "path": path}, code=404)


def make_server(host: str = "127.0.0.1", port: int = 8760, *,
                report_path: Path | str | None = None,
                runs_dir: Path | str | None = None,
                specs_dir: Path | str | None = None,
                tests_dir: Path | str | None = None,
                single_dir: Path | str | None = None,
                console_dir: Path | str | None = None,
                verbose: bool = False) -> ThreadingHTTPServer:
    """构造服务（测试可直接用 port=0 拿随机端口）。"""
    srv = ThreadingHTTPServer((host, int(port)), Handler)
    srv.cfg = {  # type: ignore[attr-defined]
        "report_path": Path(report_path) if report_path else DEFAULT_REPORT,
        "runs_dir": Path(runs_dir) if runs_dir else DEFAULT_RUNS,
        "specs_dir": Path(specs_dir) if specs_dir else DEFAULT_SPECS,
        "tests_dir": Path(tests_dir) if tests_dir else DEFAULT_TESTS,
        "single_dir": Path(single_dir) if single_dir else DEFAULT_SINGLE,
        "console_dir": Path(console_dir) if console_dir else DEFAULT_CONSOLE,
    }
    srv.verbose = verbose  # type: ignore[attr-defined]
    return srv


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="项目一演示服务（本地 HTML）")
    ap.add_argument("--host", default=os.environ.get("HOST", "127.0.0.1"))
    ap.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8760")))
    ap.add_argument("--report", default=str(DEFAULT_REPORT))
    ap.add_argument("--runs-dir", default=str(DEFAULT_RUNS))
    ap.add_argument("--specs-dir", default=str(DEFAULT_SPECS))
    ap.add_argument("--tests-dir", default=str(DEFAULT_TESTS))
    ap.add_argument("--single-dir", default=str(DEFAULT_SINGLE))
    ap.add_argument("--console-dir", default=str(DEFAULT_CONSOLE))
    ap.add_argument("--verbose", action="store_true")
    args = ap.parse_args(argv)
    srv = make_server(args.host, args.port, report_path=args.report, runs_dir=args.runs_dir,
                      specs_dir=args.specs_dir, tests_dir=args.tests_dir,
                      single_dir=args.single_dir, console_dir=args.console_dir,
                      verbose=args.verbose)
    host, port = srv.server_address[0], srv.server_address[1]
    print(f"项目一演示服务已启动：http://{host}:{port}  （Ctrl+C 停止）", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
