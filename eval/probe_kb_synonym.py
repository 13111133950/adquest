# -*- coding: utf-8 -*-
"""探针：query 侧口语→书面同义扩展，对全量题集的影响（2026-12-18）。

**结论已定：无增益，不落地。** 这个文件保留下来是为了让结论可复现——
以后再有人想「加个同义词表应该能救多跳题吧」，先跑一遍这个，别凭直觉改产品代码。

实测（83 题）：Recall@5 0.9632 → 0.9485（−0.0147），MRR 0.9056 → 0.9314（+0.0257），
而目标指标 multihop Recall 0.792 → 0.792（**一点没动**）。按验收条件判为无增益。

诊断结论：扩展串本身有效（「多久有人处理」单独检索能把 gold 排到第 1，cos 0.736），
是融合把它稀释了；权重 0.5→3.0 扫描单调劣化。真正的问题可能在 gold 标注，
见 `docs/stage-kb-1-3.md` §2.3（四）。

做法：多查询 RRF（与 hybrid+rr+q 同一套融合，权重 1.0 / 0.5），
扩写串由「口语词 → 书面词」映射生成，**原查询永远保留**。

跑法：uv run python eval/probe_kb_synonym.py
"""
from __future__ import annotations

import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from adquest.kb.search import KBIndex  # noqa: E402

# 口语 → 书面。只收「同义」关系，不收「同域联想」——
# 前者是同一个概念的另一种说法（对不上 = 不一致），后者是相邻概念（对账 → 返点）。
# 联想词会让检索漂移到同篇文档的其他节，这正是固定改写表零增益的原因。
SYN = {
    "对不上": "不一致 差异",
    "差钱": "差异 金额不一致",
    "找谁": "责任方 责任人 由谁处理",
    "谁管": "责任方 责任人",
    "什么流程": "处理流程 步骤 先后顺序",
    "按什么流程": "处理流程 步骤",
    "响应": "处理时限 多久有人处理",
    "多久有人": "多久有人处理 时限 响应",
    "判定线": "差异范围 阈值 视为正常波动",
    "放宽": "调整 变更",
    "要不要": "是否需要",
    "重算": "重刷 重算历史",
    "改": "变更 调整",
    "怎么算": "计算方式 口径",
    "能不能": "是否允许",
    "算给谁": "归属 归因",
}


def expands(q: str) -> list[str]:
    """命中多个口语词就给多串，每串只替换一个概念（避免一次全替换后语义漂移）。"""
    out = []
    for k, v in SYN.items():
        if k in q:
            out.append(v)
    return out


def run(idx: KBIndex, qs: list[dict], mode: str, use_syn: bool, k: int = 10) -> dict:
    rec, mrr, rows = [], [], []
    for item in qs:
        q = str(item["q"])
        gold = list(item.get("gold") or [])
        got = idx.search(q, k=k,
                         mode="hybrid+rr+q" if use_syn else mode,
                         acl=None,
                         rewrites=expands(q) if use_syn else None)
        ids = [h.chunk_id for h in got]
        r5 = (sum(1 for g in gold if g in ids[:5]) / len(gold)) if gold else None
        hit = [ids.index(g) + 1 for g in gold if g in ids]
        rr = 1.0 / min(hit) if hit else 0.0
        if r5 is not None:
            rec.append(r5)
            mrr.append(rr)
        rows.append({"q": q, "type": item.get("type"), "r5": r5, "rr": rr,
                     "top": ids[:5], "gold": gold})
    by_type: dict[str, list] = {}
    for r in rows:
        if r["r5"] is not None:
            by_type.setdefault(r["type"], []).append(r)
    return {
        "recall5": sum(rec) / len(rec) if rec else 0.0,
        "mrr": sum(mrr) / len(mrr) if mrr else 0.0,
        "n": len(rec),
        "by_type": {t: (sum(x["r5"] for x in v) / len(v),
                        sum(x["rr"] for x in v) / len(v), len(v))
                    for t, v in by_type.items()},
        "rows": rows,
    }


def main() -> int:
    idx = KBIndex.load()
    qs = (yaml.safe_load((ROOT / "eval" / "kb_queries.yaml").read_text(encoding="utf-8"))
          or {}).get("queries") or []

    base = run(idx, qs, "hybrid", use_syn=False)
    prob = run(idx, qs, "hybrid+rr+q", use_syn=True)

    print(f"题集 {len(qs)} 条 · 检索池 {len(idx.kids)} 子块")
    print(f"\n{'':<10}{'Recall@5':>10}{'MRR':>9}")
    print(f"{'hybrid':<10}{base['recall5']:>10.4f}{base['mrr']:>9.4f}")
    print(f"{'+syn':<10}{prob['recall5']:>10.4f}{prob['mrr']:>9.4f}")
    print(f"{'差':<10}{prob['recall5'] - base['recall5']:>+10.4f}"
          f"{prob['mrr'] - base['mrr']:>+9.4f}")

    print(f"\n{'类型':<10}{'n':>4}{'hybrid':>16}{'+syn':>16}")
    for t in sorted(set(base["by_type"]) | set(prob["by_type"])):
        b = base["by_type"].get(t)
        p = prob["by_type"].get(t)
        if not b or not p:
            continue
        print(f"{t:<10}{b[2]:>4}{b[0]:>9.3f}/{b[1]:<6.3f}{p[0]:>9.3f}/{p[1]:<6.3f}")

    print("\n变化明细（r5 或 rr 有变的）：")
    changed = 0
    for b, p in zip(base["rows"], prob["rows"]):
        if b["r5"] is None:
            continue
        if abs((p["r5"] or 0) - (b["r5"] or 0)) < 1e-9 and abs(p["rr"] - b["rr"]) < 1e-9:
            continue
        d5 = (p["r5"] or 0) - (b["r5"] or 0)
        dr = p["rr"] - b["rr"]
        mark = "↑" if (d5 > 0 or (d5 == 0 and dr > 0)) else "↓"
        changed += 1
        print(f"  {mark} [{b['type']}] {b['q']}")
        print(f"      r5 {b['r5']:.3f}→{p['r5']:.3f}  rr {b['rr']:.3f}→{p['rr']:.3f}")
    if not changed:
        print("  （零变化）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
