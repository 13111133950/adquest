"""第三个出口：口径不明时**先反问一句**，而不是替用户挑一个口径就把数给出去。

为什么必须有这个出口（2026-12-14 实测）：
  系统原来只有「答 / 拒」两个出口。三条业务方原话（r20「昨天跑的量咋样」、
  r21「哪个包最亏」、r24「双十二那几天量怎么样」）**全部被硬答**，
  而且 r21 三次跑出三个不同的答案（一会儿按 `principle_id`、一会儿按 `game_id`）。
  拒答是承认不知道；硬答是假装知道——后者更难被发现，因为业务方拿到的是一个
  「看着挺精确的数」，会直接拿去用。

判据为什么不能交给模型：
  「要不要反问」是**产品行为**，不是文字生成。交给模型有两个后果：
  ① 概率模型决定确定性行为，同一句话今天问明天不问；
  ② 反问的代价是「这一轮没有数」，必须能测（误反问几条、该问没问几条），
     模型自己判的东西没法做反例表。
  所以这里是**确定性词表 + 槽位缺失**，与 `select` / `validate` 同一个原则。

每一条词表都必须说得出「两个以上可能指代」，否则那叫「我不知道」，不叫「歧义」：
  · 「量」→ 消耗 / 曝光 / 点击 / 激活（本层四个都算得出，语义层里都有指标）；
  · 「包」→ 游戏包（`game_id`）/ 投放单元（`group_id`），本层两个粒度都有；
  · 「亏」→ ROI（买变比，本层有）/ 毛利（本层**没有**，只有 ROI 能算）；
  · 「那几天 / 这几天」→ 边界由谁定？代码只认显式日期与自然周，不猜「大促那几天」。

什么时候**不问**（这一节和上面同等重要，误反问比误拒更烦：用户问得很清楚，被反问一句）：
  1. 问法里点名了已知度量（「昨天激活量咋样」里的「激活量」已经把「量」定死了）；
  2. 问法自带比较口径（「哪个昨天量最大」）：排名靠的是「比大小」，
     而「量」这个字在排名里只是占位。r30 实测：问清「量=激活量」之后，
     按游戏仍然不可达（借 `principle_id` join 会扇出），反问只多一轮、不解决问题——
     **问清就能答的才问，问清也答不了的在闸 0 / 拒答出口解决**；
  3. 时间已经能定位（显式区间 / 自然周 / 昨天 / 最近 N 天）——`timewin` 说了算。

已知代价（写在这里，避免以后被当成「漏了」）：判据 2 让「哪个包量最大」这类不反问；
它其实两种歧义都有（包 + 量），但「哪个包」那半边由 `entity` 词表管着，仍会命中。
真正漏的是「只有一个『量』且带排名」的问法，例如「昨天量最大的是哪个广告位」。

2026-12-14 第二批：业务方口述 10 条原话里，5 条被判错，**全是出口选错、0 条数错**——
  · 「跟上周比呢」「这个数不对吧」「怎么跟昨天差这么多」→ 4 条该反问却拒答（`followup`）；
  · 「打不正」→ 行话没进词表，能算的成了算不了（`jargon`）；
  · 「老链路」→ 拒答并猜成「委托人类型（直客/代理）」，方向都错了（`referent`）。
业务方拍板：三类**全部走反问 + 给默认口径**，不做多轮（多轮要改 `ask()` 入参与整套评测方式）。
副产物：`followup` 让「承接型追问」第一次有了确定性判据——此前这类句子只能靠模型自觉，
而模型对「跟上周比呢」的唯一合理反应就是拒答（它确实看不到上一句）。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .select import Selection, _strip_declared_names
from .timewin import DEFAULT_NOTE

# ---------------------------------------------------------------------------
# 词表。只收「本层有两个以上可能指代」的词，并对每个词写出可能指代来自哪里。
# ---------------------------------------------------------------------------

# 时间边界不明：要求「一段」，但没给边界，代码也不能猜（双十二是几号到大促算几天，
# 属于业务约定，不是日历常识）。
# 「这两天」不在表里——`timewin` 已把它定成 2 个分区（r07 确认过口径），那是明确的。
_WINDOW_WORDS = ("那几天", "这几天", "这些天", "那阵子", "这阵子", "这段时间", "前阵子", "最近一段时间")

# 指标不明：问「好不好 / 怎么样」，但没说要哪个度量。
_VAGUE_EVAL = ("咋样", "怎么样", "如何", "效果", "表现", "情况")
_BARE_QTY = "量"

# 排名/最值：自带比较口径，此时「量」只是占位，反问收益低于直接拒答或按要求排名（见模块头 2）。
_RANK_RE = re.compile(r"最[大小高低多少强弱长短快慢好坏]|排名|排行|前十|前\d+|top", re.I)

# 趋势词：「掉了吗 / 降了 / 涨了」问的是**变化**，光给一个绝对值答不了。
# r49「昨天量掉了吗」业务方 2026-12-15 拍板：反问「量指哪个」，默认跟前天比——
# 不是默认给「曝光量」的昨天数（那样答不出「掉没掉」）。
# 收紧到「变化动词 + 了/吗」，不认孤立的「比」（占比 / 买变比里太常见）。
_TREND_RE = re.compile(r"(掉|降|涨|跌|升|减少|增加|下滑|上升|下降)[了吗]|掉了多少|涨了多少")

# 「量」在业务口语里指哪几个口径。**顺序就是业务口语的常见度**，用来给选项排序：
# 「昨天跑的量咋样」里排在前面的应该是消耗 / 曝光，而不是检索碰巧先召回的「新增用户数」。
_QTY_CANON = ("投放消耗", "曝光量", "点击量", "激活量")
# 「量」不会指的是这些：钱（LTV / 金额 / 收入 / 成本）、比率、笔数、人均、留存。
# 2026-12-14 业务方拍板 P3：LTV 是钱不是量，反问选项里不许混进来。
_NOT_QTY = re.compile(r"LTV|金额|收入|成本|率|占比|比例|笔数|差异|基数|人均|千次|留存|天数")

# 承接型追问（P1，2026-12-14 业务方拍板走反问 + 默认口径）。
# 这四类句子的共同点：**它不是一句完整的问题，是接着上一句说的**——
# 「跟上周比呢」「这个数不对吧」「怎么跟昨天差这么多」，单看这一句，指标是没有的。
# 为什么不做多轮：题库 52 条全是单轮，做多轮等于另开一个阶段；
# 而反问的代价只有一轮，且能测（该问没问几条）。
#
# 每条 = (正则, 缺什么, 反问的后半句, 默认口径)。**默认口径逐条写，不共用模板**：
# 「跟上周比呢」的窗口会被 `timewin` 解析成**上周**，若拿窗口拼默认，
# 会说成「默认看上周的消耗」——而用户要的是本周 vs 上周比，方向正好反了。
_FOLLOW_PAT: tuple[tuple[re.Pattern, str, str, str], ...] = (
    (re.compile(r"^(那|那么)?(跟|和|与)[^，。；]{1,10}(比|相比)(呢|咋样|怎么样|如何|多少)?[？?]?$"),
     "比较口径说了，比的是哪个指标没说",
     "要跟上周比哪个数？",
     "默认按投放消耗比（上周 vs 上上周，两个完整自然周），并给出变化率"),
    (re.compile(r"^(那|那么)[^，。；]{1,10}(呢|咋样|怎么样)[？?]?$"),
     "只给了时间指代，没给指标",
     "只看哪个指标？",
     "默认按投放消耗给（时间窗按你说的那句算）"),
    (re.compile(r"这个数|这数|这个数据|数不对|数据不对|数是不是错"),
     "「这个数」指上一句的数，本系统看不到上一句",
     "是哪一天的哪个数？",
     "默认按最近 7 天投放消耗逐日重算、列出明细"),
    (re.compile(r"(怎么|为啥|为什么)[^，。；]{0,10}差(这么多|那多|很多)"),
     "「差这么多」没说要差哪个指标",
     "比的是哪个指标？",
     "默认按投放消耗比（昨天 vs 前天），并逐日列出"),
)
# 长度阀：超过这个长度就当成完整句交给模型。
# 「怎么跟昨天差这么多，是不是素材换了」这种带解释的长句，指标可能藏在后半句，
# 反问反而会打断一个已经说清楚的人——误反问比误拒更烦，宁可让模型去读。
_FOLLOW_MAX = 16

# 行话（P2，2026-12-14 业务方拍板走反问）。
# 判据是「这个词在本层能落到两个以上**算得出**的指标」，不是「能不能猜一个」：
# 只猜一个就答，猜错方向时业务方拿到的是一个看着精确的数，比拒答更难发现。
_JARGON = {
    "打不正": {
        "why": "投放效果不达标——是 ROI 不达标，还是成本超标",
        "options": ("买变比 / ROI（回收 ÷ 消耗，本层有）", "激活成本（消耗 ÷ 激活，本层有）"),
        "default": "「打不正」按 ROI（买变比 < 1）算",
    }
}

# 纯指代（P4，2026-12-14 业务方拍板走反问、且不再猜方向）。
# 原实现把它猜成「委托人类型（直客/代理）」——方向都不对，而猜错比不猜贵：
# 用户会以为系统真懂他的语境，然后拿着一份按直客/代理拆的表去开会。
_REFERENT = {
    "老链路": {
        "options": (
            "投放 / 归因链路（广告 → 曝光 → 点击 → 激活 → 回收；本层明细都在这条链上）",
            "结算链路（政策结算金额；本层有台账，但拆不到链路）",
            "变现链路（变现收入；本层有，但拆不到链路）",
        ),
        "default": "「老链路」按投放 / 归因链路理解 —— 本层能按链路看到明细的只有这一条",
    }
}
_REFERENT_VARIANTS = ("老链路", "旧链路")
# 出现这些词说明「链路」已经被说清（「老链路（投放归因）」），不用再问
_REFERENT_DISAMBIG = ("投放", "归因", "结算", "变现", "广告", "回传")

# 对象不明：一个词在本层对应两个可用的粒度，且问法里没点明是哪一个。
# 排除「包含 / 包括 / 包月 / 包裹 / 包邮」——「包」在中文里太容易是别的词的一部分。
_ENTITY = {
    "包": {
        "refute": re.compile(r"包(?!含|括|月|裹|邮|装|厢)"),
        "options": ("游戏包（按 game_id 看）", "投放单元（按投放单元 group_id 看）"),
        "default": "「包」按游戏包（game_id）看",
    }
}
# 出现这些词说明「包」已经被说清楚了（「游戏包」「单元」「媒体」…）
_ENTITY_DISAMBIG = ("游戏", "单元", "广告位", "媒体", "渠道", "政策", "行业", "委托人", "创意")

# 口径不明：这个词要一个「算法定义」，而本层只给得出其中一种。
_MEASURE = {
    "亏": {
        "options": ("ROI（买变比＝回收 ÷ 消耗，本层有）", "毛利（本层没有，只有 ROI 能算）"),
        "default": "「亏」按 ROI（买变比 < 1）算",
    }
}


@dataclass
class Hit:
    """一条歧义。`ask` 是一句给业务方的具体反问，`default` 是我默认会怎么答。"""

    slot: str          # followup | jargon | referent | window | metric | entity | measure
    word: str          # 命中的原话
    ask: str
    default: str
    options: tuple[str, ...] = ()
    # 点了也答不了的选项：本层算不出口径（「毛利」）、或本身还是歧义（「大促那几天」）。
    # 反问卡上这些只能显示成说明，**不能做成按钮**——按下去还是同一句反问，
    # 业务方会以为按钮是坏的（2026-12-15 做服务化时实测出来的）。
    dead: tuple[str, ...] = ()
    # 「就按默认」时补进问句的那句话。答案卡上写着「回『就按默认』我直接按这个出数」，
    # 那就必须真有一个能按的按钮——把这句话补在原问法后面重问即可（单轮，不是多轮）。
    # 空串表示这一槽位给不出可执行的默认（目前没有，留作以后）。
    accept: str = ""


@dataclass
class Clarify:
    hits: list[Hit] = field(default_factory=list)

    @property
    def need(self) -> bool:
        return bool(self.hits)

    def reason(self) -> str:
        """一句反问。两类以上歧义叠在一起时一并问——分开两次问就是两轮打扰。"""
        if not self.hits:
            return ""
        body = "；".join(h.ask for h in self.hits)
        lead = "先确认一句" if len(self.hits) == 1 else "先确认口径"
        return f"{lead}：{body}"

    def assume(self) -> list[str]:
        """默认口径。**必须给**：只反问不给默认，业务方还得自己想一句怎么问。

        过滤空串是因为 `Hit` 允许 default 为空（纯指代那类有时给不出默认），
        拼进卡片就成了「默认口径（…）：；…」这种半句话。
        """
        return [h.default for h in self.hits if h.default]

    def slots(self) -> list[dict]:
        """给下游（服务层 / 评测）的结构。`dead` 与 `options` 一一对应地标出能不能点。"""
        return [{"slot": h.slot, "word": h.word, "options": list(h.options),
                 "dead": list(h.dead), "accept": h.accept} for h in self.hits]

    def accepts(self) -> list[str]:
        """「就按默认」要补进问句的那几句。服务层据它生成 `accept_ask_back`。"""
        return [h.accept for h in self.hits if h.accept]


def _metric_options(sel: Selection | None, schema: dict) -> tuple[str, ...]:
    """「量」可能指哪几个度量——来自**本次选中的候选**，不写死文案。

    判据是「语义层里这一列有没有 `additive` 声明」，不是 `Unit.extra["additive"]`：
    后者对未声明的列默认 `True`（`units.py` 为了「没声明就当可加」才这么写），
    于是 `channel` / `game_type` 这些维度列会被当成「量」列进选项，
    给出「『量』指哪个：激活量、曝光量、渠道？」这种看着就不对的问句。

    2026-12-14 业务方拍板 P3 后加两道过滤：
      ① 钱和比率不算「量」——LTV / 金额 / 收入 / 成本 / 率 / 笔数 全剔掉
        （实测「量大不大」原来会给「发放笔数」，业务方看了只会觉得系统不懂行）；
      ② 按 `_QTY_CANON` 的业务常见度排序，不足 2 个从语义层补。
    补的前提是「本层真的算得出」（只从 `_QTY_CANON` 里挑语义层存在的），
    不是凭空造选项——反问给一个算不出的口径，等于问完还是答不了。
    """
    cols = {(t["name"], c["n"]): c for t in schema["tables"] for c in t["columns"]}
    out: list[str] = []
    for u in (sel.units if sel else []):
        if u.extra.get("exposure") == "restricted":
            continue
        if u.kind != "metric":
            decl = cols.get((u.table, u.name)) or {}
            if "additive" not in decl:
                continue  # 维度列（channel / game_type / 名称列）不是「量」
        if u.cn and u.cn not in out:
            out.append(u.cn)

    keep = [c for c in out if not _NOT_QTY.search(c)]
    if len(keep) < 2:
        # 候选里没有足够的「量」口径：补业务最常见的那几个，只补语义层真有的
        have = {m.get("cn", "") for m in schema.get("metrics") or []}
        for c in _QTY_CANON:
            if c in have and c not in keep:
                keep.append(c)
            if len(keep) >= 3:
                break
    if len(keep) < 2:
        return tuple(out[:4])  # 连补都补不出来，退回原候选，交给 askable 决定问不问

    def rank(c: str) -> int:
        return next((i for i, k in enumerate(_QTY_CANON) if k == c), 99)

    return tuple(sorted(keep, key=rank)[:4])


def _hit_followup(q: str, schema: dict) -> Hit | None:
    """承接型追问：句子本身不完整，指标得靠上一句。走反问 + 默认口径（P1=A）。

    **点名了指标就不是承接**：「跟上周比消耗差多少」「这个数不对吧，消耗是不是算错了」
    都是说清楚了的，反问只会打断人——所以先抹掉度量名，抹掉了就不问。
    """
    sq = re.sub(r"\s+", "", q)
    if len(sq) > _FOLLOW_MAX:
        return None
    if _strip_declared_names(sq, schema) != sq:
        return None
    why, tail, default = "", "", ""
    for pat, w, t, d in _FOLLOW_PAT:
        if pat.search(sq):
            why, tail, default = w, t, d
            break
    if not why:
        return None
    return Hit(
        slot="followup",
        word=sq[:8],
        ask=f"这句是接着上一句说的，{why}——{tail}",
        default=default,
        options=("投放消耗", "曝光量", "激活量"),
        accept="投放消耗",
    )


# 对账式质疑的**判据**留在这里，**出口**在 refuse.py（2026-12-15 业务方拍板）。
# 曾经把它判成反问（「对的是哪个数？」），业务方否了：BI 侧的数根本不在本层，
# 问清对哪个也核不了——这不是「没说清」，是「给不了」，正确出口是拒答 + 替代口径。
# 判据只留一份：refuse.external_dispute_advice 调 is_external_dispute，两处不会各写一遍正则。
EXTERNAL_DISPUTE_RE = re.compile(r"(跟|和|与|比)[^，。；]{0,12}(不一致|对不上|不一样|不符|不匹配)")


def is_external_dispute(q: str, schema: dict) -> bool:
    """是不是「拿外面的数来对账」：带对照方、没点名本层指标、句子短。

    带对照方是为了不认孤立的「不一致」（「哪些包的数据不一致」是要清单）；
    先抹掉已点名指标是为了不误伤「这周消耗和上周不一致」——那句话在本层能重算，
    不是要 BI 的数。两个反例都在 `test_refuse` 里守着。
    """
    sq = re.sub(r"\s+", "", q or "")
    if len(sq) > _FOLLOW_MAX or not EXTERNAL_DISPUTE_RE.search(sq):
        return False
    return _strip_declared_names(sq, schema) == sq


def _hit_jargon(q: str, schema: dict) -> Hit | None:
    """行话：一个词能落到两个以上算得出的指标（P2=B，反问答，不硬猜）。

    同行话 + 已经把指标说了（「打不正的话 ROI 多少」）→ 不问，直接答。
    """
    if _strip_declared_names(q, schema) != q:
        return None
    for word, spec in _JARGON.items():
        if word not in q:
            continue
        return Hit(
            slot="jargon",
            word=word,
            ask=f"「{word}」{spec['why']}——看哪个？",
            default=spec["default"],
            options=spec["options"],
            accept="买变比 / ROI",
        )
    return None


def _hit_referent(q: str) -> Hit | None:
    """纯指代：这个词在本层指哪条链路 / 哪件事，只有问的人知道（P4=A，反问且不再猜）。"""
    for word in _REFERENT_VARIANTS:
        if word not in q:
            continue
        if any(d in q for d in _REFERENT_DISAMBIG):
            continue  # 「老链路（投放归因）」已经说清了
        spec = _REFERENT["老链路"]
        return Hit(
            slot="referent",
            word=word,
            ask=f"「{word}」指哪条链路？",
            default=spec["default"],
            options=spec["options"],
            accept="投放 / 归因链路",
        )
    return None


def _hit_window(q: str, window: dict) -> Hit | None:
    word = next((w for w in _WINDOW_WORDS if w in q), "")
    if not word:
        return None
    # 代码只认显式日期 / 自然周 / 昨天 / 最近 N 天；走到「默认」就说明这句话没给边界。
    if str(window.get("note") or "") != DEFAULT_NOTE:
        return None
    return Hit(
        slot="window",
        word=word,
        ask=f"「{word}」是哪几天（给个起止日期）？",
        default=f"默认按最近 7 天（{window.get('start')}–{window.get('end')}），边界写进口径说明",
        options=("双十二当天", "大促那几天", "最近 7 天"),
        # 「大促那几天」不是答案，是同一个问题的另一种说法：点了等于再问一遍。
        dead=("大促那几天",),
        accept="最近 7 天",
    )


def _hit_metric(q: str, sel: Selection | None, schema: dict, window: dict | None = None) -> Hit | None:
    if _RANK_RE.search(q):
        return None
    stripped = _strip_declared_names(q, schema)
    if stripped != q:
        return None  # 点名了已知度量，「量」不再是歧义
    word = _BARE_QTY if _BARE_QTY in q else next((w for w in _VAGUE_EVAL if w in q), "")
    if not word:
        return None
    opts = _metric_options(sel, schema)
    if not opts:
        return None  # 连候选都没有，问出来也是空问题
    # 趋势问法 + 单日窗口：默认口径必须带「跟前天比」，且 accept 要真能触发 compare_window。
    # 否则卡上写「默认按曝光量给」、业务方点了「就按默认」拿到的却是昨天的绝对值——
    # 「掉了吗」问的是变化，绝对值答不了（r49，2026-12-15 业务方拍板）。
    trend = bool(_TREND_RE.search(q)) and bool(window) and int(window.get("days") or 0) == 1
    if trend:
        default = (f"「{word}」默认按「{opts[0]}」给，并跟前天比"
                   f"（本期 {window['start']} vs 上期前一天，看变化率）")
        # accept 不写「跟前天比」：resolve_window 的相对单日把「前天」优先于「昨天」，
        # 补进去会把本期偷换成前天（20261210）、上期再退一天，SQL 变 dt 颠倒被 R6 拦。
        # 「跟前一天比」同样命中 _COMPARE_RE（跟…比），但不含「前天」字面，本期仍是昨天。
        accept = f"{opts[0]}，跟前一天比"
    else:
        # 默认只给**一个**口径：旧版把前两个拼成「投放消耗+曝光量」，
        # 那是两个不同量纲的数相加，业务方照着念会得到一个没意义的和。
        default = f"「{word}」默认按「{opts[0]}」给（要别的说一声）"
        accept = opts[0]
    return Hit(
        slot="metric",
        word=word,
        ask=f"「{word}」指哪个：{'、'.join(opts)}？",
        default=default,
        options=opts,
        accept=accept,
    )


def _hit_entity(q: str) -> Hit | None:
    for word, spec in _ENTITY.items():
        if not spec["refute"].search(q):
            continue
        if any(d in q for d in _ENTITY_DISAMBIG):
            continue  # 「游戏包」「包在哪个单元」已经说清了
        return Hit(
            slot="entity",
            word=word,
            ask=f"「{word}」指 {'还是'.join(s.split('（')[0] for s in spec['options'])}？",
            default=spec["default"],
            options=spec["options"],
            accept=spec["options"][0].split("（")[0].strip(),
        )
    return None


def _hit_measure(q: str, schema: dict) -> Hit | None:
    """口径不明。「亏」在本层只能按 ROI 算，但要问清——业务方说的「亏」可能是毛利。

    说了指标就不问（2026-12-15 补）：`_hit_measure` 原来只看「亏」在不在句子里，
    于是「哪个包最亏；按 ROI 看」还会被再问一次「『亏』按 ROI 算吗」——
    反问卡上点一下选项本该消解这个槽位，点完还在问，等于按钮是坏的。
    """
    if _strip_declared_names(q, schema) != q:
        return None
    for word, spec in _MEASURE.items():
        if word not in q:
            continue
        return Hit(
            slot="measure",
            word=word,
            ask=f"「{word}」按 {spec['options'][0].split('（')[0]} 算吗（{spec['options'][1].split('（')[0]}口径本层没有）？",
            default=spec["default"],
            options=spec["options"],
            # 选「毛利」在本层无路可走：点了还是同一句反问，只能当说明摆着。
            dead=(spec["options"][1],),
            accept=spec["options"][0].split("（")[0].strip(),
        )
    return None


def askable(h: Hit | None) -> bool:
    """一条反问能不能问出口：必须说得出**两个以上**可能指代。

    这不是格式检查，是这个出口的存在理由——只有一个选项的「歧义」不是歧义，
    是把「我不知道」包装成「你说清楚点」。2026-12-14 管道测试实测：
    「最近跑得咋样」被反问成「『咋样』指哪个：买变比 / ROI？」，
    那个斜杠就是同一个指标的两个叫法，用户没有第二个选项可挑；
    这种问句比不问更伤——他答不上来，还得怀疑是不是自己没说清。
    """
    return h is not None and len(h.options) >= 2


def detect(question: str, sel: Selection | None, schema: dict, window: dict) -> Clarify:
    """问法 + 已选候选 + 已解析窗口 → 要不要先问一句。

    顺序固定，只影响反问的先后，不影响是否命中。**承接型追问排在最前**：
    一句「跟上周比呢」连指标都没有，先判「量 / 包 / 亏」是没意义的——
    先问的应该是「你到底在说什么」，而不是「你说的量指哪个」。
    """
    q = (question or "").strip()
    if not q:
        return Clarify()
    hits = [h for h in (_hit_window(q, window),
                        _hit_followup(q, schema), _hit_jargon(q, schema),
                        _hit_referent(q), _hit_metric(q, sel, schema, window),
                        _hit_entity(q), _hit_measure(q, schema)) if askable(h)]
    return Clarify(hits=hits)
