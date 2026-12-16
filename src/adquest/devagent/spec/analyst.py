#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Analyst（阶段 1）：把业务需求原文翻成数据语言 → spec.json → 人工确认后冻结。

只做一件事：读 ``eval/tasks.yaml`` 的一条任务，产出符合 ``spec.schema.json`` 的规格：
  需求原文（raw 逐字留档）/ 目标层 / 表名 / 粒度 / 分区 / 涉及表 / 指标引用（只写
  semantic/metrics.yaml 的名字）/ 输出列 / 回刷范围 refresh_range / 验收条件，
  外加「业务原话 → 语义层表 / 字段 / 指标」映射 mapping（只查共用语义层）。

三条纪律落在代码里：
  1. **缺字段必须反问，不许猜**：D 类负例走 ``route_negative`` → 反问 / 拒答 / 转项目二，
     不产出任何 SQL、不造 spec。
  2. **冻结用「状态文件 + 校验和」表达**：``freeze`` 必须 confirm=True（人工确认），
     写 ``<out>/<task_id>.json`` + ``manifest.json``（sha256）；``load_frozen`` 回读校验，
     文件被改一个字节就拒绝（下游只读）。
  3. **引用不存在的指标由校验器拦下**：新增指标（C 类）必须标 ``new: true``，
     其余未知指标名一律经 ``validate.validate_spec`` 报错，不进冻结目录。

C5（流程守卫型，非单表）不进 spec 契约：它是守卫任务，验收是 ``loader.py`` /
``check_naming.py`` 两条命令全绿，不涉及单表回刷。

用法：
  python -m adquest.devagent.spec.analyst                      # 只打印 20 条任务的去向
  python -m adquest.devagent.spec.analyst --draft --out build/devagent/specs
  python -m adquest.devagent.spec.analyst --freeze --confirm --out build/devagent/specs
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import re
import sys
from datetime import datetime
from pathlib import Path

import yaml

from . import validate

DEV = Path(__file__).resolve().parents[1]
TASKS = DEV / "eval" / "tasks.yaml"
DEFAULT_OUT = validate.ROOT / "build" / "devagent" / "specs"
SCHEMA_VERSION = "1"


class SpecError(Exception):
    """DDL 定义不合规 / 冻结被改 / 未确认。"""


class ApprovalError(SpecError):
    """读前审批校验失败：冻结记录缺确认人 / 缺确认时间 / 时间不合法（未经人工确认不许读入链路）。"""


def load_tasks() -> list[dict]:
    data = yaml.safe_load(TASKS.read_text(encoding="utf-8")) or {}
    return data.get("entries", [])


def is_spec_task(entry: dict) -> bool:
    """是否属于 spec 契约覆盖的单表任务（D 负例与 C5 流程守卫不产 spec）。"""
    if entry.get("category") == "D":
        return False
    return bool(validate.TABLE_RE.match(str(entry.get("target_table") or "")))


# --------------------------------------------------------------------------- #
# 语义层映射（原话 → 表 / 字段 / 指标）
# --------------------------------------------------------------------------- #
def _semantic_index(sem: dict) -> list[tuple[str, str, str]]:
    """构建 (term, kind, target) 词表：指标名/中文名/别名、表中文名、字段中文名/字段名。"""
    terms: list[tuple[str, str, str]] = []

    def add(term: str, kind: str, target: str):
        term = (term or "").strip()
        if len(term) >= 2:
            terms.append((term, kind, target))

    for mname, m in sem["metrics"].items():
        add(mname, "metric", mname)
        cn = m.get("cn", "") or ""
        add(cn, "metric", mname)
        for part in re.split(r"\s*/\s*", cn):   # 「买变比 / ROI」拆开，ROI 也能命中
            add(part, "metric", mname)
        for a in m.get("aliases") or []:
            add(str(a), "metric", mname)
    for tname, t in sem["tables"].items():
        add(tname, "table", tname)
        add(t.get("cn", ""), "table", tname)
        for c in t.get("columns", []):
            if c.get("exposure", "query") != "query":
                continue  # 只映射可查询列；restricted / pii 不进原话映射
            add(c["n"], "field", c["n"])
            add(c.get("cn", ""), "field", c["n"])
    # 长的词优先，避免「消耗」抢先命中「消耗量」类更长别名
    terms.sort(key=lambda x: (-len(x[0]), x[0]))
    return terms


def semantic_hits(text: str, sem: dict) -> list[dict]:
    """在原话里找语义层词命中，返回 [{term, kind, target}] 按首次出现排序。"""
    hits: list[dict] = []
    taken: set[tuple[str, str]] = set()
    for term, kind, target in _semantic_index(sem):
        pos = text.find(term)
        if pos < 0:
            continue
        key = (kind, target)          # 同一目标只留原话里最先出现的那个词
        if key in taken:
            continue
        taken.add(key)
        hits.append((pos, {"term": term, "kind": kind, "target": target}))
    hits.sort(key=lambda x: (x[0], x[1]["kind"], x[1]["target"]))
    return [h for _, h in hits]


def _detected_metrics(entry: dict, sem: dict, mapping: list[dict]) -> list[dict]:
    """从验收 / 备注 / 原话映射里取指标引用（只写 metrics.yaml 名字）。

    - 显式出现的指标名（带可选窗口后缀，如 roi_7d / ad_cost_1d）
    - 原话映射命中的 metric（业务说法 → 指标名）
    - C 类新增指标：验收里「新增 xxx」标 new: true
    """
    text = " ".join([entry.get("raw", "")] + list(entry.get("acceptance") or [])
                    + ([entry["note"]] if entry.get("note") else []))
    found: dict[tuple[str, str | None], dict] = {}

    metric_names = sorted(sem["metrics"], key=len, reverse=True)
    for name in metric_names:
        m = sem["metrics"][name]
        windows = [str(w) for w in (m.get("windows") or [])]
        pattern = r"(?<![a-z0-9_])" + re.escape(name) + r"(?:_(" + "|".join(
            re.escape(w) for w in sorted(windows, key=len, reverse=True)
        ) + r"))?(?![a-z0-9_])" if windows else \
            r"(?<![a-z0-9_])" + re.escape(name) + r"(?![a-z0-9_])"
        for mm in re.finditer(pattern, text):
            win = mm.group(1) if windows and mm.lastindex else None
            key = (name, win)
            found.setdefault(key, {"name": name, **({"window": win} if win else {})})

    for h in mapping:
        if h["kind"] == "metric":
            found.setdefault((h["target"], None), {"name": h["target"]})

    # C 类新增指标：「新增 pay_rate_7d」
    if entry.get("category") == "C":
        for acc in entry.get("acceptance") or []:
            for mm in re.finditer(r"新增[^\w]{0,4}([a-z][a-z0-9_]+)", acc):
                name = mm.group(1)
                if name in sem["metrics"]:
                    continue
                win = None
                mw = re.search(r"_(\d+d|24h)$", name)
                if mw:
                    win = mw.group(1)
                item = {"name": name, "new": True}
                if win:
                    item["window"] = win
                found.setdefault((name, win), item)

    return [found[k] for k in sorted(found, key=lambda k: (k[0], k[1] or ""))]


def _output_columns(entry: dict, sem: dict) -> list[dict]:
    """从粒度键 (+) 原文 / 验收 / 备注里出现的可查询列，派生输出列（字段名可回溯语义层）。"""
    text = " ".join([entry.get("raw", "")] + list(entry.get("acceptance") or [])
                    + ([entry["note"]] if entry.get("note") else []))
    candidates: list[str] = []
    for part in re.split(r"[×xX]", entry.get("target_grain", "")):
        part = part.strip()
        if part and part not in candidates:
            candidates.append(part)
    for mm in re.finditer(r"(?<![a-z0-9_])([a-z][a-z0-9_]{1,})(?![a-z0-9_])", text):
        tok = mm.group(1)
        if tok in sem["query_cols"] and tok not in candidates:
            candidates.append(tok)
    cols = []
    for name in candidates:
        cols.append({
            "name": name,
            "type": sem["field_type"].get(name) or "string",
            "cn": sem["field_cn"].get(name) or name,
        })
    return cols


def _restricted_columns(entry: dict, sem: dict) -> list[str]:
    """原话 / 验收 / 备注里显式点名的 restricted 列（需要规格白名单授权）；PII 永不出现在规格。"""
    text = " ".join([entry.get("raw", "")] + list(entry.get("acceptance") or [])
                    + ([entry["note"]] if entry.get("note") else []))
    out = []
    for col in sorted(sem["restricted_cols"]):
        if re.search(r"(?<![a-z0-9_])" + re.escape(col) + r"(?![a-z0-9_])", text):
            out.append(col)
    return out


# --------------------------------------------------------------------------- #
# build 构建计划（阶段 3 扩展：B 类多源 / 窗口 / 比率派生）
# --------------------------------------------------------------------------- #
# 显式构建计划：覆盖全部 14 条单表任务（2026-12-16 审核裁决 + 执行覆盖补齐）：
#   A2/A3/A4/A5/B4/C1–C4 经人工裁决后显式声明；
#   B4 跨 attrib_window 行转列（filter + max 去重 UV）、C1/C4 按 (principle_id, dt)
#   星型 join 改口径、C2 归因激活 ÷ 总激活、C3 7 日付费渗透率滚动窗口。
# day_columns 支持 dict（含 filter/agg），旧任务仍用 3/4 元组（兼容）。
_BUILD_PLANS: dict[str, dict] = {
    "A2": {
        # 2026-12-16 人工审核裁决：show_uv 不可加、源表最细到 game，ad_pos 粒度无法真去重
        # → 不落列、不硬加；曝光列按源表实列 media_expo_cnt 显式列出（不再引用买量侧指标 ad_expo_cnt）
        "sources": [("s1", "mid_media_monetize_1d")],
        "day_columns": [("media_expo_cnt", "s1", "media_expo_cnt"),
                        ("ad_show_cnt", "s1", "ad_show_cnt"),
                        ("media_revenue", "s1", "media_revenue")],
        "windows": [],
        "ratios": [],
        "outputs": ["ad_pos_id", "dt", "media_expo_cnt", "ad_show_cnt", "media_revenue"],
    },
    "B1": {
        "sources": [("s1", "mid_media_monetize_1d")],
        "day_columns": [("media_revenue", "s1", "media_revenue")],
        "windows": [
            ("media_revenue_1d", "media_revenue", 1, False),
            ("media_revenue_7d", "media_revenue", 7, False),
            ("media_revenue_30d", "media_revenue", 30, False),
            ("media_revenue_7d_avg", "media_revenue", 7, True),
        ],
        "ratios": [],
        "outputs": ["ad_pos_id", "dt", "media_revenue_1d", "media_revenue_7d",
                    "media_revenue_30d", "media_revenue_7d_avg"],
    },
    "B2": {
        "sources": [("s1", "mid_buy_convert_1d")],
        "day_columns": [("ad_cost", "s1", "ad_cost"), ("activate_cnt", "s1", "activate_cnt")],
        "windows": [
            ("ad_cost_1d", "ad_cost", 1, False),
            ("ad_cost_7d", "ad_cost", 7, False),
            ("ad_cost_30d", "ad_cost", 30, False),
            ("ad_cost_7d_avg", "ad_cost", 7, True),
            ("activate_cnt_1d", "activate_cnt", 1, False),
            ("activate_cnt_7d", "activate_cnt", 7, False),
            ("activate_cnt_30d", "activate_cnt", 30, False),
            ("activate_cnt_7d_avg", "activate_cnt", 7, True),
        ],
        "ratios": [],
        "outputs": ["group_id", "dt", "ad_cost_1d", "ad_cost_7d", "ad_cost_30d",
                    "ad_cost_7d_avg", "activate_cnt_1d", "activate_cnt_7d",
                    "activate_cnt_30d", "activate_cnt_7d_avg"],
    },
    "B3": {
        "sources": [("r", "mid_revisit_1d"), ("t", "mid_traffic_1d")],
        "day_columns": [("revisit_uv", "r", "revisit_uv"),
                        ("active_uv", "t", "active_uv"),
                        ("new_uv", "t", "new_uv")],
        "windows": [],
        "ratios": [("revisit_rate", "revisit_uv", "active_uv")],
        "outputs": ["game_id", "dt", "revisit_uv", "active_uv", "new_uv", "revisit_rate"],
    },
    "B5": {
        "sources": [("s1", "mid_game_1d")],
        "day_columns": [("ad_cost", "s1", "ad_cost"), ("activate_cnt", "s1", "activate_cnt")],
        "windows": [
            ("ad_cost_1d", "ad_cost", 1, False),
            ("ad_cost_7d", "ad_cost", 7, False),
            ("ad_cost_30d", "ad_cost", 30, False),
            ("ad_cost_7d_avg", "ad_cost", 7, True),
            ("activate_cnt_1d", "activate_cnt", 1, False),
            ("activate_cnt_7d", "activate_cnt", 7, False),
            ("activate_cnt_30d", "activate_cnt", 30, False),
        ],
        "ratios": [],
        "outputs": ["industry_id", "dt", "ad_cost_1d", "ad_cost_7d", "ad_cost_30d",
                    "ad_cost_7d_avg", "activate_cnt_1d", "activate_cnt_7d", "activate_cnt_30d"],
    },
    # B4（2026-12-16 人工确认）：按窗口展开 5 列 + pay_uv；ltv_total_w = 该 game_type 下
    # SUM(ltv_amt) where attrib_window=w；pay_uv 取 7d 默认窗口、组内 MAX（additive:false 不跨 game 求和）。
    "B4": {
        "sources": [("s1", "mid_ltv_1d")],
        "day_columns": [
            {"name": "ltv_total_1d", "alias": "s1", "col": "ltv_amt",
             "filter": {"attrib_window": "1d"}},
            {"name": "ltv_total_7d", "alias": "s1", "col": "ltv_amt",
             "filter": {"attrib_window": "7d"}},
            {"name": "ltv_total_30d", "alias": "s1", "col": "ltv_amt",
             "filter": {"attrib_window": "30d"}},
            {"name": "ltv_total_90d", "alias": "s1", "col": "ltv_amt",
             "filter": {"attrib_window": "90d"}},
            {"name": "ltv_total_180d", "alias": "s1", "col": "ltv_amt",
             "filter": {"attrib_window": "180d"}},
            {"name": "pay_uv", "alias": "s1", "col": "pay_uv",
             "filter": {"attrib_window": "7d"}, "agg": "max"},
        ],
        "windows": [],
        "ratios": [],
        "outputs": ["principle_id", "game_type", "dt",
                    "ltv_total_1d", "ltv_total_7d", "ltv_total_30d",
                    "ltv_total_90d", "ltv_total_180d", "pay_uv"],
    },
    # C1（改口径）：对客披露宽表按 7d/30d 窗口 LTV ÷ 当日消耗重算 ROI。
    # 基线 adm_custom_disclose_ds 提供粒度键 + ad_cost_1d；mid_ltv_1d 按 (principle_id, dt) 聚合
    # ltv_total_7d / ltv_total_30d（跨 game_id × game_type 求和）；除零 NULLIF 返回 NULL。
    "C1": {
        "sources": [("c", "adm_custom_disclose_ds"), ("l", "mid_ltv_1d")],
        "joins": [("c", "l", ("principle_id", "dt"), "left")],
        "day_columns": [
            {"name": "ad_cost_1d", "alias": "c", "col": "ad_cost_1d"},
            {"name": "ltv_total_7d", "alias": "l", "col": "ltv_amt",
             "filter": {"attrib_window": "7d"}},
            {"name": "ltv_total_30d", "alias": "l", "col": "ltv_amt",
             "filter": {"attrib_window": "30d"}},
        ],
        "windows": [],
        "ratios": [
            ("roi_7d", "ltv_total_7d", "ad_cost_1d"),
            ("roi_30d", "ltv_total_30d", "ad_cost_1d"),
        ],
        "outputs": ["principle_id", "dt", "ad_cost_1d", "ltv_total_7d", "ltv_total_30d",
                    "roi_7d", "roi_30d"],
    },
    # C2（改口径，2026-12-16 人工确认口径：点击归因 1d 窗口）：
    # attrib_activate_cnt = SUM(attrib_activate_cnt) where attrib_type='点击' and attrib_window='1d'
    # （按 principle_id + dt 聚合后挂回基线 adm_buy_attrib_summary_ds 的粒度键）；
    # activate_cnt = SUM(activate_cnt) from mid_buy_convert_1d；attrib_rate = 前者 ÷ NULLIF(后者, 0)。
    # mid_attrib_1d 仅覆盖近 60 天：更早分区源表无归因数据 → attrib_activate_cnt / attrib_rate 为 NULL。
    "C2": {
        "sources": [("b", "adm_buy_attrib_summary_ds"), ("a", "mid_attrib_1d"),
                    ("c", "mid_buy_convert_1d")],
        "joins": [("b", "a", ("principle_id", "dt"), "left"),
                  ("b", "c", ("principle_id", "dt"), "left")],
        "day_columns": [
            {"name": "attrib_activate_cnt", "alias": "a", "col": "attrib_activate_cnt",
             "filter": {"attrib_type": "点击", "attrib_window": "1d"}},
            {"name": "activate_cnt", "alias": "c", "col": "activate_cnt"},
        ],
        "windows": [],
        "ratios": [("attrib_rate", "attrib_activate_cnt", "activate_cnt")],
        "outputs": ["industry_id", "ad_pos_id", "principle_id", "dt",
                    "attrib_activate_cnt", "activate_cnt", "attrib_rate"],
    },
    # C3（新指标）：pay_rate_7d = pay_cnt_7d ÷ activate_cnt_7d；7 日滚动窗口从 mid_buy_convert_1d
    # 按 (principle_id, dt) 聚合后挂回基线粒度键，再按非 dt 粒度键滚动 7 天。
    "C3": {
        "sources": [("b", "adm_buy_attrib_summary_ds"), ("c", "mid_buy_convert_1d")],
        "joins": [("b", "c", ("principle_id", "dt"), "left")],
        "day_columns": [
            {"name": "activate_cnt", "alias": "c", "col": "activate_cnt"},
            {"name": "pay_cnt", "alias": "c", "col": "pay_cnt"},
        ],
        "windows": [
            ("activate_cnt_7d", "activate_cnt", 7, False),
            ("pay_cnt_7d", "pay_cnt", 7, False),
        ],
        "ratios": [("pay_rate_7d", "pay_cnt_7d", "activate_cnt_7d")],
        "outputs": ["industry_id", "ad_pos_id", "principle_id", "dt",
                    "activate_cnt_7d", "pay_rate_7d"],
    },
    # C4（自回刷）：与 C1 同口径，只回刷最近 30 个 dt 分区（refresh_range last_n=30），
    # 输出只落 roi_7d / roi_30d（粒度键 + 窗口 ROI）。
    "C4": {
        "sources": [("c", "adm_custom_disclose_ds"), ("l", "mid_ltv_1d")],
        "joins": [("c", "l", ("principle_id", "dt"), "left")],
        "day_columns": [
            {"name": "ad_cost_1d", "alias": "c", "col": "ad_cost_1d"},
            {"name": "ltv_total_7d", "alias": "l", "col": "ltv_amt",
             "filter": {"attrib_window": "7d"}},
            {"name": "ltv_total_30d", "alias": "l", "col": "ltv_amt",
             "filter": {"attrib_window": "30d"}},
        ],
        "windows": [],
        "ratios": [
            ("roi_7d", "ltv_total_7d", "ad_cost_1d"),
            ("roi_30d", "ltv_total_30d", "ad_cost_1d"),
        ],
        "outputs": ["principle_id", "dt", "roi_7d", "roi_30d"],
    },
    # A3（2026-12-16 人工确认）：基线 t=mid_traffic_1d 经 dim_game_df → dim_principle_df
    # 两跳维表取 industry_id（UV 不可跨 game 相加 → 行业行 new_uv 取 MAX 去重代理，与 B4 同口径）；
    # 六项度量来自 m=mid_game_1d 按 (industry_id, dt) 聚合后星型挂回（revisit_uv 亦取 MAX）。
    "A3": {
        "sources": [("t", "mid_traffic_1d"), ("g", "dim_game_df"),
                    ("p", "dim_principle_df"), ("m", "mid_game_1d")],
        "joins": [
            {"left": "t", "right": "g", "keys": ["game_id"], "how": "left",
             "columns": ["principle_id"]},
            {"left": "t", "right": "p", "keys": ["principle_id"], "how": "left",
             "columns": ["industry_id"]},
            {"left": "t", "right": "m", "keys": ["industry_id", "dt"], "how": "left"},
        ],
        "day_columns": [
            {"name": "new_uv", "alias": "t", "col": "new_uv", "agg": "max"},
            {"name": "ad_cost", "alias": "m", "col": "ad_cost"},
            {"name": "ad_expo_cnt", "alias": "m", "col": "ad_expo_cnt"},
            {"name": "ad_clk_cnt", "alias": "m", "col": "ad_clk_cnt"},
            {"name": "activate_cnt", "alias": "m", "col": "activate_cnt"},
            {"name": "media_revenue", "alias": "m", "col": "media_revenue"},
            {"name": "revisit_uv", "alias": "m", "col": "revisit_uv", "agg": "max"},
        ],
        "windows": [],
        "ratios": [],
        "outputs": ["industry_id", "dt", "ad_cost", "ad_expo_cnt", "ad_clk_cnt",
                    "activate_cnt", "media_revenue", "new_uv", "revisit_uv"],
    },
    # A4（2026-12-16 人工确认）：按 (game_id, attrib_window, dt) 一行；IAA/IAP 两份 ltv_amt
    # 各判一份在 SELECT 侧过滤后相加为 ltv_total（add_columns）；pay_uv 两行取 MAX 去重
    # （additive:false、无用户明细，与 B4 同口径）。
    "A4": {
        "sources": [("l", "mid_ltv_1d")],
        "day_columns": [
            {"name": "ltv_iaa", "alias": "l", "col": "ltv_amt",
             "filter": {"game_type": "IAA"}},
            {"name": "ltv_iap", "alias": "l", "col": "ltv_amt",
             "filter": {"game_type": "IAP"}},
            {"name": "pay_uv", "alias": "l", "col": "pay_uv", "agg": "max"},
        ],
        "add_columns": [{"name": "ltv_total", "terms": ["ltv_iaa", "ltv_iap"]}],
        "windows": [],
        "ratios": [],
        "outputs": ["game_id", "attrib_window", "dt", "ltv_total", "pay_uv"],
    },
    # A5（2026-12-16 人工确认）：mid_settle_detail_1d ⋈ dim_policy_df（按 policy_id 维表
    # 唯一键连接取 settle_cycle，不放大行数）；payout_cnt = COUNT(DISTINCT settle_id)。
    # 与 adm_policy_settle_ds.payout_cnt 的差额只报告不拦（当前数据口径对不上，见 reconcile mode）。
    "A5": {
        "sources": [("d", "mid_settle_detail_1d"), ("p", "dim_policy_df")],
        "joins": [
            {"left": "d", "right": "p", "keys": ["policy_id"], "how": "left",
             "columns": ["settle_cycle"]},
        ],
        "day_columns": [
            {"name": "payout_cnt", "alias": "d", "col": "settle_id", "agg": "count_distinct"},
        ],
        "windows": [],
        "ratios": [],
        "outputs": ["policy_id", "settle_cycle", "dt", "payout_cnt"],
        "reconcile_columns": [
            {"name": "payout_cnt", "table": "adm_policy_settle_ds",
             "col": "payout_cnt", "keys": ["policy_id", "dt"], "mode": "report"},
        ],
    },
}


def _build_plan(entry: dict, sem: dict) -> dict | None:
    """按任务集条目产显式 build 计划（仅 B1/B2/B3/B5）；其余返回 None 走原路径。"""
    plan = _BUILD_PLANS.get(entry["id"])
    if plan is None:
        return None
    want_sources = set(entry.get("source_tables") or [])
    got_sources = {t for _, t in plan["sources"]}
    if want_sources != got_sources:
        raise SpecError(f"{entry['id']} 的 build 计划源表 {got_sources} 与任务集 {want_sources} 不一致")
    grain = [x.strip() for x in re.split(r"\s*×\s*|\s+[xX]\s+", entry.get("target_grain", "")) if x.strip()]
    outs = list(plan["outputs"])
    if not set(grain) <= set(outs):
        raise SpecError(f"{entry['id']} 的 build 输出缺粒度键 {grain}")
    if outs[:len(grain)] != grain:
        raise SpecError(f"{entry['id']} 的 build 输出应以粒度键开头：{grain}")
    day_cols = []
    for d in plan["day_columns"]:
        if isinstance(d, dict):
            day_cols.append(copy.deepcopy(d))
        elif len(d) == 4:
            name, alias, col, flt = d
            day_cols.append({"name": name, "alias": alias, "col": col,
                             **({"filter": dict(flt)} if flt else {})})
        else:
            name, alias, col = d
            day_cols.append({"name": name, "alias": alias, "col": col})
    joins = []
    for j in plan.get("joins") or []:
        if isinstance(j, dict):
            je = copy.deepcopy(j)
            je.setdefault("how", "left")
            je["keys"] = list(je.get("keys") or [])
            joins.append(je)
        else:
            left, right, keys, how = (list(j) + ["left"])[:4]
            joins.append({"left": left, "right": right, "keys": list(keys), "how": how})
    out = {
        "sources": [{"alias": a, "table": t} for a, t in plan["sources"]],
        "joins": joins,
        "day_columns": day_cols,
        "window_columns": [
            {"name": n, "base": b, "days": d, **({"avg": True} if avg else {})}
            for n, b, d, avg in plan["windows"]
        ],
        "ratio_columns": [{"name": n, "num": x, "den": y} for n, x, y in plan["ratios"]],
        "output_columns": outs,
    }
    if plan.get("add_columns"):
        out["add_columns"] = copy.deepcopy(plan["add_columns"])
    if plan.get("reconcile_columns"):
        out["reconcile_columns"] = copy.deepcopy(plan["reconcile_columns"])
    return out


def _build_output_columns(entry: dict, sem: dict, build: dict) -> list[dict]:
    """build 输出列 → spec.output_columns（类型/中文名都从语义层取，不编造）。"""
    aliases = {s["alias"]: s["table"] for s in build["sources"]}
    day_type: dict[str, str] = {}
    col_meta: dict[str, tuple[str, str]] = {}
    for d in build["day_columns"]:
        tab = sem["tables"][aliases[d["alias"]]]
        c = next(x for x in tab["columns"] if x["n"] == d["col"])
        day_type[d["name"]] = c.get("type") or "string"
        col_meta[d["name"]] = (c.get("cn") or d["name"], c.get("type") or "string")
    for w in build.get("window_columns") or []:
        base_cn, base_type = col_meta[w["base"]]
        win_type = "decimal(18,4)" if w.get("avg") else base_type
        col_meta[w["name"]] = (f"{base_cn}（近 {w['days']} 天{'日均' if w.get('avg') else ''}）", win_type)
    for r in build.get("ratio_columns") or []:
        col_meta[r["name"]] = (sem["field_cn"].get(r["name"]) or r["name"], "decimal(18,4)")
    for a in build.get("add_columns") or []:
        cn = sem["field_cn"].get(a["name"]) or a["name"]
        typ = sem["field_type"].get(a["name"]) or _AUDIT_COL_META.get(a["name"], (None, None))[0]
        if not typ:
            typ = col_meta.get(a["terms"][0], ("", "decimal(18,2)"))[1]
        col_meta[a["name"]] = (cn, typ)
    # 维表 join 带入的列（新需求起草可能把维表列作为粒度键 / join 键带入）：类型与中文名仍从语义层取
    for j in build.get("joins") or []:
        rt = aliases.get(j.get("right"))
        tab = sem["tables"].get(rt) if rt else None
        if not tab:
            continue
        for c in j.get("columns") or []:
            cm = next((x for x in tab["columns"] if x["n"] == c), None)
            if cm is not None and c not in col_meta:
                col_meta[c] = (cm.get("cn") or c, cm.get("type") or "string")
    keys = [x.strip() for x in re.split(r"\s*×\s*|\s+[xX]\s+", entry["target_grain"]) if x.strip()]
    out: list[dict] = []
    for name in build["output_columns"]:
        if name in keys:
            typ = sem["field_type"].get(name) or "string"
            out.append({"name": name, "type": typ, "cn": sem["field_cn"].get(name) or name})
        elif name in col_meta:
            cn, typ = col_meta[name]
            out.append({"name": name, "type": typ, "cn": cn})
        else:  # pragma: no cover  validate._validate_build 会拦
            raise SpecError(f"build 输出列 {name} 无法定位类型")
    return out


# --------------------------------------------------------------------------- #
# 2026-12-16 人工审核裁决（14 份 spec 人工确认表 → 10 条疑点逐条拍板）
# --------------------------------------------------------------------------- #
# 只把经人确认的修订显式登记下来（不再靠自动抽取猜）；逐条结论见 docs/stage-log.md。
_AUDIT_METRICS: dict[str, list[dict]] = {
    # A2：ad_expo_cnt 是买量侧指标（mid_buy_convert_1d），与变现侧源表列 media_expo_cnt
    #     不是同一口径 → 去掉；show_uv 不落列（见 _BUILD_PLANS["A2"]）。
    "A2": [{"name": "ad_show_cnt"}, {"name": "media_revenue"}],
    # A3：按原需求 7 项（消耗 / 曝光 / 点击 / 激活 / 变现收入 / 新增 / 复访）与验收对齐，去 ltv_total。
    "A3": [{"name": "ad_cost"}, {"name": "ad_expo_cnt"}, {"name": "ad_clk_cnt"},
           {"name": "activate_cnt"}, {"name": "media_revenue"}, {"name": "new_uv"},
           {"name": "revisit_uv"}],
    # A4：补语义层 LTV 指标引用（ltv_total = ltv_iaa + ltv_iap，按归因窗口）。
    "A4": [{"name": "ltv_iaa"}, {"name": "ltv_iap"}, {"name": "ltv_total"}],
    # B1：清掉 note 举例被误收的 ad_cost[1d]（build 只产 media_revenue_*）。
    "B1": [{"name": "media_revenue"}],
}
_AUDIT_OUTPUT_NAMES: dict[str, list[str]] = {
    # B4（2026-12-16 二次确认）：验收要求 1/7/30/90/180 五窗口齐全 + 付费 UV → 按窗口展开 5 列
    # + pay_uv（7d 默认窗口、组内 MAX 去重），粒度 principle_id × game_type × dt。
    "B4": ["principle_id", "game_type", "dt",
           "ltv_total_1d", "ltv_total_7d", "ltv_total_30d", "ltv_total_90d", "ltv_total_180d",
           "pay_uv"],
    "A3": ["industry_id", "dt", "ad_cost", "ad_expo_cnt", "ad_clk_cnt", "activate_cnt",
           "media_revenue", "new_uv", "revisit_uv"],
    # A4：按 attrib_window 行式（每窗口一行）；去掉 game_type（仅合并分侧条件）与原始列 ltv_amt。
    "A4": ["game_id", "attrib_window", "dt", "ltv_total", "pay_uv"],
    # A5：去掉 settle_id（否则一个周期多张结算单时主键 (policy_id, settle_cycle, dt) 不唯一）。
    "A5": ["policy_id", "settle_cycle", "dt", "payout_cnt"],
    # C1：补全 7d / 30d 合计 LTV 列（roi_w = ltv_total_w ÷ ad_cost_1d），换掉无窗口的 ltv_total。
    "C1": ["principle_id", "dt", "ad_cost_1d", "ltv_total_7d", "ltv_total_30d", "roi_7d", "roi_30d"],
    # C2：验收要 attrib_rate，补列。
    "C2": ["industry_id", "ad_pos_id", "principle_id", "dt",
           "attrib_activate_cnt", "activate_cnt", "attrib_rate"],
    # C3：新指标 pay_rate_7d 落列（与 semantic/metrics.yaml + tables.yaml 同步）。
    "C3": ["industry_id", "ad_pos_id", "principle_id", "dt", "activate_cnt_7d", "pay_rate_7d"],
    # C4：补 roi_7d / roi_30d 列。
    "C4": ["principle_id", "dt", "roi_7d", "roi_30d"],
}
# 语义层表里没有实体列的名字（比率派生列）：显式给类型与中文名，不猜。
_AUDIT_COL_META: dict[str, tuple[str, str]] = {
    "attrib_rate": ("decimal(18,4)", "归因率"),
    "pay_rate_7d": ("decimal(18,4)", "近 7 日付费渗透率"),
    "ltv_total_1d": ("decimal(18,2)", "合计 LTV（1d 窗口）"),
    "ltv_total_7d": ("decimal(18,2)", "合计 LTV（7d 窗口）"),
    "ltv_total_30d": ("decimal(18,2)", "合计 LTV（30d 窗口）"),
    "ltv_total_90d": ("decimal(18,2)", "合计 LTV（90d 窗口）"),
    "ltv_total_180d": ("decimal(18,2)", "合计 LTV（180d 窗口）"),
    "ltv_total": ("decimal(18,2)", "合计 LTV"),
    "roi_7d": ("decimal(18,4)", "ROI（7d 归因窗口）"),
    "roi_30d": ("decimal(18,4)", "ROI（30d 归因窗口）"),
}


def _audit_oc(name: str, sem: dict) -> dict:
    if name in _AUDIT_COL_META:
        typ, cn = _AUDIT_COL_META[name]
    else:
        typ = sem["field_type"].get(name) or "string"
        cn = sem["field_cn"].get(name) or name
    return {"name": name, "type": typ, "cn": cn}


def _apply_audit_decisions(spec: dict, sem: dict) -> dict:
    """把 2026-12-16 人工审核裁决写进 spec（幂等，draft 每次重算同一结果）。"""
    tid = spec["task_id"]
    if tid in _AUDIT_METRICS:
        spec["metrics"] = copy.deepcopy(_AUDIT_METRICS[tid])
    if tid in _AUDIT_OUTPUT_NAMES:
        spec["output_columns"] = [_audit_oc(n, sem) for n in _AUDIT_OUTPUT_NAMES[tid]]
    return spec


def draft_spec(entry: dict, sem: dict | None = None) -> dict:
    """单条任务 → 规格草案（不冻结）。非单表任务抛 SpecError。"""
    if not is_spec_task(entry):
        raise SpecError(f"{entry.get('id')} 不是单表任务，不走 spec 契约（D 类走 route_negative / C5 是流程守卫）")
    sem = sem or validate.load_semantics()
    table = entry["target_table"]
    layer = table.split("_", 1)[0]
    mapping = semantic_hits(entry["raw"], sem)
    rr = entry.get("refresh_range")
    refresh = {"mode": "full"} if rr == "full" else copy.deepcopy(rr)
    build = _build_plan(entry, sem)
    spec = {
        "schema_version": SCHEMA_VERSION,
        "task_id": entry["id"],
        "raw": {"business_ask": entry["raw"], "source": "业务方"},
        "target": {"layer": layer, "table": table, "grain": entry["target_grain"]},
        "partition": {"column": "dt", "format": "yyyyMMdd"},
        "source_tables": list(entry.get("source_tables") or []),
        "metrics": _detected_metrics(entry, sem, mapping),
        "output_columns": _build_output_columns(entry, sem, build) if build else _output_columns(entry, sem),
        "refresh_range": refresh,
        "acceptance": list(entry.get("acceptance") or []),
        "mapping": mapping,
    }
    if build:
        spec["build"] = build
    restricted = _restricted_columns(entry, sem)
    if restricted:
        spec["restricted_columns"] = restricted
    return _apply_audit_decisions(spec, sem)


def route_negative(entry: dict) -> dict:
    """D 类负例的出口：反问 / 拒答 / 转项目二。不产出任何 SQL。"""
    expect = entry.get("expect")
    if expect not in {"clarify", "refuse", "route"}:
        raise SpecError(f"{entry.get('id')} 的 expect 非法：{expect!r}")
    reason = {
        "clarify": "信息不足，先反问缺哪张表 / 改什么列 / 保留什么；缺字段不许猜",
        "refuse": "越权或物理不可达（PII / 粒度 / 实时），拒答并给本层替代口径",
        "route": f"超出本项目边界，转 {entry.get('route_to', '项目二')}（先判断能否承接，接不住转人工）",
    }[expect]
    return {
        "task_id": entry["id"],
        "category": "D",
        "decision": expect,
        "sql": None,
        "reason": reason,
    }


# --------------------------------------------------------------------------- #
# 冻结与回读（状态文件 + 校验和）
# --------------------------------------------------------------------------- #
def canonical_bytes(spec: dict) -> bytes:
    return (json.dumps(spec, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")


def _manifest_path(out_dir: Path) -> Path:
    return out_dir / "manifest.json"


def _load_manifest(out_dir: Path) -> dict:
    p = _manifest_path(out_dir)
    if not p.exists():
        return {"schema_version": SCHEMA_VERSION, "entries": {}}
    return json.loads(p.read_text(encoding="utf-8"))


def assert_valid(spec: dict) -> None:
    errs = validate.validate_spec(spec)
    if errs:
        raise SpecError("DDL 定义不合规：" + "；".join(errs))


def freeze(spec: dict, out_dir: Path | str, *, confirm: bool = False,
           frozen_at: str | None = None, confirmed_by: str = "owner",
           confirmed_at: str | None = None) -> dict:
    """人工确认后冻结：写 <task_id>.json + manifest.json（sha256 + 确认人 / 时间）。

    - 未确认（confirm=False）直接拒绝；确认人缺省 ``owner``（唯一真人账号）；
    - 已冻结的 spec 被改后重新冻结：换新指纹，旧指纹进 ``history``（留档，不静默丢）；
    - 阶段 7 把 ``confirmed_by / confirmed_at`` 固化成审批校验（没有确认记录不许下游读）。
    """
    if not confirm:
        raise SpecError("DDL 冻结需人工确认：传 confirm=True（CLI 用 --confirm）")
    if not str(confirmed_by or "").strip():
        raise SpecError("冻结必须记确认人：confirmed_by 不能为空")
    assert_valid(spec)
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    tid = spec["task_id"]
    data = canonical_bytes(spec)
    path = out / f"{tid}.json"
    path.write_bytes(data)
    now = frozen_at or datetime.now().astimezone().isoformat(timespec="seconds")
    sha = hashlib.sha256(data).hexdigest()
    rec = {
        "file": path.name,
        "sha256": sha,
        "frozen_at": now,
        "schema_version": SCHEMA_VERSION,
        "confirmed_by": str(confirmed_by).strip(),
        "confirmed_at": confirmed_at or now,
    }
    manifest = _load_manifest(out)
    manifest.setdefault("schema_version", SCHEMA_VERSION)
    entries = manifest.setdefault("entries", {})
    prev = entries.get(tid) or {}
    hist = list(prev.get("history") or [])
    if prev.get("sha256") and prev["sha256"] != sha:
        old = {k: prev[k] for k in ("file", "sha256", "frozen_at", "schema_version",
                                    "confirmed_by", "confirmed_at") if k in prev}
        old["superseded_at"] = now
        hist.append(old)
    if hist:
        rec["history"] = hist
    entries[tid] = rec
    _manifest_path(out).write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return rec


def verify_approval(task_id: str, out_dir: Path | str) -> dict:
    """阶段 7 读前审批校验：没有真实确认记录（confirmed_by + confirmed_at）不许读入链路。

    返回审批留档（task_id / confirmed_by / confirmed_at / sha256 / approved）。
    """
    out = Path(out_dir)
    manifest = _load_manifest(out)
    rec = (manifest.get("entries") or {}).get(task_id)
    if not rec:
        raise ApprovalError(f"{task_id} 尚未冻结（无 manifest 记录），未经人工确认禁止读入链路")
    by = str(rec.get("confirmed_by") or "").strip()
    at = str(rec.get("confirmed_at") or "").strip()
    if not by:
        raise ApprovalError(f"{task_id} 审批记录缺 confirmed_by（未经人工确认），禁止读入链路")
    if not at:
        raise ApprovalError(f"{task_id} 审批记录缺 confirmed_at（确认时间），禁止读入链路")
    try:
        datetime.fromisoformat(at)
    except ValueError as exc:
        raise ApprovalError(f"{task_id} confirmed_at 不是合法 ISO 时间：{at!r}") from exc
    return {
        "task_id": task_id,
        "confirmed_by": by,
        "confirmed_at": at,
        "approved": True,
        "sha256": rec.get("sha256"),
    }


def load_frozen(task_id: str, out_dir: Path | str, *, require_approval: bool = True) -> dict:
    """下游只读入口：先过读前审批校验（阶段 7），再校验 manifest 里的 sha256，被改一个字节就拒绝。"""
    out = Path(out_dir)
    if require_approval:
        verify_approval(task_id, out)
    manifest = _load_manifest(out)
    rec = (manifest.get("entries") or {}).get(task_id)
    if not rec:
        raise SpecError(f"{task_id} 尚未冻结（{_manifest_path(out)} 无记录）")
    path = out / rec["file"]
    if not path.exists():
        raise SpecError(f"{task_id} 的冻结文件丢失：{path}")
    data = path.read_bytes()
    got = hashlib.sha256(data).hexdigest()
    if got != rec["sha256"]:
        raise SpecError(f"{task_id} 冻结文件被改：期望 sha256={rec['sha256']}，实际 {got}")
    spec = json.loads(data.decode("utf-8"))
    assert_valid(spec)
    return spec


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def _summary(entries: list[dict]) -> int:
    n_spec = n_route = n_guard = 0
    for e in entries:
        if is_spec_task(e):
            n_spec += 1
            print(f"{e['id']}  spec      {e['target_table']}")
        elif e.get("category") == "D":
            n_route += 1
            r = route_negative(e)
            print(f"{e['id']}  {r['decision']:<9} {r['reason']}")
        else:
            n_guard += 1
            print(f"{e['id']}  守卫型    {e['target_table']}")
    print(f"\n单表 spec 任务 {n_spec} 条 / D 类出口 {n_route} 条 / 流程守卫 {n_guard} 条")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Analyst：DDL 草案 / 冻结")
    ap.add_argument("--out", default=str(DEFAULT_OUT))
    ap.add_argument("--draft", action="store_true", help="生成全部单表任务的 spec 草案并校验")
    ap.add_argument("--freeze", action="store_true", help="校验并冻结（必须同时 --confirm）")
    ap.add_argument("--confirm", action="store_true", help="人工确认冻结（缺省拒绝）")
    ap.add_argument("--confirmed-by", default="owner", help="确认人（默认 owner，写入 manifest）")
    args = ap.parse_args(argv)

    entries = load_tasks()
    sem = validate.load_semantics()
    if not args.draft and not args.freeze:
        return _summary(entries)

    out = Path(args.out)
    drafts = []
    for e in entries:
        if not is_spec_task(e):
            continue
        spec = draft_spec(e, sem)
        assert_valid(spec)
        drafts.append(spec)

    if args.draft and not args.freeze:
        out.mkdir(parents=True, exist_ok=True)
        for spec in drafts:
            (out / f"{spec['task_id']}.json").write_bytes(canonical_bytes(spec))
        print(f"已写 {len(drafts)} 份草案到 {out}（未冻结，不写 manifest）")
        return 0

    try:
        for spec in drafts:
            rec = freeze(spec, out, confirm=args.confirm, confirmed_by=args.confirmed_by)
            print(f"冻结 {spec['task_id']}  sha256={rec['sha256'][:12]}…")
    except SpecError as exc:
        print(f"FAIL {exc}")
        return 1
    print(f"\n已冻结 {len(drafts)} 份到 {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
