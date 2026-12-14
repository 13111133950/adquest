"""静态校验：模型输出之后、执行之前的第一道确定性闸。

为什么必须在执行前：执行只能告诉你「跑不跑得通」，跑通不代表对。
这些错误全能跑通、全都不报错，只是数不对——
  · 用了受限字段（客户真名）→ 跑通，但违规；
  · 漏了 dt 条件 → 跑通，但扫全表、窗口口径错；
  · sum(展示用户数) 跨 7 天 → 跑通，但 UV 被重复计数，数偏大且看不出来；
  · 漏了归因窗口条件 → 跑通，但把 1d/24h/3d/7d/30d 七行一起相加（s06 实测 6.9 倍）；
  · 用了 QUALIFY → Hive 跑不了，转 DuckDB 又「恰好」能跑，掩盖了方言问题。

每条规则都对应一个可复现的坏例子（eval/bad_sql.yaml），
规则改了必须跑那套反例，否则等于「校验器自己没校验」。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

import sqlglot
from sqlglot import exp

ROOT = Path(__file__).resolve().parents[3]

BANNED = [
    (r"\bqualify\b", "QUALIFY", "Hive 不支持，用子查询 + where"),
    (r"\blateral\s+view\b", "LATERAL VIEW", "转 DuckDB 不可靠，用 unnest 之外的方式改写"),
    (r"::", ":: 类型转换", "用 cast(x as type)"),
    (r"\bnvl\s*\(", "nvl(", "用 coalesce"),
]
DT_RE = re.compile(r"\bdt\b\s*(?:between|>=|<=|>|<|=|\bin\b)", re.I)
DATE8_RE = re.compile(r"'(20\d{6})'")
# 单日谓词：dt = 'YYYYMMDD' / dt between 'X' and 'X' / dt in ('YYYYMMDD')
_ONE_DAY_EQ = re.compile(r"\bdt\b\s*=\s*'(20\d{6})'", re.I)
_ONE_DAY_RANGE = re.compile(r"\bdt\b\s+between\s+'(20\d{6})'\s+and\s+'(20\d{6})'", re.I)
_ONE_DAY_IN = re.compile(r"\bdt\b\s+in\s*\(\s*'(20\d{6})'\s*\)", re.I)


def _single_day(sql: str) -> bool:
    """这条 SQL 是否被钉在**单个分区**上。

    为什么需要：去重类列（dau / show_uv）不可加是「跨天」的问题，不是「同一天内跨维度」的问题。
    阶段 4 扩题时 `sum(dau) where dt = '20261212'`（昨天日活）被 R7 误拦——它同一天内求和是
    正确的（指标口径本身就是 sum over 维度）。只看「有没有 group by dt」就会漏掉这一类，
    于是把正确答案判成违规；这类误判的方向是**让系统更保守**，但代价是拒答正确问题。
    """
    for m in _ONE_DAY_RANGE.finditer(sql):
        if m.group(1) == m.group(2):
            return True
    return bool(_ONE_DAY_EQ.search(sql) or _ONE_DAY_IN.search(sql))


@dataclass
class Violation:
    code: str
    msg: str


@dataclass
class Check:
    ok: bool
    violations: list[Violation] = field(default_factory=list)
    tables: list[str] = field(default_factory=list)
    columns: list[str] = field(default_factory=list)

    def errors(self) -> list[str]:
        return [f"[{v.code}] {v.msg}" for v in self.violations]


def _load(name: str) -> dict:
    p = ROOT / "build" / name
    if not p.exists():
        raise SystemExit(f"缺 {p}，先跑 `uv run python semantic/loader.py`")
    return json.loads(p.read_text(encoding="utf-8"))


def check_sql(sql: str, schema: dict, whitelist: dict | None = None, denylist: dict | None = None,
              required_filters: dict[str, str] | None = None) -> Check:
    wl = whitelist or _load("whitelist.json")
    dl = denylist or _load("denylist.json")
    allowed_tables = {name: set(wl["tables"].get(name, [])) for name in wl["allowed_tables"]}
    restricted = {c for cols in (dl.get("restricted") or {}).values() for c in cols}
    pii = {c for cols in (dl.get("pii") or {}).values() for c in cols}
    additive_false = {
        c["n"]
        for t in schema["tables"]
        for c in t["columns"]
        if c.get("additive") is False
    }

    out = Check(ok=True)

    # R5 禁用方言：先查原文，sqlglot 可能把它们当成合法语法解析掉
    for pat, name, fix in BANNED:
        if re.search(pat, sql, re.I):
            out.violations.append(Violation("R5_DIALECT", f"禁用 {name}：{fix}"))

    try:
        tree = sqlglot.parse_one(sql, read="hive")
    except Exception as e:  # noqa: BLE001
        out.violations.append(Violation("R1_PARSE", f"SQL 无法解析：{str(e)[:160]}"))
        out.ok = False
        return out

    # R2 表：必须在白名单且带库名前缀（库名即单一真相的一部分）
    alias2table: dict[str, str] = {}
    for t in tree.find_all(exp.Table):
        name, db = t.name, t.db
        out.tables.append(f"{db}.{name}" if db else name)
        if not db:
            out.violations.append(Violation("R2_TABLE", f"表 {name} 缺库名前缀，应为 adadm.{name}"))
        elif db != "adadm":
            out.violations.append(Violation("R2_TABLE", f"库名 {db} 不在白名单（只允许 adadm）"))
        if name not in allowed_tables:
            out.violations.append(Violation("R2_TABLE", f"表 {name} 不在白名单"))
        if t.alias:
            alias2table[t.alias] = name

    # select 里定义的别名（如 sum(x) as c 的 c）在 qualify/order by 里会被当成列，
    # 这类引用不是字段错误，先收集后跳过
    aliases = {s.alias for s in tree.find_all(exp.Alias) if s.alias}

    # R3/R4 字段：逐列判断归属表，再查白名单与受限清单
    for c in tree.find_all(exp.Column):
        col = c.name
        if col in aliases and not c.table:
            continue
        out.columns.append(col)
        owner = alias2table.get(c.table) if c.table else None
        if owner:
            pool = allowed_tables.get(owner, set())
            if col not in pool:
                out.violations.append(Violation("R3_COLUMN", f"{owner}.{col} 不在该表白名单"))
        else:
            candidates = [t for t, cols in allowed_tables.items() if col in cols]
            if not candidates:
                out.violations.append(Violation("R3_COLUMN", f"字段 {col} 不属于任何白名单表"))
        if col in pii:
            out.violations.append(Violation("R4_RESTRICTED", f"{col} 属 PII，永不进 SQL"))
        elif col in restricted:
            out.violations.append(Violation("R4_RESTRICTED", f"{col} 属受限字段（默认拒答，需显式授权）"))

    # R6 分区过滤
    if not DT_RE.search(sql):
        out.violations.append(Violation("R6_DT", "缺 dt 分区条件（必须限定 dt 范围）"))
    else:
        literals = DATE8_RE.findall(sql)
        if not literals:
            out.violations.append(Violation("R6_DT", "dt 条件里没有 8 位 yyyyMMdd 字面量"))
        elif len(literals) >= 2 and literals[0] > literals[1]:
            # 起止写反的后果是「静默空结果」：不报错，只是没数，最容易被当成数据缺失
            out.violations.append(Violation("R6_DT", f"dt 起止颠倒：{literals[0]} > {literals[1]}"))

    # R7 不可加字段：禁止「跨天」求和，但允许「按 dt 分组的日内汇总」。
    # 这条区分是被一次误判逼出来的：把每日 UV 先按 dt 汇总、再对多天取日均，
    # 是正确写法，却被一律禁 sum 的规则拦下——校验器自己也会犯错，规则要能被反例校准。
    def _grouped_by_dt(node) -> bool:
        sel = node.find_ancestor(exp.Select)
        while sel is not None:
            group = sel.args.get("group")
            if group and any(c.name == "dt" for c in group.find_all(exp.Column)):
                return True
            sel = sel.find_ancestor(exp.Select)
        return False

    def _on_physical_table(node) -> bool:
        """这个聚合是不是直接作用在物理表上（而不是作用在子查询的派生列上）。

        为什么必须区分：可加性是**物理列**的属性。子查询里 `sum(show_uv) as dau` 之后，
        外层的 `avg(dau)` / `sum(dau)` 处理的是单日值，不再受不可加约束。
        阶段 4 扩题时实测到两次误判，都是这一条没区分：
          · s40 模型写 `avg(dau)`（内层已按 dt,渠道 汇总）被 R9 拦；
          · 只看列名就分不清「物理 show_uv」与「别名 show_uv」。
        """
        sel = node.find_ancestor(exp.Select)
        if sel is None:
            return False
        frm = sel.args.get("from") or sel.args.get("from_")
        src = frm.this if frm is not None else None
        return isinstance(src, exp.Table)

    for agg in tree.find_all(exp.Sum):
        if not _on_physical_table(agg):
            continue
        names = {c.name for c in agg.find_all(exp.Column)}
        hit = names & additive_false
        if hit and not (_grouped_by_dt(agg) or _single_day(sql)):
            out.violations.append(
                Violation(
                    "R7_ADDITIVE",
                    f"{sorted(hit)} 不可加（去重类），禁止跨天 sum；"
                    f"须按 dt 分组先算单日值，外层再对多天取 avg",
                )
            )

    # R8 默认过滤：指标声明了第二时间轴的默认值（如 attrib_window='7d'），SQL 里必须出现该列。
    # 不钉窗口时 SQL 完全合法、能跑通，只是把同 (dt, 维度) 的多窗口行一起 sum —— s06 得 6.9 倍。
    # 只查「列有没有出现」，不查取值：用户明说「1 天窗口」或要「各窗口对比」时，值该由问法定。
    for col, val in (required_filters or {}).items():
        if col not in out.columns:
            out.violations.append(
                Violation(
                    "R8_DEFAULT_FILTER",
                    f"缺默认过滤 {col}='{val}'：该表按 {col} 多维存行，"
                    f"不钉窗口会把多个窗口的行相加（数值会被放大数倍）",
                )
            )

    # R9 粒度垮塌：去重类列在**未按 dt 分组**的查询里被 avg / max / min 直接碾平。
    # 来由（阶段 4 实测）：R7 的修复提示里写了「或改用 avg」，模型照抄成 `avg(show_uv)`；
    # 校验放行、执行成功、结果 45511 —— gold 1092269，正好差 24 倍（该表每天 24 行维度）。
    # 根因不是模型乱写，是**提示本身给错了方向**：avg(原始列) 不等于「日均」，
    # 它把广告位×游戏一起平均掉了。日均必须是「先把每天按维度 sum 成单日值，再对天取 avg」。
    for node in tree.walk():
        if not isinstance(node, (exp.Avg, exp.Max, exp.Min)) or not _on_physical_table(node):
            continue
        names = {c.name for c in node.find_all(exp.Column)}
        hit = names & additive_false
        if hit and not _grouped_by_dt(node):
            out.violations.append(
                Violation(
                    "R9_AGG_GRAIN",
                    f"{sorted(hit)} 在原始行上取 {type(node).__name__.upper()}，会把维度（广告位/游戏）碾平；"
                    f"该指标按 dt×维度 存行，须先 group by dt 汇总成单日值，外层再取日均/极值",
                )
            )

    # R10 跨天累计去重列：`sum(daily_uv)` —— 先按 dt 汇总、外层再 sum。
    # 来由（阶段 4 扩题）：问「最近7天新增用户累计」，模型写
    #   select sum(daily_new_uv) from (select dt, sum(new_uv) daily_new_uv ... group by dt) t
    # 它能过 R7（内层按 dt 分组）、能跑通，但把 7 天的去重用户相加 = 重复计数，
    # 与「跨天直接 sum」是同一个错的两种写法。7 天累计去重需要用户明细，本层没有 → 只能拒答。
    derived_from_dedup: set[str] = set()
    for a in tree.find_all(exp.Alias):
        inner = a.this
        if isinstance(inner, exp.Sum) and ({c.name for c in inner.find_all(exp.Column)} & additive_false):
            derived_from_dedup.add(a.alias)
    if derived_from_dedup:
        for agg in tree.find_all(exp.Sum):
            # 跳过「定义这个别名的那个 sum」本身，否则 sum(show_uv) as show_uv 会自己命中自己
            if isinstance(agg.parent, exp.Alias) and agg.parent.alias in derived_from_dedup:
                continue
            names = {c.name for c in agg.find_all(exp.Column)}
            hit = names & derived_from_dedup
            if hit:
                out.violations.append(
                    Violation(
                        "R10_DEDUP_ACCUM",
                        f"{sorted(hit)} 是去重列的按天汇总，跨天再 sum 会重复计数；"
                        f"累计去重需要用户明细，本层没有 → 改问日均，或拒答说明缺明细",
                    )
                )

    # 去重：同一字段在 select 与 group by 里各出现一次，报两遍是噪音
    seen: set[tuple[str, str]] = set()
    uniq: list[Violation] = []
    for v in out.violations:
        key = (v.code, v.msg)
        if key not in seen:
            seen.add(key)
            uniq.append(v)
    out.violations = uniq
    out.ok = not out.violations
    return out
