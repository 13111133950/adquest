"""知识库检索评测（项目二 · 阶段 2 门禁）。

## 四个指标怎么定义，以及为什么这么定义

    Recall@5  —— 每条题 gold 被召回到前 5 的比例，取平均。多跳题两个 gold 都要在。
    MRR@10    —— 第一个 gold 命中的倒数排名，取平均。看「排得准不准」。
    RefuseSep —— 无答案题的最高相似度 vs 有答案题的最低命中相似度，看能不能分开。
    Leak      —— 越权题：不该看到的块有没有进 top-k。这一阶段只报告，不设门禁。

Recall 与 MRR 分开报，因为它们会背离：把 recall 做上去的办法是「多召回」，
而多召回会把不相关的块塞进前排、把 MRR 拉下来。只看 recall 会奖励「什么都召回」。

## 为什么无答案题不进 Recall

无答案题没有 gold 可召回，把它算进 Recall 等于要求「检索出空集」——
那考的是阈值不是排序，混在一起会把两个问题压成一个数字。
单独用 `RefuseSep` 报：它衡量「有答案题的最低命中分」是否高于「无答案题的最高分」。
两者一旦重叠，任何阈值都会同时误拒和误答。

## 四档的名字与各自要证明的事

    bm25        零模型基线。它高，说明这批题靠字面就能答；那向量与 rerank 的增益要重新评估。
    hybrid      + 向量。增益应主要体现在「问法与正文用词不一致」的题上（口语题）。
    hybrid+rr   + 精排。**这一档要能证明自己有增益，否则就该去掉这层依赖。**
                取数链路上 rerank 实测有害，所以这里不预设它有用。
    hybrid+rr+q + 改写。改写由本脚本喂固定的改写串（不调模型），
                为的是让「改写带来的增益」可复现、可对比。

用法：
    uv run python eval/kb_recall.py                    # 前两档（不需要 rerank 服务）
    uv run python eval/kb_recall.py --all              # 四档
    uv run python eval/kb_recall.py --show 10 --json build/kb_recall.json
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from adquest.kb.search import KBIndex  # noqa: E402

QUERIES = ROOT / "eval" / "kb_queries.yaml"
BUILD = ROOT / "build"

# 门禁线（写在这里而不是 yaml，避免有人为了让数字过线去改配置）
GATE_RECALL = 0.90
GATE_MRR = 0.70

# 改写档的固定改写表：不调模型，按关键词扩写。
# 为什么不调 LLM 改写：这一阶段只测检索，改写若调模型，改进就分不清是
# 「检索更强」还是「改写更好」。固定表让增益可归因、可复现。
REWRITES = {
    "结算": "结算单 封账 对账 媒体账单",
    "归因": "归因窗口 末次点击 跨期归属",
    "预算": "日预算 月度分配 超投 调增 调减",
    "素材": "送审 自查表 审核 作废 素材台账",
    "权限": "权限域 分级 越权 审计日志 受限级",
    "大促": "大促 特殊时期 口径冻结 同期对比",
    "故障": "故障等级 止损 复盘 恢复公告",
    "报表": "报表 取数工具 时间窗 维度 导出",
    "留存": "留存期 归档 销毁 备份",
    "外部": "三方监测 外部数据 媒体回传 行业报告",
}


def rewrite_for(q: str) -> list[str]:
    """按题面关键词给出额外查询串。命中多个就都给，都不命中返回空。"""
    return [v for k, v in REWRITES.items() if k in q]


def load_queries() -> list[dict]:
    data = yaml.safe_load(QUERIES.read_text(encoding="utf-8")) or {}
    qs = data.get("queries") or []
    if not qs:
        raise SystemExit(f"{QUERIES} 里没有 queries")
    return qs


def evaluate(idx: KBIndex, qs: list[dict], mode: str, k: int = 10) -> dict:
    rows = []
    for item in qs:
        q = str(item["q"])
        gold = list(item.get("gold") or [])
        got = idx.search(q, k=k, mode=mode, acl=None,
                         rewrites=rewrite_for(q) if mode.endswith("+q") else None)
        ids = [h.chunk_id for h in got]

        hit_ranks = {g: (ids.index(g) + 1) for g in gold if g in ids}
        top5 = ids[:5]
        recall5 = (sum(1 for g in gold if g in top5) / len(gold)) if gold else None
        rr = (1.0 / min(hit_ranks.values())) if hit_ranks else 0.0

        rows.append({
            "q": q,
            "type": item.get("type"),
            "gold": gold,
            "top": ids[:5],
            "recall5": recall5,
            "rr": rr,
            "top1_score": got[0].score if got else 0.0,
            # 拒答阈值必须用**余弦**标定，不能用 RRF 分数。
            # RRF 只在 1/61~2/61 的窄带里，它的高低只表示「两路排名都靠前」，
            # 完全不表达「真的相关」——拿它定阈值会出现「无答案题 0.0328 >
            # 有答案题 0.0299」这种必然重叠，且换个语料就变。
            "top1_cos": got[0].cos if got else 0.0,
            "top3_cos": [round(h.cos, 4) for h in got[:3]],
            "missing": [g for g in gold if g not in ids],
        })
    return {"mode": mode, "k": k, "rows": rows, **aggregate(rows)}


def aggregate(rows: list[dict]) -> dict:
    scored = [r for r in rows if r["recall5"] is not None]
    by_type: dict[str, dict] = {}
    for t in sorted({r["type"] for r in scored}):
        rs = [r for r in scored if r["type"] == t]
        by_type[t] = {
            "n": len(rs),
            "recall5": round(sum(r["recall5"] for r in rs) / len(rs), 4),
            "mrr": round(sum(r["rr"] for r in rs) / len(rs), 4),
        }
    pos = [r["top1_cos"] for r in scored]
    noans = [r["top1_cos"] for r in rows if r["type"] == "noanswer"]
    cal = [r["top1_cos"] for r in rows if r["type"] == "caliber"]
    # 可分性用**分位数**而不是极值：80 条题里只要各有一条极端值，
    # 极值判据就恒为「不可分」，那这个指标就永远在报同一个结论、失去信息量。
    # 用 p10/p90 看「绝大多数」的分布，尾部离群单独报条数。
    def pct(xs: list[float], p: float) -> float | None:
        if not xs:
            return None
        s = sorted(xs)
        idx = min(len(s) - 1, max(0, int(round((len(s) - 1) * p))))
        return round(s[idx], 4)

    return {
        "n_scored": len(scored),
        "recall5": round(sum(r["recall5"] for r in scored) / len(scored), 4) if scored else 0.0,
        "mrr": round(sum(r["rr"] for r in scored) / len(scored), 4) if scored else 0.0,
        "by_type": by_type,
        # 拒答阈值的标定材料。余弦是有意义的绝对量（同一空间里可比较），
        # 与 RRF 分数不同——后者只表达排名，不表达相关度。
        "cos_pos_p10": pct(pos, 0.10),
        "cos_pos_min": round(min(pos), 4) if pos else None,
        "cos_neg_max": round(max(noans), 4) if noans else None,
        "cos_neg_p90": pct(noans, 0.90),
        "cos_caliber_max": round(max(cal), 4) if cal else None,
        "separated": bool(pos and noans and pct(pos, 0.10) > pct(noans, 0.90)),
        # 极值重叠的条数：直接告诉阶段 3 「阈值取中间会有几条误判」
        "overlap_n": (sum(1 for c in noans if c > min(pos)) if pos and noans else None),
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="知识库检索四档评测")
    ap.add_argument("--all", action="store_true", help="跑四档（含 rerank 与改写）")
    ap.add_argument("--show", type=int, default=0, help="打印前 N 条失败样例")
    ap.add_argument("--json", default=str(BUILD / "kb_recall.json"))
    args = ap.parse_args()

    qs = load_queries()
    idx = KBIndex.load()
    if idx.vector_error:
        print(f"(向量不可用，退化为只有 BM25：{idx.vector_error})")
    print(f"题集 {len(qs)} 条 · 检索池 {len(idx.kids)} 子块 · 向量 "
          f"{len(idx.vectors)} 维 {len(idx.vectors[0]) if idx.vectors else 0}\n")

    modes = ["bm25", "hybrid"] + (["hybrid+rr", "hybrid+rr+q"] if args.all else [])
    results = {}
    print(f"{'档':<13}{'Recall@5':>10}{'MRR':>8}{'有答p10':>10}{'有答min':>10}"
          f"{'无答p90':>10}{'无答max':>10}{'可分':>6}")
    for mode in modes:
        before = getattr(idx, "rerank_fail", 0)
        r = evaluate(idx, qs, mode)
        # 这一档精排失败了几次。非 0 时这档的数字是「部分精排」的混合物，
        # 不能当结论用——必须重跑或直接标为无效，而不是写进文档当基线。
        r["rerank_fail"] = getattr(idx, "rerank_fail", 0) - before
        results[mode] = r
        sep = "是" if r["separated"] else "否"
        flag = f"  ({r['rerank_fail']} 条精排失败·数字无效)" if r["rerank_fail"] else ""
        print(f"{mode:<13}{r['recall5']:>10.4f}{r['mrr']:>8.4f}"
              f"{str(r['cos_pos_p10']):>10}{str(r['cos_pos_min']):>10}"
              f"{str(r['cos_neg_p90']):>10}{str(r['cos_neg_max']):>10}{sep:>6}{flag}")

    best = max(results, key=lambda m: (results[m]["recall5"], results[m]["mrr"]))
    print(f"\n按 Recall@5 选最优档：**{best}**（recall {results[best]['recall5']:.4f} / "
          f"mrr {results[best]['mrr']:.4f}）")

    # 有档位精排失败时，先说清楚哪几档的数字不能用，再报「最优档」——
    # 否则读者会先看到结论、再去理解脚注。顺序反了，结论就被当成了事实。
    dirty = {m: r["rerank_fail"] for m, r in results.items() if r.get("rerank_fail")}
    if dirty:
        print("\n**警告：以下档位本轮有精排失败，数字是「部分精排」的混合物，不能当基线：**")
        for m, n in dirty.items():
            print(f"  {m}: {n} 条失败（回退为未精排顺序）")
        print("  重跑直到 0 条失败，或把该档标为无效——不要在文档里写这一轮的数。")

    print("\n分类型（各档）：")
    types = sorted({t for r in results.values() for t in r["by_type"]})
    print("  " + f"{'类型':<10}" + "".join(f"{m:>14}" for m in modes))
    for t in types:
        line = f"  {t:<10}"
        for m in modes:
            v = results[m]["by_type"].get(t)
            line += f"{v['recall5']:>8.3f}/{v['mrr']:<5.3f}" if v else f"{'-':>14}"
        print(line)

    if args.show:
        print(f"\n失败样例（最优档 {best}，各类型取前 {args.show} 条）：")
        shown = 0
        for r in results[best]["rows"]:
            if r["recall5"] is not None and r["recall5"] < 1.0:
                print(f"  [{r['type']}] {r['q']}")
                print(f"     缺 {r['missing']} · top5 {r['top']}")
                shown += 1
                if shown >= args.show:
                    break
        if not shown:
            print("  （无失败）")

    BUILD.mkdir(exist_ok=True)
    Path(args.json).write_text(
        json.dumps({"generated_modes": modes, "best": best, "results": results},
                   ensure_ascii=False, indent=1), encoding="utf-8")

    # 门禁只判最优档——一档都没过线才是真失败。
    # 不逐档设线：hybrid 比 bm25 低不构成失败，那只是「这一档没用」，
    # 该做的是去掉这层依赖，不是报警。
    r = results[best]
    fails = []
    if r["recall5"] < GATE_RECALL:
        fails.append(f"Recall@5 {r['recall5']:.4f} < {GATE_RECALL}")
    if r["mrr"] < GATE_MRR:
        fails.append(f"MRR {r['mrr']:.4f} < {GATE_MRR}")
    if fails:
        print("\nFAIL · " + "；".join(fails))
        return 1
    print(f"\nPASS · {best} Recall@5 {r['recall5']:.4f} ≥ {GATE_RECALL} · "
          f"MRR {r['mrr']:.4f} ≥ {GATE_MRR}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
