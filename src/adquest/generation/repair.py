"""受控自修复：把**确定性的**校验结果回填给模型，最多 N 轮。

为什么这件事能做，而「自动优化」不能直接做：
校验器给出的是**可执行的错误定位**（哪条规则、哪一列、怎么改），不是「这题得几分」。
模型不需要被告诉答案，只需要被告知「你的输出违反了 R7，因为 show_uv 不可加」——
这是信息补全，不是打分反馈。所以它不会把评测集的答案泄漏进生成侧。

三条硬边界（写进代码，不靠自觉）：

1. **refuse 不可被修复成 sql。** 模型已经判定答不了，重试就是逼它硬凑，会诱发编造。
   修复的唯一入口是 `invalid`（校验不过）与 `error`（执行失败）。
2. **每轮都跑全量校验**，不是只复查刚报的那条。只查一条会「修一个坏一个」，
   最终通过的 SQL 可能带一条新违规。
3. **违规数不下降就停。** 模型在压力下会绕圈（换个写法、换张表、加个别名），
   步数不减少说明它没找对方向，继续重试只是烧 token 并放大随机性。
   这条判据让「修不动」有明确终点，也让阶段 4 的收益可归因。

回填**只追加在消息尾部**（user → assistant → user），system 静态段与首条 user 一字不动，
所以前缀缓存在重试轮里仍然命中——实测第二轮 cached_tokens 不变。
"""

from __future__ import annotations

MAX_REPAIRS = 2

# 每条规则给一句「改法」，不是「你错了」。措辞直接决定修复质量：
# 说「不许 sum 去重列」模型会改用 sum(distinct)，说「按 dt 分组或换 avg」才会真改对。
_FIX_HINT = {
    "R1_PARSE": "SQL 解析不了：写成单条 select，禁用 qualify / lateral view / :: 类型转换。",
    "R2_TABLE": "表必须写成 adadm.<表名>，且只能用目录里列出的表，不许自造表或跨库。",
    "R3_COLUMN": "该字段不在所用表的白名单里：换回目录里该表真实存在的列，或换成正确的表。",
    "R4_RESTRICTED": (
        "删掉这个受限/PII 字段。若整题只能靠它回答，就改判 refuse 并说明缺什么。"
        "不得用别名、字符串拼接、substr 之类的方式间接取得它。"
    ),
    "R5_DIALECT": "换成 Hive 支持的写法（cast 代替 ::，coalesce 代替 nvl，子查询代替 qualify）。",
    "R6_DT": "必须带 dt 范围条件，且用 8 位 yyyyMMdd 字面量、起 ≤ 止；窗口已在上文给出，照抄。",
    "R7_ADDITIVE": (
        "去重类字段（show_uv / dau / activate_cnt 这类）不能跨天 sum。"
        "正确写法：子查询里 group by dt、对单日 sum 该列得到单日值，外层再对多天取 avg/sum。"
        "「sum 完再除以固定天数（/7）」也不行：窗口缺分区时会静默偏小，且换个问题就得改常数。"
        "若本来就只看单日（dt 钉成一天），直接 sum 该列是对的，不要套子查询。"
        "不要用 sum(distinct) 或 max 代替，那会把口径改错。"
    ),
    "R9_AGG_GRAIN": (
        "不要对原始列直接 avg/max/min：该列按 dt×维度（广告位、游戏）存行，"
        "avg(原始列) 会把维度一起平均掉，数值差一个维度基数（实测差 24 倍）。"
        "正确写法：先 group by dt、对该列 sum 成单日值，外层再取日均/极值。"
        "「平均每天多少用户」=「每天先按维度汇总」再「对天取平均」，不是对行取平均。"
    ),
    "R10_DEDUP_ACCUM": (
        "去重列不能跨天累计：把「按天的去重值」再 sum 一遍等于重复计数（同一个人被算 7 次）。"
        "7 天累计去重需要用户明细，本层没有。要么改问日均（内层 group by dt、外层 avg），"
        "要么返回 decision=refuse 并说明「缺用户明细，只能看日均」。"
    ),
    "R8_DEFAULT_FILTER": (
        "缺第二时间轴的默认过滤：该表按窗口多维存行，必须显式带上这一列（值见上文的默认过滤），"
        "否则会把多个窗口的行一起相加、数值放大数倍。"
    ),
}
_GENERIC_HINT = "按违规说明重写；不要为了过校验而改变题目口径、窗口或指标。"


def fix_hint(code: str) -> str:
    return _FIX_HINT.get(code, _GENERIC_HINT)


def repairable(violations: list[str], previous: list[str] | None) -> bool:
    """这条失败值不值得再花一轮。

    `violations` 是 `Check.errors()` 的形状：`"[R7_ADDITIVE] ..."`。
    `previous` 是上一轮的违规**集合**（首轮为 None）。

    判据是「上轮的违规有没有被消掉至少一条」，不是条数比较。
    条数比较会误杀真进展：把「缺 dt + 跨天 sum」改成「只缺 dt」是 2 条 → 1 条（算进展），
    而把「缺 dt」改成「缺 dt + 跨天 sum」是 1 条 → 2 条（不算）——方向恰好相反。
    真正要防的是绕圈：同一组违规原样再来一遍。
    """
    if not violations:
        return False
    if previous and set(previous) <= set(violations):
        return False
    return True


def note(violations: list[str], round_no: int, total: int) -> str:
    """回填消息正文。只给违规与改法，不给答案、不给 gold、不提「这题应该是什么」。"""
    codes = sorted({v.split("]")[0].lstrip("[") for v in violations if "]" in v})
    hints = [f"- {fix_hint(c)}" for c in codes]
    lines = [
        f"上一版 SQL 没通过静态校验（第 {round_no}/{total} 次修复）。",
        "违规：",
        *[f"  · {v}" for v in violations],
        "改法：",
        *hints,
        "要求：",
        "1. 逐条消除**全部**违规，不要只改第一条——每轮都会重新做全量校验。",
        "2. 保持同一口径：窗口、指标、粒度不变，只改写法。",
        "3. 不许新增上文目录里没有的表或字段。",
        "4. 确实无法在不违规的前提下回答时，返回 decision=refuse 并说明缺什么。",
        "只输出一个 JSON 对象；reason / assumptions 里的字符串值不要出现英文双引号。",
    ]
    return "\n".join(lines)


def exec_note(error: str, round_no: int, total: int) -> str:
    """执行失败的回填。

    与校验违规分开：执行错误里有一半是**数据缺口**（表里没这个列的组合、除零），
    这类重试修不了，所以只给一次机会。但列名拼错、类型不匹配是能修的，
    而它们的报错信息恰好最具体——不回填就浪费了。
    """
    return (
        f"上一版 SQL 通过了静态校验，但执行报错（第 {round_no}/{total} 次修复）：\n{error}\n"
        "如果是列名/类型写错，按目录里的真实列改；如果是「该组合本来就没有数据」，"
        "返回 decision=refuse 并说明缺什么。只输出一个 JSON 对象。"
    )


def format_note(raw: str, round_no: int, total: int) -> str:
    """上一版连 JSON 都不是时的回填。

    这与「结构已坏还猜着修」不同：这里**不解析、不修补内容**，只是要求重出一版，
    并把原文摘要给它看。猜着补括号/补引号会把语义改坏且不报错（坑台账 7b）。
    """
    return (
        f"上一版输出不是合法 JSON（第 {round_no}/{total} 次修复）。原文前 200 字：\n{raw[:200]}\n"
        "请重新输出：只一个 JSON 对象，decision/sql/reason/assumptions 四个键，"
        "不要 markdown 围栏、不要解释、字符串内不要出现英文双引号（要引用用「」）。"
    )
