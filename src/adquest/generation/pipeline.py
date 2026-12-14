"""一条查询走完：检索 → 候选 → Prompt → 生成 → 静态校验 → 转方言 → 执行。

返回结构化 `Answer` 而不是一句自然语言，因为下游有三个消费者：
  · CLI / Demo：要人看得懂的卡片（数字 + 用了哪版口径 + 能不能答）
  · 评测：要可比对的结果集与失败原因（阶段 6）
  · 简历/面试：要一条条可复现的 trace（为什么拒答、拦在哪一闸）

四种结局必须区分，混成「失败」就没法归因：
  sql      生成且通过校验、执行成功
  refuse   确定性拒答（粒度不可达 / 受限字段 / 模型自己判定不答）
  invalid  生成了但没过静态校验（阶段 4 的自修复入口）
  error    调用或执行异常（网络、超时、SQL 运行时错误）
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from pathlib import Path

import duckdb

from ..retrieval import build_units, corpus_text, load_schema
from ..retrieval.hybrid import HybridSearcher
from . import llm, prompt, repair, timewin
from .select import blocked_advice, blocked_reasons, select
from .select import required_filters as _req_filters
from .validate import check_sql

ROOT = Path(__file__).resolve().parents[3]
DB = ROOT / "adquest.duckdb"
MAX_ROWS = 100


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
    return units, HybridSearcher(units, corpus_text(units))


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
) -> Answer:
    """一条问题走完，带受控自修复。

    修复的入口只有两个：静态校验不过（`invalid`）与执行失败（`error`）。
    **拒答不是入口**——模型已经判定答不了，重试等于逼它硬凑，会诱发编造；
    这条是硬边界，`eval/test_repair.py` 用 stub 直接断言它。
    """
    t0 = time.perf_counter()
    own = con is None
    con = con or duckdb.connect(str(DB), read_only=True)
    schema = schema or load_schema()
    if searcher is None or units is None:
        units, searcher = _load_searcher(schema)
    budget = repair.MAX_REPAIRS if max_repairs is None else max(0, int(max_repairs))

    as_of = timewin.data_as_of(con)
    days, note = timewin.parse_window_days(question)
    start, end = timewin.window(as_of, days)
    window = {"as_of": as_of, "days": days, "start": start, "end": end, "note": note}

    ranked = searcher.search(question, 20, w_vec=w_vec)
    sel = select(question, ranked, units, schema)
    trace = {"candidates": [u.id for u in sel.units], "slots": [s.token for s in sel.slots]}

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
        if own:
            con.close()
        return ans

    messages = [
        {"role": "system", "content": prompt.build_system(schema)},
        {"role": "user", "content": prompt.build_user(question, sel, as_of, start, end, days, note)},
    ]
    ans = Answer(question=question, decision="error", window=window, trace=trace)
    replies: list = []
    prev_v: list[str] | None = None  # 上一轮违规集合，用于「一条没消掉就停」
    used = 0

    for rd in range(budget + 1):
        try:
            reply = llm.chat(messages, model=model)
        except llm.NeedsApproval:
            raise
        except Exception as e:  # noqa: BLE001
            ans.decision = "error"
            ans.reason = f"模型调用失败：{e}"
            break
        replies.append(reply)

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
            if rd > 0:
                ans.refused_after_repair = True
                ans.reason = f"[修复 {rd} 轮后转拒答] {ans.reason}"
            break

        sql = str(obj["sql"]).strip().rstrip(";")
        ans.sql = sql
        chk = check_sql(sql, schema, required_filters=_req_filters(sel, schema))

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

        try:
            cur = con.execute(ans.sql_duckdb)
            ans.columns = [d[0] for d in (cur.description or [])]
            ans.rows = [list(r) for r in cur.fetchmany(MAX_ROWS)]
            ans.n_rows = con.execute(f"select count(*) from ({ans.sql_duckdb}) _q").fetchone()[0]
            ans.decision = "sql"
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
