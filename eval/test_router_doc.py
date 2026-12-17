#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""doc 分支（知识库出口）的门禁断言。

为什么这条要有独立脚本，而不是并进 `router_eval.py`：
  `router_eval.py` 算的是**准确率**（既有 148 题判得对不对）。这里守的是另一件事——
  **新出口不许抢既有出口的活**。两者的失败形态不同：
  准确率掉了看得见（分数动），抢单不掉分却答错（用户问昨天的数，拿到一篇流程文档），
  后者只在「按出口分组看结果」时才暴露。所以单列，且必须能在 CI 里红。

四组断言：
  1. 四值封闭：`route()` 只许返回 sql / caliber / clarify / doc，不许出现第五个
  2. 零抢单：既有取数/口径题（148 条）一条都不许被判 doc
  3. 有覆盖：`kb_queries.yaml` 里 doc 判中数 ≥ 40（不是「越多越好」，是「别退化成摆设」）
  4. 口径优先：问「怎么算 / 能不能加」的题不许被判 doc（这一类是 caliber 的地盘）

第 3 条的 40 不是目标值，是**底线值**。当前实测 46 条，写 40 是给词表调整留余量；
写成 46 会让「少捞一条就红」变成日常噪音——门禁该拦的是退化，不是波动。
"""

from __future__ import annotations

import sys
from collections import Counter
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from adquest.generation.router import metric_vocab, route  # noqa: E402
from adquest.retrieval.units import load_schema  # noqa: E402

OK, BAD = "PASS", "FAIL"
rows: list[tuple[str, str, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    rows.append((name, OK if ok else BAD, detail))


def main() -> int:
    vocab = metric_vocab(load_schema())

    # 汇总所有「现有出口」的题：手写（含留出、含冻结）+ 真实问法。
    # **冻结批也要查**：它是唯一没被用来调规则的样本，抢单在这里出现说明规则过拟合到词表了。
    hand = yaml.safe_load((ROOT / "eval" / "router_queries.yaml").read_text(encoding="utf-8"))
    real = yaml.safe_load((ROOT / "eval" / "real_queries.yaml").read_text(encoding="utf-8"))
    existing = list(hand.get("entries") or [])
    existing += [e for e in (real.get("entries") or real.get("queries") or [])
                 if str(e.get("expect")) in ("sql", "caliber", "clarify")]

    kb = yaml.safe_load((ROOT / "eval" / "kb_queries.yaml").read_text(encoding="utf-8"))
    kb_entries = kb.get("queries") or kb

    # ---- 1. 四值封闭
    allowed = {"sql", "caliber", "clarify", "doc"}
    seen = {route(str(e["q"]), vocab).route for e in existing + kb_entries}
    check("route() 只返回四个既定值", seen <= allowed, f"实际出现 {sorted(seen - allowed)}" if seen - allowed else "")

    # ---- 2. 零抢单
    leaks = [e for e in existing
             if str(e.get("expect")) in ("sql", "caliber") and route(str(e["q"]), vocab).route == "doc"]
    check("既有取数/口径题不被判 doc", not leaks,
          f"{len(leaks)} 条被抢：" + "; ".join(f"{e['q'][:18]}" for e in leaks[:3]) if leaks else "")

    # ---- 3. 覆盖率底线
    got = [e for e in kb_entries if route(str(e["q"]), vocab).route == "doc"]
    check("知识库题 doc 判中 ≥ 40", len(got) >= 40, f"实际 {len(got)}/{len(kb_entries)}")

    # ---- 4. 口径题优先于 doc
    # 这几条是**手工挑的**，不是从 kb_queries 筛的：它们都同时带「能不能」这种 doc 谓词
    # 和明确的「加不加得起来」口径诉求。挑出来的目的就是压住 doc 层别越界。
    cal_first = [
        "激活率能不能跨天直接相加",
        "复访 UV 能跨天求和吗",
        "这个量能不能跨天加",
        "7天的量和7个单日加起来一样吗",
    ]
    wrong = [q for q in cal_first if route(q, vocab).route != "caliber"]
    check("口径诉求优先于 doc", not wrong,
          "判错：" + "; ".join(f"{q}→{route(q, vocab).route}" for q in wrong) if wrong else "")

    # ---- 报数
    dist = Counter(route(str(e["q"]), vocab).route for e in kb_entries)
    print(f"知识库题分流：{dict(dist)}（doc 覆盖 {len(got)}/{len(kb_entries)}）\n")
    w = max(len(n) for n, _, _ in rows)
    for name, st, detail in rows:
        print(f"  [{st}] {name:<{w}}  {detail}")
    n_bad = sum(1 for _, st, _ in rows if st == BAD)
    print(f"\n{doc_gate_line(n_bad, len(rows))}")
    return 0 if n_bad == 0 else 1


def doc_gate_line(n_bad: int, n: int) -> str:
    return f"门禁（doc 分支）：{n - n_bad}/{n} 通过" + (" PASS" if n_bad == 0 else f" FAIL（{n_bad} 项红）")


if __name__ == "__main__":
    sys.exit(main())
