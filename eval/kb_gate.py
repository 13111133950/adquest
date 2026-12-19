#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""知识库路径一键门禁（项目二 · 阶段 7 / 融合收尾）。

一条命令跑完「离线自测 → 检索基线 → 生成与引用 → 忠实度裁判 → 题集披露」，
把判据、实测、未核验项写进同一张结果卡 `build/kb_gate_card.md`。

## 分层的理由（与取数路径 `eval/gate.py` 同一套纪律）

  离线自测   不调模型、不花钱，守「判据本身有没有被反例证伪」
              （切块 / 引用闸 / 裁决 / 权限 / 增量 / 题集 / 裁判）
  T1 检索    kb_recall.py：Recall@5 / MRR（阈值读 config/models.yaml）
  T2 生成    kb_generate.py：引用命中、假引用率、拒答正确率（调模型）
  T3 忠实度  kb_judge.py：异族裁判 × 换序双判（调模型）
  披露       题源 synthetic 占比、人工抽检 kappa

## 哪些只报不自动判

  · 人工抽检 kappa：**报告制**（`human_kappa_mode: report`）。它判不出东西——
    人工全判同一个值时 kappa 必然退化到 0 或 ±1，双方全判 True 时 kappa=AC1=一致率=1.0
    又没有区分度；退化来自边际分布、不来自样本量，加样本也解决不了。故只报数 + 披露原因。
    结果卡第四列用 📋 区分「报告」与 ✅/❌/⚠️。
  · synthetic 占比 >40%：按计划「不得对外宣称准确率」——这是披露限制，
    不把工程门禁判 FAIL，但会在结果卡顶部单独写出来。

用法：
    uv run python eval/kb_gate.py                  # 全套（调模型，约几分钟）
    uv run python eval/kb_gate.py --offline        # 只跑离线自测（几十秒）
    uv run python eval/kb_gate.py --reuse          # 不重跑模型脚本，只重判已有 JSON
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path

import yaml

from adquest.kb.judge import summarize_judgments

ROOT = Path(__file__).resolve().parents[1]
BUILD = ROOT / "build"
PY = sys.executable

# 离线 KB 自测（全部不联网）：顺序即卡片的行顺序
KB_OFFLINE = [
    ("切块结构", "eval/test_chunk.py"),
    ("答案出口/三道闸", "eval/test_kb_answer.py"),
    ("冲突裁决", "eval/test_kb_arbitrate.py"),
    ("权限/审计", "eval/test_kb_acl.py"),
    ("增量索引", "eval/test_kb_incr.py"),
    ("题集质量", "eval/test_kb_queries.py"),
    ("忠实度裁判", "eval/test_kb_judge.py"),
    # 守「判据本身」：人工项是报告制也要能被反例证伪（gate 模式照样判红）。
    ("门禁判据(人工项)", "eval/test_kb_gate.py"),
    ("引用上标(前端)", "eval/test_kb_ui.py"),
    ("分流 doc 出口", "eval/test_router_doc.py"),
]


def _run(label: str, args: list[str], timeout: int = 1800) -> tuple[bool, str, float]:
    t0 = time.time()
    print(f"  · {label} ... ", end="", flush=True)
    try:
        p = subprocess.run([PY, *args], cwd=ROOT, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=timeout)
    except subprocess.TimeoutExpired:
        print(f"超时（{timeout}s）")
        return False, "TIMEOUT", time.time() - t0
    out = (p.stdout or "") + (p.stderr or "")
    bad = ("FAIL" in out or "不符合预期" in out
           or "Traceback (most recent call last)" in out or p.returncode != 0)
    print(f"{'OK' if not bad else 'FAIL'} ({time.time() - t0:.0f}s)")
    if bad:
        print("    " + "\n    ".join(out.strip().splitlines()[-6:]))
    return not bad, out, time.time() - t0


def _load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def _cmp(a, op, b) -> bool:
    return a >= b if op == ">=" else a <= b


def _thresholds() -> dict:
    kg = (yaml.safe_load((ROOT / "config" / "kb_gates.yaml").read_text(encoding="utf-8")) or {})
    models = (yaml.safe_load((ROOT / "config" / "models.yaml").read_text(encoding="utf-8")) or {})
    roles = models.get("roles") or {}
    emb = ((roles.get("embedding") or {}).get("gates") or {})
    jud = ((roles.get("judging") or {}).get("gates") or {})
    g = kg.get("gates") or {}
    return {
        "recall": float(emb.get("schema_recall_at_5_min", 0.90)),
        "mrr": float(emb.get("mrr_min", 0.70)),
        "flip": float(jud.get("position_flip_rate_max", 0.05)),
        "kappa": float(jud.get("cohen_kappa_min", 0.60)),
        "cite_hit": float(g.get("cite_hit_min", 0.90)),
        "fake_cite": float(g.get("fake_cite_rate_max", 0.0)),
        "refuse": float(g.get("refuse_accuracy_min", 0.90)),
        "faithful": float(g.get("faithfulness_min", 0.90)),
        "synthetic_max": float((kg.get("disclosure") or {}).get(
            "synthetic_share_max_external", 0.40)),
        # 人工 kappa 的最小样本量：低于此数**不判**，只记录。n=2 时 pe 由 0/1 极值构成，
        # kappa 只会是 0 / ±1，没有估计意义（2026-12-19 踩到：标了 2 条 → kappa 0.0
        # 直接把门禁从 PASS 打成 FAIL，而那 2 条全是「换序翻面」被人工判忠实）。
        "kappa_min_n": int((kg.get("disclosure") or {}).get("kappa_min_n", 5)),
        # 人工抽检 kappa 的定位：`report`（默认）= 报数不判红；`gate` = 旧行为（真判 PASS/FAIL）。
        # 抽成配置而不是写死在代码里，是为了让「这一项为什么不算门禁」可追溯、可回退。
        "human_mode": str(g.get("human_kappa_mode", "report")),
    }


def human_row(h: dict, kappa_min: float, min_n: int,
              mode: str) -> tuple[str, str, bool]:
    """T3 人工项 → (判据文本, 实测文本, 是否计入 fails)。

    三态：① 标注数不足 → 「未核验」（不判、不计红）；② 够数 → 「报告」（默认不计红）；
    ③ `mode=gate` 且够数 → 真判（旧行为，保留以便回退）。

    为什么默认报告制：这一项**在结构上判不出东西**。人工判全同一个值（8/8、15/15 全忠实
    都出现过）时 `pe` 被拉成等于 `po`，kappa 必然是 0 或 ±1；反过来人工与 AI 都全判 True
    时 kappa=AC1=一致率=1.0，同样没有区分度。**加样本解决不了**，因为退化来自边际分布、
    不来自样本量。人工侧能说的话只有「比例 + Wilson 区间」，红绿交给 T3 的机器判据。
    """
    n = h.get("n_labeled", 0) or 0
    k = h.get("kappa")
    extra = (f" · AC1 {h.get('ac1')} · 一致率 {h.get('agree')}"
             if h.get("agree") is not None else "")
    if not isinstance(k, (int, float)):
        return (f"人工抽检 kappa ≥ {kappa_min}",
                f"未核验（已标注 {n} 条，模板 build/kb_judge_human.yaml）", False)
    if n < min_n:
        return (f"人工抽检 kappa ≥ {kappa_min}",
                f"未核验（已标注 {n} 条，不足 {min_n} 条不能估计一致性；"
                f"当前 kappa={k:.2f}{extra} 仅记录）", False)
    degenerate = (h.get("agree") is not None and k < kappa_min
                  and (h.get("agree") or 0) >= 0.6)
    rule = f"人工抽检 kappa ≥ {kappa_min}（n={n}）"
    if mode == "report":
        return (rule + "·报告不判",
                f"报告 {k:.4f}{extra}" + ("（退化值，不可读）" if degenerate else ""), False)
    return (rule, f"{k:.4f}{extra}", not _cmp(k, ">=", kappa_min))


def check_mark(val: str, passed: bool) -> str:
    """结果卡第四列。`报告` 前缀优先——它既不是通过也不是失败。"""
    if val.startswith("报告"):
        return "📋"
    if passed:
        return "✅"
    return "⚠️" if "未核验" in val else "❌"


def _query_stats() -> tuple[dict, float]:
    qd = (yaml.safe_load((ROOT / "eval" / "kb_queries.yaml").read_text(encoding="utf-8")) or {})
    qs = qd.get("queries") or []
    src = Counter(q.get("source") for q in qs)
    share = round(src.get("synthetic", 0) / len(qs), 4) if qs else 0.0
    return {"types": dict(Counter(q.get("type") for q in qs)), "source": dict(src),
            "n": len(qs)}, share


def main() -> int:
    ap = argparse.ArgumentParser(description="知识库路径一键门禁")
    ap.add_argument("--offline", action="store_true", help="只跑离线自测，不调模型")
    ap.add_argument("--reuse", action="store_true",
                    help="不重跑 kb_recall/kb_generate/kb_judge，只读已有 JSON 重判")
    ap.add_argument("--card", default=str(BUILD / "kb_gate_card.md"))
    ap.add_argument("--json", default=str(BUILD / "kb_gate_report.json"))
    args = ap.parse_args()

    BUILD.mkdir(exist_ok=True)
    t0 = time.time()
    th = _thresholds()
    checks: list[tuple[str, str, str, bool]] = []
    unverified: list[str] = []
    disclosures: list[str] = []
    fails = 0

    print(f"=== 知识库门禁 · {time.strftime('%Y-%m-%d %H:%M')} · "
          f"{'仅离线' if args.offline else ('复用已有 JSON' if args.reuse else '全套')} ===")

    print("\n[1/4] 离线自测（判据本身）")
    for label, script in KB_OFFLINE:
        ok, _, _ = _run(label, [script])
        checks.append(("离线", label, "PASS" if ok else "FAIL", ok))
        fails += 0 if ok else 1

    recall_stats: dict = {}
    gen_stats: dict = {}
    judge_stats: dict = {}
    human: dict = {}
    if not args.offline:
        if args.reuse:
            print("\n[2/4] T1 检索（复用 build/kb_recall.json）")
            recall_doc = _load(BUILD / "kb_recall.json")
            rec_ok = bool(recall_doc)
        else:
            print("\n[2/4] T1 检索（kb_recall.py）")
            rec_ok, _, _ = _run("kb_recall 105 题 · hybrid",
                                ["eval/kb_recall.py", "--json", str(BUILD / "kb_recall.json")])
            recall_doc = _load(BUILD / "kb_recall.json")
        best = recall_doc.get("best", "")
        recall_stats = (recall_doc.get("results") or {}).get(best, {})
        for label, key, gate in (("Recall@5", "recall5", th["recall"]),
                                 ("MRR", "mrr", th["mrr"])):
            val = recall_stats.get(key)
            passed = rec_ok and isinstance(val, (int, float)) and _cmp(val, ">=", gate)
            checks.append(("T1 检索", f"{label}（{best}）≥ {gate}",
                           f"{val:.4f}" if isinstance(val, (int, float)) else "未跑", passed))
            fails += 0 if passed else 1

        if args.reuse:
            print("\n[3/4] T2 生成 / T3 忠实度（复用已有 JSON）")
            gdoc = _load(BUILD / "kb_generate.json")
            jdoc = _load(BUILD / "kb_judge.json")
            gen_ok = bool(gdoc)
            judge_ok = bool(jdoc)
        else:
            print("\n[3/4] T2 生成与引用（kb_generate.py，真调模型）")
            gen_ok, _, _ = _run("kb_generate 90 题", [
                "eval/kb_generate.py", "--json", str(BUILD / "kb_generate.json")], timeout=3600)
            gdoc = _load(BUILD / "kb_generate.json")
            print("\n[4/4] T3 忠实度（kb_judge.py，异族双裁 × 换序双判）")
            judge_ok, _, _ = _run("kb_judge 双裁×换序", [
                "eval/kb_judge.py", "--out", str(BUILD / "kb_judge.json")], timeout=3600)
            jdoc = _load(BUILD / "kb_judge.json")
        gen_stats = gdoc.get("summary") or {}
        # 汇总数字一律**从 rows 重算**，不信任 JSON 里存的 summary：
        # ① 指标口径改过一次，旧 JSON 的 summary 是旧口径算的（复用就会读到过期数字）；
        # ② 新增字段（如 kappa_degenerate）在旧 JSON 里根本不存在，复用时会静默缺失。
        # summarize_judgments 是纯函数、不调模型，重算零成本。
        judge_stats = dict(jdoc.get("summary") or {})
        if jdoc.get("rows"):
            judge_stats.update(summarize_judgments(jdoc["rows"]))
        human = jdoc.get("human") or {}

        for label, key, op, gate in (
            ("引用命中（引文含 gold）", "cite_hit", ">=", th["cite_hit"]),
            ("假引用率（应为 0）", "fake_cite_rate", "<=", th["fake_cite"]),
            ("拒答正确率", "refuse_ok", ">=", th["refuse"]),
        ):
            val = gen_stats.get(key)
            passed = gen_ok and isinstance(val, (int, float)) and _cmp(val, op, gate)
            checks.append(("T2 生成", f"{label} {op} {gate}",
                           f"{val:.4f}" if isinstance(val, (int, float)) else "未跑", passed))
            fails += 0 if passed else 1

        for label, key, op, gate in (
            ("忠实率", "faithful_rate", ">=", th["faithful"]),
            ("裁判换序翻转率", "flip_rate", "<=", th["flip"]),
            ("两裁一致 kappa", "kappa", ">=", th["kappa"]),
        ):
            val = judge_stats.get(key)
            passed = judge_ok and isinstance(val, (int, float)) and _cmp(val, op, gate)
            # 分母必须写在判据里：调用失败按「未定论」剔除（不是不忠实），不能让人以为分母是全部条目
            extra = ""
            if key == "faithful_rate" and judge_stats.get("n_scored"):
                extra = (f"（分母 {judge_stats['n_scored']}，"
                         f"调用失败 {judge_stats.get('n_failed', 0)} 条剔除）")
            checks.append(("T3 忠实度", f"{label} {op} {gate}{extra}",
                           f"{val:.4f}" if isinstance(val, (int, float)) else "未跑", passed))
            fails += 0 if passed else 1

        # 两裁 kappa=1.0 有两种可能：真·完全一致，或参与计算的子集里根本没有反例
        # （pe=1 → cohen_kappa 走退化分支返回 1.0）。后者不是结论，必须写明，
        # 否则「kappa 1.0」会被读成「两名裁判互相印证」——那是把 0/0 当成了证据。
        if judge_stats.get("kappa_degenerate"):
            disclosures.append(
                f"两裁 kappa={judge_stats.get('kappa')} 是**退化值**：参与计算的 "
                f"{judge_stats.get('kappa_n')} 条里两裁全判忠实（0 条不忠实），`pe` 等于 1，"
                f"kappa 在数学上是 0/0；翻面的条目 `verdict=None` 不进这个子集，"
                f"所以子集天然没有反例可分。这一项此刻也读不出区分度，"
                f"红绿实际由**忠实率**与**翻转率**负责。要让 kappa 有意义，"
                f"需要一批「两裁都给了定论且判不忠实」的条目。")

        # 裁判区分度面板（2026-12-19）：主判集 kappa 退化成 0/0，加样本解决不了、
        # 换指标是改判据（不做）。能做的是给裁判做一次体检——人为造一批确定不忠实的
        # 答案，看两裁抓不抓得到。**几个数必须一起报**：特异度低说明裁判爱喊不忠实，
        # 这时敏感度再高也不值钱。面板**不参与 PASS/FAIL**，它是披露不是判据。
        panel = _load(BUILD / "kb_judge_panel.json")
        ps = panel.get("summary") or {}
        if ps.get("n"):

            def _pp(t) -> str:
                return f"{t[0]}/{t[1]}" if isinstance(t, (list, tuple)) and len(t) == 2 else "未跑"

            arms = ps.get("arms") or {}
            sens = [ps.get("sensitivity_easy"), ps.get("sensitivity_hard"),
                    ps.get("sensitivity_hard2")]
            # 三臂全满分 = 天花板：读不出「裁判强」还是「注入显眼」，这句必须跟着数一起说，
            # 否则 5/5 会被当成「裁判可靠」的证据。
            ceiling = all(isinstance(x, (list, tuple)) and len(x) == 2 and x[0] == x[1]
                          for x in sens)
            disclosures.append(
                f"裁判区分度面板（{ps['n']} 条：对照 {arms.get('control')} + 明显负例 "
                f"{arms.get('easy')} + 隐蔽负例 {arms.get('hard')} + 数字负例 "
                f"{arms.get('hard2')}，`eval/kb_judge_panel.py`）："
                f"特异度 {_pp(ps.get('specificity'))} · 敏感度·明显 "
                f"{_pp(ps.get('sensitivity_easy'))} · 敏感度·隐蔽 "
                f"{_pp(ps.get('sensitivity_hard'))} · 敏感度·数字 "
                f"{_pp(ps.get('sensitivity_hard2'))} · 两裁 kappa {ps.get('kappa')}"
                f"（n={ps.get('kappa_n')}）。"
                + ("三臂敏感度全满分 = **天花板**：只能说明这批注入缺陷这对裁判抓得到，"
                   "读不出「裁判强」还是「注入显眼」。"
                   if ceiling else "")
                + "这一组是**人为注入**的负例，测的是「裁判能不能发现问题」，"
                "**不是**真实答案的忠实率；不参与 PASS/FAIL。")

        # 人工抽检 kappa（2026-12-19 业务方拍板）：**报告制，不参与 PASS/FAIL**。
        # 判据文本、实测文本、是否计入 fails 三样都由 human_row() 决定（纯函数，可单测）；
        # 这里只负责把「为什么不算门禁」写进披露区，别让读者以为是把红的擦掉了。
        hk = human.get("kappa")
        hn = human.get("n_labeled", 0) or 0
        min_n = th["kappa_min_n"]
        h_ac1, h_agr = human.get("ac1"), human.get("agree")
        degen = (isinstance(hk, (int, float)) and h_agr is not None
                 and hk < th["kappa"] and h_agr >= 0.6)
        rule, val, counted = human_row(human, th["kappa"], min_n, th["human_mode"])
        checks.append(("T3 人工", rule, val, False))
        fails += 1 if counted else 0
        if val.startswith("未核验"):
            unverified.append(
                f"人工抽检 10% 的 kappa（已标注 {hn}/{min_n} 条）" if hn else
                f"人工抽检 10% 的 kappa（需真人标注，当前 0 条）")
        if th["human_mode"] == "report":
            disclosures.append(
                "**T3 人工项为报告制，不参与 PASS/FAIL**（2026-12-19 业务方拍板，"
                "`config/kb_gates.yaml` 的 `human_kappa_mode: report`，改回 `gate` 即恢复旧判法）。"
                "原因不是放宽：人工判全同一个值（8/8、15/15 全忠实）时 `pe` 被拉成等于 `po`，"
                "kappa 必然是 0 或 ±1；人工与 AI 都全判 True 时 kappa=AC1=一致率=1.0 又没有区分度。"
                "**退化来自边际分布、不来自样本量，加样本解决不了**，所以这一项在结构上判不出东西；"
                "红绿仍由 T3 的机器判据（忠实率 / 翻转率）负责。")
        if degen:
            disclosures.append(
                f"人工 kappa={hk:.2f} 是**退化值**：逐条一致率 {h_agr:.2f}，一方边际为常量"
                f"（人工判忠实比例 {human.get('human_rate')}、AI {human.get('ai_rate')}）"
                f"使 pe 恰好等于 po。此处 kappa 说明指标退化、不说明分歧；并列 AC1={h_ac1}。")

        # 随机样本：另抽的一份，用来估**总体**忠实率——分层表（按 AI 结论抽的）估不了这个。
        # 门禁不拿它判，只披露进度；未标注的随机样本不构成任何结论。
        hr = jdoc.get("human_random") or {}
        rn = hr.get("n_labeled", 0) or 0
        rpath = BUILD / "kb_judge_human_random.yaml"
        rdoc = yaml.safe_load(rpath.read_text(encoding="utf-8")) if rpath.exists() else {}
        rsn = int(rdoc.get("sample_n") or 0)
        if rsn and rn:
            ci = hr.get("human_rate_ci95")
            disclosures.append(
                f"随机样本 {rn}/{rsn} 条已标注：人工忠实率 {hr.get('human_rate')}"
                + (f"，Wilson 95% 区间 [{ci[0]:.3f}, {ci[1]:.3f}]" if ci else "")
                + "。**这一份**可外推到总体；分层表的人工忠实率不可外推。")
        elif rsn:
            disclosures.append(
                f"另抽了 {rsn} 条**随机**样本（build/kb_judge_human_random.yaml，"
                f"seed={rdoc.get('seed')}）尚未标注：标注后才能给出总体忠实率与置信区间。"
                f"注意即便 {rsn}/{rsn} 全忠实，95% 区间下界也只有约 0.80，不能说「零错误」")

    qstats, syn_share = _query_stats()
    if syn_share > th["synthetic_max"]:
        disclosures.append(
            f"synthetic 占比 {syn_share:.1%}（{qstats['source'].get('synthetic', 0)}/{qstats['n']}）"
            f" > {th['synthetic_max']:.0%}：按计划**不得对外宣称准确率**，只能报「合成题集内部基线」")
    disclosures.append("人工抽检结果不得用「两裁一致 kappa」代替：前者是人工 vs AI，"
                       "后者是两名机器裁判之间的一致性，两个数不构成互证")
    real_n = qstats["source"].get("real", 0)
    if real_n:
        disclosures.append(
            f"真实业务原话 {real_n} 条（{real_n / qstats['n']:.1%}，业务方从 30 条候选中选定，"
            f"`source: real`）；样本量小，不足以替代人工抽检")
    else:
        disclosures.append("真实业务原话：知识库路径当前 0 条（缺口，需业务方提供 ≥10 条）")

    n_unverified = len(unverified)
    verdict = ("PASS" if fails == 0 else f"FAIL（{fails} 项）")
    if n_unverified:
        verdict += f"，另有 {n_unverified} 项未自动核验"

    card = ["# 知识库门禁结果卡", "",
            f"- 时间：{time.strftime('%Y-%m-%d %H:%M')}",
            f"- 命令：`uv run python eval/kb_gate.py"
            f"{' --offline' if args.offline else (' --reuse' if args.reuse else '')}`",
            f"- 耗时：{time.time() - t0:.0f} s",
            f"- 结论：**{verdict}**", ""]
    judge_models = ", ".join(
        f"{j.get('model')}({j.get('family')})"
        for j in (judge_stats.get("judges") or [])
    ) or "-"
    if not args.offline:
        card += [f"- 题集：{qstats['n']} 条 · 分类 {qstats['types']} · 题源 {qstats['source']}",
                 f"- 生成：答 {gen_stats.get('answered', '-')} / 拒 {gen_stats.get('refused', '-')}"
                 f" · 引用命中 {gen_stats.get('cite_hit', '-')} · 假引用率 {gen_stats.get('fake_cite_rate', '-')}"
                 f" · 拒答正确率 {gen_stats.get('refuse_ok', '-')}",
                 f"- 裁判：{judge_models}"
                 f" · 忠实率 {judge_stats.get('faithful_rate', '-')}"
                 f" · 翻转率 {judge_stats.get('flip_rate', '-')}"
                 f" · 两裁 kappa {judge_stats.get('kappa', '-')}（n={judge_stats.get('kappa_n', '-')}）", ""]
    else:
        card += [f"- 题集：{qstats['n']} 条 · 分类 {qstats['types']} · 题源 {qstats['source']}", ""]
    card += ["| 层 | 判据 | 实测 | 结果 |", "|-|-|-|-|"]
    for layer, rule, val, passed in checks:
        card.append(f"| {layer} | {rule} | {val} | {check_mark(val, passed)} |")
    card += ["", "## 披露与限制", ""]
    card += [f"- {d}" for d in disclosures]
    if unverified:
        card += ["", f"**未自动核验的 {n_unverified} 项不算 PASS**：" + "；".join(unverified)]
    card += ["", "> 离线门禁已并入 `eval/gate.py --offline`（统一入口）；本卡是知识库路径的模型评测结果卡。"]

    path = Path(args.card)
    path.write_text("\n".join(card) + "\n", encoding="utf-8")
    report = {
        "at": time.strftime("%Y-%m-%d %H:%M"), "offline": args.offline, "reuse": args.reuse,
        "elapsed_s": round(time.time() - t0, 1), "fails": fails,
        "unverified": unverified, "disclosures": disclosures, "checks": checks,
        "query": qstats, "synthetic_share": syn_share,
        "stats": {"recall": recall_stats, "generate": gen_stats,
                  "judge": judge_stats, "human": human},
    }
    Path(args.json).write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str),
                               encoding="utf-8")
    print(f"\n结论：{verdict} · {time.time() - t0:.0f}s · 结果卡 {path.relative_to(ROOT).as_posix()}")
    return 1 if fails else 0


if __name__ == "__main__":
    raise SystemExit(main())
