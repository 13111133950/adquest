#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""游戏广告域合成数据生成器（可复现，无第三方依赖）。

用法：python scripts/gen_data.py
产物：data/*.csv（18 张表），并打印自洽性校验结果。
纪律：固定种子；父子粒度自洽；归因窗口与 ROI 必须单调。
"""
import csv
import math
import random
import datetime as dtm
from pathlib import Path

SEED = 42
ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "data"
OUT.mkdir(parents=True, exist_ok=True)

END = dtm.date(2026, 12, 12)
DAYS = 200
DATES = [(END - dtm.timedelta(days=i)).strftime('%Y%m%d') for i in range(DAYS - 1, -1, -1)]

ATTR_WINDOWS = ["1d", "24h", "3d", "7d", "30d", "90d", "180d"]
LT_DISCLOSE_WINDOWS = ["1d", "24h", "3d", "7d", "30d", "90d", "180d"]
CURVE = {"1d": 0.30, "24h": 0.42, "3d": 0.55, "7d": 0.68, "30d": 0.82, "90d": 0.93, "180d": 1.00}
COST_WINDOWS = [("1d", 1), ("7d", 7), ("30d", 30), ("90d", 90), ("180d", 180)]

rng = random.Random(SEED)
fmt = lambda x: f"{x:.2f}"


def write(table, header, rows):
    path = OUT / f"{table}.csv"
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(header)
        w.writerows(rows)
    return len(rows)


# ---------------- 维度 ----------------
INDUSTRIES = [(1, "游戏-休闲"), (2, "游戏-中重度"), (3, "游戏-小游戏"), (4, "游戏-出海")]
write("dim_industry_df", ["industry_id", "industry_name"], INDUSTRIES)

PRINCIPLES = []
for i in range(1, 11):
    pid = f"C{i:03d}"
    ind = (i - 1) % 4 + 1
    q = 0.6 + 0.12 * (i % 6)          # 委托人质量因子，决定 LTV 水平
    PRINCIPLES.append(dict(principle_id=pid, principle_name=f"委托人{i:02d}", industry_id=ind,
                           principal_type="直客" if i % 2 else "代理", q=q))
write("dim_principle_df",
      ["principle_id", "principle_name", "industry_id", "principal_type", "contract_start", "contract_end"],
      [[p["principle_id"], p["principle_name"], p["industry_id"], p["principal_type"],
        "2025-01-01", "2027-12-31"] for p in PRINCIPLES])

GROUPS, ADS = [], []
for gi in range(1, 41):
    gid = f"G{gi:04d}"
    p = PRINCIPLES[(gi - 1) % len(PRINCIPLES)]
    parent = "G0001" if gi <= 5 else f"G{(gi - 1) // 5 * 5 + 1:04d}"
    GROUPS.append(dict(group_id=gid, principle_id=p["principle_id"], parent_unit_id=parent))
    for k in range(3):
        ADS.append(dict(ad_id=f"A{gi:04d}{k + 1}", group_id=gid, principle_id=p["principle_id"],
                        ad_type=["视频", "图片", "原生"][k],
                        cost0=round(rng.uniform(300, 3000), 2),
                        cpc=round(rng.uniform(0.5, 3.0), 2),
                        ctr=round(rng.uniform(0.01, 0.05), 4),
                        cvr=round(rng.uniform(0.05, 0.25), 4),
                        pay=round(rng.uniform(0.01, 0.08), 4)))

write("dim_group_df", ["group_id", "group_name", "principle_id", "parent_unit_id", "status"],
      [[g["group_id"], f"单元{g['group_id']}", g["principle_id"], g["parent_unit_id"], "启用"] for g in GROUPS])
GROUP_PARENT = {g["group_id"]: g["parent_unit_id"] for g in GROUPS}
write("dim_ad_df", ["ad_id", "ad_name", "group_id", "principle_id", "ad_type", "status"],
      [[a["ad_id"], f"创意{a['ad_id']}", a["group_id"], a["principle_id"], a["ad_type"], "启用"] for a in ADS])

GAMES = [dict(game_id=f"GM{i:02d}", game_type="IAA" if i % 2 else "IAP",
              principle_id=PRINCIPLES[(i - 1) % 10]["principle_id"]) for i in range(1, 13)]
write("dim_game_df", ["game_id", "game_name", "game_type", "principle_id"],
      [[g["game_id"], f"游戏{g['game_id']}", g["game_type"], g["principle_id"]] for g in GAMES])

POS_TYPES = ["开屏", "激励视频", "插屏", "Banner"]
AD_POS = []
for g in GAMES:
    for t in POS_TYPES[:2]:
        AD_POS.append(dict(ad_pos_id=f"P{g['game_id']}_{t[:2]}", ad_pos_name=f"{g['game_id']}-{t}",
                           game_id=g["game_id"], pos_type=t, ecpm=rng.uniform(10, 80)))
write("dim_ad_pos_df", ["ad_pos_id", "ad_pos_name", "game_id", "pos_type"],
      [[p["ad_pos_id"], p["ad_pos_name"], p["game_id"], p["pos_type"]] for p in AD_POS])

POLICIES = [dict(policy_id=f"POL{i:02d}", policy_name=f"游戏行业政策{i}", industry_id=i, settle_cycle="季度",
                 ratio=round(rng.uniform(0.02, 0.08), 4)) for i in range(1, 6)]
write("dim_policy_df",
      ["policy_id", "policy_name", "industry_id", "settle_cycle", "status", "effect_start", "effect_end"],
      [[p["policy_id"], p["policy_name"], p["industry_id"], p["settle_cycle"], "生效", "2025-04-01", "2026-12-31"]
       for p in POLICIES])

# ---------------- 买量转化（ad_id × 日期） ----------------
season = lambda d: 1.0 + 0.22 * math.sin(2 * math.pi * (d.weekday() + 1) / 7)
buy_rows = []
cost_by_principle = {p["principle_id"]: {d: 0.0 for d in DATES} for p in PRINCIPLES}
for a in ADS:
    for i, dt in enumerate(DATES):
        d = dtm.date.fromisoformat(dt)
        trend = 1.0 + 0.0015 * i
        noise = rng.uniform(0.85, 1.15)
        cost = round(a["cost0"] * season(d) * trend * noise, 2)
        clk = max(1, int(cost / a["cpc"]))
        expo = max(clk, int(clk / a["ctr"]))
        act = max(0, int(clk * a["cvr"]))
        pay = max(0, int(act * a["pay"]))
        buy_rows.append([dt, a["principle_id"], a["group_id"], a["ad_id"],
                         GROUP_PARENT[a["group_id"]], a["ad_id"],
                         fmt(cost), expo, clk, act, pay, fmt(pay * rng.uniform(30, 200))])
        cost_by_principle[a["principle_id"]][dt] += cost
write("mid_buy_convert_1d",
      ["dt", "principle_id", "group_id", "ad_id", "parent_unit_id", "child_unit_id",
       "ad_cost", "ad_expo_cnt", "ad_clk_cnt", "activate_cnt", "pay_cnt", "pay_amt"], buy_rows)

# ---------------- 媒体变现（ad_pos × 日期） ----------------
mon_rows = []
rev_by_game = {g["game_id"]: {d: 0.0 for d in DATES} for g in GAMES}
for p in AD_POS:
    for i, dt in enumerate(DATES):
        d = dtm.date.fromisoformat(dt)
        expo = int(rng.uniform(20000, 200000) * season(d) * (1 + 0.001 * i))
        show = int(expo * rng.uniform(0.6, 0.9))
        uv = int(show * rng.uniform(0.35, 0.6))
        rev = round(expo / 1000 * p["ecpm"] * rng.uniform(0.9, 1.1), 2)
        mon_rows.append([dt, p["game_id"], p["ad_pos_id"], expo, show, uv, fmt(rev)])
        rev_by_game[p["game_id"]][dt] += rev
write("mid_media_monetize_1d",
      ["dt", "game_id", "ad_pos_id", "media_expo_cnt", "ad_show_cnt", "show_uv", "media_revenue"], mon_rows)

# ---------------- LTV（principle × game × 变现类型 × 归因窗口） ----------------
# 2026-12-14 修：原来 game_id 写死空串（28000 行全 NULL），而语义层 grains 声明含 game，
# 于是「按游戏看 LTV」恒 0 行（r14 实测），排查时先怀疑模型、再怀疑 SQL，最后才发现是造数。
# 现在把委托人的 LTV 按它的游戏数**均分**，每款游戏都产出 IAA / IAP 两份
# （混合变现：一款游戏可以同时有广告和内购收入，所以 game_type 是变现类型，不是 dim_game 的类型副本）。
# 保和：Σ_games (base / n) = base → 按委托人聚合的数值与改前一致，只多了 game 这一层。
GAMES_BY_P = {p["principle_id"]: [g["game_id"] for g in GAMES
                                  if g["principle_id"] == p["principle_id"]] for p in PRINCIPLES}
ltv_rows = []
for p in PRINCIPLES:
    games = GAMES_BY_P[p["principle_id"]]
    for gt, k in (("IAA", 0.25), ("IAP", 0.45)):
        for dt in DATES:
            base = cost_by_principle[p["principle_id"]][dt] * k * p["q"]
            for w in ATTR_WINDOWS:
                amt = base * CURVE[w]
                uv = int(amt / rng.uniform(60, 300))
                for gid in games:
                    ltv_rows.append([dt, p["principle_id"], gid, gt, w,
                                     fmt(amt / len(games)), uv // len(games)])
write("mid_ltv_1d",
      ["dt", "principle_id", "game_id", "game_type", "attrib_window", "ltv_amt", "pay_uv"], ltv_rows)

# ---------------- 归因（group × 创意 × 类型 × 窗口，只留近 60 天） ----------------
# 2026-12-14 修：ad_id 原来写死空串（36000 行全 NULL），语义层 grain 说按创意、真键只能落在
# group 上——「按创意看归因率」join dim_ad_df 恒 0 行。现在把每组归因量按它的 3 个创意均分，保和。
att_rows = []
recent = DATES[-60:]
ADS_BY_GROUP = {}
for a in ADS:
    ADS_BY_GROUP.setdefault(a["group_id"], []).append(a["ad_id"])
for g in GROUPS:
    ads = ADS_BY_GROUP[g["group_id"]]
    n_ad = len(ads)
    for at in ("点击", "曝光", "自然"):
        for w in ("1d", "24h", "3d", "7d", "30d"):
            for dt in recent:
                base = cost_by_principle[g["principle_id"]][dt] / 60 * rng.uniform(0.02, 0.05)
                act, pay, amt = int(base * 10 * CURVE[w]), int(base * 2), base * CURVE[w]
                for ad in ads:
                    att_rows.append([dt, g["principle_id"], g["group_id"], ad, at, w,
                                     act // n_ad, pay // n_ad, fmt(amt / n_ad)])
write("mid_attrib_1d",
      ["dt", "principle_id", "group_id", "ad_id", "attrib_type", "attrib_window",
       "attrib_activate_cnt", "attrib_pay_cnt", "attrib_pay_amt"], att_rows)

# ---------------- 复访 / 流量 ----------------
rev_rows, trf_rows = [], []
SRC = ("联动", "广告", "桌面快捷方式")
CH = ("应用商店", "买量", "自然", "社交")
for g in GAMES:
    for dt in DATES:
        dau = int(rng.uniform(20000, 120000))
        new = int(dau * rng.uniform(0.05, 0.15))
        trf_rows.append([dt, g["game_id"], CH[int(g["game_id"][2:]) % 4], dau, new,
                         int(dau * rng.uniform(0.3, 0.6)), int(dau * rng.uniform(0.01, 0.05))])
        for s in SRC:
            uv = int(dau * rng.uniform(0.05, 0.15) * (1.6 if s == "联动" else 1.0))
            rev_rows.append([dt, g["game_id"], s, uv, int(uv * rng.uniform(1.2, 2.5))])
write("mid_traffic_1d",
      ["dt", "game_id", "channel", "dau", "new_uv", "active_uv", "pay_uv"], trf_rows)
write("mid_revisit_1d",
      ["dt", "game_id", "revisit_src", "revisit_uv", "revisit_cnt"], rev_rows)

# ---------------- 政策（基数 / 结算 / 汇总 / 因子） ----------------
base_rows = []
for pol in POLICIES:
    for p in PRINCIPLES:
        if p["industry_id"] != pol["industry_id"]:
            continue
        for dt in DATES:
            bc = round(cost_by_principle[p["principle_id"]][dt], 2)
            br = round(rev_by_game[GAMES[0]["game_id"]][dt] / 10, 2)
            base_rows.append([dt, pol["policy_id"], f"OBJ{p['principle_id']}", p["principle_id"],
                              fmt(bc), fmt(br), fmt(bc * pol["ratio"])])
write("mid_policy_base_1d",
      ["dt", "policy_id", "policy_object_id", "principle_id", "base_cost", "base_revenue", "base_share_amt"], base_rows)

set_rows, settle_acc = [], {}
for pol in POLICIES:
    for p in PRINCIPLES:
        if p["industry_id"] != pol["industry_id"]:
            continue
        for q in range(1, 5):
            sid = f"S{pol['policy_id']}{p['principle_id']}Q{q}"
            expect = round(sum(cost_by_principle[p["principle_id"]][d] for d in DATES[-20:]) * pol["ratio"], 2)
            settle = round(expect * rng.uniform(0.96, 1.0), 2)
            set_rows.append([DATES[-1], pol["policy_id"], sid, p["principle_id"], fmt(settle), fmt(expect),
                             fmt(expect - settle)])
            acc = settle_acc.setdefault(pol["policy_id"], dict(
                industry_id=pol["industry_id"], ratio=pol["ratio"],
                settle=0.0, expect=0.0, payout=0))
            acc["settle"] += settle
            acc["expect"] += expect
            acc["payout"] += int(rng.uniform(1, 30))

# 2026-12-14 修：原来每个 (政策, 委托人) 追加一行，40 行却只对应 4 个 (policy, industry, cycle, dt) 键，
# 而语义层声明的 grain 就是后者——「一行一结」是假的，join 到它会被放大 10 倍。
# 汇总表按声明的 grain 聚合；委托人分层的明细留在 mid_settle_detail_1d（那张表本来就有 principle_id）。
settle_summary = []
for pol in POLICIES:
    acc = settle_acc.get(pol["policy_id"])
    if not acc or not acc["expect"]:
        continue  # 该行业没有委托人 → 没有结算行（不是 0 行数据，是本来就不该有）
    settle_summary.append([DATES[-1], pol["policy_id"], acc["industry_id"], "2026Q4",
                           fmt(acc["settle"]), fmt(acc["expect"]), acc["ratio"],
                           round(acc["settle"] / acc["expect"], 4), acc["payout"]])
write("mid_settle_detail_1d",
      ["dt", "policy_id", "settle_id", "principle_id", "settle_amt", "expect_amt", "diff_amt"], set_rows)
write("adm_policy_settle_ds",
      ["dt", "policy_id", "industry_id", "settle_cycle", "settle_amt", "base_amt", "policy_ratio",
       "achieve_rate", "payout_cnt"], settle_summary)

fac_rows = []
for pol in POLICIES:
    for code, val in (("BASE_COST", 100), ("RATIO_L1", 0.02), ("RATIO_L2", 0.05)):
        for ver in ("v2025Q1", "v2026Q1"):
            fac_rows.append([DATES[-1], pol["policy_id"], code, val, "2026-01-01", "2026-12-31", ver])
write("adm_policy_factor_ds",
      ["dt", "policy_id", "factor_code", "factor_value", "effect_start", "effect_end", "version"], fac_rows)

# ---------------- 用户标签 / 算法特征 ----------------
tag_rows = [[DATES[-1], f"U{i:06d}", "广告染色" if i % 3 else "人群包",
             "高价值" if i % 5 == 0 else "普通", "2026-12-31"] for i in range(1, 5001)]
write("mid_user_tag_1d",
      ["dt", "user_id", "tag_type", "tag_value", "expire_date"], tag_rows)

feat_rows = [[DATES[-1], f"U{i:06d}", AD_POS[i % len(AD_POS)]["ad_pos_id"], "7d",
              round(rng.uniform(0, 500), 4), int(rng.uniform(0, 5000)), int(rng.uniform(0, 200)),
              1 if i % 10 == 0 else 0] for i in range(1, 5001)]
write("adm_algo_feature_ds",
      ["dt", "user_id", "ad_pos_id", "time_win", "feat_cost_7d", "feat_expo_7d", "feat_clk_7d", "label_activate"],
      feat_rows)

# ---------------- 应用层：对客披露宽表（核心展示表） ----------------
disclose_header = ["dt", "principle_id", "industry_id"]
for suf, _ in COST_WINDOWS:
    disclose_header.append(f"ad_cost_{suf}")
disclose_header += ["ad_cost_7d_avg", "ad_cost_30d_avg"]
for gt in ("iaa", "iap", "total"):
    for w in LT_DISCLOSE_WINDOWS:
        disclose_header.append(f"ltv_{gt}_{w}")
for w in LT_DISCLOSE_WINDOWS:
    disclose_header.append(f"roi_{w}")

idx = {d: i for i, d in enumerate(DATES)}
disclose_rows = []
for p in PRINCIPLES:
    series = [cost_by_principle[p["principle_id"]][d] for d in DATES]
    for i, dt in enumerate(DATES):
        row = [dt, p["principle_id"], p["industry_id"]]
        for suf, n in COST_WINDOWS:
            row.append(fmt(sum(series[max(0, i - n + 1):i + 1])))
        row.append(fmt(sum(series[max(0, i - 6):i + 1]) / 7))
        row.append(fmt(sum(series[max(0, i - 29):i + 1]) / 30))
        daily = series[i]
        iaa = {w: daily * 0.25 * p["q"] * CURVE[w] for w in LT_DISCLOSE_WINDOWS}
        iap = {w: daily * 0.45 * p["q"] * CURVE[w] for w in LT_DISCLOSE_WINDOWS}
        for gt, d in (("iaa", iaa), ("iap", iap), ("total", {w: iaa[w] + iap[w] for w in LT_DISCLOSE_WINDOWS})):
            for w in LT_DISCLOSE_WINDOWS:
                row.append(fmt(d[w]))
        for w in LT_DISCLOSE_WINDOWS:
            row.append(f"{(iaa[w] + iap[w]) / daily:.4f}" if daily else "0.0000")
        disclose_rows.append(row)
write("adm_custom_disclose_ds", disclose_header, disclose_rows)

# ---------------- 应用层：买量归因汇总 ----------------
bas_rows = []
for p in PRINCIPLES:
    pos = AD_POS[int(p["principle_id"][1:]) % len(AD_POS)]
    series_cost = [cost_by_principle[p["principle_id"]][d] for d in DATES]
    series_act = [int(c / 40) for c in series_cost]
    # 不消耗 rng：避免改变后面表的数据序列（2026-12-16 新增 C3 的 pay_rate_7d）
    pay_ratio = 0.05 + (int(p["principle_id"][1:]) % 6) * 0.01
    for i, dt in enumerate(DATES):
        c1, c7 = series_cost[i], sum(series_cost[max(0, i - 6):i + 1])
        c30 = sum(series_cost[max(0, i - 29):i + 1])
        a1, a7 = series_act[i], sum(series_act[max(0, i - 6):i + 1])
        pay7 = int(round(a7 * pay_ratio))
        bas_rows.append([dt, p["industry_id"], pos["ad_pos_id"], p["principle_id"], fmt(c1), fmt(c7), fmt(c30),
                         a1, a7, round(rng.uniform(0.55, 0.95), 4), round(rng.uniform(0.55, 0.95), 4),
                         pay7, round(pay7 / a7, 4) if a7 else 0.0])
write("adm_buy_attrib_summary_ds",
      ["dt", "industry_id", "ad_pos_id", "principle_id", "ad_cost_1d", "ad_cost_7d", "ad_cost_30d",
       "activate_cnt_1d", "activate_cnt_7d", "attrib_rate_1d", "attrib_rate_7d",
       "pay_cnt_7d", "pay_rate_7d"], bas_rows)

# ---------------- 中间层：行业分析大宽表 ----------------
gw_rows = []
for p in PRINCIPLES:
    for dt in DATES:
        c = cost_by_principle[p["principle_id"]][dt]
        gw_rows.append([dt, p["industry_id"], p["principle_id"], fmt(c), int(c / 2.2), int(c / 2.2 * 0.03),
                        int(c / 2.2 * 0.03 * 0.15), fmt(rev_by_game[GAMES[0]["game_id"]][dt] / 10),
                        fmt(c * 0.7 * p["q"]), int(c / 300), fmt(c * 0.03)])
write("mid_game_1d",
      ["dt", "industry_id", "principle_id", "ad_cost", "ad_expo_cnt", "ad_clk_cnt", "activate_cnt",
       "media_revenue", "ltv_total", "revisit_uv", "base_cost"], gw_rows)

# ---------------- 校验 ----------------
print("=== 表行数 ===")
for f in sorted(OUT.glob("*.csv")):
    with f.open(encoding="utf-8") as fh:
        n = sum(1 for _ in fh) - 1
    print(f"{f.stem:52s} {n:>8d}")

print("\n=== 自洽校验 ===")
hdr_ok = True
d = OUT / "adm_custom_disclose_ds.csv"
with d.open(encoding="utf-8") as fh:
    rows = list(csv.DictReader(fh))
bad_ltv = bad_roi = 0
for r in rows:
    for gt in ("iaa", "iap", "total"):
        vals = [float(r[f"ltv_{gt}_{w}"]) for w in LT_DISCLOSE_WINDOWS]
        if any(vals[i] > vals[i + 1] + 1e-6 for i in range(len(vals) - 1)):
            bad_ltv += 1
    rv = [float(r[f"roi_{w}"]) for w in LT_DISCLOSE_WINDOWS]
    if any(rv[i] > rv[i + 1] + 1e-6 for i in range(len(rv) - 1)):
        bad_roi += 1
print(f"LTV 窗口单调性异常行数: {bad_ltv}")
print(f"ROI 窗口单调性异常行数: {bad_roi}")

p0 = rows[30]
check7 = sum(cost_by_principle[p0["principle_id"]][d] for d in DATES[max(0, 30 - 6):31])
print(f"交叉核对 {p0['principle_id']} ad_cost_7d: CSV={p0['ad_cost_7d']} 重算={check7:.2f}")

with (OUT / "mid_settle_detail_1d.csv").open(encoding="utf-8") as fh:
    srows = list(csv.DictReader(fh))
bad_settle = sum(1 for r in srows if float(r["settle_amt"]) > float(r["expect_amt"]) + 1e-6)
print(f"结算金额 > 基数 的异常行数: {bad_settle}")
print("\n=== 可用性自检（2026-12-14 加：列有值才叫「能按它分组」）===")
for tbl, col in (("mid_ltv_1d", "game_id"), ("mid_attrib_1d", "ad_id")):
    with (OUT / f"{tbl}.csv").open(encoding="utf-8") as fh:
        rs = list(csv.DictReader(fh))
    empty = sum(1 for r in rs if not r[col])
    print(f"{tbl}.{col}: {len(rs)} 行，空值 {empty} "
          f"{'OK' if not empty else 'FAIL：全 NULL 会让按该维度分组恒 0 行'}")
with (OUT / "adm_policy_settle_ds.csv").open(encoding="utf-8") as fh:
    ps = list(csv.DictReader(fh))
pkeys = {(r["policy_id"], r["industry_id"], r["settle_cycle"], r["dt"]) for r in ps}
print(f"adm_policy_settle_ds: {len(ps)} 行 / {len(pkeys)} 键 "
      f"{'OK' if len(ps) == len(pkeys) else 'FAIL：声明的 grain 在数据上不唯一'}")

print("\n完成。下一步：pip install duckdb，然后见 README。")
