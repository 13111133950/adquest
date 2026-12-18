#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""阶段 4 冲突裁决自测（确定性，不调模型，进离线门禁）。

守四类场景 + 一条链路：
  1. 版本冲突 · 当天在两版之间（today=2026-12-17）：旧版现行、新版未生效；
     两版都进裁决，现行版判 old，两版都要说。
  2. 版本冲突 · 换时点（today=2027-01-02）：旧版已失效、新版现行，preferred 翻转。
  3. 同级张力：同为业务文档、内容有张力 → 不设 preferred，必须两说并列。
  4. 跨层冲突：权威度不同 → 按 authority_order 高者优先，并注明另一层。
  5. 单块过期提醒：只召回已失效的旧版 → stale 提醒且给出替代者。
  6. 链路：`KBAnswerer.ask()` 必须把裁决拼进提示词，且 to_dict 暴露 conflicts。

若不守这几条会怎样：模型静默选一版，答案读起来通顺、引用编号也合法，
引用闸查「编号在不在上下文里」查不出「少说了一版」——比答错更难发现。
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from adquest.kb.answer import KBAnswerer, render_prompt  # noqa: E402
from adquest.kb.arbitrate import arbitrate, format_arbitration  # noqa: E402
from adquest.kb.search import KBIndex  # noqa: E402

OKS: list[str] = []
FAILS: list[str] = []


def ok(m: str) -> None:
    OKS.append(m)


def bad(m: str) -> None:
    FAILS.append(m)


def main() -> int:
    idx = KBIndex.load()
    by_id = idx.by_id

    def hit(cid: str) -> dict:
        if cid not in by_id:
            raise SystemExit(f"缺块 {cid}（语料被改过）")
        return by_id[cid]

    # ------------------------------------------------------------ 1 版本冲突 · 两版之间
    hits = [hit("policy-attribution-001#c002"), hit("policy-attribution-002#c002")]
    arb = arbitrate(hits, "2026-12-17")
    g = arb["groups"][0] if arb["groups"] else {}
    if g.get("kind") != "version" or g.get("topic") != "attribution-window":
        bad(f"1 版本组未识别：{g}")
    elif g.get("preferred") != "policy-attribution-001":
        bad(f"1 2026-12-17 现行版应为 policy-attribution-001，得 {g.get('preferred')}")
    elif not g.get("must_mention_all") or len(g.get("docs") or []) != 2:
        bad(f"1 两版必须同时提：{g}")
    else:
        ok("1 版本冲突（2026-12-17）识别 v1.0 为现行 · 两版都要说")

    txt = arb["format_text"]
    need = ["v1.0", "v2.0", "2026-12-31", "2027-01-01", "替代 policy-attribution-001"]
    miss = [x for x in need if x not in txt]
    if miss:
        bad(f"1 提示词段落缺 {miss}：{txt[:160]}")
    else:
        ok("1 裁决段落含两版版本号、生效区间、替代关系")

    if arb["statuses"].get("policy-attribution-001#c002") != "current" or \
            arb["statuses"].get("policy-attribution-002#c002") != "future":
        bad(f"1 状态判定错：{arb['statuses']}")
    else:
        ok("1 状态：v1.0 current / v2.0 future")

    # ------------------------------------------------------------ 2 换时点 · 翻转
    arb2 = arbitrate(hits, "2027-01-02")
    g2 = arb2["groups"][0] if arb2["groups"] else {}
    if g2.get("preferred") != "policy-attribution-002":
        bad(f"2 2027-01-02 现行版应为 policy-attribution-002，得 {g2.get('preferred')}")
    elif arb2["statuses"].get("policy-attribution-001#c002") != "expired":
        bad(f"2 旧版 2027-01-02 应判 expired：{arb2['statuses']}")
    elif "已失效" not in arb2["format_text"] or "v2.0" not in arb2["format_text"]:
        bad(f"2 提示词未点明旧版已失效/新版现行：{arb2['format_text'][:160]}")
    else:
        ok("2 换时点 2027-01-02：v1.0 expired / v2.0 current，preferred 翻转")

    # ------------------------------------------------------------ 3 同级张力
    hits3 = [hit("policy-budget-001#c001"), hit("flow-budget-change-001#c001")]
    arb3 = arbitrate(hits3, "2026-12-17")
    g3 = arb3["groups"][0] if arb3["groups"] else {}
    if g3.get("kind") != "same_level" or g3.get("preferred") is not None:
        bad(f"3 同级张力应 kind=same_level 且 preferred=None：{g3}")
    elif not g3.get("must_mention_all") or "不得静默选一个" not in g3.get("note", ""):
        bad(f"3 同级必须两说并列：{g3.get('note')}")
    elif "不得静默选一个" not in arb3["format_text"]:
        bad("3 提示词段未要求两说并列")
    else:
        ok("3 同级张力：kind=same_level · 无 preferred · 必须两说并列")

    # ------------------------------------------------------------ 4 跨层裁决
    hits4 = [hit("policy-attribution-001#c002"), hit("flow-backfill-001#c001")]
    arb4 = arbitrate(hits4, "2026-12-17")
    g4 = arb4["groups"][0] if arb4["groups"] else {}
    if g4.get("kind") != "cross_level":
        bad(f"4 跨层组未识别：{g4}")
    elif g4.get("preferred") != "flow-backfill-001":
        bad(f"4 跨层应按权威度取 flow-backfill-001（数据研发组 > 业务文档），得 {g4.get('preferred')}")
    elif "业务文档" not in g4.get("note", "") or "数据研发组" not in g4.get("note", ""):
        bad(f"4 裁决说明未列两层权威度：{g4.get('note')}")
    else:
        ok("4 跨层冲突：按 authority_order 取高者并说明差异")

    # ------------------------------------------------------------ 5 单块过期提醒
    docs_reg: dict[str, dict] = {}
    for c in idx.by_id.values():
        docs_reg.setdefault(c["doc_id"], c)
    arb5 = arbitrate([hit("policy-attribution-001#c002")], "2027-01-02", docs=docs_reg)
    st = arb5.get("stale") or []
    if arb5["groups"]:
        bad(f"5 单块不应触发冲突组：{arb5['groups']}")
    elif not st or st[0].get("status") != "expired":
        bad(f"5 未产生过期提醒：{st}")
    elif st[0].get("suggest_newer") != "policy-attribution-002":
        bad(f"5 未指出替代者 002：{st[0]}")
    elif "时效提醒" not in arb5["format_text"]:
        bad(f"5 提示词缺时效提醒：{arb5['format_text']}")
    else:
        ok("5 单块过期：stale 提醒 + 指明替代者 002")

    # ------------------------------------------------------------ 6 真链路：裁决进提示词
    a = KBAnswerer(idx)
    seen: list[str] = []

    def fake_llm(prompt: str) -> str:
        seen.append(prompt)
        return "结论：两版规定不同，需看适用时点[1][2]。"

    r = a.ask("归因窗口从 7 天改成 30 天，之前已经出的数要不要重算",
              k=5, llm=fake_llm, today="2026-12-17")
    if r.exit != "answer" or not seen:
        bad(f"6 真实问题未走到生成：exit={r.exit}")
    else:
        pr = seen[0]
        if "【程序裁决 · 归因窗口与跨期处理（version）】" not in pr:
            bad("6 裁决段落未拼进提示词")
        elif "v1.0" not in pr or "v2.0" not in pr or "替代 policy-attribution-001" not in pr:
            bad("6 提示词缺版本/替代信息")
        elif not r.arbitration.get("groups"):
            bad("6 Answer.arbitration 为空（调用方拿不到裁决）")
        elif not r.to_dict().get("conflicts"):
            bad("6 to_dict 未暴露 conflicts")
        else:
            ok("6 真实链路：ask() 返回 arbitration/conflicts 且提示词含程序裁决")

    # render_prompt 没传 arbitration 时也要能渲染（兼容旧调用）
    ctx = a.build_context(a.retrieve("结算单什么时候出", k=2)[0])
    pr0 = render_prompt(ctx, "结算单什么时候出")
    if "（本轮无版本/冲突/时效裁决提示）" not in pr0:
        bad("6 无裁决时 {arbitration} 占位符未替换")
    else:
        ok("6 无裁决时占位符替换为空提示（不残留 {arbitration}）")

    # ------------------------------------------------------------ 报告
    print()
    for m in OKS:
        print("  OK   " + m)
    if FAILS:
        print()
        for m in FAILS:
            print("  FAIL " + m)
        print(f"\nFAIL · {len(FAILS)} 项不符合预期")
        return 1
    print(f"\nPASS · {len(OKS)} 项")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
