#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""建库 + 装载 CSV + 冒烟查询。

用法：python scripts/load.py
前置：pip install duckdb；先跑过 scripts/gen_data.py
"""
import csv
from pathlib import Path

import duckdb

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "adquest.duckdb"
if DB.exists():
    DB.unlink()

con = duckdb.connect(str(DB))
con.execute((ROOT / "sql" / "schema.sql").read_text(encoding="utf-8"))

SCHEMA = "adadm"   # 库名即项目名，与 sql/schema.sql 的 CREATE SCHEMA 对应
tables = [r[0] for r in con.execute(
    "select table_name from information_schema.tables "
    "where table_schema = ? order by 1", [SCHEMA]).fetchall()]
assert len(tables) >= 22, f"表数异常：{len(tables)}（基线 22 张，交付登记只会增不会减）"
_no_csv = [t for t in tables if not (ROOT / "data" / f"{t}.csv").exists()]
if _no_csv:
    raise SystemExit(f"物理库表缺少 CSV（schema.sql 有、data/ 无）：{_no_csv}")

print("=== 装载 ===")
for t in tables:
    path = ROOT / "data" / f"{t}.csv"
    with path.open(encoding="utf-8") as f:
        header = next(csv.reader(f))
    cols = [r[0] for r in con.execute(
        "select column_name from information_schema.columns "
        "where table_schema = ? and table_name = ? order by ordinal_position",
        [SCHEMA, t]).fetchall()]
    if cols != header:
        raise SystemExit(f"列不匹配 {t}\n schema={cols}\n csv={header}")
    con.execute(f"copy {SCHEMA}.{t} from '{path.as_posix()}' (format csv, header true)")
    n = con.execute(f"select count(*) from {SCHEMA}.{t}").fetchone()[0]
    print(f"  {t:52s} {n:>8d}")

print("\n=== 冒烟查询 1：近 30 天总消耗 vs 日均（只差一个词） ===")
q1 = """
select principle_id,
       round(ad_cost_30d, 2)        as cost_30d_sum,
       round(ad_cost_30d_avg, 2)    as cost_30d_avg,
       round(ad_cost_30d / nullif(ad_cost_30d_avg, 0), 1) as ratio
from adadm.adm_custom_disclose_ds
where dt = '20261212'
order by cost_30d_sum desc limit 5
"""
for r in con.execute(q1).fetchall():
    print("  ", r)

print("\n=== 冒烟查询 2：归因窗口不同，ROI 排名可能不同 ===")
q2 = """
select principle_id, round(roi_7d, 3) as roi_7d, round(roi_180d, 3) as roi_180d,
       round(roi_180d / nullif(roi_7d, 0), 2) as growth
from adadm.adm_custom_disclose_ds
where dt = '20261212'
order by roi_180d desc limit 5
"""
for r in con.execute(q2).fetchall():
    print("  ", r)

print("\n=== 冒烟查询 3：创意粒度 vs 单元粒度（粒度陷阱） ===")
q3 = """
select 'ad_id'  as grain, count(distinct ad_id)   as n, round(sum(ad_cost), 2) as cost
from adadm.mid_buy_convert_1d where dt = '20261212'
union all
select 'group_id', count(distinct group_id), round(sum(ad_cost), 2)
from adadm.mid_buy_convert_1d where dt = '20261212'
"""
for r in con.execute(q3).fetchall():
    print("  ", r)

print("\n=== 冒烟查询 4：IAP 7 天 ROI（归因族 ÷ 观察族） ===")
q4 = """
select principle_id,
       round(ltv_iap_7d, 2) as ltv_iap_7d,
       round(ad_cost_1d, 2) as ad_cost_1d,
       round(ltv_iap_7d / nullif(ad_cost_1d, 0), 4) as roi_iap_7d_manual
from adadm.adm_custom_disclose_ds
where dt = '20261212' order by roi_iap_7d_manual desc limit 3
"""
for r in con.execute(q4).fetchall():
    print("  ", r)

print(f"\n库文件：{DB}")
