"""拒答话术自测：什么该转成「答不了」、什么必须留在「模型写错了」。

单独一套的理由：这是唯一一处**会把 `invalid` 改写成 `refuse`** 的代码。
改错方向很危险——把「模型写错」说成「数据没有」，业务方会得出结论「这个数算不了」，
其实只是模型那次没写对；反过来把「真的不可达」留在 `invalid`，业务方看到的是「系统出错」。
两边都是撒谎，所以两个方向都要有反例。

不调模型、不连库（第二段要连库读真表，但不调模型、不花钱），秒级。
`Violation` 用桩直接构造——它是纯数据结构，造桩不掩盖任何逻辑。
第二段把 `llm.chat` 换成桩，证明**管道级结局**：模型死不改口时，出口必须是 refuse 而不是 invalid。
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from adquest.generation.refuse import (  # noqa: E402
    CONVERTIBLE, external_dispute_advice, from_violations,
)
from adquest.generation.validate import Violation  # noqa: E402
from adquest.retrieval import load_schema  # noqa: E402

SCHEMA = load_schema()

# (说明, 违规桩, 期望)
#   期望 = None        → 必须返回 None（继续报 invalid）
#   期望 = (子串, 建议关键词) → 必须转成拒答，理由含子串、建议含关键词
CASES: list[tuple[str, list, tuple[str, str] | None]] = [
    (
        "R12 扇出（r30 原样）：真库放大过，必须拒",
        [Violation("R12_JOIN_FANOUT", "mid_game_1d → dim_game_df 是一对多：…",
                   hint="一个委托人有多款游戏：按 principle_id 连 dim_game 会把委托人层消耗"
                        "复制到每款游戏上，再按游戏分组就是假数（r30 真库实测放大 1.2 倍）。"
                        "这一粒度上能算的是「按行业 / 按委托人」。",
                   pair=("mid_game_1d", "dim_game_df"))],
        ("这个粒度在数仓里不存在", "按「"),
    ),
    (
        "R12 缺 hint（只有 msg）：也要给得出替代口径",
        [Violation("R12_JOIN_FANOUT", "mid_buy_convert_1d → dim_game_df 是一对多",
                   pair=("mid_buy_convert_1d", "dim_game_df"))],
        ("这个粒度在数仓里不存在", "按「"),
    ),
    (
        "R12 连 pair 都没有：退化但不能崩",
        [Violation("R12_JOIN_FANOUT", "某张维表没有唯一键")],
        ("这个粒度在数仓里不存在", ""),
    ),
    (
        "R11 错 join 键（r29 原样）：键没声明过 → 拒",
        [Violation("R11_JOIN_KEY", "dim_ad_pos_df 的 ON 列 ['group_id'] 不是声明过的连接键",
                   hint="ON 列 ['group_id'] 不在 dim_ad_pos_df 的声明连接键里",
                   pair=("mid_buy_convert_1d", "dim_ad_pos_df"))],
        ("这个粒度在数仓里不存在", "按「"),
    ),
    (
        "R7 去重列跨天相加 → 拒，且给「日均」",
        [Violation("R7_ADDITIVE", "[dau] 跨天相加会重复计数；改问日均")],
        ("这个口径在数仓里算不出来", "日均"),
    ),
    (
        "R10 按天汇总再相加 → 拒，且给「日均」",
        [Violation("R10_DEDUP_ACCUM", "[daily_uv] 是去重列的按天汇总，跨天再 sum 会重复计数")],
        ("这个口径在数仓里算不出来", "日均"),
    ),
    (
        "R13 滚动列跨天聚合 → 拒，且给「最新一天」",
        [Violation("R13_ROLLING_SUM", "[ad_cost_7d] 是滚动累计列，跨天聚合会重复计数")],
        ("这个口径在数仓里算不出来", "最新一天"),
    ),
    (
        "R12 + R8 同时命中：结构性优先，理由不许混进「默认过滤」",
        [Violation("R12_JOIN_FANOUT", "x", hint="一多关系", pair=("mid_game_1d", "dim_game_df")),
         Violation("R8_DEFAULT_FILTER", "缺默认过滤 attrib_window='7d'")],
        ("这个粒度在数仓里不存在", "按「"),
    ),
    # ---- 以下必须留在 invalid：模型写错了，说成「数据没有」就是撒谎 ----
    ("R8 缺默认过滤：模型加一行就对了 → 不转", [Violation("R8_DEFAULT_FILTER", "缺默认过滤")], None),
    ("R2 表不在白名单：写错了 → 不转", [Violation("R2_TABLE", "表 adadm.foo 不在白名单")], None),
    ("R3 字段不认识：写错了 → 不转", [Violation("R3_COLUMN", "字段 foo 不属于任何白名单表")], None),
    ("R5 方言：改写法就行 → 不转", [Violation("R5_DIALECT", "QUALIFY Hive 不支持")], None),
    ("R14 单值被分组：去掉 group by 就对 → 不转", [Violation("R14_SCALAR_GROUP", "按 [game_id] 分组")], None),
    ("空违规（不该发生）→ 不转", [], None),
]


def _pipeline_checks() -> int:
    """管道级：同一个坏写法被反复吐出来时，结局对不对。

    单测 `from_violations` 只能证明「给对了违规就能说出话」；这一段证明「管道真的走到它」。
    两条路都要有：
      · 结构不可达（扇出）→ 结局必须是 `refuse` + 替代口径，不能停在 `invalid`；
      · 模型写错（R14 单值被分组）→ 结局必须仍是 `invalid`，不许伪装成「数据没有」。
    桩只替换 `llm.chat`，其余（检索、槽位、校验、执行）全是真代码。
    """
    import json

    from adquest.generation import llm, pipeline

    fails = 0
    real_chat = llm.chat

    def stub(sql: str, reason: str = "模型坚持这个写法"):
        def _chat(messages, model=None, **kw):
            return llm.Reply(
                text=json.dumps({"decision": "sql", "sql": sql, "reason": reason, "assumptions": []},
                                ensure_ascii=False),
                model="stub", prompt_tokens=1, completion_tokens=1, latency_ms=1,
            )
        return _chat

    fanout = ("select g.game_id, sum(m.activate_cnt) as activate_cnt from adadm.mid_game_1d m "
              "join adadm.dim_game_df g on m.principle_id = g.principle_id "
              "where m.dt = '20261212' group by g.game_id order by activate_cnt desc limit 1")
    grouped = ("select game_id, sum(dau) as dau from adadm.mid_traffic_1d "
               "where dt = '20261212' group by game_id")

    try:
        llm.chat = stub(fanout)
        a = pipeline.ask("我们代理的游戏里哪个昨天量最大", max_repairs=2)
        if a.decision != "refuse":
            fails += 1
            print(f"✗ 管道/扇出：应转 refuse，实得 {a.decision}（业务方看到的是「系统出错」）")
        elif not a.suggest:
            fails += 1
            print("✗ 管道/扇出：转了拒答但没给替代口径 —— 业务方只会再问一遍")
        elif "R12_JOIN_FANOUT" not in (a.trace.get("refused_from") or []):
            fails += 1
            print(f"✗ 管道/扇出：trace 里没记 refused_from —— {a.trace}")
        elif not a.repairs:
            fails += 1
            print("✗ 管道/扇出：应该先修两轮再放弃（repairs=0）")

        llm.chat = stub(grouped)
        b = pipeline.ask("昨天的日活用户数是多少", max_repairs=2)
        if b.decision != "invalid":
            fails += 1
            print(f"✗ 管道/R14：模型写错不该说成「数据没有」，实得 {b.decision} —— {b.reason[:80]}")
    finally:
        llm.chat = real_chat
    return fails


def main() -> int:
    fails = 0
    for desc, violations, expect in CASES:
        got = from_violations(violations, None, SCHEMA)
        if expect is None:
            if got is not None:
                fails += 1
                print(f"✗ {desc}：应返回 None，实得 {got[0][:60]}")
            continue
        if got is None:
            fails += 1
            print(f"✗ {desc}：应转拒答，实得 None（业务方会看到「系统出错」）")
            continue
        reason, suggest = got
        need_reason, need_suggest = expect
        if need_reason not in reason:
            fails += 1
            print(f"✗ {desc}：理由缺「{need_reason}」—— {reason[:80]}")
        if need_suggest and not any(need_suggest in s for s in suggest):
            fails += 1
            print(f"✗ {desc}：建议缺「{need_suggest}」—— {suggest}")
        # 内部标记（用例号 / 改法）不许出现在给业务方的话里
        for bad in ("r30", "r29", "改法", "真库实测"):
            if bad in reason:
                fails += 1
                print(f"✗ {desc}：理由里漏了内部标记「{bad}」—— {reason[:80]}")

    # 纯字符串输入（老调用点 / 别的模块传 errors()）：退化路径不能崩
    got = from_violations(["[R12_JOIN_FANOUT] mid_game_1d → dim_game_df 是一对多"], None, SCHEMA)
    if got is None:
        fails += 1
        print("✗ 纯字符串输入：应能识别错误码并转换")

    # 可转集合必须是白名单式的：任何新规则默认不转（新规则要先想清楚才进 CONVERTIBLE）
    must_be = {"R11_JOIN_KEY", "R12_JOIN_FANOUT", "R7_ADDITIVE", "R10_DEDUP_ACCUM", "R13_ROLLING_SUM"}
    if set(CONVERTIBLE) != must_be:
        fails += 1
        print(f"✗ CONVERTIBLE 变了：{sorted(CONVERTIBLE)} —— 加规则前先补这里的正反例")

    # 对账式质疑（2026-12-15 业务方拍板：拒答，不是反问）。三个方向都钉住：
    ext = external_dispute_advice("和bi跟我说的不一致", SCHEMA)
    if (ext is None or "BI" not in ext[0] or "principle_id" in ext[0]
            or len(ext[1]) != 3):
        fails += 1
        print(f"✗ 对账：应给固定拒答话术 + 三条本层可算的替代问法，实得 {ext}")
    for bad_q in ("这周消耗和上周不一致", "哪些包的数据不一致"):
        if external_dispute_advice(bad_q, SCHEMA) is not None:
            fails += 1
            print(f"✗ 对账反例「{bad_q}」：前者点名了消耗可重算、后者是要清单，都不该走拒答话术")
    n_dispute = 3

    n_pipe = 2
    fails += _pipeline_checks()

    total = len(CASES) + 2 + n_pipe + n_dispute
    print(f"\n拒答话术自测：{total} 条（单元 {len(CASES)} + 退化 2 + 管道 {n_pipe} + 对账 {n_dispute}）→ "
          f"{'全部符合预期' if fails == 0 else f'{fails} 条不符合预期'}")
    return 1 if fails else 0


if __name__ == "__main__":
    raise SystemExit(main())
