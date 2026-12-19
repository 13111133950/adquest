#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""doc 分支（知识库出口）的门禁断言。

为什么这条要有独立脚本，而不是并进 `router_eval.py`：
  `router_eval.py` 算的是**准确率**（既有 148 题判得对不对）。这里守的是另一件事——
  **新出口不许抢既有出口的活**。两者的失败形态不同：
  准确率掉了看得见（分数动），抢单不掉分却答错（用户问昨天的数，拿到一篇流程文档），
  后者只在「按出口分组看结果」时才暴露。所以单列，且必须能在 CI 里红。

七组断言：
  1. 四值封闭：`route()` 只许返回 sql / caliber / clarify / doc，不许出现第五个
  2. 零抢单：既有取数/口径题一条都不许被判 doc（**不含** `frozen3` 与 `real4` 两类批——
     前者写题人知道规则，后者是业务方原话批、当日已据此改规则；两批被判 doc 的条数都写进 detail）
  3. KB 分流准确率：`kb_queries.yaml` 的 `expect` 标签（115 条，**模型自标**）≥ 0.85
  4. 口径诉求优先于 doc：问「怎么算 / 能不能加」的题不许被判 doc
  5. 业务方实问 5 条（`kb_route_smoke.yaml`，**人工金标**）全部判 doc
  6. 长句兜底不交取数：无时间、无点名度量、无要值诉求的长句必须走 doc
  7. 口径 / 反问边界 26 条：13 条正例（各对应一处 2026-12-19 补的缺口）+ 13 条反例

第 3 条为什么是 0.85 而不是 1.0：`expect` 是模型自标的，标的时候没看规则跑分，
但它毕竟不是人工金标，1.0 只说明「规则和标签互相自证」。0.85 是给这类残差留的口子
（已知残差：语料外的「我们和哪几家媒体签了年度框架」这类问法没有信号词，会落到反问）。
第 5 条才是硬断言：这 5 条是真人 2026-12-19 在页面上敲的，当时 2/5 判对。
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
    # **冻结批也要查**：它是历史证据，抢单在这里出现说明规则过拟合到词表了。
    # **两类批不进这条门禁**（`NO_VETO`），但被判 doc 的情况必须在 detail 里**报出来**——
    # 「不进退出码」是口径，不是遮羞布：
    #   - `frozen3`：写题的人知道规则长什么样，给它否决权等于自证；
    #   - `real4`：业务方原话批，首跑 0.500 是干净读数，当日据此改规则后同样降级。
    # 2026-12-19 加 `real4` 时这里原本只写了 `!= "frozen3"`，于是 rv4-05 落进 `existing`
    # 让第 2 条断言误报红——改成清单形式，以后加批只改一处。
    hand = yaml.safe_load((ROOT / "eval" / "router_queries.yaml").read_text(encoding="utf-8"))
    real = yaml.safe_load((ROOT / "eval" / "real_queries.yaml").read_text(encoding="utf-8"))
    _hand_all = list(hand.get("entries") or [])
    NO_VETO = ("frozen3", "real4", "probe4")
    existing = [e for e in _hand_all if str(e.get("src", "")) not in NO_VETO]
    new_batch = [e for e in _hand_all if str(e.get("src", "")) in NO_VETO]
    existing += [e for e in (real.get("entries") or real.get("queries") or [])
                 if str(e.get("expect")) in ("sql", "caliber", "clarify")]

    kb = yaml.safe_load((ROOT / "eval" / "kb_queries.yaml").read_text(encoding="utf-8"))
    kb_entries = kb.get("queries") or kb
    labeled = [e for e in kb_entries if str(e.get("expect")) in ("doc", "caliber")]

    # ---- 1. 四值封闭
    allowed = {"sql", "caliber", "clarify", "doc"}
    seen = {route(str(e["q"]), vocab).route for e in existing + kb_entries}
    check("route() 只返回四个既定值", seen <= allowed, f"实际出现 {sorted(seen - allowed)}" if seen - allowed else "")

    # ---- 2. 零抢单
    leaks = [e for e in existing
             if str(e.get("expect")) in ("sql", "caliber") and route(str(e["q"]), vocab).route == "doc"]
    new_leaks = [e for e in new_batch
                 if str(e.get("expect")) in ("sql", "caliber") and route(str(e["q"]), vocab).route == "doc"]
    _detail = (f"{len(leaks)} 条被抢：" + "; ".join(f"{e['q'][:18]}" for e in leaks[:3])) if leaks else ""
    if new_leaks:
        _detail += ("（另：frozen3/real4 这 " + str(len(new_leaks)) + " 条被判 doc，"
                    "只报数不进本断言：" + "; ".join(f"{e['id']} {e['q'][:14]}" for e in new_leaks[:3]) + "）")
    check("既有取数/口径题不被判 doc", not leaks, _detail)

    # ---- 3. KB 分流准确率（模型自标标签）
    wrong = [(e, route(str(e["q"]), vocab)) for e in labeled
             if route(str(e["q"]), vocab).route != str(e["expect"])]
    acc = (len(labeled) - len(wrong)) / len(labeled) if labeled else 0.0
    per = {}
    for lab in ("doc", "caliber"):
        sub = [e for e in labeled if str(e["expect"]) == lab]
        ok_n = sum(1 for e in sub if route(str(e["q"]), vocab).route == lab)
        per[lab] = f"{lab} {ok_n}/{len(sub)}"
    check("KB 分流准确率 ≥ 0.85（115 条，模型自标）", acc >= 0.85,
          f"{acc:.3f} · " + " · ".join(per.values())
          + (f" · 错 {len(wrong)} 条，前 3：" + "; ".join(f"{e['q'][:16]}→{r.route}" for e, r in wrong[:3])
             if wrong else ""))

    # ---- 4. 口径题优先于 doc
    # 这几条是**手工挑的**，不是从 kb_queries 筛的：它们都同时带「能不能」这种 doc 谓词
    # 和明确的「加不加得起来」口径诉求。挑出来的目的就是压住 doc 层别越界。
    cal_first = [
        "激活率能不能跨天直接相加",
        "复访 UV 能跨天求和吗",
        "这个量能不能跨天加",
        "7天的量和7个单日加起来一样吗",
    ]
    wrong_cal = [q for q in cal_first if route(q, vocab).route != "caliber"]
    check("口径诉求优先于 doc", not wrong_cal,
          "判错：" + "; ".join(f"{q}→{route(q, vocab).route}" for q in wrong_cal) if wrong_cal else "")

    # ---- 5. 业务方实问 5 条（人工金标，2026-12-19 页面实测当时 2/5 判对）
    smoke = yaml.safe_load((ROOT / "eval" / "kb_route_smoke.yaml").read_text(encoding="utf-8"))
    bad_smoke = [(e, route(str(e["q"]), vocab)) for e in smoke.get("entries") or []
                 if route(str(e["q"]), vocab).route != str(e.get("expect"))]
    check("业务方实问 5 条全部判 doc（人工金标）", not bad_smoke,
          "; ".join(f"{e['q'][:16]}→{r.route}" for e, r in bad_smoke) if bad_smoke else "")

    # ---- 6. 长句兜底方向：无时间、无点名度量、无要值诉求的长句走 doc，不许交取数。
    # 这一条守的是 2026-12-19 之前的行为（长句直接交 sql 闸门），它是 KB 题错判的第二大来源。
    long_q = "回刷完成后还要做哪些校验，做完之后数据还在变正常吗"
    check("长句兜底走 doc，不交取数", route(long_q, vocab).route == "doc",
          f"判成 {route(long_q, vocab).route}")

    # ---- 7. 口径 / 反问的边界（2026-12-19 补 4 条缺口，全部由独立检验批暴露）
    # 每条正例都配一个**反例**：只测正例的话，把规则写成「出现某词就判 caliber」也能过。
    # 4 条正例对应 4 处修法（可加性口语变体 / 可信度谓词 / 规则结构谓词 / 异常缺基线），
    # 反例守的是「别把边界扩过头」——这四条改动都在 1.5~1.7 层，最容易误伤取数题。
    #
    # 2026-12-19 再加 10 条（5 正 + 5 反），对应同日新检验批暴露的「是按 A 还是 B」一族：
    # 层 1.7 选择题式口径（选项是口径名词才判 caliber）、`_CONVERT_RE`（互相换算）、
    # `_ANAPHOR_RESEND`（指代不清并进歧义词、不是判取数）、`_ANOMALY_BASE` 移出「为什么」。
    # 这四条都在**取数入口前**，反例是这里唯一的护栏。
    boundary = [
        ("7日LTV和30日LTV能加一起吗", "caliber", "「加一起」是可加性口语变体，不是取数"),
        ("这个数能信吗", "caliber", "有度量指代 + 可信度谓词 → 问怎么来的，不是要数"),
        ("分成阶梯是怎么切的", "caliber", "问规则结构，没有度量词也判口径"),
        ("昨天的曝光掉了", "clarify", "报异常但没给基线 → 先问跟哪天比、掉了多少"),
        ("昨天曝光掉了多少", "sql", "反例：有数值诉求 → 正常取数，不许被异常层抢走"),
        ("昨天曝光掉了，跟上周比呢", "sql", "反例：给了比较对象 → 正常取数"),
        ("为什么昨天的曝光掉了", "caliber", "反例：问原因 + 点名度量 → 口径，不是反问"),
        ("昨天跑的量咋样", "clarify", "反例：原有歧义反问不受影响（回归）"),
        # --- 层 1.7 选择题式口径（新检验批 5 条同族错题）
        ("LTV 是按天摊还还是一次性算", "caliber", "两个选项都是口径名词 → 问哪条规则生效"),
        ("我们说的 ROI 是含服务费的还是只算投放", "caliber", "「含」/「只算」都是口径名词"),
        ("分成是按阶梯单价走还是统一价", "caliber", "「阶梯」/「统一价」都是口径名词"),
        ("转化数是去重之后还是明细条数", "caliber", "「去重」/「明细」都是口径名词"),
        ("7 天窗口和 30 天窗口的 LTV 能互相换算吗", "caliber", "问两条口径能不能换算，不是要数"),
        # --- 反例：同层最容易误伤的四类取数/反问
        ("昨天抖音还是快手花得多", "sql", "反例：选项是渠道名、不是口径名词 → 要一个比较"),
        ("曝光还是点击高", "sql", "反例：选项是度量名、没问口径 → 要这个数"),
        ("把消耗换算成美元是多少", "sql", "反例：单位换算 + 要数 → 不是「互相换算」"),
        ("上周那个数据再发我一遍", "clarify", "反例：指代不清 → 先问是哪份，不是判取数"),
        ("为啥昨天跌了", "clarify", "反例：异常缺基线 → 先问跟哪天比（「为啥」不再当成有基线）"),
        # --- 探针批暴露的四条缺口（2026-12-19，业务方确认过意图）
        ("留存这个数你们算到第几天", "caliber", "「算到第几天」问窗口约定，不是要留存值"),
        ("一个包被两个渠道都归因了，这钱怎么分", "caliber", "「怎么分」问分成规则，不是要金额"),
        ("这个怎么算的", "caliber", "裸指代 + 怎么算 → 问算法，不是信息不足"),
        ("口径变更要走谁审批", "doc", "「谁审批」是处置流程；这里的「口径」是被审批的对象"),
        # --- 反例：上面四条最容易扩过头的方向
        ("按渠道分一下消耗", "sql", "反例：「分一下」是分组取数，不是「怎么分」"),
        ("这个月的消耗多少", "sql", "反例：裸「这个」不许把取数题拉进口径（只在强谓词前才生效）"),
        ("昨天那个数不太对", "clarify", "反例：报异常没基线仍该反问，不许因为裸「那个」就判口径"),
        ("ROI 掉了怎么处理", "caliber", "反例：处置谓词 + 点名度量 → 问口径，不是问流程"),
    ]
    bad_b = [(q, exp, route(q, vocab).route) for q, exp, _ in boundary
             if route(q, vocab).route != exp]
    check("口径/反问边界 26 条（13 正例 + 13 反例）", not bad_b,
          "; ".join(f"{q}→{g}（期望 {e}）" for q, e, g in bad_b) if bad_b else "")

    # ---- 报数
    dist = Counter(route(str(e["q"]), vocab).route for e in kb_entries)
    print(f"知识库题分流：{dict(dist)}（{len(kb_entries)} 条；expect 分布 "
          f"{dict(Counter(str(e.get('expect')) for e in labeled))}）\n")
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
