#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""项目一 阶段 8 · 一键评测门禁：20 条任务 ×3 跑批 + 单 Agent 同题对照 → 结果卡。

沿用项目二 `eval/gate.py` 的体例（把判据写死在代码里、数字来自同一份 JSON、哪项没自动核验照写），
但**结果卡与报告落 `build/devagent_gate_card.md` / `build/devagent_gate_report.json`**，
不覆盖项目二 `build/gate_card.md`——两个项目的分数不能混在一张卡上。

口径（2026-12-16 拍板，详见 `adquest.devagent.batch` 文档）：
  · 20 条任务 = 14 条单表（loop 闭环）+ C5 流程守卫 + D1–D5 出口
  · 「一次通过」= 冻结规格后 Developer→Tester→Reviewer 全程无打回、无人工改动任何产物文件，
    且 Tester 全部用例通过 + Reviewer 放行；C5 = 守卫全绿 + 反向自测；D = 出口与 expect 一致且不产 SQL
  · 人工干预只计开发链路异常介入（Analyst 澄清 / Reviewer 打回 / 转人工）；冻结例行确认不计；
    D 类预期出口不计
  · 单 Agent 对照：同生成档 qwen4-35b-a3b 一次 prompt 走完同一任务，输入给齐需求原文 + 冻结 spec
    + 语义层检索片段（+ 数据窗口）；**不给测试用例**；判分走与多 Agent 同一把尺子
  · 限制照写：多 Agent 侧当前是确定性规格驱动实现（不调 LLM），不是同模型换架构的纯对照

用法：
    uv run python eval/devagent_gate.py                 # 全套（多 Agent 20×3 + 单 Agent 20×3 真调模型）
    uv run python eval/devagent_gate.py --offline       # 只跑多 Agent 20×3，单 Agent 标「未自动核验」
    uv run python eval/devagent_gate.py --repeat 1      # 单次抽样（结果卡标注「抽样，不当成绩」）
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from adquest.devagent import batch  # noqa: E402
from adquest.generation import llm  # noqa: E402
from adquest.devagent.spec import analyst  # noqa: E402

BUILD = ROOT / "build"
SINGLE_MODEL = llm.PRIMARY_MODEL
INTERVENTIONS_MAX = 1.0   # 飞书《项目一》阶段 0 指标表：平均人工干预次数 ≤ 1.0
STABILITY_MIN = 0.90      # 沿用项目二 L3 稳定率门禁（×3 一致）


def _first_pass_min() -> float:
    """来源唯一：config/models.yaml 的 sql_generation.gates.exec_pass_rate_min。"""
    d = yaml.safe_load((ROOT / "config" / "models.yaml").read_text(encoding="utf-8")) or {}
    gates = ((d.get("roles") or {}).get("sql_generation") or {}).get("gates") or {}
    return float(gates.get("exec_pass_rate_min", 0.95))


def _ensure_prereqs(specs_dir: Path, tests_dir: Path) -> list[str]:
    """spec 必须已人工确认冻结（不代按确认）；缺了给重建命令，不静默代冻结。"""
    errs = []
    entries = analyst.load_tasks()
    for e in entries:
        tid = e["id"]
        if analyst.is_spec_task(e) and not (specs_dir / f"{tid}.json").exists():
            errs.append(f"缺冻结 spec：{specs_dir / (tid + '.json')}")
        if not (tests_dir / tid / "tests.yaml").exists():
            errs.append(f"缺 tests.yaml：{tests_dir / tid / 'tests.yaml'}")
    manifest = specs_dir / "manifest.json"
    if not errs and not manifest.exists():
        errs.append(f"缺冻结清单：{manifest}")
    if errs:
        errs.append("先跑：uv run python -m adquest.devagent.spec.analyst --freeze --confirm "
                    "--confirmed-by owner && uv run python -m adquest.devagent.tester --all-tests")
    return errs


def _cmp(val, op: str, th: float) -> bool:
    return isinstance(val, (int, float)) and (val >= th if op == ">=" else val <= th)


def _single_task_summary(runs: list[dict]) -> dict:
    by: dict[str, list[dict]] = {}
    for r in runs:
        by.setdefault(r["task_id"], []).append(r)
    out = {}
    for tid, rs in by.items():
        out[tid] = {
            "runs": len(rs),
            "passed_runs": sum(1 for r in rs if r.get("passed")),
            "all_passed": all(r.get("passed") for r in rs) if rs else False,
            "consistent": len({(r.get("passed"), r.get("decision")) for r in rs}) == 1,
            "tokens": {"prompt": sum(int((r.get("tokens") or {}).get("prompt", 0)) for r in rs),
                       "completion": sum(int((r.get("tokens") or {}).get("completion", 0))
                                         for r in rs)},
            "cost_cny": round(sum(float(r.get("cost_cny") or 0) for r in rs), 6),
            "avg_latency_ms": int(sum(int(r.get("latency_ms") or 0) for r in rs) / len(rs))
            if rs else 0,
        }
    return out


def _build_card(args, report: dict) -> str:
    rep = report
    lines = [
        "# 项目一 阶段 8 · 评测跑批与作品化结果卡",
        "",
        f"- 时间：{rep['at']}",
        f"- 命令：`{rep['command']}`",
        f"- 耗时：{rep['elapsed_s']} s",
        f"- 结论：**{rep['verdict']}**",
        f"- 样本：20 条任务（14 单表 + C5 流程守卫 + D1–D5 出口）×{rep['repeat']}"
        + ("（单次抽样，不当成绩）" if rep["repeat"] == 1 else ""),
        "",
        "## 口径",
        "",
        "- **一次通过**：规格冻结后 Developer→Tester→Reviewer 全程无打回、无人工改动任何产物文件，"
        "且 Tester 全部用例通过 + Reviewer 放行；C5 = 两条守卫全绿且反向自测生效；"
        "D = 出口与 expect 一致且不产出 SQL。",
        "- **人工干预次数**：只计开发链路异常介入（Analyst 反问澄清 / Reviewer 打回 / 转人工）；"
        "规格冻结的例行确认不计；D 类任务的预期出口不计（那是任务目标，不是流程异常）。",
        "- **自修一次成功率**：首轮未通过、第 2 轮（attempt 1）通过的比例；无首轮失败时报 N/A，不报 1.0。",
        "- **单 Agent 对照**：同生成档 `" + str(rep.get("model")) + "` 一次 prompt 走完同一任务，"
        "输入给齐需求原文 + 冻结 spec + 语义层检索片段（+ 数据窗口），**不给测试用例**；"
        "判分与多 Agent 同一把尺子（静态校验 → 沙箱执行 → Tester 既有 tests.yaml → Reviewer 七规则）。",
        "",
        "## 判据",
        "",
        "| 层 | 判据 | 实测 | 结果 |",
        "|-|-|-|-|",
    ]
    for layer, rule, val, ok in rep["checks"]:
        mark = "✅" if ok else ("⚠️" if "未自动核验" in str(val) else "❌")
        lines.append(f"| {layer} | {rule} | {val} | {mark} |")

    lines += ["", "## 20 条任务逐条（多 Agent / 单 Agent 同题）", "",
              "| 任务 | 类 | 多 Agent 一次通过 | 多 Agent 通过 | 单 Agent 通过 | 一致 | 说明 |",
              "|-|-|-|-|-|-|-|"]
    for t in rep["tasks"]:
        m = t["multi"]
        s = t.get("single")
        m_fp = f"{m['first_pass_runs']}/{m['runs']}" if m else "-"
        m_p = f"{m['passed_runs']}/{m['runs']}" if m else "-"
        s_p = f"{s['passed_runs']}/{s['runs']}" if s else "未跑"
        cons = "✅" if m and m["consistent"] else ("—" if not m else "❌")
        note = t.get("note") or ""
        lines.append(f"| {t['id']} | {t['category']}·{t['kind']} | {m_fp} | {m_p} | {s_p} "
                     f"| {cons} | {note} |")

    ms = rep.get("multi_summary") or {}
    ss = rep.get("single_summary")
    rp = rep["repeat"]
    repair_rate = (ms.get("repair") or {}).get("rate")
    if repair_rate is not None:
        repair_txt = (f"**{repair_rate}**（{(ms['repair'] or {}).get('repaired_first_try')}/"
                      f"{(ms['repair'] or {}).get('first_round_fail')}）")
    else:
        repair_txt = "**N/A**（首轮失败 0 次，分母 0 不报 1.0）"
    lines += ["", "## 关键数字", "",
              f"- 多 Agent（确定性规格驱动，不调 LLM）：运行级一次通过 **{ms.get('first_pass_rate')}**"
              f"（{ms.get('first_pass_runs')}/{ms.get('n_runs')}）；任务级 {rp} 次全一次通过 "
              f"**{ms.get('task_first_pass_rate')}**；通过率 **{ms.get('pass_rate')}**；"
              f"{rp} 次一致率 **{ms.get('stability')}**；平均人工干预 **{ms.get('avg_interventions')}**；"
              f"自修一次成功率 {repair_txt}",
              ]
    if ss:
        comp = rep.get("comparison") or {}
        lines += [f"- 单 Agent（{rep.get('model')}，真调模型，×{rp}）：一次通过 "
                  f"**{ss.get('first_pass_rate')}**（{ss.get('first_pass_runs')}/{ss.get('n_runs')}）；"
                  f"{rp} 次一致率 **{ss.get('stability')}**；tokens 输入 {ss['tokens']['prompt']} / "
                  f"输出 {ss['tokens']['completion']}；成本 **¥{ss.get('cost_cny')}**",
                  f"- 对照差值（多 Agent − 单 Agent，同题同输入）：**{comp.get('delta')}**"
                  f"（不预设阈值；差值即分工收益）"]
    else:
        lines += ["- 单 Agent 对照：**未跑（--offline）——标未自动核验，不算 PASS**"]

    lines += ["", "## 未自动核验与范围声明", ""]
    for item in rep.get("limits") or []:
        lines.append(f"- {item}")
    lines += ["",
              f"**未自动核验的 {rep['manual']} 项不算 PASS**：升级率要人工查日志；"
              "生产库口径要拿真实数据验。本结果卡与项目二 `build/gate_card.md` 分开，分数不混报。", ""]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="项目一阶段 8 一键门禁：20 条 ×3 跑批 + 单 Agent 对照")
    ap.add_argument("--repeat", type=int, default=3)
    ap.add_argument("--offline", action="store_true",
                    help="不调模型：只跑多 Agent 20 条 ×repeat；单 Agent 项标未自动核验")
    ap.add_argument("--runs-dir", default=None)
    ap.add_argument("--specs-dir", default=str(batch.DEFAULT_SPECS))
    ap.add_argument("--tests-dir", default=str(batch.DEFAULT_TESTS))
    ap.add_argument("--single-runs", default=None)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--card", default=str(BUILD / "devagent_gate_card.md"))
    ap.add_argument("--json", default=str(BUILD / "devagent_gate_report.json"))
    args = ap.parse_args(argv)

    specs_dir = Path(args.specs_dir)
    tests_dir = Path(args.tests_dir)
    if not specs_dir.is_absolute():
        specs_dir = ROOT / specs_dir
    if not tests_dir.is_absolute():
        tests_dir = ROOT / tests_dir
    prereq = _ensure_prereqs(specs_dir, tests_dir)
    if prereq:
        print("FAIL 前置缺件：")
        for e in prereq:
            print("  -", e)
        return 2

    BUILD.mkdir(exist_ok=True)
    t0 = time.time()
    repeat = args.repeat
    cmd = ("uv run python eval/devagent_gate.py"
           + (" --offline" if args.offline else "")
           + (f" --repeat {repeat}" if repeat != 3 else ""))
    print(f"=== 项目一阶段 8 门禁 · {time.strftime('%Y-%m-%d %H:%M')} · "
          f"{'仅多 Agent（离线）' if args.offline else f'repeat={repeat}（多 Agent + 单 Agent 真调模型）'} ===")

    entries = analyst.load_tasks()
    print("\n[1/2] 多 Agent：20 条 ×" + str(repeat), flush=True)
    multi = batch.run_multi_agent_batch(entries, repeat=repeat, runs_dir=args.runs_dir,
                                        specs_dir=specs_dir, tests_dir=tests_dir)
    ms = multi["summary"]

    single = None
    ss = None
    if not args.offline:
        print("\n[2/2] 单 Agent 对照：" + SINGLE_MODEL + " 20 条 ×" + str(repeat), flush=True)
        single = batch.run_single_agent_batch(entries, repeat=repeat, model=SINGLE_MODEL,
                                              specs_dir=specs_dir, tests_dir=tests_dir,
                                              single_runs=args.single_runs,
                                              max_workers=args.workers)
        ss = single["summary"]

    # ---------- 判据 ----------
    th_first = _first_pass_min()
    checks: list[tuple[str, str, str, bool]] = []
    fails = 0

    def gate(layer, rule, val, passed):
        nonlocal fails
        checks.append((layer, rule, val, bool(passed)))
        if not passed:
            fails += 1

    v = ms.get("first_pass_rate")
    gate("多 Agent", f"端到端一次通过率 ≥ {th_first}", f"{v:.4f}" if v is not None else "未跑",
         _cmp(v, ">=", th_first))
    gate("多 Agent", f"{repeat} 次结论一致率 ≥ {STABILITY_MIN}",
         f"{ms['stability']:.4f}" if ms.get("stability") is not None else "未跑",
         _cmp(ms.get("stability"), ">=", STABILITY_MIN))
    gate("多 Agent", f"平均人工干预次数 ≤ {INTERVENTIONS_MAX}（只计开发链路异常介入）",
         f"{ms['avg_interventions']:.4f}" if ms.get("avg_interventions") is not None else "未跑",
         _cmp(ms.get("avg_interventions"), "<=", INTERVENTIONS_MAX))
    rep_stats = ms.get("repair") or {}
    if rep_stats.get("first_round_fail"):
        gate("多 Agent", "自修一次成功率（基线后定，仅报数）",
             f"{rep_stats['rate']:.4f}（{rep_stats['repaired_first_try']}/"
             f"{rep_stats['first_round_fail']}）", True)
    else:
        gate("多 Agent", "自修一次成功率（基线后定，仅报数）",
             f"N/A（首轮失败 {rep_stats.get('first_round_fail', 0)} 次，分母 0 不报 1.0）", True)

    if ss is not None:
        comp = batch.compare(multi, single)
        gate("单 Agent 对照", "单 Agent 一次通过率（信息项，不设阈值）",
             f"{ss['first_pass_rate']:.4f}（{ss['first_pass_runs']}/{ss['n_runs']}）", True)
        gate("单 Agent 对照", "差值（多 Agent − 单 Agent，仅报不预设）",
             f"{comp['delta']:+.4f}" if comp.get("delta") is not None else "未跑", True)
        gate("单 Agent 对照", "单 Agent 成本（元）/ tokens（输入/输出）",
             f"¥{ss.get('cost_cny')} / {ss['tokens']['prompt']}+{ss['tokens']['completion']}", True)
        gate("单 Agent 对照", f"单 Agent {repeat} 次一致率（信息项）",
             f"{ss['stability']:.4f}" if ss.get("stability") is not None else "未跑", True)
    else:
        checks.append(("单 Agent 对照", "单 Agent 一次通过率",
                       "未自动核验（--offline 未调模型）", False))
        checks.append(("单 Agent 对照", "差值（多 Agent − 单 Agent）",
                       "未自动核验（--offline 未调模型）", False))

    # 未自动核验项（沿用项目二结论，不假装 PASS）
    checks.append(("边界", "升级率 < 20%",
                   "未自动核验（脚本未记录升级调用，需人工查日志）", False))
    checks.append(("边界", "真实库口径",
                   "未自动核验（合成数据；生产口径未验）", False))
    manual = sum(1 for c in checks if "未自动核验" in str(c[2]))
    verdict = ("PASS" if fails == 0 else f"FAIL（{fails} 项）") + f"，另有 {manual} 项未自动核验"

    limits = [
        "**非同模型纯架构对照**：多 Agent 侧当前是确定性规格驱动实现（Analyst/Developer/Tester/Reviewer "
        "用规则与模板产出，不调用 LLM）；单 Agent 侧真调 " + SINGLE_MODEL + " 一次生成。"
        "差值反映「规格冻结 + 校验闭环 + 分工检查点」相对「单次裸生成、无修复轮」的收益，不能读成同模型换架构。",
        "**单 Agent 判分仍用既有 tests.yaml**（不把用例喂给模型，只作为判分尺子）；"
        "C5 的单 Agent 判据为 decision=process_guard 且提到 loader / naming（关键词判据）。",
        "**样本为合成数据 + 反推任务集**（label: paraphrase）；业务方逐条确认前不升级为 real。",
    ]
    if args.offline:
        limits.insert(0, "本次 --offline 未调模型：单 Agent 对照未自动核验，不算 PASS。")
    if repeat == 1:
        limits.insert(0, "--repeat 1 是单次抽样，**不当成绩报**。")

    # ---------- 逐任务表 ----------
    tasks_rep = []
    single_task = _single_task_summary(single["runs"]) if single else {}
    for e in entries:
        tid = e["id"]
        m = (ms.get("tasks") or {}).get(tid) or {}
        s = single_task.get(tid)
        note = ""
        m_runs = [r for r in multi["runs"] if r["task_id"] == tid]
        if m_runs and m_runs[0]["kind"] == "process_guard":
            note = "守卫 " + " / ".join(f"{c['id'].split('.')[-1]}={'ok' if c['ok'] else 'fail'}"
                                       for c in (m_runs[0].get("checks") or []))
        elif m_runs and m_runs[0]["kind"] == "negative_route":
            r0 = m_runs[0]
            note = f"出口 {r0.get('route')}（expect={r0.get('expect')}，{r0.get('reason_code')}）"
        tasks_rep.append({
            "id": tid, "category": e.get("category"), "kind": batch.task_kind(e),
            "raw": e.get("raw"), "target_table": e.get("target_table"),
            "expect": e.get("expect"), "multi": m, "single": s, "note": note,
        })

    report = {
        "schema": "devagent.gate.v1",
        "at": time.strftime("%Y-%m-%d %H:%M"),
        "command": cmd,
        "offline": bool(args.offline),
        "repeat": repeat,
        "model": SINGLE_MODEL if single is not None else None,
        "elapsed_s": round(time.time() - t0, 1),
        "verdict": verdict,
        "fails": fails,
        "manual": manual,
        "checks": [list(c) for c in checks],
        "multi_summary": ms,
        "single_summary": ss,
        "comparison": batch.compare(multi, single) if single is not None else None,
        "tasks": tasks_rep,
        "runs": multi["runs"],
        "single_runs": (single["runs"] if single is not None else []),
        "limits": limits,
    }

    card = _build_card(args, report)
    card_path = Path(args.card)
    if not card_path.is_absolute():
        card_path = ROOT / card_path
    card_path.write_text(card, encoding="utf-8")
    json_path = Path(args.json)
    if not json_path.is_absolute():
        json_path = ROOT / json_path
    json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str),
                         encoding="utf-8")

    print("\n--- 判据 ---")
    for layer, rule, val, ok in checks:
        mark = "✅" if ok else ("⚠️" if "未自动核验" in str(val) else "❌")
        print(f"{mark} [{layer}] {rule}：{val}")
    print(f"\n结论：{verdict} · {report['elapsed_s']}s · 结果卡 {card_path}")
    return 1 if fails else 0


if __name__ == "__main__":
    raise SystemExit(main())
