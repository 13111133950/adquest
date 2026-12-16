"""分流判定：这句话是要「取数」还是「问口径」。

合并项目二之后，同一个入口要接两类问题：
  · 「昨天花了多少」      → 要数，走 SQL 链路（pipeline.ask）
  · 「投放消耗怎么算的」  → 要口径，走语义层派生的口径正文（第四出口 answer）
  · 「昨天跑的量咋样」    → 口径不明，走 clarify 反问
  · 「按渠道看消耗」      → 本层没有这个维度，走 refuse 拒答（由下游闸门判，不在这里）

**为什么不交给模型判**：这是产品行为，不是文字生成。交给模型有两个后果——
同一句话今天走数、明天走口径；而且误分流没法做反例表（模型自己判的东西测不了）。
所以和 select / clarify / validate 同一原则：确定性判据。

四层判据，**顺序不能换**：

  1. **口径询问** = 度量指代 + 询问谓词。
     只有谓词没有度量（「为什么会这样」）不算——那是问原因，不是问口径。
     只有度量没有谓词（「昨天消耗多少」）也不算——那是要数。

  2. **该反问** = 问法里**没有点名任何一个具体度量**，且带歧义词（量 / 包 / 亏 / 链路）
     或就是一句承接型追问（「跟上周比呢」）。
     这一层必须排在取数之前：否则「昨天跑的量咋样」因为有「昨天」被判成取数，
     然后拿着一个猜出来的口径给数——那正是 clarify.py 建这个出口时要治的病。

  3. **取数** = 时间词 / 数值诉求 / 维度拆分 / 排名，或**点名了具体度量**
     （点名了度量、又没问口径，就是「给我这个数」，时间窗由 timewin 兜底）。

  4. **兜底** = 短句反问、长句交下游。兜底不做成拒答：
     拒答是最终结论，不该用在「我没看懂这句属于哪类」上。

这里**只判「该走哪条路」，不管那条路上成不成功**。取数路上该拒答的（粒度不可达）
仍由 pipeline 的闸 0 拒答；判成 caliber 的也可能查不到口径，由 answer 出口拒答。
混在一起评测就没法归因：分不清「分流错了」还是「分流对了但那路的闸拦了」。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

# --------------------------------------------------------------------------- 度量指代
# 多字度量词。单字（量 / 数 / 率 / 价 / 比）**故意不放在这里**：
# 它们在时间词（天 / 日）、数量词（多少）、连接词里到处都是，一放就误伤一大片。
# 单字靠「谓词 + 语义层词表」那条路兜，见 `_metric_hits`。
_METRIC_HINTS = (
    "消耗", "花费", "成本", "收入", "金额", "单价", "费率",
    "点击率", "激活率", "留存率", "转化率", "达成率", "复访", "笔数",
    "ltv", "roi", "arpu", "cpa", "cpc", "ctr", "cvr", "ecpm", "dau", "uv", "gmv",
)

# 泛指标代：能指代「某个度量」但指代不明，单独出现时说明问法没说清要哪个。
# 它们**参与口径判定的度量侧**（「跨天求和」问的是量），
# 但**不参与「点名了具体度量」的判定**——否则「昨天跑的量咋样」会被当成说清了。
_VAGUE_METRIC = ("量", "数", "金额", "钱", "比例")
# 「这个指标」这类泛指：它明确说了「在讲一个指标」，只是没说哪个。
# 对口径判定来说这已经够了——「这个指标能不能按天加」问的确实是口径；
# 对取数判定来说不够——不能说清是哪个指标就没法给数，所以它不进 `_specific_metric_hits`。
_ANAPHOR_METRIC = ("这个指标", "该指标", "这指标", "那个指标", "这个字段", "这个数", "这个量", "这一列", "这列")

# 强口径谓词：一旦出现，说明这句话**明确在问口径**，连「这个量」这种泛指都够用。
# 与 `_CALIBER_PRED` 的区别是强度：`口径 / 定义 / 能不能加 / 含不含` 出现即定性；
# 而 `为什么 / 区别` 弱一些，需要配上具体度量才敢判（「为什么这么低」可能是在问原因）。
_STRONG_CALIBER = (
    "怎么算", "怎么计算", "如何计算", "怎么统计", "口径", "定义", "公式", "算法",
    "能不能加", "可不可以加", "能相加", "可以相加", "能求和", "可以求和",
    "按天加", "按天相加", "跨天求和", "跨天相加", "跨天加", "跨天能不能加", "含不含", "是否包含", "是否含",
    "累加", "能不能累加", "可以累加", "含税", "是不是还没定", "还没定", "定了没",
    # 「一回事不 / 一回事吗」= 问两个东西是不是同一个口径（跑批问法里很常见）
    "一回事", "一个东西", "同一个", "同一个口径", "是一样的", "是一样",
    # 「能不能拿来算 X」= 问「这个指标支不支持这种算法」，是口径不是取数。
    # 带「能算」而不是单看「同比 / 环比」：后者在「昨天的同比」里是取数。
    "能算同比", "能算环比", "拿来算", "能不能算", "能算吗", "可以算吗",
    "算不算", "包含", "包括", "分母", "分子",
)

# --------------------------------------------------------------------------- 口径谓词
# 必须成组，单字太容易误伤。这份表按「口径问题到底在问什么」分组，
# 不是按「句式」堆——第一版只写了「怎么算 / 口径 / 定义」，实测漏掉三分之二：
# 问范围（包含）、问区别（有什么不同）、问取哪个（分母是）、问可加性（能求和）。
_CALIBER_PRED = (
    # 问公式
    "怎么算", "怎么计算", "如何计算", "怎么统计", "如何统计", "怎么取的", "怎么取",
    "怎么来的", "哪来的", "怎么定义", "如何定义", "公式", "计算方式", "算法",
    # 问含义 / 指代
    "口径", "定义", "含义", "什么意思", "是什么意思", "一个意思", "指的是", "指什么",
    # 问范围
    "包含", "包括", "含不含", "是不是含", "是否包含", "是否含", "算不算",
    # 问区别
    "区别", "差别", "差异", "不一样", "有什么不同", "哪个更", "是不是一个",
    # 问取哪个（分子分母 / 时间 / 口径选择）
    "分母", "分子", "按哪个", "取哪个", "用哪个", "哪个口径", "哪个时间",
    # 问可加性
    "能不能加", "可不可以加", "能相加", "可以相加", "能求和", "可以求和",
    "加起来", "跨天求和", "跨天相加", "跨天加", "一样吗", "是否一样", "按天加", "按天相加",
    # 问处理方式（「返点怎么处理的」「分期怎么算进去」）
    "怎么处理", "如何处理", "怎么算进去", "算进去", "怎么扣", "扣不扣",
    # 问确认状态（「口径确认过吗」「这个数准不准」）
    "确认过", "确认了吗", "定下来了吗", "定了吗",
    # 问可信度 / 解释
    "为什么", "为啥", "原因", "怎么解释", "准不准", "靠不靠谱", "准吗",
    "统计规则", "统计口径",
    # 问窗口语义：这一类既没有「怎么算」也没有度量词，只有窗口名，
    # 靠时间词判会全部误判成取数（「滚动7天和归因7天有什么区别」首跑就错在这里）。
    "滚动", "归因窗口", "是指近", "还是第", "窗口是什么", "窗口的意思",
)

# --------------------------------------------------------------------------- 歧义（该反问）
# 一个词在本层对应两个以上**算得出**的口径，问法没说清是哪个。
# 词表与 clarify.py 的 `_JARGON` / `_ENTITY` / `_MEASURE` 同源，但这里是**前置粗判**：
# 目的是「别把这类句子送进取数」，具体反问哪一句仍由 clarify.py 出（它更懂上下文）。
_AMBIGUOUS = (
    "量", "包", "亏", "链路", "打不正",
)

# 窗口语义：问的是「_7d 到底是近 7 天还是第 7 天」这类**窗口定义**，不是要数。
# 单独一类，因为这类句子没有度量词（「滚动7天和归因7天有什么区别」里那两个都不是指标），
# 光靠「度量 + 谓词」那条判据够不着，而时间词又会把它抢去取数。
_WINDOW_SEMANTIC = (
    "滚动", "归因窗口", "是指近", "还是第", "窗口是什么", "窗口的意思",
    "近7天还是", "近三天还是", "窗口怎么算",
)
_WINDOW_RE = re.compile(r"(_\d+d|_d\d+|滚动\s*\d+\s*天|归因\s*\d+\s*天)", re.I)

# 承接型追问：句子本身不完整，指标得靠上一句。词表与 clarify.py 的 `_FOLLOW_PAT` 对齐，
# 但要放宽——router 只需要认出「这句是接上一句说的」，不必还原缺哪个槽。
# **必须整体匹配**：带着「跟上周比呢」的完整句子（「消耗跟上周比呢」）是取数，
# 它已经说了比什么，只有整句就是个光秃秃的追问才该反问。
_FOLLOWUP = re.compile(
    r"^(那|那么|这个|这)?(跟|和|与)[^，。；]{0,10}(比|相比)(呢|咋样|怎么样|如何|多少)?[？?]?$"
    r"|^(那|那么|这个|这)?[^，。；]{0,10}(呢|咋样|怎么样)[？?]?$"
    r"|这个数|这数|数不对|数据不对|数是不是错|核一下|对一下|帮我核|跟bi|和bi|跟\s*bi"
    r"|(怎么|为啥|为什么)[^，。；]{0,10}差(这么多|那多|很多)"
)

# --------------------------------------------------------------------------- 取数特征
# 时间词：只留**明确指向一段 / 一天**的说法。
# 「天」「日」「周」「月」这些单字**必须不在此表**：它们在「跨天求和」「归因7天」
# 「月度口径」里到处都是，一放就会把所有口径题都判成取数（首跑实测 6 条错在这里）。
_TIME_WORDS = (
    "昨天", "今天", "前天", "明天", "这周", "上周", "本周", "下周",
    "这个月", "上个月", "本月", "最近", "近一个", "近三", "近七", "近几",
    "当日", "当天", "今年", "去年", "上半年", "下半年", "季度",
    "月", "号", "周末",
)
# 形如「12月12号」「12-12」「20261212」「近7天」「7日」的显式日期 / 窗口
_DATE_RE = re.compile(
    r"\d{1,2}\s*月\s*\d{1,2}\s*[号日]"
    r"|\d{4}\s*[-/]\s*\d{1,2}\s*[-/]\s*\d{1,2}"
    r"|\b\d{8}\b"
    r"|(近|最近|前)\s*\d{1,3}\s*(天|日|周|个月)"
    r"|\d{1,3}\s*(天|日|周)(内|里|的)"
)
_NUMERIC_ASK = re.compile(r"多少|几[个条笔次]|数量|总[额计]|合[计计]|一共|平均|展示|发了")
_DIM_SPLIT = re.compile(r"按[^，。；]{1,8}(看|拆|分|列)|分[组别]|每[个天日月周]|各[个类]|拆开|细分|同比|环比")
_RANK = re.compile(r"排名|排行|前十|前\d+|top\s*\d*|最[大小高低多少强弱]", re.I)

# 判不出来时，句子超过这个长度就当取数交给下游。
_LONG_SENTENCE = 14


@dataclass
class Route:
    route: str          # sql | caliber | clarify
    why: str            # 一句话依据，进 trace 与评测失败归因
    hits: tuple[str, ...] = ()   # 命中的词，便于查「为什么判成这样」

    @property
    def is_caliber(self) -> bool:
        return self.route == "caliber"


def _norm(q: str) -> str:
    return re.sub(r"\s+", "", q or "").strip()


def _metric_hits(q: str, metric_names: list[str]) -> tuple[str, ...]:
    """命中哪些度量指代。语义层的 cn / 别名 / 字段名都算——不靠手写词表覆盖业务说法。"""
    ql = q.lower()
    out: list[str] = []
    for w in _METRIC_HINTS:
        if w in ql:
            out.append(w)
    for n in metric_names:
        if n and n.lower() in ql:
            out.append(n)
    for w in _VAGUE_METRIC:
        if w in ql:
            out.append(w)
    for w in _ANAPHOR_METRIC:
        if w in ql:
            out.append(w)
    return tuple(dict.fromkeys(out))


def _specific_metric_hits(q: str, metric_names: list[str]) -> tuple[str, ...]:
    """点名了**具体**度量：语义层词表命中（两字以上），不含「量 / 数」这类泛指代。

    这一层与 `_metric_hits` 的区别就是整个分流判定的关键：
    「昨天跑的量咋样」有度量指代（量）但没有具体度量 → 该反问；
    「昨天激活量咋样」点名了激活量 → 该取数。
    """
    ql = q.lower()
    out = [n for n in metric_names if len(n) >= 2 and n.lower() in ql]
    out += [w for w in _METRIC_HINTS if len(w) >= 2 and w in ql]
    return tuple(dict.fromkeys(out))


def _caliber_markers(q: str) -> tuple[str, ...]:
    return tuple(w for w in _CALIBER_PRED if w in q)


def _sql_markers(q: str) -> tuple[str, ...]:
    out: list[str] = []
    for w in _TIME_WORDS:
        if w in q:
            out.append(w)
    m = _DATE_RE.search(q)
    if m:
        out.append(m.group(0))
    for pat, tag in ((_NUMERIC_ASK, "数值诉求"), (_DIM_SPLIT, "维度拆分"), (_RANK, "排名/最值")):
        if pat.search(q):
            out.append(tag)
    return tuple(dict.fromkeys(out))


def _window_semantic_markers(q: str) -> tuple[str, ...]:
    """问的是「窗口到底指什么」，不是要数。

    两个判据合起来用：命中窗口词表，或句子同时出现窗口名（`_7d` / 滚动7天 / 归因7天）
    与一个「这是在问定义」的动词（是 / 定义 / 区别 / 意思）。单看窗口名不够——
    「24小时窗口的IAA LTV多少」是取数题，它也带窗口名，但问的是「多少」。
    """
    out = [w for w in _WINDOW_SEMANTIC if w in q]
    if _WINDOW_RE.search(q) and re.search(r"是|定义|意思|区别|怎么算", q) \
            and not _NUMERIC_ASK.search(q):
        out.append(_WINDOW_RE.search(q).group(0))
    return tuple(dict.fromkeys(out))


def _ambiguous_markers(q: str) -> tuple[str, ...]:
    out = []
    for w in _AMBIGUOUS:
        if w not in q:
            continue
        # 「包」在「包含 / 包括 / 包月」里不是歧义，与 clarify.py `_ENTITY` 同一排除
        if w == "包" and re.search(r"包(含|括|月|裹|邮|装|厢)", q):
            continue
        out.append(w)
    if _FOLLOWUP.search(q):
        out.append("承接型追问")
    return tuple(dict.fromkeys(out))


def route(q: str, metric_names: list[str] | None = None) -> Route:
    """判这句话走哪条路。`metric_names` 传语义层的词表（见 `metric_vocab`）。

    四层顺序见模块头，**不要为了少写一个分支换顺序**：
    换了就会把「昨天消耗多少」判成口径（它有「消耗」这个度量词），
    或者把「昨天跑的量咋样」判成取数（它有「昨天」这个时间词）。
    """
    sq = _norm(q)
    names = [n for n in (metric_names or []) if n]
    if not sq:
        return Route("clarify", "空问法")

    cal = _caliber_markers(sq)
    met = _metric_hits(sq, names)
    spec = _specific_metric_hits(sq, names)
    amb = _ambiguous_markers(sq)
    sqlm = _sql_markers(sq)
    win = _window_semantic_markers(sq)

    # 层 0：明确的**拆分 / 排名诉求**优先于一切。问「按 X 拆开看」是要一份分组结果，
    # 哪怕里面带着窗口词（「LTV 按归因窗口拆开看」）——这句要的是按窗口分组的数，
    # 不是「归因窗口是什么意思」。这条排在口径之前，否则窗口词会把取数抢走。
    split = [t for t in sqlm if t in ("维度拆分", "排名/最值")]
    if split and spec:
        return Route("sql", f"要分组/榜单：{list(split)} + 度量 {list(spec[:2])}", tuple(split) + spec)

    # 层 1：口径 = 度量指代 + 询问谓词
    if cal and met:
        return Route("caliber", f"问口径：谓词 {list(cal[:2])} + 度量 {list(met[:2])}", cal + met)

    # 层 1.2：强口径谓词 + 泛指度量（「这个量能不能跨天加」「这个指标口径是什么」）。
    # 这里必须允许「量」这种泛指：它虽然说不清是哪个指标，但问的确实是口径。
    # 若不单列这一条，「这个量能不能跨天加」会被层 2 当成口径不明去反问——
    # 而它并不需要我们反问，需要的是把口径讲清楚。
    strong = tuple(w for w in _STRONG_CALIBER if w in sq)
    anaphor = tuple(w for w in _ANAPHOR_METRIC if w in sq)
    if strong and (met or anaphor):
        return Route("caliber", f"强口径谓词 {list(strong[:2])}，问的是定义不是数", strong)

    # 层 1.5：问窗口定义。这类句子往往既没度量词、时间词又很像取数，
    # 所以单列一层，排在反问与取数之前。
    if win:
        return Route("caliber", f"问窗口语义：{list(win[:2])}", win)

    # 层 2：该反问 = 没点名具体度量，且带歧义词或就是承接型追问
    if amb and not spec:
        return Route("clarify", f"口径不明：{list(amb[:2])}，且未点名具体度量", amb)

    # 层 3：取数 = 时间 / 数值 / 维度 / 排名，或点名了具体度量
    if sqlm:
        return Route("sql", f"问数：{list(sqlm[:3])}", sqlm)
    if spec:
        return Route("sql", f"点名了度量 {list(spec[:2])}，未问口径 → 要这个数", spec)

    # 层 4：兜底
    if len(sq) <= _LONG_SENTENCE:
        return Route("clarify", f"短句无时间、无具体度量、无谓词（{len(sq)} 字），先反问", ())
    return Route("sql", f"长句（{len(sq)} 字）信息不足，交下游闸门判", ())


def metric_vocab(schema: dict) -> list[str]:
    """从语义层取「度量指代」词表：指标中文名 + 别名 + 字段中文名。

    全部来自 `build/schema.json`，不手写——手写的那份会在加指标时漏掉，
    而漏掉的后果是「新指标的口径问题被判成取数」，用户拿到一个数而没拿到定义。
    """
    out: list[str] = []
    for m in schema.get("metrics") or []:
        for k in ("cn", "name"):
            v = str(m.get(k) or "").strip()
            if v:
                out.append(v)
        for a in m.get("aliases") or []:
            a = str(a).strip()
            if a:
                out.append(a)
    for t in schema.get("tables") or []:
        for c in t.get("columns") or []:
            v = str(c.get("cn") or "").strip()
            if v:
                out.append(v)
    return list(dict.fromkeys(out))
