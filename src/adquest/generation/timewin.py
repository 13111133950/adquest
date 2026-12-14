"""时间边界：由代码算成 yyyyMMdd，模型不碰日期。

三条硬约定（HANDOFF 第 7 条）：
  1. `dt` 是 8 位字符串，多天数据同表存放，日期先后靠字典序；
  2. 「最近 N 天」由**代码**算成起止 `yyyyMMdd` 再拼进 SQL —— 模型算日期会错，
     而且错得很像对的（差一天、跨月、闰年都不报错，只是数不对）；
  3. 基准日是**数据快照日** `max(dt)`，不是系统当天。

第 3 条是踩过的坑：合成数据 20260527–20261212，若以 `today()` 为基准，
12-13 之后所有「最近 7 天」都落在空分区上，表现是「模型写不出数」，
实际是锚点漂了。演示与评测必须锚在快照日上，并在答案卡里写明「截至 20261212」。
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta

DT_FMT = "%Y%m%d"

# 数据快照日的取值来源：主事实表的分区上界。换库时改这里一个地方。
DEFAULT_FACT_TABLE = "adadm.mid_buy_convert_1d"

CN_NUM = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7,
          "八": 8, "九": 9, "十": 10}

DEFAULT_WINDOW_DAYS = 7

# 「这句话没给时间边界」的唯一标记。`clarify` 拿它判「时间是否是猜的」——
# 这个字符串是两个模块的契约，不要各写一份字面量（改一处、另一处就悄悄失效）。
DEFAULT_NOTE = "问法未指定，默认最近 7 天"


def data_as_of(con, table: str = DEFAULT_FACT_TABLE) -> str:
    """库里最大分区（快照日）。表不存在或为空即失败——不能静默退回当天。"""
    row = con.execute(f"select max(dt) from {table}").fetchone()
    if not row or not row[0]:
        raise SystemExit(f"{table} 无分区数据，无法确定快照日；先跑 scripts/gen_data.py + load.py")
    return str(row[0])


def shift(dt: str, days: int) -> str:
    """在 yyyyMMdd 上做偏移。参数为负表示往前。"""
    return (datetime.strptime(dt, DT_FMT) + timedelta(days=days)).strftime(DT_FMT)


def system_today() -> str:
    """系统当天（yyyyMMdd）。**整个仓库只在这里读时钟**——别处一律用参数传。

    读时钟的地方多一处，「同一条题今天答、明天拒」就没人说得清是谁干的；
    评测要复现某一天的行为，也只改这一个入参。
    """
    return datetime.now().strftime(DT_FMT)


def asks_today(question: str) -> bool:
    """问法是不是在问「今天」。显式日期不算——「12月12号当天」已经把哪一天写死了。"""
    q = question or ""
    if re.search(r"\d{8}", q) or re.search(r"\d{1,2}\s*月\s*\d{1,2}\s*[号日]", q):
        return False
    return bool(re.search(r"今天|今日|当天", q))


def stale_today(question: str, as_of: str, today: str | None = None) -> str | None:
    """问「今天」但数据没到今天 → 返回拒答理由；否则 None。

    为什么不能把它安到快照日上：快照日和用户口中的「今天」是两个日期（20261212 vs 20261214）。
    安过去等于替业务方把「今天」偷换成「上周五」——数看着精确、口径是错的，
    而且他没有任何线索能发现（答案卡上那行「窗口 20261212~20261212」没人会去对照日历）。
    2026-12-14 由业务方拍板：这种情况**拒答**，不要偷换。

    数据追平那天（as_of >= today）这条自然不触发，不用改代码，也不用改题。
    """
    if not asks_today(question):
        return None
    t = today or system_today()
    if as_of >= t:
        return None
    return f"今天（{t}）的数据还没到，库里最新只到 {as_of}"


def window(as_of: str, days: int) -> tuple[str, str]:
    """最近 N 天（含快照日当天）的起止。days=7 → 前 6 天到快照日，共 7 个分区。"""
    if days < 1:
        raise ValueError(f"窗口天数必须 ≥1，收到 {days}")
    return shift(as_of, -(days - 1)), as_of


def dt_filter(as_of: str, days: int, col: str = "dt") -> str:
    """拼好的分区谓词，直接粘进 where。"""
    start, end = window(as_of, days)
    return f"{col} between '{start}' and '{end}'"


def parse_window_days(question: str, default: int = DEFAULT_WINDOW_DAYS) -> tuple[int, str]:
    """从问法里读窗口，读不到就用默认 7 天（并把「默认」作为口径说明返回）。

    只做识别不做推断：支持「最近/近 N 天」「N 日」「昨天 / 今天 / 当天」。
    不认的东西宁可回默认，也不要猜「上个月」这种需要日历的表述——
    猜错的那一天是最难发现的错。
    """
    q = question or ""
    m = re.search(r"(\d+)\s*(?:天|日)", q)
    if m:
        return int(m.group(1)), "问法显式指定"
    m = re.search(r"(?:最近|近|过去)\s*([一二两三四五六七八九十])\s*(?:天|日)", q)
    if m:
        return CN_NUM.get(m.group(1), default), "问法显式指定（中文数字）"
    # 口语里的「一周 / 这两天」：# 2026-12-14 补。原来「最近一周」落到默认 7 天是靠巧合、
    # 「这两天」落到 7 天则是错答（r07 的口径是昨天+前天，共 2 个分区）。
    if re.search(r"(?:一|1)\s*个?\s*(?:周|星期)", q):
        return 7, "一周"
    if re.search(r"(?:两|二|2)\s*个?\s*(?:周|星期)", q):
        return 14, "两周"
    if "这两天" in q or re.search(r"(?:最近|近)\s*两\s*天", q):
        return 2, "这两天"
    if "昨天" in q:
        return 1, "昨天"
    if "今天" in q or "当天" in q:
        return 1, "当天"
    if "上周" in q or "本周" in q:
        return 7, "按 7 天近似（未做自然周对齐）"
    return default, DEFAULT_NOTE


# ---------------------------------------------------------------------------
# 2026-12-14：自然周与显式区间。
# 之前「上周」被当成「近 7 天」（`parse_window_days` 明说「未做自然周对齐」），
# 对业务方是**另一个答案**：上周=上周一~上周日，近 7 天=快照日往前数 7 天，两者能差出两天数据。
# 「前天到昨天」同理：代码只认「昨天」的单日，2 天区间靠模型自己补日期——模型补日期是禁区（纪律 3）。
# ---------------------------------------------------------------------------

_REL_DAY = {"前天": -2, "昨天": -1, "今天": 0, "当天": 0, "今日": 0}


def week_span(as_of: str, offset_weeks: int = 0) -> tuple[str, str]:
    """as_of 所在自然周（周一~周日）的起止；offset_weeks=-1 即上一周。

    周一为一周之始（国内业务口径），不是 Sunday-first——差一天在周报上就是两个数。
    """
    d = datetime.strptime(as_of, DT_FMT)
    monday = d - timedelta(days=d.weekday()) + timedelta(weeks=offset_weeks)
    return monday.strftime(DT_FMT), (monday + timedelta(days=6)).strftime(DT_FMT)


def _parse_day(txt: str, as_of: str) -> str | None:
    """解析单个日期片段；认不出返回 None（宁可回默认，也不猜）。"""
    t = (txt or "").strip().strip("，,。 ")
    for word, off in _REL_DAY.items():
        if word in t:
            return shift(as_of, off)
    m = re.fullmatch(r"(\d{4})(\d{2})(\d{2})", t)
    if m:
        return t
    m = re.search(r"(\d{1,2})\s*月\s*(\d{1,2})\s*[号日]?", t)
    if m:
        year = as_of[:4]
        return f"{year}{int(m.group(1)):02d}{int(m.group(2)):02d}"
    return None


_RANGE_RE = re.compile(r"(.{1,12}?)\s*(?:到|至|~|—)\s*(.{1,12})")


def resolve_window(question: str, as_of: str, default: int = DEFAULT_WINDOW_DAYS) -> tuple[str, str, int, str]:
    """问法 → (start, end, days, note)。这是**唯一**的窗口来源，模型不碰日期。

    优先级：显式区间 > 自然周（上周/本周）> 单日（昨天/今天）> 最近 N 天 > 默认 7 天。
    每一步认不出就往下走，最后回默认——**不猜**「上个月」「双十二那几天」这种要日历/业务知识的表述，
    猜错的那一天是最难发现的错（宁可给默认并在 note 里说明）。
    """
    q = (question or "").strip()

    # 1) 显式区间：「前天到昨天」「12月9号到12月12号」
    m = _RANGE_RE.search(q)
    if m and "上周" not in q and "本周" not in q:
        s, e = _parse_day(m.group(1), as_of), _parse_day(m.group(2), as_of)
        if s and e and s <= e:
            d0 = datetime.strptime(s, DT_FMT)
            d1 = datetime.strptime(e, DT_FMT)
            return s, e, (d1 - d0).days + 1, "问法显式区间"

    # 2) 自然周
    if "上周" in q:
        s, e = week_span(as_of, -1)
        return s, e, 7, "上周＝上一自然周（周一–周日）"
    if "本周" in q or "这周" in q:
        s, _ = week_span(as_of, 0)
        d0 = datetime.strptime(s, DT_FMT)
        d1 = datetime.strptime(as_of, DT_FMT)
        return s, as_of, (d1 - d0).days + 1, "本周＝本周一至快照日"

    # 3) 显式单日：「12月12号当天」「20261212 那天」
    m_day = re.search(r"\d{8}", q) or re.search(r"\d{1,2}\s*月\s*\d{1,2}\s*[号日]", q)
    if m_day:
        d = _parse_day(m_day.group(0), as_of)
        if d:
            return d, d, 1, "问法显式日期"

    # 4) 相对单日
    if "前天" in q:
        d = shift(as_of, -2)
        return d, d, 1, "前天"
    if "昨天" in q:
        d = shift(as_of, -1)
        return d, d, 1, "昨天"
    if "今天" in q or "当天" in q or "今日" in q:
        # 只有数据已追平今天（as_of == today）才走得到这里；否则 pipeline 的闸 -1 先拒了。
        # 见 stale_today：偷换日期比拒答危险得多。
        return as_of, as_of, 1, "当天（快照日）"

    # 5) 最近 N 天
    days, note = parse_window_days(question, default)
    if note.startswith("按 7 天近似"):
        days, note = default, DEFAULT_NOTE
    start, end = window(as_of, days)
    return start, end, days, note


# ---------------------------------------------------------------------------
# 对比类问法（2026-12-15 阶段 7 加）
# ---------------------------------------------------------------------------

# 「跟上周比呢」「比昨天差多少」「环比」「同比」——这类问法要**两段**日期。
# 为什么必须由代码给：窗口只解析出一段（问的是「上周」），另一段（拿什么比）
# 模型只能自己推。实测（2026-12-15，服务化联调）它把窗口那段标成了「本周」，
# 于是「11-30~12-06」被叫作本周、「11-23~11-29」被叫成上周——数没错、口径错位一周，
# 而口径错位正是业务方看不出来、会直接拿去开会的那种错。
#
# 词表必须收紧：单个「比」在中文里太常见（占比 / 比例 / 买变比 / 对比率），
# 误判的代价是往 prompt 里塞一段没人要的日期，模型可能真的多算一段。
_COMPARE_RE = re.compile(
    r"环比|同比|对比|(?:跟|和|与)[^，。；]{0,8}(?:比|相比)"
    r"|比(?:上周|本周|昨天|前天|上个月|上月|去年|同期)"
    r"|差(?:多少|这么多|那多|很多)"
)


def compare_window(question: str, start: str, end: str, days: int) -> dict | None:
    """对比问法 → 上一段等长区间。不是对比问法返回 None（不硬塞）。

    「上一段」的定义：紧挨着本期、等长。上周 → 上上周；昨天 → 前天；
    最近 7 天 → 前 7 天。**不按自然周对齐**：本周是残周（周一到快照日），
    拿残周比完整周会得出「下降」的假结论，而这比不对比更糟。
    """
    if not _COMPARE_RE.search(question or ""):
        return None
    prev_end = shift(start, -1)
    prev_start = shift(prev_end, -(max(1, days) - 1))
    return {"start": start, "end": end, "days": days,
            "prev_start": prev_start, "prev_end": prev_end}
