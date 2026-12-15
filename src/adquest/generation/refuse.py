"""被拦下之后怎么说话：把 `invalid` 翻译成业务方听得懂的「答不了 + 可以这样问」。

为什么要单独一层：**拦住假数 ≠ 说得清为什么**。阶段 4 的 r30 三次都停在 `invalid`
（R12 拦下了扇出，修复两轮也没改对），对业务方来说那等于「系统出错」——
而正确答案是「按游戏看激活量做不到，只能按行业 / 按委托人」。
守卫挡住了错数，但没把结论交出去，等于把问题退回给提问的人。

红线（这一条比什么都重要）：**只有「数仓给不了」才能说答不了。**
  · 结构不可达（R11 连接键 / R12 扇出）：这个粒度在库里不存在，换任何写法都出不来；
  · 口径不可得（R7 去重列跨天相加 / R10 按天汇总再相加 / R13 滚动列跨天聚合）：
    要的是累计去重或滚动合计，本层没有用户级明细支撑，或被语义层禁止。
其余（R1–R6 / R8 / R9 / R14）都是**模型写错了**，改得动——把它们说成「数据没有」是撒谎，
而且会让缺陷永远留在池子里（业务方下次还会问同一个问题，系统下次还会答错）。

替代口径从**语义层**推，不写死文案：维表的其他主键列 + `grain_cn` 就是「还能按什么看」，
和 `select.blocked_advice` 同一个来源。加一张维表就多一条可选口径，不用改这个文件。
"""

from __future__ import annotations

import re

from . import clarify
from .select import blocked_advice, grain_cn

# 结构不可达：键/基数不成立，换写法也出不来
STRUCTURAL = frozenset({"R11_JOIN_KEY", "R12_JOIN_FANOUT"})
# 口径不可得：语义层或数据粒度不给这种聚合
UNAVAILABLE = frozenset({"R7_ADDITIVE", "R10_DEDUP_ACCUM", "R13_ROLLING_SUM"})
CONVERTIBLE = STRUCTURAL | UNAVAILABLE

_LEAD = {
    "structural": "这个粒度在数仓里不存在",
    "unavailable": "这个口径在数仓里算不出来",
}

# 「（改法：…）」「（r30 真库实测…）」这类内部标记是给开发者看的，不给业务方。
_META_PAREN = re.compile(r"（[^）]*(?:改法|r\d\d|真库实测|见坑)[^）]*）")


def _clean(text: str, limit: int = 120) -> str:
    """去掉内部标记与多余空白，截到一句话的长度。"""
    s = _META_PAREN.sub("", text or "")
    s = " ".join(s.split())
    # 原文里的换行被折成空格后，中文标点后面会多一个空格（「上， 再按」）——给业务方看的字不该这样
    s = re.sub(r"([，。；：、])\s+", r"\1", s)
    s = s.strip("，；。 ")
    if len(s) > limit:
        cut = max(s.rfind("；", 0, limit), s.rfind("，", 0, limit))
        s = s[: cut if cut > 40 else limit].rstrip("，；") + "…"
    return s


def _dims_of(schema: dict, tables: list[str], ban: set[str]) -> list[str]:
    """这些表上还能按哪些维度看（维表主键列 + 粒度中文名），按业务习惯排序。"""
    if not schema.get("tables"):
        return []
    cn = grain_cn(schema)
    order = ["principle", "industry", "game", "ad_pos", "ad", "group", "policy"]
    out: list[str] = []
    for name in tables:
        t = next((x for x in schema["tables"] if x["name"] == name), None)
        if t is None:
            continue
        for c in t["columns"]:
            n = str(c["n"])
            if not n.endswith("_id") or n in ban:
                continue
            g = n[:-3]
            if g in cn and cn[g] not in out:
                out.append(cn[g])
    return sorted(out, key=lambda d: next((i for i, k in enumerate(order) if cn.get(k) == d), 99))


def _alts(schema: dict, left: str, right: str) -> list[str]:
    """不可达时「还能按什么看」：右维表的上层键 + 左事实表已有的维度。

    右表 = 连不上的那张维表（例如 `dim_game_df`）：它自己的主键就是不可达的维度，要排除；
    它的 `principle_id` 是上层键，通常正是该退到的粒度。
    左表 = 明细表，它的 `industry_id` 这类列说明这条线上还有别的轴可走。
    """
    tabs = schema.get("tables") or []
    g = str((next((x for x in tabs if x["name"] == right), {}) or {}).get("grain") or "")
    ban = {right}
    if g.endswith("_id"):
        ban.add(g)
    return _dims_of(schema, [right, left], ban)


def _suggest(schema: dict, codes: set[str], pairs: list[tuple[str, str]], sel=None) -> list[str]:
    out: list[str] = []
    for left, right in pairs:
        alts = _alts(schema, left or "", right or "")
        if len(alts) >= 2:
            out.append(f"改成按「{alts[0]}」或「{alts[1]}」看 —— 同一批指标在这两个维度上有数")
        elif alts:
            out.append(f"改成按「{alts[0]}」看 —— 这个维度上这批指标有数")
        elif right:
            out.append(f"「{right}」这层没有可替代的更高维度，需要补维表或明细")
    if codes & {"R7_ADDITIVE", "R10_DEDUP_ACCUM"}:
        out.append("改成日均 —— 先按天汇总、再按天数平均，等于放弃「跨天累计去重」这一步")
    if "R13_ROLLING_SUM" in codes:
        out.append("取最新一天的值 —— 滚动累计本来就是「截至当天」的口径，不能再跨天相加")
    # 槽位层面的建议（退粒度 / 换指标）如果已经算出过，一并给——两条来源，去重后合并
    if sel is not None:
        try:
            out += list(blocked_advice(sel, schema))
        except Exception:  # noqa: BLE001  话术失败不该把答案搞崩
            pass
    return list(dict.fromkeys(o for o in out if o))


def from_violations(violations, sel=None, schema=None) -> tuple[str, list[str]] | None:
    """可拒答则返回 (reason, suggest)；是「模型写错了」就返回 None（继续报 invalid）。

    `violations` 收 `Violation` 对象（带 hint/pair），也容忍纯字符串（老调用点 / 测试桩）——
    字符串分支只能读 msg，拿不到 pair，替代口径会退化，但不会崩。
    """
    if not violations:
        return None

    objs = [v for v in violations if hasattr(v, "code")]
    codes = {str(getattr(v, "code", "")) for v in objs} if objs else set()
    if not objs:  # 纯字符串：从 `[CODE] msg` 里取码
        m = [re.match(r"\[(\w+)\]\s*(.*)", str(v)) for v in violations]
        codes = {x.group(1) for x in m if x}
        msgs = [x.group(2) for x in m if x]
        hints, pairs = msgs, []
    else:
        chosen = [v for v in objs if v.code in CONVERTIBLE]
        if not chosen:
            return None
        hints = [str(getattr(v, "hint", "") or v.msg) for v in chosen]
        pairs = [tuple(getattr(v, "pair", ()) or ()) for v in chosen if getattr(v, "pair", None)]
        codes = {v.code for v in chosen}

    kind = "structural" if codes & STRUCTURAL else "unavailable"
    body = _clean(hints[0] if hints else "")
    reason = f"{_LEAD[kind]}：{body}" if body else _LEAD[kind]
    left_right = [(str(a or ""), str(b or "")) for a, b in pairs]
    return reason, _suggest(schema or {}, codes, left_right, sel)


# 对账式质疑（2026-12-15 业务方拍板：拒答，不是反问）。
# 「和 BI 跟我说的不一致」——BI 侧的数与口径都不在本层，问清对哪个数也核不了，
# 属「给不了」。话术必须自己说清这一点，**不许**让模型回「请提供 principle_id」：
# 那是把系统视角的要求推给业务方，业务方只会说「g1 那个包」，不知道 ID 是什么（坑 55）。
_EXTERNAL_REASON = (
    "本层只有投放侧的数据，BI 那边的数与口径不在这里，没法核对差异；"
    "可以按本层口径重算一版供你对照，归因窗口与分母口径会一并标出"
)
_EXTERNAL_SUGGEST = (
    "最近7天投放消耗是多少",
    "最近7天买变比 ROI 是多少",
    "最近7天合计 LTV 是多少",
)


def external_dispute_advice(q: str, schema: dict) -> tuple[str, list[str]] | None:
    """对账式质疑命中时，返回**固定**拒答话术 + 三条可算的替代问法。

    只给「本层能算」的三件套：反问一个本层算不出的口径，等于把问题原样退回。
    判据在 `clarify.is_external_dispute`（只此一份），两处不会各自漂移。
    """
    if not clarify.is_external_dispute(q, schema or {}):
        return None
    return _EXTERNAL_REASON, list(_EXTERNAL_SUGGEST)
