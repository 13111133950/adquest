"""阶段 7 服务化自测：HTTP 形状、SSE 事件、反问按钮能不能真按。

**不调真模型、不花钱**：`llm.chat` 换成桩，服务层以下全是真代码
（真语义层、真检索、真闸门、真 duckdb）。这条边界是有意的——
服务化最怕的是「接口通了、里面被改成另一套逻辑」，
所以这里断言的是 **答案内容**，不只是状态码。

四段：
  A. /api/health 报的是真事实（快照日、表数、检索是不是退了 BM25）
  B. 五种结局的 JSON 形状（sql / clarify / refuse / invalid / error）
  C. SSE：事件顺序真的是「窗口 → 检索 → 模型 → 校验 → 执行 → answer」，
     而不是前端编的假进度
  D. 交互承诺：反问卡上每个按钮的问法（ask_back / accept_ask_back）都能真按下去
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import duckdb

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

try:
    from fastapi.testclient import TestClient  # noqa: E402
except ModuleNotFoundError as e:  # 服务依赖不在默认安装里，别让人以为是代码坏了
    raise SystemExit(
        "这个自测要服务依赖：`uv sync --extra service --group dev`，"
        "然后 `uv run python eval/test_service.py`（其它离线自测用系统 python 即可）"
    ) from e

from adquest.generation import llm, pipeline, timewin  # noqa: E402
from adquest.service import app as svc  # noqa: E402

CLIENT = TestClient(svc.app)
AS_OF = timewin.data_as_of(duckdb.connect(str(ROOT / "adquest.duckdb"), read_only=True))

OK_SQL = ("select round(sum(ad_cost), 2) as v from adadm.mid_buy_convert_1d "
          "where dt = '20261211'")
OK_JSON = json.dumps({"decision": "sql", "sql": OK_SQL, "reason": "按消耗算",
                      "assumptions": []}, ensure_ascii=False)
REFUSE_JSON = json.dumps({"decision": "refuse", "sql": "",
                          "reason": "本层没有分设备口径", "assumptions": []},
                         ensure_ascii=False)
BAD_JSON = json.dumps({"decision": "sql",
                       "sql": "select sum(ad_cost) from adadm.mid_buy_convert_1d",
                       "reason": "没带分区", "assumptions": []}, ensure_ascii=False)


def _stub(text: str):
    def _chat(messages, model=None, **kw):
        return llm.Reply(text=text, model="stub", prompt_tokens=5600,
                         completion_tokens=120, latency_ms=5)
    return _chat


def _with(text: str, fn):
    orig = llm.chat
    llm.chat = _stub(text)
    try:
        return fn()
    finally:
        llm.chat = orig


def _boom(*a, **kw):
    raise AssertionError("这条路径不该调用模型")


def _events(body: str) -> list[tuple[str, dict]]:
    out = []
    for chunk in body.split("\n\n"):
        if not chunk.strip():
            continue
        ev, data = "", ""
        for line in chunk.split("\n"):
            if line.startswith("event:"):
                ev = line[6:].strip()
            elif line.startswith("data:"):
                data = line[5:].strip()
        if ev:
            out.append((ev, json.loads(data) if data else {}))
    return out


def main() -> int:
    ok = fail = 0

    def chk(name: str, cond: bool, detail: str = "") -> None:
        nonlocal ok, fail
        ok += bool(cond)
        fail += (not cond)
        print(f"{'OK  ' if cond else 'FAIL'} {name}" + (f"  <- {detail}" if detail and not cond else ""))

    # ---------- A. health ----------
    h = CLIENT.get("/api/health")
    b = h.json()
    chk("A /health 200", h.status_code == 200, str(h.status_code))
    chk("A /health 报真快照日", b.get("data_as_of") == AS_OF, f"{b.get('data_as_of')} != {AS_OF}")
    # 对外只报**能查的** 21 张：23 张语义表里 2 张整表不暴露（个人标签 / 算法特征）。
    # 2026-12-18 起 devagent 交付表 mid_buy_convert_group_1d 自动登记进语义层，
    # 可查表由 20 增到 21——断言随真实语义层走，不把旧数字钉死。
    chk("A /health 表数 21（可查）", b.get("tables") == 21, str(b.get("tables")))
    # 基线 22 张；devagent 交付表上线后会自动登记进语义层、物理库只增 → 断言 ≥ 22
    chk("A /health 另报物理表总数 ≥23（含交付自动登记表）",
        (b.get("tables_total") or 0) >= 23, str(b.get("tables_total")))
    chk("A /health 指标数 32（2026-12-16 新增 pay_rate_7d）", b.get("metrics") == 32, str(b.get("metrics")))
    chk("A /health 说清检索模式", b.get("retrieval", {}).get("mode") in ("hybrid", "bm25-only"),
        str(b.get("retrieval")))
    if b.get("retrieval", {}).get("mode") == "bm25-only":
        chk("A 退了 BM25 必须给理由", bool(b["retrieval"].get("why")), "退化没写原因 = 静默降级")

    # ---------- B. 五种结局 ----------
    r = _with(OK_JSON, lambda: CLIENT.post("/api/ask", json={"question": "昨天花了多少"}))
    j = r.json()
    chk("B sql 200", r.status_code == 200, str(r.status_code))
    chk("B sql 决策与行列都在", j["decision"] == "sql" and j["columns"] == ["v"] and len(j["rows"]) == 1,
        f"{j['decision']} {j['columns']} {j['rows']}")
    chk("B sql 答案卡非空", "答案" in j.get("card", ""), j.get("card", "")[:60])
    chk("B sql 数值没被转成字符串", isinstance(j["rows"][0][0], (int, float)), type(j["rows"][0][0]).__name__)

    r = CLIENT.post("/api/ask", json={"question": "跟上周比呢"})
    j = r.json()
    chk("B clarify 零模型调用", j["decision"] == "clarify" and "未调用模型" in j["usage"], j["usage"])
    chk("B clarify 带槽位", [c["slot"] for c in j["clarify"]] == ["followup"], str(j["clarify"]))
    chk("B clarify 给默认口径", bool(j["assumptions"]), "没默认口径 = 把问题原样退回")

    r = _with(REFUSE_JSON, lambda: CLIENT.post("/api/ask", json={"question": "按设备看消耗"}))
    j = r.json()
    chk("B refuse 200 + 原因", r.status_code == 200 and j["decision"] == "refuse" and j["reason"],
        f"{r.status_code} {j.get('decision')}")

    r = _with(BAD_JSON, lambda: CLIENT.post("/api/ask", json={"question": "昨天花了多少"}))
    j = r.json()
    chk("B invalid 不是 500", r.status_code == 200 and j["decision"] == "invalid", f"{r.status_code} {j.get('decision')}")
    chk("B invalid 给出违规项", bool(j["violations"]), str(j["violations"]))

    # error：让 _run 抛，看是否被兜成结构化 JSON（不许 500 页面吐堆栈）
    orig_run = svc._run

    def boom_run(*a, **kw):
        raise RuntimeError("假装底层炸了 secret-token=abc")
    svc._run = boom_run
    try:
        r = CLIENT.post("/api/ask", json={"question": "昨天花了多少"})
    finally:
        svc._run = orig_run
    j = r.json()
    chk("B 异常兜成 JSON 500", r.status_code == 500 and "error" in j, f"{r.status_code} {r.text[:60]}")
    chk("B 异常不吐 traceback", "Traceback" not in r.text, r.text[:80])

    # ---------- C. SSE ----------
    r = _with(OK_JSON, lambda: CLIENT.post("/api/ask/stream", json={"question": "昨天花了多少"}))
    evs = _events(r.text)
    kinds = [k for k, _ in evs]
    chk("C SSE 是 text/event-stream", r.headers.get("content-type", "").startswith("text/event-stream"),
        r.headers.get("content-type", ""))
    # 2026-12-18 起首事件多了一个 `route`（分流判定）：页面要先知道这次走哪条路，
    # 否则在 doc/caliber 出口上会一直等只属于取数路的步骤事件，看起来像卡住。
    # 它排在最前、且**只有它**是新增的——后面六个步骤事件的顺序仍逐个锁死，
    # 不因为多了一个前缀就把整段放宽成「包含即可」。
    chk("C 首事件是分流判定",
        kinds[:1] == ["route"] and evs[0][1].get("route") == "sql", str(kinds[:2]))
    chk("C 事件按真实步骤走",
        kinds[1:7] == ["window", "select", "generate", "reply", "validate", "execute"], str(kinds))
    chk("C 末尾是 answer", kinds[-1] == "answer", str(kinds))
    chk("C answer 带完整结果", evs[-1][1].get("decision") == "sql" and evs[-1][1].get("rows"),
        str(evs[-1][1])[:60])
    chk("C 校验事件带过审 SQL", any(k == "validate" and d.get("ok") and d.get("sql") for k, d in evs),
        "过审后才把 SQL 推给前端")

    # 拒答路径：事件里必须有 gate，且没有 generate（模型没被调用）
    r = CLIENT.post("/api/ask/stream", json={"question": "跟上周比呢"})
    kinds = [k for k, _ in _events(r.text)]
    chk("C 反问路径不调模型", "generate" not in kinds, str(kinds))
    chk("C 反问路径事件含 clarify", "clarify" in kinds, str(kinds))

    # ---------- D. 按钮能不能真按 ----------
    j = CLIENT.post("/api/ask", json={"question": "哪个包最亏"}).json()
    opts = [dict(o, slot=c["slot"]) for c in j["clarify"] for o in c["options"]]
    live = [o for o in opts if not o["dead"]]
    dead = [o for o in opts if o["dead"]]
    chk("D 每个可点选项都带完整问法", all(o["ask_back"].endswith(o["short"]) for o in live),
        str([o["ask_back"] for o in live]))
    chk("D 有真·不可点选项（毛利/大促那几天）", len(dead) >= 1, str(dead))

    # 按下去**它自己那个槽位**必须消失。别的槽位还在是对的（r21 两种歧义叠在一起，
    # 答了一个不等于答了另一个）；这里只断言「按的那个按钮生效」。
    orig_chat = llm.chat
    llm.chat = _boom
    try:
        still = []
        for o in live:
            jj = CLIENT.post("/api/ask", json={"question": o["ask_back"]}).json()
            if jj["decision"] == "clarify" and any(c["slot"] == o["slot"] for c in jj["clarify"]):
                still.append((o["short"], o["slot"]))
    finally:
        llm.chat = orig_chat
    chk("D 点选项后该槽位消失", not still, str(still))

    # 「就按默认」按钮：accept_ask_back 必须真能出数（这里用桩模型，验的是闸门放行）
    j = CLIENT.post("/api/ask", json={"question": "昨天的量咋样"}).json()
    c0 = j["clarify"][0]
    chk("D 默认口径按钮存在", bool(c0.get("accept_ask_back")), str(c0))
    r = _with(OK_JSON, lambda: CLIENT.post("/api/ask", json={"question": c0["accept_ask_back"]}))
    chk("D 按默认后进入出数路径", r.json()["decision"] == "sql", r.json()["decision"])

    # ---------- E. 回放开关 ----------
    r = CLIENT.post("/api/ask", json={"question": "今天消耗多少", "today": "20261215"})
    chk("E 默认不许改时钟", r.status_code == 400, str(r.status_code))
    os.environ["ADQUEST_ALLOW_REPLAY"] = "1"
    try:
        # 快照日 20261212，把「今天」当成 20261215 → 数据没到，必须拒
        r = CLIENT.post("/api/ask", json={"question": "今天消耗多少", "today": "20261215"})
        j = r.json()
        chk("E 回放开启后能复现「数据没到」",
            j["decision"] == "refuse" and AS_OF in j["reason"], j.get("reason", "")[:60])
        r = CLIENT.post("/api/ask", json={"question": "今天消耗多少", "today": "2026-12-15"})
        chk("E 回放日期格式错要 400", r.status_code == 400, str(r.status_code))
    finally:
        os.environ.pop("ADQUEST_ALLOW_REPLAY", None)

    # ---------- F. 观测不许拖垮主链路 ----------
    def bad_hook(kind, data):
        raise RuntimeError("前端渲染炸了")

    orig = llm.chat
    llm.chat = _stub(OK_JSON)
    try:
        ans = pipeline.ask("昨天花了多少", on_event=bad_hook)
    finally:
        llm.chat = orig
    chk("F on_event 抛异常不影响取数", ans.decision == "sql" and ans.n_rows == 1,
        f"{ans.decision}/{ans.n_rows}")

    # ---------- G. 页面 ----------
    r = CLIENT.get("/")
    chk("G 首页可打开且叫「游戏广告百晓生」",
        r.status_code == 200 and "游戏广告百晓生" in r.text and "adquest" not in r.text,
        str(r.status_code))
    chk("G 首页不依赖外网 CDN", "http://" not in r.text.replace("http://127.0.0.1", "")
        and "https://cdn" not in r.text, "离线演示要求零外部依赖")

    # ---------- H. 配置写了就得真生效 ----------
    # 起因：ADQUEST_W_VEC 在 Dockerfile 与 compose 里都写着，代码里没人读。
    # 于是「想开混合检索就把它设回 0.3」是句假话——真正起作用的只有 ollama 探测。
    # 这类死配置比没配置更坏：它让人以为开关拨过了。
    chk("H 不设变量时默认 0.3", svc.w_vec_target() == 0.3, str(svc.w_vec_target()))
    for raw, want in (("0", 0.0), ("0.5", 0.5), ("abc", 0.3), ("-1", 0.0), ("2", 1.0)):
        os.environ["ADQUEST_W_VEC"] = raw
        got = svc.w_vec_target()
        chk(f"H ADQUEST_W_VEC={raw} → {want}", got == want, f"得到 {got}")

    os.environ["ADQUEST_W_VEC"] = "0"
    try:
        chk("H 显式关掉时理由不许甩锅给 ollama", "ADQUEST_W_VEC" in svc._degrade_reason(),
            svc._degrade_reason())
        svc._RT.clear()                      # 强制按新变量重建运行时
        rt = svc.runtime()
        chk("H 设 0 后运行时真走 BM25", rt["vectors_live"] is False and rt["w_vec"] == 0.0,
            f"live={rt['vectors_live']} w_vec={rt['w_vec']}")
        h2 = CLIENT.get("/api/health").json()["retrieval"]
        chk("H 设 0 后 /health 报 bm25-only",
            h2["mode"] == "bm25-only" and h2["w_vec"] == 0.0, str(h2))
    finally:
        os.environ.pop("ADQUEST_W_VEC", None)
        svc._RT.clear()                      # 别把测试用的运行时常驻给后面的调用

    # ---------- I. 缺件是「部署没齐」，不是「这条问不出来」 ----------
    # 起因：镜像漏跑 semantic/loader.py → 容器里 /api/health 直接 500，日志一屏 traceback。
    # 根子是 load_schema / 缺 key 都 `raise SystemExit`（继承 BaseException），
    # 而服务层写的是 `except Exception` —— 兜不住。本机有 build/schema.json，所以永远看不见。
    os.environ["ADQUEST_W_VEC"] = "0"
    orig_schema = svc.load_schema

    def _no_schema(*a, **kw):
        raise SystemExit("缺 build/schema.json，先跑 `uv run python semantic/loader.py`")

    svc.load_schema = _no_schema
    svc._RT.clear()
    try:
        h3 = CLIENT.get("/api/health")
        chk("I 缺 schema 时 /health 是 503 不是 500", h3.status_code == 503, str(h3.status_code))
        why = h3.json().get("why", "")
        chk("I /health 说清缺什么且指向补法", "schema.json" in why and "重建镜像" in why, why[:70])

        r3 = CLIENT.post("/api/ask", json={"question": "昨天花了多少"})
        chk("I 缺 schema 时 /ask 是 503 且给 hint",
            r3.status_code == 503 and "重建镜像" in r3.json().get("error", ""),
            f"{r3.status_code} {str(r3.json())[:70]}")

        sc3 = CLIENT.get("/api/schema")
        chk("I 缺 schema 时 /api/schema 也是 503",
            sc3.status_code == 503 and "重建镜像" in sc3.json().get("why", ""),
            f"{sc3.status_code} {str(sc3.json())[:70]}")

        s3 = CLIENT.post("/api/ask/stream", json={"question": "昨天花了多少"})
        ev3 = _events(s3.text)
        chk("I SSE 必须是 error 事件而不是空流结束",
            any(k == "error" and v.get("code") == 503 for k, v in ev3), str(ev3)[:110])
    finally:
        svc.load_schema = orig_schema
        svc._RT.clear()

    def _no_key(*a, **kw):
        raise SystemExit("缺 DASHSCOPE_API_KEY（放 config/.env 或环境变量）")

    orig_chat = llm.chat
    llm.chat = _no_key
    try:
        r4 = CLIENT.post("/api/ask", json={"question": "昨天花了多少"})
        chk("I 缺 key 时 /ask 是 503 且指向 env_file",
            r4.status_code == 503 and "env_file" in r4.json().get("error", ""),
            f"{r4.status_code} {str(r4.json())[:80]}")
    finally:
        llm.chat = orig_chat
        os.environ.pop("ADQUEST_W_VEC", None)
        svc._RT.clear()

    chk("I /health 只报 key 配没配、不回显", isinstance(b.get("model_key"), bool)
        and all("sk-" not in str(v) for v in b.values()), str(b.get("model_key")))

    # J. 语义层明细接口：页面顶部「20 表」可点，展开的就是这份数据
    sc = CLIENT.get("/api/schema")
    sdata = sc.json() if sc.status_code == 200 else {}
    chk("J /api/schema 200 且表数与 /health 一致",
        sc.status_code == 200 and len(sdata.get("tables", [])) == b["tables"],
        f"{sc.status_code} tables={len(sdata.get('tables', []))} health={b['tables']}")
    ex = set(sdata.get("excluded", []))
    names = {t["name"] for t in sdata.get("tables", [])}
    chk("J 整表不暴露的两张不混进可查表", bool(ex) and not (ex & names), str(ex))
    chk("J 每张表都给出字段与粒度（详情不是空壳）",
        bool(names) and all(t.get("columns") and t.get("grain") for t in sdata["tables"]), "")
    known = names | ex
    chk("J 关联键两端都是真表",
        bool(sdata.get("joins")) and all(j["left"] in known and j["right"] in known
                                      for j in sdata["joins"]), f"{len(sdata.get('joins', []))} joins")
    ex_items = CLIENT.get("/api/examples").json()["items"]
    chk("J 默认示例含一条跨表关联问法",
        any("跨表" in str(it.get("why", "")) for it in ex_items), str(ex_items)[:110])

    print(f"\n服务化自测：{ok + fail} 条 → {'全部符合预期' if fail == 0 else f'{fail} 条不符合预期'}")
    return 1 if fail else 0


if __name__ == "__main__":
    raise SystemExit(main())
