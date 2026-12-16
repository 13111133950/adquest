"""静态校验器自测：good 必须放行、bad 必须按预期错误码拦下。

与 eval/run_stage3.py 的分工：
  run_stage3  测「模型 + 校验 + 执行」整条链路，分数会随模型变化；
  本文件      只测 validate.py 的规则本身，**不调模型、不连库**，秒级可跑。
分开的理由：链路的失败要归因到「模型写错」还是「校验器失灵」，得有个不含模型的基线。
"""

from __future__ import annotations

import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from adquest.generation.validate import check_sql  # noqa: E402
from adquest.retrieval import load_schema  # noqa: E402


def main() -> int:
    spec = yaml.safe_load((ROOT / "eval" / "bad_sql.yaml").read_text(encoding="utf-8"))
    schema = load_schema()
    fails = 0
    good_n = bad_n = 0

    for e in spec["entries"]:
        res = check_sql(str(e["sql"]), schema, required_filters=e.get("require"),
                        question=str(e.get("q") or ""))
        codes = {v.code for v in res.violations}
        if e["id"].startswith("good"):
            good_n += 1
            if not res.ok:
                fails += 1
                print(f"✗ {e['id']}: 正确写法被误拦 —— {'；'.join(res.errors())[:150]}")
        else:
            bad_n += 1
            expect = set(e.get("expect") or [])
            # 错误码对了不等于话术对：pair 断言的就是「报的是哪条边」。
            # 拒答话术（refuse.py）直接把 hint/pair 交给业务方，指错边等于给了个假理由。
            want_pair = e.get("expect_pair")
            if want_pair:
                got_pairs = [list(v.pair) for v in res.violations if v.code in expect and v.pair]
                if list(want_pair) not in got_pairs:
                    fails += 1
                    print(f"✗ {e['id']}: 报错了边，期望 {want_pair}，实得 {got_pairs}")
            if res.ok:
                fails += 1
                print(f"✗ {e['id']}: 坏 SQL 被放行")
            elif expect and not (expect & codes):
                fails += 1
                print(f"✗ {e['id']}: 拦下了但错误码不符，期望 {sorted(expect)} 实得 {sorted(codes)}")

    print(f"\n校验器自测：good {good_n} 条 / bad {bad_n} 条 → "
          f"{'全部符合预期' if fails == 0 else f'{fails} 条不符合预期'}")

    # 第二段：题库的 gold SQL 必须全部通过——**这是唯一能证明「规则没误伤正解」的检查**。
    # 反例集是手写的一小撮，覆盖的是「已知的错法」；gold 是 33 条真实口径，
    # 规则收得过紧时它会先叫（R14 上线时就靠这段确认 33/33 没被误拦）。
    gold = yaml.safe_load((ROOT / "eval" / "gold_sql.yaml").read_text(encoding="utf-8"))
    n = gfail = 0
    for e in gold["entries"]:
        if not e.get("gold"):
            continue
        n += 1
        res = check_sql(str(e["gold"]), schema, required_filters=e.get("require"),
                        question=str(e.get("q") or ""))
        if not res.ok:
            gfail += 1
            print(f"✗ gold {e['id']} 被误拦 —— {'；'.join(res.errors())[:160]}")
    print(f"gold 题库回归：{n - gfail}/{n} 条正解通过校验器"
          f"{'' if gfail == 0 else f'（{gfail} 条被拦，规则收得过紧）'}")
    fails += gfail

    # 第三段：R19 窗口越界（2026-12-15 加）。这段必须显式传 window，因为反例集与 gold
    # 回归都不传——R19 的判据是「窗口由代码算」，没有窗口就没有判据。
    # 起因：s04 把 20261206 敲成 20260606（8 位、格式合法），7 天的数变成半年。
    W = ("20261206", "20261212")
    CMP = {"prev_start": "20261129", "prev_end": "20261205"}
    r19 = [
        ("窗口内（between 起点=终点）",
         "select sum(ad_cost) from adadm.mid_buy_convert_1d where dt between '20261206' and '20261212'", None, True),
        ("8 位但越界：20260606（s04 的真实错法）",
         "select sum(ad_cost) from adadm.mid_buy_convert_1d where dt between '20260606' and '20261212'", None, False),
        ("越界：窗口之后 20261213",
         "select sum(ad_cost) from adadm.mid_buy_convert_1d where dt = '20261213'", None, False),
        ("对比期上期允许出现",
         "select sum(case when dt between '20261129' and '20261205' then ad_cost else 0 end) from adm_custom_disclose_ds"
         .replace("adm_custom_disclose_ds", "adadm.mid_buy_convert_1d"), CMP, True),
        ("未传窗口就不校（护栏：不能变成全局禁日期）",
         "select sum(ad_cost) from adadm.mid_buy_convert_1d where dt between '20260606' and '20261212'", "skip", True),
    ]
    r19fail = 0
    for desc, sql, cmp_, want in r19:
        kw = {} if cmp_ == "skip" else {"window": W, "compare": cmp_}
        got = check_sql(sql, schema, **kw)
        if got.ok is not want:
            r19fail += 1
            print(f"✗ R19 {desc}：期望 {'放行' if want else '拦下'}，实得 {got.errors()}")
    print(f"R19 窗口越界：{len(r19) - r19fail}/{len(r19)} 条符合预期")
    fails += r19fail

    # 第四段：R6 起止颠倒只该看 `dt between` 的捕获组，不该取全文前两个 8 位日期。
    # 对比类 SQL 用 `case when dt='本期' … dt='上期' … where dt between '上期' and '本期'`：
    # 全文前两个是本期/上期（逆序），between 本身是正序。旧实现把这种合法对比误判成颠倒
    # （r49「昨天量掉了吗」点默认后实测撞上，2026-12-15）。正反都要测：不能修完变成放行一切。
    r6 = [
        ("对比 SQL：case when 本期在前、where between 上期..本期",
         "select sum(case when dt = '20261211' then ad_expo_cnt else 0 end) as cur,"
         " sum(case when dt = '20261210' then ad_expo_cnt else 0 end) as prev"
         " from adadm.mid_buy_convert_1d where dt between '20261210' and '20261211'", True),
        ("真颠倒：between 20261212..20261211",
         "select sum(ad_cost) from adadm.mid_buy_convert_1d where dt between '20261212' and '20261211'", False),
        ("单日 between 起止相等不算颠倒",
         "select sum(ad_cost) from adadm.mid_buy_convert_1d where dt between '20261211' and '20261211'", True),
        ("反例护栏：case when 乱序不能掩盖 where 的真颠倒",
         "select sum(case when dt = '20261210' then ad_expo_cnt else 0 end)"
         " from adadm.mid_buy_convert_1d where dt between '20261212' and '20261211'", False),
    ]
    r6fail = 0
    for desc, sql, want in r6:
        got = check_sql(sql, schema)
        if got.ok is not want:
            r6fail += 1
            print(f"✗ R6 {desc}：期望 {'放行' if want else '拦下'}，实得 {got.errors()}")
    print(f"R6 对比 SQL 起止：{len(r6) - r6fail}/{len(r6)} 条符合预期")
    fails += r6fail

    # 第五段：R16 单日窗口豁免（2026-12-16 加，devagent A5 实际撞上）。
    # A5 的源表 mid_settle_detail_1d 只有 dt=20261212 一天，问法「结算要按政策和结算周期
    # 看清楚…」无时间词，SQL 只能落在 `dt BETWEEN '20261212' AND '20261212'`，旧判据只看
    # 「无时间词 + SQL 只取一个分区」会把它误判成「把最近 7 天答成今天」。补的判据：**窗口
    # 本身起止相等（单日任务）时豁免**；窗口仍是 7 天 / 没传窗口时照旧必拦（不能变成放行一切）。
    # 必须显式传 window：反例集与 gold 回归都不传，豁免只在生产路径（window 由代码算）生效。
    SQ = ("20261212", "20261212")
    W7 = ("20261206", "20261212")
    r16 = [
        ("单日窗口 + 无时间词 + dt='20261212' → 豁免",
         "按行业看LTV合计",
         "select industry_id, round(sum(ltv_total_7d), 2) as v from adadm.adm_custom_disclose_ds"
         " where dt = '20261212' group by industry_id", SQ, set()),
        ("单日窗口 + 无时间词 + between 起止相等 → 豁免",
         "按行业看LTV合计",
         "select industry_id, round(sum(ltv_total_7d), 2) as v from adadm.adm_custom_disclose_ds"
         " where dt between '20261212' and '20261212' group by industry_id", SQ, set()),
        ("护栏：7 天窗口 + 无时间词 + 单日 → 仍必拦 R16",
         "按行业看LTV合计",
         "select industry_id, round(sum(ltv_total_7d), 2) as v from adadm.adm_custom_disclose_ds"
         " where dt = '20261212' group by industry_id", W7, {"R16_WINDOW_NARROWED"}),
        ("护栏：7 天窗口 + 「7日LTV」指标窗口 + 单日 → 仍必拦 R16",
         "按游戏看7日LTV，哪个游戏回本最好",
         "select game_id, round(sum(ltv_amt), 2) as v from adadm.mid_ltv_1d"
         " where dt = '20261212' and attrib_window = '7d' group by game_id order by v desc limit 1",
         W7, {"R16_WINDOW_NARROWED"}),
        ("护栏：未传窗口（反例集路径）+ 无时间词 + 单日 → 仍必拦 R16",
         "按行业看LTV合计",
         "select industry_id, round(sum(ltv_total_7d), 2) as v from adadm.adm_custom_disclose_ds"
         " where dt = '20261212' group by industry_id", None, {"R16_WINDOW_NARROWED"}),
    ]
    r16fail = 0
    for desc, q, sql, win, want in r16:
        got = check_sql(sql, schema, question=q, window=win)
        codes = {v.code for v in got.violations}
        if want:
            ok_ = (not got.ok) and bool(want & codes)
        else:
            ok_ = got.ok
        if not ok_:
            r16fail += 1
            print(f"✗ R16 {desc}：期望 {sorted(want) or '放行'}，实得 {sorted(codes)}")
    print(f"R16 单日窗口豁免：{len(r16) - r16fail}/{len(r16)} 条符合预期")
    fails += r16fail
    return 1 if fails else 0


if __name__ == "__main__":
    raise SystemExit(main())
