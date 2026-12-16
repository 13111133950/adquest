#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""阶段 6 Router 入口：六类意图 + 主体鉴权 + D 类 5 条判据 → 路由与理由落状态文件。

职责边界（严格薄层）：
  1. **只做入口判断，不生成 SQL、不调开发链路**：输出 ``route.json`` 里的 route 与理由；
     ``route=develop`` 才允许把已注册任务交给阶段 5 循环（``dispatch``），
     其余出口（clarify / refuse / human / project2 / explore / ticket）一律不进 Analyst 之后链路。
  2. **六类意图**（确定性规则，不上精调）：
       需求开发 / 数据探查 / 影响分析（后置，转人工）/ 问数（转项目二）/
       口径答疑（转项目二）/ 拒答
  3. **主体鉴权**：系统用户只有数仓内部角色（数据研发工程师 / 数仓负责人）；
     外部角色（产品 / 运营 / 分析师 / 业务方）只收需求单或转人工，绝不进 Analyst 链路；
     未知角色直接拒（越权）。
  4. **D 类 5 条判据**（该反问 / 该拒 / 该转）就是本阶段验收：
       · 歧义反问 → 给可选项（哪张表 / 改哪些列 / 是否保留原列）；
       · 拒答 → 给理由 + 替代口径（PII 永不入宽表 / 粒度不可达 / 只支持 dt 日分区）；
       · 转项目二 → 给出可达入口（项目二 自助取数 Agent：问数 / 口径答疑），不自己答。

出口一览：
    develop   内部角色 + 需求清晰 → 可交阶段 5 循环（附 task_id / 入口说明）
    clarify   歧义 → 反问 + 选项
    refuse    越权 / 不可达 / 物理不支持 → 理由 + 替代
    human     影响分析后置 / 外部角色非需求单 / 项目二接不住 → 转人工说明
    project2  问数 / 口径答疑 / 指标波动诊断 → 项目二入口（可达性实检）
    explore   数据探查（只读语义层提示，不写 SQL、不进主链路）
    ticket    外部角色的需求单 → 收单转人工排期，不进链路

用法：
    python -m adquest.devagent.router --role data_engineer --text "把昨天那张汇总表改一下"
    python -m adquest.devagent.router --role data_engineer --task D5 --run-id route_D5
"""

from __future__ import annotations

import argparse
import json
import re
from datetime import datetime, timezone
from pathlib import Path

import yaml

from .sandbox import RUNS
from .spec import analyst, validate as spec_validate

ROOT = Path(__file__).resolve().parents[3]

SCHEMA = "devagent.route/v1"

INTERNAL_ROLES = {
    "data_engineer": "数据研发工程师",
    "wh_owner": "数仓负责人",
}
EXTERNAL_ROLES = {
    "product": "产品",
    "operation": "运营",
    "analyst": "分析师",
    "business": "业务方",
    "biz": "业务方",
}

INTENTS = ("develop", "explore", "impact", "ask_number", "metric_explain", "refuse")
ROUTES = ("develop", "clarify", "refuse", "human", "project2", "explore", "ticket")

PROJECT2_MODULE = "adquest.generation.pipeline"
PROJECT2_SERVICE = "adquest.service.app"

# D 类 5 条在任务集里的期望出口（验收对照用，Router 本身按规则判）
D_EXPECT_ROUTE = {
    "clarify": "clarify",
    "refuse": "refuse",
    "route": "project2",
}


class RouterError(Exception):
    """路由前置条件不满足（未知任务 / 非 develop 不可 dispatch 等）。"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# --------------------------------------------------------------------------- #
# 规则词表（确定性，可逐条解释；不调模型）
# --------------------------------------------------------------------------- #
_PII_TERMS_RE = re.compile(
    r"手机号|手机号码|手机\b|身份证|银行卡|邮箱|电子邮箱|住址|家庭地址|真实姓名|姓名|"
    r"contract_start|contract_end|principle_name|game_name|user_name|phone|email|id_card",
    re.I,
)
_REALTIME_RE = re.compile(r"小时级|小时表|按小时|每小时|实时|分钟级|秒级|hourly|流式|near.?real.?time", re.I)
_DEVICE_RE = re.compile(
    r"设备\s*ID|设备id|设备号|设备维表|设备明细|设备维度|device_id|imei|oaid|idfa|android_id|mac\s*地址",
    re.I,
)
_IMPACT_RE = re.compile(
    r"影响分析|影响范围|影响哪些|会影响到|影响到哪些|下游影响|改动影响|变更影响|血缘影响|"
    r"改了这个字段会影响|这个改动会影响|改完会影响",
    re.I,
)
_WHY_RE = re.compile(
    r"(为什么|为何|咋会|怎么).{0,16}(掉|降|跌|涨|升|波动|变差|变少|变多|不对|对不上|差)|"
    r"(掉|降|跌|涨|升|波动).{0,6}(为什么|原因|怎么回事)",
    re.I,
)
_METRIC_EXPLAIN_RE = re.compile(
    r"口径是什么|什么口径|口径怎么|口径的?定义|怎么算|如何计算|计算方式|计算公式|"
    r"什么意思|定义是什么|含义是什么|口径",
    re.I,
)
_ASK_NUMBER_RE = re.compile(
    r"是多少|多少|查一下|查一?下|取数|查数|帮忙查|帮我查|看一下|看下|统计一下|"
    r"列出|排名|top\s*\d|有几个|有没有数据",
    re.I,
)
_EXPLORE_RE = re.compile(
    r"数据探查|探查|看看数据|看下数据|看数据|数据分布|分布情况|长什么样|有哪些字段|"
    r"字段有哪些|空值率|抽查|样例|样本数据|表结构",
    re.I,
)
_DEVELOP_RE = re.compile(
    r"建一张|建张|建表|建个表|做一张|做张|开发一张|加一列|加个字段|加个列|加列|新增字段|"
    r"落表|落列|中间层|应用层|日表|宽表|改口径|口径要|口径不对|口径复核|口径校准|复核|"
    r"校准|回刷|重算|重跑|补数|新指标|新增指标|加个指标|改历史|修改口径|"
    r"给.{0,12}表.{0,6}(加|改|删|去掉)",
    re.I,
)
_MODIFY_RE = re.compile(
    r"改一下|改改|调整一下|调整|修改|加一列|加个字段|加个列|加字段|删一列|删掉|去掉一?[列个]|补一列",
    re.I,
)
_VAGUE_REF_RE = re.compile(
    r"那张|这个表|那个表|这张表|上次的?|之前的?那?个?表|昨天那|昨天那个|那个指标|这个指标|"
    r"那张汇总|那个汇总|它",
    re.I,
)
_QUESTION_RE = re.compile(r"[?？]|为什么|为何|怎么|多少|哪些|是什么|能不能|可以吗|吗$", re.I)
_TICKET_RE = re.compile(r"需求单|工单|ticket|TICKET-\d+|单号", re.I)
_TABLE_RE = re.compile(r"\b(mid|adm|dim)_[a-z0-9_]+\b")
_FIELD_RE = re.compile(r"\b[a-z][a-z0-9_]{2,}\b")


def _text_of(request) -> tuple[str, dict | None]:
    """请求可以是纯文本，或 {"text": ..., "ticket_id": ...} 结构。"""
    if isinstance(request, str):
        return request.strip(), None
    if isinstance(request, dict):
        text = str(request.get("text") or request.get("raw") or "").strip()
        return text, request
    raise RouterError(f"request 必须是字符串或对象，得到 {type(request).__name__}")


def _subject_info(subject) -> dict:
    """主体 → 角色与鉴权结论（内部 / 外部 / 未知）。"""
    role_raw = ""
    user = None
    if isinstance(subject, dict):
        role_raw = str(subject.get("role") or "").strip().lower()
        user = subject.get("user") or subject.get("name")
    elif isinstance(subject, str):
        role_raw = subject.strip().lower()
    if role_raw in INTERNAL_ROLES:
        return {"role": role_raw, "label": INTERNAL_ROLES[role_raw], "internal": True,
                "can_develop": True, "user": user, "known": True}
    if role_raw in EXTERNAL_ROLES:
        return {"role": role_raw, "label": EXTERNAL_ROLES[role_raw], "internal": False,
                "can_develop": False, "user": user, "known": True}
    return {"role": role_raw or "unknown", "label": "未知角色", "internal": False,
            "can_develop": False, "user": user, "known": False}


def _semantic_text() -> dict:
    """语义层索引：表名 / 表中文名 / 指标别名 → 用来说明理由、列候选。"""
    return spec_validate.load_semantics()


def _tables_in_text(text: str, sem: dict) -> list[str]:
    names = []
    for t in sorted(sem["tables"], key=len, reverse=True):
        if re.search(r"(?<![a-z0-9_])" + re.escape(t) + r"(?![a-z0-9_])", text):
            names.append(t)
    return names


def _metrics_in_text(text: str, sem: dict) -> list[str]:
    """原话里命中的指标（指标名 / 中文名 / 别名），用于判定诊断 / 口径问题可被项目二承接。"""
    hits: list[str] = []
    for name, m in sem["metrics"].items():
        terms = [name, str(m.get("cn") or "")] + [str(x) for x in (m.get("aliases") or [])]
        terms += [p.strip() for p in str(m.get("cn") or "").split("/")]
        for term in terms:
            term = term.strip()
            if len(term) >= 2 and term.lower() in text.lower():
                if name not in hits:
                    hits.append(name)
                break
    return hits


def _pii_columns(sem: dict) -> set[str]:
    """语义层声明的 PII 列（若 build/denylist.json 有也算上）。"""
    out: set[str] = set()
    tables = sem["tables"].values() if isinstance(sem["tables"], dict) else sem["tables"]
    for t in tables:
        for c in t["columns"]:
            if c.get("exposure") == "pii":
                out.add(str(c["n"]).lower())
    p = ROOT / "build" / "denylist.json"
    if p.exists():
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
            for cols in (d.get("pii") or {}).values():
                out |= {str(c).lower() for c in cols}
        except Exception:  # noqa: BLE001
            pass
    return out


def _has_pii_ask(text: str, sem: dict) -> bool:
    if _PII_TERMS_RE.search(text):
        return True
    low = text.lower()
    return any(re.search(r"(?<![a-z0-9_])" + re.escape(c) + r"(?![a-z0-9_])", low)
               for c in _pii_columns(sem))


def _has_device_source(sem: dict) -> bool:
    tables = sem["tables"].values() if isinstance(sem["tables"], dict) else sem["tables"]
    for t in tables:
        for c in t["columns"]:
            if re.search(r"device|imei|oaid|idfa", str(c.get("n", "")), re.I):
                return True
        if re.search(r"device", str(t.get("name", "")), re.I):
            return True
    return False


# --------------------------------------------------------------------------- #
# 项目二出口（可达性实检）
# --------------------------------------------------------------------------- #
def project2_entry(capability: str | None = None) -> dict:
    """转项目二的跳转入口：给命令与模块路径，并实检模块文件存在（出口可达）。"""
    mod_path = ROOT / "src" / "adquest" / "generation" / "pipeline.py"
    svc_path = ROOT / "src" / "adquest" / "service" / "app.py"
    caps = ["ask_number", "metric_explain"]
    return {
        "target": "项目二 自助取数 Agent",
        "capabilities": caps,
        "capability": capability or caps[0],
        "module": PROJECT2_MODULE,
        "service_module": PROJECT2_SERVICE,
        "cli": "uv run python -m adquest.generation.pipeline \"<问句>\"",
        "entry_reachable": bool(mod_path.exists() and svc_path.exists()),
        "note": "Router 不自己作答，给出跳转入口；项目二接不住时转人工并说明",
    }


# --------------------------------------------------------------------------- #
# 意图与出口判定
# --------------------------------------------------------------------------- #
def _clarify_questions(text: str, tables: list[str]) -> dict:
    questions = []
    options: dict[str, list[str]] = {}
    if not tables:
        questions.append("要改哪张表？（请给出表名或业务口径，如 mid_/adm_ 开头）")
        options["table"] = []
    if _MODIFY_RE.search(text):
        questions.append("要改哪些列 / 字段？")
        options["columns"] = []
        questions.append("原列是否保留？")
        options["keep_existing"] = ["保留原列", "替换原列", "新增一列"]
    if not questions:
        questions.append("请补充具体要做的表 / 列与口径")
    return {"kind": "clarify", "questions": questions, "options": options}


def _refuse_record(text: str, sem: dict) -> tuple[dict, dict, dict] | None:
    """拒答类：PII / 粒度不可达 / 非日分区。返回 (intent_block, reason, exit) 或 None。"""
    if _has_pii_ask(text, sem):
        principle = "委托人" in text or "principle" in text.lower()
        alt = ["可按 principle_id（委托人 ID）查询 / 关联，不改宽表",
               "PII 列永不进表、永不进 SQL（denylist 硬约束）"] if principle else \
              ["改用主体 ID（principle_id / game_id / ad_id）查询，PII 不入宽表",
               "PII 列永不进表、永不进 SQL（denylist 硬约束）"]
        return (
            {"intent": "refuse", "at": "refuse_pii"},
            {"code": "PII_NEVER_IN_TABLE",
             "message": "拒答：PII 永不入宽表 / 永不进 SQL（手机号、身份证、邮箱、姓名等）"},
            {"kind": "refuse", "reason": "PII_NEVER_IN_TABLE", "alternatives": alt},
        )
    if _REALTIME_RE.search(text):
        return (
            {"intent": "refuse", "at": "refuse_granularity"},
            {"code": "GRANULARITY_UNSUPPORTED",
             "message": "拒答：只支持 dt 日分区（yyyyMMdd），语义层无实时 / 小时级源表"},
            {"kind": "refuse", "reason": "GRANULARITY_UNSUPPORTED",
             "alternatives": ["改为 dt 日粒度（T+1 天级分区）", "实时需求不在本期范围"]},
        )
    if _DEVICE_RE.search(text) or ("设备" in text and "粒度" in text):
        has_src = _has_device_source(sem)
        return (
            {"intent": "refuse", "at": "refuse_grain"},
            {"code": "GRAIN_UNREACHABLE",
             "message": ("拒答：语义层无设备维表 / 设备粒度字段，粒度不可达（缺设备源表）"
                         if not has_src else "拒答：设备粒度不在已暴露语义层")},
            {"kind": "refuse", "reason": "GRAIN_UNREACHABLE", "missing_layer": "设备维表 / 设备粒度源表",
             "alternatives": ["改到已有粒度：游戏 game_id / 广告位 ad_pos_id / 投放单元 group_id",
                              "补设备维表后再评估"]},
        )
    return None


def _routing_reason(text: str, sem: dict) -> tuple[str, dict]:
    """判定出口族与理由（不含主体闸门）。返回 (route, detail)。

    顺序：拒答 → 影响分析 → 澄清反问 → 需求开发 → 探查 → 问数 / 口径答疑 / 诊断。
    """
    # 1) 拒答优先：安全边界先于一切
    ref = _refuse_record(text, sem)
    if ref is not None:
        intent_block, reason, exit_obj = ref
        return "refuse", {"intent": intent_block["intent"], "reason": reason, "exit": exit_obj,
                          "at": intent_block["at"]}

    # 2) 影响分析：后置，转人工，不进主链路
    if _IMPACT_RE.search(text):
        return "human", {
            "intent": "impact",
            "reason": {"code": "IMPACT_ANALYSIS_DEFERRED",
                       "message": "影响分析后置（本阶段不做），识别后转人工并给一句说明，不进入任何 Agent 主链路"},
            "exit": {"kind": "human", "handoff": "数仓影响分析（后置）",
                     "note": "影响分析请求转人工处理；不自动改 SQL、不进 Analyst/Developer 链路"},
            "at": "impact",
        }

    tables = _tables_in_text(text, sem)
    modify = bool(_MODIFY_RE.search(text))
    vague = bool(_VAGUE_REF_RE.search(text))
    # 需求口吻：业务方描述「想 / 要 / 按…看 / 做成日表」+ 命中语义层指标，
    # 且不是为什么 / 口径答疑问句 —— 这类是开发需求（A/B/C 类原话大多如此），不是问数。
    sem_hits = analyst.semantic_hits(text, sem)
    req_shape = (bool(_metrics_in_text(text, sem) or sem_hits)
                 and bool(re.search(r"想|要|按|做成|每天|附|加|看|盯|做", text))
                 and not _WHY_RE.search(text)
                 and not _METRIC_EXPLAIN_RE.search(text))
    develop_intent = bool(_DEVELOP_RE.search(text)) or bool(tables and modify) or req_shape

    # 3) 澄清反问：歧义（指代不明 / 改表缺表名或列 / 缺关键槽位）
    if (vague and not tables) or (modify and (not tables or not _has_modify_detail(text, tables))):
        return "clarify", {
            "intent": "develop" if develop_intent else "develop",
            "reason": {"code": "AMBIGUOUS_TARGET",
                       "message": "需求有歧义：指代不明（哪张表 / 改哪些列 / 原列是否保留），先反问再动手"},
            "exit": _clarify_questions(text, tables),
            "at": "clarify",
        }

    # 4) 需求开发：内部角色的建表 / 改口径 / 回刷需求
    if develop_intent:
        return "develop", {
            "intent": "develop",
            "reason": {"code": "DEVELOP_REQUIREMENT",
                       "message": "需求开发入口：交 Analyst 生成 DDL（冻结后进 Developer ↔ Tester ↔ Reviewer 循环）"},
            "exit": {"kind": "develop", "handler": "adquest.devagent.loop.run_loop",
                     "requires": ["冻结 spec", "主体内部角色"],
                     "note": "Router 只做入口判断，不生成 SQL；开发需求交阶段 5 循环"},
            "at": "develop",
        }

    # 5) 数据探查：只读语义层提示，不写 SQL、不进主链路
    if _EXPLORE_RE.search(text):
        hints = [{"table": t, "cn": (sem["tables"][t].get("cn") or "")} for t in tables]
        return "explore", {
            "intent": "explore",
            "reason": {"code": "EXPLORE_READONLY",
                       "message": "数据探查：只读语义层 / 样例提示，不写 SQL、不进 Developer 主链路"},
            "exit": {"kind": "explore", "readonly": True, "hints": hints},
            "at": "explore",
        }

    # 6) 诊断 / 口径答疑 / 问数：转项目二（先判断能否承接，接不住转人工）
    metrics_hit = _metrics_in_text(text, sem)
    if _WHY_RE.search(text):
        if metrics_hit:
            return "project2", {
                "intent": "metric_explain",
                "reason": {"code": "ROUTE_PROJECT2_DIAGNOSIS",
                           "message": "指标波动 / 归因诊断不在本期范围；项目二可承接取数 / 口径答疑，转项目二"},
                "exit": {"kind": "project2", "entry": project2_entry("metric_explain"),
                         "capability": "ask_number+metric_explain",
                         "metrics_hit": metrics_hit},
                "at": "project2_diagnosis",
            }
        return "human", {
            "intent": "metric_explain",
            "reason": {"code": "PROJECT2_CAPABILITY_MISS",
                       "message": "未识别到指标 / 口径线索，项目二取数 / 口径答疑接不住，转人工并说明"},
            "exit": {"kind": "human", "handoff": "人工（指标诊断）",
                     "note": "说清缺口：未识别到可承接的指标 / 口径；不猜答案"},
            "at": "human_diagnosis",
        }

    if _METRIC_EXPLAIN_RE.search(text):
        if metrics_hit or "口径" in text or "指标" in text:
            return "project2", {
                "intent": "metric_explain",
                "reason": {"code": "ROUTE_PROJECT2_METRIC",
                           "message": "口径答疑不在本项目范围，转项目二（口径答疑）"},
                "exit": {"kind": "project2", "entry": project2_entry("metric_explain"),
                         "metrics_hit": metrics_hit},
                "at": "project2_metric",
            }
        return "human", {
            "intent": "metric_explain",
            "reason": {"code": "PROJECT2_CAPABILITY_MISS",
                       "message": "口径问题描述不完整，转人工补充后再派"},
            "exit": {"kind": "human", "handoff": "人工（口径答疑）"},
            "at": "human_metric",
        }

    if _ASK_NUMBER_RE.search(text) or _QUESTION_RE.search(text):
        return "project2", {
            "intent": "ask_number",
            "reason": {"code": "ROUTE_PROJECT2_ASK",
                       "message": "问数请求转项目二（自助取数 Agent），本项目不直接答数"},
            "exit": {"kind": "project2", "entry": project2_entry("ask_number"),
                     "metrics_hit": metrics_hit},
            "at": "project2_ask",
        }

    # 7) 兜底：描述不足以动手 → 反问澄清（不猜、不硬做）
    return "clarify", {
        "intent": "develop",
        "reason": {"code": "UNDERSPECIFIED",
                   "message": "需求信息不足（未识别到可执行的数据开发动作或问数线索），先反问补充"},
        "exit": _clarify_questions(text, tables),
        "at": "clarify_fallback",
    }


def _has_modify_detail(text: str, tables: list[str]) -> bool:
    """改表需求是否说清了改什么（列名 / 口径 / 指标 / 回刷 / 重算 等）。"""
    if re.search(r"口径|指标|回刷|重算|重跑|补数|历史|分区|字段|列", text):
        return True
    low = text.lower()
    for t in tables:
        for part in re.split(r"[^a-z0-9_]+", low):
            if len(part) >= 3 and part not in t and part not in ("mid", "adm", "dim", "table", "the"):
                return True
    return False


# --------------------------------------------------------------------------- #
# 主入口
# --------------------------------------------------------------------------- #
def _match_task(text: str, d_tasks: dict | None = None) -> dict | None:
    """原文与 tasks.yaml 某条完全一致 → 回填 task_id（不改变路由结论）。"""
    entries = d_tasks if d_tasks is not None else {e["id"]: e for e in analyst.load_tasks()}
    for tid, e in entries.items():
        if str(e.get("raw", "")).strip() == text:
            return {"id": tid, "category": e.get("category")}
    return None


def route(request, subject, *, run_dir: Path | str | None = None,
          run_id: str | None = None, match_task: bool = True) -> dict:
    """Router 主入口：文本 / 请求对象 + 主体 → 路由记录（可落 route.json）。

    绝不生成 SQL（记录里 ``sql`` 恒为 None），也不自动跑下游；只有 route=develop
    且匹配到已注册任务时才可由调用方 ``dispatch`` 进阶段 5 循环。
    """
    text, req = _text_of(request)
    if not text:
        raise RouterError("请求文本为空")
    subj = _subject_info(subject)
    sem = _semantic_text()

    # 主体鉴权闸门：外部角色只收需求单 / 转人工，绝不进 Analyst 之后链路
    if not subj["internal"]:
        if subj["known"]:  # 外部角色
            has_ticket = bool(_TICKET_RE.search(text)) or bool(
                isinstance(req, dict) and (req.get("ticket_id") or req.get("ticket")))
            if has_ticket:
                rec_route, intent = "ticket", "develop"
                reason = {"code": "EXTERNAL_ROLE_TICKET_ONLY",
                          "message": f"外部角色（{subj['label']}）不能触发开发链路：只收需求单，转数仓负责人排期"}
                exit_obj = {"kind": "ticket", "accepted_as": "requirement_ticket",
                            "handoff": "数仓负责人（需求评审 / 排期）",
                            "note": "需求单留档，不进 Analyst / Developer 链路"}
            else:
                rec_route, intent = "human", "develop"
                reason = {"code": "EXTERNAL_ROLE_BLOCKED",
                          "message": f"外部角色（{subj['label']}）只收需求单或转人工，请求拦在链路外"}
                exit_obj = {"kind": "human", "handoff": "数仓需求受理",
                            "note": "请提交需求单（含需求原文 / 期望表与口径），由数仓内部角色评审后进链路"}
            at = "gate_external"
        else:  # 未知角色 = 越权
            rec_route, intent = "refuse", "refuse"
            reason = {"code": "ROLE_UNAUTHORIZED",
                      "message": f"越权：角色 {subj['role']!r} 不在系统用户集合（数仓内部角色：数据研发工程师 / 数仓负责人）"}
            exit_obj = {"kind": "refuse", "reason": "ROLE_UNAUTHORIZED",
                        "alternatives": ["使用数仓内部角色账号（data_engineer / wh_owner）",
                                         "外部角色请提交需求单"]}
            at = "gate_unknown"
        gate = {"passed": False, "subject_ok": False, "reason": reason["code"]}
    else:
        rec_route, detail = _routing_reason(text, sem)
        intent = detail["intent"]
        reason = detail["reason"]
        exit_obj = detail["exit"]
        at = detail["at"]
        gate = {"passed": True, "subject_ok": True, "reason": "INTERNAL_OK"}

    task = _match_task(text) if match_task else None
    enters_main = rec_route == "develop" and gate["passed"]
    if enters_main:
        exit_obj = dict(exit_obj)
        exit_obj["task_id"] = task["id"] if task else None
        exit_obj.setdefault("loop_entry", "adquest.devagent.loop.run_loop")

    rid = run_id or f"route_{at}"
    record = {
        "schema": SCHEMA,
        "route_id": rid,
        "generated_at": _now(),
        "input": text,
        "subject": {k: subj[k] for k in ("role", "label", "internal", "can_develop", "known")},
        "task_id": task["id"] if task else None,
        "task_category": task["category"] if task else None,
        "intent": intent,
        "route": rec_route,
        "reason": reason,
        "gate": gate,
        "exit": exit_obj,
        "enters_main_chain": enters_main,
        "sql": None,
        "rules_hit": at,
    }
    if run_dir is not None:
        d = Path(run_dir)
        d.mkdir(parents=True, exist_ok=True)
        record["route_path"] = str((d / "route.json").resolve())
        (d / "route.json").write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n",
                                      encoding="utf-8")
    return record


def dispatch(task_id: str, *, specs_dir: Path | str | None = None,
             tests_dir: Path | str | None = None, runs_dir: Path | str | None = None,
             run_id: str | None = None, max_repairs: int = 2,
             scan_budget: int | None = None) -> dict:
    """develop 出口的下一步：把已注册任务交阶段 5 循环（Analyst 冻结 DDL → 闭环）。"""
    entries = {e["id"]: e for e in analyst.load_tasks()}
    e = entries.get(task_id)
    if not e:
        raise RouterError(f"未知任务：{task_id}")
    if not analyst.is_spec_task(e):
        raise RouterError(f"{task_id} 不是单表开发任务（D 类负例 / 流程守卫不进主链路）")
    from . import loop
    kwargs = {}
    if scan_budget is not None:
        kwargs["scan_budget"] = scan_budget
    return loop.run_loop(task_id, specs_dir=specs_dir, tests_dir=tests_dir,
                         runs_dir=runs_dir, run_id=run_id, max_repairs=max_repairs, **kwargs)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="阶段6 Router：六类意图 + 主体鉴权 + D 类 5 条判据")
    ap.add_argument("--text", default=None, help="需求 / 问题原文")
    ap.add_argument("--task", default=None, help="直接取 tasks.yaml 里某条任务的 raw（如 D1 / A1）")
    ap.add_argument("--role", default="data_engineer",
                    help="主体角色：data_engineer / wh_owner（内部）；product / operation / analyst（外部）")
    ap.add_argument("--runs-dir", default=None)
    ap.add_argument("--run-id", default=None)
    args = ap.parse_args(argv)
    text = args.text
    if args.task:
        entries = {e["id"]: e for e in analyst.load_tasks()}
        if args.task not in entries:
            print(f"FAIL 未知任务：{args.task}")
            return 1
        text = entries[args.task]["raw"]
    if not text:
        print("FAIL 需要 --text 或 --task")
        return 2
    run_dir = None
    if args.run_id:
        base = Path(args.runs_dir) if args.runs_dir else RUNS
        run_dir = base / args.run_id
    try:
        rec = route(text, args.role, run_dir=run_dir, run_id=args.run_id)
    except RouterError as e:
        print(f"FAIL {e}")
        return 1
    print(json.dumps(rec, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
