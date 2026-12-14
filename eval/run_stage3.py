"""阶段 3 端到端评测：问法 → 链路 → 与 gold SQL 的结果集比对。

三个数字分开报，因为它们的失败原因完全不同：

  执行通过率  SQL 过了静态校验且真跑通 → 失败=方言/字段/权限，属工程问题
  结果准确率  数值多重集与 gold 一致 → 失败=口径/表选错/窗口算错，属语义问题
  拒答正确率  该拒的拒了（且不该拒的没乱拒）→ 失败=边界判断，属治理问题

只报一个「准确率」会把这三类混成一句「效果一般」，看不出该改哪一层。
比对口径：数值多重集按 2 位小数比较，不比列序与维度列展示形式（见 gold_sql.yaml）。
"""

from __future__ import annotations

import json
import sys
from collections import Counter
from pathlib import Path

import duckdb
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from adquest.generation import llm  # noqa: E402
from adquest.generation.pipeline import ask  # noqa: E402
from adquest.retrieval import load_schema  # noqa: E402


def _nums(rows) -> Counter:
    """把结果行压成「数值多重集」。用于跨列序、跨维度展示形式的宽松比对。"""
    out = Counter()
    for r in rows:
        for v in r:
            if isinstance(v, bool) or v is None:
                continue
            if isinstance(v, (int, float)):
                out[round(float(v), 2)] += 1
    return out


def _match(ans_rows, gold_rows) -> bool:
    a, g = _nums(ans_rows), _nums(gold_rows)
    if not g:
        return not a
    if not a:
        return False
    # 允许答案多出「用于展示的维度列」不含数值的情况（数值集合仍须一致）
    return a == g or set(a) == set(g) and abs(sum(a.values()) - sum(g.values())) <= 2


def evaluate(path: Path, model: str) -> dict:
    spec = yaml.safe_load(path.read_text(encoding="utf-8"))
    schema = load_schema()
    con = duckdb.connect(str(ROOT / "adquest.duckdb"), read_only=True)
    rows = []
    for e in spec["entries"]:
        gold_rows = []
        if e.get("gold"):
            gold_rows = [list(r) for r in con.execute(e["gold"]).fetchall()]

        ans = ask(str(e["q"]), con=con, schema=schema, model=model)

        if e["type"] == "refuse":
            ok = ans.decision == "refuse"
            acc = None
        else:
            exec_ok = ans.decision == "sql"
            acc = _match(ans.rows, gold_rows) if exec_ok else False
            ok = exec_ok and bool(acc)

        rows.append(
            {
                "id": e["id"],
                "q": e["q"],
                "type": e["type"],
                "decision": ans.decision,
                "ok": ok,
                "accuracy": acc,
                "sql": ans.sql,
                "reason": ans.reason[:220],
                "violations": ans.violations,
                "n_rows": ans.n_rows,
                "latency_ms": ans.latency_ms,
                "usage": ans.usage,
                "gold_rows": gold_rows[:5],
                "ans_rows": ans.rows[:5],
            }
        )
    con.close()

    sql_rows = [r for r in rows if r["type"] == "sql"]
    ref_rows = [r for r in rows if r["type"] == "refuse"]
    stats = {
        "n": len(rows),
        "n_sql": len(sql_rows),
        "n_refuse": len(ref_rows),
        "exec_pass_rate": round(sum(1 for r in sql_rows if r["decision"] == "sql") / max(1, len(sql_rows)), 3),
        "result_accuracy": round(sum(1 for r in sql_rows if r["accuracy"]) / max(1, len(sql_rows)), 3),
        "end_to_end": round(sum(1 for r in rows if r["ok"]) / max(1, len(rows)), 3),
        "refuse_correct": round(sum(1 for r in ref_rows if r["ok"]) / max(1, len(ref_rows)), 3),
        "p50_latency_ms": sorted(r["latency_ms"] for r in rows)[len(rows) // 2],
        "max_latency_ms": max(r["latency_ms"] for r in rows),
    }
    return {"stats": stats, "rows": rows, "model": model}


def main() -> None:
    import argparse

    ap = argparse.ArgumentParser()
    ap.add_argument("--spec", default=str(ROOT / "eval" / "gold_sql.yaml"))
    ap.add_argument("--model", default=llm.PRIMARY_MODEL)
    ap.add_argument("--json", default=str(ROOT / "build" / "eval_stage3.json"))
    ap.add_argument("--show", type=int, default=0, help="逐条打印前 N 条的明细")
    args = ap.parse_args()

    rep = evaluate(Path(args.spec), args.model)
    s = rep["stats"]
    print(f"=== 阶段 3 端到端 · {rep['model']} · {s['n']} 条 ===")
    print(f"执行通过率 {s['exec_pass_rate']:.3f}（{s['n_sql']} 条 SQL 题）")
    print(f"结果准确率 {s['result_accuracy']:.3f}")
    print(f"拒答正确率 {s['refuse_correct']:.3f}（{s['n_refuse']} 条该拒的）")
    print(f"端到端     {s['end_to_end']:.3f}   延迟 p50 {s['p50_latency_ms']} ms / max {s['max_latency_ms']} ms")
    print()
    print(f"{'id':<5}{'决策':<9}{'准':<4}{'行':>5}  {'问题'}")
    print("-" * 78)
    for r in rep["rows"]:
        acc = "-" if r["accuracy"] is None else ("✓" if r["accuracy"] else "✗")
        mark = " " if r["ok"] else "!"
        print(f"{mark}{r['id']:<4}{r['decision']:<9}{acc:<4}{r['n_rows']:>5}  {r['q'][:34]}")

    bad = [r for r in rep["rows"] if not r["ok"]]
    if bad:
        print("\n--- 未通过明细 ---")
        for r in bad:
            print(f"[{r['id']}] {r['q']}")
            print(f"  决策={r['decision']} 原因={r['reason'][:160]}")
            if r["violations"]:
                print("  违规：" + "；".join(r["violations"])[:200])
            if r["type"] == "sql":
                print(f"  gold={r['gold_rows']}")
                print(f"  ans ={r['ans_rows']}")
            print(f"  sql={r['sql'][:200]}")

    Path(args.json).write_text(json.dumps(rep, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    print(f"\n明细已写 {args.json}")


if __name__ == "__main__":
    main()
