#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""指标口径正文派生器 + 「文档块不得手写口径」校验。

为什么要有这个脚本（项目二合并成「一个语义层 + 三条出口」的前置件）：

合并后同一件事会有两处落笔的地方——语义层（`semantic/metrics.yaml`）和文档语料
（`corpus/` 下的政策 / 流程 / FAQ）。一旦有人把「投放消耗 = sum(ad_cost)」也写进
文档块，同一个口径就有了两份账：改语义层不会改文档，检索命中哪份全看排序，
**而且不会报错**。这比没有文档更危险——业务方拿到两份都「有出处」的说法。

所以定一条硬规矩，并由本脚本机械执行：

  1. **指标口径正文只能从语义层派生**，落在 `build/caliber.json`，一个字都不手写；
  2. **`corpus/` 下的文档块不许承载指标口径**：每篇必须有 front matter，
     `kind` 只许 policy / flow / faq，写 `metric_caliber` 直接失败；
  3. 语义层一改，`caliber.json` 的指纹就对不上，校验失败，逼你重建——
     不做这一步，口径正文会安静地停在旧版本上。

反例必须能拦住，否则校验器就是摆设。`--selftest` 造 7 类违规，必须全部被拦下。

产物（`build/` 不入库，与 schema.json 同规矩）：
  build/caliber.json  { meta, metrics: {name: {..., text, retrieval_text}} }

用法：
    uv run python scripts/gen_caliber.py            # 生成 + 校验
    uv run python scripts/gen_caliber.py --check     # 只校验（CI / 门禁用）
    uv run python scripts/gen_caliber.py --selftest  # 反向自测：7 类违规必须全拦
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import sys
import tempfile
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
BUILD = ROOT / "build"
SCHEMA = BUILD / "schema.json"
CALIBER = BUILD / "caliber.json"
CORPUS = ROOT / "corpus"

# corpus 里允许出现的文档类型。指标口径不在其中——它只能来自语义层。
ALLOWED_KINDS = ("policy", "flow", "faq")
FORBIDDEN_KIND = "metric_caliber"

# corpus 文件里出现这些「像在定义公式」的组合，就算没写 kind 也要拦。
_FORMULA_HINT = re.compile(r"[=＝]|定义为|口径[:：]|计算(公式|方式)|统计(规则|口径)")
_AGG = re.compile(r"\b(sum|count|avg|max|min)\s*\(", re.I)

# 每份口径正文**必须有**的四节。这四节回答的是「这个数怎么算、能不能拆、能不能加、窗口怎么取」，
# 缺任何一节，答案卡就会在业务方最会追问的地方留空。
REQUIRED_SECTIONS = ("定义", "能不能加", "能按什么拆", "时间窗口")
# 第五节不是必填：18/32 个指标确实没有任何限制（无去重、无第二轴、无受限、口径已确认）。
# 把它们也逼出一条「限制：无」，等于制造 18 行噪声，以后真限制出现时没人会注意到。
# 判据是「有 caveats 就必须渲染出这一节」——由派生与校验两头各自保证，不靠人记。
OPTIONAL_SECTIONS = ("限制",)


# --------------------------------------------------------------------------- 指纹
def schema_fingerprint(schema: dict) -> str:
    """只对**会改变口径正文**的部分取指纹：指标全字段 + 表的 cn/grain。

    表名、字段顺序之类不影响口径措辞的改动不该逼人重建，否则一次数据重构
    就会让所有人看到一条「请重建口径正文」的假警报——假警报多了，真警报就没人看了。
    """
    keep = {
        "metrics": schema.get("metrics") or [],
        "tables": [
            {"name": t.get("name"), "cn": t.get("cn"), "grain": t.get("grain")}
            for t in (schema.get("tables") or [])
        ],
    }
    raw = json.dumps(keep, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


# --------------------------------------------------------------------------- 派生
def grain_names(schema: dict) -> dict[str, tuple[str, str]]:
    """`ad_pos` → ('广告位', 'dim_ad_pos_df')。

    从**维表自己的 grain 列**反推，不手写映射表：手写的那张表会在加维表时漏掉，
    而漏掉的后果是口径正文说「不能按广告位拆」，实际能拆。
    """
    out: dict[str, tuple[str, str]] = {}
    for t in schema.get("tables") or []:
        name = str(t.get("name") or "")
        if not name.startswith("dim_"):
            continue
        g = str(t.get("grain") or t.get("unique_keys", [""])[0] if isinstance(t.get("unique_keys"), list) else "")
        col = g.split("×")[0].strip() if g else ""
        if not col.endswith("_id"):
            continue
        token = col[: -len("_id")]
        # 「广告位」「投放单元」这些中文名来自该维表主键列的中文名，去掉「 ID」后缀
        cn = ""
        for c in t.get("columns") or []:
            if c.get("n") == col:
                cn = re.sub(r"\s*ID$", "", str(c.get("cn") or "")).strip()
                break
        out[token] = (cn or token, name)
    return out


_FAMILY_TEXT = {
    "observation": "观察窗口：`_1d` 是当日，`_7d`/`_30d` 是**截至该 dt 的近 N 天累计**；跨 dt 再求和会把重叠窗口反复相加。",
    "attribution": "归因窗口：当日 cohort 在 N 天窗口内的值；**不同窗口的两列不能相加**，也不能和观察窗口的列混算。",
    "ratio": "比率型：库里不存窗口聚合列，必须分子分母各自取窗口值现算；先算比率再平均是错的。",
}

# 归因族里带除号的指标（如 roi = ltv / cost）不能沿用归因族的「跨天可求和」——
# 族说的是**窗口列**的性质，不是这个指标的性质。宁可少说一句，不要说反。
_FAMILY_TEXT_RATIO_IN_ATTR = (
    "归因窗口：当日 cohort 在 N 天窗口内的值；**不同窗口的两列不能相加**，"
    "也不能和观察窗口的列混算。该指标本身是比率，**不能跨天求和**——要跨天就看分子分母各自累计后现算。"
)


def _fmt_windows(m: dict) -> str:
    ws = [str(w) for w in (m.get("windows") or [])]
    if not ws:
        return "未声明窗口（该指标不能按时间窗口取数）"
    return " / ".join(ws)


def _caveats(m: dict) -> list[str]:
    """限制**全部来自语义层字段**，不写推断——口径正文说错的代价比不说更贵。"""
    out: list[str] = []
    if m.get("additive") is False:
        out.append("去重类指标：跨天不可 `sum`（同一个人会被算多次），跨维度分组后也只是**上限**而非精确值；精确去重需要用户级明细，本层没有。")
    if m.get("formal") is False:
        out.append("口径仍是业务语言、尚未固化成公式，**不得当作公式直接执行**，需业务方确认后才能落成计算逻辑。")
    if m.get("assumption") is True:
        out.append("口径为用户未最终确认、按行业通用定义暂定；对外引用须标注「暂定口径」。")
    if m.get("restricted"):
        out.append("该指标属商业敏感口径，默认拒答，需显式授权。")
    if m.get("cross_table"):
        hint = m.get("join_hint") or "分子分母分属两表，需按语义层声明的键连接"
        out.append(f"分子分母不在同一张表：{hint}；连接方向必须是「多 → 一」，否则数值会被维表行数放大。")
    # 与 prompt.py / select.py / loader.py 同一读法：dict 是数值，字符串 "none" 是「待业务确认」。
    # 把 "none" 当空映射会让正文说「不用钉窗口」——正好反了，那是最容易出 2~7 倍假数的一类。
    df = m.get("default_filters")
    if isinstance(df, dict) and df:
        f = "、".join(f"`{k}='{v}'`" for k, v in df.items())
        out.append(f"同一 (dt, 维度) 下按第二时间轴存了多行，**不钉 {f} 会把多个窗口相加**，数会放大数倍。")
    elif df == "none":
        out.append("该表有第二时间轴，但默认值**尚未确定**（口径待业务确认）；被问到时须说明缺哪个口径，不得猜一个值。")
    if m.get("todo"):
        out.append(f"待明确：{m['todo']}")
    if m.get("note"):
        out.append(f"备注：{m['note']}")
    return out


def _is_ratio(m: dict) -> bool:
    """指标本身是不是一个比率。

    判据用「语义层字段」，不猜措辞：`family=ratio`，或公式里有除号。
    两个判据都要，因为 `roi` 的 family 是 attribution、`achieve_rate` 的 family 是 observation，
    但它们的公式都是除法——**这两类最容易被误写成「可以求和」**，而 ROI 求和没有业务含义。
    """
    return str(m.get("family") or "") == "ratio" or "/" in str(m.get("expr") or "")


def _additive_text(m: dict) -> str:
    """「能不能加」这一节。

    `additive` 声明的是**底层列**可不可加（UV 类跨天会重复计数），
    它不等于**指标**可不可加：比率型指标的列都老老实实可加，但比率本身加不了。
    第一版把两者混为一谈，结果 `arpu` / `roi` / `cvr` 全被写成「可以跨天、跨维度求和」——
    照这句话算出来的「7 天平均 ROI」是把 7 天的 ROI 直接相加，是个没有单位的怪数。
    """
    if m.get("formal") is False:
        # 口径还没固化成公式，连「它是什么形状」都不确定，无从判断可加性。
        # 这种时候写「可以求和」是拿一句没根据的话给业务方壮胆。
        return "**待确认**：该指标口径尚未固化成公式，可加性无法判断——不得按可加处理，也不得当成公式执行。"
    if _is_ratio(m):
        return ("不能求和。比率必须用**分子分母各自聚合后现算**（sum 分子 ÷ sum 分母）；"
                "把每天的比率相加或取平均都是错的，且不会报错。")
    if m.get("additive") is False:
        return "不能跨天求和，见下方限制。"
    return "可以跨天、跨维度求和。"


def build_one(m: dict, schema: dict, gn: dict[str, tuple[str, str]]) -> dict:
    name = str(m["name"])
    cn = str(m.get("cn") or name)
    table = str(m.get("table") or "")
    tcn = ""
    for t in schema.get("tables") or []:
        if t.get("name") == table:
            tcn = str(t.get("cn") or "")
            break
    grains = [str(g) for g in (m.get("grains") or [])]
    dims = []
    for g in grains:
        label, dim_table = gn.get(g, (g, ""))
        dims.append(f"{label}（`{g}` → `{dim_table}`）" if dim_table else label)
    caveats = _caveats(m)
    family = str(m.get("family") or "")
    aliases = " / ".join(str(a) for a in (m.get("aliases") or []))

    lines = [
        f"### {cn}（`{name}`）",
        "",
        f"**定义**：`{m.get('expr', '')}`",
        "",
        f"来源表：`{table}`" + (f"（{tcn}）" if tcn else "") + f"；口径分级 {m.get('level', '')}；指标族 {family or '未声明'}。",
        "",
        f"**能不能加**：{_additive_text(m)}",
        "",
        f"**能按什么拆**：" + ("、".join(dims) if dims else "未声明可拆维度") + "。",
        "",
        f"**时间窗口**：{_fmt_windows(m)}。"
        + (_FAMILY_TEXT_RATIO_IN_ATTR if (_is_ratio(m) and family == "attribution")
           else _FAMILY_TEXT.get(family, "")).strip(),
    ]
    if aliases:
        lines += ["", f"业务别名：{aliases}。"]
    if caveats:
        lines += ["", "**限制**："] + [f"- {c}" for c in caveats]
    text = "\n".join(lines).strip()

    # 检索文本：中文名 + 别名 + 公式 + 维度词，与 units.py 的拼法同源，
    # 保证口径查询与取数查询命中同一批对象（否则「激活率」在两条路上会落到两个 id）。
    retrieval = " ".join(p for p in [
        cn, name, aliases, str(m.get("expr") or ""),
        "口径 定义 怎么算", " ".join(dims), _fmt_windows(m), family,
    ] if p)

    return {
        "id": f"caliber:{name}",
        "name": name,
        "cn": cn,
        "aliases": list(m.get("aliases") or []),
        "expr": str(m.get("expr") or ""),
        "table": table,
        "table_cn": tcn,
        "level": str(m.get("level") or ""),
        "family": family,
        "windows": list(m.get("windows") or []),
        "grains": grains,
        # 三个独立判据，别混用：additive 说的是「底层列跨天能不能 sum」，
        # is_ratio 说的是「指标形状是比率」，summable 才是「这个指标本身能不能 sum」。
        # 口径未形式化（formal=false）时 summable 一律 false：不知道形状就不许按可加处理。
        "additive": m.get("additive", True) is not False,
        # 口径有没有固化成公式。评测与答案卡都要用这个判「能说什么」：
        # 未形式化时讲「分子分母各自聚合」是编的——连公式都还没定，哪来的分子分母。
        "formal_expr": m.get("formal") is not False,
        "is_ratio": _is_ratio(m),
        "summable": (
            m.get("formal") is not False
            and not _is_ratio(m)
            and m.get("additive", True) is not False
        ),
        # 原样保留：dict=有默认值，"none"=已表态待业务确认，None=本表无第二时间轴。
        # 压成空字典会丢掉「已表态但未定」这个区别（被问到时要说明缺哪个口径，不是不用钉）。
        "default_filters": m.get("default_filters"),
        "default_filters_decided": isinstance(m.get("default_filters"), dict),
        "caveats": caveats,
        "text": text,
        "retrieval_text": retrieval,
        "source": "derived:semantic/metrics.yaml",
    }


def build_caliber(schema: dict) -> dict:
    gn = grain_names(schema)
    metrics = {}
    for m in schema.get("metrics") or []:
        one = build_one(m, schema, gn)
        metrics[one["name"]] = one
    return {
        "meta": {
            "version": 1,
            "rule": "指标口径正文由语义层派生，禁止手写；corpus/ 下不得承载指标口径",
            "generated_from": "build/schema.json",
            "schema_fingerprint": schema_fingerprint(schema),
            "n_metrics": len(metrics),
        },
        "metrics": metrics,
    }


# --------------------------------------------------------------------------- 校验
def _read_front_matter(p: Path) -> tuple[dict, str]:
    raw = p.read_text(encoding="utf-8")
    if not raw.startswith("---"):
        return {}, raw
    parts = raw.split("---", 2)
    if len(parts) < 3:
        return {}, raw
    try:
        fm = yaml.safe_load(parts[1]) or {}
    except yaml.YAMLError:
        return {}, raw
    return (fm if isinstance(fm, dict) else {}), parts[2]


def corpus_files(root: Path) -> list[Path]:
    if not CORPUS.exists() and root == ROOT:
        d = CORPUS
    else:
        d = root / "corpus"
    if not d.exists():
        return []
    return sorted(
        p for p in d.rglob("*.md")
        if p.name.lower() != "readme.md" and not p.name.startswith("_")
    )


def check(schema: dict, caliber: dict | None, files: list[Path]) -> list[str]:
    """返回错误列表，空表示通过。每条都必须是**能指着具体对象**的错，不做泛泛提示。"""
    errs: list[str] = []
    metrics = {str(m["name"]): m for m in (schema.get("metrics") or [])}

    # 1) 产物必须存在且新鲜
    if not caliber:
        errs.append(f"缺 {CALIBER.name}：先跑 `uv run python scripts/gen_caliber.py`")
        return errs
    fp_now = schema_fingerprint(schema)
    if caliber.get("meta", {}).get("schema_fingerprint") != fp_now:
        errs.append(
            f"口径正文已过期：产出指纹 {caliber.get('meta', {}).get('schema_fingerprint')} "
            f"≠ 语义层 {fp_now}。语义层改过就重建：`uv run python scripts/gen_caliber.py`"
        )

    # 2) 指标与口径正文必须一一对应（多一条少一条都是两份账）
    got = set((caliber.get("metrics") or {}).keys())
    miss = sorted(set(metrics) - got)
    extra = sorted(got - set(metrics))
    if miss:
        errs.append(f"这些指标没有口径正文：{miss}")
    if extra:
        errs.append(f"口径正文里有语义层已不存在的指标：{extra}")

    # 3) 口径正文的关键字段必须与语义层逐字一致（派生件不许被手改）
    for name in sorted(set(metrics) & got):
        c, m = caliber["metrics"][name], metrics[name]
        if str(c.get("expr")) != str(m.get("expr") or ""):
            errs.append(f"{name}: 口径正文的公式 {c.get('expr')!r} ≠ 语义层 {m.get('expr')!r}")
        if list(c.get("windows") or []) != [str(w) for w in (m.get("windows") or [])]:
            errs.append(f"{name}: 口径正文的窗口 {c.get('windows')} ≠ 语义层 {m.get('windows')}")
        txt = str(c.get("text") or "")
        if not txt:
            errs.append(f"{name}: 口径正文为空")
        for sec in REQUIRED_SECTIONS:
            if f"**{sec}**" not in txt:
                errs.append(f"{name}: 口径正文缺「{sec}」一节")
        # 有 caveats 却没渲染出「限制」节 → 限制写进了数据字段但业务方看不到，等于没说
        if c.get("caveats") and "**限制**" not in txt:
            errs.append(f"{name}: 有 {len(c['caveats'])} 条限制但正文没有「限制」一节")
        # 可加性这一节必须与 summable 一致；比率型 / 未形式化都不许出现「可以求和」。
        # 断言按 summable 判，不按字面「不能求和」判：未形式化的指标写的是「待确认」，
        # 那是更准确的表述，不该为了过断言把话说得比知道的更硬。
        if c.get("summable") and "不能求和" in txt:
            errs.append(f"{name}: summable=true 但正文写着「不能求和」")
        if not c.get("summable") and "可以跨天、跨维度求和" in txt:
            errs.append(f"{name}: summable=false 但正文写着「可以求和」")
        if c.get("summable") != (
            m.get("formal") is not False
            and not _is_ratio(m)
            and m.get("additive", True) is not False
        ):
            errs.append(f"{name}: summable 标记与语义层不符（比率型 / 未形式化必须为 false）")

    # 4) corpus 不得承载指标口径
    cn2name = {str(m.get("cn") or ""): n for n, m in metrics.items() if m.get("cn")}
    # 一个公式可能被多个指标共用（`sum(ad_cost)` 在 4 张表上各有一个指标），
    # 用公式作键会互相覆盖，报错就指错人。所以存成「公式 → 指标名列表」。
    exprs: dict[str, list[str]] = {}
    for n, m in metrics.items():
        e = str(m.get("expr") or "")
        if e:
            exprs.setdefault(e, []).append(n)
    for p in files:
        fm, body = _read_front_matter(p)
        rel = p.relative_to(ROOT) if str(p).startswith(str(ROOT)) else p
        kind = str(fm.get("kind") or "").strip()
        if not kind:
            errs.append(f"{rel}: 缺 front matter `kind`（只许 {'/'.join(ALLOWED_KINDS)}）")
        elif kind == FORBIDDEN_KIND:
            errs.append(
                f"{rel}: kind={FORBIDDEN_KIND} —— 指标口径必须由语义层派生，"
                f"正文在 build/caliber.json，文档里只能写语义层装不下的政策 / 流程 / FAQ"
            )
        elif kind not in ALLOWED_KINDS:
            errs.append(f"{rel}: kind={kind!r} 非法，只许 {'/'.join(ALLOWED_KINDS)}")

        for e, whos in exprs.items():
            if e and e in body:
                who = " / ".join(whos)
                errs.append(f"{rel}: 正文里抄了 {who} 的公式 `{e}` —— 口径不许在文档里再写一份")
        for line in body.splitlines():
            if not _FORMULA_HINT.search(line) or not _AGG.search(line):
                continue
            for cn, who in cn2name.items():
                if cn and cn in line:
                    errs.append(
                        f"{rel}: 疑似手写 {who}（{cn}）的公式：{line.strip()[:60]!r} —— "
                        f"口径只能来自语义层"
                    )
                    break

    return errs


def load_json(p: Path) -> dict | None:
    if not p.exists():
        return None
    return json.loads(p.read_text(encoding="utf-8"))


# --------------------------------------------------------------------------- 自测
def selftest() -> int:
    """造 7 类违规，每一类都必须被 check() 拦下。少拦一条就说明这条检查是空的。"""
    schema = load_json(SCHEMA)
    if schema is None:
        print("缺 build/schema.json，先跑 semantic/loader.py", file=sys.stderr)
        return 2
    base = build_caliber(schema)

    tmp = Path(tempfile.mkdtemp(prefix="caliber_selftest_"))
    try:
        def corpus_dir_with(kind: str | None, body: str) -> list[Path]:
            d = tmp / f"c_{abs(hash((kind, body))) % 10**8}"
            d.mkdir(parents=True, exist_ok=True)
            fm = "" if kind is None else f"---\nkind: {kind}\ntitle: 用例\n---\n"
            (d / "a.md").write_text(fm + body, encoding="utf-8")
            return sorted(d.glob("*.md"))

        one = next(iter(base["metrics"]))
        cn = base["metrics"][one]["cn"]
        expr = base["metrics"][one]["expr"]

        cases: list[tuple[str, dict | None, list[Path]]] = []

        # 1 产物缺失
        cases.append(("产物缺失", None, []))
        # 2 指纹过期（语义层改了没重建）
        stale = json.loads(json.dumps(base))
        stale["meta"]["schema_fingerprint"] = "deadbeefdeadbeef"
        cases.append(("指纹过期", stale, []))
        # 3 少一条指标
        miss = json.loads(json.dumps(base))
        miss["metrics"].pop(one, None)
        cases.append(("缺一条指标", miss, []))
        # 4 公式被手改
        dirty = json.loads(json.dumps(base))
        dirty["metrics"][one]["expr"] = "sum(whatever)"
        cases.append(("公式被手改", dirty, []))
        # 5 corpus 写 metric_caliber
        cases.append(("corpus 声明 metric_caliber", base, corpus_dir_with(FORBIDDEN_KIND, "口径见下\n")))
        # 6 corpus 缺 front matter
        cases.append(("corpus 缺 kind", base, corpus_dir_with(None, "政策正文\n")))
        # 7 corpus 正文抄公式
        cases.append(("corpus 抄公式", base, corpus_dir_with("faq", f"{cn} 按 {expr} 计算\n")))

        ok = True
        for i, (label, cal, files) in enumerate(cases, 1):
            errs = check(schema, cal, files)
            caught = bool(errs)
            print(f"  {'PASS' if caught else 'FAIL'}  反例{i} {label}："
                  f"{errs[0][:100] if errs else '**没拦住**'}")
            ok = ok and caught

        # 正向：干净语料必须通过
        clean = corpus_dir_with("faq", "分成条款怎么走审批？先提交用印单，再财经复核。\n")
        errs = check(schema, base, clean)
        print(f"  {'PASS' if not errs else 'FAIL'}  正例 干净语料：{errs[:1] if errs else '通过'}")
        ok = ok and not errs

        print(f"\n反向自测 {'全部拦下' if ok else '有漏'}（{len(cases)} 类违规 + 1 类正例）")
        return 0 if ok else 1
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# --------------------------------------------------------------------------- main
def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true", help="只校验，不生成")
    ap.add_argument("--selftest", action="store_true", help="反向自测：违规必须被拦下")
    args = ap.parse_args()

    if args.selftest:
        return selftest()

    schema = load_json(SCHEMA)
    if schema is None:
        print(f"缺 {SCHEMA}，先跑 `uv run python semantic/loader.py`", file=sys.stderr)
        return 2

    if not args.check:
        cal = build_caliber(schema)
        BUILD.mkdir(exist_ok=True)
        CALIBER.write_text(json.dumps(cal, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"已生成 {CALIBER.relative_to(ROOT)}：{len(cal['metrics'])} 条指标口径"
              f"（指纹 {cal['meta']['schema_fingerprint']}）")

    errs = check(schema, load_json(CALIBER), corpus_files(ROOT))
    if errs:
        print(f"\n口径单一来源校验 FAIL（{len(errs)} 条）：", file=sys.stderr)
        for e in errs:
            print(f"  · {e}", file=sys.stderr)
        return 1

    print(f"口径单一来源校验 PASS：{len(schema.get('metrics') or [])} 个指标各一份派生正文，"
          f"corpus 无手写口径")
    return 0


if __name__ == "__main__":
    sys.exit(main())
