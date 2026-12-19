"""一键评测门禁：把「跑分 → 判门禁 → 出结果卡」串成一条命令。

为什么需要它：此前每个分数都是手敲命令跑出来的，换个人、换个会话就要重新建立信任。
门禁脚本的价值不是「再跑一遍」，而是**把判据写死在代码里**：数字从哪份 JSON 来、
阈值多少、哪几项没自动核验，都以同一份输出为准，不靠记忆和截图。

分层，不混成一个总分（README「怎么验的」）：
  · 离线自测 14 套 —— 判据本身有没有被反例证伪（不调模型、不花钱）
  · L1 检索       —— 找没找到单元（Recall@5 / MRR，阈值读 config/models.yaml）
  · L3 合成题库   —— 41 条 ×3，有 gold，报准确率（synthetic，不能当业务口径）
  · L3 真实问法   —— 62 条 ×3，多数无 gold，只报链路/稳定/误判（业务原话）

**升级率 <20% 不自动判**：两个评测脚本都没记录 qwen4-max 调用，也没有人批准过升级，
写个 PASS 就是编的。结果卡里明确标「未自动核验」，要人工查日志。
同理，AI 手写 gold 与业务确认 gold 分开读，**pending 档不进对外准确率**。

用法：
    uv run python eval/gate.py                  # 全套（约十几分钟，真调模型）
    uv run python eval/gate.py --offline        # 只跑离线 14 套，几十秒
    uv run python eval/gate.py --repeat 1       # 单次抽样，结果卡标注「抽样，不当成绩」
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "eval"))
from schema_recall import GATE_MRR, GATE_RECALL  # noqa: E402  阈值唯一源，别在门禁里另写一份

BUILD = ROOT / "build"
PY = sys.executable
REUSE = False  # --reuse 时只重判判据，不重跑脚本（改判据不该再花一次模型调用）

# 离线自测：每一条都必须 returncode=0 且输出里没有 FAIL / 不符合预期 / Traceback。
# 只查 returncode 不够——有的脚本失败也返回 0，输出里写着「1 条不符合预期」。
OFFLINE = [
    ("方言对齐", "scripts/check_dialect.py"),
    ("语义层 loader", "semantic/loader.py"),
    ("语义层反向", "scripts/test_loader.py"),
    ("拒答话术", "eval/test_refuse.py"),
    ("反问出口", "eval/test_clarify.py"),
    ("服务化", "eval/test_service.py"),
    ("静态校验 + gold", "eval/test_validator.py"),
    ("模型红线", "scripts/check_models.py"),
    ("命名守卫", "scripts/check_naming.py"),
    ("数据未到/上限", "eval/test_caveat.py"),
    ("比对器反向", "eval/test_compare.py"),
    ("JSON 提取", "eval/test_json.py"),
    ("修复边界", "eval/test_repair.py"),
    ("真实问法收题", "eval/test_real_intake.py"),
    # 口径单一来源（2026-12-16）：文档里手写指标公式、口径正文与语义层不一致，都必须过不去。
    # 接在这里而不是留成「记得跑一下」的脚本——记得住的事情不需要断言。
    ("口径单一来源", "scripts/gen_caliber.py"),
    # 分流判定（2026-12-16）：门禁只看真实问法（real_queries 的 sql/clarify 49 条）。
    # 手写题与独立检验批都在脚本里各自报数，不进门禁——理由见 docs/stage-router.md §四。
    ("分流判定", "eval/router_eval.py"),
    # doc 分支（2026-12-18）：分流多了第四个出口（知识库）。`router_eval.py` 算准确率，
    # 这里守另一件事——**新出口不许抢既有出口的活**。抢单不掉准确率却答错
    # （问「昨天的数」拿到一篇流程文档），只有按出口分组查才看得见，所以单列一条。
    ("doc 分支", "eval/test_router_doc.py"),
    # 引用上标（2026-12-18）：这是唯一「后端全绿、页面照样错」的地方。
    # 上标绑错 / 侧栏拿到空字段 / 403 被当成加载失败，全都不抛异常、日志全是 200。
    # 缺 node 或 linkedom 时 SKIP（会打印出来），不让前端工具链成为整条链的单点。
    ("引用上标", "eval/test_kb_ui.py"),
    # 口径链路（2026-12-16）：分流判对之后，答案对不对。
    # 门禁只看反写题（题面按语义层反写，答不对说明派生件与语义层脱节，必须立刻修）。
    # frozen / frozen2 两批不设门禁：一设门禁就会有人为让数字好看去改规则，
    # 它们立刻从「证据」退化成「回归集」——分流评测上踩过这个坑，不再踩第二次。
    ("口径链路", "eval/caliber_eval.py"),
    # 语料标签（2026-12-17，项目二知识库路径阶段 0）：gen_caliber 管「corpus 不许写什么」
    # （不许手写口径），这里管「corpus 必须写什么」（六标签齐全、权威度与权限域在允许值内）。
    # 两份校验管两件不同的事，缺了后一份，一篇漏了 acl 的语料会被当「谁都能看」——
    # 这是最安静的一种失效：不报错，只泄漏。
    ("语料标签", "scripts/check_corpus.py"),
    # 切块结构（2026-12-17，阶段 1）：切分器自己带的 `--check` 是反向校验
    # （每个块能按 char_start/end 回查到原文且文字一致）——这是阶段 3 引用闸的前置。
    # 偏移错时引用闸会把**错引用判成对的**，比没有引用更糟：业务方拿着编号去核原文，
    # 然后发现对不上。所以它必须是门禁，不能只是「切完顺手跑一下」。
    ("切块结构", "eval/test_chunk.py"),
    # 答案出口（2026-12-17，阶段 3）：切句 / 引用编号可核 / 假引用必须拦 /
    # 阈值闸 / 权限闸（含反向验证）/ 口径题不检索。
    # 这五件事错了都不会报错，只会给出一份看起来正常的答案——所以必须由断言守。
    # **不在这里跑生成评测**（`eval/kb_generate.py`）：那个要调模型，慢且花钱，
    # 门禁必须 30 秒内跑完且不依赖外部服务。
    ("答案出口", "eval/test_kb_answer.py"),
    # 交付表自动登记语义库（2026-12-17，P0-1）：发布上线后补 CSV / schema.sql /
    # tables.yaml / schema_hive 并跑 loader + check_naming；不过就回滚。
    # 不接进门的后果现成发生过：devagent 演示发布产出的两张表绕过 schema.sql 直接进库，
    # 把 loader 与命名守卫一起弄红，被误读成「语义层坏了」。
    ("交付登记语义库", "eval/test_semantic_register.py"),
    # ---- 项目二知识库路径（阶段 4–8，2026-12-18） ----
    # 冲突裁决（阶段 4）：版本/同级/跨层/过期必须在生成前由确定性代码判，且让
    # 提示词真拿到版本四件套。错了不报错，只会写出一版结论——静默选一版最难查。
    ("冲突裁决", "eval/test_kb_arbitrate.py"),
    # 权限与审计（阶段 5）：越权块检索侧裁剪 / 文档复查 403 / 审计只落 id 不落正文。
    ("权限/审计", "eval/test_kb_acl.py"),
    # 增量索引（阶段 6）：修改 1 篇只重算该文档；向量按文本 sha 缓存；回滚可用。
    ("增量索引", "eval/test_kb_incr.py"),
    # 题集质量（阶段 7）：gold 必须是子块且存在、四类每类 ≥15、source 必填并如实打印
    # synthetic 占比（>40% 不得对外宣称准确率——这是披露，不是自动 FAIL）。
    ("题集质量", "eval/test_kb_queries.py"),
    # 忠实度裁判（阶段 7）：异族（sensenova / glm，不与生成侧同族）+ 换序双判 + kappa。
    # 2026-12-19 补：kappa 在「两裁都没翻面」的子集上算，该子集常是全 True → pe=1 →
    # 数学上是 0/0，代码按约定给 1.0。这种 1.0 必须被标出来（`kappa_degenerate`），
    # 否则它会被当成「两裁互相印证」——红绿实际由忠实率与翻转率负责。
    ("忠实度裁判", "eval/test_kb_judge.py"),
    # 门禁判据本身（阶段 7）：T3 人工项改「报告制」后，仍要能被反例证伪——
    # 断言 report 模式不计红、gate 模式照样判红（判据可回退，不是删掉了）。
    ("门禁判据(人工项)", "eval/test_kb_gate.py"),
    # 两条路径融合（阶段 8）：一个 /api/ask 同时走 sql / doc / caliber / clarify，
    # 同一角色 → 同一权限域，同一审计；响应形状与 SSE 事件一致。
    ("两条路径融合", "eval/test_kb_fusion.py"),
]

# 合成题库门禁：来源 HANDOFF「下一步」段（执行≥95% / 准确≥70% / 稳定≥90%），
# 拒答正确率 ≥90% 是同一段的「拒答 1.000」向下取整。数字不是拍脑袋，改前先改 HANDOFF。
SYNTH_GATES = [
    ("执行通过率", "exec_pass_rate", ">=", 0.95),
    ("结果准确率（synthetic）", "result_accuracy", ">=", 0.70),
    ("拒答正确率", "refuse_correct", ">=", 0.90),
    ("端到端", "end_to_end", ">=", 0.95),
    ("稳定率", "stability", ">=", 0.90),
]

# 真实问法门禁：误判一律 0（不是百分比——一条误反问就够业务方不信了）。
REAL_ZERO = [
    ("误拒", "wrong_refuse"), ("该拒未拒", "unsafe_answer"),
    ("误反问", "wrong_clarify"), ("坏掉", "broken"), ("空结果", "empty_result"),
]


def _run(label: str, args: list[str], timeout: int = 1800) -> tuple[bool, str]:
    t0 = time.time()
    print(f"  · {label} ... ", end="", flush=True)
    if REUSE:
        print("REUSE（读上次结果）")
        return True, ""
    try:
        p = subprocess.run([PY, *args], cwd=ROOT, capture_output=True,
                           text=True, encoding="utf-8", errors="replace", timeout=timeout)
    except subprocess.TimeoutExpired:
        print(f"超时（{timeout}s）")
        return False, "TIMEOUT"
    out = (p.stdout or "") + (p.stderr or "")
    bad = ("FAIL" in out or "不符合预期" in out or "Traceback (most recent call last)" in out
           or p.returncode != 0)
    print(f"{'OK' if not bad else 'FAIL'} ({time.time() - t0:.0f}s)")
    if bad:
        print("    " + "\n    ".join(out.strip().splitlines()[-6:]))
    return not bad, out


def _cmp(a, op, b) -> bool:
    return a >= b if op == ">=" else a <= b


def _load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--offline", action="store_true", help="只跑离线自测，不调模型")
    ap.add_argument("--reuse", action="store_true",
                    help="不重跑，直接拿上次的 gate_*.json 重判门禁（改判据时用，省一次模型调用）")
    ap.add_argument("--repeat", type=int, default=3)
    ap.add_argument("--card", default=str(BUILD / "gate_card.md"))
    ap.add_argument("--json", default=str(BUILD / "gate_report.json"))
    args = ap.parse_args()
    global REUSE
    REUSE = args.reuse
    BUILD.mkdir(exist_ok=True)
    t0 = time.time()
    checks: list[tuple[str, str, str, bool]] = []  # 层 / 判据 / 实测 / 过没过
    fails = 0

    print(f"=== 评测门禁 · {time.strftime('%Y-%m-%d %H:%M')} · "
          f"{'仅离线' if args.offline else f'repeat={args.repeat}'} ===")

    print("\n[1/4] 离线自测（判据本身）")
    for label, script in OFFLINE:
        ok, _ = _run(label, [script])
        checks.append(("离线", label, "PASS" if ok else "FAIL", ok))
        fails += 0 if ok else 1

    syn, real, recall = {}, {}, {}
    if not args.offline:
        print("\n[2/4] L1 检索")
        ok, _ = _run("Schema Recall@5 · hybrid", [
            "eval/schema_recall.py", "--backend", "hybrid", "--w-vec", "0.3",
            "--json", str(BUILD / "gate_recall.json")])
        recall = _load(BUILD / "gate_recall.json").get("stats", {}).get("all", {})
        for label, key, gate in (("Recall@5", "recall", GATE_RECALL),
                                 ("MRR", "mrr", GATE_MRR)):
            val = recall.get(key)
            passed = ok and isinstance(val, (int, float)) and _cmp(val, ">=", gate)
            checks.append(("L1 检索", f"{label} ≥ {gate}", f"{val:.3f}" if val is not None else "未跑", passed))
            fails += 0 if passed else 1

        print("\n[3/4] L3 合成题库（synthetic，不是业务口径）")
        ok, _ = _run(f"41 条 × {args.repeat}", [
            "eval/run_stage3.py", "--repeat", str(args.repeat),
            "--json", str(BUILD / "gate_stage3.json")], timeout=3600)
        syn_doc = _load(BUILD / "gate_stage3.json")
        syn = syn_doc.get("stats", {})
        for label, key, op, gate in SYNTH_GATES:
            val = syn.get(key)
            passed = ok and isinstance(val, (int, float)) and _cmp(val, op, gate)
            checks.append(("L3 合成", f"{label} {op} {gate}",
                           f"{val:.3f}" if val is not None else "未跑", passed))
            fails += 0 if passed else 1

        print("\n[4/4] L3 真实问法（业务原话，多数无 gold）")
        ok, _ = _run(f"62 条 × {args.repeat}", [
            "eval/real_intake.py", "--repeat", str(args.repeat),
            "--json", str(BUILD / "gate_real.json")], timeout=3600)
        real_doc = _load(BUILD / "gate_real.json")
        real = real_doc.get("stats", {})
        for label, key in REAL_ZERO:
            val = real.get(key)
            passed = ok and val == 0
            checks.append(("L3 真实", f"{label} = 0", str(val) if val is not None else "未跑", passed))
            fails += 0 if passed else 1
        val = real.get("stable_rate")
        passed = ok and isinstance(val, (int, float)) and _cmp(val, ">=", 0.90)
        checks.append(("L3 真实", "稳定率 ≥ 0.90", f"{val:.3f}" if val is not None else "未跑", passed))
        fails += 0 if passed else 1
        # 门禁「原话 ≥10」数的是**业务方口述**条目，不是 real_intake 的 n_new（那是全题库去重数，
        # 会把 62 条里的 61 条都算进去——第一版就这么写，判据名不副实，等于没门禁）。
        spec = yaml.safe_load((ROOT / "eval" / "real_queries.yaml").read_text(encoding="utf-8"))
        # 第 1 批 src 写「业务方口述」、第 2 批写「业务方原话」——同一来源两种写法，
        # 按「原话」筛只数到 2 条（第一版就踩了）。用前缀「业务方」才是稳定判据；
        # r01「对话原话」是早期候选池、还标了 dup_of，不在此列。
        orig = [e for e in spec["entries"]
                if str(e.get("src", "")).startswith("业务方") and not e.get("dup_of")]
        checks.append(("L3 真实", "业务原话去重后 ≥ 10（按题库 src 统计）", str(len(orig)), len(orig) >= 10))
        fails += 0 if len(orig) >= 10 else 1
        checks.append(("L3 真实", "题库去重后条数（参考，不是门禁）", str(real.get("n_new")), True))
        acc = real.get("accuracy_confirmed")
        acc_n = real.get("gold_n_confirmed", 0)
        if acc_n:
            passed = isinstance(acc, (int, float)) and _cmp(acc, ">=", 0.70)
            checks.append(("L3 真实", f"业务确认准确率 ≥ 0.70（{acc_n} 条）",
                           f"{acc:.3f}" if acc is not None else "未跑", passed))
            fails += 0 if passed else 1
        else:
            checks.append(("L3 真实", "业务确认准确率（本期有吗）", "0 条有 gold，不算", True))
        if real.get("accuracy_pending") is not None or real.get("gold_n_pending"):
            checks.append(("L3 真实", "AI 手写 gold 不许进对外准确率",
                           f"pending {real.get('gold_n_pending')} 条（已分层）", True))

    checks.append(("边界", "升级率 < 20%", "未自动核验（脚本未记录升级调用，需人工查日志）", False))
    checks.append(("边界", "真实库口径", "合成数据；生产口径未验", True))

    n_manual = 2 if not args.offline else 1
    verdict = ("PASS" if fails == 0 else f"FAIL（{fails} 项）") + f"，另有 {n_manual} 项未自动核验"
    card = ["# 评测门禁结果卡", "",
            f"- 时间：{time.strftime('%Y-%m-%d %H:%M')}",
            f"- 命令：`uv run python eval/gate.py{' --offline' if args.offline else f' --repeat {args.repeat}'}"
            f"{' --reuse' if args.reuse else ''}`"
            + ("（复用上次 JSON 重判，**未重新跑测试**）" if args.reuse else ""),
            f"- 本次耗时：{time.time() - t0:.0f} s" + ("（仅重判，不含真跑）" if args.reuse else ""),
            f"- 结论：**{verdict}**", ""]
    if not args.offline:
        card += [f"- 模型：{syn_doc.get('model') or real_doc.get('model') or '见各 JSON'}",
                 f"- 样本：合成 {syn.get('n', '-')} ×{syn.get('repeat', '-')} / "
                 f"真实 {real.get('n', '-')}（去重后 {real.get('n_new', '-')}）×{real.get('repeat', '-')}",
                 f"- 延迟：合成 p50 {syn.get('p50_latency_ms', '-')} ms / "
                 f"真实 p50 {real.get('p50_latency_ms', '-')} ms", ""]
        if args.repeat == 1:
            card += ["> ⚠️ `--repeat 1` 是单次抽样，**不当成绩报**。", ""]
    card += ["| 层 | 判据 | 实测 | 结果 |", "|-|-|-|-|"]
    for layer, rule, val, ok in checks:
        mark = "✅" if ok else ("⚠️" if "未自动核验" in val else "❌")
        card.append(f"| {layer} | {rule} | {val} | {mark} |")
    card += ["", f"**未自动核验的 {n_manual} 项不算 PASS**：升级率要人工查日志；"
             "生产库口径要拿真实数据验。合成题库的 1.000 不能和真实问法相加，报分时分开写。", ""]
    path = Path(args.card)
    path.write_text("\n".join(card), encoding="utf-8")
    report = {"at": time.strftime("%Y-%m-%d %H:%M"), "offline": args.offline,
              "reuse": args.reuse, "elapsed_s": round(time.time() - t0, 1),
              "repeat": args.repeat, "fails": fails, "checks": checks,
              "stats": {"synth": syn, "real": real, "recall": recall}}
    Path(args.json).write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str),
                               encoding="utf-8")
    print(f"\n结论：{'PASS' if fails == 0 else f'FAIL（{fails} 项）'} · "
          f"{time.time() - t0:.0f}s · 结果卡 {path.relative_to(ROOT)}")
    return 1 if fails else 0


if __name__ == "__main__":
    raise SystemExit(main())
