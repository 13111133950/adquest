"""候选收敛 + 槽位约束 + 粒度可达性。

阶段 2 留了个尾巴：Top-20 里 111/111 全覆盖，但 Top-5 只要 0.964，失败全在
「激活量排名前十的游戏」这类问法——19 个同表指标列的文本都含「游戏」「激活」，
把维度列挤出前五。当时的判断是「进阶段 3 用槽位约束解」，现在做三件事：

  1. **槽位强制**：问法里出现「游戏」「广告位」「行业」等维度词时，
     对应维表主键**一定进候选**，不管它 BM25 排第几。
     维度词表不手写，从 schema 的维表列中文名反推（「游戏 ID」→ 游戏）。
  2. **可达性路由**：指标选谁不只看排序分，还看「这张表在这个粒度上有没有数」。
     「每个广告位能挣多少」里 `ad_cost` 排位更靠前，但消耗表没有 `ad_pos_id`，
     能按广告位算的是 `media_revenue`——把不可达的指标滤掉，等于用粒度知识纠排序。
  3. **可达性拦截**：候选凑齐了不代表答得出。`ad_cost` 存在于 4 张表，没有一张
     带 `game_id`；`dim_game_df` 只能经 `principle_id` 相连，而一个委托人下有
     多款游戏——join 会把消耗按游戏数放大成假数。判不过就不进生成，直接拒答。

这三件事都不该交给模型：槽位是确定性文本匹配，可达性是确定性图判断。
让模型自己「注意不要扇出」，等于让概率模型保证确定性。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from ..retrieval.units import Unit

_CN_SUFFIX = (" ID", " 编号", "名称", "id")
_PAREN = re.compile(r"[（(][^）)]*[）)]")


def _dim_token(col_cn: str) -> list[str]:
    """「游戏 ID」→ [游戏]；「委托人名称（客户真名）」→ [委托人名称, 委托人]。"""
    base = _PAREN.sub("", col_cn or "").strip()
    outs: list[str] = []
    for suf in _CN_SUFFIX:
        if base.endswith(suf):
            outs.append(base[: -len(suf)].strip())
            break
    if base and base not in outs:
        outs.append(base)
    outs += [o.replace("所属", "").strip() for o in list(outs)]
    return [o for o in dict.fromkeys(outs) if len(o) >= 2]


@dataclass
class Slot:
    token: str
    unit: Unit
    matched: str


@dataclass
class Selection:
    units: list[Unit] = field(default_factory=list)
    slots: list[Slot] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def prompt_lines(self) -> list[str]:
        out = []
        for u in self.units:
            tag = "指标" if u.kind == "metric" else "字段"
            flag = " [受限]" if u.extra.get("exposure") == "restricted" else ""
            add = " [不可加]" if u.extra.get("additive") is False else ""
            out.append(f"- {tag} {u.id}  {u.cn}（表 {u.table}）{flag}{add}")
        for s in self.slots:
            out.append(f"- 槽位「{s.token}」→ 必须按 {s.unit.table}.{s.unit.name} 分组或过滤")
        return out


def _strip_declared_names(question: str, schema: dict) -> str:
    """把问法里**已经属于某个度量中文名**的片段抹掉，再做维度词匹配。

    为什么：指标名里常常自带维度词。「政策结算金额」含「政策」，「广告位曝光量」含「广告位」。
    不抹掉就会出现「用户没要求分组，代码替他分组」——阶段 4 扩题实测：
    问「最近7天政策结算金额」，槽位把「政策」当成「按政策看」，硬塞 `group by policy_id`，
    一条正确题被判错。方向是**答非所问**，比拒答更难发现（数看着都对，只是多了一列维度）。
    抹成占位符而不是删空：避免前后文拼出新词（「…政策」+「结算…」）。

    只抹**度量名**（指标中文名/别名、度量列中文名），**不抹维度列名**（阶段 6 前置件实测）：
    问「几个主要渠道的量分别是多少」，「渠道」是 dim 表的维度列名，它**本身就是要分组的意思**；
    旧版把维度列名一起抹掉，槽位探测不到「渠道」，于是这条本来正确的分组被标成「维度漂移」。
    抹多了会把真信号抹掉，代价是告警变成噪音，而噪音最后一定被忽略。
    """
    q = question or ""
    covered = [False] * len(q)
    names: set[str] = {m.get("cn", "") for m in schema["metrics"]}
    for m in schema["metrics"]:
        names |= {a for a in (m.get("aliases") or []) if isinstance(a, str)}
    for t in schema["tables"]:
        for c in t["columns"]:
            # 有 additive 标记的才算度量列；维度列（*_id + 名称列）不抹
            if c.get("additive") is not None:
                names.add(c.get("cn", ""))
    for n in sorted((x for x in names if len(x) >= 2), key=len, reverse=True):
        start = q.find(n)
        while start != -1:
            for i in range(start, start + len(n)):
                covered[i] = True
            start = q.find(n, start + 1)
    return "".join("\u3000" if covered[i] else ch for i, ch in enumerate(q))


def detect_slots(question: str, schema: dict) -> list[Slot]:
    dims = [t for t in schema["tables"] if t.get("layer") == "dim"]
    question = _strip_declared_names(question, schema)
    hits: list[Slot] = []
    for t in dims:
        for c in t["columns"]:
            if not c["n"].endswith("_id"):
                continue
            for tok in _dim_token(c.get("cn", "")):
                if tok and tok in question:
                    hits.append(
                        Slot(
                            token=tok,
                            unit=Unit(
                                id=f"field:{t['name']}.{c['n']}",
                                kind="field",
                                name=c["n"],
                                cn=c.get("cn", c["n"]),
                                table=t["name"],
                                text="",
                                extra={"exposure": c.get("exposure", "query")},
                            ),
                            matched=c.get("cn", ""),
                        )
                    )
    seen: dict[str, Slot] = {}
    for h in hits:
        seen.setdefault(h.token, h)
    return list(seen.values())


def granularity_check(metric_table: str, slot: Slot, schema: dict) -> tuple[bool, str]:
    """能不能在 slot 的粒度上算 metric_table 里的数。

    判据只有一条：**维表主键必须出现在事实表的列里**（多对一 join，不扇出）。
    若只共享更粗的键（如二者都有 principle_id），join 是一对多，
    会把事实表行数放大成「按维表条数倍」，得到一个看着合理的假数。
    """
    tabs = {t["name"]: t for t in schema["tables"]}
    fact, dim = tabs.get(metric_table), tabs.get(slot.unit.table)
    if not fact or not dim:
        return False, f"表不存在：{metric_table} / {slot.unit.table}"
    fact_cols = {c["n"] for c in fact["columns"]}
    key = slot.unit.name
    if key in fact_cols:
        return True, f"{metric_table} 自带 {key}，可直接分组"
    shared = sorted(fact_cols & {c["n"] for c in dim["columns"]})
    return False, (
        f"{metric_table} 的粒度是 {fact.get('grain')}，不含 {key}；"
        f"与 {dim['name']} 仅共享 {shared or '无'}，借共享键 join 是一对多，"
        f"会把数值按维表行数放大——这是假数，不是近似。"
    )


def _metric_pool(ranked, units, schema, pool: int = 40, slots: list[Slot] = ()):
    """按排序分拉出指标候选，去重、去受限；有槽位时先滤掉不可达的。"""
    metric_names = {m["name"] for m in schema["metrics"]}
    metric_by_name = {m["name"]: m for m in schema["metrics"]}
    cands: list[tuple[int, float, Unit]] = []
    seen: set[str] = set()
    for pos, (idx, score) in enumerate(ranked[:pool]):
        u = units[idx]
        if u.name in seen:
            continue
        if u.kind != "metric" and u.name not in metric_names:
            continue
        seen.add(u.name)
        # 同名字段与指标并存时取指标（口径写在指标上）
        pick = next((x for x in units if x.kind == "metric" and x.name == u.name), u)
        if pick.extra.get("exposure") == "restricted":
            continue
        cands.append((pos, score, pick))

    if slots:
        good = [c for c in cands if all(granularity_check(c[2].table, s, schema)[0] for s in slots)]
        # 只有一个槽位可达也算；全不可达时保留原序，让后面的拦截环节去拒答
        if good:
            cands = good
    return cands


def select(
    question: str,
    ranked: list[tuple[int, float]],
    units: list[Unit],
    schema: dict,
    k: int = 5,
    max_metrics: int = 2,
) -> Selection:
    """Top-20 → 进 prompt 的 k 条。槽位优先于排序分，可达性优先于分数。"""
    sel = Selection()
    slots = detect_slots(question, schema)
    slot_keys = {s.unit.name for s in slots}

    cands = _metric_pool(ranked, units, schema, slots=slots)
    taken: set[str] = set()
    for pos, score, m in cands[:max_metrics]:
        if sel.units and score < 0.60 * cands[0][1]:
            break
        sel.units.append(m)
        taken.add(m.name)

    for s in slots:
        if s.unit.name in taken:
            # 同名列已在候选（例如 game_id 被检索命中），补一条槽位说明即可
            sel.slots.append(s)
            continue
        sel.slots.append(s)
        sel.units.append(s.unit)
        taken.add(s.unit.name)

    for idx, _ in ranked:
        if len(sel.units) >= k:
            break
        u = units[idx]
        if u.name in taken or u.extra.get("exposure") == "restricted":
            continue
        sel.units.append(u)
        taken.add(u.name)

    sel.units = sel.units[:k]
    return sel


def required_filters(sel: Selection, schema: dict) -> dict[str, str]:
    """这批选中指标要求 SQL 必须钉住的默认过滤（列 → 值）。

    为什么由代码算、不由模型记：多时间轴的表（`mid_ltv_1d` 同时按 `dt` 与 `attrib_window`
    切分）不钉窗口就是把 1d/24h/3d/7d/30d/90d/180d 七行一起 sum——s06 实测 6.9 倍，
    能跑通、不报错、看不出来。声明写在 `metrics.yaml`，这里只做合并，校验器据此拦（R8）。
    """
    names = {u.name for u in sel.units if u.kind == "metric"}
    out: dict[str, str] = {}
    for m in schema["metrics"]:
        if m["name"] not in names:
            continue
        df = m.get("default_filters")
        if isinstance(df, dict):
            for k, v in df.items():
                out.setdefault(str(k), str(v))
    return out


def reachable_metrics(slot: Slot, schema: dict) -> list[dict]:
    """在 slot 这个粒度上**确实存在**的指标（按指标声明表判断），用于拒答时给替代。"""
    tabs = {t["name"]: {c["n"] for c in t["columns"]} for t in schema["tables"]}
    out = []
    for m in schema["metrics"]:
        if m.get("formal") is False or m.get("restricted"):
            continue  # 口径未形式化 / 商业敏感的指标不能拿去当替代建议
        cols = tabs.get(m.get("table", ""), set())
        if slot.unit.name in cols:
            out.append(m)
    return out


def grain_cn(schema: dict) -> dict[str, str]:
    """粒度键 → 业务中文名（从维表主键列的中文名反推，不另立一张表）。"""
    out: dict[str, str] = {}
    for t in schema["tables"]:
        if t.get("layer") != "dim":
            continue
        g = str(t.get("grain", ""))
        if not g.endswith("_id"):
            continue
        col = next((c for c in t["columns"] if c["n"] == g), None)
        out[g[:-3]] = (col or {}).get("cn", g).replace(" ID", "").replace("ID", "").strip()
    return out


# 退粒度时的优先序：能按委托人看就说委托人，比「行业」更贴近业务习惯，
# 也比「创意/投放单元」这种投放执行层概念更好懂。
_ALT_ORDER = ["principle", "industry", "game", "ad_pos", "ad", "group", "policy"]


def blocked_reasons(sel: Selection, schema: dict) -> list[str]:
    """槽位 × 指标的不可达组合，逐条给可解释理由。空列表 = 可以生成。

    只讲「为什么不行」，不讲「怎么办」——后者在 `blocked_advice` 里。
    """
    out: list[str] = []
    metrics = [u for u in sel.units if u.kind == "metric"]
    for s in sel.slots:
        if not metrics:
            continue
        oks = [granularity_check(m.table, s, schema) for m in metrics]
        if any(ok for ok, _ in oks):
            continue
        # 同上表的多条指标只报一次理由，否则「激活量 / 激活率」重复同一句话
        by_table: dict[str, list[str]] = {}
        for m, (_, msg) in zip(metrics, oks):
            by_table.setdefault(msg, []).append(m.cn)
        uniq = [f"{'、'.join(names)}：{msg}".rstrip("。") for msg, names in by_table.items()]
        out.append(f"「{s.token}」粒度不可达。{'；'.join(uniq[:2])}")
    return out


def blocked_advice(sel: Selection, schema: dict) -> list[str]:
    """拒答时的替代口径：把「答不了」变成「可以这样问」。

    两条路，都给：
      退粒度 —— 这批指标能按什么维度算（activation 只能到委托人，那就看委托人排名）
      换指标 —— 这个粒度上有数的是哪些指标（游戏粒度下能算的是变现侧那几个）
    两条都不给的话，拒答就只是一句「不行」，业务方下次还会问同一个问题。
    """
    cn = grain_cn(schema)
    by_name = {m["name"]: m for m in schema["metrics"]}
    metrics = [u for u in sel.units if u.kind == "metric"]
    out: list[str] = []
    for s in sel.slots:
        if not metrics:
            continue
        if any(granularity_check(m.table, s, schema)[0] for m in metrics):
            continue

        # 1) 退粒度：同一批指标能到的最贴近的一个维度
        support: dict[str, list[str]] = {}
        for m in metrics:
            for g in by_name.get(m.name, {}).get("grains") or []:
                support.setdefault(g, []).append(m.cn)
        if support:
            best = sorted(support, key=lambda g: _ALT_ORDER.index(g) if g in _ALT_ORDER else 99)[0]
            names = "、".join(dict.fromkeys(support[best]))
            out.append(
                f"退粒度：{names} 能按「{cn.get(best, best)}」看，"
                f"可改问「按{cn.get(best, best)}看{names}」"
            )

        # 2) 换指标：「s.token」这个粒度上真的能算的指标
        alts = reachable_metrics(s, schema)
        if alts:
            names = list(dict.fromkeys(a.get("cn", a["name"]) for a in alts))
            shown = "、".join(names[:4])
            more = f" 等 {len(names)} 个" if len(names) > 4 else ""
            out.append(f"换指标：「{s.token}」粒度上有数的是 {shown}{more}")

        if not support and not alts:
            out.append("该粒度上没有任何已定义指标可算，需要补数据")
    return out
