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

from .select import wants_breakdown, wants_single

# R15 的两个词表：累计意图 vs 均值意图。
# 「平均每天」「日均」「人均」出现时 avg 就是正确答案，必须豁免——
# 拦对的比放错的更贵（业务方被拦两次就关掉守卫）。
_ACCUM_RE = re.compile(r"累计|累积|总和|总共|一共|加起来|合计|合共|总数")
_MEAN_RE = re.compile(r"平均|日均|均值|人均|每天平均")
# R16 的「问法有没有给时间」词表。只要沾到任何一个，就不判——宁可漏判也不误伤：
# 「昨天 / 最近 / 最新 / 12月12号 / 每天」这些都已经把窗口说死了。
_TIME_HINT_RE = re.compile(
    r"昨天|今天|当天|今日|前天|明天|上周|本周|这周|上个?月|本月|最近|近[\s\d一二两三四五六七八九十]"
    r"|最新|当前|现在|目前|每天|每日|日均|按天|逐[日天周月]|趋势|20\d{6}|\d{1,2}\s*月|\d+\s*[天日]")
# 指标窗口后缀（`7日LTV`）：判 R16 前先掩掉——它是口径不是时间。
_METRIC_WINDOW_RE = re.compile(r"\d+\s*[天日]\s*(?:LTV|ltv|Ltv|留存|回收|窗口|归因)")

ROOT = Path(__file__).resolve().parents[3]

BANNED = [
    (r"\bqualify\b", "QUALIFY", "Hive 不支持，用子查询 + where"),
    (r"\blateral\s+view\b", "LATERAL VIEW", "转 DuckDB 不可靠，用 unnest 之外的方式改写"),
    (r"::", ":: 类型转换", "用 cast(x as type)"),
    (r"\bnvl\s*\(", "nvl(", "用 coalesce"),
]
DT_RE = re.compile(r"\bdt\b\s*(?:between|>=|<=|>|<|=|\bin\b)", re.I)
DATE8_RE = re.compile(r"'(20\d{6})'")
# R18（2026-12-15 加）：**跟着 dt 的那个字面量**必须正好 8 位。
# R6 原来只在整条 SQL 里找「有没有 8 位字面量」，于是
# `dt between '202606' and '20261212'` 也能过——少两位，字符串比较把起点放大到 6 月，
# 7 天的数变成半年的数，不报错。合成题库 s04 实测撞上（2026-12-15，冒烟 40/41）。
DT_LITERAL_RE = re.compile(
    r"\bdt\b\s*(?:between\s*'([^']*)'\s*and\s*'([^']*)'"
    r"|(?:=|>=|<=|<>|!=|>|<)\s*'([^']*)'"
    r"|in\s*\(([^)]*)\))",
    re.I,
)
_EIGHT = re.compile(r"^20\d{6}$")
# 单日谓词：dt = 'YYYYMMDD' / dt between 'X' and 'X' / dt in ('YYYYMMDD')
_ONE_DAY_EQ = re.compile(r"\bdt\b\s*=\s*'(20\d{6})'", re.I)
_ONE_DAY_RANGE = re.compile(r"\bdt\b\s+between\s+'(20\d{6})'\s+and\s+'(20\d{6})'", re.I)
_ONE_DAY_IN = re.compile(r"\bdt\b\s+in\s*\(\s*'(20\d{6})'\s*\)", re.I)
# 动态单日：dt = (select max(dt) ...) —— 取最新一天的常见写法，等价于钉住一个分区
_ONE_DAY_SUBQ = re.compile(r"\bdt\b\s*(?:=|\bin\b)\s*\(\s*select\s+(?:max|min)\s*\(\s*dt\s*\)", re.I)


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
    return bool(_ONE_DAY_EQ.search(sql) or _ONE_DAY_IN.search(sql) or _ONE_DAY_SUBQ.search(sql))


@dataclass
class Violation:
    code: str
    msg: str
    # 结构化补充：给「拒答话术」用（`generation/refuse.py`）。
    # 只从字符串里抠关键词是不行的——msg 是给人读的，随时会改；判据要挂在字段上。
    hint: str = ""
    pair: tuple[str, str] | None = None  # (左表, 右表)，R11/R12 才有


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


def _derived_shape(node):
    """派生表右端：返回 (基表名, {输出列: 基表列}, [输出列上的唯一键])；判不了返回 None。

    为什么必须管派生表：把扇出藏进子查询就能绕过守卫，而且有不止一种藏法。
    真实问法 r30 实测两个版本：
      v1 `join (select game_id, principle_id from dim_game_df …) g on m.principle_id = g.principle_id`
         —— 单表纯投影，一行没合并，粒度还是维表原样；
      v2 同一子查询外面套 `group by game_id, principle_id` —— 看起来「已经分组了」，
         但分组键没收敛到唯一键，一行还是一行，扇出照旧。
    所以判据不是「有没有 group by」，而是**这张派生表的唯一键是什么，ON 覆盖了没有**。
    三种来源：
      · group by   → 分组键就是输出唯一键（分组后每键一行）；
      · distinct   → 全部输出列构成唯一键；
      · 都没有     → 继承基表唯一键，但只在**键列被完整投影**时成立（少一列就证明不了唯一）。
    真正的收敛（`group by game_id, dt` 且 ON 覆盖两列）自然通过；`limit` 不改变唯一性，不拦。
    """
    if not isinstance(node, exp.Subquery):
        return None
    sel = node.this
    if not isinstance(sel, exp.Select) or sel.args.get("joins"):
        return None
    frm = sel.args.get("from") or sel.args.get("from_")
    src = frm.this if frm is not None else None
    if not isinstance(src, exp.Table):
        return None
    owner = src.alias or src.name
    mapping: dict[str, str] = {}
    for e in sel.expressions:
        inner, name = (e.this, e.alias) if isinstance(e, exp.Alias) else (e, None)
        if not isinstance(inner, exp.Column) or inner.table not in ("", owner):
            return None
        if isinstance(inner.this, exp.Star):
            return None
        mapping[name or inner.name] = inner.name
    if not mapping:
        return None
    base2out: dict[str, set[str]] = {}
    for out, base in mapping.items():
        base2out.setdefault(base, set()).add(out)

    keys: list[set[str]] = []
    group = sel.args.get("group")
    if group:
        gout: set[str] = set()
        for g in group.expressions:
            if not isinstance(g, exp.Column) or g.table not in ("", owner):
                return None
            outs = base2out.get(g.name)
            if not outs:  # 分组列没在 select 里：输出里没有它，判不了
                return None
            gout |= outs
        keys.append(gout)
    elif sel.args.get("distinct"):
        keys.append(set(mapping))
    return (src.name, mapping, keys)


def _top_group_cols(tree) -> set[str]:
    """顶层 select 的 group by 列（去 dt）。子查询里的分组不判——那是口径手法。"""
    sel = tree if isinstance(tree, exp.Select) else tree.find(exp.Select)
    if not isinstance(sel, exp.Select):
        return set()
    g = sel.args.get("group")
    if not g:
        return set()
    return {c.name for c in g.find_all(exp.Column) if c.name and c.name != "dt"}


def _is_top1(tree) -> bool:
    """顶层是不是 `limit 1`（单值最值的正确写法：分组后收敛到第一名）。"""
    sel = tree if isinstance(tree, exp.Select) else tree.find(exp.Select)
    if not isinstance(sel, exp.Select):
        return False
    lim = sel.args.get("limit")
    if not lim or lim.expression is None:
        return False
    try:
        return int(lim.expression.to_py()) == 1
    except (TypeError, ValueError):
        return False


def check_sql(sql: str, schema: dict, whitelist: dict | None = None, denylist: dict | None = None,
              required_filters: dict[str, str] | None = None, question: str = "",
              window: tuple[str, str] | None = None,
              compare: dict | None = None,
              allowed_restricted: set[str] | None = None,
              allowed_schemas: set[str] | None = None) -> Check:
    """`window=(start, end)` 传了才校 R19；`compare` 里的上期也允许出现在 dt 里。

    为什么不给默认值（比如「不传就不校」）就算完：**生产路径必须传**。
    `pipeline.ask` 算完窗口就传进来，于是「模型把 `20261206` 敲成 `20260606`」
    这种 8 位但越界的错，会在执行前被拦住并进修复轮——它原来会直接出数，差半年。

    两个仅 devagent 用的扩展参数（默认行为与原校验完全一致）：
      · `allowed_restricted`：冻结规格里显式授权（`restricted_columns`）的受限列；
      · `allowed_schemas`：额外允许的库名（如沙箱工作区 `dev`，用于校验建表 SQL）。
    """
    wl = whitelist or _load("whitelist.json")
    dl = denylist or _load("denylist.json")
    allowed_tables = {name: set(wl["tables"].get(name, [])) for name in wl["allowed_tables"]}
    restricted = {c for cols in (dl.get("restricted") or {}).values() for c in cols}
    pii = {c for cols in (dl.get("pii") or {}).values() for c in cols}
    authorized = set(allowed_restricted or ())
    schemas = {"adadm"} | set(allowed_schemas or ())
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
        elif db not in schemas:
            out.violations.append(Violation(
                "R2_TABLE", f"库名 {db} 不在白名单（只允许 {' / '.join(sorted(schemas))}）"))
        if name not in allowed_tables:
            out.violations.append(Violation("R2_TABLE", f"表 {name} 不在白名单"))
        # 没写别名时，Hive 里列的前缀就是表名，所以 name→name 也要登记（R11 反查左表要用）
        alias2table[t.alias or name] = name

    # select 里定义的别名（如 sum(x) as c 的 c）在 qualify/order by 里会被当成列，
    # 这类引用不是字段错误，先收集后跳过
    aliases = {s.alias for s in tree.find_all(exp.Alias) if s.alias}
    # 派生表（子查询 / CTE）的列来自它自己的 select 列表，不来自任何基表白名单。
    # 漏这一步就会把完全正确的 `t.total_cost / t.total_activate` 判成「字段不属于任何白名单表」，
    # 真实问法 r13（按创意看 CPA：先按 ad_id 汇总再相除）就被误拦成 invalid。
    derived = {s.alias for s in tree.find_all(exp.Subquery) if s.alias}
    derived |= {c.alias for c in tree.find_all(exp.CTE) if c.alias}

    # R3/R4 字段：逐列判断归属表，再查白名单与受限清单
    # 查询里能确定到的基表：用于「无前缀列到底该属于哪张表」。有派生表 / CTE 参与时
    # 一律置空（退回宽松判定）——那时无前缀列可能来自子查询的输出列，静态说不清。
    _has_derived = bool(list(tree.find_all(exp.Subquery)) or list(tree.find_all(exp.CTE)))
    scope_tables: set[str] = set()
    if not _has_derived:
        for t in tree.find_all(exp.Table):
            if t.name and t.name in allowed_tables:
                scope_tables.add(t.name)
    for c in tree.find_all(exp.Column):
        col = c.name
        # 别名引用（order by / group by 里的 c）跳过；但 `sum(pay_amt) as pay_amt` 里
        # 被聚合的那个真实列必须继续检查——旧写法按名字一律跳过，会漏掉自别名列的
        # R3/R4（2026-12-16 阶段 3 实测：未授权 pay_amt 因此逃过 R4）。
        if col in aliases and not c.table:
            same_name_alias = False
            anc = c.parent
            while anc is not None:
                if isinstance(anc, exp.Alias) and anc.alias == col:
                    same_name_alias = True
                    break
                anc = anc.parent
            if not same_name_alias:
                continue
        if c.table and c.table in derived:
            continue
        out.columns.append(col)
        if c.table and c.table not in alias2table and c.table not in derived:
            # 引用了查询里根本没出现的别名/表前缀：执行时才报 Binder Error，
            # 而修复轮只剩一次机会、且错误信息对模型毫无帮助（r30 实测 `g.game_id` 未定义）。
            # 静态就能判：别名集合来自本查询的 `from` / `join`。
            out.violations.append(Violation(
                "R3_COLUMN", f"列前缀 {c.table} 在查询里没有定义（from/join 里没有这个别名）"))
        owner = alias2table.get(c.table) if c.table else None
        if owner:
            pool = allowed_tables.get(owner, set())
            if col not in pool:
                out.violations.append(Violation("R3_COLUMN", f"{owner}.{col} 不在该表白名单"))
        else:
            # 无前缀列不能「在任何白名单表里存在就放行」——那是跨表张冠李戴的漏网。
            # 2026-12-14 管道测试实测：问「最近跑得咋样」生成
            # `sum(activate_cnt_1d) from adm_custom_disclose_ds`，而 activate_cnt_1d 只在
            # `adm_buy_attrib_summary_ds` 里有 → 校验放行、执行期才报 Binder Error，
            # 白烧掉一次修复机会（修复轮总共只有两次）。所以基表能确定时，只在这些表里找。
            if scope_tables:
                candidates = [t for t in scope_tables if col in allowed_tables.get(t, set())]
            else:
                candidates = [t for t, cols in allowed_tables.items() if col in cols]
            if not candidates:
                where = f"查询里的表（{'、'.join(sorted(scope_tables))}）" if scope_tables else "任何白名单表"
                out.violations.append(Violation("R3_COLUMN", f"字段 {col} 不属于{where}"))
        if col in pii:
            out.violations.append(Violation("R4_RESTRICTED", f"{col} 属 PII，永不进 SQL"))
        elif col in restricted and col not in authorized:
            out.violations.append(Violation("R4_RESTRICTED", f"{col} 属受限字段（默认拒答，需显式授权）"))

    # R6 分区过滤
    if not DT_RE.search(sql):
        out.violations.append(Violation("R6_DT", "缺 dt 分区条件（必须限定 dt 范围）"))
    else:
        literals = DATE8_RE.findall(sql)
        if not literals:
            out.violations.append(Violation("R6_DT", "dt 条件里没有 8 位 yyyyMMdd 字面量"))
        # 起止颠倒只看 `dt between X and Y` 的两个捕获组，**不取全文前两个日期**。
        # 对比类 SQL 用 `sum(case when dt='本期' … else '上期' …)`，全文前两个是本期/上期（天然逆序），
        # 而真正的 where 是 `dt between '上期' and '本期'`（正序）。取全文前两个会把合法的对比
        # 误判成颠倒（r49「昨天量掉了吗」点默认后实测撞上，2026-12-15）。
        # 单日 `dt =` 没有起止概念，不参与这项检查。
        for m in DT_LITERAL_RE.finditer(sql):
            lo, hi = m.group(1), m.group(2)
            if lo and hi and lo > hi:
                out.violations.append(Violation("R6_DT", f"dt 起止颠倒：{lo} > {hi}"))
        # 逐个数「跟着 dt 的字面量」：少一位/多一位都不报错，只是范围错
        dt_vals: list[str] = []
        for m in DT_LITERAL_RE.finditer(sql):
            span = m.group(0)
            vals = [v for v in (m.group(1), m.group(2)) if v and not v.startswith("$")]
            if m.group(3):
                vals = [m.group(3)]
            if m.group(4):
                if "select" in m.group(4).lower():
                    continue  # dt in (子查询)：字面量不在这里，别误伤
                vals = [v.strip().strip("'\"") for v in m.group(4).split(",")]
            dt_vals += [v for v in vals if v]
            bad = [v for v in vals if v and not _EIGHT.match(v)]
            if bad:
                out.violations.append(Violation(
                    "R6_DT", f"dt 字面量必须是 8 位 yyyyMMdd，这里有 {bad}（{span[:40]}）"))

        # R19：dt 必须落在数据窗口内（2026-12-15 加）。
        # 起因是合成题库 s04：模型把窗口起点 `20261206` 敲成 `20260606`——**8 位、格式合法**，
        # R6 管不到，DuckDB 也不报错，于是「最近 7 天」变成了半年，数大 20 倍。
        # 判据只需要「窗口是代码算的」这个既有事实：本期 + 对比期上期，之外一律拦。
        if window:
            lo, hi = str(window[0]), str(window[1])
            if compare:
                lo = min(lo, str(compare.get("prev_start") or lo))
                hi = max(hi, str(compare.get("prev_end") or hi))
            stray = [v for v in dt_vals if _EIGHT.match(v) and not (lo <= v <= hi)]
            if stray:
                out.violations.append(Violation(
                    "R19_DT_OUT_OF_WINDOW",
                    f"dt 越界：{stray} 不在数据窗口 {lo}..{hi} 内"
                    f"（窗口由代码算，不要自己改日期）"))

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
    #
    # 但这条过滤只对**有该列的表**成立：宽表 adm_custom_disclose_ds 把窗口装进列名
    # （ltv_iaa_24h），根本没有 attrib_window 列。若仍按指标声明的默认值要求它，
    # 就会把「用等价宽表列回答 24h 窗口」判成违规（真实问法 r18 实测被误拦）。
    used_cols: set[str] = set()
    for t in out.tables:
        used_cols |= allowed_tables.get(t.split(".")[-1], set())
    for col, val in (required_filters or {}).items():
        if col not in used_cols:
            continue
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
            # 与 R7 同一个豁免：同一分区内跨维度相加是对的（一个游戏一天一个 UV），
            # 只有「跨天」才是重复计数。r18 那条正确写法（子查询按 game_id 汇总后
            # 再按游戏求和）就被这条误拦过——规则判的是时间轴，不是「出现 sum」。
            if hit and not (_single_day(sql) or _grouped_by_dt(agg)):
                out.violations.append(
                    Violation(
                        "R10_DEDUP_ACCUM",
                        f"{sorted(hit)} 是去重列的按天汇总，跨天再 sum 会重复计数；"
                        f"累计去重需要用户明细，本层没有 → 改问日均，或拒答说明缺明细",
                    )
                )

    # R11/R12 连接：键必须是语义层声明过的，且右端必须唯一（N:1）。
    # 来由（阶段 4 真实问法，稳态 3/3 全错，且都不报错）：
    #   r29 `mid_buy_convert_1d c join dim_ad_pos_df p on c.group_id = p.game_id`
    #       → 键张冠李戴，执行成功、返回 0 行，看起来像「没数据」；
    #   r30 `mid_game_1d g join dim_game_df d on g.principle_id = d.principle_id`
    #       → 一个委托人 N 款游戏，消耗被复制到每款游戏，真库放大 1.2 倍。
    # 为什么不能只查「列名相等」：group_id = group_id 也可能扇出（明细连明细），
    # 所以判据必须是**右端 ON 列覆盖唯一键**，这才是「左边一行最多配到右边一行」的定义。
    # 派生表（子查询）不做基数判断：它是否唯一由 SQL 自己保证（不是靠基表声明）。
    joins_spec = schema.get("joins") or []
    ukeys = {t["name"]: [[str(x) for x in k] for k in (t.get("unique_keys") or [])]
             for t in schema["tables"]}

    def _flip(card: str) -> str:
        return {"N:1": "1:N", "1:N": "N:1"}.get(card, card)

    for j in tree.find_all(exp.Join):
        right = j.this
        colmap: dict[str, str] = {}
        rkeys: list[set[str]] | None = None
        if isinstance(right, exp.Table):
            r_table = right.name
        else:
            shape = _derived_shape(right)
            if shape is None:
                continue  # 多表子查询：右端粒度不可知，不猜
            r_table, colmap, rkeys = shape
        r_alias = right.alias or right.name
        on = j.args.get("on")
        if on is None:
            out.violations.append(Violation(
                "R11_JOIN_KEY",
                f"join {r_table} 缺 on 等值条件（笛卡尔积 / using 都会放大行数）"))
            continue
        pairs: list[tuple[str, str]] = []   # (左列, 右列)
        l_aliases: set[str] = set()         # 左端表别名（判「这条边是不是真连到了声明里的左表」）
        rcols: set[str] = set()
        for eq in on.find_all(exp.EQ):
            a, b = eq.this, eq.expression
            if not (isinstance(a, exp.Column) and isinstance(b, exp.Column)):
                continue
            ta, tb = a.table or "", b.table or ""
            if ta == r_alias and tb != r_alias:
                pairs.append((b.name, a.name))
                rcols.add(a.name)
                l_aliases.add(tb)
            elif tb == r_alias and ta != r_alias:
                pairs.append((a.name, b.name))
                rcols.add(b.name)
                l_aliases.add(ta)
        if not pairs:
            out.violations.append(Violation(
                "R11_JOIN_KEY",
                f"join {r_table} 的 ON 里没有「本表列 = {r_table} 列」的等值键，"
                f"无法判断基数（非等值 / 函数条件都不行）",
                pair=("", r_table)))
            continue

        # 派生表按「输出列 → 基表列」回映，基数判断才落在真实粒度上（不映射就只能看见投影名）
        base_rcols = {colmap.get(c, c) for c in rcols}
        # 左端表要从**别名**取。曾经写成 `alias2table[lt] for lt, _ in pairs`——pt 里存的是列名，
        # 于是 left_tables 恒为空、方向校验整段失效，r30 的报错变成「dim_game_df → dim_principle_df
        # 是一对多：（）」（拿错了边、理由为空）。方向判错时结论可能碰巧还对，但话术是垃圾。
        left_tables = {alias2table[a] for a in l_aliases if a in alias2table}
        matched = None
        partial = None  # 方向对、但声明过的键没写全（=扇出，不是「键不认识」）
        for spec in joins_spec:
            l, r = spec.get("left"), spec.get("right")
            need = [(str(p[0]), str(p[1])) for p in (spec.get("on_cols") or [])]
            if not need:
                continue
            # 正向：SQL 里 left 是左、YAML 的 right 是右
            if r == r_table and (not left_tables or l in left_tables):
                if set(need) <= set(pairs) and {p[1] for p in need} <= base_rcols:
                    matched = (spec, False)
                    break
                partial = partial or (spec, False, need)
            # 反向：SQL 把 YAML 的左表放到了右边（这时基数要翻过来）
            if l == r_table and (not left_tables or r in left_tables):
                rev = [(b, a) for a, b in need]
                if set(rev) <= set(pairs) and {p[0] for p in need} <= base_rcols:
                    matched = (spec, True)
                    break
                partial = partial or (spec, True, rev)
        if matched is None and partial is not None:
            # 键**写了一半**：多键表（归因率要四键齐全）少写一个，每个左行就命中多行右行。
            # 这跟「键写错」不是一类事——键是对的，只是不全；报 R11 会让人去改键，改错方向。
            spec, flipped, need = partial
            l, r = spec.get("left"), spec.get("right")
            have = set(pairs)
            missing = [f"{a}={b}" for a, b in need if (a, b) not in have]
            out.violations.append(Violation(
                "R12_JOIN_FANOUT",
                f"{l} ⋈ {r} 声明了 {len(need)} 个键，SQL 只写了 {len(need) - len(missing)} 个"
                f"（少 {missing}）→ 每个左行会命中多行右行、数值被放大；键要写全",
                hint=f"少写了连接键 {missing}",
                pair=(str(l), str(r))))
            continue
        if matched is None:
            partners = sorted({s.get("left") for s in joins_spec if s.get("right") == r_table}
                              | {s.get("right") for s in joins_spec if s.get("left") == r_table})
            out.violations.append(Violation(
                "R11_JOIN_KEY",
                f"{r_table} 的 ON 列 {sorted(rcols)} 不是语义层声明过的连接键；"
                f"该表只能按这些键连：{partners}。键写错时 SQL 照样跑通，只是返回 0 行或错数",
                hint=f"ON 列 {sorted(rcols)} 不在 {r_table} 的声明连接键里",
                pair=(next(iter(sorted(left_tables))) if left_tables else "", r_table)))
            continue

        spec, flipped = matched
        card = _flip(str(spec.get("card", "N:1"))) if flipped else str(spec.get("card", "N:1"))
        if card == "1:N":
            why = " ".join(str(spec.get("why") or "").split())
            out.violations.append(Violation(
                "R12_JOIN_FANOUT",
                f"{spec.get('left')} → {spec.get('right')} 是一对多：{why}"
                f"（改法：把多端先 group by 到唯一键做成子查询，再按唯一键连）",
                hint=why, pair=(str(spec.get("left")), str(spec.get("right")))))
            continue
        keys = (ukeys.get(r_table) or []) if rkeys is None else rkeys
        if not any(set(k) <= rcols for k in keys):
            if rkeys is not None and not keys:
                out.violations.append(Violation(
                    "R12_JOIN_FANOUT",
                    f"派生表（基表 {r_table}）证明不了行唯一：唯一键列没被完整投影出来。"
                    f"join 的右端必须是「一」端，请把唯一键列都带上并全部写进 ON",
                    hint="右端的唯一键列没被完整投影出来",
                    pair=(next(iter(sorted(left_tables))) if left_tables else "", r_table)))
            elif not keys:
                out.violations.append(Violation(
                    "R12_JOIN_FANOUT",
                    f"{r_table} 没有唯一键（同一键多行）→ join 必然按行数放大数值；"
                    f"只能把它当主表聚合，不要连它",
                    hint=f"{r_table} 没有唯一键（同一键多行）",
                    pair=(next(iter(sorted(left_tables))) if left_tables else "", r_table)))
            else:
                out.violations.append(Violation(
                    "R12_JOIN_FANOUT",
                    f"{r_table} 的 ON 列 {sorted(rcols)} 不覆盖它的唯一键 "
                    f"{['/'.join(k) for k in keys]} → 一个左行会命中多行右行，数值被放大；"
                    f"先按唯一键聚合右端再连",
                    hint=f"ON 列 {sorted(rcols)} 不覆盖 {r_table} 的唯一键",
                    pair=(next(iter(sorted(left_tables))) if left_tables else "", r_table)))

    # R13 滚动窗口列：`ad_cost_7d` 这类「截至 dt 的近 N 天累计」只能按天取，跨天聚合必重复计数。
    # 来由（阶段 4 r18）：同一个 `_7d` 后缀在本库装了两套语义——
    #   ad_cost_7d 是滚动累计（只能取最新一天），ltv_iaa_7d 是归因窗口（当日 cohort，可跨天求和）。
    # 旧 prompt 第 6 条把 `_7d` 一律说成滚动，等于把对的写法也教错；现在语义标在列上，规则只认标记。
    rolling = {c["n"] for t in schema["tables"] for c in t["columns"]
               if c.get("time_semantics") == "rolling"}
    for node in tree.walk():
        if not isinstance(node, (exp.Sum, exp.Avg, exp.Max, exp.Min)) or not _on_physical_table(node):
            continue
        names = {c.name for c in node.find_all(exp.Column)}
        hit = names & rolling
        if hit and not (_grouped_by_dt(node) or _single_day(sql)):
            out.violations.append(Violation(
                "R13_ROLLING_SUM",
                f"{sorted(hit)} 是滚动累计列（截至当日已含前 N 天），跨天聚合会重复计数；"
                f"要用它就先钉到一天（dt='快照日' 或 dt=最新分区）；要 N 天合计请改用 _1d 列按分区求和"))

    # R14 单值问题被按维度分组：数值全对、粒度错、**不报错**，业务方最容易当真。
    # 来由（阶段 4 s27 / 真实问法 5 条 dim_drift）：「昨天的日活是多少」被答成 50 行。
    # 判据不看 SQL 好不好看，只看**问法要不要多条**：槽位 / 维度列名 / 分组意图词三者都不命中，
    # 就是「用户要一个数」，这时顶层 group by 出现非 dt 的维度列即违规。
    #   · 只判**顶层** group by——子查询里 group by 是先汇总再算的口径手法，正常；
    #   · dt 豁免——「按天看趋势」本身是时间维度，且单日筛选后本来就是 1 行；
    #   · 没有问法时不判——离线反例不该被猜出来的意图误伤。
    # 2026-12-14 补第二种形状（r07/r08/r14）：问「哪个 / 谁 / 最 X」时用户要的是**第一名**，
    # 正确写法就是 group by 维度 + order by 度量 desc + **limit 1**。原来把「哪个」算成
    # 分组意图词，于是 Top10 被放行、1 行反被判成「漏分组」——方向正好反了。
    if question:
        gcols = _top_group_cols(tree)
        if gcols and wants_single(question, schema):
            if not _is_top1(tree):
                out.violations.append(Violation(
                    "R14_SCALAR_GROUP",
                    f"问法要的是第一名（1 行），SQL 却按 {sorted(gcols)} 分组且没有 limit 1（答成榜单/多行）；"
                    f"按该维度 group by 后 order by 度量 desc limit 1"))
        elif gcols and not wants_breakdown(question, schema):
            out.violations.append(Violation(
                "R14_SCALAR_GROUP",
                f"问法要的是一个数，SQL 却按 {sorted(gcols)} 分组（答 1 行变多行）；"
                f"去掉 group by 给单值，或确认用户真的要按维度看再保留并说明"))

    # R15 「要累计、给日均」：avg 不是 sum 的近似，是**另一个数**。
    # 来由（2026-12-14 重跑基线 s33）：「最近 7 天新增用户累计有多少」被答成
    # `avg(每日 sum(new_uv))`，模型还在 reason 里写明「inner 按 dt 聚合、外层取日均」——
    # 它自己知道换了口径，只是没说。业务方要「累计」拿到「日均」，差 7 倍，且两者都像对的。
    # 与 R7 的分工：R7 管「相加会重复计数」，R15 管「没相加、但也不是用户要的那个数」。
    # 判据：问法有累计词、且没有均值词，顶层投影里出现 avg 而没有任何 sum。
    #   单看「有没有 avg」不够——「日均是多少」「平均每天」本身就该 avg，那两条是均值词豁免。
    if question and _ACCUM_RE.search(question) and not _MEAN_RE.search(question):
        top = tree if isinstance(tree, exp.Select) else tree.find(exp.Select)
        if isinstance(top, exp.Select):
            has_sum = any(p.find(exp.Sum) for p in top.expressions)
            avg_only = [p for p in top.expressions if p.find(exp.Avg) and not p.find(exp.Sum)]
            if avg_only and not has_sum:
                out.violations.append(Violation(
                    "R15_ACCUM_AS_AVG",
                    f"问法要的是累计（求和），SQL 却返回平均（{avg_only[0].sql()[:60]}）——"
                    f"这是另一个数（差一个天数）。要累计就 sum；本层算不出累计时应拒答并说明原因"))

    # R16 「没写时间就默认 7 天」被悄悄缩成单日：把「最近 7 天」答成「今天」。
    # 来由（2026-12-14 重跑 r19）：「按行业看 LTV 合计」没有时间词 → 系统给的默认窗口是
    # 20261206–20261212，模型却写了 `dt='20261212'`（单日），数差 7 倍、口径全变，而且
    # 与 r09 / r14 / r18 三条同类题的写法自相矛盾——业务方按它做判断时会以为看的是周维度。
    # 判据：问法里**没有任何时间词**（`_TIME_HINT_RE` 不命中），SQL 却钉在单个分区上。
    #   · 只判字面单日 / `dt in (...)` / `dt=(select max(dt))`——`_single_day` 的口径；
    #   · 有任何一个时间词就豁免（「昨天」「最新」「12月12号」都算给了时间）。
    # `7日LTV` / `3天留存` 里的「7日」是**指标窗口**（attrib_window），不是时间范围；
    # 先掩掉再判，否则 r14「按游戏看7日LTV」会被当成「说了时间」，缩成单日也没人管——
    # 而它按两种读法（7 日范围 / 指标窗口+默认范围）都该覆盖 7 个分区，单日必错。
    q16 = _METRIC_WINDOW_RE.sub("", question or "")
    single_day_window = bool(window) and str(window[0]) == str(window[1])
    if question and not _TIME_HINT_RE.search(q16) and _single_day(sql) and not single_day_window:
        out.violations.append(Violation(
            "R16_WINDOW_NARROWED",
            "问法没写时间，默认窗口是最近 7 天（见 user 消息里的数据窗口），"
            "SQL 却只取了一个分区——这是把「最近 7 天」答成「今天」，数会差一个量级"))

    # R17 「要按维度看、却只给第一名」：少给的 N-1 行不会报错，业务方会以为「只有这一条」。
    # 来由（2026-12-14 扩题 r45）：「按政策看最近一周的结算金额」被答成
    # `group by policy_id order by settle_amt desc limit 1`——4 个政策只剩 1 个，
    # 模型还在 assumptions 里写「问法要一个数，按规则取 Top1」：它把「金额」读成了「要一个数」。
    # 与 R14 的分工：R14 管「该一个数却分组」，R17 管「该分组却收敛成一个数」，两个方向都要有。
    # 判据：问法要分组（wants_breakdown）且不要最值（not wants_single），顶层 SQL 却带 limit 1。
    #   · 必须**先有顶层 group by** 才谈得上「截断」——纯投影带 limit 1 是「只要一行」的写法，
    #     不是把分组结果砍掉（`test_repair` 的执行错误桩就长这样，被误伤过一次）；
    #   · `_TIME_ADV_RE` 已把「最近/最新」从最值词里摘出去，否则「最近一周」会被当成「要第一名」；
    #   · 只判顶层 limit——子查询里 limit 1 是「取最新一天」的常用手法，不算截断。
    if question and not wants_single(question, schema) and wants_breakdown(question, schema):
        if _top_group_cols(tree) and _is_top1(tree):
            out.violations.append(Violation(
                "R17_GROUP_TRUNCATED",
                "问法要按维度看（多条），SQL 却 limit 1 只留第一名——少给的行不会报错，"
                "业务方会以为「只有这一条」。去掉 limit 1 给全部分组"))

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
