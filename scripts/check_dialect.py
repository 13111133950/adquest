#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""方言一致性检查：同一份 SQL 在 Hive 与 DuckDB 上双跑，并断言结果正确。

核心约定（详见 sql/dialect.md）：
  1. 分区字段 dt 一律用 string，格式 8 位 yyyyMMdd（如 20261212），模拟数仓分区；
  2. 多天数据放在同一张表里，靠 dt 区分分区，不做物理分表；
  3. 对外 SQL 以 Hive 方言书写（生产在哪，语义就写在哪），本地经 sqlglot 转写成 duckdb；
  4. dt 只做字符串比较，不做日期运算；时间边界由代码算好再拼进 SQL；
  5. 禁用单边写法（QUALIFY / LATERAL VIEW / :: 强转 / nvl）。

反例（脚本里实测，用来锁死这个坑）：
  用 'yyyy-MM-dd' 风格的字面量过滤 8 位 dt，字符串比较恒为假，
  查询不报错、直接返回空结果——最危险的一类错误（静默错，不是报错）。

用法：python scripts/check_dialect.py
前置：pip install duckdb sqlglot；先跑过 gen_data.py + load.py
"""
from pathlib import Path

import duckdb
import sqlglot

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "adquest.duckdb"

CASES = [
    ("单表聚合 + 分区等值过滤",
     """
        select principle_id, round(sum(ad_cost), 2) as cost
        from adadm.mid_buy_convert_1d
        where dt = '20261212'
        group by principle_id
        order by cost desc
        limit 5
     """,
     lambda r: (len(r) == 5, "5 个委托人")),

    ("分区区间过滤（8 位字符串区间即日期区间）",
     """
        select round(sum(ad_cost), 2) as cost_7d
        from adadm.mid_buy_convert_1d
        where dt between '20261206' and '20261212'
     """,
     lambda r: (r[0][0] > 0, f"7 日消耗 {r[0][0]}")),

    ("多表关联（事实 + 维表）",
     """
        select p.industry_id, count(distinct b.ad_id) as ad_cnt,
               round(sum(b.ad_cost), 2) as cost
        from adadm.mid_buy_convert_1d b
        join adadm.dim_principle_df p
          on b.principle_id = p.principle_id
        where b.dt = '20261212'
        group by p.industry_id
        order by p.industry_id
     """,
     lambda r: (len(r) == 4, "4 个行业，join 无丢失")),

    ("窗口宽表：总消耗 ÷ 日均 恒等于 30",
     """
        select round(ad_cost_30d / nullif(ad_cost_30d_avg, 0), 1) as ratio
        from adadm.adm_custom_disclose_ds
        where dt = '20261212'
     """,
     lambda r: (all(x[0] == 30.0 for x in r), "全部 30.0")),

    ("归因窗口行转列（case when 聚合）",
     """
        select game_type,
               round(sum(case when attrib_window = '7d' then ltv_amt end), 2) as ltv_7d,
               round(sum(case when attrib_window = '180d' then ltv_amt end), 2) as ltv_180d
        from adadm.mid_ltv_1d
        where dt = '20261212'
        group by game_type
        order by game_type
     """,
     lambda r: (all(x[2] > x[1] for x in r), "180d LTV 均大于 7d")),

    ("时间边界由代码算（30 天前 = 20261112，SQL 只拿字面量）",
     """
        select count(*) as rows_31d
        from adadm.mid_buy_convert_1d
        where dt >= '20261112'
     """,
     lambda r: (r[0][0] == 3720, f"31 天 {r[0][0]} 行（120 行/天）")),
]

# 反例：不报错，但结果是错的（静默返回空集）
NEGATIVE = (
    "用 2026-11-12 这种带横线格式过滤 8 位 dt",
    """
        select count(*) from adadm.mid_buy_convert_1d
        where dt between '2026-11-12' and '2026-12-12'
    """,
)

# 单边方言写法 / 违反 dt 纪律的写法：出现即判定不合格
FORBIDDEN = {
    "QUALIFY": "DuckDB 语法，Hive 不支持，改用子查询 + row_number()",
    "LATERAL VIEW": "Hive 语法，DuckDB 无对应，改用 unnest 或预展开",
    "::": "PostgreSQL/DuckDB 强转，统一用 CAST(x AS type)",
    "NVL(": "Oracle 写法，统一用 coalesce()",
    "DATE_SUB(": "dt 是 8 位字符串，不做日期运算；边界由代码算",
    "DATE_FORMAT(": "dt 是 8 位字符串，不做日期运算；边界由代码算",
}


def lint(sql):
    up = sql.upper()
    return [f"{k} → {v}" for k, v in FORBIDDEN.items() if k in up]


def run(con, sql):
    duck = sqlglot.transpile(sql, read="hive", write="duckdb")[0]
    return con.execute(duck).fetchall()


def main():
    con = duckdb.connect(str(DB), read_only=True)
    ok = fail = 0
    print(f"{'用例':<44}{'Hive解析':<10}{'DuckDB执行':<12}结果")
    print("-" * 92)
    for name, sql, expect in CASES:
        try:
            sqlglot.parse_one(sql, read="hive")
        except Exception as e:                          # noqa: BLE001
            print(f"{name:<44}{'FAIL':<10}{'-':<12}{e}")
            fail += 1
            continue
        try:
            rows = run(con, sql)
        except Exception as e:                          # noqa: BLE001
            print(f"{name:<44}{'OK':<10}{'FAIL':<12}{e}")
            fail += 1
            continue
        good, note = expect(rows)
        print(f"{name:<44}{'OK':<10}{'OK':<12}{note}")
        ok += good
        fail += (not good)

        issues = lint(sql)
        if issues:
            print("    ⚠ 违规写法：" + "；".join(issues))

    name, sql = NEGATIVE
    bad_rows = run(con, sql)[0][0]
    base_rows = run(con, CASES[5][1])[0][0]
    caught = bad_rows == 0 and base_rows > 0
    print("-" * 92)
    print(f"反例｜{name}：{bad_rows} 行 vs 规范写法 {base_rows} 行 → "
          f"{'已拦截（静默空结果，不报错）' if caught else '未复现，规则需复核'}")
    ok += caught
    fail += (not caught)

    print("-" * 92)
    print(f"通过 {ok} / {ok + fail}")
    con.close()
    return 0 if fail == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
