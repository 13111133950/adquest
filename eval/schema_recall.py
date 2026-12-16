"""Schema 召回评测（阶段 2 门禁）。

指标定义（写在代码里，避免口径飘）：
  Hit@k       —— top-k 里至少命中一个 gold 的 query 占比（宽松，看「能不能找到」）
  Recall@k    —— 每条 query 的 |top-k ∩ gold| / |gold| 取平均（严格，看「找全没有」）
  MRR         —— 第一个命中项的倒数排名取平均（看「排得准不准」）
  Reach（L2） —— 指标声明粒度是否覆盖问题维度（看「找到了能不能真算出来」）
门禁（config/models.yaml）：Recall@5 ≥ 0.90、MRR ≥ 0.70。

为什么要单列 L2：
  L1 只问「该召回的单元找没找到」，它无法回答「找对了能不能算」。
  「激活量排名前十的游戏」在 L1 是满分（`activate_cnt` 确实排进前五），
  但 `activate_cnt` 注册在 mid_buy_convert_1d，那张表没有 game_id——
  这条在端到端里必然拒答，而且是**正确拒答**。L1 报 0.99、L3 报 0.87，
  差的这一截不是算法退步，是三层评测问的不是同一个问题。
  把 L2 显式列出来，才看得出「缺口在数据建模，不在检索」。

两条评测纪律：
  1. **同名互认**：`metric:ad_cost` 与 `field:xxx.ad_cost` 视为同一对象。
     Agent 拿到指标或字段都能写对 SQL，不该因为语义层把同一个东西存了两份而扣分。
  2. **按来源分组**：template（构造问法）与 hard（只给意图）分开报。
     混在一起看会让「构造题刷出来的高分」掩盖真实缺口。

gold 的两种语义（`gold_mode`）：
  all —— gold 里的必须全中（如「指标 + 维度」）
  any —— gold 是候选集合，命中任一即满分（如「钱花得值不值」→ roi / ltv / cost 都算对）
  另外 `game_id|game_name` 这种竖线写法表示「同一位置的可选项」，命中其一即算该 gold 满足。

用法：
    uv run python eval/schema_recall.py
    uv run python eval/schema_recall.py -k 5 --show 12 --json build/eval_recall.json
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

# 门禁阈值只在这里定义一次：eval/gate.py 直接 import，避免两处各写一个 0.90/0.70 漂移。
GATE_RECALL, GATE_MRR = 0.90, 0.70

from adquest.retrieval import build_units, corpus_text, load_schema  # noqa: E402
from adquest.retrieval.bm25 import BM25  # noqa: E402


def dedup_by_name(ranked: list[tuple[int, float]], units, k: int) -> list[tuple[int, float]]:
    seen: set[str] = set()
    out: list[tuple[int, float]] = []
    for idx, score in ranked:
        name = units[idx].name
        if name in seen:
            continue
        seen.add(name)
        out.append((idx, score))
        if len(out) >= k:
            break
    return out


def name_matches(top: str, alt: str) -> bool:
    """top 是否算命中 alt。

    除完全同名外，还认「窗口变体」：问「消耗」而召回 `ad_cost_7d` / `ad_cost_30d_avg`
    是正确行为——用户没指定窗口，这些列本来就是同一族，后续可按意图再筛。
    """
    if top == alt:
        return True
    return top.startswith(alt + "_")


def evaluate(units, searcher, queries, k: int, schema: dict) -> dict:
    rows = []
    for item in queries:
        ranked = searcher(item["q"], k * 4)
        top = dedup_by_name(ranked, units, k)
        names = [units[i].name for i, _ in top]
        gold = item["gold"]
        mode = item.get("gold_mode", "all")

        # 每组 gold 命中任一名字（或窗口变体）即算该组满足
        satisfied = [any(name_matches(n, alt) for alt in g.split("|") for n in names) for g in gold]
        if not gold:
            recall = 0.0
        elif mode == "any":
            recall = 1.0 if any(satisfied) else 0.0
        else:
            recall = sum(satisfied) / len(gold)

        hit = 1.0 if any(satisfied) else 0.0
        rr = 0.0
        for rank, n in enumerate(names, start=1):
            if any(name_matches(n, alt) for g in gold for alt in g.split("|")):
                rr = 1.0 / rank
                break

        reach, why = reach_of(gold, schema)
        rows.append(
            {
                "id": item["id"],
                "q": item["q"],
                "type": item["type"],
                "src": item["src"],
                "gold": gold,
                "gold_mode": mode,
                "top": names,
                "recall": recall,
                "hit": hit,
                "rr": rr,
                "reach": reach,
                "why": why,
            }
        )
    return rows


def _dim_of(gold_item: str, dim_keys: set[str]) -> str | None:
    """`game_id|game_name` → game；不是维度项返回 None。"""
    for alt in gold_item.split("|"):
        for suf in ("_id", "_name"):
            if alt.endswith(suf) and alt[: -len(suf)] in dim_keys:
                return alt[: -len(suf)]
    return None


def reach_of(gold: list[str], schema: dict) -> tuple[bool | None, str]:
    """L2：gold 要求的「指标 × 维度」在语义层声明上是否成立。

    注意判的是**声明**不是物理列：指标 `ad_expo_cnt` 注册在买量表，而变现表的曝光列
    自 2026-12-14 起叫 `media_expo_cnt`（原名 `ad_expo_cnt`，同名不同义，已正名）——
    改名不会让这里的判决变化，因为这里只认指标声明。返回 None 表示这条题不含指标×维度约束，不参与 L2。
    """
    dims = {
        str(t["grain"])[:-3] for t in schema["tables"]
        if t.get("layer") == "dim" and str(t.get("grain", "")).endswith("_id")
    }
    by_name = {m["name"]: m for m in schema["metrics"]}
    want = {d for g in gold if (d := _dim_of(g, dims))}
    mets = [g for g in gold if g in by_name]
    if not mets or not want:
        return None, "无「指标 × 维度」约束"

    lack = []
    for mn in mets:
        have = set(by_name[mn].get("grains") or [])
        if not want <= have:
            lack.append(f"{mn} 只能按 {'、'.join(sorted(have)) or '无'}")
    return (not lack), "；".join(lack) or "可算"


def summarize(rows: list[dict]) -> dict:
    def agg(subset: list[dict]) -> dict:
        if not subset:
            return {"n": 0}
        judged = [r for r in subset if r["reach"] is not None]
        base = {
            "n": len(subset),
            "hit": sum(r["hit"] for r in subset) / len(subset),
            "recall": sum(r["recall"] for r in subset) / len(subset),
            "full": sum(1.0 for r in subset if r["recall"] >= 1.0) / len(subset),
            "mrr": sum(r["rr"] for r in subset) / len(subset),
            "n_judged": len(judged),
        }
        if judged:
            base["reach"] = sum(1.0 for r in judged if r["reach"]) / len(judged)
            # 真正「找对了且算得出」：L1 命中与 L2 可达同时成立
            base["ok"] = sum(1.0 for r in judged if r["reach"] and r["hit"]) / len(judged)
        return base

    out = {"all": agg(rows)}
    for src in sorted({r["src"] for r in rows}):
        out[f"src:{src}"] = agg([r for r in rows if r["src"] == src])
    for t in sorted({r["type"] for r in rows}):
        out[f"type:{t}"] = agg([r for r in rows if r["type"] == t])
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("-k", type=int, default=5)
    ap.add_argument("--show", type=int, default=8, help="展示前 N 条失败样例")
    ap.add_argument("--json", default="build/eval_schema_recall.json")
    ap.add_argument("--src", default="", help="只跑某个来源：template / hard")
    ap.add_argument("--backend", default="bm25", choices=["bm25", "hybrid"])
    ap.add_argument("--w-vec", type=float, default=1.0, help="RRF 里向量的权重（BM25 恒为 1.0）")
    ap.add_argument("--rerank", action="store_true", help="叠加 bge-reranker-v2-m3 精排（旧档 gte-rerank-v2）")
    args = ap.parse_args()

    schema = load_schema(ROOT)
    units = build_units(schema)
    texts = corpus_text(units)

    qpath = ROOT / "eval" / "queries.yaml"
    if not qpath.exists():
        raise SystemExit("缺 eval/queries.yaml，先跑 `uv run python eval/make_queries.py`")
    data = yaml.safe_load(qpath.read_text(encoding="utf-8"))
    queries = data["queries"]
    if args.src:
        queries = [q for q in queries if q["src"] == args.src]

    if args.backend == "bm25":
        bm = BM25(texts)
        searcher = lambda q, n: bm.top_k(q, n)  # noqa: E731
        backend_name = "bm25(中文bigram+单字)"
    else:
        from adquest.retrieval.hybrid import HybridSearcher

        hy = HybridSearcher(units, texts)
        searcher = lambda q, n: hy.search(q, n, w_vec=args.w_vec, rerank=args.rerank)  # noqa: E731
        from adquest.retrieval.embedding import EMBED_BACKEND  # noqa: E402

        backend_name = (
            f"hybrid(bm25×1.0 + {EMBED_BACKEND}×{args.w_vec} + rrf"
            f"{'+rerank' if args.rerank else ''})"
        )

    rows = evaluate(units, searcher, queries, args.k, schema)
    stats = summarize(rows)

    print(f"=== Schema Recall@{args.k} · {backend_name} ===")
    print(f"单元 {len(units)} · 题目 {len(rows)}\n")
    tag = f"@{args.k}"
    head = (
        f"{'分组':<18}{'n':>4}{'Hit' + tag:>10}{'Recall' + tag:>12}"
        f"{'全覆盖' + tag:>12}{'MRR':>9}{'L2可达':>9}"
    )
    print(head)
    print("-" * len(head))
    order = ["all"] + [k for k in stats if k != "all"]
    for key in order:
        s = stats[key]
        if not s["n"]:
            continue
        l2 = f"{s['reach']:>9.3f}" if "reach" in s else f"{'-':>9}"
        print(
            f"{key:<18}{s['n']:>4}{s['hit']:>10.3f}{s['recall']:>12.3f}"
            f"{s['full']:>12.3f}{s['mrr']:>9.3f}{l2}"
        )

    gate_recall, gate_mrr = GATE_RECALL, GATE_MRR
    gate_full = 0.95  # 线上参考线，尚未写入 models.yaml（见 docs/stage2-retrieval.md §四）
    overall = stats["all"]
    print()
    ok_r = overall["recall"] >= gate_recall
    ok_m = overall["mrr"] >= gate_mrr
    ok_f = overall["full"] >= gate_full
    print(f"门禁 Recall{tag} ≥ {gate_recall}: {'PASS' if ok_r else 'FAIL'}（{overall['recall']:.3f}）")
    print(f"门禁 MRR ≥ {gate_mrr}: {'PASS' if ok_m else 'FAIL'}（{overall['mrr']:.3f}）")
    print(f"参考 全覆盖{tag} ≥ {gate_full}: {'PASS' if ok_f else 'FAIL'}（{overall['full']:.3f}）")

    fails = [r for r in rows if r["recall"] < 1.0]
    if fails and args.show:
        print(f"\n--- 未完全召回 {len(fails)} 条，按 recall 升序展示 {min(args.show, len(fails))} 条 ---")
        for r in sorted(fails, key=lambda x: x["recall"])[: args.show]:
            print(f"[{r['id']}] {r['q']}")
            print(f"    gold={r['gold']}  top{args.k}={r['top']}")

    judged = [r for r in rows if r["reach"] is not None]
    if judged:
        reached = [r for r in judged if r["reach"]]
        both = [r for r in judged if r["reach"] and r["hit"]]
        print(f"\n=== L2 组合可达（指标声明的粒度 ⊇ 问题维度）===")
        print(f"判定 {len(judged)} 条（另 {len(rows) - len(judged)} 条无指标×维度约束，不参与）")
        print(f"  可算        : {len(reached):>3}/{len(judged)} = {len(reached)/len(judged):.3f}")
        print(f"  找对且可算  : {len(both):>3}/{len(judged)} = {len(both)/len(judged):.3f}")
        bad = [r for r in judged if not r["reach"]]
        if bad and args.show:
            print(f"  不可算 {len(bad)} 条，展示 {min(args.show, len(bad))} 条：")
            for r in bad[: args.show]:
                print(f"  [{r['id']}] {r['q']}")
                print(f"      {r['why']}")

    out = ROOT / args.json
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(
        json.dumps(
            {"backend": backend_name, "k": args.k, "stats": stats, "rows": rows},
            ensure_ascii=False,
            indent=1,
        ),
        encoding="utf-8",
    )
    print(f"\n明细已写 {out.relative_to(ROOT)}")
    return 0 if (ok_r and ok_m) else 1


if __name__ == "__main__":
    raise SystemExit(main())
