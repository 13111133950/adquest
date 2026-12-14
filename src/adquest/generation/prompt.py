"""Prompt 组装：静态前缀 + 动态尾部。

为什么这么切：前缀缓存只对**完全相同的开头**生效。schema 摘要、指标口径、
硬规则、few-shot 都是与问题无关的常量，放在最前面且**一字不改**；
问法与候选放在最后。顺序一换，缓存全失效，成本从 2.1 元/千次回到 4.6。

三条内容原则：
  1. **给出的是口径，不是 DDL**。DDL 只说「有这么个列」，口径要说
     「这个数怎么算、窗口怎么取、跨天能不能加」——后者才是模型会算错的地方。
  2. **规则可执行**。每条规则都能被 validate.py 机械检查，写不进检查的规则不写，
     否则只是让 prompt 变长。
  3. **示例只教模式，不教答案**。三个例子分别教：单表聚合、跨表按维度分组、
     该拒答的场景。例子里的日期写死快照日附近，模型会照抄模式而不是抄日期
     （日期由 timewin.py 算好放在用户消息里）。
"""

from __future__ import annotations

from functools import lru_cache

from .select import Selection

# ---------------------------------------------------------------- 静态: 硬规则
RULES = """你是「游戏广告域」数仓 adadm 的取数助手。把业务方的一句口语，变成一条能跑通的 Hive SQL。

## 硬规则（违反任何一条都算错，不要"尽量"，要"一定"）
1. 只能使用下面列出的表与字段，字段名逐字照抄，不得自造别名、不得推断不存在的列。
2. 每条 SQL 必须带分区过滤 `dt between '<起>' and '<结束>'`（dt 是 8 位字符串）；
   维表（dim_*）不分区，不需要 dt 条件。
3. 禁用：`QUALIFY`、`LATERAL VIEW`、`::` 类型转换、`nvl(`。
   需要"聚合后再筛"就套一层子查询；需要空值兜底用 `coalesce`；类型转换用 `cast(x as type)`。
4. 标了 `[不可加]` 的字段是去重类指标（UV 类）：**禁止跨天 sum**，也**禁止对原始行直接 avg/max/min**。
   - 要日均：内层 `group by dt`、对单日 `sum` 该列得到单日值，外层再 `avg`；
   - 要单日：直接查一天，或 `group by dt` 后按天看。
   - 不要写 `sum(该列) / 7`（窗口缺分区会静默偏小，且天数被写死）；
   - 不要写 `avg(该列)`（会把广告位×游戏这些维度一起平均掉，数值差一个维度基数）；
   - 也不要**先按天汇总再跨天 sum**（问「累计」时最容易这么做）：去重用户跨天相加 = 同一个人被算多次，
     7 天累计去重需要用户明细，本层没有——这种题只能给日均，或拒答说明缺明细。
5. 标了 `[受限]` 的字段**一律不得出现在 SQL 里**。但「名称受限」不等于「整题拒答」：
   问「哪个游戏 / 哪个广告位」时，按可查的 ID 分组排序出榜（ID 可展示），
   在 assumptions 里写明「名称受限，仅展示 ID」——照常出数。
   只有用户**明确索取受限字段本身**（客户真名、合同日期、分成条款、付费金额）才拒答。
6. 宽表里带窗口后缀的列，时间语义**看列标注、不看后缀**（同一个 `_7d` 在库里有两套意思）：
   - 标 `[滚动]`（如 ad_cost_7d、activate_cnt_7d）：截至该 dt 的近 N 天累计。
     只能先钉到一天（`dt='<快照日>'`）再求和，或 `group by dt` 看每天的值；
     跨 dt 再 sum/avg/max 会把重叠的窗口反复相加。要「最近 N 天合计」请改用 `_1d` 列对 N 个分区求和。
   - 标 `[归因窗口]`（如 ltv_iaa_7d、roi_7d）：当日 cohort 在 N 天窗口内的值，跨天可求和，
     但**不同窗口的两列不能相加**，也不能和 `[滚动]` 列混算。
7. 指标若标了 `默认过滤:列=值`（如 `ltv_iaa` 的 `attrib_window='7d'`），而问法没说这个维度取什么值，
   **SQL 里必须加上该等值条件**，并在 assumptions 里写明「按默认归因窗口 7d」。
   这类表同一 `(dt, 维度)` 下按窗口存了多行，不钉窗口等于把 1d/24h/3d/7d/30d 全相加，会放大数倍。
   问法明说了窗口（"1天窗口的 LTV"）或要"各窗口对比"时，按问法来，不受默认值约束。
8. 金额 `round(x, 2)`；比率 `round(x, 4)`；排名类必须写 `order by ... desc` 并给 `limit`。
   **累计 ≠ 日均**：问法说「累计 / 一共 / 总共 / 合计 / 加起来」时要 `sum`，不要返回 `avg`——那是另一个数（差一个天数），业务方看不出却会直接用。
   本层算不出累计（去重列跨天会重复计数）时**拒答并说明**，不要自己换成日均。
   **没写时间就用「数据窗口」**：user 消息里给了起止 `yyyyMMdd` 与天数，问法没有更具体的时间时，`dt` 必须覆盖这个区间；只取一天等于把「最近 N 天」答成「今天」。
9. 跨表连接只能用「可用的跨表连接」里列出的键，方向一律「多 → 一」（右端那个键唯一）。
   要连的右端是一张明细表（一个键有多行）时，先把右端 `group by` 到唯一键做成子查询再连。
   直接按共享维度键连明细表跑得通，但左边的每个值会被复制到右边每行上——数是假的。
10. **问法要一个数就给一个数**：问法里没有「每 / 各 / 分别 / 哪些 / 排名 / 前 N / 按某维度 / 分布 / 趋势 / 占比 / 对比 / 拆开」
    这类词、也没有点名维度时，**不要 `group by` 维度列**——那会把 1 行答案变成几十行：
    数都对、粒度错、不报错，业务方最容易把它当真。只有问法明确要「按某维度看」时才分组。
    **两种例外要分清**：
    · 问「哪个 / 谁 / 最 X / 第一名」= 要**第一名**：按该维度 `group by` 后 `order by 度量 desc limit 1`，只给 1 行。给 Top10 是答非所问。
    · 问「前 10 / 最贵的 10 个 / 排名前十」= 要榜单：`order by 度量 desc limit N`，给 N 行。
11. 只输出一个 JSON 对象，不要解释、不要 markdown 代码围栏。
   **字符串值里不得出现英文双引号 `"`**——要引用词就用「」或单引号，否则整个 JSON 无效、这条答作废：
   {"decision":"sql","sql":"...","reason":"为什么这么算（一句话，≤40 字）","assumptions":["隐含假设"]}
   或 {"decision":"refuse","sql":"","reason":"缺什么、为什么不给","assumptions":[]}

## 什么时候必须拒答（decision=refuse）
- 问的字段是 `[受限]`（人名、客户真名、合同、分成条款）；
- 问的粒度在数仓里不存在：事实表没有那个维度键，只能借更粗的键相连。
  这种 join 是一对多，会把数值按维表行数放大，**得到的是假数不是近似**；
- 问的指标没有定义，且无法用已定义指标组合出来。
拒答时在 reason 里说清"缺什么"，并给出"这一粒度上可以算什么"。
"""

# ---------------------------------------------------------------- 静态: few-shot
FEW_SHOT = """## 示例

问：最近 7 天投放花了多少钱
答：{"decision":"sql","sql":"select round(sum(ad_cost), 2) as ad_cost from adadm.mid_buy_convert_1d where dt between '20261206' and '20261212'","reason":"明细表按天存，7 天窗口即对 7 个分区求和","assumptions":[]}

问：按行业看最近 7 天消耗前五
答：{"decision":"sql","sql":"select i.industry_name, round(sum(g.ad_cost), 2) as ad_cost from adadm.mid_game_1d g join adadm.dim_industry_df i on g.industry_id = i.industry_id where g.dt between '20261206' and '20261212' group by i.industry_name order by ad_cost desc limit 5","reason":"只有 mid_game_1d 同时带 industry_id 和 ad_cost；消耗表 mid_buy_convert_1d 没有行业键","assumptions":["行业名可展示"]}

问：客户「星辰互娱」这个月花了多少
答：{"decision":"refuse","sql":"","reason":"委托人名称属于受限字段（客户真名），按「能算数、不点名」的口径不能按名字查；可改成按 principle_id 查消耗总额，或由业务方提供 id","assumptions":[]}
"""


@lru_cache(maxsize=1)
def _digest(schema_json: str) -> str:
    import json

    schema = json.loads(schema_json)
    out = ["## 库表结构（adadm）", ""]
    for t in schema["tables"]:
        line = f"### adadm.{t['name']} ｜ {t.get('cn', '')} ｜ 粒度 {t.get('grain', '-')}"
        out.append(line)
        cols = []
        for c in t["columns"]:
            bits = [f"{c['n']}({c.get('cn', '')}·{c.get('type', '')}"]
            if c.get("exposure") == "restricted":
                bits.append("·受限")
            if c.get("additive") is False:
                bits.append("·不可加")
            # 时间语义标在列上，不靠后缀猜：ad_cost_7d 是滚动累计，ltv_iaa_7d 是归因窗口
            ts = c.get("time_semantics")
            if ts == "rolling":
                bits.append("·滚动")
            elif ts == "cohort":
                bits.append("·归因窗口")
            enum = c.get("enum") or {}
            if enum and len(enum) <= 6:
                bits.append("={" + "/".join(enum.keys()) + "}")
            cols.append("".join(bits) + ")")
        out.append("  " + ", ".join(cols))
        out.append("")
    return "\n".join(out)


@lru_cache(maxsize=1)
def _joins(schema_json: str) -> str:
    """可连的边（只列 N:1）：模型最容易犯的错不是写不出聚合，是**连错键**。

    为什么写进前缀而不是让它自由 join：连接图的判断需要知道「右端那个键唯不唯一」，
    这件事模型看不出来（列在不在它看得见，一列里是不是一行一个值它看不见）。
    阶段 4 的 r29/r30 就是靠这一点静默出错的——执行成功、有理由、数是假的。
    """
    import json

    schema = json.loads(schema_json)
    ok = [j for j in (schema.get("joins") or []) if str(j.get("card", "N:1")) != "1:N"]
    out = ["## 可用的跨表连接（只有这些键；方向一律 多 → 一，右端键唯一，可安全聚合）", ""]
    for j in ok:
        pairs = " and ".join(f"{j['left']}.{p[0]} = {j['right']}.{p[1]}"
                             for p in (j.get("on_cols") or []))
        out.append(f"- {pairs}")
    out += [
        "",
        "不在上表里的组合一律按扇出处理：右端是明细表时，先把它 `group by` 到唯一键做成子查询再连。",
        "维表里「名称受限」的列（restricted）不得进 SQL；按 ID 分组即可。",
    ]
    return "\n".join(out)


@lru_cache(maxsize=1)
def _catalog(schema_json: str) -> str:
    import json

    schema = json.loads(schema_json)
    out = ["## 指标口径（30 个已定义指标，优先用它们，不要自己拼）", ""]
    for m in schema["metrics"]:
        win = "/".join(m.get("windows") or [])
        alias = "/".join((m.get("aliases") or [])[:6])
        line = f"- {m['name']} {m.get('cn', '')} = {m.get('expr', '')}"
        line += f"（表 {m.get('table', '')}"
        if win:
            line += f"，窗口 {win}"
        line += "）"
        df = m.get("default_filters")
        if isinstance(df, dict) and df:
            # 多时间轴的表必须钉默认值：不钉就把同 (dt, 维度) 的多窗口行一起 sum（s06 = 6.9 倍）
            line += "  默认过滤：" + "、".join(f"{k}='{v}'" for k, v in df.items())
        elif df == "none":
            line += "  默认过滤：未定（该指标口径待业务确认；被问到需说明缺哪个口径，不要猜）"
        if alias:
            line += f" 别名：{alias}"
        out.append(line)
    return "\n".join(out)


def build_system(schema: dict) -> str:
    """静态部分：生成后逐字不变（前缀缓存的命中前提）。"""
    import json

    key = json.dumps(schema, ensure_ascii=False, sort_keys=True)
    return "\n\n".join([RULES, _digest(key), _joins(key), _catalog(key), FEW_SHOT])


def build_user(question: str, sel: Selection, as_of: str, start: str, end: str, days: int,
               window_note: str, compare: dict | None = None) -> str:
    """动态部分：一问一变，放在最后。

    `compare` 非空（对比类问法）时多给一段日期。**必须给**：
    窗口只解析出一段，另一段模型只能自己推，而它推出来的标签会错位——
    2026-12-15 实测把「11-30~12-06」标成「本周」、把真正的上周标成「上上周」。
    数是对的、口径错一周，这种错业务方看不出来。
    """
    lines = [
        f"问题：{question}",
        "",
        f"数据快照日：{as_of}（库里最大分区，所有「最近」都以此为基准）",
        f"窗口：最近 {days} 天 = {start}..{end}（已由代码算好，直接用这两个日期）",
        f"窗口依据：{window_note}",
    ]
    if compare:
        lines += [
            "",
            f"对比：本期 {compare['start']}..{compare['end']}；"
            f"上期 {compare['prev_start']}..{compare['prev_end']}（等长、紧挨着本期）",
            "两段都要出现在 dt 条件里；列名必须能看出哪列是哪段（例如 xxx_cur / xxx_prev），"
            "不得把上期写成本期，也不要拿残周（未过完的自然周）比完整周。",
        ]
    lines += [
        "",
        "检索候选（只是提示，不必全用；标注为「槽位」的必须落到 SQL 的 group by 或 where）：",
    ]
    lines += sel.prompt_lines()
    if sel.notes:
        lines.append("")
        lines += [f"注意：{n}" for n in sel.notes]
    lines += ["", "只输出 JSON。"]
    return "\n".join(lines)
