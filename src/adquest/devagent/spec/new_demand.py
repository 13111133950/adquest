#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Analyst 新需求起草（阶段 8.7 / 方案 A）：LLM 起草 + 严格校验 + 人工审批冻结兜底。

当业务需求没有命中已注册任务集（相似度 ≤ 90% 或目标表未上线）时，不再只给候选，
而是让生成档模型（``qwen4-35b-a3b``，绝不升 Max）按语义层目录起草一份新 spec，
再走与既有链路完全相同的强制校验：

  1. ``validate_spec``：字段齐全 / 表名命名 / 源表与指标必须存在于语义层 /
     PII 永不出现 / restricted 须显式授权 / build 计划结构 + 语义层逐列对照；
  2. ``analyst._build_output_columns``：输出列的类型与中文名从语义层确定性派生
     （不让模型编造列类型）；
  3. ``developer.plan_build + build_ddl + build_load_sql``：预演 Developer 最小闭环
     （能生成 DDL / 装载 SQL 才算过，仍不执行）；
  4. ``tester.derive_tests``：验收判据全部能被自动用例覆盖（fixed_criteria 无 manual），
     否则 Reviewer 的 test_coverage 规则必然打回，这里提前拦下。

校验失败时把错误列表回喂给模型重试（默认 1 次重试）；仍失败就抛 ``NewDemandError``
（草案不落盘、会话停在 routed_develop）。校验通过也只是**草案**——冻结必须经
人工审批①（``workflow.approve_spec``）写 manifest 确认人 / 时间 / sha256。

usage::
    python -m adquest.devagent.spec.new_demand --text "按游戏和渠道看每天的流量表现" [--json]
"""

from __future__ import annotations

import argparse
import copy
import json
import re
import sys
import uuid
from datetime import datetime
from pathlib import Path

import duckdb

from ...generation import llm
from . import analyst, validate as spec_validate

MAX_ATTEMPTS = 2
MAX_TOKENS = 2800
DEFAULT_TASK_PREFIX = "N"
_ALLOWED_TOP = ("target", "source_tables", "metrics", "refresh_range", "build", "restricted_columns")

# 「最近 N 天」由**代码**从需求原文读，不交给模型判断（2026-12-17 修）。
# 为什么不信模型：prompt 第 6 条已写明 last_n 的格式，实测仍反复给 full——
# 而 full 与 last_n 在数据上差几百个分区，SQL 全合法、不报错，只是答案错。
# 纪律 3「时间边界由代码算，不交给模型口算」本来就是这个意思，之前只落实在 SQL 侧没落实到窗口侧。
_CN_NUM = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6,
           "七": 7, "八": 8, "九": 9, "十": 10}
_LAST_N_PATTERNS = (
    re.compile(r"(?:最近|近|过去)\s*(\d+)\s*(?:个)?\s*(?:天|日)"),
    re.compile(r"(?:最近|近|过去)\s*([一二两三四五六七八九十]{1,3})\s*(?:个)?\s*(?:天|日)"),
)


def _cn_to_int(raw: str) -> int:
    """中文数字 → int。支持「七」「十」「十五」「三十」「九十」这类窗口常见写法。"""
    if not raw:
        return 0
    if raw == "十":
        return 10
    if "十" in raw:
        head, _, tail = raw.partition("十")
        tens = _CN_NUM.get(head, 1) if head else 1
        ones = _CN_NUM.get(tail, 0) if tail else 0
        return tens * 10 + ones
    total = 0
    for ch in raw:
        total = total * 10 + _CN_NUM.get(ch, 0)
    return total


def extract_last_n(text: str) -> int | None:
    """从需求原文里读「最近 N 天」。读不到返回 None（不猜、不默认）。"""
    q = str(text or "")
    for pat in _LAST_N_PATTERNS:
        m = pat.search(q)
        if m:
            raw = m.group(1)
            n = int(raw) if raw.isdigit() else _cn_to_int(raw)
            return n if n > 0 else None
    return None


class NewDemandError(Exception):
    """新需求起草失败（模型输出不合规且重试仍失败 / 调用失败）。"""

    def __init__(self, message: str, *, errors: list[str] | None = None,
                 log: list[dict] | None = None):
        super().__init__(message)
        self.errors = list(errors or [])
        self.log = list(log or [])


def new_task_id() -> str:
    """新需求任务号：``N<yymmdd>_<4位hex>``（与已注册任务 A1–D5 区分，validate 已放行）。"""
    return f"{DEFAULT_TASK_PREFIX}{datetime.now().strftime('%y%m%d')}_{uuid.uuid4().hex[:4]}"


# --------------------------------------------------------------------------- #
# Prompt 构建（语义层紧凑目录 + build DSL 规则 + 示例）
# --------------------------------------------------------------------------- #
def _catalog(sem: dict) -> str:
    lines: list[str] = ["### 表（只能用这些表；列格式 名称(类型,中文名)[标记]）"]
    for name, tab in (sem.get("tables") or {}).items():
        if tab.get("expose", True) is False:
            continue
        cols = []
        for c in tab.get("columns") or []:
            marks = []
            exp = c.get("exposure", "query")
            if exp != "query":
                marks.append(exp)
            if c.get("additive") is False:
                marks.append("非可加")
            if c.get("enum"):
                marks.append("枚举:" + "/".join(str(k) for k in c["enum"]))
            tag = ("[" + ",".join(marks) + "]") if marks else ""
            cols.append(f"{c['n']}({c.get('type', 'string')},{c.get('cn', '')}){tag}")
        keys = tab.get("unique_keys") or []
        lines.append(
            f"- {name} | {tab.get('cn', '')} | 粒度声明={tab.get('grain', '')} | "
            f"唯一键={json.dumps(keys, ensure_ascii=False)} | 列：" + "，".join(cols))
    lines.append("")
    lines.append("### 指标（metrics 只能引用这里的 name；不能新增指标）")
    for name, m in (sem.get("metrics") or {}).items():
        lines.append(
            f"- {name} | {m.get('cn', '')} | 表={m.get('table', '')} | "
            f"grains={','.join(m.get('grains') or [])} | windows={','.join(str(w) for w in (m.get('windows') or []))} | "
            f"expr={m.get('expr', '')} | aliases={','.join(str(a) for a in (m.get('aliases') or []))}")
    return "\n".join(lines)


def _system_prompt() -> str:
    return (
        "你是一名资深数仓研发 Analyst。系统会给你一条业务需求原文和一个语义层目录（表 / 字段 / 指标），"
        "你要产出**一份符合 spec 契约的新需求规格草案 JSON**（不写 SQL、不冻结）。\n"
        "\n"
        "必须严格遵守（任何一条不满足都会被校验器拒绝并退回修改）：\n"
        "1. 只输出一个 JSON 对象，不要解释文字；可放在 ```json 代码块里。\n"
        "2. 只能使用语义层目录里存在的表、字段、指标名；禁止编造表 / 列 / 指标；禁止新增指标。\n"
        "3. PII 列永不允许出现；restricted 列仅在需求确需时使用，且必须把列名放进 restricted_columns。\n"
        "4. 目标表 target：layer ∈ mid|adm|dim；table 命名 (mid|adm|dim)_[a-z0-9_]+(_1d|_ds|_df)，"
        "前缀与 layer 一致，且不能与目录已有表重名；grain 用 \" × \" 连接，必须包含 dt，"
        "每个粒度键都必须能在基线表 / 维表带入列里找到。\n"
        "5. source_tables 必须与 build.sources 的 table 集合完全一致（顺序不限）。\n"
        "6. refresh_range：默认 {\"mode\":\"full\"}；需求明确说近 N 天用 {\"mode\":\"last_n\",\"n\":N}；"
        "明确说某段日期用 {\"mode\":\"range\",\"start_dt\":\"yyyyMMdd\",\"end_dt\":\"yyyyMMdd\"}。\n"
        "7. 必须提供 build 构建计划（所有计算显式声明，不做隐式推导）：\n"
        "   - build.sources: [{\"alias\":\"s1\",\"table\":\"源表名\"}]（alias 自定，短标识）\n"
        "   - build.joins（可选，仅星型/维表扩展）：所有 join 的 left 必须是同一条基线 alias；维表 join 写在度量 join 之前。\n"
        "       · 维表带列 join: {\"left\":\"s1\",\"right\":\"g\",\"keys\":[\"game_id\"],\"how\":\"left\",\"columns\":[\"industry_id\"]}\n"
        "         —— 键必须覆盖右表 unique_keys 中的一组；右表含 dt 时 keys 必须含 dt。"
        "维表带入列只应作为**粒度键**或后续 join 键；不要把维表带入列作为非粒度输出列。\n"
        "       · 度量星型 join: {\"left\":\"s1\",\"right\":\"m\",\"keys\":[\"industry_id\",\"dt\"],\"how\":\"left\"}\n"
        "         —— 不带 columns；右表先按 keys 聚合再挂回基线；keys 必须是粒度键子集且包含 dt；"
        "右表 alias 必须在 day_columns 中出现。\n"
        "   - build.day_columns: [{\"name\":\"输出列名\",\"alias\":\"s1\",\"col\":\"源表列名\",\"agg\":\"sum|max|count_distinct\",\"filter\":{\"列\":\"字面量\"}}]\n"
        "     （agg 省略默认 sum；filter 可选；UV/用户数类字段不要盲目 sum，按字段含义用 max 或 count_distinct）\n"
        "   - build.window_columns: [{\"name\":\"w_7d\",\"base\":\"day 列 name\",\"days\":7,\"avg\":false}]\n"
        "     （滚动窗口：基于 day 列近 N 天合计；avg=true 为近 N 天日均）\n"
        "   - build.ratio_columns: [{\"name\":\"比率列名\",\"num\":\"列名\",\"den\":\"列名\"}]\n"
        "     （分子/分母必须引用 day/window 列；除零自动 NULLIF 处理）\n"
        "   - build.add_columns: [{\"name\":\"合计列名\",\"terms\":[\"列 A\",\"列 B\"]}]（若干 day 列相加）\n"
        "   - build.output_columns: 输出列名数组（非空、不重复、必须包含全部粒度键）；"
        "每个列名只能是 粒度键 / day / window / ratio / add 列之一。\n"
        "8. **不要输出** spec.output_columns / acceptance / raw / task_id / schema_version / partition / mapping"
        "（系统会按 build 自动派生输出列类型与中文名并补全）；顶层只输出：target、source_tables、metrics、"
        "refresh_range、build、restricted_columns（可选）。\n"
        "9. metrics：引用目录里的指标 name（可带窗口后缀如 ad_cost_7d）数组，没有就写 []。\n"
        "10. 最小闭环原则：能单源表聚合就不 join；需求涉及多源时按 join 规则显式声明，不要写未声明连接。"
    )


def _user_prompt(text: str, sem: dict, tid: str) -> str:
    examples = (
        "【示例 1（单源聚合）】\n"
        "需求：按游戏和渠道统计每天的流量（DAU、新增、活跃、付费用户）\n"
        "```json\n"
        "{\n"
        "  \"target\": {\"layer\": \"mid\", \"table\": \"mid_traffic_channel_1d\", \"grain\": \"game_id × channel × dt\"},\n"
        "  \"source_tables\": [\"mid_traffic_1d\"],\n"
        "  \"metrics\": [\"new_uv\"],\n"
        "  \"refresh_range\": {\"mode\": \"full\"},\n"
        "  \"build\": {\n"
        "    \"sources\": [{\"alias\": \"t\", \"table\": \"mid_traffic_1d\"}],\n"
        "    \"day_columns\": [\n"
        "      {\"name\": \"dau\", \"alias\": \"t\", \"col\": \"dau\", \"agg\": \"sum\"},\n"
        "      {\"name\": \"new_uv\", \"alias\": \"t\", \"col\": \"new_uv\", \"agg\": \"sum\"},\n"
        "      {\"name\": \"active_uv\", \"alias\": \"t\", \"col\": \"active_uv\", \"agg\": \"sum\"},\n"
        "      {\"name\": \"pay_uv\", \"alias\": \"t\", \"col\": \"pay_uv\", \"agg\": \"sum\"}\n"
        "    ],\n"
        "    \"output_columns\": [\"game_id\", \"channel\", \"dt\", \"dau\", \"new_uv\", \"active_uv\", \"pay_uv\"]\n"
        "  }\n"
        "}\n"
        "```\n"
        "\n"
        "【示例 2（维表两跳汇聚到行业粒度，只带入粒度键）】\n"
        "需求：按行业看每天的流量 DAU 与新增用户数\n"
        "```json\n"
        "{\n"
        "  \"target\": {\"layer\": \"mid\", \"table\": \"mid_industry_traffic_1d\", \"grain\": \"industry_id × dt\"},\n"
        "  \"source_tables\": [\"mid_traffic_1d\", \"dim_game_df\", \"dim_principle_df\"],\n"
        "  \"metrics\": [\"new_uv\"],\n"
        "  \"refresh_range\": {\"mode\": \"full\"},\n"
        "  \"build\": {\n"
        "    \"sources\": [\n"
        "      {\"alias\": \"t\", \"table\": \"mid_traffic_1d\"},\n"
        "      {\"alias\": \"g\", \"table\": \"dim_game_df\"},\n"
        "      {\"alias\": \"p\", \"table\": \"dim_principle_df\"}\n"
        "    ],\n"
        "    \"joins\": [\n"
        "      {\"left\": \"t\", \"right\": \"g\", \"keys\": [\"game_id\"], \"how\": \"left\", \"columns\": [\"principle_id\"]},\n"
        "      {\"left\": \"t\", \"right\": \"p\", \"keys\": [\"principle_id\"], \"how\": \"left\", \"columns\": [\"industry_id\"]}\n"
        "    ],\n"
        "    \"day_columns\": [\n"
        "      {\"name\": \"dau\", \"alias\": \"t\", \"col\": \"dau\", \"agg\": \"sum\"},\n"
        "      {\"name\": \"new_uv\", \"alias\": \"t\", \"col\": \"new_uv\", \"agg\": \"sum\"}\n"
        "    ],\n"
        "    \"output_columns\": [\"industry_id\", \"dt\", \"dau\", \"new_uv\"]\n"
        "  }\n"
        "}\n"
        "```\n"
    )
    return (
        "【业务需求原文】\n" + text + "\n\n"
        "【新需求任务号（系统会写入 task_id，你无需输出）】" + tid + "\n\n"
        "【语义层目录】\n" + _catalog(sem) + "\n\n"
        + examples +
        "\n请根据业务需求原文输出新需求规格 JSON（只输出一个 JSON 对象，不要解释）。"
    )


def _repair_prompt(errs: list[str]) -> str:
    lines = "\n".join(f"- {e}" for e in errs[:14])
    return (
        "上面的 JSON 未通过校验器（或无法生成开发计划 / 测试用例），错误如下：\n" + lines +
        "\n请逐条修正后重新输出**完整**的 JSON（仍只输出一个 JSON 对象，不要解释）。"
    )


# --------------------------------------------------------------------------- #
# 解析 / 规范化 / 验收判据模板
# --------------------------------------------------------------------------- #
def _extract_json(text: str) -> dict:
    raw = str(text or "").strip()
    m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", raw, re.S)
    if m:
        raw = m.group(1)
    else:
        i, j = raw.find("{"), raw.rfind("}")
        if i >= 0 and j > i:
            raw = raw[i:j + 1]
    try:
        doc = json.loads(raw)
    except Exception as exc:  # noqa: BLE001
        raise NewDemandError(f"模型输出不是合法 JSON：{exc}") from exc
    if not isinstance(doc, dict):
        raise NewDemandError("模型输出的 JSON 顶层不是对象")
    return doc


def _grain_keys(grain: str) -> list[str]:
    return [x.strip() for x in re.split(r"\s*×\s*|\s+[xX]\s+", str(grain or "")) if x.strip()]


def _clean_build(b: dict) -> dict:
    """只保留 build 允许的字段，去掉模型可能多写的说明字段。"""
    allowed = ("sources", "joins", "day_columns", "window_columns", "ratio_columns",
               "add_columns", "reconcile_columns", "output_columns")
    out = {k: copy.deepcopy(b[k]) for k in allowed if k in b}
    for j in out.get("joins") or []:
        if isinstance(j, dict):
            j.setdefault("how", "left")
    return out


def _acceptance(spec: dict) -> list[str]:
    """按 build 生成标准验收判据（措辞对齐 tester._criteria_coverage 关键词，保证全部自动覆盖）。"""
    grain = _grain_keys((spec.get("target") or {}).get("grain", ""))
    b = spec.get("build") or {}
    outs = [oc["name"] for oc in (spec.get("output_columns") or [])]
    out_set = set(outs)
    day_names = {d.get("name") for d in (b.get("day_columns") or []) if isinstance(d, dict)}
    win_names = {w.get("name") for w in (b.get("window_columns") or []) if isinstance(w, dict)}
    ratio_names = {r.get("name") for r in (b.get("ratio_columns") or []) if isinstance(r, dict)}
    add_names = {a.get("name") for a in (b.get("add_columns") or []) if isinstance(a, dict)}
    measures = (day_names | win_names | ratio_names | add_names) & out_set
    acc = ["沙箱建表成功", f"主键（{', '.join(grain)}）唯一"]
    if measures:
        acc.append("全部度量列与源表逐列对账一致（条件聚合 / 滚动窗口 / 比率按同一口径复算）")
    dim_cols: list[str] = []
    for j in b.get("joins") or []:
        if not isinstance(j, dict) or not isinstance(j.get("columns"), list):
            continue
        if not set(j.get("keys") or []) <= set(grain):
            continue
        for c in j["columns"]:
            if c in out_set and c not in grain and c not in dim_cols:
                dim_cols.append(c)
    if dim_cols:
        acc.append("维表带入列取值与维表一致（取自维表）")
    extra = [n for n in outs if n not in grain and n not in measures and n not in dim_cols]
    if extra:
        acc.append(f"输出保留 {'、'.join(extra)}")
    acc.append("dt 跨度与源表窗口一致")
    return acc


def normalize_spec(doc: dict, text: str, tid: str, sem: dict) -> dict:
    """模型输出的精简 JSON → 完整 spec（补全 schema_version/task_id/raw/partition/output_columns/acceptance）。"""
    if not isinstance(doc, dict):
        raise NewDemandError("模型输出不是 JSON 对象")
    target_raw = doc.get("target")
    if not isinstance(target_raw, dict):
        raise NewDemandError("缺 target 对象（需含 layer/table/grain）")
    table = str(target_raw.get("table") or "").strip()
    layer = str(target_raw.get("layer") or "").strip() or table.split("_", 1)[0]
    grain = str(target_raw.get("grain") or "").strip()
    target = {"layer": layer, "table": table, "grain": grain}

    st = doc.get("source_tables")
    if not isinstance(st, list):
        raise NewDemandError("source_tables 必须是字符串数组")
    source_tables: list[str] = []
    for x in st:
        sx = str(x).strip()
        if sx and sx not in source_tables:
            source_tables.append(sx)

    metrics_in = doc.get("metrics")
    metrics: list[dict] = []
    if isinstance(metrics_in, list):
        seen_m: set[str] = set()
        for item in metrics_in:
            if isinstance(item, str):
                name = item
            elif isinstance(item, dict) and isinstance(item.get("name"), str):
                name = item["name"]
            else:
                continue
            name = name.strip()
            if name and name not in seen_m:
                seen_m.add(name)
                metrics.append({"name": name})
    elif metrics_in is not None:
        raise NewDemandError("metrics 必须是数组")

    rr = doc.get("refresh_range")
    if isinstance(rr, str):
        rr = {"mode": rr}
    if not isinstance(rr, dict):
        rr = {"mode": "full"}
    refresh = {k: rr[k] for k in ("mode", "n", "start_dt", "end_dt") if k in rr} or {"mode": "full"}
    # 需求原文说了「最近 N 天」，就以原文为准（模型给 full 也改回来）：
    # 原文没说的不补，原文说清的不让模型覆盖——窗口错不会报错，只会让答案错。
    said_n = extract_last_n(text)
    if said_n and refresh.get("mode") != "range":
        refresh = {"mode": "last_n", "n": said_n}
    elif refresh.get("mode") == "last_n":
        try:
            if int(refresh.get("n") or 0) <= 0:
                raise ValueError
        except (TypeError, ValueError):
            raise NewDemandError(f"refresh_range.mode=last_n 但 n 非法：{rr!r}") from None

    build_in = doc.get("build")
    if not isinstance(build_in, dict):
        raise NewDemandError("缺 build 构建计划（新需求必须显式声明 build）")
    build = _clean_build(build_in)
    oc_names = build.get("output_columns")
    if not isinstance(oc_names, list) or not oc_names:
        raise NewDemandError("build.output_columns 必须是非空列名数组")
    build["output_columns"] = [str(x).strip() for x in oc_names]

    entry_like = {"target_grain": grain}
    try:
        ocs = analyst._build_output_columns(entry_like, sem, build)
    except Exception as exc:  # noqa: BLE001
        # 输出列派生失败时先用语义层校验取具体错误（如「列 xxx 不在表 y」），给模型可修复的反馈
        prelim = {
            "schema_version": "1", "task_id": tid, "raw": {"business_ask": text, "source": "业务方"},
            "target": target, "partition": {"column": "dt", "format": "yyyyMMdd"},
            "source_tables": source_tables, "metrics": metrics,
            "output_columns": [{"name": str(x), "type": "string", "cn": str(x)} for x in build["output_columns"]],
            "refresh_range": refresh, "acceptance": [], "mapping": {},
            "build": build,
        }
        if isinstance(doc.get("restricted_columns"), list) and doc.get("restricted_columns"):
            prelim["restricted_columns"] = [str(x).strip() for x in doc["restricted_columns"] if str(x).strip()]
        try:
            pre_errs = spec_validate.validate_spec(prelim, sem=sem)
        except Exception:  # noqa: BLE001
            pre_errs = []
        detail = "；".join(pre_errs[:6]) if pre_errs else f"{type(exc).__name__}: {exc}"
        raise NewDemandError(f"输出列无法从 build 派生：{detail}") from exc
    build["output_columns"] = [oc["name"] for oc in ocs]

    spec: dict = {
        "schema_version": "1",
        "task_id": tid,
        "raw": {"business_ask": text, "source": "业务方"},
        "target": target,
        "partition": {"column": "dt", "format": "yyyyMMdd"},
        "source_tables": source_tables,
        "metrics": metrics,
        "output_columns": ocs,
        "refresh_range": refresh,
        "acceptance": [],
        "mapping": analyst.semantic_hits(text, sem),
        "build": build,
    }
    rcols = doc.get("restricted_columns")
    if isinstance(rcols, list) and rcols:
        spec["restricted_columns"] = [str(x).strip() for x in rcols if str(x).strip()]
    spec["acceptance"] = _acceptance(spec)
    return spec


# --------------------------------------------------------------------------- #
# 校验（validate_spec + Developer 预演 + 测试派生覆盖）
# --------------------------------------------------------------------------- #
def _source_span(sources: list[str], sem: dict) -> tuple[str, str]:
    dated = [s for s in sources
             if s in sem["tables"] and any(c["n"] == "dt" for c in sem["tables"][s]["columns"])]
    if not dated:
        raise NewDemandError("源表都没有 dt 分区列，无法确定回刷窗口")
    con = duckdb.connect(str(spec_validate.ROOT / "adquest.duckdb"), read_only=True)
    try:
        lo, hi = None, None
        for s in dated:
            row = con.execute(f"SELECT MIN(dt), MAX(dt) FROM adadm.{s}").fetchone()
            if not row or row[0] is None or row[1] is None:
                raise NewDemandError(f"源表 adadm.{s} 无数据，无法确定时间跨度")
            lo = str(row[0]) if lo is None else min(lo, str(row[0]))
            hi = str(row[1]) if hi is None else max(hi, str(row[1]))
        return str(lo), str(hi)
    finally:
        con.close()


def _read_rows(sql: str):
    """只读连接跑一条查询并返回全部行（供 recent_partitions 复用同一分区取法）。"""
    con = duckdb.connect(str(spec_validate.ROOT / "adquest.duckdb"), read_only=True)
    try:
        return con.execute(sql).fetchall()
    finally:
        con.close()


def validate_new_spec(spec: dict, *, sem: dict | None = None) -> list[str]:
    """新需求 spec 的完整预检：结构/语义层校验 + Developer SQL 生成预演 + 用例派生覆盖。

    返回错误列表（空 = 通过）。只读、不落盘、不执行 SQL。
    """
    sem = sem or spec_validate.load_semantics()
    errs = list(spec_validate.validate_spec(spec, sem=sem))
    if errs:
        return errs
    try:
        from .. import developer
        plan = developer.plan_build(spec, sem)
        ddl = developer.build_ddl(plan)
        span = _source_span(list(spec.get("source_tables") or []), sem)
        window = developer.resolve_window(
            spec["refresh_range"], span,
            partitions=developer.recent_partitions(
                lambda q: _read_rows(q), list(spec.get("source_tables") or [])))
        load_sql = developer.build_load_sql(plan, window)
        # 静态校验也放进预演：白名单列 / 方言 / 受限列授权 / 命名等问题若等到 Developer 才报，
        # 草案已经冻结，只能靠打回重修空耗次数（2026-12-17 N261217_dda9 实测）。
        static_errs = developer.validate_output(spec, plan, ddl, load_sql, window)
        if static_errs:
            errs.append("Developer 静态校验未通过（预演）：" + "；".join(static_errs[:8]))
            return errs
    except Exception as exc:  # noqa: BLE001
        errs.append(f"Developer 预演失败：{type(exc).__name__}: {exc}")
        return errs
    try:
        from .. import tester
        doc = tester.derive_tests(spec, sem=sem)
        manual = [f"{f.get('id')}「{str(f.get('text', ''))[:40]}」"
                  for f in (doc.get("fixed_criteria") or []) if f.get("status") != "covered"]
        if manual:
            errs.append("验收判据未被自动用例覆盖（Reviewer 会按 test_coverage 打回）：" + "；".join(manual))
    except Exception as exc:  # noqa: BLE001
        errs.append(f"测试用例派生失败：{type(exc).__name__}: {exc}")
    return errs


# --------------------------------------------------------------------------- #
# 起草入口
# --------------------------------------------------------------------------- #
def _usage(reply, model: str) -> dict:
    return {
        "model": getattr(reply, "model", model),
        "prompt_tokens": int(getattr(reply, "prompt_tokens", 0) or 0),
        "completion_tokens": int(getattr(reply, "completion_tokens", 0) or 0),
        "latency_ms": int(getattr(reply, "latency_ms", 0) or 0),
    }


def draft_new_spec(text: str, *, task_id: str | None = None, sem: dict | None = None,
                   model: str | None = None, max_attempts: int = MAX_ATTEMPTS,
                   chat_fn=None) -> dict:
    """业务需求 → 新 spec 草案（LLM 起草 + 严格校验 + 失败带错误重试）。

    返回 ``{spec, task_id, attempts, model, usage, log, errors}``；仍失败抛 ``NewDemandError``。
    只调用生成档模型（默认 ``llm.PRIMARY_MODEL``），升级档（ESCALATE_MODEL）一律拒。
    """
    text = str(text or "").strip()
    if not text:
        raise NewDemandError("需求原文不能为空")
    sem = sem or spec_validate.load_semantics()
    tid = task_id or new_task_id()
    use_model = model or llm.PRIMARY_MODEL
    if use_model == llm.ESCALATE_MODEL:
        raise NewDemandError(
            f"新需求起草禁止使用升级档 {llm.ESCALATE_MODEL}（需用户明确确认；默认用 {llm.PRIMARY_MODEL}）")
    chat_fn = chat_fn or llm.chat
    messages = [
        {"role": "system", "content": _system_prompt()},
        {"role": "user", "content": _user_prompt(text, sem, tid)},
    ]
    log: list[dict] = []
    last_errs: list[str] = []
    last_usage: dict = {}
    attempts = max(int(max_attempts), 1)
    for attempt in range(1, attempts + 1):
        try:
            reply = chat_fn(messages, model=use_model, temperature=0.0, max_tokens=MAX_TOKENS)
        except llm.NeedsApproval:
            raise
        except Exception as exc:  # noqa: BLE001
            raise NewDemandError(f"调用模型失败：{type(exc).__name__}: {exc}", errors=[str(exc)], log=log) from exc
        usage = _usage(reply, use_model)
        last_usage = usage
        spec = None
        try:
            doc = _extract_json(reply.text)
            spec = normalize_spec(doc, text, tid, sem)
            errs = validate_new_spec(spec, sem=sem)
        except NewDemandError as exc:
            errs = [str(exc)]
        except Exception as exc:  # noqa: BLE001
            errs = [f"{type(exc).__name__}: {exc}"]
        log.append({"attempt": attempt, "ok": not errs, "errors": errs[:14], "usage": usage})
        if not errs:
            return {"spec": spec, "task_id": tid, "attempts": attempt, "model": usage["model"],
                    "usage": usage, "log": log, "errors": []}
        last_errs = errs
        if attempt < attempts:
            messages = messages + [
                {"role": "assistant", "content": reply.text},
                {"role": "user", "content": _repair_prompt(errs)},
            ]
    raise NewDemandError(
        f"新需求 DDL 起草失败（已尝试 {attempts} 次，仍未通过校验）：" + "；".join(last_errs[:6]),
        errors=last_errs, log=log)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Analyst 新需求起草（LLM + 严格校验）")
    ap.add_argument("--text", required=True, help="业务需求原文")
    ap.add_argument("--json", action="store_true", help="输出完整 JSON")
    args = ap.parse_args(argv)
    try:
        res = draft_new_spec(args.text)
    except NewDemandError as exc:
        print(f"FAIL {exc}")
        for e in exc.errors[:10]:
            print("  -", e)
        return 1
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2, default=str))
    else:
        sp = res["spec"]
        print(f"OK {sp['task_id']} · {sp['target']['table']} · {sp['target']['grain']} · "
              f"{len(sp['output_columns'])} 列 · 第 {res['attempts']} 次通过校验")
        print(json.dumps(sp, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
