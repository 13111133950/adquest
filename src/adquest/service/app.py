"""阶段 7：把三个出口包成 HTTP。**这一层只做搬运，不做判断。**

设计上刻意很薄——因为判断都在下面，且都是确定性判据：

| 层 | 在哪 | 这一层能不能改结论 |
|-|-|-|
| 语义层 / 检索 / 选择 | `semantic/` + `retrieval/` | 不能，只把 `Selection` 递下去 |
| 三条闸门（数据未到 / 粒度 / 反问） | `generation/` | **不能**。闸门在 `ask()` 里，服务层拿不到「放它过去」的开关 |
| 模型 | `llm.chat` | 不能，服务层不传 model，也不做 fallback |
| 出口 | `pipeline.Answer` | 只做序列化 |

三个接口，分别对应三种消费者：
  · `POST /api/ask`          —— 一次问完拿结构化结果（评测/脚本用）
  · `POST /api/ask/stream`   —— SSE，边跑边吐**真实发生**的步骤（页面用）
  · `GET  /api/health`       —— 数据到哪天、检索是不是只剩 BM25、用的哪个模型

为什么流式不是假吐字：`ask()` 新增了 `on_event` 钩子，事件在闸门、调模型、校验、
执行处真实触发。拿定时器每 200 ms 吐一句「正在思考」也能骗过眼睛，
但那会让「慢在哪」这个问题永远查不出来。

两条没做的取舍：
  · **不做多轮会话**。反问卡的「点选项」是把答案补进原问句再问一次（`ask_back`），
    不是记住上文。做多轮要改 `ask()` 入参与整套评测方式（题库全是单轮），
    这是产品决策，不在服务层偷偷实现。
  · **不在服务层改写拒答话术**。拒答说什么由 `refuse.py` 决定，
    这里只把 `suggest` 原样给前端做成可点的替代问法。
"""

from __future__ import annotations

import asyncio
import json
import os
import queue
import threading
import time
import urllib.request
from collections.abc import AsyncIterable
from decimal import Decimal
from pathlib import Path
from typing import Any

import duckdb
import yaml
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from . import guard
from ..generation import llm, pipeline, timewin
from ..kb import access
from ..retrieval import build_units, corpus_text, load_schema
from ..retrieval.embedding import (
    EMBED_BACKEND, OLLAMA_BASE, active_embed_model, api_key, effective_backend,
    siliconflow_api_key,
)
from ..retrieval.hybrid import HybridSearcher, load_or_build_vectors

ROOT = Path(__file__).resolve().parents[3]
STATIC = Path(__file__).resolve().parent / "static"

app = FastAPI(title="adquest", version="0.7.0",
              description="游戏广告域自助取数 Agent：语义层 + 混合检索 + 受控生成 + 三道闸门")

# 公网守卫：配了 ADQUEST_ACCESS_CODE 才生效，本机默认关闭。
app.middleware("http")(guard.guard_middleware)


class UnlockIn(BaseModel):
    code: str = Field(min_length=1, max_length=200)


@app.get("/api/guard")
def guard_status(req: Request) -> dict[str, Any]:
    """页面据此决定是否弹解锁框。不泄露访问码本身。"""
    return {
        "locked": guard.enabled(),
        "unlocked": not guard.enabled() or guard.cookie_valid(req.cookies.get(guard.COOKIE)),
    }


@app.post("/api/unlock")
def unlock(body: UnlockIn) -> JSONResponse:
    if not guard.enabled():
        return JSONResponse(content={"ok": True, "why": "本机未启用访问码"})
    # 定长比较，避免时序侧信道
    import hmac
    if not hmac.compare_digest(body.code, guard.access_code()):
        return JSONResponse(status_code=401, content={"ok": False, "why": "访问码不对"})
    resp = JSONResponse(content={"ok": True})
    resp.set_cookie(guard.COOKIE, guard.make_cookie(), httponly=True, samesite="lax",
                    max_age=7 * 24 * 3600)
    return resp

# 进程级只建一次：BM25 索引 + 向量缓存。每次请求新建的只有 duckdb 只读连接（毫秒级）。
_RT: dict[str, Any] = {}
_STARTED = time.time()


class AskIn(BaseModel):
    question: str = Field(min_length=1, max_length=500)
    # 角色（阶段 5 / 融合）：投放 / 财务结算 / 审核 / 算法 / 运营；缺省=投放。
    # 与 ACL 同一套配置，两路共用；未知角色 400，不静默退回默认。
    role: str | None = None
    # 显式权限域（仅当 role 为空时生效，供评测/内部调用；旧调用方兼容）
    acl: list[str] | None = None
    # 回放用：「把今天当成 12 月 14 号」能复现「数据没到」那条闸。
    # 默认关——线上允许任意改时钟，等于把「今天有没有数据」这条结论交给调用方。
    today: str | None = None


def _jsonable(v: Any) -> Any:
    """duckdb 会吐 Decimal / date / uuid，JSON 认不全。只降级非基础类型，数字不动。

    Decimal 要转 float 而不是 str：金额统一是 `round(...,2)`，
    转成字符串会让前端把一列数当文本排（`"1200.5" < "999.0"`），
    而演示里最容易看见的恰恰是这一列。
    """
    if v is None or isinstance(v, (int, float, str, bool)):
        return v
    if isinstance(v, Decimal):
        return float(v)
    return str(v)


def _vectors_live(timeout: float = 1.5) -> bool:
    """向量后端可不可用。不可用就退化纯 BM25，并在 /health 与页面上明说。

    siliconflow / cloud 后端只要有 key 就认为可用（真正的连通性在建索引时验证，失败会回退）；
    ollama 后端要真探活。不静默退化的理由：混合检索 vs 纯 BM25 是
    0.991 vs 0.955 的召回差（阶段 2），一次「查不到想要的表」若被当成模型不行，
    后面的判断就全错了。
    """
    backend = effective_backend()
    if backend == "siliconflow":
        return bool(siliconflow_api_key())
    if backend == "cloud":
        return bool(api_key())
    try:
        with urllib.request.urlopen(f"{OLLAMA_BASE}/api/tags", timeout=timeout) as r:
            return r.status == 200
    except Exception:  # noqa: BLE001
        return False


def w_vec_target() -> float:
    """向量权重，来自 `ADQUEST_W_VEC`（默认 0.3，设 0 = 纯 BM25）。

    这个变量以前的处境很典型：Dockerfile 和 compose 里都写着它，**代码里没人读**。
    于是 compose 注释里「想开混合检索就把 ADQUEST_W_VEC 设回 0.3」是句假话——
    真正决定走不走向量的只有启动时那次 ollama 探测。配置写了不等于配置生效。
    """
    raw = (os.environ.get("ADQUEST_W_VEC") or "").strip()
    if not raw:
        return 0.3
    try:
        v = float(raw)
    except ValueError:
        return 0.3  # 写错就当没写，别让一个拼错的变量把检索能力关掉
    return max(0.0, min(1.0, v))


def _degrade_reason() -> str:
    """为什么退化成纯 BM25。**分开说**：变量显式关的，别甩锅给后端没起。"""
    if w_vec_target() <= 0:
        return "ADQUEST_W_VEC=0，按键配置关闭向量召回"
    backend = effective_backend()
    if backend == "siliconflow":
        return "缺 SILICONFLOW_API_KEY，硅基流动 bge 向量召回关闭"
    if backend == "cloud":
        return "缺 DASHSCOPE_API_KEY，云端向量召回关闭"
    if EMBED_BACKEND == "siliconflow":
        return (f"缺 SILICONFLOW_API_KEY（bge 未启用，已退回本地 ollama），"
                f"且未连上 ollama（{OLLAMA_BASE}），向量召回关闭")
    return f"未连上 ollama（{OLLAMA_BASE}），向量召回关闭"


def _setup_hint(msg: str) -> str:
    """把启动期缺件翻成「该补哪一步」。

    这类错在代码里是 `raise SystemExit(...)`（继承 BaseException），
    `except Exception` **兜不住**——本机一切正常、容器里一进去就 500 吐 traceback，
    就是这么来的。缺件不是「查询失败」，是「部署没齐」，所以给 503 而不是 500。
    """
    if "schema.json" in msg:
        return f"{msg}。镜像里的顺序是 gen_data → load → semantic/loader，缺最后一步就重建镜像"
    if "DASHSCOPE_API_KEY" in msg:
        return f"{msg}。容器/沙箱里要显式传入（compose 已配 env_file: config/.env）"
    if "text-embedding" in msg or "embeddings" in msg:
        return f"{msg}。检查云端向量网关是否可达、key 是否有 embedding 权限"
    if ".duckdb" in msg or "database" in msg.lower():
        return f"{msg}。镜像里应自带库（scripts/load.py），宿主机挂载缺失时也会这样"
    return msg


def runtime() -> dict[str, Any]:
    if _RT:
        return _RT
    schema = load_schema()
    units = build_units(schema)
    w_target = w_vec_target()
    live = w_target > 0 and _vectors_live()
    vectors: list = []
    if live:
        try:
            vectors = load_or_build_vectors(corpus_text(units))
        except Exception:  # noqa: BLE001  缓存缺失 + 建索引失败 = 退回 BM25
            live = False
    raw = yaml.safe_load((ROOT / "semantic" / "tables.yaml").read_text(encoding="utf-8"))
    # 口径正文：`build/caliber.json` 是**唯一来源**（由 scripts/gen_caliber.py 从语义层派生）。
    # 读不到就置空——`caliber.answer()` 收空 dict 会返回 None，口径出口转反问，
    # 而不是在服务层编一段「大概是这么算的」。
    try:
        calib = json.loads((ROOT / "build" / "caliber.json").read_text(encoding="utf-8"))
        # 只取 `metrics` 这一层：`caliber.answer()` 拿它当「指标名 → 各节正文」的映射，
        # 传整份（含 meta）会让它把 "meta" 也当成一个指标名参与打分（实测踩到，
        # 表现是「投放消耗怎么算的」返回「语义层里没有这个词」）。
        calib = calib.get("metrics") or {}
    except Exception:  # noqa: BLE001
        calib = {}
    _RT.update({
        "schema": schema,
        "units": units,
        "caliber": calib,
        "searcher": HybridSearcher(units, corpus_text(units), vectors=vectors or []),
        "w_vec": w_target if live else 0.0,
        "vectors_live": live,
        # 对外只报**能查的**：22 张物理表里有 2 张整表不暴露（个人标签 / 算法特征），
        # 报 22 会让业务方以为「按用户标签也能问」。
        "tables": len(schema["tables"]),
        "tables_total": len(raw["tables"]),
        "metrics": len(schema["metrics"]),
        "t0": time.time(),
    })
    return _RT


def _allow_replay() -> bool:
    return os.environ.get("ADQUEST_ALLOW_REPLAY", "") in ("1", "true", "yes")


def payload(a: pipeline.Answer) -> dict[str, Any]:
    """`Answer` → JSON。**只做搬运**：没有哪个字段在这层被改写或补全。

    `clarify` 额外带 `ask_back`：把选项补进原问句的**完整问法**。
    前端「点选项」就是这个字符串再发一次（不是多轮，见模块头）。
    `accept_ask_back` 是「就按默认」按钮的问法——答案卡上写了「回就按默认我就按这个出数」，
    那就得真有一个按得下去的按钮，而不是让业务方自己把默认口径抄一遍。
    """
    clarifies = []
    for c in a.clarify or []:
        dead = set(c.get("dead") or [])
        opts = []
        for o in c.get("options") or []:
            short = str(o).split("（")[0].strip()  # 界面上的按钮文字
            opts.append({"label": o, "short": short,
                         "ask_back": f"{a.question}；{short}",
                         "dead": o in dead})
        accept = str(c.get("accept") or "")
        clarifies.append({"slot": c.get("slot", ""), "word": c.get("word", ""),
                          "options": opts,
                          "accept": accept,
                          "accept_ask_back": f"{a.question}；{accept}" if accept else ""})
    return {
        "question": a.question,
        "decision": a.decision,
        "sql": a.sql,
        "reason": a.reason,
        "suggest": a.suggest,
        "assumptions": a.assumptions,
        "columns": a.columns,
        "rows": [[_jsonable(v) for v in r] for r in a.rows],
        "n_rows": a.n_rows,
        "window": a.window,
        "caveats": a.caveats,
        "clarify": clarifies,
        "violations": a.violations,
        "repairs": a.repairs,
        "latency_ms": a.latency_ms,
        "usage": a.usage,
        "card": a.card(),
    }


def _run(question: str, today: str | None, on_event=None) -> pipeline.Answer:
    rt = runtime()
    return pipeline.ask(question, schema=rt["schema"], searcher=rt["searcher"],
                        units=rt["units"], w_vec=rt["w_vec"], today=today,
                        on_event=on_event)


# ================================================================ 分流（2026-12-18）
# 三个出口原来各开一个 API，用户不知道该调哪个。这里把 `router.route()` 接成唯一入口：
# `/api/ask` 先判该走哪条，再调对应出口。**产品意义比技术意义大**——
# 「两条路径共用一套门禁」这个设计，只有在同一个入口上才兑现；
# 分成两个 URL 就还是两个系统，只是碰巧在同一个仓库里。
#
# 三条不做的事：
#   · **不在服务层改写任何一路的结论**。kb 出口拒答就说拒答，caliber 答不了就转反问，
#     取数该拒就拒。分流只决定「问谁」，不决定「怎么答」。
#   · **不做模型兜底判断**。判成 sql 但那条路拒答了，不会「那就试试知识库」——
#     那会把「分流错了」和「两路都没有答案」混成一个无法归因的行为。
#   · **caliber → 反问不改契约**。`caliber.answer()` 返回 None 的既定契约是
#     「调用方转反问」，所以这里落到 clarify 出口，而不是自己编一句说明。
def _route_of(question: str) -> "router.Route":
    from ..generation import router
    rt = runtime()
    return router.route(question, router.metric_vocab(rt["schema"]))


def _ask_caliber(question: str) -> dict[str, Any]:
    """口径出口。`caliber.answer()` 返回 None = 这条路答不了 → 转反问（既定契约）。"""
    from ..generation import caliber
    t0 = time.perf_counter()
    rt = runtime()
    a = caliber.answer(question, "caliber", rt["caliber"], rt["schema"])
    ms = int((time.perf_counter() - t0) * 1000)
    if a is None:
        return {"exit": "clarify", "question": question, "latency_ms": ms,
                "text": "这句问的是某个指标的口径，但语义层里没有这个词，没法给定义。",
                "reason": "caliber.answer() 返回 None（词表未覆盖）",
                "citations": [], "unsupported": [], "uncited_sentences": [], "hits": []}
    return {"exit": "answer", "question": question, "latency_ms": ms,
            "text": a.text, "reason": a.why,
            "citations": [], "unsupported": [], "uncited_sentences": [],
            "hits": [], "metric": a.metric, "kind": a.kind}


def _ask_doc(question: str, acl: set[str] | None, k: int = 5,
             today: str | None = None) -> dict[str, Any]:
    """知识库出口：检索 → 阈值闸 → 冲突裁决 → 生成 → 引用闸。

    与 `/api/kb/ask` 走同一套代码，只是这里没有 `stream`（分流入口同步返回）。
    `today` 只用于版本/过期裁决（阶段 4）；不传则用系统当天。
    """
    from ..kb.answer import REFUSE_TEXT, render_prompt

    t0 = time.perf_counter()
    a = _kb()
    r = a.ask(question, acl=acl, k=k, today=today)
    if r.exit == "refuse":
        out = r.to_dict()
        out.setdefault("citations", [])
        out.setdefault("arbitration", {})
        out.setdefault("conflicts", [])
        # 前端答案卡统一读 question / latency_ms 两个字段画头部。
        # 缺了它们不会报错，只会渲染成「空问句 + undefined ms」——
        # 那种缺陷不抛异常，只在页面上看得出来，所以在这里补齐。
        out["question"] = question
        out["latency_ms"] = int((time.perf_counter() - t0) * 1000)
        return out

    ctx = a.build_context(r.hits)
    text = llm.chat([{"role": "user", "content": render_prompt(ctx, question,
                                                              arbitration=r.arbitration)}],
                    max_tokens=900).text
    cites, unsupported, uncited = a.verify(text, ctx)
    ms = int((time.perf_counter() - t0) * 1000)
    arb = r.arbitration or {}
    if unsupported:
        return {"exit": "refuse", "question": question, "latency_ms": ms,
                "text": "回答里出现了无法核对的引用编号，已拒绝提供。\n" + REFUSE_TEXT,
                "reason": f"引用闸拦下：编号 {unsupported} 不在本轮上下文内",
                "citations": [], "unsupported": unsupported,
                "uncited_sentences": [], "hits": r.to_dict()["hits"],
                "arbitration": arb, "conflicts": list(arb.get("groups") or [])}
    return {"exit": "answer", "question": question, "latency_ms": ms,
            "text": text,
            "reason": "" if not uncited else f"{len(uncited)} 句无引用",
            "citations": [c.__dict__ for c in cites], "unsupported": [],
            "uncited_sentences": uncited, "hits": r.to_dict()["hits"],
            "arbitration": arb, "conflicts": list(arb.get("groups") or [])}


def ask_routed(question: str, today: str | None = None,
               acl: set[str] | None = None, k: int = 5,
               role: str | None = None) -> dict[str, Any]:
    """唯一入口：判 → 调 → 把三条路的结果归一成一个响应体。

    响应体统一带 `route / role / exit / text / reason / citations`，**取数那一路补上它原有的字段**。
    为什么要归一：前端只认一个 `exit` 决定渲染什么，不需要为每条路写一套。
    融合后的权限/审计也在这里统一：同一角色 → 同一 acl（KB 检索裁剪），
    所有出口都写同一条审计日志（谁/问什么/走哪条路/召回与引用了哪些文档）。
    """
    role_name, role_acl = access.resolve_acl(role, list(acl) if acl is not None else None)
    route = _route_of(question)
    base: dict[str, Any] = {"route": route.route, "route_why": route.why,
                            "role": role_name, "acl_domains": sorted(role_acl)}

    if route.is_doc:
        out = {**base, **_ask_doc(question, set(role_acl), k, today=today)}
    elif route.is_caliber:
        out = {**base, **_ask_caliber(question)}
    else:
        # sql / clarify：走原链路，`payload()` 只做搬运
        ans = _run(question, today)
        body = payload(ans)
        # decision 是取数链路的既有取值（sql / refuse / clarify），映射成统一出口名。
        # **不覆盖 decision 本身**：它是那条路上的事实，改了就丢失「这条路自己怎么判的」。
        body["exit"] = {"sql": "answer", "refuse": "refuse", "clarify": "clarify"}.get(
            ans.decision, ans.decision)
        body["text"] = ans.card()
        body["citations"] = []
        out = {**base, **body}
    try:
        access.audit_body(question, out, role_name, acl=role_acl)
    except Exception as e:  # noqa: BLE001  审计失败不打断问答
        print(f"  (审计异常：{type(e).__name__}: {e})")
    return out


def _guard_today(today: str | None) -> None:
    if not today:
        return
    if not _allow_replay():
        raise HTTPException(status_code=400,
                            detail="today 只在回放时可用（设置 ADQUEST_ALLOW_REPLAY=1）")
    if not (len(today) == 8 and today.isdigit()):
        raise HTTPException(status_code=400, detail="today 用 YYYYMMDD")


@app.get("/api/health")
def health() -> JSONResponse:
    """数据到哪天 / 表数 / 指标数 / 检索模式 / 模型。

    **缺件必须 503**，不能 200 + `ok:false`：容器的 HEALTHCHECK 只看状态码，
    返回 200 会让「镜像里没库」这种状态显示成 healthy，比报错更难查。
    """
    try:
        rt = runtime()
    except SystemExit as e:
        return JSONResponse(status_code=503, content={"ok": False, "why": _setup_hint(str(e))})
    con = duckdb.connect(str(pipeline.DB), read_only=True)
    try:
        as_of = timewin.data_as_of(con)
    finally:
        con.close()
    return JSONResponse(content={
        "ok": True,
        "data_as_of": as_of,
        "tables": rt["tables"],
        "tables_total": rt["tables_total"],
        "metrics": rt["metrics"],
        "model": llm.PRIMARY_MODEL,
        # 只报「配了没配」，绝不回显 key 本身
        "model_key": bool(llm.api_key()),
        "retrieval": {
            "mode": "hybrid" if rt["vectors_live"] else "bm25-only",
            "w_vec": rt["w_vec"],
            "embed_model": active_embed_model(),
            "embed_backend": effective_backend(),
            "why": "" if rt["vectors_live"] else _degrade_reason(),
        },
        "uptime_s": int(time.time() - _STARTED),
    })


@app.get("/api/schema")
def schema_detail() -> JSONResponse:
    """语义层明细：20 张**可暴露**表的字段 / 粒度 / 关联键。

    页面上「语义层 20 表」是个可点的入口，点开就得能核对「这系统到底知道哪些表」，
    不能只是一个装饰数字。这里仍然只搬运 schema.json：不改名、不补字段、不改判断。

    `excluded_tables`（个人标签 / 算法特征）单独给，不混进 tables——
    `/health` 报的 tables 是 20，这里也必须是 20，两个数字对不上就是 bug。
    """
    try:
        rt = runtime()
    except SystemExit as e:
        return JSONResponse(status_code=503, content={"ok": False, "why": _setup_hint(str(e))})
    s = rt["schema"]
    tables = [
        {
            "name": t["name"], "cn": t.get("cn", ""), "layer": t.get("layer", ""),
            "grain": t.get("grain", ""), "refresh": t.get("refresh", ""),
            "columns": [{"n": c["n"], "cn": c.get("cn", ""), "type": c.get("type", "")}
                        for c in t.get("columns", [])],
        }
        for t in s["tables"] if t.get("expose", True)
    ]
    return JSONResponse(content={
        "tables": tables,
        "joins": s.get("joins") or [],
        "excluded": s.get("excluded_tables") or [],
    })


@app.get("/api/roles")
def roles_api() -> JSONResponse:
    """角色与权限域（阶段 5 / 融合）：页面角色切换器与审计都读这一份。"""
    return JSONResponse(content=access.roles_payload())


@app.post("/api/ask")
def ask_api(req: AskIn) -> JSONResponse:
    """统一入口：先分流，再调对应出口。响应体带 `route` 说明走了哪条路。

    `route` / `route_why` 是这一层新增的两个字段，**它们不是调试信息**：
    业务方看到的答案形态完全不同（表格 vs 一段带引用的说明 vs 一句反问），
    不告诉他在哪条路上，他会以为是同一个东西换了个样子。
    """
    _guard_today(req.today)
    t0 = time.perf_counter()
    try:
        body = ask_routed(req.question.strip(), req.today, acl=req.acl, role=req.role)
    except ValueError as e:
        return JSONResponse(status_code=400, content={"error": str(e), "code": 400})
    except SystemExit as e:
        # 缺 schema / 缺 key 是「部署没齐」，不是「这条问不出来」：503，且不许吐 traceback。
        return JSONResponse(status_code=503,
                            content={"error": _setup_hint(str(e)), "code": 503})
    except llm.NeedsApproval as e:
        # 升级档是红线：服务层不许自己换模型，也不许把「需要更强模型」说成「查不了」。
        raise HTTPException(status_code=403, detail=f"需要更强模型，待确认：{e}") from e
    except Exception as e:  # noqa: BLE001
        return JSONResponse(status_code=500,
                            content={"error": f"{type(e).__name__}: {e}"[:400]})
    body["server_ms"] = int((time.perf_counter() - t0) * 1000)
    return JSONResponse(content=body)


@app.post("/api/ask/stream")
async def ask_stream(req: AskIn) -> StreamingResponse:
    """SSE：`event: <kind>` + `data: <json>`。最后一定有一个 `answer` 或 `error`。

    浏览器 EventSource 只支持 GET，所以前端用 `fetch` + 手写 SSE 解析（见 index.html）；
    换句话说这里不加 GET 变体——问句放进 URL 会被网关、日志、浏览器历史各留一份。
    """
    _guard_today(req.today)
    try:
        role_name, role_acl = access.resolve_acl(
            req.role, list(req.acl) if req.acl is not None else None)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    q: queue.Queue[tuple[str, dict | None]] = queue.Queue()

    def worker() -> None:
        def on_event(kind: str, data: dict) -> None:
            q.put((kind, data))

        try:
            route = _route_of(req.question.strip())
            # 分流这件事本身要吐一个事件：页面得先知道「这次走的是哪条路」，
            # 否则前端在 doc 出口上会一直等 sql 才会有的步骤事件，看起来像卡住。
            on_event("route", {"route": route.route, "why": route.why,
                               "role": role_name})
            if route.is_doc or route.is_caliber:
                # 这两条路没有可流式的中间步骤（检索是毫秒级、生成是一次调用），
                # 所以直接给最终结果。**不伪造步骤事件**凑进度条。
                on_event("answer", ask_routed(req.question.strip(), req.today,
                                              acl=req.acl, role=req.role))
            else:
                ans = _run(req.question.strip(), req.today, on_event=on_event)
                body = payload(ans)
                body["exit"] = {"sql": "answer", "refuse": "refuse", "clarify": "clarify"}.get(
                    ans.decision, ans.decision)
                body["route"] = "sql"
                body["role"] = role_name
                body["acl_domains"] = sorted(role_acl)
                body["citations"] = []
                try:
                    access.audit_body(req.question.strip(), body, role_name, acl=role_acl)
                except Exception as e:  # noqa: BLE001
                    print(f"  (审计异常：{type(e).__name__}: {e})")
                on_event("answer", body)
        except SystemExit as e:
            q.put(("error", {"message": _setup_hint(str(e)), "code": 503}))
        except llm.NeedsApproval as e:
            q.put(("error", {"message": f"需要更强模型，待确认：{e}", "code": 403}))
        except Exception as e:  # noqa: BLE001
            q.put(("error", {"message": f"{type(e).__name__}: {e}"[:400], "code": 500}))
        finally:
            q.put(("__end__", None))

    threading.Thread(target=worker, daemon=True).start()

    async def gen() -> AsyncIterable[bytes]:
        while True:
            kind, data = await asyncio.to_thread(q.get)
            if kind == "__end__":
                break
            body = json.dumps(data or {}, ensure_ascii=False)
            yield f"event: {kind}\ndata: {body}\n\n".encode()

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache",
                                      "X-Accel-Buffering": "no"})


@app.get("/api/examples")
def examples() -> dict[str, list[dict[str, str]]]:
    """页面上那几个示例问法。**不是评测数据**，只为了让第一次打开的人不用想问题。"""
    return {"items": EXAMPLES}


# ============================================================== 知识库出口（阶段 3）
# 与上面的取数出口**并列**，不合并进 `/api/ask`：
# 两条路的产物结构不同（一个是数字表，一个是带引用的文字），
# 混在一个响应里前端要按字段猜类型，而猜错的表现是「静默少显示一块」。
# 分流（该走哪条）由 `generation/router.py` 判，判完再调对应出口——
# 那一步还没接（见 docs/stage-kb-3.md 第五节），所以这里先给显式入口。

_KB = None
_KB_LOCK = threading.Lock()


def _kb():
    """知识库单例。惰性构建：向量与 BM25 索引要读 build/corpus.json，
    启动时构建会让「只想查健康状态」的探活请求也等几秒。"""
    global _KB
    if _KB is None:
        with _KB_LOCK:
            if _KB is None:
                from ..kb.answer import KBAnswerer
                _KB = KBAnswerer()
    return _KB


class KBAskIn(BaseModel):
    question: str = Field(min_length=1, max_length=500)
    role: str | None = None
    acl: list[str] | None = None
    k: int = Field(default=5, ge=1, le=10)
    stream: bool = False


@app.get("/api/kb/health")
def kb_health() -> dict[str, Any]:
    """报告索引是否可用、向量是否退化、块数与阈值。

    **退化必须说出来**：只跑 BM25 与混合检索的召回差是两位数百分比，
    一次「找不到」若被当成「语料里没有」，后面的判断全错。
    """
    from ..kb.answer import THRESHOLD

    try:
        idx = _kb().index
    except SystemExit as e:
        return {"ok": False, "error": str(e)}
    return {
        "ok": bool(idx.kids),
        "docs": len({c["doc_id"] for c in idx.kids}),
        "chunks": len(idx.kids),
        "vectors": len(idx.vectors),
        "vector_error": getattr(idx, "vector_error", ""),
        "mode": "hybrid" if idx.vectors else "bm25-only",
        "threshold": THRESHOLD,
        "fingerprint": (idx.payload or {}).get("fingerprint"),
    }


@app.post("/api/kb/ask")
def kb_ask(req: KBAskIn) -> JSONResponse:
    """知识库显式入口（与 `/api/ask` 分流后的 doc 出口同一套代码）。

    `role` 缺省=投放；显式 `acl` 仅在未传 role 时兼容旧调用方。
    返回体与统一入口一致：exit / text / citations / hits / arbitration / conflicts / role。
    """
    q = req.question.strip()
    try:
        role_name, role_acl = access.resolve_acl(req.role, req.acl)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    out = _ask_doc(q, set(role_acl), req.k)
    out["route"] = "doc"
    out["role"] = role_name
    out["acl_domains"] = sorted(role_acl)
    try:
        access.audit_body(q, out, role_name, route="doc", acl=role_acl)
    except Exception as e:  # noqa: BLE001
        print(f"  (审计异常：{type(e).__name__}: {e})")
    return JSONResponse(content=out)


@app.get("/api/kb/doc")
def kb_doc(chunk_id: str, roles: str = "投放", role: str = "") -> JSONResponse:
    """取某块的原文，供前端点引用后展开。

    **权限在这里也要再查一遍**：前端拿到的 chunk_id 来自上一次回答，
    但用户可能换了角色或链接被转发。引用能点开不等于内容该给他看。
    这里不复用检索侧的裁剪逻辑，是因为那条路径的前提（候选池）在这里不存在。
    `role` 传角色名（新前端）；`roles` 逗号分隔权限域（旧调用方兼容）。
    """
    idx = _kb().index
    c = idx.by_id.get(chunk_id)
    if not c:
        raise HTTPException(status_code=404, detail="chunk 不存在")
    if role.strip():
        try:
            want = set(access.acl_for(role.strip()))
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
    else:
        want = {x for x in roles.split(",") if x}
    if not (set(c.get("acl") or []) & want):
        raise HTTPException(status_code=403, detail="无权访问该块")
    return JSONResponse(content={
        "chunk_id": chunk_id,
        "doc_id": c["doc_id"],
        "title": c["title"],
        "anchor": c["anchor"],
        "source_path": c["source_path"],
        "level": c["level"],
        "text": c["text"],
        "meta": {k: c.get(k) for k in
                 ("kind", "domain", "authority", "version",
                  "effective_from", "effective_to", "acl")},
    })


EXAMPLES = [
    {"q": "最近7天消耗是多少", "why": "正常答：一条完整句"},
    {"q": "按行业名称看最近7天消耗，前十", "why": "正常答：跨表关联（事实表 join 维表）"},
    {"q": "上周的激活成本是多少", "why": "正常答：自然周 + 比率"},
    {"q": "实时的有没有", "why": "拒答：库里只有 T+1 快照"},
    {"q": "算一下明天的消耗", "why": "拒答：未来没有分区"},
    {"q": "跟上周比呢", "why": "反问：承接上文的半句话"},
    {"q": "打不正", "why": "反问：行话，两个口径都算得出"},
]


@app.get("/")
def index() -> FileResponse:
    return FileResponse(STATIC / "index.html")


def main() -> None:
    import uvicorn

    # 发布沙箱只注入 PORT（且必须 bind 0.0.0.0），本机沿用 ADQUEST_PORT/HOST。
    # 优先级：ADQUEST_PORT 显式设置 > PORT（沙箱）> 8000；host 有 PORT 时默认放开。
    port_raw = os.environ.get("ADQUEST_PORT") or os.environ.get("PORT") or "8000"
    host_default = "0.0.0.0" if os.environ.get("PORT") and not os.environ.get("ADQUEST_HOST") else "127.0.0.1"
    host = os.environ.get("ADQUEST_HOST", host_default)
    uvicorn.run(app, host=host, port=int(port_raw), log_level="info")


if __name__ == "__main__":
    main()
