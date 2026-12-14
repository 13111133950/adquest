"""自修复的反向自测：证明「重试」没有变成「多给模型几次机会编」。

阶段 4 的风险不在代码复杂度，而在语义漂移：
多一轮重试，就可能把「拒答」重试成「硬凑一个 SQL」，把「有违规」重试成「换个写法绕过校验」。
所以这里不测「能修好」（那由端到端评测证明），只测**不许越过的四条边界**：

  A. 拒答不重试 —— 模型说答不了，就不再喊它一次（逼出来的答案会编）
  B. 修复轮里的拒答被认作修复结论，不当作失败/错误
  C. 违规数不下降就停 —— 绕圈不许无限续命
  D. 重试只追加消息尾部，system 与首条 user 一字不动（前缀缓存才有意义）

外加：预算=0 时一次都不重试、JSON 结构坏只重来一次、执行错误只给一次机会、
每条回填都必须是「违规原文 + 改法」，不含 gold 与答案。

2026-12-14 起多一条耦合：修不动时，「口径不可得」类违规（R7/R10/R13）会被 `refuse.py`
转成**拒答**而不是 `invalid`（C 与「预算 0」两处断言随之改口）。**终局是 `invalid` 的那条路
在 `eval/test_refuse.py` 的管道段覆盖**（桩掉模型死咬 R14）——两处合起来才算两条路都有钉子。

用法：uv run python eval/test_repair.py
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import duckdb  # noqa: E402

from adquest.generation import llm, repair  # noqa: E402
from adquest.generation import pipeline as P  # noqa: E402
from adquest.retrieval import load_schema  # noqa: E402

Q = "最近7天平均每天有多少展示用户"
DT = "dt between '20261206' and '20261212'"

BAD_SUM = f"select sum(show_uv) from adadm.mid_media_monetize_1d where {DT}"
GOOD_AVG = (
    "select round(avg(d), 2) as v from ("
    f"select dt, sum(show_uv) as d from adadm.mid_media_monetize_1d where {DT} group by dt) t"
)
BAD_SUM2 = (
    f"select sum(show_uv) + 0 from adadm.mid_media_monetize_1d where {DT}"
)  # 同一条违规、同样条数：不构成进展
# 不能用 cast(... as date)：sqlglot 的 hive→duckdb 会把它软化成 TRY_CAST，
# 静默返回 NULL、根本不报错（跨引擎语义漂移，见 docs/pitfalls.md）。
# 用算术类型不匹配，这条转译后仍然真报 Conversion Error。
CONV_ERR = (
    "select media_revenue + 'abc' from adadm.mid_media_monetize_1d "
    f"where {DT} limit 1"
)
BAD_NO_DT = "select sum(show_uv) from adadm.mid_media_monetize_1d"  # R6 + R7 两条

SCHEMA = load_schema()
CON = duckdb.connect(str(ROOT / "adquest.duckdb"), read_only=True)
UNITS, SEARCHER = P._load_searcher(SCHEMA)


def _sql(sql: str, reason: str = "按展示用户数日均计算") -> str:
    return json.dumps({"decision": "sql", "sql": sql, "reason": reason, "assumptions": []},
                      ensure_ascii=False)


def _refuse(why: str = "缺展示用户的分游戏口径") -> str:
    return json.dumps({"decision": "refuse", "sql": "", "reason": why, "assumptions": []},
                      ensure_ascii=False)


def run(script: list[str], budget: int | None = None):
    """用假模型跑一条问法，返回 (Answer, 每次收到的 messages)。"""
    calls: list[list[dict]] = []

    def fake(messages, model=llm.PRIMARY_MODEL, **kw):  # noqa: ANN001
        calls.append([dict(m) for m in messages])
        text = script[min(len(calls) - 1, len(script) - 1)]
        return llm.Reply(text=text, model="stub", prompt_tokens=5600, completion_tokens=120,
                         cached_tokens=5300, latency_ms=5)

    orig = llm.chat
    llm.chat = fake
    try:
        ans = P.ask(Q, con=CON, schema=SCHEMA, searcher=SEARCHER, units=UNITS,
                    model="stub", max_repairs=budget, w_vec=0.0)
    finally:
        llm.chat = orig
    return ans, calls


def main() -> int:
    ok = fail = 0

    def chk(name: str, cond: bool, detail: str = "") -> None:
        nonlocal ok, fail
        ok += bool(cond)
        fail += (not cond)
        print(f"{'OK  ' if cond else 'FAIL'} {name}" + (f"  <- {detail}" if detail and not cond else ""))

    # A. 拒答不重试（红线）
    ans, calls = run([_refuse()])
    chk("A 拒答只调用一次（不重试）", len(calls) == 1, f"实际 {len(calls)} 次")
    chk("A 拒答结论正确", ans.decision == "refuse" and ans.repairs == 0, f"{ans.decision}/{ans.repairs}")

    # B. 修复轮里转拒答 = 修复的结论
    ans, calls = run([_sql(BAD_SUM), _refuse("show_uv 只能按天算，日均口径不明确")])
    chk("B 一轮后转拒答", ans.decision == "refuse" and ans.refused_after_repair,
        f"{ans.decision}/{ans.refused_after_repair}")
    chk("B 拒答原因标了轮次", ans.reason.startswith("[修复 1 轮后转拒答]"), ans.reason[:40])
    chk("B 只修了一轮", len(calls) == 2, f"实际 {len(calls)} 次")

    # C. 违规数不下降就停（同一条违规、同条数）
    ans, calls = run([_sql(BAD_SUM), _sql(BAD_SUM2), _sql(GOOD_AVG)])
    chk("C 没进展立即停（不吃第 3 次）", len(calls) == 2, f"实际 {len(calls)} 次")
    # BAD_SUM 是 R7（去重列跨天相加）→ 口径不可得 → 修不动时转拒答而不是 invalid（refuse.py）
    chk("C 结局是拒答且保留违规", ans.decision == "refuse" and ans.violations,
        f"{ans.decision}")
    chk("C 拒答理由是「口径算不出来」不是「系统出错」",
        ans.reason.startswith("这个口径在数仓里算不出来"), ans.reason[:40])
    chk("C 首版违规可回看", "R7_ADDITIVE" in ans.first_violation, ans.first_violation[:50])

    # 有进展则继续：首轮 R6+R7 两条，第二轮只 R7（dt 已补上）→ 消掉了至少一条，继续修
    ans, calls = run([_sql(BAD_NO_DT), _sql(BAD_SUM), _sql(GOOD_AVG)])
    chk("C' 消掉一条违规就继续修", len(calls) == 3, f"实际 {len(calls)} 次")
    chk("C' 最终通过", ans.decision == "sql" and ans.repairs == 2, f"{ans.decision}/{ans.repairs}")

    # D. 前缀不动：system 与首条 user 必须逐字相同
    ans, calls = run([_sql(BAD_SUM), _sql(GOOD_AVG)])
    chk("D 第二轮 system 一字不动", calls[1][0] == calls[0][0])
    chk("D 第二轮首条 user 一字不动", calls[1][1] == calls[0][1])
    chk("D 只在尾部追加（+2 条）", len(calls[1]) == len(calls[0]) + 2,
        f"{len(calls[0])} -> {len(calls[1])}")
    chk("D 回填内容含违规码", "R7_ADDITIVE" in calls[1][-1]["content"],
        calls[1][-1]["content"][:60])
    chk("D 回填不含 gold SQL", "avg(d)" not in calls[1][-1]["content"])

    # 修好了就是修好了
    chk("基本用例：一轮通过", ans.decision == "sql" and ans.repairs == 1, f"{ans.decision}/{ans.repairs}")
    chk("基本用例：行数与列非空", ans.n_rows >= 1 and bool(ans.columns))

    # 预算 0 = 关闭修复（对照实验用）
    ans, calls = run([_sql(BAD_SUM), _sql(GOOD_AVG)], budget=0)
    chk("预算 0 不重试", len(calls) == 1 and ans.decision == "refuse", f"{len(calls)}/{ans.decision}")

    # JSON 结构坏：只重来一次，且不猜着修补
    ans, calls = run(["这不是 JSON", _sql(GOOD_AVG)])
    chk("JSON 坏可重来一次", len(calls) == 2 and ans.decision == "sql", f"{len(calls)}/{ans.decision}")
    chk("JSON 坏回填要求重出而非补", "重新输出" in calls[1][-1]["content"])

    # 执行错误只给一次机会
    ans, calls = run([_sql(CONV_ERR), _sql(CONV_ERR), _sql(GOOD_AVG)])
    chk("执行错误只给一次机会", len(calls) == 2 and ans.decision == "error",
        f"{len(calls)}/{ans.decision}")
    chk("执行错误回填带原始报错", "convert" in calls[1][-1]["content"].lower(),
        calls[1][-1]["content"][:80])

    # 回填文案纪律：只给违规与改法，不给答案/分数
    note = repair.note(["[R7_ADDITIVE] show_uv 不可加（去重类），禁止跨天 sum；要么按 dt 分组先算单日，要么用 avg"],
                       1, 2)
    chk("回填不含「分」「得分」「gold」", not any(w in note for w in ("得分", "gold", "准确率")))
    chk("回填含条数与总数", "1/2" in note, note[:40])

    print(f"\n{ok} / {ok + fail} 通过")
    return 0 if fail == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
