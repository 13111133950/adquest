#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""从 sql/schema.sql（DuckDB 可执行版）派生出 sql/schema_hive.sql（生产版）。

为什么要派生，而不是手写两份：
  手工维护两份 DDL 必然漂移，改一处忘一处，最后本地能跑、生产跑不了。
  这里以 DuckDB 版为唯一来源（因为它能被机器验证），Hive 版由脚本生成，
  每次改完 schema 重跑一次即可保证两边结构一致。

方言映射（见 sql/dialect.md）：
  VARCHAR      -> string
  BIGINT       -> bigint
  INTEGER      -> int
  DECIMAL(p,s) -> decimal(p,s)
  dt 列        -> 从列清单移出，改为 PARTITIONED BY (dt string)
  PRIMARY KEY  -> 删除（Hive 不做主键约束，靠上游保证）
  COMMENT ON TABLE -> 表级 COMMENT

用法：python scripts/gen_hive_ddl.py
"""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "sql" / "schema.sql"
DST = ROOT / "sql" / "schema_hive.sql"

TYPES = [
    (r"\bVARCHAR\b", "string"),
    (r"\bBIGINT\b", "bigint"),
    (r"\bINTEGER\b", "int"),
    (r"\bDECIMAL\((\d+),\s*(\d+)\)", r"decimal(\1,\2)"),
    (r"\bDATE\b", "date"),
]

text = SRC.read_text(encoding="utf-8")

# 表注释
table_comments = dict(re.findall(r"COMMENT ON TABLE ([\w.]+) IS '([^']*)';", text))

blocks = re.findall(
    r"CREATE OR REPLACE TABLE ([\w.]+) \((.*?)\n\);", text, flags=re.S)
assert blocks, "未解析到任何 CREATE TABLE，schema.sql 格式可能变了"

SCHEMA = "adadm"
assert all(n.startswith(SCHEMA + ".") for n, _ in blocks), \
    f"表名必须全限定为 {SCHEMA}.<table>，否则 Hive 侧会落到默认库"

out = [
    "\n".join([
        "-- ============================================================",
        "-- 游戏广告域 行业数据集市 DDL（Hive / Spark SQL 生产版）",
        "-- 本文件由 scripts/gen_hive_ddl.py 从 sql/schema.sql 自动派生，请勿手改。",
        f"-- 库（项目名）：{SCHEMA}；表名按层区分 mid_* / adm_* / dim_*，不带项目前缀。",
        "-- 分区：事实表按 dt（string, 8 位 yyyyMMdd）分区；维表不分区。",
        "-- 数据全部为合成数据，不含任何真实业务数据。",
        "-- ============================================================",
        "",
        f"CREATE DATABASE IF NOT EXISTS {SCHEMA};",
    ]),
]

n_part = 0
for name, body in blocks:
    cols, is_part = [], False
    for raw in body.split("\n"):
        line = raw.strip()
        if not line:
            continue
        if re.match(r"dt\s+VARCHAR,", line):
            is_part = True          # dt 移出列清单，进 PARTITIONED BY
            continue
        line = re.sub(r"\s+PRIMARY KEY", "", line)
        for pat, rep in TYPES:
            line = re.sub(pat, rep, line)
        cols.append("    " + line)

    ddl = f"CREATE TABLE IF NOT EXISTS {name} (\n" + "\n".join(cols) + "\n)"
    if is_part:
        n_part += 1
        ddl += "\nPARTITIONED BY (dt string)"
        ddl += "\nSTORED AS PARQUET\nTBLPROPERTIES ('parquet.compression'='snappy')"
    comment = table_comments.get(name)
    if comment:
        ddl += f"\nCOMMENT '{comment}'"
    out.append(ddl + ";")

DST.write_text("\n\n".join(out) + "\n", encoding="utf-8")

print(f"已生成 {DST.name}：{len(blocks)} 张表，其中分区表 {n_part} 张，维表 {len(blocks) - n_part} 张")
print(f"表注释带出 {len(table_comments)} 条")
