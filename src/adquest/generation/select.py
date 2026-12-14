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
# 维表主键中文名常带动作前缀：「投放单元」→ 口语只会说「单元」。
# 不剥的话「哪个单元花得最多」探不到槽位，模型按 group_id 分组就被记成维度漂移（r07 实测）。
# 只剥明确的两字前缀，不做泛化的「取后两字」——那样「广告位」会被剥成「告位」。
_CN_PREFIX = ("投放", "展示", "所属")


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
    for o in list(outs):
        for pfx in _CN_PREFIX:
            if o.startswith(pfx) and len(o) - len(pfx) >= 2:
                outs.append(o[len(pfx):].strip())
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
    # 「买变比 / ROI」这类复合名要拆开也能认：用户嘴里只说其中一半（「ROI 多少」），
    # 整串匹配不上，于是「ROI」既没被抹掉、也不在别名里——2026-12-14 实测，
    # 「打不正的话 ROI 多少」因此被反问（指标其实已经说清了）。
    names |= {p.strip() for n in list(names) if "/" in n for p in n.split("/")}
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


def mentioned_dims(question: str, schema: dict) -> set[str]:
    """问法里**明说了**的维度列名（含事实表里的非 id 维度列，如 `channel`）。

    为什么单靠槽位不够：`detect_slots` 只认维表的 `*_id`，而 `channel` / `game_type` /
    `revisit_src` 这些维度是**事实表里的普通列**，槽位永远看不见。
    实测：「几个主要渠道的量分别是多少」明明要求按渠道，却被判成「维度漂移」——
    这类假警报多了，真警报就没人看了。
    只在**抹掉度量名之后**的问法里找，保证「政策结算金额」里的「政策」不算（它属于指标名）。
    """
    q = _strip_declared_names(question or "", schema)
    out: set[str] = set()
    for t in schema["tables"]:
        for c in t["columns"]:
            if c.get("additive") is not None:  # 有 additive 标记 = 度量，不是维度
                continue
            cn = str(c.get("cn") or "")
            if (len(cn) >= 2 and cn in q) or (c["n"] in q):
                out.add(c["n"])
    return out


# 分组意图词：出现这些词，说明用户要的是多条/分维度的结果。
# 单值守卫必须让路——否则正常的分组问题会被判成「答非所问」，
# 而「拦住正确的事」比「放过错的事」更贵：它会训练用户关掉守卫。
_BREAKDOWN_WORDS = (
    "每", "各", "分别", "按", "拆分", "对比", "分布", "趋势", "占比", "比例",
    "排名", "排行", "排序", "哪些", "哪个", "最高", "最低", "最多", "最少", "分层",
)
_BREAKDOWN_RE = re.compile(r"(前|top|TOP)\s*\d+|前十|前五|前三", re.I)


def dim_display_cols(schema: dict) -> dict[str, str]:
    """维表的「展示列 → 主键列」映射（principle_name → principle_id 这类）。

    为什么要单独一张表：`detect_slots` 只认 `*_id`，问法里说「按行业看」命中的是 `industry_id`；
    而模型分组时更愿意用 `industry_name`（人能读）。判「有没有多分组」时若只比 ID，
    就会把「按行业看 → group by industry_name」判成维度漂移——**这是假警报**，
    而假警报多了之后真警报就没人看（r15/r19 实测各 1 条）。
    """
    out: dict[str, str] = {}
    for t in schema["tables"]:
        if t.get("layer") != "dim":
            continue
        ids = {c["n"] for c in t["columns"] if c["n"].endswith("_id")}
        for c in t["columns"]:
            if c["n"].endswith("_name") and c["n"][:-5] + "_id" in ids:
                out[f"{t['name']}.{c['n']}"] = c["n"][:-5] + "_id"
    return out


def wants_breakdown(question: str, schema: dict) -> bool:
    """这个问题是不是**要分维度**（多条结果）。

    三个来源任一命中即算要分组：槽位（维表主键被点名）、维度列名被点名、分组意图词。
    三个都不命中 → 用户要的是一个数。这时候 SQL 若按维度分组，
    得到的就是「答 1 行变 50 行」——数值全对、粒度错、不报错，业务方最容易当真。
    没有问法（离线跑反例）时返回 True，即**不判**：不知道用户要什么就不要猜。
    """
    q = (question or "").strip()
    if not q:
        return True
    if detect_slots(q, schema) or mentioned_dims(q, schema):
        return True
    if any(w in q for w in _BREAKDOWN_WORDS):
        return True
    return bool(_BREAKDOWN_RE.search(q))


# 单值最值：「哪个 / 谁 / 最 X」要的是**第一名**，不是榜单。
# 为什么要单独一条判据：`_BREAKDOWN_WORDS` 里收了「哪个 / 最高 / 最多」，本意是「要分组」，
# 结果把「哪个单元花得最多」也判成了「要一份榜单」→ 模型给 Top10（r07 / r08 / r14 实测）。
# 「要不要分组」与「要几行」是两件事：单值最值仍要按维度 group by，但必须 limit 1。
_SINGLE_HINT_RE = re.compile(r"哪个|哪一个|哪家|哪位|谁")
_SUPERLATIVE_RE = re.compile(r"最[高低多少贵便宜好差强弱赚亏快慢早晚近远大小长短老新]|第一名|排第一|榜首")
# 「最近 / 最新 / 最后」里的「最」是**时间副词**，不是最值。
# 2026-12-14 扩题 r45 抓到：`wants_single('按政策看最近一周的结算金额')` 返回 True，
# 于是 R14 把「按政策拆 4 行」判成「该给第一名却没 limit 1」——**正确写法被规则拦**。
# 而且方向反了之后两条路都错：给 4 行被拦，给 1 行少 3 个政策（模型恰好选了后者）。
_TIME_ADV_RE = re.compile(r"最近|最新|最后|最末|最前|最上|最下")

# 明确要多条的标记：前 N / top N / 十个 / 前十 / 哪些 / 每 / 各 / 分别 / 趋势 / 拆开 …
_MULTI_MARK_RE = re.compile(
    r"(?:前|top|Top|TOP|第)\s*\d+|前[一二三四五六七八九十]|哪些|哪几个|每|各|分别|几个"
    r"|趋势|逐[日天周月]|拆开|对比|分布|占比|排名|排行|\d+\s*(?:个|名|条|家)")


def wants_single(question: str, schema: dict) -> bool:
    """问法是不是要**一个最值**（第一名），而不是一份榜单／一组分组。

    判据：出现「哪个 / 谁」或「最 X / 第一名」，且**没有**「前 N / top N / 十个 / 哪些 / 每 / 各 / 分别」这类多值标记。

    它不取代 `wants_breakdown`：单值最值仍然要按维度 group by，只是必须 `limit 1`。
    「最贵的 10 个」不算单值（有「10 个」），「前十」也不算——这两类是榜单，本来就该多行。
    """
    q = (question or "").strip()
    if not q:
        return False
    # 先掩掉时间副词再判：「最近一周」「最新的数」不是「要第一名」。
    q = _TIME_ADV_RE.sub("", q)
    if _MULTI_MARK_RE.search(q):
        return False
    return bool(_SINGLE_HINT_RE.search(q) or _SUPERLATIVE_RE.search(q))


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
