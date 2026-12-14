"""阶段 3 端到端评测：问法 → 链路 → 与 gold SQL 的结果集比对。

三个数字分开报，因为它们的失败原因完全不同：

  执行通过率  SQL 过了静态校验且真跑通 → 失败=方言/字段/权限，属工程问题
  结果准确率  数值多重集与 gold 一致 → 失败=口径/表选错/窗口算错，属语义问题
  拒答正确率  该拒的拒了（且不该拒的没乱拒）→ 失败=边界判断，属治理问题

只报一个「准确率」会把这三类混成一句「效果一般」，看不出该改哪一层。
比对口径：数值集逐值相对容差（金额 Decimal 与 double 一视同仁），不比列序与维度列展示形式。
采样口径：同题跑 `--repeat` 次（默认 3）取多数，同时报**稳定率**——`temperature=0` 也会翻转，
单次跑分只能当抽样，不能当结论（见 docs/pitfalls.md 第 3 条）。
"""

from __future__ import annotations

import decimal
import json
import sys
from pathlib import Path

import duckdb
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from adquest.generation import llm  # noqa: E402
from adquest.generation.pipeline import ask, json_recovery_stats  # noqa: E402
from adquest.retrieval import load_schema  # noqa: E402


# 比对口径（2026-12-14 重定，见 docs/pitfalls.md 第 2 条）
#   1. **数值集，不是字符串集**：跨列序、跨维度展示形式怎么排都不算错。
#   2. **Decimal 必须算数值**：金额列是 DECIMAL(38,2)，duckdb 返回 decimal.Decimal。
#      旧实现对 Decimal 直接跳过 —— 两侧都被清空后 `_match` 判「相等」，
#      6/8 条 SQL 题因此**从未被真正比较过**。这是尺子的问题，不是模型的问题。
#   3. **逐值容差，不是先各自 round 再全等**：gold 写 round(x,0)、答案写 round(x,2) 时
#      同一个数会变成 1092269 与 1092268.71，旧口径判错。
#      容差取相对值：同一个量级上「舍入位数不同」允许，量级或口径错则不允许。
REL_TOL = 1e-5  # 相对容差：1e6 量级允许 ±10，够覆盖 round(...,0) 的 0.5，又不放过口径错
ABS_TOL = 1e-9  # 只在 0 附近兜底，防止绝对容差把比率类指标放得太松


def _is_dim_col(name) -> bool:
    """维度键列：分区键与 `*_id`。它们**不参与评分**。

    「忽略维度列」这句写在旧 docstring 里，实现却只忽略了「非数值列」——
    于是 int 型维度键漏了进来。阶段 4 扩题实测：问「消耗最高的行业是哪个」，
    模型答 `(industry_id=1, 585756.38)`、gold 只有 `585756.38`，数值个数 1 vs 2 判错。
    正确答案被判错，比错答案被判对更难发现（成绩偏低，容易被当成模型不行）。
    """
    n = str(name).lower()
    return n == "dt" or n.endswith("_id")


def _value_idx(cols) -> list[int] | None:
    if cols is None:
        return None
    return [i for i, c in enumerate(cols) if not _is_dim_col(c)]


def _flat(rows, cols=None) -> list[float]:
    """把结果行压平成一维数值列表（跨列序、忽略维度键列与 NULL）。

    `cols` 给定时按列名剔除维度键（`dt` / `*_id`）；不给则退化为「所有数值都算」——
    老调用方（自测）保持原语义。
    """
    idx = _value_idx(cols)
    out: list[float] = []
    for r in rows:
        for i, v in enumerate(r):
            if idx is not None and i not in idx:
                continue
            if v is None or isinstance(v, bool):
                continue
            if isinstance(v, (int, float)):
                out.append(float(v))
            elif isinstance(v, decimal.Decimal):
                out.append(float(v))
    return out


def _decimals(x: float) -> int:
    """数值的小数位数（按 6 位截断后去尾零）。"""
    s = f"{abs(float(x)):.6f}".rstrip("0")
    return len(s.split(".")[1]) if "." in s else 0


def _close(av: float, gv: float, tol: float) -> bool:
    """答案与 gold 是否同值。

    除常规容差外，额外接受**「答案精度更低、但按答案位数舍入后一致」**：
    2026-12-14 扩题 r39 实测——gold 写 `round(...,4)`=1.3809，模型写 `round(...,2)`=1.38，
    口径完全一样，只差保留位数，却被判错。尺子不该因为「谁写得更细」判错。
    限制：只在答案有 ≥2 位小数时放宽（1 位小数如 1.4 已经粗到会改变业务判断，仍判错）；
    且放宽幅度不超过该位的半个单位（0.005 @2 位），不会把 1.38 与 1.39 判成同值。
    """
    if abs(av - gv) <= tol:
        return True
    k = _decimals(av)
    if k < 2 or k > 6:
        return False
    return round(gv, k) == round(av, k)


def _match(ans_rows, gold_rows, ans_cols=None, gold_cols=None) -> tuple[bool, str]:
    """逐值容差匹配。返回 (是否一致, 差异说明)。

    必须**双向一一匹配**（数量相等 + 每个 gold 值都能找到一个未用的答案值）：
    旧实现允许答案多出数值，会把「多带一列错聚合」的答案放过。
    维度键列（`dt` / `*_id`）两侧都剔除——「哪个/排名」题答 id 或不答 id 都不该判错。
    """
    g, a = _flat(gold_rows, gold_cols), _flat(ans_rows, ans_cols)
    if not g:
        # 不静默放过：gold 没有度量列时这条题根本没被验，判过等于把缺口藏进分数里
        return False, "gold 无数值，该条无法评分（gold SQL 必须带度量列）"
    if not a:
        return False, f"答案无数值（gold {len(g)} 个）"
    if len(a) != len(g):
        return False, f"数值个数不符：gold {len(g)} / 答案 {len(a)}"

    pool = list(a)
    for gv in sorted(g, key=abs):
        tol = max(ABS_TOL, REL_TOL * abs(gv))
        hit = next((i for i, av in enumerate(pool) if _close(av, gv, tol)), None)
        if hit is None:
            near = min(pool, key=lambda av: abs(av - gv))
            return False, f"数值不符：gold {gv:g} vs 答案最接近 {near:g}（差 {abs(near - gv):g} > 容差 {tol:g}）"
        pool.pop(hit)
    return True, ""


def _run_entry(con, schema, e: dict, model: str, repairs: int = 2) -> dict:
    """跑一条题一次。返回该次的结果快照。

    `repairs=0` 是**对照档**：同样题库、同样尺子，只是不许回填重试。
    阶段 4 的收益只能用这一档做基线，不能拿「阶段 3 的历史数字」比——
    那批数字一半没被真比过（见 _match 的注释）。
    """
    gold_rows, gold_cols = [], []
    if e.get("gold"):
        cur = con.execute(e["gold"])
        gold_cols = [d[0] for d in (cur.description or [])]
        gold_rows = [list(r) for r in cur.fetchall()]

    ans = ask(str(e["q"]), con=con, schema=schema, model=model, max_repairs=repairs)

    note = ""
    if e["type"] == "refuse":
        ok = ans.decision == "refuse"
        acc = None
        if not ok:
            note = f"应拒答，实际 {ans.decision}"
    else:
        exec_ok = ans.decision == "sql"
        acc, note = _match(ans.rows, gold_rows, ans.columns, gold_cols) if exec_ok else (False, "")
        ok = exec_ok and bool(acc)
        if not exec_ok:
            note = f"应出 SQL，实际 {ans.decision}：{ans.reason[:120]}"

    return {
        "id": e["id"],
        "q": e["q"],
        "type": e["type"],
        "decision": ans.decision,
        "ok": ok,
        "accuracy": acc,
        "note": note,
        "sql": ans.sql,
        "reason": ans.reason[:220],
        "violations": ans.violations,
        "n_rows": ans.n_rows,
        "latency_ms": ans.latency_ms,
        "usage": ans.usage,
        "repairs": ans.repairs,
        "refused_after_repair": ans.refused_after_repair,
        "attempts": [{"round": a["round"], "kind": a["kind"],
                      "violations": a["violations"][:3]} for a in ans.attempts],
        "caveats": ans.caveats,
        "gold_rows": gold_rows[:5],
        "ans_rows": ans.rows[:5],
    }


def _majority(runs: list[dict]) -> bool:
    """多数通过。3 次里 2 次对即判过——单次结果不作数（temperature=0 仍会翻转）。"""
    return sum(1 for r in runs if r["ok"]) * 2 > len(runs)


def evaluate(path: Path, model: str, repeat: int = 3, repairs: int = 2) -> dict:
    spec = yaml.safe_load(path.read_text(encoding="utf-8"))
    schema = load_schema()
    con = duckdb.connect(str(ROOT / "adquest.duckdb"), read_only=True)
    rows = []
    for e in spec["entries"]:
        runs = [_run_entry(con, schema, e, model, repairs) for _ in range(repeat)]
        ok = _majority(runs)
        stable = len({r["ok"] for r in runs}) == 1
        first = dict(runs[0])
        # 多数派的代表作：优先取与最终判定一致的那一次，报表里才不会自相矛盾
        cited = next((r for r in runs if r["ok"] == ok), first)
        first.update(
            {
                "ok": ok,
                "decision": cited["decision"],
                "accuracy": cited["accuracy"],
                "note": cited["note"],
                "sql": cited["sql"],
                "runs": [{"decision": r["decision"], "accuracy": r["accuracy"], "ok": r["ok"]} for r in runs],
                "votes": f"{sum(1 for r in runs if r['ok'])}/{repeat}",
                "repairs": cited["repairs"],
                "refused_after_repair": any(r["refused_after_repair"] for r in runs),
                "stable": stable,
                "latency_ms": sorted(r["latency_ms"] for r in runs)[len(runs) // 2],
            }
        )
        rows.append(first)
    con.close()

    sql_rows = [r for r in rows if r["type"] == "sql"]
    ref_rows = [r for r in rows if r["type"] == "refuse"]
    stats = {
        "n": len(rows),
        "n_sql": len(sql_rows),
        "n_refuse": len(ref_rows),
        "repeat": repeat,
        "repairs_budget": repairs,
        "repaired": sum(1 for r in rows if r["repairs"] > 0),
        "repaired_ok": sum(1 for r in rows if r["repairs"] > 0 and r["ok"]),
        "repair_turns": sum(r["repairs"] for r in rows),
        "exec_pass_rate": round(sum(1 for r in sql_rows if r["decision"] == "sql") / max(1, len(sql_rows)), 3),
        "result_accuracy": round(sum(1 for r in sql_rows if r["accuracy"]) / max(1, len(sql_rows)), 3),
        "end_to_end": round(sum(1 for r in rows if r["ok"]) / max(1, len(rows)), 3),
        "refuse_correct": round(sum(1 for r in ref_rows if r["ok"]) / max(1, len(ref_rows)), 3),
        "stability": round(sum(1 for r in rows if r["stable"]) / max(1, len(rows)), 3),
        "approx_notes": sum(1 for r in rows if r.get("caveats")),
        "p50_latency_ms": sorted(r["latency_ms"] for r in rows)[len(rows) // 2],
        "max_latency_ms": max(r["latency_ms"] for r in rows),
    }
    return {"stats": stats, "rows": rows, "model": model}


def main() -> None:
    import argparse

    ap = argparse.ArgumentParser()
    ap.add_argument("--spec", default=str(ROOT / "eval" / "gold_sql.yaml"))
    ap.add_argument("--model", default=llm.PRIMARY_MODEL)
    ap.add_argument("--repeat", type=int, default=3, help="同题跑几次取多数（默认 3；1=单次抽样）")
    ap.add_argument("--json", default=str(ROOT / "build" / "eval_stage3.json"))
    ap.add_argument("--repairs", type=int, default=2, help="自修复轮数上限（0=关闭，做对照基线）")
    ap.add_argument("--show", type=int, default=0, help="逐条打印前 N 条的明细")
    args = ap.parse_args()

    rep = evaluate(Path(args.spec), args.model, repeat=args.repeat, repairs=args.repairs)
    s = rep["stats"]
    print(f"=== 阶段 3 端到端 · {rep['model']} · {s['n']} 条 × {s['repeat']} 次取多数 · "
          f"自修复 ≤{s['repairs_budget']} 轮 ===")
    print(f"执行通过率 {s['exec_pass_rate']:.3f}（{s['n_sql']} 条 SQL 题）")
    print(f"结果准确率 {s['result_accuracy']:.3f}")
    print(f"拒答正确率 {s['refuse_correct']:.3f}（{s['n_refuse']} 条该拒的）")
    print(f"端到端     {s['end_to_end']:.3f}   延迟 p50 {s['p50_latency_ms']} ms / max {s['max_latency_ms']} ms")
    print(f"稳定率     {s['stability']:.3f}（{s['n']} 条里 {round(s['stability'] * s['n'])} 条多次结果一致）")
    if s["repairs_budget"]:
        print(f"自修复     {s['repaired']} 条被拦过，其中 {s['repaired_ok']} 条靠回填修好"
              f"（合计 {s['repair_turns']} 轮）")
    print()
    print(f"{'id':<5}{'决策':<9}{'准':<4}{'票':>5}{'行':>5}  {'问题'}")
    print("-" * 78)
    for r in rep["rows"]:
        acc = "-" if r["accuracy"] is None else ("✓" if r["accuracy"] else "✗")
        mark = " " if r["ok"] else "!"
        flag = "" if r["stable"] else " ⇄"
        fix = f" R{r['repairs']}" if r.get("repairs") else ""
        print(f"{mark}{r['id']:<4}{r['decision']:<9}{acc:<4}{r['votes']:>5}{r['n_rows']:>5}{fix:<4} {r['q'][:30]}{flag}")

    bad = [r for r in rep["rows"] if not r["ok"]]
    if bad:
        print("\n--- 未通过明细 ---")
        for r in bad:
            print(f"[{r['id']}] {r['q']}  票 {r['votes']}")
            print(f"  决策={r['decision']} 原因={r['reason'][:160]}")
            if r["note"]:
                print(f"  比对={r['note'][:180]}")
            if r["violations"]:
                print("  违规：" + "；".join(r["violations"])[:200])
            if r["type"] == "sql":
                print(f"  gold={r['gold_rows']}")
                print(f"  ans ={r['ans_rows']}")
            print(f"  sql={r['sql'][:200]}")

    flaky = [r for r in rep["rows"] if not r["stable"]]
    if flaky:
        print("\n--- 多次结果不一致（翻转题，分数不可当能力） ---")
        for r in flaky:
            print(f"[{r['id']}] {r['q'][:40]}  " + " ".join(
                f"{x['decision']}/{'-' if x['accuracy'] is None else ('✓' if x['accuracy'] else '✗')}" for x in r["runs"]
            ))

    fix = json_recovery_stats()
    if any(fix.values()):
        print(f"\nJSON 容错回收：围栏 {fix['fence']} 次 / 尾部杂质 {fix['trailing']} 次（属已知形态，已入台账）")

    Path(args.json).write_text(json.dumps(rep, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    print(f"\n明细已写 {args.json}")


if __name__ == "__main__":
    main()
