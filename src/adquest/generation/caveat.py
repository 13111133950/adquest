"""答得出来、但数只是「上限」的那类指标：把限制写在答案里，而不是留在代码注释里。

来由（2026-12-14 业务方拍板 r44/r48）：`revisit_uv` / `pay_uv` / `active_uv` 这批列是
**按 game × 渠道 / 来源** 存的 UV。单日 `sum` 会把同一个用户在不同渠道各算一次，
所以得到的是「上限」而不是精确 UV。精确去重需要用户级明细，本层没有。

业务方选的是「数照给、话说清」，不是拒答，也不是装作没这回事：
  · 拒答会让大部分问题都答不了，而其中很多用上限看趋势是够的；
  · 不说话，业务方会把这个数写进周报，等哪天和 BI 对不上再来查——
    那时候没人记得它天生偏大。

判据全部来自语义层：列上的 `additive: false` + 表的 `grain`。
**不维护关键词表**，也不在 prompt 里求模型「记得说明」——
模型说明不说明是随机的，而这句话该不该出现是确定的。

一条容易写错的判据（第一版写错过）：`group by game_id` **不能**让 UV 变精确。
按渠道存的 UV，按游戏汇总仍然把同一用户在两个渠道各算一次；
只有 `where` 把粒度三列全钉成一个值（那就是一行）时，这个 sum 才是精确人数。
所以「钉住」只认等值过滤，不认 group by。
"""

from __future__ import annotations

import sqlglot
from sqlglot import exp


def _tables(schema: dict) -> dict[str, dict]:
    return {str(t["name"]).split(".")[-1]: t for t in (schema.get("tables") or [])}


def _cols(table: dict) -> dict[str, dict]:
    return {str(c["n"]): c for c in (table.get("columns") or [])}


def _grain(table: dict) -> list[str]:
    """`game_id × revisit_src × dt` → ['game_id','revisit_src','dt']。"""
    return [p.strip() for p in str(table.get("grain") or "").split("×") if p.strip()]


def _pinned(scope: exp.Expression, name: str) -> bool:
    """这一列在**本层**的 where 里被 `col = 常量` 钉住了吗。

    只看最外层 where，且不往下钻子查询：钉住是「这一层的输入被限制成一个值」，
    子查询里的过滤管不到外层聚合。
    """
    where = scope.args.get("where")
    if where is None:
        return False
    for eq in where.find_all(exp.EQ):
        for col, lit in ((eq.left, eq.right), (eq.right, eq.left)):
            if isinstance(col, exp.Column) and col.name == name and isinstance(lit, exp.Literal):
                return True
    return False


def _scope_tables(tree, tabs: dict[str, dict]) -> dict[str, dict]:
    """这条 SQL 真正用到的表（别名和本名都能查到）。

    不能拿「语义层里哪张表有这一列」来认主人：`revisit_uv` 在 4 张表里都有，
    第一版就这么认的，结果把 `mid_revisit_1d` 的粒度说成 `mid_game_1d` 的——
    提示里的粒度写错，比不提示更糟（业务方照着错的粒度去算）。
    """
    out: dict[str, dict] = {}
    for t in tree.find_all(exp.Table):
        real = str(t.name).split(".")[-1]
        if real in tabs:
            out.setdefault(str(t.alias) or real, tabs[real])
            out.setdefault(real, tabs[real])
    return out


def approx_notes(sql: str, schema: dict) -> list[str]:
    """SQL 里有没有「把不可加列加总」→ 返回要写进答案卡的提示（最多 2 条）。

    解析失败返回空：提示层不该把一条本来能答的问题变成异常。
    """
    if not sql or not schema.get("tables"):
        return []
    try:
        tree = sqlglot.parse_one(sql, dialect="hive")
    except Exception:  # noqa: BLE001  校验层已保证能解析，这里只是兜底
        return []

    tabs = _tables(schema)
    scope = _scope_tables(tree, tabs)
    seen: list[tuple[str, str]] = []
    for agg in tree.find_all(exp.AggFunc):
        if isinstance(agg, exp.Count):
            continue  # count(*) / count(distinct) 不受「不可加」影响
        for col in agg.find_all(exp.Column):
            name = col.name
            owner = scope.get(str(col.table)) if col.table else None
            if owner is None:
                # 没写表前缀：在**本查询用到的表**里找带这一列、且标了不可加的
                cands = list({id(t): t for t in scope.values()}.values())
                owner = next(
                    (t for t in cands
                     if name in _cols(t) and _cols(t)[name].get("additive") is False),
                    None,
                )
            if owner is None or name not in _cols(owner):
                continue
            c = _cols(owner)[name]
            if c.get("additive") is not False:
                continue
            layer = agg.find_ancestor(exp.Select) or tree
            grain = _grain(owner)
            if grain and all(_pinned(layer, g) for g in grain):
                continue  # 粒度全钉住 = 只有一行，这个 sum 就是精确人数
            # 同一张表最多提示一次：这条提示说的是「这张表的粒度决定了 UV 只能算上限」，
            # 一行里同时 sum 两个 UV 列时，说两遍是噪音不是信息。
            key = str(owner["name"]).split(".")[-1]
            if key in {k for k, _ in seen}:
                continue
            seen.append((key, name))

    out = []
    for tname, name in seen[:2]:
        t = tabs[tname]
        c = _cols(t)[name]
        out.append(
            f"「{c.get('cn') or name}」是去重类字段（{tname} 粒度为 {t.get('grain')}），"
            f"按维度加总得到的是上限：同一用户跨渠道/来源会被重复计，精确去重需要用户级明细"
        )
    return out
