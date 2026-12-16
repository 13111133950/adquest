"""口径出口：把「要一个说法」的问题变成一张答案卡。

三条出口里的第二条（另两条是 `sql` 出数、`clarify` 反问）。分流判成 caliber 之后
就走到这里。设计上有三个刻意的选择：

**一、答案从语义层派生，不从文档召回。**
`corpus/` 里只有政策 / 流程 / FAQ（由 `scripts/gen_caliber.py` 断言守卫）。
如果口径也去 corpus 里检索，同一个口径就有了两个来源，改一处不改另一处，
命中哪份看排序，且不会报错——这正是合并项目二时最初要防的事。
所以这里的正文只有 `build/caliber.json` 一个来源。

**二、按 kind 组答，不是把整段正文倒出来。**
业务方问「能不能跨天加」，最没用的回答是把定义、维度、窗口、限制全贴一遍——
他得自己从里面找出那一句。四种 kind 各自只答自己那一节：
  formula  → 定义 + 来源表
  additive → 能不能加（这一节答错代价最大：算出来的数是错的，但不会报错）
  grain    → 能按什么拆
  window   → 时间窗口语义
  caveat   → 限制
答应但答偏（问能不能加、答怎么算）在评测里算失败，因为业务方拿不到他要的那一句。

**三、不确定的事必须说不确定。**
口径未形式化（`formal: false`）、第二时间轴默认值待确认（`default_filters: "none"`）
这两类，正确答法是**指出缺什么**，不是给一个「看起来能算」的答案。
宁可让业务方多问一句，也不能让他拿一个没根据的口径去算数。

检索复用取数那条链路的同一批单元（`units.build_units`），不另建索引：
同一个「激活率」在两条路上必须落到同一个 id，否则分流对了也只是把错分给了另一条路。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from ..retrieval.bm25 import BM25
from ..retrieval.units import build_units

# 各 kind 对应的答案开头：先说这一节是什么，再给内容。
# 不写「根据语义层……」这类话——业务方不关心数据从哪来，只关心结论。
_LEAD = {
    "formula": "**怎么算**",
    "additive": "**能不能加**",
    "grain": "**能按什么拆**",
    "window": "**时间窗口**",
    "caveat": "**要注意的地方**",
}

_SECTION_RE = {
    "formula": re.compile(r"\*\*定义\*\*：(.+?)(?:\n\n|\Z)", re.S),
    "additive": re.compile(r"\*\*能不能加\*\*：(.+?)(?:\n\n|\Z)", re.S),
    "grain": re.compile(r"\*\*能按什么拆\*\*：(.+?)(?:\n\n|\Z)", re.S),
    "window": re.compile(r"\*\*时间窗口\*\*：(.+?)(?:\n\n|\Z)", re.S),
    "caveat": re.compile(r"\*\*限制\*\*：\n((?:- .+\n?)+)", re.S),
}


@dataclass
class Answer:
    text: str
    metric: str | None      # 判定为本体的指标名
    kind: str
    why: str                # 为什么选它，进 trace
    card: dict | None = None


def _sections(text: str) -> dict[str, str]:
    """把一份口径正文按小节切开。切不开就返回空，由调用方降级成整段。"""
    out: dict[str, str] = {}
    for k, rx in _SECTION_RE.items():
        m = rx.search(text)
        if m:
            out[k] = m.group(1).strip()
    return out


def _source_line(text: str) -> str:
    """来源表那一行（`来源表：...`）。答公式时业务方需要知道去哪儿取。"""
    m = re.search(r"来源表：(.+)", text)
    return m.group(1).strip() if m else ""


def _name_hits(query: str, m: dict) -> tuple[int, int]:
    """问题里点名的这个指标，占了多少「名字命中」。

    返回 (最长命中长度, 命中个数)。**长度**才是判据，不是次数：
    「消耗」问句里点的是 2 个字的名字；`achieve_rate` 的公式 `实际消耗 / 政策目标消耗`
    里「消耗」出现两次，但那是公式的组成部分，不是在给指标起名。
    BM25 分不出这两者（都算词频），所以口径链路必须自己加这一层。

    这一层不做成通用检索改进，只加在口径出口：取数链路问的是「这个字段能不能写」，
    公式里出现列名正是它该命中的信号；两条路的正确行为不同，不该共用一套打分。
    """
    q = str(query or "").lower()
    names = [str(m.get("cn") or "")] + [str(a) for a in (m.get("aliases") or [])]
    best_len = 0
    cnt = 0
    for n in names:
        nl = n.lower()
        if not nl or nl not in q:
            continue
        cnt += 1
        best_len = max(best_len, len(nl))
    return best_len, cnt


def _rank(query: str, metric_units, bm: BM25, caliber: dict, k: int) -> list[tuple[str, str, str, float]]:
    """BM25 候选 + 名字命中加权，返回 [(name, cn, text, score)]。

    加权规则（刻意简单，可解释）：
      名字命中的**长度**按平方计入——6 字的「平均点击成本」比 2 字的「消耗」更具辨识度；
      问「一周的点击率能直接平均吗」时 `cpc` 因为含「平均」「点击」拿了高分，靠这条压回去。
    只在 BM25 的前 k*3 名里重排，不重排全库：BM25 完全没召回的指标，
    说明语义层的别名写得不够，那是语义层要修的事，不该由打分掩盖。

    别名从 caliber 产物读，不从 `Unit.extra` 读——`extra` 里只有 level/family/windows，
    给 `units.py` 加别名会改取数链路的索引文本与豁免指纹，而那是另一条出口的事。
    """
    ranked = bm.top_k(query, k * 3)
    scored: list[tuple[str, str, str, float]] = []
    for i, base in ranked:
        u = metric_units[i]
        m = caliber.get(u.name) or {}
        names = [str(m.get("cn") or u.cn)] + [str(a) for a in (m.get("aliases") or [])]
        ln, cnt = _name_hits(query, {"cn": names[0], "aliases": names[1:]})
        # 名字命中是「确切指向」，权重压过 BM25 的词频噪声；
        # 次数只给很小的加成，避免「公式里出现两次」被当成「更相关」。
        bonus = (ln ** 2) * 1.0 + cnt * 0.3
        scored.append((u.name, u.cn, u.text, base + bonus))
    scored.sort(key=lambda r: -r[3])
    return scored[:k]


def answer(query: str, kind: str, caliber: dict, schema: dict) -> Answer | None:
    """答一条口径问题。

    返回 None 表示「答不了」——调用方应转反问，而不是编一个答案。
    这条契约很重要：口径链路最常见的坏行为不是答错，是**答不了却硬答**。
    """
    if not query or not caliber:
        return None

    units = build_units(schema)
    metric_units = [u for u in units if u.kind == "metric"]
    if not metric_units:
        return None
    # BM25 的 doc 顺序必须与 metric_units 对齐：只索引 metric 单元，索引与列表一一对应。
    bm = BM25([u.text for u in metric_units])
    cands = _rank(query, metric_units, bm, caliber, k=5)
    if not cands:
        return None

    name, cn, _, score = cands[0]
    m = caliber.get(name)
    if not m:
        return None

    text = str(m.get("text") or "")
    secs = _sections(text)
    lead = _LEAD.get(kind, "**口径**")
    body = secs.get(kind) or ""

    # caveat 例外：没有限制的指标，正确答法是「没有已知限制」，不是不答。
    # 空着会让业务方以为「还没查」，反而更想追问；说清了才停。
    if kind == "caveat" and not body:
        body = "没有已知限制，正常使用即可。"

    if not body and kind != "caveat":
        # 该小节切不出来 → 降级成整段正文，并把「答不到位」写进 why。
        # 不抛异常：口径出口答不出细节时，给全貌比什么都不给有用。
        return Answer(
            text=f"**{cn}**（`{name}`）\n\n{text}",
            metric=name, kind=kind, why="小节切分失败，降级整段",
        )

    lines = [f"**{cn}**（`{name}`）", "", f"{lead}：{body}"]
    if kind == "formula":
        src = _source_line(text)
        if src:
            lines += ["", f"来源表：{src}"]
    if kind == "additive":
        # 可加性答完后必须把限制带上：说了「不能求和」，还要说「那该怎么办」。
        # 只说不许做、不说怎么做，业务方会自己去试更糟的算法（比如取平均）。
        lim = secs.get("caveat")
        if lim:
            lines += ["", f"**相关限制**：\n{lim}"]

    why = (
        f"名字命中长度 {len((caliber.get(name) or {}).get('cn') or '')}，"
        f"综合分 {score:.2f}"
        + (f"，次选 {[(c[0], round(c[3], 2)) for c in cands[1:3]]}" if len(cands) > 1 else "")
    )
    return Answer(text="\n".join(lines), metric=name, kind=kind, why=why)


def coverage(caliber: dict) -> dict:
    """口径出口当前能答哪些指标、每个指标能答哪几节。

    用途不是报分数，是让「某个指标缺某一节」变成可见的事实：
    `policy_ratio` 的「能不能加」写的是「待确认」，这本身就是答案，
    不能因为它是「没结论」就从覆盖里排除掉。
    """
    out: dict[str, list[str]] = {}
    for name, m in (caliber or {}).items():
        secs = _sections(str(m.get("text") or ""))
        if not secs.get("caveat") and not (m.get("caveats") or []):
            secs["caveat"] = "（无已知限制）"
        out[name] = sorted(secs)
    return out
