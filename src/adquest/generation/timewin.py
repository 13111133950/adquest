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


def data_as_of(con, table: str = DEFAULT_FACT_TABLE) -> str:
    """库里最大分区（快照日）。表不存在或为空即失败——不能静默退回当天。"""
    row = con.execute(f"select max(dt) from {table}").fetchone()
    if not row or not row[0]:
        raise SystemExit(f"{table} 无分区数据，无法确定快照日；先跑 scripts/gen_data.py + load.py")
    return str(row[0])


def shift(dt: str, days: int) -> str:
    """在 yyyyMMdd 上做偏移。参数为负表示往前。"""
    return (datetime.strptime(dt, DT_FMT) + timedelta(days=days)).strftime(DT_FMT)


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
    if "昨天" in q:
        return 1, "昨天"
    if "今天" in q or "当天" in q:
        return 1, "当天"
    if "上周" in q or "本周" in q:
        return 7, "按 7 天近似（未做自然周对齐）"
    return default, "问法未指定，默认最近 7 天"
