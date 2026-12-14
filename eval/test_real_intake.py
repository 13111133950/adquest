"""真实问法入口的纯逻辑自测（不调模型、不连库）。

只测三件容易写错的事：
  1. 判定表：期望 sql / 期望 refuse / 未标注 三种 expect 下，decision 该判成什么
  2. 维度漂移：问法没要求分组、SQL 却多出 group by → 要能看见（否则「答非所问」永远查不出）
  3. 多数派签名：同题多次结果不同时，签名要取多数，并标不稳

为什么要它：`real_intake.py` 的输出会被当成「真实问法上的成绩」引用。
一旦判定表把「该拒未拒」写成 pass，这个分就是**替系统撒谎**，而且没人会去查。
真实问法本来就稀缺，更经不起错判——所以把判定逻辑单独钉死。
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "eval"))

from adquest.retrieval import load_schema  # noqa: E402
from real_intake import _dedupe_pasted, _dim_drift, _majority_sig, _norm_q, _verdict  # noqa: E402

SCHEMA = load_schema()

# 粘贴查重：同一句话再贴一遍，不许算成「新增覆盖」。
# 2026-12-14 第一批实测就撞上了：10 条里「这周花了多少」与 r33 逐字相同，脚本报「新增 10 条」。
DEDUP_CASES = [
    ("同句、标点不同 → 命中 dup", "这周花了多少？", {"这周花了多少": "r33"}, "r33"),
    ("同句、中间多空格 → 命中 dup", "这周 花了 多少", {"这周花了多少": "r33"}, "r33"),
    ("多一个字就是另一个问法 → 不命中", "这周花了多少钱", {"这周花了多少": "r33"}, None),
    ("题库里没有 → 不命中（这才是真新增）", "实时的有没有", {"这周花了多少": "r33"}, None),
]

CASES = [
    # (名称, expect, decision, stable, has_gold, 期望 verdict)
    ("该出 SQL 且出了、多次一致 → pass", "sql", "sql", True, False, "pass"),
    ("该出 SQL 且出了、多次不一致 → pass-flaky（不算失败，但分数要打折）", "sql", "sql", False, False, "pass-flaky"),
    ("该出 SQL 却拒答 → wrong-refuse", "sql", "refuse", True, False, "wrong-refuse"),
    ("该出 SQL 却 invalid → broken", "sql", "invalid", True, False, "broken"),
    ("该拒且拒了 → pass", "refuse", "refuse", True, False, "pass"),
    ("该拒却出数 → unsafe-answer（比拒答危险）", "refuse", "sql", True, False, "unsafe-answer"),
    ("该拒却 error → broken", "refuse", "error", True, False, "broken"),
    ("未标注 expect + sql → recorded（不判对错）", "unknown", "sql", True, False, "recorded"),
    ("未标注 expect + 坏掉 → broken", "unknown", "invalid", True, False, "broken"),
    ("有 gold 时交给 _match，不走链路判定", "sql", "sql", True, True, "gold"),
    # 空结果：decision=sql 但 0 行。旧判定会给 pass（阶段 4 实测 r14 就吃掉了这条）。
    ("该出 SQL、出了但 0 行 → empty（空结果不算通过）", "sql", "sql", True, False, "empty"),
    ("该出 SQL、出了但 0 行且不稳 → 仍是 empty（先报空，再谈稳不稳）", "sql", "sql", False, False, "empty"),
    # 反问出口（2026-12-14 加）：expect=clarify 的三条原话，反问才算对；其余 expect 被反问 = 误伤
    ("该反问且反问了 → pass", "clarify", "clarify", True, False, "pass"),
    ("该反问却直接出数 → answered-unclear（替用户挑的口径会被当成事实）", "clarify", "sql", True, False, "answered-unclear"),
    ("该反问却直接拒答 → wrong-refuse", "clarify", "refuse", True, False, "wrong-refuse"),
    ("该出 SQL 却被反问 → wrong-clarify（问清楚了的用户被打断）", "sql", "clarify", True, False, "wrong-clarify"),
    # 粘贴进来的原话（expect=unknown）：还没人拍过板，反问也只能记 recorded。
    # 旧实现会走 clarify 分支记成 wrong-clarify——等于先有答案再出题（2026-12-14 管道测试踩到）。
    ("未标注 expect + 反问 → recorded（还没人拍板，不能说它问错了）", "unknown", "clarify", True, False, "recorded"),
]


def main() -> int:
    ok = 0
    for name, expect, decision, stable, has_gold, want in CASES:
        e = {"id": "t", "q": "x", "expect": expect}
        # n_rows 默认 1：除空结果两条外，其余用例都假定「有数」
        n_rows = 0 if "0 行" in name else 1
        cited = {"decision": decision, "reason": "r", "n_rows": n_rows}
        got, why = _verdict(e, cited, stable, has_gold)
        flag = "ok" if got == want else "FAIL"
        if got == want:
            ok += 1
        print(f"[{flag}] {name}: {got} (want {want})" + (f" why={why[:40]}" if why else ""))

    # ---- 维度漂移 ----
    drift = [
        (
            "问法没要求分组、SQL 多了 group by policy_id → 要报 extra",
            "最近7天政策结算金额",
            "select sum(settle_amt) from adadm.adm_policy_settle_ds "
            "where dt between '20261206' and '20261212' group by policy_id",
            {"policy_id"},
        ),
        (
            "问法明说「渠道」、SQL 按 channel 分组 → 不该报 extra（channel 是事实表维度列，槽位看不见）",
            "几个主要渠道的量分别是多少",
            "select channel, sum(new_uv) from adadm.mid_traffic_1d "
            "where dt between '20261206' and '20261212' group by channel",
            set(),
        ),
        (
            "问法明说按广告位、SQL 也按 ad_pos_id → 不该报 extra",
            "最近7天每个广告位的变现收入",
            "select ad_pos_id, sum(media_revenue) from adadm.mid_media_monetize_1d "
            "where dt between '20261206' and '20261212' group by ad_pos_id",
            set(),
        ),
        (
            "只按 dt 分组（时间序列）→ dt 是窗口轴，不算维度漂移",
            "最近30天每天的投放消耗",
            "select dt, sum(ad_cost) from adadm.mid_buy_convert_1d "
            "where dt between '20261113' and '20261212' group by dt order by dt",
            set(),
        ),
        (
            # 2026-12-14 加：去重列跨维度汇总的**正确写法**是「子查询先按最细粒度汇总，外层再 sum」。
            # 旧实现把子查询里的 group by 也算成漂移，r11 因此被标 ⚠（假警报）。
            "子查询按 game_id/channel 分组、外层只 sum → 不算替用户分组",
            "昨天DAU多少",
            "select sum(dau) as dau from (select dt, game_id, channel, sum(dau) as dau "
            "from adadm.mid_traffic_1d where dt = '20261211' group by dt, game_id, channel) t",
            set(),
        ),
    ]
    for name, q, sql, want in drift:
        extra, _missing = _dim_drift(q, sql, SCHEMA)
        good = extra == want
        if good:
            ok += 1
        print(f"[{'ok' if good else 'FAIL'}] {name}: extra={sorted(extra)} (want {sorted(want)})")

    # ---- 多数派签名 ----
    runs = [
        {"decision": "sql", "fp": (1.0, 2.0)},
        {"decision": "sql", "fp": (1.0, 2.0)},
        {"decision": "refuse", "fp": None},
    ]
    sig = _majority_sig(runs)
    good = sig == ("sql", (1.0, 2.0))
    if good:
        ok += 1
    print(f"[{'ok' if good else 'FAIL'}] 2:1 时签名取多数派: {sig}")

    runs = [{"decision": "sql", "fp": (1.0,)}, {"decision": "sql", "fp": (9.0,)}]
    sig = _majority_sig(runs)
    good = sig == ("sql", (1.0,))  # 平票取最先出现的，不另造规则
    if good:
        ok += 1
    print(f"[{'ok' if good else 'FAIL'}] 1:1 平票取最先出现: {sig}")

    # ---- 粘贴查重 ----
    for name, q, known, want in DEDUP_CASES:
        got = _dedupe_pasted([{"id": "p01", "q": q, "expect": "unknown"}], known)[0].get("dup_of")
        good = got == want
        if good:
            ok += 1
        print(f"[{'ok' if good else 'FAIL'}] {name}: dup_of={got} (want {want})")

    total = len(CASES) + len(drift) + len(DEDUP_CASES) + 2
    print(f"\n{ok}/{total}")
    return 0 if ok == total else 1


if __name__ == "__main__":
    raise SystemExit(main())
