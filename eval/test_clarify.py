"""反问出口自测：什么时候该问、什么时候**必须闭嘴**。

这个出口的风险方向和拒答相反：拒答多一次只是少答一题，反问多一次是**打断一个问清楚了的用户**——
「昨天消耗多少」被回一句「你说的『量』指什么」，业务方会认为系统坏了。所以两边都要有反例：
  该问的：r20 / r21 / r24（业务方原话，2026-12-14 确认口径是「要反问」）；
  不该问的：题库里所有能把口径定死的问法——点名了度量（激活量 / 曝光量）、
           时间已能定位（昨天 / 上周 / 前天到昨天）、自带比较口径（「量最大」）、
           以及「包含」这种「包」不是量词的情况。

第三段直接拿题库当语料跑一遍：`gold_sql.yaml` 41 条 + `real_queries.yaml` 里
expect=sql/refuse 的 28 条，**一条都不许反问**。这不是补充用例，这是回归护栏：
合成题库的 41×3 e2e 与真实问法的准确率都压在这批题上，误反问一条就等于把基线打穿。

不调模型（管道级那段把 `llm.chat` 换成「一调就报错」的桩，反证反问路径零调用）、不花钱。
"""

from __future__ import annotations

import sys
from pathlib import Path

import duckdb
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from adquest.generation import clarify, timewin  # noqa: E402
from adquest.generation.select import select  # noqa: E402
from adquest.retrieval import build_units, corpus_text, load_schema  # noqa: E402
from adquest.retrieval.hybrid import HybridSearcher  # noqa: E402

SCHEMA = load_schema()
CON = duckdb.connect(str(ROOT / "adquest.duckdb"), read_only=True)
AS_OF = timewin.data_as_of(CON)
UNITS = build_units(SCHEMA)
SEARCHER = HybridSearcher(UNITS, corpus_text(UNITS))

# (说明, 问法, 期望命中的 slot 列表)
CASES: list[tuple[str, str, list[str]]] = [
    # ---- 该问 ----
    ("r20「量」没说哪个度量", "昨天跑的量咋样", ["metric"]),
    ("r21「包」两种粒度 + 「亏」两种口径", "哪个包最亏", ["entity", "measure"]),
    ("r24「那几天」没边界 + 「量」", "双十二那几天量怎么样", ["window", "metric"]),
    ("只有「效果」，一个度量都没点名", "最近一周投放效果怎么样", ["metric"]),
    # ---- 该问：第二批原话（2026-12-14 业务方拍板 A / B / A）----
    ("P1 承接：跟上周比呢（没说要哪个指标）", "跟上周比呢", ["followup"]),
    ("P1 承接：这个数不对吧（看不到上一句）", "这个数不对吧", ["followup"]),
    ("P1 承接：怎么跟昨天差这么多", "怎么跟昨天差这么多", ["followup"]),
    ("P1 承接：那前天呢", "那前天呢", ["followup"]),
    ("P2 行话：打不正（ROI 还是成本）", "打不正", ["jargon"]),
    ("P4 指代：老链路（哪条链路）", "老链路", ["referent"]),
    # 对账式质疑（「和bi跟我说的不一致」）2026-12-15 业务方拍板走**拒答**：
    # BI 侧数据不在本层，问清对哪个数也核不了。判据与正反例移到 test_refuse.py，
    # 这里只留一条「不许反问」的守卫，防止有人把它改回 clarify。
    ("对账不走反问：和bi跟我说的不一致", "和bi跟我说的不一致", []),
    ("对账反例：要清单的完整问句，不是对账", "哪些包的数据不一致", ["entity"]),
    # ---- 不该问 ----
    ("「花了多少」在业务口语里就是消耗，不是「量」", "昨天花了多少", []),
    ("点名了度量：激活量", "昨天激活量咋样", []),
    ("时间能定位（昨天）+ 度量明确", "昨天消耗多少 在线等", []),
    ("时间能定位（上周＝自然周）", "上周的激活成本是多少", []),
    ("时间能定位（显式区间）", "前天到昨天的消耗，按天拆开", []),
    ("自带比较口径：量最大（r30，问清也答不了）", "我们代理的游戏里哪个昨天量最大", []),
    ("「包含」不是量词", "包含敏感词的报表总消耗", []),
    ("「游戏包」已经说清对象", "按游戏包看 LTV", []),
    ("点名了度量，「包」只是筛选条件", "按每个投放单元看消耗", []),
    ("空问法不猜", "", []),
    # ---- 不该问：第二批判据的反例（误反问比误拒更烦）----
    ("P1 反例：比较句已点名指标", "跟上周比消耗差多少", []),
    ("P1 反例：带解释的长句，指标可能在后半句", "怎么跟昨天差这么多，是不是素材换了", []),
    ("P2 反例：行话 + 已经说了看 ROI", "打不正的话 ROI 多少", []),
    ("P4 反例：链路已经说清（投放归因）", "老链路（投放归因）昨天的消耗多少", []),
    ("P4 反例：「链路」是普通词，不是指代", "链路太长导致超时了", []),
    # ---- 不该问：说了口径就不再问（2026-12-15 做服务化时补的缺口）----
    ("measure 反例：说了按 ROI 看，就别再问「亏」按哪个算", "哪个包最亏，按 ROI 看", ["entity"]),
]


def _detect(q: str) -> clarify.Clarify:
    start, end, days, note = timewin.resolve_window(q, AS_OF)
    window = {"as_of": AS_OF, "start": start, "end": end, "days": days, "note": note}
    sel = select(q, SEARCHER.search(q, 20), UNITS, SCHEMA) if q else None
    return clarify.detect(q, sel, SCHEMA, window)


def _unchecked_guard() -> int:
    """题库全量：expect=sql/refuse 的题一条都不许反问。

    为什么用「expect」而不是「有没有 gold」：gold 只写在该答的题上，
    而该拒的题同样属于「口径已经清楚、结论确定」——反问它们一样是打断。
    """
    fails = 0
    n = 0
    files = [("gold_sql.yaml", None), ("real_queries.yaml", ("sql", "refuse"))]
    for name, only in files:
        spec = yaml.safe_load((ROOT / "eval" / name).read_text(encoding="utf-8"))
        for e in spec.get("entries") or []:
            kind = e.get("expect") or e.get("type") or ""
            if only and kind not in only:
                continue
            n += 1
            c = _detect(str(e["q"]))
            if c.need:
                fails += 1
                print(f"✗ 误反问 {name}:{e['id']}「{e['q']}」—— {c.reason()[:80]}")
    return fails, n


def _pipeline_check() -> tuple[int, int]:
    """管道级：反问是真的走到出口，且**零模型调用**。

    桩故意设计成「一被调用就抛」——这比「记录调用次数」更硬：
    只要有任何一条路径偷偷调了模型，这段就报错，而不是在延迟里悄悄多 2 秒。
    """
    import json

    from adquest.generation import llm, pipeline

    fails = 0
    n = 0
    real_chat = llm.chat

    def boom(*a, **kw):
        raise AssertionError("反问路径不该调用模型")

    def stub(obj):
        def _chat(messages, model=None, **kw):
            return llm.Reply(text=json.dumps(obj, ensure_ascii=False), model="stub",
                             prompt_tokens=1, completion_tokens=1, latency_ms=1)
        return _chat

    con = duckdb.connect(str(ROOT / "adquest.duckdb"), read_only=True)
    try:
        llm.chat = boom
        a = pipeline.ask("哪个包最亏", con=con, schema=SCHEMA)
        n += 1
        if a.decision != "clarify":
            fails += 1
            print(f"✗ 管道/r21：应是 clarify，实得 {a.decision} —— {a.reason[:80]}")
        if not a.assumptions:
            fails += 1
            print("✗ 管道/r21：只反问、没给默认口径 —— 等于把问题原样退回")
        if [c.get("slot") for c in a.clarify] != ["entity", "measure"]:
            fails += 1
            print(f"✗ 管道/r21：trace.clarify 结构变了 —— {a.clarify}")
        if "未调用模型" not in a.usage:
            fails += 1
            print(f"✗ 管道/r21：usage 应记「未调用模型」，实得 {a.usage}")
        if "默认口径" not in a.card():
            fails += 1
            print("✗ 管道/r21：答案卡没印默认口径 —— 业务方看不到「回就按默认」")

        # P1 承接型追问：同样是「零调用先问」，而不是把半句话丢给模型去猜
        c = pipeline.ask("跟上周比呢", con=con, schema=SCHEMA)
        n += 1
        if c.decision != "clarify":
            fails += 1
            print(f"✗ 管道/p34：应是 clarify，实得 {c.decision} —— {c.reason[:80]}")
        if [x.get("slot") for x in c.clarify] != ["followup"]:
            fails += 1
            print(f"✗ 管道/p34：槽位应为 followup —— {c.clarify}")
        if "承接" not in c.reason and "接着上一句" not in c.reason:
            fails += 1
            print(f"✗ 管道/p34：反问没说清「这句是接着上一句说的」—— {c.reason[:80]}")

        # 反方向：口径清楚的题必须照常出 SQL（反问不能把正常路径吃掉）
        llm.chat = stub({"decision": "sql", "reason": "按消耗算",
                         "sql": "select round(sum(ad_cost), 2) as v from adadm.mid_buy_convert_1d "
                                "where dt = '20261211'", "assumptions": []})
        b = pipeline.ask("昨天花了多少", con=con, schema=SCHEMA)
        n += 1
        if b.decision != "sql":
            fails += 1
            print(f"✗ 管道/r02：口径清楚却被拦（{b.decision}）—— 误反问比误拒更烦")
    finally:
        llm.chat = real_chat
        con.close()
    return fails, n


def _askable_guard() -> tuple[int, int]:
    """只有一个选项的「歧义」不许问出口。

    直接测 `clarify.askable`，不依赖检索结果——因为它挡的是「问句质量」而不是「命中」：
    2026-12-14 管道测试拿「最近跑得咋样」跑出「『咋样』指哪个：买变比 / ROI？」，
    那个斜杠是同一个指标的两个叫法，用户根本没有第二种选择可挑。
    """
    H = clarify.Hit
    cases = [
        ("两个选项", H(slot="metric", word="量", ask="a", default="d",
                   options=("激活量", "曝光量")), True),
        ("一个选项（同指标两个叫法）", H(slot="metric", word="咋样", ask="a", default="d",
                                options=("买变比 / ROI",)), False),
        ("零选项", H(slot="metric", word="量", ask="a", default="d", options=()), False),
        ("没命中", None, False),
    ]
    fails = 0
    for desc, h, want in cases:
        if clarify.askable(h) is not want:
            fails += 1
            print(f"✗ askable {desc}：期望 {want}，实得 {clarify.askable(h)}")
    return fails, len(cases)


def _answerable_guard() -> tuple[int, int]:
    """反问卡上的选项**点了必须有用**（2026-12-15 做服务化第 7 阶段时定的）。

    交互是这样：反问卡列出几个选项，点一下 = 「把这句话补进我的问题里再问一次」。
    所以每个选项都要能被这一步验一次：补进去之后，**这句话不该再被同一个槽位拦住**。
    拦住就说明按钮是坏的——按下去还是同一句反问，业务方会以为系统在打转。

    标了 `dead` 的选项例外，而且方向相反：它们**必须仍然拦住**（否则标错了，
    界面会把它做成灰色说明而实际能点）。两类都是这条断言在管。
    """
    probes = ["跟上周比呢", "这个数不对吧", "怎么跟昨天差这么多", "打不正",
              "老链路", "昨天跑的量咋样", "哪个包最亏", "双十二那几天量怎么样"]
    fails = 0
    n = 0
    for q in probes:
        for h in _detect(q).hits:
            for opt in h.options:
                n += 1
                short = opt.split("（")[0].strip()  # 服务层就是这么取短标签的，测试与实现同源
                left = [x.slot for x in _detect(f"{q}；{short}").hits]
                cleared = h.slot not in left
                dead = opt in h.dead
                if cleared == dead:
                    fails += 1
                    print(f"✗ 可点性「{q}」+「{short}」：消解={cleared} 标 dead={dead}"
                          f" —— {'能消解却被标死' if cleared else '点了没用的却被做成按钮'}")
            # 「就按默认」按钮：accept 补进去必须真的消解，否则那句话只是文案
            if h.accept:
                n += 1
                left = [x.slot for x in _detect(f"{q}；{h.accept}").hits]
                if h.slot in left:
                    fails += 1
                    print(f"✗ 默认口径「{q}」+「{h.accept}」补进去还是被 {h.slot} 拦住"
                          f" —— 「回就按默认」等于没有按钮")
    return fails, n


def _quality_guard() -> tuple[int, int]:
    """反问的「质量」：选项必须能兑现、必须给默认口径。

    2026-12-14 P3 拍板后的两条硬要求，都是实测出来的：
      ① 「量」的选项里不许出现 LTV —— 那是钱不是量，业务方看了只会觉得系统不懂行；
         旧版还出现过「发放笔数」（检索碰巧召回），同样不是「量」。
      ② 每条反问都要给默认口径 —— 只反问不给默认，等于把问题原样退回。
    """
    cases: list[tuple[str, str, bool]] = []
    c = _detect("量大不大")
    for h in c.hits:
        cases.append(("P3「量大不大」选项不含 LTV/笔数",
                      h.slot, all("LTV" not in o and "笔数" not in o for o in h.options)))
        cases.append(("P3「量大不大」至少两个选项", h.slot, len(h.options) >= 2))
        cases.append(("P3「量大不大」默认只给一个口径",
                      h.slot, bool(h.default) and "+" not in h.default))
    for q in ("跟上周比呢", "这个数不对吧", "怎么跟昨天差这么多", "打不正", "老链路"):
        d = _detect(q)
        cases.append((f"「{q}」必须给默认口径", q, bool(d.assume())))
        cases.append((f"「{q}」选项 ≥2", q, all(len(h.options) >= 2 for h in d.hits)))

    # r49「昨天量掉了吗」：业务方 2026-12-15 拍板「反问量指哪个 + 默认跟前天比」。
    # 「掉了吗」问的是变化，只给昨天的绝对值答不了——所以要验两件事：
    # ① default 里写明跟前天比（卡上承诺）；② accept 补进去真触发 compare_window（按钮兑现）。
    # 原来 accept 只有「曝光量」，compare 返回 None，卡上写「默认给曝光量」却答不出「掉没掉」。
    d = _detect("昨天量掉了吗")
    cases.append(("r49 默认口径写明跟前天比", "r49",
                  "前天" in "".join(d.assume())))
    if d.hits and d.hits[0].accept:
        back = f"昨天量掉了吗；{d.hits[0].accept}"
        start, end, days, _ = timewin.resolve_window(back, AS_OF)
        cp = timewin.compare_window(back, start, end, days)
        # 本期必须是昨天、上期是前一天。只验 compare 非空不够：
        # accept 写「跟前天比」时 compare 也非空，但本期被偷换成前天，SQL 会 dt 颠倒被 R6 拦。
        yesterday = timewin.shift(AS_OF, -1)
        cases.append(("r49 就按默认补进去仍是昨天 vs 前天两段", "r49",
                      bool(cp) and start == yesterday and end == yesterday
                      and cp.get("prev_end") == timewin.shift(yesterday, -1)))

    fails = 0
    for desc, tag, ok in cases:
        if not ok:
            fails += 1
            print(f"✗ 质量护栏 {desc}（{tag}）")
    return fails, len(cases)


def main() -> int:
    fails = 0
    for desc, q, want in CASES:
        got = [h.slot for h in _detect(q).hits]
        if got != want:
            fails += 1
            print(f"✗ {desc}「{q}」：期望 {want}，实得 {got}")

    g_fails, g_n = _unchecked_guard()
    fails += g_fails
    a_fails, a_n = _askable_guard()
    fails += a_fails
    q_fails, q_n = _quality_guard()
    fails += q_fails
    b_fails, b_n = _answerable_guard()
    fails += b_fails
    p_fails, p_n = _pipeline_check()
    fails += p_fails

    total = len(CASES) + g_n + a_n + q_n + b_n + p_n
    print(f"\n反问出口自测：{total} 条（判定表 {len(CASES)} + 题库护栏 {g_n} + "
          f"单选项护栏 {a_n} + 质量护栏 {q_n} + 选项可点护栏 {b_n} + 管道 {p_n}）→ "
          f"{'全部符合预期' if fails == 0 else f'{fails} 条不符合预期'}")
    return 1 if fails else 0


if __name__ == "__main__":
    raise SystemExit(main())
