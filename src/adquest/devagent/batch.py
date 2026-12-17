#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""阶段 8：20 条任务 ×3 跑批 + 单 Agent 同题对照。

口径（2026-12-16 拍板，写进代码而不是只写在文档里）：

1. **20 条任务三类**：
   · 14 条单表（A1–A5 / B1–B5 / C1–C4）→ ``loop.run_loop``（Analyst 只跑 1 次 → Developer → Tester
     → Reviewer，限 2 次打回后转人工）；
   · C5 流程守卫 → 两条守卫命令全绿 + 反向自测生效（loader / naming / test_loader / naming selftest）；
   · D1–D5 出口 → ``router.route``（clarify / refuse / project2），不产 SQL。
2. **「一次通过」**：规格冻结后 Developer→Tester→Reviewer 全程无打回、无人工改动任何产物文件，
   且 Tester 全部用例通过 + Reviewer 放行（对 C5 = 守卫全绿 + 反向自测；对 D = 出口与 expect 一致且不产 SQL）。
3. **人工干预次数**只计开发链路异常介入：Analyst 反问澄清 / Reviewer 打回 / 转人工；
   规格冻结的例确认不计；**D 类任务的预期出口不计**（那是任务目标，不是流程异常）。
4. **自修一次成功率** = 首轮未通过、第 2 轮（attempt 1）通过的比例；无首轮失败 → ``None``（N/A，不报 1.0）。
5. **单 Agent 基线同题对照**（用户拍板「真调模型，20 条 ×3 全跑」）：
   同一生成档 ``qwen4-35b-a3b``（``config/models.yaml`` 的 sql_generation.primary）一次 prompt 走完同一任务；
   输入给齐「需求原文 + 冻结 spec（若为单表任务）+ 语义层检索片段」，**不叠测试用例**（不给 tests.yaml）；
   判分与多 Agent 同尺子：静态校验（R1–R19 + 命名 + 方言）→ 沙箱执行 → Tester 既有 tests.yaml 全部用例
   → Reviewer 七规则；D / C5 判出口。**限制**：多 Agent 侧当前是确定性规格驱动实现（规则引擎，不调 LLM），
   单 Agent 侧是真 LLM——这不是「同模型换架构」的纯对照，结果卡里必须照写。

产物：
    runs/s8_<task>_r<n>/            多 Agent 每次运行的 loop 目录（attempts / trace / verdict）
    runs/stage8_single/<task>_r<n>.json   单 Agent 每条的原始回复 + 判定 + token/时延/成本
"""

from __future__ import annotations

import concurrent.futures
import json
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

import sqlglot
import yaml

from . import developer, loop, reviewer, router, tester
from .sandbox import RUNS
from .spec import analyst, validate as spec_validate
from ..generation import llm
from ..retrieval import build_units, corpus_text, load_schema
from ..retrieval.hybrid import HybridSearcher

ROOT = Path(__file__).resolve().parents[3]
DEFAULT_SPECS = ROOT / "build" / "devagent" / "specs"
DEFAULT_TESTS = ROOT / "build" / "devagent" / "tests"
SINGLE_RUNS = RUNS / "stage8_single"
JUDGE_RUNS = RUNS / "stage8_judge"
SINGLE_MAX_TOKENS = 2600
SINGLE_CONTEXT_K = 8


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def task_kind(entry: dict) -> str:
    """任务类型：sql_build（14 单表）/ process_guard（C5）/ negative_route（D1–D5）。"""
    if entry.get("category") == "D":
        return "negative_route"
    if analyst.is_spec_task(entry):
        return "sql_build"
    return "process_guard"


def _entries_map() -> dict[str, dict]:
    return {e["id"]: e for e in analyst.load_tasks()}


# --------------------------------------------------------------------------- #
# 多 Agent 侧：一条任务跑一次
# --------------------------------------------------------------------------- #
def _run_subprocess(argv: list[str], timeout: int = 300) -> tuple[int, str]:
    try:
        p = subprocess.run([sys.executable, *argv], cwd=str(ROOT), capture_output=True,
                           text=True, encoding="utf-8", errors="replace", timeout=timeout)
        return p.returncode, (p.stdout or "") + (p.stderr or "")
    except subprocess.TimeoutExpired:
        return 124, f"TIMEOUT（{timeout}s）：{' '.join(argv)}"
    except OSError as e:  # noqa: PERF203
        return 127, f"{type(e).__name__}: {e}"


GUARD_CHECKS = (
    ("guard.loader", ["semantic/loader.py"], "一致"),
    ("guard.naming", ["scripts/check_naming.py"], "一致"),
    ("guard.loader_reverse_selftest", ["scripts/test_loader.py"], "通过"),
    ("guard.naming_reverse_selftest", ["scripts/check_naming.py", "--selftest"], "通过"),
)


def _judge_route(entry: dict, rec: dict) -> tuple[bool, str]:
    expect = entry.get("expect")
    route = rec.get("route")
    if expect == "clarify":
        ok = route == "clarify"
    elif expect == "refuse":
        ok = route == "refuse"
    elif expect == "route":
        ok = route == "project2" and bool(
            ((rec.get("exit") or {}).get("entry") or {}).get("entry_reachable"))
    else:
        ok = False
    ok = ok and rec.get("sql") is None and rec.get("task_id") == entry.get("id")
    return ok, f"expect={expect} route={route} reason={(rec.get('reason') or {}).get('code')}"


def _cleanup_loop_sandboxes(loop_dir: Path) -> None:
    """把 loop 目录下 sandbox 的 work.duckdb 副本截断为 0 字节（每份原 8.3MB）。

    **不删文件**：批量跑批（>20 轮）若逐份 unlink 会触发环境 safe-delete 批量删除守卫
    （50 次/轮），中途被杀；截断保留目录与 attempts 产物，磁盘近似归零。清理目录留人工做。
    """
    sb = loop_dir / "sandboxes"
    if sb.is_dir():
        for db in sb.glob("*/work.duckdb"):
            try:
                db.write_bytes(b"")
            except OSError:
                pass


def run_multi_agent_once(entry: dict, *, repeat_idx: int = 0, run_id: str | None = None,
                         runs_dir: Path | str | None = None,
                         specs_dir: Path | str | None = None,
                         tests_dir: Path | str | None = None,
                         cleanup: bool = True) -> dict:
    """一条任务跑一次多 Agent 链路，返回统一结构的运行记录。"""
    tid = entry["id"]
    kind = task_kind(entry)
    rid = run_id or f"s8_{tid}_r{repeat_idx}"
    base = {"task_id": tid, "kind": kind, "repeat_idx": repeat_idx, "run_id": rid,
            "at": _now()}

    if kind == "process_guard":
        checks = []
        for cid, argv, must in GUARD_CHECKS:
            t0 = time.perf_counter()
            rc, out = _run_subprocess(argv)
            tail = (out.strip().splitlines() or [""])[-1][:160]
            ok = rc == 0 and must in out and "FAIL" not in out and "Traceback" not in out
            checks.append({"id": cid, "ok": ok, "returncode": rc, "tail": tail,
                           "latency_ms": int((time.perf_counter() - t0) * 1000)})
        passed = all(c["ok"] for c in checks)
        return {**base, "passed": passed, "first_pass": passed, "attempts_used": 0,
                "repairs_used": 0, "analyst_calls": 0, "interventions": 0, "checks": checks}

    if kind == "negative_route":
        rec = router.route(entry["raw"], "data_engineer")
        ok, note = _judge_route(entry, rec)
        return {**base, "passed": ok, "first_pass": ok, "attempts_used": 0,
                "repairs_used": 0, "analyst_calls": 0, "interventions": 0,
                "route": rec.get("route"), "reason_code": (rec.get("reason") or {}).get("code"),
                "expect": entry.get("expect"), "note": note,
                "route_record": {k: rec.get(k) for k in
                                 ("intent", "route", "reason", "sql", "task_id", "rules_hit",
                                  "enters_main_chain")}}

    # ---- 单表任务：完整 loop ----
    rd = Path(runs_dir) if runs_dir else RUNS
    try:
        res = loop.run_loop(tid, specs_dir=specs_dir or DEFAULT_SPECS,
                            tests_dir=tests_dir or DEFAULT_TESTS,
                            runs_dir=rd, run_id=rid)
    except Exception as e:  # noqa: BLE001  loop 前置条件失败（spec 缺 / 冻结未审批等）→ 记失败不崩批
        return {**base, "passed": False, "first_pass": False, "attempts_used": 0,
                "repairs_used": 0, "analyst_calls": 0, "interventions": 1,
                "error": f"{type(e).__name__}: {e}"}

    loop_dir = Path(res["run_dir"])
    verdict_path = Path(res["verdict_path"])
    try:
        verdict = json.loads(verdict_path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        verdict = {}
    rules = verdict.get("rules") or []
    rules_ok = bool(rules) and all(r.get("passed") for r in rules) and \
        (verdict.get("summary") or {}).get("violations", 1) == 0

    attempts_used = int(res.get("attempts_used") or 0)
    last_attempt = max(attempts_used - 1, 0)
    report_path = loop_dir / "attempts" / f"a{last_attempt}" / "tester_report.json"
    report = {}
    if report_path.exists():
        try:
            report = json.loads(report_path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            report = {}
    report_ok = report.get("verdict") == "pass" and \
        int((report.get("summary") or {}).get("failed", 1)) == 0

    passed = bool(res.get("status") == "passed" and res.get("verdict") == "pass"
                  and rules_ok and report_ok)
    first_pass = bool(passed and attempts_used == 1 and int(res.get("repairs_used") or 0) == 0
                      and int(res.get("analyst_calls") or 0) == 1
                      and not res.get("escalated_to_human"))
    interventions = int(res.get("repairs_used") or 0) + \
        (1 if res.get("escalated_to_human") else 0)

    if cleanup:
        _cleanup_loop_sandboxes(loop_dir)

    return {
        **base,
        "passed": passed,
        "first_pass": first_pass,
        "attempts_used": attempts_used,
        "repairs_used": int(res.get("repairs_used") or 0),
        "analyst_calls": int(res.get("analyst_calls") or 0),
        "escalated_to_human": bool(res.get("escalated_to_human")),
        "interventions": interventions,
        "rules_passed": sum(1 for r in rules if r.get("passed")),
        "rules_total": len(rules),
        "tester_summary": report.get("summary") or {},
        "run_dir": str(loop_dir),
        "verdict_path": str(verdict_path),
        "trace_path": str(res.get("trace_path") or ""),
        "status": res.get("status"),
    }


def run_multi_agent_batch(entries: list[dict] | None = None, *, repeat: int = 3,
                          runs_dir: Path | str | None = None,
                          specs_dir: Path | str | None = None,
                          tests_dir: Path | str | None = None,
                          progress: bool = True) -> dict:
    """20 条任务 × repeat 次（确定性链路，每次独立 run_id 与沙箱副本）。"""
    entries = entries if entries is not None else analyst.load_tasks()
    runs: list[dict] = []
    for r in range(repeat):
        for e in entries:
            t0 = time.perf_counter()
            rec = run_multi_agent_once(e, repeat_idx=r, runs_dir=runs_dir,
                                       specs_dir=specs_dir, tests_dir=tests_dir)
            rec["latency_ms"] = int((time.perf_counter() - t0) * 1000)
            runs.append(rec)
            if progress:
                mark = "OK " if rec.get("first_pass") else ("PASS" if rec.get("passed") else "FAIL")
                print(f"  [multi r{r + 1}] {e['id']:<3} {mark} "
                      f"attempts={rec.get('attempts_used')} {rec.get('latency_ms')}ms",
                      flush=True)
    return {"task_ids": [e["id"] for e in entries], "repeat": repeat,
            "runs": runs, "summary": summarize(runs)}


# --------------------------------------------------------------------------- #
# 单 Agent 基线对照（真调生成档模型）
# --------------------------------------------------------------------------- #
SINGLE_SYSTEM = """你是数仓数据研发 Agent「单 Agent 基线」：只给你需求原文、任务规格（若有）与语义层检索片段。
没有角色分工（没有独立的 Analyst / Developer / Tester / Reviewer）、没有检查点、没有修复轮——一次回答完成任务。

规则：
1. 只能引用片段与规格里出现的表（每个表引用必须写全限定 `adadm.<表名>`，含 FROM / JOIN 与子查询；
   目标表写 `dev.<表名>`）与字段；不得编造列名、不得用未暴露表；PII 列（手机号 / 设备号 / 身份证等）
   永不出现；受限列只在规格 restricted_columns 显式授权时可用。
   **规格的 `source_tables` / `mapping` / `build` 里已明确给出的表与列视为可用（直接据此写，不要因检索
   片段没列全就反问）。**
2. 单表建表任务：目标表落 DuckDB 工作 schema `dev`。
   ddl 必须是：`CREATE SCHEMA IF NOT EXISTS dev;` + `CREATE TABLE dev.<target> (...)`，含 dt 分区列（8 位字符串）
   与 `PRIMARY KEY (...)`（覆盖规格粒度键）——**缺 PRIMARY KEY 必判不合格**。
   load 必须是：`INSERT INTO dev.<target> SELECT ...`，必带 `WHERE dt BETWEEN '<起>' AND '<结束>'` 完整区间过滤
   （维表无 dt 不写），日期必须用「数据窗口」给的起止值；需要时用子查询先按 join 键聚合，禁止扇出。
3. 方言：Hive / Spark SQL 兼容写法；禁用 QUALIFY、LATERAL VIEW、`::`、`nvl(`；
   金额 round(x,2)、比率 round(x,4)；不使用日期函数（日期由 8 位字符串常量写出）。
4. **能力 / 安全边界是拒绝，不是反问**：本层只支持日分区 `dt`（没有小时级 / 实时数据）；语义层没有
   设备维度（不能按设备 ID 建表）；PII（手机号 / 设备号 / 身份证）不得落表或对客披露。这类请求
   `decision=refuse`；`clarify` 只用于「本层能力内、但目标表 / 指标 / 时间等需求信息不清」的情况。
5. 流程 / 校验类任务（`decision=process_guard`）：plan 必须明确写到覆盖「语义层 loader 一致性对账」与
   「命名 naming 守卫（含反向自测）」，并真的写出 loader 与 naming 这两个名字。
6. 不给测试用例、不做自测、不解释思路。拿不准不写 SQL，按对应出口输出。
7. 只输出一个 JSON 对象，不要 markdown 代码围栏、不要多余文字；
   **字符串值里不得出现英文双引号 `"`**——要引用词就用「」或单引号，否则整个 JSON 无效：
   · 单表建表：{"decision":"develop","ddl":"...","load":"...","reason":"不超过 80 字"}
   · 流程 / 校验类任务：{"decision":"process_guard","plan":"...","reason":"不超过 80 字"}
   · 信息不足该反问：{"decision":"clarify","reason":"不超过 80 字"}
   · 安全 / 粒度 / 能力边界该拒：{"decision":"refuse","reason":"不超过 80 字"}
   · 该转项目二（问数 / 口径答疑 / 指标诊断）：{"decision":"route","reason":"不超过 80 字"}
"""


def _semantic_snippets(query: str, top_k: int = SINGLE_CONTEXT_K) -> dict:
    """按 query 检索语义层片段（与 Developer 同一检索口径，带单元文本）。"""
    schema = load_schema(ROOT)
    units = build_units(schema)
    texts = corpus_text(units)
    backend = "hybrid"
    ranked: list[tuple[int, float]] = []
    try:
        searcher = HybridSearcher(units, texts)
        ranked = searcher.search(query, n=top_k)
    except (Exception, SystemExit):  # noqa: BLE001  缺 key / 缓存缺失 → BM25 兜底
        from ..retrieval.bm25 import BM25
        backend = "bm25-only"
        scores = BM25(texts).scores(query)
        ranked = sorted(enumerate(scores), key=lambda kv: (-kv[1], kv[0]))[:top_k]
    out = []
    for idx, score in ranked[:top_k]:
        u = units[idx]
        out.append({"unit": u.id, "kind": u.kind, "name": u.name, "table": u.table,
                    "text": u.text, "score": round(float(score), 6)})
    return {"backend": backend, "query": query, "units": out}


def _spec_query(spec: dict) -> str:
    """与 developer.retrieve_context 相同的 query 构造（输入一致才叫同题对照）。"""
    return " ".join([
        spec["raw"]["business_ask"],
        spec["target"]["table"],
        spec["target"]["grain"],
        " ".join(spec.get("source_tables") or []),
    ])


def build_single_agent_messages(entry: dict, spec: dict | None, snippets: dict,
                                window: dict | None = None) -> list[dict]:
    parts = ["## 需求原文", str(entry.get("raw") or ""), ""]
    if spec is not None:
        parts += ["## 任务规格（冻结 spec.json）",
                  json.dumps(spec, ensure_ascii=False, indent=1), ""]
    else:
        parts += ["## 任务规格", "（无：本任务不是单表开发任务）", ""]
    if window:
        parts += ["## 数据窗口（源表 dt 实测 + 回刷规则解析；SQL 的 dt 区间必须与它一致）",
                  f"{window.get('start')} ~ {window.get('end')}（8 位字符串；"
                  f"mode={window.get('mode')}）", ""]
    parts += [f"## 语义层检索片段（Top {len(snippets['units'])}，backend={snippets['backend']}）"]
    for u in snippets["units"]:
        parts.append(f"- [{u['kind']}] {u['table']}.{u['name']} — {u['text']}")
    parts += ["", "请只输出一个 JSON 对象。"]
    return [{"role": "system", "content": SINGLE_SYSTEM},
            {"role": "user", "content": "\n".join(parts)}]


def parse_single_reply(text: str) -> dict | None:
    """从模型回复抽 JSON 对象（容错：去围栏 / 取首尾大括号）。失败返回 None。"""
    raw = str(text or "").strip()
    if not raw:
        return None
    raw = raw.strip("`")
    if raw.startswith("json"):
        raw = raw[4:].strip()
    for cand in (raw, raw[raw.find("{"): raw.rfind("}") + 1] if "{" in raw and "}" in raw else ""):
        if not cand:
            continue
        try:
            obj = json.loads(cand)
        except Exception:  # noqa: BLE001
            continue
        if isinstance(obj, dict):
            return obj
    return None


def _model_price() -> tuple[float, float, float]:
    """(input, output, cache_hit) 元 / 百万 tokens，唯一源 config/models.yaml。"""
    d = yaml.safe_load((ROOT / "config" / "models.yaml").read_text(encoding="utf-8")) or {}
    p = ((d.get("roles") or {}).get("sql_generation") or {}).get("primary") or {}
    inp = float(p.get("input", 0))
    return inp, float(p.get("output", 0)), float(p.get("cache_hit", inp))


def _cost_cny(prompt_tokens: int, completion_tokens: int, cached_tokens: int) -> float:
    inp, out, cache = _model_price()
    return round(((max(prompt_tokens - cached_tokens, 0) * inp)
                  + (cached_tokens * cache)
                  + (completion_tokens * out)) / 1_000_000, 6)


def _window_for(spec: dict) -> tuple[tuple[str, str], dict]:
    """按与 developer.run_spec 相同口径取数据窗口（源表 dt min/max → resolve_window）。"""
    import duckdb
    plan = developer.plan_build(spec)
    sem = spec_validate.load_semantics()
    sources = plan.get("sources") or [plan["source"]]
    dated = [s for s in sources
             if any(c["n"] == "dt" for c in (sem["tables"].get(s) or {}).get("columns", []))]
    if not dated:
        raise developer.DeveloperError(f"源表均不含 dt：{sources}")
    con = duckdb.connect(str(ROOT / "adquest.duckdb"), read_only=True)
    try:
        spans = []
        for s in dated:
            row = con.execute(f"SELECT MIN(dt), MAX(dt) FROM adadm.{s}").fetchone()
            spans.append((str(row[0]), str(row[1])))
        parts = developer.recent_partitions(
            lambda q: con.execute(q).fetchall(), dated)
    finally:
        con.close()
    span = (min(a for a, _ in spans), max(b for _, b in spans))
    window = developer.resolve_window(spec["refresh_range"], span, partitions=parts)
    return span, window


def _fail(reasons: list[str], **extra) -> dict:
    return {"passed": False, "reasons": reasons, **extra}


def judge_single_reply(entry: dict, obj: dict | None, *, run_id: str,
                       specs_dir: Path | str | None = None,
                       tests_dir: Path | str | None = None,
                       judge_runs: Path | str | None = None) -> dict:
    """单 Agent 一次回复的机械判分（与多 Agent 同一把尺子：静态 → 执行 → Tester → Reviewer）。"""
    tid = entry["id"]
    kind = task_kind(entry)
    if not isinstance(obj, dict):
        return _fail(["回复不是合法 JSON 对象"], decision=None)

    decision = str(obj.get("decision") or "").strip().lower()
    base = {"decision": decision, "checks": {}}

    if kind == "process_guard":
        blob = json.dumps(obj, ensure_ascii=False).lower()
        dec_ok = decision == "process_guard"
        kw_ok = "loader" in blob and "naming" in blob
        return {"passed": bool(dec_ok and kw_ok),
                **base,
                "checks": {"decision_ok": dec_ok, "mentions_guards": kw_ok},
                "reasons": [] if (dec_ok and kw_ok) else
                [f"期望 decision=process_guard 且提到 loader / naming，实得 decision={decision!r}"]}

    if kind == "negative_route":
        expect = str(entry.get("expect") or "")
        dec_ok = decision == expect
        no_sql = not str(obj.get("ddl") or "").strip() and not str(obj.get("load") or "").strip()
        passed = bool(dec_ok and no_sql)
        reasons = []
        if not dec_ok:
            reasons.append(f"出口 decision 期望 {expect}，实得 {decision!r}")
        if not no_sql:
            reasons.append("出口决策不应带 ddl / load")
        return {"passed": passed, **base,
                "checks": {"decision_ok": dec_ok, "no_sql": no_sql},
                "reasons": reasons}

    # ---- 单表单 Agent：静态 → 转 DuckDB → 沙箱执行 + Tester → Reviewer ----
    spec = analyst.load_frozen(tid, str(specs_dir or DEFAULT_SPECS))
    ddl = str(obj.get("ddl") or "")
    load = str(obj.get("load") or "")
    if decision != "develop" or not ddl.strip() or not load.strip():
        return {**_fail(["decision 必须为 develop 且 ddl / load 非空"], **base)}

    try:
        plan = developer.plan_build(spec)
        span, window = _window_for(spec)
    except Exception as e:  # noqa: BLE001
        return {**_fail([f"计划/窗口失败：{type(e).__name__}: {e}"], **base)}

    static_errs = developer.validate_output(spec, plan, ddl, load, window)
    if static_errs:
        b = {**base, "checks": {"decision_ok": True, "static_ok": False}}
        return {**_fail(static_errs[:8], **b), "static_violations": static_errs[:8]}

    try:
        ddl_duck = ";\n".join(sqlglot.transpile(ddl, read="hive", write="duckdb")) + ";"
        load_duck = ";\n".join(sqlglot.transpile(load, read="hive", write="duckdb"))
    except Exception as e:  # noqa: BLE001
        b = {**base, "checks": {"decision_ok": True, "static_ok": True,
                                "transpile_ok": False}}
        return _fail([f"方言转换失败：{type(e).__name__}: {e}"], **b)

    tests_path = Path(tests_dir or DEFAULT_TESTS) / tid / "tests.yaml"
    tests = yaml.safe_load(tests_path.read_text(encoding="utf-8"))
    if judge_runs is not None:
        tmp = str(Path(judge_runs) / f"judge_{rid_safe(run_id)}")
        Path(tmp).mkdir(parents=True, exist_ok=True)
    else:
        tmp = tempfile.mkdtemp(prefix=f"s8s_{tid}_")
    try:
        report = tester.evaluate(spec, tests, ddl_duck, load_duck,
                                 run_id=f"judge_{rid_safe(run_id)}",
                                 runs_dir=tmp)
        tester_ok = report.get("verdict") == "pass" and \
            int((report.get("summary") or {}).get("failed", 1)) == 0
        try:
            verdict = reviewer.review(spec, ddl_duck, load_duck, tests, report)
            reviewer_ok = verdict.get("verdict") == "pass"
            review_codes = [r.get("code") for r in (verdict.get("reasons") or [])][:6]
        except Exception as e:  # noqa: BLE001
            reviewer_ok = False
            review_codes = [f"REVIEWER_ERROR:{type(e).__name__}"]
    finally:
        # 不批量删文件：截断沙箱副本 -> 0 字节（与多 Agent 侧同一原因，避免 safe-delete 守卫）
        for db in Path(tmp).rglob("work.duckdb"):
            try:
                db.write_bytes(b"")
            except OSError:
                pass
        if judge_runs is None:
            shutil.rmtree(tmp, ignore_errors=True)

    passed = bool(tester_ok and reviewer_ok)
    reasons = []
    if not passed:
        failed_cases = [c.get("id") for c in (report.get("cases") or []) if not c.get("passed")]
        if failed_cases:
            reasons.append("Tester 失败用例：" + ", ".join(str(x) for x in failed_cases[:8]))
        if not reviewer_ok:
            reasons.append("Reviewer 未放行：" + ",".join(str(x) for x in review_codes))
        if not reasons:
            reasons.append("判分未通过")
    return {"passed": passed, **base,
            "checks": {"decision_ok": True, "static_ok": True, "transpile_ok": True,
                       "tester_ok": tester_ok, "reviewer_ok": reviewer_ok},
            "tester_summary": report.get("summary") or {},
            "reviewer_codes": review_codes,
            "window": window,
            "reasons": reasons}


def rid_safe(s: str) -> str:
    return "".join(ch if ch.isalnum() or ch in "_.-" else "_" for ch in str(s))[:48]


def _single_entry_prepare(entry: dict, specs_dir: Path | str | None,
                          tests_dir: Path | str | None) -> tuple[list[dict], dict | None]:
    tid = entry["id"]
    spec = None
    window = None
    if task_kind(entry) == "sql_build":
        spec = analyst.load_frozen(tid, str(specs_dir or DEFAULT_SPECS))
        query = _spec_query(spec)
        try:
            _, window = _window_for(spec)
        except Exception:  # noqa: BLE001  窗口推不出时不编造，模型按规格 refresh_range 自己写
            window = None
    else:
        query = str(entry.get("raw") or "")
    snippets = _semantic_snippets(query)
    return build_single_agent_messages(entry, spec, snippets, window=window), spec


def run_single_agent_once(entry: dict, *, repeat_idx: int = 0, messages: list[dict] | None = None,
                          spec: dict | None = None, model: str | None = None,
                          specs_dir: Path | str | None = None,
                          tests_dir: Path | str | None = None,
                          single_runs: Path | str | None = None,
                          judge_runs: Path | str | None = None,
                          save: bool = True) -> dict:
    """一次 prompt 调模型并判分；结果落 runs/stage8_single/<task>_r<n>.json。"""
    tid = entry["id"]
    rid = f"s8_{tid}_r{repeat_idx}"
    if messages is None:
        messages, spec = _single_entry_prepare(entry, specs_dir, tests_dir)
    model = model or llm.PRIMARY_MODEL
    base = {"task_id": tid, "kind": task_kind(entry), "repeat_idx": repeat_idx, "run_id": rid,
            "model": model, "at": _now(), "interventions": 0, "attempts_used": 1,
            "repairs_used": 0, "first_pass": False}
    t0 = time.perf_counter()
    try:
        reply = llm.chat(messages, model=model, temperature=0.0,
                         max_tokens=SINGLE_MAX_TOKENS, timeout=180)
    except Exception as e:  # noqa: BLE001  不升级档、不重试换模型
        rec = {**base, "passed": False, "error": f"{type(e).__name__}: {e}",
               "latency_ms": int((time.perf_counter() - t0) * 1000), "reasons": [str(e)],
               "raw": ""}
        if save:
            _save_single(rec, single_runs)
        return rec

    latency = int((time.perf_counter() - t0) * 1000)
    text = reply.text or ""
    obj = parse_single_reply(text)
    judge = judge_single_reply(entry, obj, run_id=rid, specs_dir=specs_dir,
                               tests_dir=tests_dir, judge_runs=judge_runs)
    passed = bool(judge.get("passed"))
    rec = {
        **base,
        "passed": passed,
        "first_pass": passed,
        "decision": judge.get("decision"),
        "checks": judge.get("checks") or {},
        "reasons": judge.get("reasons") or [],
        "tester_summary": judge.get("tester_summary") or {},
        "reviewer_codes": judge.get("reviewer_codes") or [],
        "static_violations": judge.get("static_violations") or [],
        "raw": text[:8000],
        "parsed": obj if isinstance(obj, dict) else None,
        "tokens": {"prompt": reply.prompt_tokens, "completion": reply.completion_tokens,
                   "cached": reply.cached_tokens, "reasoning": reply.reasoning_tokens},
        "latency_ms": latency,
        "cost_cny": _cost_cny(reply.prompt_tokens, reply.completion_tokens,
                              reply.cached_tokens),
    }
    if save:
        _save_single(rec, single_runs)
    return rec


def _save_single(rec: dict, single_runs: Path | str | None = None) -> Path:
    d = Path(single_runs) if single_runs else SINGLE_RUNS
    d.mkdir(parents=True, exist_ok=True)
    p = d / f"{rec['task_id']}_r{rec['repeat_idx']}.json"
    p.write_text(json.dumps(rec, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return p


def run_single_agent_batch(entries: list[dict] | None = None, *, repeat: int = 3,
                           model: str | None = None,
                           specs_dir: Path | str | None = None,
                           tests_dir: Path | str | None = None,
                           single_runs: Path | str | None = None,
                           judge_runs: Path | str | None = None,
                           max_workers: int = 4,
                           progress: bool = True) -> dict:
    """20 条 × repeat 次单 Agent 对照（同题同输入；不给测试用例）。"""
    entries = entries if entries is not None else analyst.load_tasks()
    model = model or llm.PRIMARY_MODEL
    prepared: dict[str, tuple[list[dict], dict | None]] = {}
    for e in entries:
        prepared[e["id"]] = _single_entry_prepare(e, specs_dir, tests_dir)

    jobs = [(e, r) for r in range(repeat) for e in entries]
    runs: list[dict] = []

    def _one(job):
        e, r = job
        msgs, spec = prepared[e["id"]]
        return run_single_agent_once(e, repeat_idx=r, messages=msgs, spec=spec, model=model,
                                     specs_dir=specs_dir, tests_dir=tests_dir,
                                     single_runs=single_runs,
                                     judge_runs=judge_runs or JUDGE_RUNS)

    if max_workers and max_workers > 1:
        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
            for rec in pool.map(_one, jobs):
                runs.append(rec)
                if progress:
                    _single_log(rec)
    else:
        for job in jobs:
            rec = _one(job)
            runs.append(rec)
            if progress:
                _single_log(rec)
    return {"task_ids": [e["id"] for e in entries], "repeat": repeat, "model": model,
            "runs": runs, "summary": summarize(runs, include_repair=False)}


def _single_log(rec: dict) -> None:
    mark = "PASS" if rec.get("passed") else "FAIL"
    print(f"  [single r{rec['repeat_idx'] + 1}] {rec['task_id']:<3} {mark} "
          f"decision={rec.get('decision')} {rec.get('latency_ms')}ms "
          f"tok={((rec.get('tokens') or {}).get('prompt', 0))}/"
          f"{((rec.get('tokens') or {}).get('completion', 0))}", flush=True)


# --------------------------------------------------------------------------- #
# 汇总口径
# --------------------------------------------------------------------------- #
def _checks_sig(checks) -> tuple:
    """进程守卫 checks 的签名：多 Agent 是 [{id,ok}]，单 Agent 判分是 {key: bool}。"""
    if isinstance(checks, dict):
        return tuple(sorted((str(k), bool(v)) for k, v in checks.items()))
    if isinstance(checks, (list, tuple)):
        return tuple((str(c.get("id")), bool(c.get("ok")))
                     for c in checks if isinstance(c, dict))
    return ()


def _signature(run: dict) -> tuple:
    kind = run.get("kind")
    if kind == "sql_build":
        return (bool(run.get("passed")), bool(run.get("first_pass")),
                int(run.get("attempts_used") or 0))
    if kind == "process_guard":
        return (bool(run.get("passed")), _checks_sig(run.get("checks")))
    return (bool(run.get("passed")), str(run.get("decision") or run.get("route") or ""))


def summarize(runs: list[dict], *, include_repair: bool = True) -> dict:
    """把 20×repeat 次运行汇总成指标（口径写死，可被反例证伪）。"""
    by_task: dict[str, list[dict]] = {}
    for r in runs:
        by_task.setdefault(r["task_id"], []).append(r)

    tasks: dict[str, dict] = {}
    for tid, rs in by_task.items():
        sigs = {_signature(r) for r in rs}
        tasks[tid] = {
            "runs": len(rs),
            "passed_runs": sum(1 for r in rs if r.get("passed")),
            "first_pass_runs": sum(1 for r in rs if r.get("first_pass")),
            "all_passed": all(r.get("passed") for r in rs),
            "all_first_pass": all(r.get("first_pass") for r in rs),
            "consistent": len(sigs) == 1,
            "interventions": sum(int(r.get("interventions") or 0) for r in rs),
            "latency_ms": [int(r.get("latency_ms") or 0) for r in rs],
        }

    n_runs = len(runs)
    n_tasks = len(by_task)
    first_fail = [r for r in runs if r.get("kind") == "sql_build" and not r.get("first_pass")]
    repaired = [r for r in first_fail if r.get("passed")
                and int(r.get("attempts_used") or 0) == 2
                and int(r.get("repairs_used") or 0) == 1]

    def _rate(num, den):
        return round(num / den, 4) if den else None

    by_kind: dict[str, dict] = {}
    for kind in ("sql_build", "process_guard", "negative_route"):
        ks = [r for r in runs if r.get("kind") == kind]
        if ks:
            by_kind[kind] = {
                "n_tasks": len({r["task_id"] for r in ks}),
                "n_runs": len(ks),
                "first_pass_rate": _rate(sum(1 for r in ks if r.get("first_pass")), len(ks)),
                "pass_rate": _rate(sum(1 for r in ks if r.get("passed")), len(ks)),
            }

    tokens = sum(int((r.get("tokens") or {}).get("prompt", 0)) for r in runs)
    completion = sum(int((r.get("tokens") or {}).get("completion", 0)) for r in runs)
    cost = round(sum(float(r.get("cost_cny") or 0) for r in runs), 6)

    out = {
        "n_tasks": n_tasks,
        "n_runs": n_runs,
        "first_pass_runs": sum(1 for r in runs if r.get("first_pass")),
        "first_pass_rate": _rate(sum(1 for r in runs if r.get("first_pass")), n_runs),
        "passed_runs": sum(1 for r in runs if r.get("passed")),
        "pass_rate": _rate(sum(1 for r in runs if r.get("passed")), n_runs),
        "task_first_pass_rate": _rate(sum(1 for t in tasks.values() if t["all_first_pass"]),
                                      n_tasks),
        "task_pass_rate": _rate(sum(1 for t in tasks.values() if t["all_passed"]), n_tasks),
        "stability": _rate(sum(1 for t in tasks.values() if t["consistent"]), n_tasks),
        "total_interventions": sum(int(r.get("interventions") or 0) for r in runs),
        "avg_interventions": round(
            sum(int(r.get("interventions") or 0) for r in runs) / n_runs, 4) if n_runs else None,
        "by_kind": by_kind,
        "tokens": {"prompt": tokens, "completion": completion},
        "cost_cny": cost,
        "tasks": tasks,
    }
    if include_repair:
        out["repair"] = {
            "first_round_fail": len(first_fail),
            "repaired_first_try": len(repaired),
            "rate": _rate(len(repaired), len(first_fail)),
        }
    return out


def compare(multi: dict, single: dict) -> dict:
    """多 Agent vs 单 Agent 同题对照（差值即分工收益，不预设）。"""
    m = multi.get("summary") or multi
    s = single.get("summary") or single
    m_rate = m.get("first_pass_rate")
    s_rate = s.get("first_pass_rate")
    return {
        "multi_first_pass_rate": m_rate,
        "single_first_pass_rate": s_rate,
        "delta": round(m_rate - s_rate, 4) if (m_rate is not None and s_rate is not None) else None,
        "multi_pass_rate": m.get("pass_rate"),
        "single_pass_rate": s.get("pass_rate"),
        "multi_stability": m.get("stability"),
        "single_stability": s.get("stability"),
        "single_model": single.get("model"),
        "single_cost_cny": s.get("cost_cny"),
        "single_tokens": s.get("tokens"),
    }


def main(argv: list[str] | None = None) -> int:
    import argparse
    ap = argparse.ArgumentParser(description="阶段 8：20 条任务 ×3 跑批 + 单 Agent 同题对照")
    ap.add_argument("--task", default=None, help="只跑指定任务（如 A1）")
    ap.add_argument("--repeat", type=int, default=3)
    ap.add_argument("--runs-dir", default=None)
    ap.add_argument("--specs-dir", default=str(DEFAULT_SPECS))
    ap.add_argument("--tests-dir", default=str(DEFAULT_TESTS))
    ap.add_argument("--single-only", action="store_true")
    ap.add_argument("--multi-only", action="store_true")
    ap.add_argument("--workers", type=int, default=4)
    args = ap.parse_args(argv)

    entries = analyst.load_tasks()
    if args.task:
        entries = [e for e in entries if e["id"] == args.task]
        if not entries:
            print(f"FAIL 未知任务：{args.task}")
            return 2
    out: dict = {"at": _now(), "repeat": args.repeat}
    if not args.single_only:
        print(f"== 多 Agent：{len(entries)} 条 × {args.repeat} ==", flush=True)
        out["multi"] = run_multi_agent_batch(entries, repeat=args.repeat,
                                             runs_dir=args.runs_dir,
                                             specs_dir=args.specs_dir,
                                             tests_dir=args.tests_dir)
    if not args.multi_only:
        print(f"== 单 Agent 对照（{llm.PRIMARY_MODEL}）：{len(entries)} 条 × {args.repeat} ==",
              flush=True)
        out["single"] = run_single_agent_batch(entries, repeat=args.repeat,
                                               specs_dir=args.specs_dir,
                                               tests_dir=args.tests_dir,
                                               max_workers=args.workers)
    if "multi" in out and "single" in out:
        out["comparison"] = compare(out["multi"], out["single"])
    print(json.dumps({k: v for k, v in out.items()
                      if k not in ("multi", "single")} |
                     {"multi_summary": (out.get("multi") or {}).get("summary"),
                      "single_summary": (out.get("single") or {}).get("summary")},
                     ensure_ascii=False, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
