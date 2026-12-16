#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""阶段 8：项目一演示服务（真实本地 HTML 服务，后续可做云端化）。

零外部依赖（标准库 http.server + 内嵌单页），只做展示与现场跑一条闭环：
  GET  /                  —— 单页：指标卡 / 流水线 / 20 条任务表 / 逐条详情
  GET  /health            —— 存活探针（云端部署用）
  GET  /api/report        —— 读 build/devagent_gate_report.json（门禁结果）
  GET  /api/tasks         —— 20 条任务汇总
  GET  /api/task/<id>     —— 单条任务详情（冻结 spec / 多 Agent 产物 / trace / 单 Agent 对照）
  POST /api/run/<id>      —— 现场跑一条多 Agent 闭环（真实执行，返回结论与新产物）

启动：
    uv run python -m adquest.devagent.webapp               # http://127.0.0.1:8760
    uv run python -m adquest.devagent.webapp --port 9000
云端映射（后续）：把 host 绑到 0.0.0.0 / 读 $PORT；无状态读文件 + 按需运行 loop，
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
from urllib.parse import unquote, urlparse

ROOT = Path(__file__).resolve().parents[3]
BUILD = ROOT / "build"
DEFAULT_REPORT = BUILD / "devagent_gate_report.json"
DEFAULT_RUNS = ROOT / "runs"
DEFAULT_SPECS = BUILD / "devagent" / "specs"
DEFAULT_TESTS = BUILD / "devagent" / "tests"
DEFAULT_SINGLE = ROOT / "runs" / "stage8_single"
SERVICE = "adquest-devagent-demo"
VERSION = "1.0.0"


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


PAGE_HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>项目一 · 数据研发全链路多 Agent</title>
<style>
  :root { --bg:#f6f8fb; --card:#ffffff; --ink:#172033; --muted:#667085; --line:#e4e9f2;
          --accent:#2f5bea; --ok:#0f9d58; --bad:#d93025; --warn:#b26a00; --soft:#eef3ff; }
  * { box-sizing: border-box; }
  body { margin:0; background:var(--bg); color:var(--ink);
         font-family: -apple-system, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif; }
  header { background:#101a33; color:#fff; padding:22px 28px 18px; }
  header h1 { margin:0 0 6px; font-size:21px; font-weight:650; letter-spacing:.3px; }
  header p { margin:0; color:#b9c6e6; font-size:13px; }
  .wrap { max-width:1320px; margin:0 auto; padding:20px 24px 48px; }
  .grid { display:grid; grid-template-columns: repeat(auto-fit, minmax(190px, 1fr)); gap:12px; }
  .card { background:var(--card); border:1px solid var(--line); border-radius:12px; padding:14px 16px; }
  .metric .k { color:var(--muted); font-size:12px; margin-bottom:6px; }
  .metric .v { font-size:23px; font-weight:700; }
  .metric .s { color:var(--muted); font-size:12px; margin-top:4px; }
  .section-title { margin:22px 0 10px; font-size:15px; font-weight:650; display:flex;
                   align-items:center; gap:10px; }
  .section-title small { color:var(--muted); font-weight:400; font-size:12px; }
  .flow { display:flex; flex-wrap:wrap; align-items:stretch; gap:6px; }
  .node { flex:1 1 150px; background:var(--card); border:1px solid var(--line);
          border-radius:10px; padding:10px 12px; min-width:130px; }
  .node b { display:block; font-size:13px; margin-bottom:3px; }
  .node span { color:var(--muted); font-size:11.5px; line-height:1.45; display:block; }
  .arrow { align-self:center; color:#9fb0d0; font-size:18px; }
  .toolbar { display:flex; flex-wrap:wrap; gap:8px; align-items:center; margin:6px 0 10px; }
  button, select { border:1px solid var(--line); background:#fff; border-radius:8px;
                   padding:7px 12px; font-size:13px; cursor:pointer; color:var(--ink); }
  button.primary { background:var(--accent); border-color:var(--accent); color:#fff; }
  button:disabled { opacity:.55; cursor:default; }
  table { width:100%; border-collapse:collapse; background:var(--card);
          border:1px solid var(--line); border-radius:12px; overflow:hidden; font-size:13px; }
  th, td { text-align:left; padding:9px 10px; border-bottom:1px solid var(--line); vertical-align:top; }
  th { background:#f0f4fb; font-size:12px; color:#44506a; font-weight:600; white-space:nowrap; }
  tr.task-row { cursor:pointer; }
  tr.task-row:hover { background:#f8faff; }
  tr.task-row.active { background:var(--soft); }
  .pill { display:inline-block; padding:2px 7px; border-radius:999px; font-size:11.5px;
          border:1px solid var(--line); background:#f7f9fe; white-space:nowrap; }
  .pill.ok { color:var(--ok); border-color:#bfe6cf; background:#eefaf3; }
  .pill.bad { color:var(--bad); border-color:#f3c4c0; background:#fdf1f0; }
  .pill.warn { color:var(--warn); border-color:#f0d7a6; background:#fff8e8; }
  .raw { color:#39445a; max-width:420px; }
  .detail { margin-top:14px; }
  .detail h3 { margin:0 0 8px; font-size:15px; }
  .cols { display:grid; grid-template-columns: 1.15fr .85fr; gap:14px; }
  @media (max-width: 980px) { .cols { grid-template-columns: 1fr; } }
  pre { background:#0f172a; color:#dbe6ff; padding:12px 14px; border-radius:10px;
        overflow:auto; font-size:12px; line-height:1.5; max-height:340px; white-space:pre;
        font-family: ui-monospace, "Cascadia Code", Consolas, monospace; }
  .kv { display:flex; flex-wrap:wrap; gap:6px 16px; font-size:12.5px; color:#44506a; margin:6px 0; }
  .trace-item { display:flex; gap:8px; padding:5px 0; border-bottom:1px dashed var(--line);
                font-size:12px; }
  .trace-item b { min-width:74px; }
  .muted { color:var(--muted); font-size:12px; }
  .banner { background:#fff8e8; border:1px solid #f0d7a6; color:#6b4700; border-radius:10px;
            padding:10px 14px; font-size:12.5px; margin-bottom:12px; }
  footer { color:var(--muted); font-size:12px; margin-top:26px; line-height:1.7; }
  a { color:var(--accent); }
</style>
</head>
<body>
<header>
  <h1>项目一 · 数据研发全链路多 Agent</h1>
  <p>Analyst 规格冻结 → Developer 建表/装载 → Tester 测试报告 → Reviewer 七规则 → 有限修复循环 ｜ 20 条任务集 ×3 跑批 + 单 Agent 同题对照</p>
</header>
<div class="wrap">
  <div id="banner" class="banner" style="display:none"></div>
  <div id="metrics" class="grid"></div>

  <div class="section-title">执行链路 <small>Router 入口 · 读前审批 · 产物文件传递 · 检查点续跑 · trace 逐跳</small></div>
  <div class="flow">
    <div class="node"><b>Router</b><span>六类意图 + 主体鉴权 + D 类出口，不产 SQL</span></div>
    <div class="arrow">→</div>
    <div class="node"><b>Analyst</b><span>业务原话 → 冻结 spec.json（sha256 + 人工确认）</span></div>
    <div class="arrow">→</div>
    <div class="node"><b>Developer</b><span>冻结 spec + 语义层片段 → DDL + 装载 SQL → 静态校验</span></div>
    <div class="arrow">→</div>
    <div class="node"><b>Tester</b><span>tests.yaml（固定判据原样留档）→ 独立沙箱重放 → report</span></div>
    <div class="arrow">→</div>
    <div class="node"><b>Reviewer</b><span>七类确定性规则 → verdict；限 2 次打回后转人工</span></div>
  </div>

  <div class="section-title">20 条任务集 <small>点任意一行看冻结规格 / DDL / 装载 SQL / trace / 单 Agent 对照</small></div>
  <div class="toolbar">
    <button id="refresh">刷新结果</button>
    <select id="run-select"></select>
    <button id="run-btn" class="primary">现场运行所选任务</button>
    <span id="run-status" class="muted"></span>
  </div>
  <div style="overflow:auto; border-radius:12px;">
    <table id="task-table">
      <thead><tr>
        <th>任务</th><th>类</th><th>需求原话</th><th>多 Agent（一次通过 / 通过）</th>
        <th>单 Agent</th><th>一致</th><th>说明</th>
      </tr></thead>
      <tbody id="task-body"><tr><td colspan="7" class="muted">加载中…</td></tr></tbody>
    </table>
  </div>

  <div id="detail" class="detail"></div>

  <footer>
    本地演示服务（标准库 HTTP，无外链 CDN；数据为合成数据，由 <code>scripts/gen_data.py</code> 固定种子生成）。
    结果卡与报告：<code>build/devagent_gate_card.md</code> / <code>build/devagent_gate_report.json</code>。
    口径：一次通过 = 冻结规格后无打回、Tester 全过 + Reviewer 放行；人工干预只计开发链路异常介入；
    多 Agent 侧为确定性规格驱动实现，单 Agent 侧真调生成档模型，两者不是同模型换架构的纯对照。
  </footer>
</div>
<script>
const state = { report: null, tasks: [], active: null };

function esc(s) {
  return String(s == null ? '' : s).replace(/[&<>"']/g, c => (
    {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}
function pct(x) { return (x == null) ? '—' : (Number(x) * 100).toFixed(1) + '%'; }

async function loadAll() {
  const [repRes, taskRes] = await Promise.all([
    fetch('/api/report').then(r => r.json()),
    fetch('/api/tasks').then(r => r.json()),
  ]);
  state.report = repRes.ready ? repRes : null;
  state.tasks = taskRes.tasks || [];
  renderBanner();
  renderMetrics();
  renderTable();
  renderRunSelect();
}

function renderBanner() {
  const b = document.getElementById('banner');
  if (!state.report) {
    b.style.display = 'block';
    b.innerHTML = '还没有门禁结果：先运行 <code>uv run python eval/devagent_gate.py</code>（或 <code>--offline</code>），再点「刷新结果」。';
  } else if (state.report.offline) {
    b.style.display = 'block';
    b.innerHTML = '本结果卡是 <b>--offline</b> 模式：单 Agent 对照未自动核验。';
  } else { b.style.display = 'none'; }
}

function renderMetrics() {
  const el = document.getElementById('metrics');
  const rep = state.report;
  if (!rep) { el.innerHTML = ''; return; }
  const m = rep.multi_summary || {}, s = rep.single_summary || null, c = rep.comparison || {};
  const cards = [
    ['任务 / 采样', (m.n_tasks || 20) + ' 条 × ' + rep.repeat, '多 Agent：' + (m.n_runs || 0) + ' 次运行'],
    ['端到端一次通过率', pct(m.first_pass_rate), '运行级；任务级 ' + pct(m.task_first_pass_rate)],
    [rep.repeat + ' 次一致率', pct(m.stability), '三/多次结论完全相同'],
    ['平均人工干预', m.avg_interventions == null ? '—' : Number(m.avg_interventions).toFixed(3), '只计开发链路异常介入'],
    ['单 Agent 一次通过率', s ? pct(s.first_pass_rate) : '未跑', s ? ('对照模型 ' + esc(rep.model)) : '--offline 未自动核验'],
    ['对照差值', c.delta == null ? '—' : ((c.delta >= 0 ? '+' : '') + (c.delta * 100).toFixed(1) + 'pp'), '多 Agent − 单 Agent，不预设'],
  ];
  el.innerHTML = cards.map(([k, v, sub]) => (
    '<div class="card metric"><div class="k">' + esc(k) + '</div><div class="v">' + v +
    '</div><div class="s">' + sub + '</div></div>')).join('');
}

function renderTable() {
  const body = document.getElementById('task-body');
  if (!state.tasks.length) { body.innerHTML = '<tr><td colspan="7" class="muted">无任务</td></tr>'; return; }
  body.innerHTML = state.tasks.map(t => {
    const m = t.multi || {}, s = t.single || null;
    const mfp = m.runs ? (m.first_pass_runs + '/' + m.runs) : '—';
    const mp = m.runs ? (m.passed_runs + '/' + m.runs) : '—';
    const sp = s ? (s.passed_runs + '/' + s.runs) : '—';
    const okFail = (x, total) => (x === total && total) ? 'ok' : 'bad';
    const mCls = m.runs ? okFail(m.first_pass_runs, m.runs) : '';
    const sCls = s ? ((s.passed_runs === s.runs) ? 'ok' : 'bad') : 'warn';
    const cons = m.runs ? (m.consistent ? '<span class="pill ok">一致</span>'
                                         : '<span class="pill bad">漂移</span>') : '—';
    return '<tr class="task-row' + (state.active === t.id ? ' active' : '') + '" data-id="' + t.id + '">' +
      '<td><b>' + t.id + '</b></td>' +
      '<td>' + t.category + ' · ' + t.kind + '</td>' +
      '<td class="raw">' + esc(t.raw) + '</td>' +
      '<td><span class="pill ' + mCls + '">' + mfp + '</span> <span class="muted">/ ' + mp + '</span></td>' +
      '<td><span class="pill ' + sCls + '">' + sp + '</span></td>' +
      '<td>' + cons + '</td>' +
      '<td class="muted">' + esc(t.note || '') + '</td></tr>';
  }).join('');
  body.querySelectorAll('tr.task-row').forEach(tr => {
    tr.addEventListener('click', () => openDetail(tr.dataset.id));
  });
}

function renderRunSelect() {
  const sel = document.getElementById('run-select');
  sel.innerHTML = state.tasks.map(t => '<option value="' + t.id + '">' + t.id + '</option>').join('');
}

async function openDetail(tid) {
  state.active = tid;
  renderTable();
  const box = document.getElementById('detail');
  box.innerHTML = '<div class="card muted">加载 ' + esc(tid) + ' …</div>';
  const d = await fetch('/api/task/' + encodeURIComponent(tid)).then(r => r.json());
  if (!d || d.error) { box.innerHTML = '<div class="card">' + esc((d && d.error) || '加载失败') + '</div>'; return; }
  const ml = d.multi_latest || {};
  const runs = d.multi_runs || [];
  const sRuns = d.single_runs || [];
  let left = '<div class="card"><h3>' + d.task.id + ' · ' + d.kind + '</h3>' +
    '<div class="muted">' + esc(d.task.raw) + '</div>' +
    '<div class="kv"><span>目标表：' + esc(d.task.target_table || '—') + '</span>' +
    '<span>粒度：' + esc(d.task.target_grain || '—') + '</span>' +
    '<span>回刷：' + esc(JSON.stringify(d.task.refresh_range || '—')) + '</span>' +
    '<span>用例数：' + (d.tests_cases || 0) + '</span></div>';

  if (runs.length) {
    left += '<div class="kv"><b>多 Agent 运行：</b>' + runs.map(r =>
      '<span class="pill ' + (r.passed ? 'ok' : 'bad') + '">' +
      (r.repeat_idx < 0 ? '现场' : 'r' + (r.repeat_idx + 1)) + ' ' +
      (r.first_pass ? '一次通过' : (r.passed ? '通过' : '未过')) + '</span>').join(' ') + '</div>';
  }
  if (d.kind === 'sql_build' && ml.ddl_sql) {
    left += '<div class="muted" style="margin-top:8px">DDL</div><pre>' + esc(ml.ddl_sql) + '</pre>' +
            '<div class="muted">LOAD SQL</div><pre>' + esc(ml.load_sql) + '</pre>';
    const rep = ml.tester_report || {};
    const sum = rep.summary || {};
    const ver = ml.verdict || {};
    left += '<div class="kv"><span>Tester：' + esc(rep.verdict || '—') + ' ' +
      (sum.passed || 0) + '/' + (sum.total || 0) + '</span>' +
      '<span>Reviewer：' + esc(ver.verdict || '—') + '（规则 ' +
      ((ver.summary || {}).rules_passed || 0) + '/' + ((ver.summary || {}).rules_total || 0) + '）</span>' +
      '<span>attempts：' + esc((ml.run || {}).attempts_used) + '</span></div>';
  }
  if (d.kind === 'process_guard' && ml.checks) {
    left += '<div style="margin-top:8px">' + ml.checks.map(c =>
      '<div class="kv"><span class="pill ' + (c.ok ? 'ok' : 'bad') + '">' + esc(c.id) + '</span>' +
      '<span class="muted">' + esc(c.tail) + '</span></div>').join('') + '</div>';
  }
  if (d.kind === 'negative_route' && ml.route_record) {
    const rr = ml.route_record;
    left += '<div class="kv"><span>route：<b>' + esc(rr.route) + '</b></span>' +
      '<span>expect：' + esc(d.task.expect) + '</span>' +
      '<span>reason：' + esc((rr.reason || {}).code) + '</span>' +
      '<span>sql：' + esc(JSON.stringify(rr.sql)) + '</span></div>' +
      '<div class="muted">' + esc((rr.reason || {}).message || '') + '</div>';
  }
  if (ml.trace && ml.trace.length) {
    left += '<div class="muted" style="margin-top:8px">trace（最近 ' + ml.trace.length + ' 条）</div>' +
      ml.trace.map(e => '<div class="trace-item"><b>' + esc(e.role) + '</b><span>' +
        esc(e.action) + ' · ' + esc(e.status) + (e.attempt != null ? ' · a' + e.attempt : '') +
        '</span></div>').join('');
  }
  left += '</div>';

  let right = '<div class="card"><h3>单 Agent 对照</h3>';
  if (!sRuns.length) {
    right += '<div class="muted">未跑（--offline）或尚无结果。</div>';
  } else {
    right += '<div class="kv">' + sRuns.map(r => '<span class="pill ' + (r.passed ? 'ok' : 'bad') + '">r' +
      ((r.repeat_idx || 0) + 1) + ' ' + (r.passed ? '通过' : '未过') + ' · ' +
      esc(r.decision || r.error || '?') + '</span>').join(' ') + '</div>';
    const sl = d.single_latest || {};
    if (sl.reasons && sl.reasons.length) {
      right += '<div class="muted">未过原因（最近一次）：</div><ul style="margin:6px 0 10px;padding-left:18px;font-size:12.5px">' +
        sl.reasons.map(x => '<li>' + esc(x) + '</li>').join('') + '</ul>';
    }
    if (sl.tokens) {
      right += '<div class="kv"><span>tokens：' + (sl.tokens.prompt || 0) + '+' + (sl.tokens.completion || 0) +
        '</span><span>耗时：' + esc(sl.latency_ms) + ' ms</span><span>成本：¥' + esc(sl.cost_cny) + '</span></div>';
    }
    if (sl.raw) right += '<pre>' + esc(sl.raw) + '</pre>';
  }
  right += '</div>';

  let specBlock = '';
  if (d.spec) {
    specBlock = '<div class="card" style="margin-top:12px"><h3>冻结 spec.json（验收判据 / 粒度 / 回刷 / build 计划）</h3>' +
      '<pre>' + esc(JSON.stringify(d.spec, null, 2)) + '</pre></div>';
  }
  box.innerHTML = '<div class="cols">' + left + right + '</div>' + specBlock;
}

document.getElementById('refresh').addEventListener('click', loadAll);
document.getElementById('run-btn').addEventListener('click', async () => {
  const tid = document.getElementById('run-select').value;
  const btn = document.getElementById('run-btn');
  const st = document.getElementById('run-status');
  btn.disabled = true; st.textContent = '现场运行 ' + tid + ' 中（真实执行闭环）…';
  try {
    const res = await fetch('/api/run/' + encodeURIComponent(tid), {method: 'POST'}).then(r => r.json());
    if (!res.ok) { st.textContent = '失败：' + (res.error || ''); }
    else {
      const r = res.result || {};
      st.textContent = tid + '：' + (r.first_pass ? '一次通过' : (r.passed ? '通过' : '未通过')) +
        '（attempts=' + r.attempts_used + '，用 ' + r.latency_ms + ' ms）';
      await openDetail(tid);
    }
  } catch (e) { st.textContent = '请求失败：' + e; }
  btn.disabled = false;
});
loadAll();
</script>
</body>
</html>
"""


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
                        "tasks": 20})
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
                verbose: bool = False) -> ThreadingHTTPServer:
    """构造服务（测试可直接用 port=0 拿随机端口）。"""
    srv = ThreadingHTTPServer((host, int(port)), Handler)
    srv.cfg = {  # type: ignore[attr-defined]
        "report_path": Path(report_path) if report_path else DEFAULT_REPORT,
        "runs_dir": Path(runs_dir) if runs_dir else DEFAULT_RUNS,
        "specs_dir": Path(specs_dir) if specs_dir else DEFAULT_SPECS,
        "tests_dir": Path(tests_dir) if tests_dir else DEFAULT_TESTS,
        "single_dir": Path(single_dir) if single_dir else DEFAULT_SINGLE,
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
    ap.add_argument("--verbose", action="store_true")
    args = ap.parse_args(argv)
    srv = make_server(args.host, args.port, report_path=args.report, runs_dir=args.runs_dir,
                      specs_dir=args.specs_dir, tests_dir=args.tests_dir,
                      single_dir=args.single_dir, verbose=args.verbose)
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
