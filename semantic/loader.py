#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""语义层加载器 + 一致性校验 + 白名单产出。

为什么要有这个脚本：
  语义层（YAML）和物理表（DDL）是两份东西，必然漂移。若语义层写了不存在的字段，
  模型生成的 SQL 一定报错，而错误会算在"模型不行"头上。所以把一致性做成硬门禁：
  YAML 里的表/字段必须与 DuckDB 里的真实结构逐一对上，否则直接失败退出。

校验项（全部为 fail 级，不止 warning）：
  1. 表集合一致：YAML 22 张 == 物理库 22 张
  2. 字段集合与顺序一致：逐表比对（顺序错位也能抓到）
  3. 类型一致：归一化后比对（VARCHAR↔string / BIGINT↔bigint / INTEGER↔int / DECIMAL↔decimal）
  4. exposure 取值合法（query / restricted / pii）
  5. 指标引用的表存在且 exposed=true
  6. 指标 expr 里的裸字段可在该表找到；`xxx_w` 视为窗口占位，要求 xxx_<window> 存在
     （cross_table=true 的指标只做提示，因为字段分属两表，需 join）

产出（供阶段 2/3/5 消费）：
  build/schema.json     完整结构化语义（表、粒度、分区、枚举、指标）
  build/whitelist.json  可出现在生成 SQL 里的字段白名单（按表）
  build/denylist.json   受限 / PII 字段与拒答理由（阶段 5 拒答用）

用法：python semantic/loader.py [--db adquest.duckdb]
"""
from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

import duckdb
import yaml

ROOT = Path(__file__).resolve().parents[1]
SEM = ROOT / "semantic"
BUILD = ROOT / "build"

SQL_WORDS = {
    "sum", "count", "distinct", "where", "group", "by", "and", "or", "case", "when",
    "then", "else", "end", "null", "as", "cast", "coalesce", "nullif", "round",
    "max", "min", "avg", "from", "select", "over", "partition", "div", "desc", "asc",
}
LEVELS = {"query", "restricted", "pii"}


def norm_type(t: str) -> str:
    t = t.strip().lower()
    t = re.sub(r"\bvarchar\b", "string", t)
    t = re.sub(r"\bbigint\b", "bigint", t)
    t = re.sub(r"\binteger\b|\bint\b", "int", t)
    t = re.sub(r"\bdecimal\b", "decimal", t)
    t = re.sub(r"\s+", "", t)
    return t


def db_shape(con, schema: str):
    tabs = [r[0] for r in con.execute(
        "select table_name from information_schema.tables "
        "where table_schema = ? order by 1", [schema]).fetchall()]
    shape = {}
    for t in tabs:
        cols = con.execute(
            "select column_name, data_type from information_schema.columns "
            "where table_schema = ? and table_name = ? order by ordinal_position",
            [schema, t]).fetchall()
        shape[t] = [{"name": c, "type": norm_type(dt)} for c, dt in cols]
    return shape


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="adquest.duckdb")
    ap.add_argument("--tables", default="semantic/tables.yaml")
    ap.add_argument("--metrics", default="semantic/metrics.yaml")
    args = ap.parse_args()

    tables_doc = yaml.safe_load((ROOT / args.tables).read_text(encoding="utf-8"))
    metrics_doc = yaml.safe_load((ROOT / args.metrics).read_text(encoding="utf-8"))
    db_name = (tables_doc.get("meta") or {}).get("database", "adadm")
    con = duckdb.connect(str(ROOT / args.db), read_only=True)
    shape = db_shape(con, db_name)
    con.close()

    errors, notes = [], []
    tbls = {t["name"]: t for t in tables_doc["tables"]}
    metrics = metrics_doc["metrics"]

    # ---- 1. 表集合 ----
    missing = set(shape) - set(tbls)
    extra = set(tbls) - set(shape)
    if missing:
        errors.append(f"YAML 缺表（{db_name} 里有、语义层无）：{sorted(missing)}")
    if extra:
        errors.append(f"YAML 多表（语义层有、物理库无）：{sorted(extra)}")

    # ---- 2/3. 字段集合、顺序、类型 ----
    n_cols = 0
    for name in sorted(set(shape) & set(tbls)):
        t = tbls[name]
        ycols = t.get("columns") or []
        dcols = shape[name]
        ynames = [c["n"] for c in ycols]
        dnames = [c["name"] for c in dcols]
        if ynames != dnames:
            errors.append(f"{name} 字段不一致\n    YAML: {ynames}\n    DB  : {dnames}")
            continue
        for yc, dc in zip(ycols, dcols):
            n_cols += 1
            if yc.get("exposure") and yc["exposure"] not in LEVELS:
                errors.append(f"{name}.{yc['n']} exposure 非法：{yc['exposure']}")
            if norm_type(str(yc.get("type", ""))) != dc["type"]:
                errors.append(
                    f"{name}.{yc['n']} 类型不一致：YAML={yc.get('type')} DB={dc['type']}")

    # ---- 4b. 粒度声明 + 别名唯一性 ----
    # grains 不是「最细粒度」而是「能按哪些维度分组」的集合：game 与 principle 不在同一根轴上。
    # 声明必须与来源表的 *_id 列逐个对上——写多了是撒谎（会生成跑不通的 SQL），
    # 写少了是漏能力（会拒答本可答的问题），两种都算失败。
    dim_keys = {
        str(t["grain"])[:-3] for t in tables_doc["tables"]
        if t.get("layer") == "dim" and str(t.get("grain", "")).endswith("_id")
    }
    GRAIN_ORDER = ["ad", "group", "ad_pos", "game", "principle", "policy", "industry"]

    def _ordered(xs):
        return sorted(set(xs), key=lambda x: GRAIN_ORDER.index(x) if x in GRAIN_ORDER else 99)

    n_grains = 0
    for m in metrics:
        tname = m["table"]
        if tname not in tbls or not tbls[tname].get("expose", True):
            continue  # 表级问题已在上面报过，不重复刷屏
        expect = _ordered(
            c["n"][:-3] for c in tbls[tname]["columns"]
            if c["n"].endswith("_id") and c["n"][:-3] in dim_keys
        )
        got = [str(g) for g in (m.get("grains") or [])]
        if not got:
            errors.append(f"指标 {m['name']} 缺 grains（按 {tname} 的列应为 {expect}）")
        elif set(got) != set(expect):
            errors.append(
                f"指标 {m['name']} 的 grains 与 {tname} 的列不符："
                f"声明={got} 实际={expect}（多写则写不出，少写则本可答却被拒）")
        else:
            n_grains += 1

    # ---- 4c. 默认过滤：第二时间轴必须有人负责 ----
    # 一张表若同时按 dt 与另一个窗口列（如 attrib_window）切分，问「最近7天」时
    # 两个轴都能被指，语义层不声明就只能让模型猜。s06 就是这么错的：
    # 不钉 attrib_window，sum 把 1d/24h/3d/7d/30d/90d/180d 七行全加起来，得 6.9 倍。
    # 所以规则是：**凡来源表有第二时间轴，指标必须表态**——给默认值，或显式 `none`（待业务确认）。
    second_axis = {
        t["name"]: [c["n"] for c in t["columns"] if str(c["n"]).endswith("_window")]
        for t in tables_doc["tables"]
    }
    n_defaults = 0
    for m in metrics:
        tname = m["table"]
        axes = second_axis.get(tname) or []
        df = m.get("default_filters", None)
        declared = "default_filters" in m
        if axes and not declared:
            errors.append(
                f"指标 {m['name']} 的来源表 {tname} 有第二时间轴 {axes}，"
                f"必须声明 default_filters（给默认值，或显式写 none 表示待业务确认）")
            continue
        if df is None or (isinstance(df, str) and df == "none"):
            if axes:
                n_defaults += 1  # 显式 none：已表态，不算漏
            continue
        if not isinstance(df, dict) or not df:
            errors.append(f"指标 {m['name']} 的 default_filters 必须是非空映射 {{列: 值}} 或 none")
            continue
        cols = {c["n"] for c in tbls.get(tname, {}).get("columns", [])}
        for k, v in df.items():
            # grains 用的是维度键（game / principle），列名是 game_id —— 比对前先去掉 _id
            dim_key = k[:-3] if str(k).endswith("_id") else k
            if k == "dt":
                errors.append(f"指标 {m['name']} 的 default_filters 不能含 dt（分区由时间窗代码算）")
            elif k not in cols:
                errors.append(f"指标 {m['name']} 的 default_filters 列 {k} 不在表 {tname}")
            elif dim_key in (m.get("grains") or []):
                errors.append(f"指标 {m['name']} 的 default_filters 钉了分组维度 {k}，应改用 grains")
            elif str(v).strip() == "":
                errors.append(f"指标 {m['name']} 的 default_filters.{k} 值为空")
        n_defaults += 1

    own: dict[str, list[str]] = {}
    for m in metrics:
        for label in [m.get("cn", "")] + [str(a) for a in (m.get("aliases") or [])]:
            if label:
                own.setdefault(label, []).append(m["name"])
    for label, owners in own.items():
        uniq = sorted(set(owners))
        if len(uniq) > 1:
            errors.append(f"一词多指标「{label}」→ {uniq}：别名必须一义一名，否则检索必然同时召回")
    n_terms = len(own)

    # ---- 5/6. 指标 ----
    ident = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
    m_ok = m_cross = m_formal = m_restricted = 0
    for m in metrics:
        tname = m["table"]
        if tname not in tbls:
            errors.append(f"指标 {m['name']} 引用了不存在的表 {tname}")
            continue
        if not tbls[tname].get("expose", True):
            errors.append(f"指标 {m['name']} 引用了未暴露的表 {tname}")
        m_restricted += 1 if m.get("restricted") else 0
        if m.get("formal") is False:
            m_formal += 1
            continue
        if m.get("cross_table"):
            m_cross += 1
            continue

        cols = {c["n"] for c in tbls[tname]["columns"]}
        windows = [str(w) for w in (m.get("windows") or [])]
        unresolved = []
        expr = re.sub(r"'[^']*'", " ", str(m.get("expr", "")))  # 去掉字符串字面量（如 'IAA'）
        for tok in ident.findall(expr):
            if tok.lower() in SQL_WORDS:
                continue
            if tok in cols:
                continue
            if tok.endswith("_w"):
                base = tok[:-2]
                if not windows:
                    errors.append(f"指标 {m['name']} 用了 {tok} 但未声明 windows")
                    continue
                if not all(f"{base}_{w}" in cols for w in windows):
                    unresolved.append(tok)
                continue
            unresolved.append(tok)
        if unresolved:
            errors.append(f"指标 {m['name']} 字段在 {tname} 不存在：{sorted(set(unresolved))}")
        else:
            m_ok += 1

    # ---- 白名单产出 ----
    whitelist, denylist, exposed_tables = {}, {}, []
    for name, t in tbls.items():
        q, r, p = [], [], []
        for c in t["columns"]:
            lv = c.get("exposure", "query")
            (q if lv == "query" else r if lv == "restricted" else p).append(c["n"])
        whitelist[name] = q
        if r:
            denylist.setdefault("restricted", {})[name] = r
        if p:
            denylist.setdefault("pii", {})[name] = p
        if t.get("expose", True):
            exposed_tables.append(name)

    BUILD.mkdir(exist_ok=True)
    (BUILD / "whitelist.json").write_text(json.dumps({
        "meta": {"database": db_name, "partition": "dt", "dt_format": "yyyyMMdd",
                 "data_source": "synthetic"},
        "tables": whitelist,
        "allowed_tables": exposed_tables,
    }, ensure_ascii=False, indent=2), encoding="utf-8")

    (BUILD / "denylist.json").write_text(json.dumps({
        "policy": {
            "restricted": "可查但默认拒答，需显式授权",
            "pii": "永不进 SQL / 永不进 prompt",
            "rule": "金额类可查到 principle_id 粒度，但 principle_name 属 restricted（能算数、不点名）",
        },
        "restricted": denylist.get("restricted", {}),
        "pii": denylist.get("pii", {}),
    }, ensure_ascii=False, indent=2), encoding="utf-8")

    (BUILD / "schema.json").write_text(json.dumps({
        "meta": tables_doc["meta"],
        "tables": [
            {k: v for k, v in t.items() if k != "columns"} | {"columns": t["columns"]}
            for t in tables_doc["tables"] if t.get("expose", True)
        ],
        "metrics": metrics,
        "excluded_tables": [t["name"] for t in tables_doc["tables"] if not t.get("expose", True)],
    }, ensure_ascii=False, indent=2), encoding="utf-8")

    # ---- 报告 ----
    n_restricted = sum(len(v) for v in denylist.get("restricted", {}).values())
    n_pii = sum(len(v) for v in denylist.get("pii", {}).values())
    print("=== 语义层校验 ===")
    print(f"表      : {len(tbls)} / 物理库 {len(shape)}   暴露 {len(exposed_tables)} 张")
    print(f"字段    : {n_cols} 个，逐表名称+顺序+类型已比对")
    print(f"白名单  : {sum(len(v) for v in whitelist.values())} 个可查字段")
    print(f"受限    : {n_restricted} 个 restricted，{n_pii} 个 pii")
    print(f"指标    : {len(metrics)} 个（可校验 {m_ok}，跨表 {m_cross}，待形式化 {m_formal}，"
          f"商业敏感 {m_restricted}）")
    print(f"粒度    : {n_grains}/{len(metrics)} 个指标的 grains 与表列一致")
    print(f"默认过滤: {n_defaults} 个指标的第二时间轴已表态（默认值或显式 none）")
    print(f"词表    : {n_terms} 个中文名/别名词条，一义一名")

    if notes:
        print("\n提示：")
        for n in notes:
            print("  -", n)

    if errors:
        print(f"\n❌ 校验失败 {len(errors)} 项：")
        for e in errors:
            print("  -", e)
        return 1

    print("\n✅ 全部一致，已产出 build/schema.json / whitelist.json / denylist.json")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
