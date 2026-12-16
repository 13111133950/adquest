"""一条查询走完：检索 → 候选 → Prompt → 生成 → 静态校验 → 转方言 → 执行。

返回结构化 `Answer` 而不是一句自然语言，因为下游有三个消费者：
  · CLI / Demo：要人看得懂的卡片（数字 + 用了哪版口径 + 能不能答）
  · 评测：要可比对的结果集与失败原因（阶段 6）
  · 简历/面试：要一条条可复现的 trace（为什么拒答、拦在哪一闸）

五种结局必须区分，混成「失败」就没法归因：
  sql      生成且通过校验、执行成功
  clarify  口径不明，**先反问一句**（歧义词命中且缺关键槽位，见 clarify.py）
  refuse   确定性拒答（粒度不可达 / 受限字段 / 模型自己判定不答）
  invalid  生成了但没过静态校验（阶段 4 的自修复入口）
  error    调用或执行异常（网络、超时、SQL 运行时错误）

`clarify` 是 2026-12-14 加的第三个出口。原来只有「答 / 拒」：模糊问法要么硬答
（r20/r21/r24 全部硬答，r21 三次三个答案），要么拒答。**拒答是承认不知道，
硬答是假装知道**，而后者更危险——业务方拿到一个「看着精确的数」会直接用。
它排在闸 0 之后：问清也答不了的（粒度不可达）由闸 0 先拒，反问只留给「问清就能答」的。
"""

from __future__ import annotations

import json
import re
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import duckdb

from ..retrieval import build_units, corpus_text, load_schema
from ..retrieval.hybrid import HybridSearcher
from . import caveat, clarify, llm, prompt, refuse, repair, timewin
from .select import blocked_advice, blocked_reasons, select
from .select import required_filters as _req_filters
from .validate import check_sql

ROOT = Path(__file__).resolve().parents[3]
DB = ROOT / "adquest.duckdb"
MAX_ROWS = 100

# 进度回调：`(kind, payload)`。服务化（阶段 7）用它做流式进度，
# 走的都是**真实发生的步骤**（闸门、调模型、校验、执行），不是定时假吐几个字。
EventHook = Callable[[str, dict], None]


@dataclass
class Answer:
    question: str
    decision: str
    sql: str = ""
    sql_duckdb: str = ""
    reason: str = ""
    suggest: list[str] = field(default_factory=list)
    assumptions: list[str] = field(default_factory=list)
    columns: list[str] = field(default_factory=list)
    rows: list[list] = field(default_factory=list)
    n_rows: int = 0
    violations: list[str] = field(default_factory=list)
    window: dict = field(default_factory=dict)
    usage: str = ""
    latency_ms: int = 0
    trace: dict = field(default_factory=dict)
    repairs: int = 0
    attempts: list[dict] = field(default_factory=list)
    refused_after_repair: bool = False
    clarify: list[dict] = field(default_factory=list)
    # 答得出、但数只是上限（如按维度加总的 UV）。由语义层推出来，不靠模型自觉说明。
    caveats: list[str] = field(default_factory=list)

    @property
    def first_violation(self) -> str:
        """首版被拦的那条违规。答案卡要显示它——「修好了」和「一开始就对」不是一回事。"""
        for a in self.attempts:
            if a.get("violations"):
                return str(a["violations"][0])
        return ""

    def repair_note(self) -> str:
        if not self.repairs:
            return ""
        if self.decision == "sql":
            return f"自修复：第 {self.repairs} 轮通过（首版被拦：{self.first_violation}）"
        if self.refused_after_repair:
            return f"自修复：{self.repairs} 轮改不动，转为拒答"
        return f"自修复：{self.repairs} 轮后仍未通过"

    def card(self) -> str:
        """给业务方看的答案卡：数字 + 口径 + 边界，不露 SQL 细节。"""
        head = "=== 答案 ==="
        w = self.window
        lines = [head, f"问题：{self.question}"]
        if self.decision == "refuse":
            lines += [f"结论：答不了 —— {self.reason}"]
            if self.repairs:
                lines.append(self.repair_note())
            if self.suggest:
                lines += ["可以这样问：", *[f"  · {s}" for s in self.suggest]]
        elif self.decision == "clarify":
            # 反问卡只做两件事：问清一句、给一个默认。不给默认等于把问题原样退回。
            lines += [f"结论：先确认口径再出数 —— {self.reason}"]
            if self.assumptions:
                lines.append("默认口径（回「就按默认」，我直接按这个出数）：" + "；".join(self.assumptions))
            lines.append("为什么问：这几个词在本层对应两个以上能算的口径，替你挑一个就是把口径风险留给你")
        elif self.decision == "invalid":
            lines += ["结论：生成的 SQL 没过静态校验，已拦下（未执行）", *self.violations]
            lines.append(self.repair_note())
        elif self.decision == "error":
            lines += [f"结论：执行失败 —— {self.reason}"]
        else:
            lines += [f"数据窗口：{w.get('start')} ~ {w.get('end')}（{w.get('days')} 天，快照日 {w.get('as_of')}）"]
            if self.columns:
                lines.append("字段：" + " | ".join(self.columns))
            for r in self.rows[:10]:
                lines.append("  " + " | ".join("" if v is None else str(v) for v in r))
            if self.n_rows > len(self.rows[:10]):
                lines.append(f"  ……共 {self.n_rows} 行")
            lines.append(f"口径：{self.reason}")
            if self.caveats:
                lines += [f"注意：{c}" for c in self.caveats]
            if self.assumptions:
                lines.append("假设：" + "；".join(self.assumptions))
            if self.repairs:
                lines.append(self.repair_note())
            lines.append("可复现：SQL 与校验结果都在 trace 里")
        lines.append(f"[{self.usage} · {self.latency_ms} ms]")
        return "\n".join(lines)


_JSON_FIX = {"fence": 0, "trailing": 0}


def json_recovery_stats() -> dict:
    """容错回收计数。为 0 说明模型一直是干净 JSON；不为 0 要进报表，不许悄悄兜着。"""
    return dict(_JSON_FIX)


def _extract_json(text: str) -> dict:
    """取**第一个完整 JSON 对象**，其后的杂质忽略。

    模型偶尔吐两个对象（正文一个、末尾又补一个 `{"error": ...}`）。
    旧实现取「第一个 `{` 到最后一个 `}`」的区间，两个对象被拼进同一个字符串，
    于是 JSON 解析失败、被记成「输出不是合法 JSON」——正文其实是对的，
    错的是我们切的区间两端（docs/pitfalls.md 第 7 条）。
    这里用 raw_decode 从第一个 `{` 起解析，解完即停：只取第一个对象，不猜语义。
    """
    t = text.strip()
    m = re.search(r"```(?:json)?\s*(.*?)```", t, re.S)
    if m:
        t = m.group(1).strip()
        _JSON_FIX["fence"] += 1
    i = t.find("{")
    j = t.find("[")
    if j >= 0 and (i < 0 or j < i):
        # 正文里出现 `[` 有两种可能：真数组（形状违约，必须报）
        # 或只是说明文字里带了方括号（无害，继续按 `{` 找）。用「能否解成 JSON 数组」区分。
        try:
            arr, _ = json.JSONDecoder().raw_decode(t, j)
        except ValueError:
            arr = None
        if isinstance(arr, list):
            raise ValueError(f"输出是 JSON 数组（{len(arr)} 个元素），约定是单个对象")
    if i < 0:
        raise ValueError(f"输出里没有 JSON 对象：{text[:120]!r}")
    obj, end = json.JSONDecoder().raw_decode(t, i)
    if t[end:].strip():
        _JSON_FIX["trailing"] += 1
    if not isinstance(obj, dict):
        raise ValueError(f"首个 JSON 不是对象：{type(obj).__name__}")
    return obj


def _load_searcher(schema: dict):
    units = build_units(schema)
    texts = corpus_text(units)
    try:
        return units, HybridSearcher(units, texts)
    except (Exception, SystemExit) as e:  # noqa: BLE001  缺 key / 缓存缺失 → 退回 BM25，不拖垮取数
        print(f"  (向量检索不可用，本次仅 BM25：{e})", file=sys.stderr)
        return units, HybridSearcher(units, texts, vectors=[])


def _usage_line(replies: list) -> str:
    """多轮调用的用量要合起来报。只报末轮会把修复成本藏掉。"""
    last = replies[-1]
    if len(replies) == 1:
        return last.usage_line
    tin = sum(r.prompt_tokens for r in replies)
    tout = sum(r.completion_tokens for r in replies)
    return (
        f"{last.model} · {len(replies)} 次调用 · 输入 {tin} / 输出 {tout} tokens"
        f"（末轮缓存命中 {last.cached_tokens}）· 末轮 {last.latency_ms} ms"
    )


def _emit(on_event: EventHook | None, kind: str, **data) -> None:
    """吐一个进度事件。**回调自己炸了不能拖垮查询**：它是观测，不是主链路。

    这也意味着「前端能看到几步」与「服务端跑到第几步」可能不一致——
    但反过来（让渲染异常把一次取数打断）更不能接受。`eval/test_service.py` 有一条断言守着。
    """
    if on_event is None:
        return
    try:
        on_event(kind, data)
    except Exception:  # noqa: BLE001
        pass


def ask(
    question: str,
    con=None,
    schema: dict | None = None,
    searcher=None,
    units=None,
    model: str = llm.PRIMARY_MODEL,
    verbose: bool = False,
    max_repairs: int | None = None,
    w_vec: float = 0.3,
    today: str | None = None,
    on_event: EventHook | None = None,
) -> Answer:
    """一条问题走完，带受控自修复。

    修复的入口只有两个：静态校验不过（`invalid`）与执行失败（`error`）。
    **拒答不是入口**——模型已经判定答不了，重试等于逼它硬凑，会诱发编造；
    这条是硬边界，`eval/test_repair.py` 用 stub 直接断言它。

    `today` 只给评测/回放用：默认读系统时钟（`timewin.system_today()`），
    传进来就能复现「数据到齐那天」和「数据没到那天」两种行为。

    `on_event` 只做进度上报，默认不传时行为与之前完全一致（评测不受影响）。
    """
    t0 = time.perf_counter()
    own = con is None
    con = con or duckdb.connect(str(DB), read_only=True)
    schema = schema or load_schema()
    if searcher is None or units is None:
        units, searcher = _load_searcher(schema)
    budget = repair.MAX_REPAIRS if max_repairs is None else max(0, int(max_repairs))

    as_of = timewin.data_as_of(con)
    start, end, days, note = timewin.resolve_window(question, as_of)
    window = {"as_of": as_of, "days": days, "start": start, "end": end, "note": note}
    _emit(on_event, "window", **window)

    # 闸 -1：数据还没到。排在最前面的理由有两个，都不是「快」：
    #   ① 结论是确定的（库里没有这一天的分区），调模型只可能得到一段绕远的解释；
    #   ② 这是**唯一**一种「模型无论怎么写都只能在错的日期上出数」的情况——
    #      写 dt='20261212' 等于把「今天」偷换成两天前，业务方看不出来。
    # 2026-12-14 业务方拍板：拒绝，别偷换。判据在 timewin.stale_today（代码看时钟，模型不看）。
    stale = timewin.stale_today(question, as_of, today)
    if stale:
        ans = Answer(
            question=question,
            decision="refuse",
            reason=stale,
            suggest=[
                f"换成「最近 7 天」看趋势（数据到 {as_of}）",
                f"或直接写日期，例如「{int(as_of[4:6])}月{int(as_of[6:8])}号」——显式日期不受快照日影响",
            ],
            window=window,
            trace={"gate": "stale_today"},
            latency_ms=int((time.perf_counter() - t0) * 1000),
            usage="未调用模型（数据未到）",
        )
        _emit(on_event, "gate", name="stale_today", blocked=[stale])
        _emit(on_event, "done", decision="refuse", latency_ms=ans.latency_ms, n_rows=0)
        if own:
            con.close()
        return ans

    ranked = searcher.search(question, 20, w_vec=w_vec)
    sel = select(question, ranked, units, schema)
    trace = {"candidates": [u.id for u in sel.units], "slots": [s.token for s in sel.slots]}
    _emit(on_event, "select", candidates=trace["candidates"], slots=trace["slots"])

    # 闸 0：粒度可达性。判不过就不花钱调模型——结论是确定的，没必要让模型再答一遍
    blocked = blocked_reasons(sel, schema)
    if blocked:
        ans = Answer(
            question=question,
            decision="refuse",
            reason=" ".join(blocked),
            suggest=blocked_advice(sel, schema),
            window=window,
            trace=trace,
            latency_ms=int((time.perf_counter() - t0) * 1000),
            usage="未调用模型（粒度校验拦截）",
        )
        _emit(on_event, "gate", name="granularity", blocked=blocked,
              suggest=ans.suggest)
        _emit(on_event, "done", decision="refuse", latency_ms=ans.latency_ms, n_rows=0)
        if own:
            con.close()
        return ans

    # 闸 0.5：口径不明就先反问。**排在闸 0 之后**是有意的：
    # 粒度不可达是「问清也答不了」，那种情况拒答更省事（r30 实测：问清「量=激活量」
    # 之后按游戏仍然扇出）。反问只留给「问清就能答」的话。
    cl = clarify.detect(question, sel, schema, window)
    if cl.need:
        trace["clarify"] = cl.slots()
        ans = Answer(
            question=question,
            decision="clarify",
            reason=cl.reason(),
            assumptions=cl.assume(),
            window=window,
            trace=trace,
            clarify=cl.slots(),
            latency_ms=int((time.perf_counter() - t0) * 1000),
            usage="未调用模型（口径不明，先反问）",
        )
        _emit(on_event, "clarify", slots=cl.slots(), reason=cl.reason(),
              assume=cl.assume())
        _emit(on_event, "done", decision="clarify", latency_ms=ans.latency_ms, n_rows=0)
        if own:
            con.close()
        return ans

    # 对比类问法要两段日期（本期 + 等长的上期）。由代码算，不让模型推——
    # 推出来的标签会整体错位一段，数还看着挺对。
    compare = timewin.compare_window(question, start, end, days)
    if compare:
        trace["compare"] = compare
        _emit(on_event, "compare", **compare)
    messages = [
        {"role": "system", "content": prompt.build_system(schema)},
        {"role": "user", "content": prompt.build_user(question, sel, as_of, start, end, days, note,
                                                      compare=compare)},
    ]
    ans = Answer(question=question, decision="error", window=window, trace=trace)
    replies: list = []
    prev_v: list[str] | None = None  # 上一轮违规集合，用于「一条没消掉就停」
    used = 0

    for rd in range(budget + 1):
        _emit(on_event, "generate", round=rd + 1, model=model)
        try:
            reply = llm.chat(messages, model=model)
        except llm.NeedsApproval:
            raise
        except Exception as e:  # noqa: BLE001
            ans.decision = "error"
            ans.reason = f"模型调用失败：{e}"
            break
        replies.append(reply)
        _emit(on_event, "reply", round=rd + 1, chars=len(reply.text),
              latency_ms=reply.latency_ms, usage=reply.usage_line)

        try:
            obj = _extract_json(reply.text)
        except Exception as e:  # noqa: BLE001
            ans.attempts.append({"round": rd + 1, "kind": "format", "sql": "",
                                 "violations": [str(e)[:200]]})
            if rd < budget:
                used = rd + 1
                messages += [
                    {"role": "assistant", "content": reply.text[:4000]},
                    {"role": "user", "content": repair.format_note(reply.text, rd + 1, budget)},
                ]
                continue
            ans.decision = "error"
            ans.reason = f"输出不是合法 JSON：{e}｜原文 {reply.text[:180]}"
            break

        ans.reason = str(obj.get("reason", "")).strip()
        ans.assumptions = [str(a) for a in (obj.get("assumptions") or [])]

        if obj.get("decision") != "sql" or not obj.get("sql"):
            # 拒绝是合法结局，且**修复轮里的拒绝是修复的结论**（改不动就说答不了），
            # 不是失败——所以照收，但要标出它是第几轮转的，否则「1.000 拒答正确」看不出过程。
            ans.decision = "refuse"
            if not ans.reason:
                ans.reason = "模型判定无法回答"
            # 对账式质疑：业务方 2026-12-15 拍板「给不了」——BI 侧数据不在本层。
            # 不许模型把理由写成「请提供 principle_id」：那是让业务方替系统补输入。
            ext = refuse.external_dispute_advice(question, schema)
            if ext is not None:
                ans.reason, ans.suggest = ext
            if rd > 0:
                ans.refused_after_repair = True
                ans.reason = f"[修复 {rd} 轮后转拒答] {ans.reason}"
            break

        sql = str(obj["sql"]).strip().rstrip(";")
        ans.sql = sql
        chk = check_sql(sql, schema, required_filters=_req_filters(sel, schema), question=question,
                        window=(start, end), compare=compare)
        # 通过后才把 SQL 推给前端：没过校验的 SQL 一旦露出去，
        # 演示时最容易被当成「系统给的答案」截屏（拦下 ≠ 可以展示）。
        if chk.ok:
            _emit(on_event, "validate", round=rd + 1, ok=True, sql=sql, violations=[])
        else:
            _emit(on_event, "validate", round=rd + 1, ok=False, sql=sql,
                  violations=[v.code for v in chk.violations])

        if not chk.ok:
            bad = chk.errors()
            ans.attempts.append({"round": rd + 1, "kind": "invalid", "sql": sql, "violations": bad})
            if rd < budget and repair.repairable(bad, prev_v):
                prev_v = bad
                used = rd + 1
                messages += [
                    {"role": "assistant", "content": reply.text},
                    {"role": "user", "content": repair.note(bad, rd + 1, budget)},
                ]
                continue
            # 修到无路可走：如果是「数仓给不了」，就直接把结论交给业务方（拒答 + 替代口径），
            # 不要停在 invalid——对业务方来说 invalid 等于「系统出错」，而真相是「这个问题不可答」。
            # 判据在 refuse.py：只有 R11/R12（结构不可达）与 R7/R10/R13（口径不可得）才转；
            # 模型写错的（R1–R6/R8/R9/R14）仍报 invalid，绝不伪装成「数据没有」。
            conv = refuse.from_violations(chk.violations, sel, schema)
            if conv is not None:
                ans.decision = "refuse"
                ans.reason, ans.suggest = conv
                ans.violations = bad
                ans.refused_after_repair = rd > 0
                trace["refused_from"] = [v.code for v in chk.violations]
                break
            ans.decision = "invalid"
            ans.violations = bad
            break

        import sqlglot

        try:
            ans.sql_duckdb = sqlglot.transpile(sql, read="hive", write="duckdb")[0]
        except Exception as e:  # noqa: BLE001
            ans.attempts.append({"round": rd + 1, "kind": "exec", "sql": sql,
                                 "violations": [f"方言转换失败：{str(e)[:200]}"]})
            if rd < budget:
                used = rd + 1
                messages += [
                    {"role": "assistant", "content": reply.text},
                    {"role": "user", "content": repair.exec_note(f"转 DuckDB 失败：{str(e)[:200]}", rd + 1, budget)},
                ]
                continue
            ans.decision = "error"
            ans.reason = f"方言转换失败：{e}"
            break

        _emit(on_event, "execute", round=rd + 1)
        try:
            cur = con.execute(ans.sql_duckdb)
            ans.columns = [d[0] for d in (cur.description or [])]
            ans.rows = [list(r) for r in cur.fetchmany(MAX_ROWS)]
            ans.n_rows = con.execute(f"select count(*) from ({ans.sql_duckdb}) _q").fetchone()[0]
            ans.decision = "sql"
            # 数的限制要在同一次回答里说清：事后再补一句「这其实是上限」，
            # 那个数多半已经被写进报表了。
            ans.caveats = caveat.approx_notes(sql, schema)
            if ans.caveats:
                trace["caveats"] = len(ans.caveats)
            break
        except Exception as e:  # noqa: BLE001
            err = str(e)[:300]
            ans.attempts.append({"round": rd + 1, "kind": "exec", "sql": sql, "violations": [err]})
            # 执行错误只给一次机会：一半是数据缺口，重试修不了，而每次都烧一次调用
            if rd == 0 and budget > 0:
                used = 1
                messages += [
                    {"role": "assistant", "content": reply.text},
                    {"role": "user", "content": repair.exec_note(err, 1, budget)},
                ]
                continue
            ans.decision = "error"
            ans.reason = f"执行失败：{err}"
            break

    ans.repairs = used
    ans.latency_ms = int((time.perf_counter() - t0) * 1000)
    ans.usage = _usage_line(replies) if replies else "未调用模型"
    ans.trace = {**trace, "repairs": used, "attempts": ans.attempts}
    _emit(on_event, "done", decision=ans.decision, latency_ms=ans.latency_ms,
          n_rows=ans.n_rows, repairs=used)
    if own:
        con.close()
    return ans


def main() -> None:
    import sys

    if len(sys.argv) < 2:
        raise SystemExit('用法：uv run python -m adquest.generation.pipeline "最近7天消耗是多少"')
    print(ask(sys.argv[1]).card())


if __name__ == "__main__":
    main()
