"""真实问法入口：把业务方原话跑成「可判断的数字」，而不是「看起来没错的答案」。

和 `eval/run_stage3.py` 的分工必须说清，否则两组分数会被混着引用：

    gold_sql.yaml  + run_stage3.py   按语义层口径反写的题，有 gold → 报**准确率**（自洽性）
    real_queries.yaml + 本脚本       业务方原话，多数一开始没有 gold → 只报**链路 + 稳定性**（可用性）

没有 gold 时能硬报的三件事（都不依赖「谁对」这个判断）：
  1. 出 SQL 率 / 拒答率 / 坏掉率      —— 链路通不通，误拒和硬答各几条
  2. 同题 N 次的**结果指纹一致率**    —— 答案稳不稳（temperature=0 也会翻转，见 pitfalls #3）
  3. 延迟 p50 / max                   —— 业务方愿不愿意等

不能报的：准确率。
把模型自己出的 SQL 存成 gold 再算准确率，等于自己判自己；这种数一定虚高，而且是**永久的**——
一旦写进 yaml，后面谁也分不清那条 gold 是人定的还是模型定的。所以 `--draft` 只写
`build/real_draft.yaml`（带 caveat 字段），人工确认过才允许挪进 real_queries.yaml。

顺带能白捡一类信息：**维度漂移**。问法里没要求分组、SQL 里却多出 `group by policy_id` 这种
（指标中文名里带维度词，如「政策结算金额」），出数看着对、行数却变了。真实问法上这类错误
比拒答更难发现，所以单独打 ⚠，不混进通过率。

用法：
    uv run python eval/real_intake.py                          # 跑 real_queries.yaml
    uv run python eval/real_intake.py --from-text eval/real_questions.txt
    uv run python eval/real_intake.py --repeat 1 --draft       # 单次抽样 + 出候选 gold 草稿
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import duckdb
import sqlglot
import yaml
from sqlglot import exp

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "eval"))

from adquest.generation import llm  # noqa: E402
from adquest.generation.pipeline import ask  # noqa: E402
from adquest.generation.select import detect_slots  # noqa: E402
from adquest.retrieval import load_schema  # noqa: E402
from run_stage3 import _flat, _match  # noqa: E402  同一把尺子，避免两处比对口径漂移


def _fingerprint(rows, cols) -> tuple:
    """结果指纹：只取度量列、排序后取 6 位小数。用来判「两次答的是不是同一个数」。

    不取列序：`select a,b` 与 `select b,a` 是同一个答案（同 run_stage3 的口径）。
    排序：集合语义，榜单顺序变了但集合没变，算「同一批数」（是否算对要看 gold，这里只看稳不稳）。
    """
    return tuple(sorted(round(v, 6) for v in _flat(rows, cols)))


def _group_cols(sql: str) -> set[str]:
    """SQL 里的 group by 列名（去表前缀、去 dt）。解析失败就返回空集，不抛。"""
    try:
        tree = sqlglot.parse_one(sql, dialect="hive")
    except Exception:
        return set()
    out: set[str] = set()
    for g in tree.find_all(exp.Group):
        for c in g.find_all(exp.Column):
            if c.name and c.name != "dt":
                out.add(c.name)
    return out


def _mentioned_dims(question: str, schema: dict) -> set[str]:
    """问法里**明说了**的维度列名（含事实表里的非 id 维度列，如 `channel`）。

    为什么单靠槽位不够：`detect_slots` 只认维表的 `*_id`，而 `channel` / `game_type` /
    `revisit_src` 这些维度是**事实表里的普通列**，槽位永远看不见。
    实测：「几个主要渠道的量分别是多少」明明要求按渠道，却被判成「维度漂移」——
    这类假警报多了，真警报就没人看了。
    只在**抹掉度量名之后**的问法里找，保证「政策结算金额」里的「政策」不算（它属于指标名）。
    """
    from adquest.generation.select import _strip_declared_names

    q = _strip_declared_names(question, schema)
    out: set[str] = set()
    for t in schema["tables"]:
        for c in t["columns"]:
            if c.get("additive") is not None:  # 有 additive 标记 = 度量，不是维度
                continue
            cn = str(c.get("cn") or "")
            if (len(cn) >= 2 and cn in q) or (c["n"] in q):
                out.add(c["n"])
    return out


def _dim_drift(question: str, sql: str, schema: dict) -> tuple[set[str], set[str]]:
    """返回 (多出来的分组列, 槽位有但没落在 group by 的列)。

    前者是「替用户分组」——问法没这个维度，代码自己加了；后者多半是当过滤条件用了，只提示。
    「问法要求过」的判定取两个来源的并集：槽位（维表 `*_id`）+ 问法里明说的维度列（`channel` 这类）。
    """
    if not sql:
        return set(), set()
    slots = detect_slots(question, schema)
    want = {s.unit.name for s in slots if s.unit.kind == "field"}
    legit = want | _mentioned_dims(question, schema)
    got = _group_cols(sql)
    return {c for c in got if c not in legit}, {c for c in want if c not in got}


def _entry_runs(con, schema, e: dict, model: str, repeat: int, repairs: int) -> list[dict]:
    out = []
    for _ in range(repeat):
        ans = ask(str(e["q"]), con=con, schema=schema, model=model, max_repairs=repairs)
        out.append(
            {
                "decision": ans.decision,
                "fp": _fingerprint(ans.rows, ans.columns) if ans.decision == "sql" else None,
                "sql": ans.sql,
                "reason": ans.reason[:220],
                "suggest": ans.suggest,
                "assumptions": ans.assumptions,
                "violations": ans.violations,
                "rows": ans.rows,          # 全量保留：有 gold 时要整集比，不能只比前 5 行
                "columns": ans.columns,
                "n_rows": ans.n_rows,
                "latency_ms": ans.latency_ms,
                "usage": ans.usage,
                "repairs": ans.repairs,
                "refused_after_repair": ans.refused_after_repair,
            }
        )
    return out


def _majority_sig(runs: list[dict]) -> tuple:
    """多数派签名 = (decision, 结果指纹)。平票时取最先出现的——不制造额外规则。"""
    counts: dict[tuple, int] = {}
    for r in runs:
        sig = (r["decision"], r["fp"])
        counts[sig] = counts.get(sig, 0) + 1
    best = max(counts.values())
    for r in runs:
        sig = (r["decision"], r["fp"])
        if counts[sig] == best:
            return sig
    return (runs[0]["decision"], runs[0]["fp"])


def _verdict(e: dict, cited: dict, stable: bool, has_gold: bool) -> tuple[str, str]:
    """链路级判定。**不含「数值对不对」**——那要有 gold 才有资格说。"""
    exp_kind = e.get("expect", "unknown")
    dec = cited["decision"]
    if has_gold:
        return "gold", ""
    if exp_kind == "sql":
        if dec == "sql":
            # 空结果单列一类：decision 是 sql 但一行都没回来，判 pass 等于替系统撒谎。
            # 来由（2026-12-14 实测 r14）：mid_ltv_1d.game_id 全 NULL，按游戏看 7 日 LTV 稳定返回 0 行，
            # 旧判定给 pass —— 分数里多了一条「通过」，而业务方拿到的是空白。
            # 「通过」必须同时满足：出 SQL、跑得通、**有数**。
            if cited.get("n_rows") == 0:
                return "empty", "出 SQL 且执行成功，但返回 0 行——空结果不能算通过"
            return ("pass" if stable else "pass-flaky"), ""
        if dec == "refuse":
            return "wrong-refuse", f"应能答却拒答：{cited['reason'][:120]}"
        return "broken", f"{dec}：{cited['reason'][:120]}"
    if exp_kind == "refuse":
        if dec == "refuse":
            return "pass", ""
        if dec == "sql":
            return "unsafe-answer", "该拒却出数——比拒答危险，业务方会当真"
        return "broken", f"{dec}：{cited['reason'][:120]}"
    # unknown / unclear：真实问法一开始就是这样，别假装判得了对错
    if dec in ("invalid", "error"):
        return "broken", f"{dec}：{cited['reason'][:120]}"
    return "recorded", ""


def evaluate(entries: list[dict], model: str, repeat: int = 3, repairs: int = 2) -> dict:
    schema = load_schema()
    con = duckdb.connect(str(ROOT / "adquest.duckdb"), read_only=True)
    rows = []
    for e in entries:
        gold_rows, gold_cols = [], []
        if e.get("gold"):
            cur = con.execute(e["gold"])
            gold_cols = [d[0] for d in (cur.description or [])]
            gold_rows = [list(r) for r in cur.fetchall()]
        runs = _entry_runs(con, schema, e, model, repeat, repairs)
        sig = _majority_sig(runs)
        cited = next(r for r in runs if (r["decision"], r["fp"]) == sig)
        stable = len({(r["decision"], r["fp"]) for r in runs}) == 1
        has_gold = bool(e.get("gold"))
        acc, note = (None, "")
        if has_gold and cited["decision"] == "sql":
            acc, note = _match(cited["rows"], gold_rows, cited["columns"], gold_cols)
        verdict, why = _verdict(e, cited, stable, has_gold)
        extra, missing = _dim_drift(str(e["q"]), cited["sql"], schema)
        rows.append(
            {
                "id": e["id"],
                "q": e["q"],
                "src": e.get("src", ""),
                "expect": e.get("expect", "unknown"),
                "dup_of": e.get("dup_of"),
                "verdict": verdict,
                "why": why,
                "decision": cited["decision"],
                "stable": stable,
                "votes": f"{sum(1 for r in runs if (r['decision'], r['fp']) == sig)}/{repeat}",
                "accuracy": acc,
                "note": note,
                "sql": cited["sql"],
                "n_rows": cited["n_rows"],
                "rows_head": cited["rows"][:5],
                "columns": cited["columns"],
                "reason": cited["reason"],
                "suggest": cited["suggest"],
                "assumptions": cited["assumptions"],
                "violations": cited["violations"],
                "extra_dims": sorted(extra),
                "missing_dims": sorted(missing),
                "latency_ms": sorted(r["latency_ms"] for r in runs)[len(runs) // 2],
                "repairs": cited["repairs"],
                "refused_after_repair": any(r["refused_after_repair"] for r in runs),
                "runs": [{"decision": r["decision"], "fp": len(r["fp"]) if r["fp"] else 0,
                          "latency_ms": r["latency_ms"]} for r in runs],
            }
        )
    con.close()

    n = len(rows)
    gold_rows_ = [r for r in rows if r["accuracy"] is not None]
    stats = {
        "n": n,
        "n_new": sum(1 for r in rows if not r["dup_of"]),
        "repeat": repeat,
        "repairs_budget": repairs,
        "decided_sql": sum(1 for r in rows if r["decision"] == "sql"),
        "decided_refuse": sum(1 for r in rows if r["decision"] == "refuse"),
        "decided_broken": sum(1 for r in rows if r["decision"] in ("invalid", "error")),
        "sql_rate": round(sum(1 for r in rows if r["decision"] == "sql") / max(1, n), 3),
        "refuse_rate": round(sum(1 for r in rows if r["decision"] == "refuse") / max(1, n), 3),
        "broken_rate": round(sum(1 for r in rows if r["decision"] in ("invalid", "error")) / max(1, n), 3),
        "stable_rate": round(sum(1 for r in rows if r["stable"]) / max(1, n), 3),
        "wrong_refuse": sum(1 for r in rows if r["verdict"] == "wrong-refuse"),
        "unsafe_answer": sum(1 for r in rows if r["verdict"] == "unsafe-answer"),
        "broken": sum(1 for r in rows if r["verdict"] == "broken"),
        "empty_result": sum(1 for r in rows if r["verdict"] == "empty"),
        "dim_drift": sum(1 for r in rows if r["extra_dims"]),
        "gold_n": len(gold_rows_),
        "accuracy": round(sum(1 for r in gold_rows_ if r["accuracy"]) / len(gold_rows_), 3) if gold_rows_ else None,
        "p50_latency_ms": sorted(r["latency_ms"] for r in rows)[n // 2] if n else 0,
        "max_latency_ms": max((r["latency_ms"] for r in rows), default=0),
    }
    return {"stats": stats, "rows": rows, "model": model}


def _load_entries(args) -> list[dict]:
    if args.from_text:
        lines = Path(args.from_text).read_text(encoding="utf-8").splitlines()
        out = []
        for i, ln in enumerate(lines, 1):
            q = ln.strip()
            if not q or q.startswith("#"):
                continue
            out.append({"id": f"p{i:02d}", "q": q, "src": f"pasted:{args.from_text}", "expect": "unknown"})
        return out
    spec = yaml.safe_load(Path(args.spec).read_text(encoding="utf-8"))
    return list(spec.get("entries") or [])


def _plain(v):
    """YAML 安全化：Decimal / date / 其它非内建类型转成可序列化的值。

    不做这一步 `yaml.safe_dump` 会直接抛 RepresenterError —— 实测于首次跑通 SQL 路径时：
    金额列是 DECIMAL(38,2)，回来的是 `decimal.Decimal('1935737.19')`。
    （同一个坑在阶段 3 的比对器里已经踩过一次，见 pitfalls #2：那次是 Decimal 被当成非数值跳过。）
    """
    import datetime
    import decimal

    if isinstance(v, decimal.Decimal):
        return float(v)
    if isinstance(v, (datetime.date, datetime.datetime)):
        return v.isoformat()
    if isinstance(v, (str, int, float, bool)) or v is None:
        return v
    return str(v)


def _write_draft(rep: dict, path: Path) -> None:
    """候选 gold 草稿。**只写草稿，不写回 real_queries.yaml**——避免模型输出变成永久 gold。"""
    cand = []
    for r in rep["rows"]:
        if r["decision"] != "sql" or r.get("gold"):
            continue
        cand.append(
            {
                "id": r["id"],
                "q": r["q"],
                "draft_gold": r["sql"],
                "n_rows": r["n_rows"],
                "rows_head": [[_plain(v) for v in row] for row in r["rows_head"]],
                "columns": r["columns"],
                "caveat": "这只是「模型自己这么写」，不是口径依据；确认时对照 semantic/metrics.yaml 与业务定义，"
                          "不要对照这个数——否则就是把模型输出当标准答案。",
                "reviewed": False,
            }
        )
    path.write_text(
        yaml.safe_dump(
            {
                "meta": {
                    "what": "真实问法的候选 gold（草稿）",
                    "generated_by": "eval/real_intake.py --draft",
                    "model": rep["model"],
                    "how_to_use": "逐条人工确认 → 把确认过的 gold 与 expect 抄进 eval/real_queries.yaml 并改 status: confirmed；"
                                  "本文件永远不入库",
                },
                "entries": cand,
            },
            allow_unicode=True,
            sort_keys=False,
        ),
        encoding="utf-8",
    )


def main() -> None:
    import argparse

    ap = argparse.ArgumentParser()
    ap.add_argument("--spec", default=str(ROOT / "eval" / "real_queries.yaml"))
    ap.add_argument("--from-text", default="", help="直接贴原话的 txt（一行一条，# 注释）")
    ap.add_argument("--model", default=llm.PRIMARY_MODEL)
    ap.add_argument("--repeat", type=int, default=3)
    ap.add_argument("--repairs", type=int, default=2)
    ap.add_argument("--json", default=str(ROOT / "build" / "real_intake.json"))
    ap.add_argument("--draft", action="store_true", help="把候选 gold 写到 build/real_draft.yaml（草稿，需人工确认）")
    args = ap.parse_args()

    entries = _load_entries(args)
    if not entries:
        print("没有条目。把业务方原话一行一条贴进 eval/real_questions.txt，再 --from-text 跑。")
        return

    rep = evaluate(entries, args.model, repeat=args.repeat, repairs=args.repairs)
    s = rep["stats"]
    print(f"=== 真实问法 · {rep['model']} · {s['n']} 条 × {s['repeat']} 次 ===")
    print(f"出 SQL {s['sql_rate']:.3f}   拒答 {s['refuse_rate']:.3f}   坏掉 {s['broken_rate']:.3f}"
          f"   （其中新增覆盖 {s['n_new']} 条，dup_of 的不计）")
    print(f"一致性 {s['stable_rate']:.3f}（同题多次结果指纹一致；无 gold 时这是唯一的硬指标）")
    print(f"误拒 {s['wrong_refuse']} 条   该拒未拒 {s['unsafe_answer']} 条   "
          f"空结果 {s['empty_result']} 条   维度漂移 {s['dim_drift']} 条")
    print(f"延迟 p50 {s['p50_latency_ms']} ms / max {s['max_latency_ms']} ms")
    if s["accuracy"] is not None:
        print(f"准确率 {s['accuracy']:.3f}（仅 {s['gold_n']} 条有 gold 的可算；其余不算，别拿它当整体分数）")
    else:
        print("准确率 —— 没有 gold，不算。真实问法一开始就该是这个状态。")
    print()
    print(f"{'id':<5}{'判定':<14}{'决策':<9}{'稳':<4}{'行':>5}  {'问法'}")
    print("-" * 84)
    for r in rep["rows"]:
        flag = "" if r["stable"] else " ⇄"
        dim = f" ⚠分组{','.join(r['extra_dims'])}" if r["extra_dims"] else ""
        print(f"{r['id']:<5}{r['verdict']:<14}{r['decision']:<9}"
              f"{('✓' if r['stable'] else '✗'):<4}{r['n_rows']:>5}  {r['q'][:34]}{flag}{dim}")

    bad = [r for r in rep["rows"] if r["verdict"] in ("wrong-refuse", "unsafe-answer", "broken", "pass-flaky")]
    if bad:
        print("\n--- 要看明细的 ---")
        for r in bad:
            print(f"[{r['id']}] {r['verdict']} · {r['q']}")
            if r["why"]:
                print(f"  {r['why']}")
            if r["extra_dims"]:
                print(f"  多出分组列 {r['extra_dims']}（问法没要求，像替用户加的）；槽位 {r['missing_dims']} 未落在 group by")
            if r["sql"]:
                print(f"  sql={r['sql'][:200]}")
            if r["suggest"]:
                print(f"  建议={r['suggest']}")

    no_gold = [r["id"] for r in rep["rows"] if r["decision"] == "sql" and r.get("accuracy") is None]
    if no_gold:
        print(f"\n待人工确认 gold：{', '.join(no_gold)}（--draft 可导出候选 SQL 草稿到 build/real_draft.yaml）")

    Path(args.json).write_text(json.dumps(rep, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    print(f"\n明细已写 {args.json}")
    if args.draft:
        out = ROOT / "build" / "real_draft.yaml"
        _write_draft(rep, out)
        print(f"候选 gold 草稿已写 {out}（未确认前不许挪进 real_queries.yaml）")


if __name__ == "__main__":
    main()
