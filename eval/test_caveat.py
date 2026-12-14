"""两条「答案里该多说一句」的确定性判据，各配正反例。

这两件事都不该交给模型：
  · 数据没到却答了       —— 「今天」被安到快照日上，数精确、口径错，且业务方无从发现（r32）；
  · 数是上限却不说       —— UV 按维度加总，跨渠道重复计，模型不一定想起来说明（r44/r48）。

跑法：uv run python eval/test_caveat.py
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from adquest.generation.caveat import approx_notes  # noqa: E402
from adquest.generation.timewin import asks_today, stale_today  # noqa: E402
from adquest.retrieval import load_schema  # noqa: E402

SCHEMA = load_schema()

# (说明, 问法, as_of, today, 期望是否拒)
STALE = [
    ("今天 + 数据落后两天 → 拒", "今天到现在花了多少", "20261212", "20261214", True),
    ("今日 + 数据落后两天 → 拒", "今日消耗", "20261212", "20261214", True),
    ("当天 + 数据落后 → 拒", "当天的激活量", "20261212", "20261214", True),
    ("今天 + 数据已追平 → 答", "今天到现在花了多少", "20261214", "20261214", False),
    ("显式日期 + 数据落后 → 答", "12月12号当天花了多少", "20261212", "20261214", False),
    ("显式 8 位日期 + 含「当天」→ 答", "20261212 当天花了多少", "20261212", "20261214", False),
    ("昨天 → 不受影响（锚快照日）", "昨天花了多少", "20261212", "20261214", False),
    ("最近 7 天 → 不受影响", "最近 7 天消耗多少", "20261212", "20261214", False),
    ("不含时间词的问法 → 不受影响", "昨天跑的量咋样", "20261212", "20261214", False),
]

# (说明, SQL, 期望是否要提示)
APPROX = [
    ("复访单值 sum（UV 跨来源）", "select sum(revisit_uv) as v from adadm.mid_revisit_1d where dt='20261211'", True),
    ("复访按游戏拆（仍跨来源）",
     "select game_id, sum(revisit_uv) as v from adadm.mid_revisit_1d where dt='20261211' group by game_id", True),
    ("复访三列全钉住 → 精确",
     "select sum(revisit_uv) as v from adadm.mid_revisit_1d "
     "where dt='20261211' and game_id='g1' and revisit_src='联动'", False),
    ("别名为前缀也认得出主人", "select sum(b.revisit_uv) as v from adadm.mid_revisit_1d b where b.dt='20261211'", True),
    ("付费用户（按渠道存）", "select sum(pay_uv) as v from adadm.mid_traffic_1d where dt='20261211'", True),
    ("先按渠道聚合再外层 sum（r11 写法）",
     "select sum(dau) from (select dt, game_id, channel, sum(active_uv) as dau "
     "from adadm.mid_traffic_1d where dt='20261211' group by dt, game_id, channel) t", True),
    ("同表两个 UV 列 → 只提示一次（不刷屏）",
     "select sum(active_uv) as a, sum(pay_uv) as p from adadm.mid_traffic_1d where dt='20261211'", True),
    ("消耗（可加）→ 不提", "select round(sum(ad_cost),2) from adadm.mid_buy_convert_1d where dt='20261211'", False),
    ("次数（可加）→ 不提", "select sum(revisit_cnt) from adadm.mid_revisit_1d where dt='20261211'", False),
    ("count(*) → 不提", "select count(*) from adadm.mid_revisit_1d where dt='20261211'", False),
    ("别人家的表不会有提示（跨表选错主人）",
     "select sum(ad_cost) from adadm.mid_media_monetize_1d where dt='20261211'", False),
]


def main() -> None:
    fails = 0
    print("== 数据未到（timewin.stale_today）==")
    for note, q, as_of, today, want in STALE:
        got = stale_today(q, as_of, today) is not None
        ok = got == want
        fails += not ok
        print(f"  {'✓' if ok else '✗'} {note}　got={got} want={want}")
    # 「今天」的识别本身也要正反例：显式日期不算在问今天
    print("== 是否在问今天（timewin.asks_today）==")
    for q, want in [
        ("今天到现在花了多少", True),
        ("今日消耗", True),
        ("当天的激活量", True),
        ("12月12号当天花了多少", False),
        ("20261212 当天花了多少", False),
        ("昨天的曝光量", False),
    ]:
        got = asks_today(q)
        ok = got == want
        fails += not ok
        print(f"  {'✓' if ok else '✗'} {q}　got={got} want={want}")

    print("== 近似提示（caveat.approx_notes）==")
    for note, sql, want in APPROX:
        got = approx_notes(sql, SCHEMA)
        ok = bool(got) == want
        fails += not ok
        print(f"  {'✓' if ok else '✗'} {note}　{'有提示' if got else '无提示'}")
        if ok and got:
            print(f"      → {got[0][:60]}…")

    n = len(STALE) + 6 + len(APPROX)
    print(f"\n{n} 条，失败 {fails}")
    raise SystemExit(1 if fails else 0)


if __name__ == "__main__":
    main()
