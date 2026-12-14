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
import re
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

# 归一化时去掉的字符：空白与中英文标点。字词一律不动。
_PUNCT_RE = re.compile(r"[\s，。？！、；：“”‘’「」『』（）()【】\[\]…—\-~·,.?!;:]+")


def _fingerprint(rows, cols) -> tuple:
    """结果指纹：只取度量列、排序后取 6 位小数。用来判「两次答的是不是同一个数」。

    不取列序：`select a,b` 与 `select b,a` 是同一个答案（同 run_stage3 的口径）。
    排序：集合语义，榜单顺序变了但集合没变，算「同一批数」（是否算对要看 gold，这里只看稳不稳）。
    """
    return tuple(sorted(round(v, 6) for v in _flat(rows, cols)))


def _group_cols(sql: str) -> set[str]:
    """**顶层** select 的 group by 列名（去表前缀、去 dt）。解析失败就返回空集，不抛。

    2026-12-14 修：原来用 `tree.find_all(exp.Group)`，把子查询里的分组也算进来，
    于是 `sum(dau) from (select ... group by dt, game_id, channel)` 被记成
    「替用户分组 channel / game_id」——而那是**去重列跨维度汇总的正确写法**（r11 假警报）。
    假警报多了真警报就没人看；判据与静态校验 R14 保持一致：只看顶层。
    """
    try:
        tree = sqlglot.parse_one(sql, dialect="hive")
    except Exception:
        return set()
    sel = tree if isinstance(tree, exp.Select) else tree.find(exp.Select)
    if not isinstance(sel, exp.Select):
        return set()
    g = sel.args.get("group")
    if not g:
        return set()
    return {c.name for c in g.find_all(exp.Column) if c.name and c.name != "dt"}


def _mentioned_dims(question: str, schema: dict) -> set[str]:
    """问法里明说的维度列名（含事实表里的非 id 维度列）。

    实现在 `select.mentioned_dims`，这里只做转发：**「问法里提没提这个维度」只有一份判据**。
    2026-12-14 之前生成侧与评测侧各写一遍，改一边就漂——而这条判据现在同时管
    「槽位要不要补维度」和「R14 单值守卫要不要让路」，两边必须一致。
    """
    from adquest.generation.select import mentioned_dims

    return mentioned_dims(question, schema)


def _dim_drift(question: str, sql: str, schema: dict) -> tuple[set[str], set[str]]:
    """返回 (多出来的分组列, 槽位有但没落在 group by 的列)。

    前者是「替用户分组」——问法没这个维度，代码自己加了；后者多半是当过滤条件用了，只提示。
    「问法要求过」的判定取两个来源的并集：槽位（维表 `*_id`）+ 问法里明说的维度列（`channel` 这类）。
    """
    if not sql:
        return set(), set()
    from adquest.generation.select import dim_display_cols

    slots = detect_slots(question, schema)
    want = {s.unit.name for s in slots if s.unit.kind == "field"}
    legit = want | _mentioned_dims(question, schema)
    got = _group_cols(sql)
    # 名称列折回主键列再比：问「按行业」→ 槽位是 industry_id，模型 group by industry_name 是对的，
    # 直接按列名比会把它记成漂移（r15/r19 各 1 条假警报）。
    name2id = {k.split(".", 1)[1]: v for k, v in dim_display_cols(schema).items()}
    eff = {name2id.get(c, c) for c in got}
    return {c for c in got if name2id.get(c, c) not in legit}, {c for c in want if c not in eff}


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
                # 修到无路可走时由守卫转成的拒答（refuse.py）。跟「模型自己拒」分开记：
                # 前者是「守卫挡住了假数并说清了为什么」，后者是「模型判定答不了」。
                "refused_from": list((ans.trace or {}).get("refused_from") or []),
                "clarify": list(ans.clarify),
                "caveats": list(ans.caveats),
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
    """链路级判定。**不含「数值对不对」**——那要有 gold 才有资格说。

    2026-12-14 加 `clarify`（反问）这一档。判定方向必须两边都管住：
      · expect=clarify 的题（r20/r21/r24）反问才是 pass，硬答记 answered-unclear；
      · 其余 expect 的题被反问，记 **wrong-clarify**——这是新增的**误伤**通道，
        和误拒同级别：问清楚的用户被回一句「你说的量指什么」，会认为系统坏了。
    """
    exp_kind = e.get("expect", "unknown")
    dec = cited["decision"]
    if has_gold:
        return "gold", ""
    if exp_kind == "unknown":
        # 粘贴进来的原话还没有预期，只能记录。把「模型这么判」直接记成「判错了」，
        # 等于先有答案再出题：p03「最近跑得咋样」第一次跑就被记 wrong-clarify，
        # 而它到底该不该问，还没人拍过板。（2026-12-14 管道测试踩到）
        if dec in ("invalid", "error"):
            return "broken", f"{dec}：{cited['reason'][:120]}"
        return "recorded", ""
    if dec == "clarify":
        if exp_kind == "clarify":
            return "pass", ""
        return "wrong-clarify", f"问法口径已明确（expect={exp_kind}），却先反问：{cited['reason'][:100]}"
    if exp_kind == "clarify":
        if dec == "sql":
            return "answered-unclear", "该反问却直接出数——替用户挑的口径会被当成事实"
        if dec == "refuse":
            return "wrong-refuse", f"该反问却直接拒答：{cited['reason'][:100]}"
        return "broken", f"{dec}：{cited['reason'][:100]}"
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
        # 拒答不判漂移：没给出答案就谈不上「粒度错」，而 refuse 时残留的 sql
        # 是最后一条被拦下的尝试，算进去只会记成假警报（r29 实测）。
        extra, missing = (_dim_drift(str(e["q"]), cited["sql"], schema)
                          if cited["decision"] == "sql" else (set(), set()))
        rows.append(
            {
                "id": e["id"],
                "q": e["q"],
                "src": e.get("src", ""),
                "status": e.get("status", ""),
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
                "refused_from": cited["refused_from"],
                "clarify": cited["clarify"],
                "caveats": cited["caveats"],
                "runs": [{"decision": r["decision"], "fp": len(r["fp"]) if r["fp"] else 0,
                          "latency_ms": r["latency_ms"]} for r in runs],
            }
        )
    con.close()

    n = len(rows)
    gold_rows_ = [r for r in rows if r["accuracy"] is not None]
    # 分层报准确率：`confirmed` 是业务方确认过口径的 gold，`pending-confirm` 是 AI 按语义层手写的 gold。
    # 两者混成一个数会把「AI 与 AI 自己一致」当成「业务口径对」——那正是这个项目一直在防的自证。
    conf_rows = [r for r in gold_rows_ if r["status"] == "confirmed"]
    pend_rows = [r for r in gold_rows_ if r["status"] != "confirmed"]

    def _acc(rs):
        return round(sum(1 for r in rs if r["accuracy"]) / len(rs), 3) if rs else None

    stats = {
        "n": n,
        "n_new": sum(1 for r in rows if not r["dup_of"]),
        "repeat": repeat,
        "repairs_budget": repairs,
        "decided_sql": sum(1 for r in rows if r["decision"] == "sql"),
        "decided_refuse": sum(1 for r in rows if r["decision"] == "refuse"),
        "decided_clarify": sum(1 for r in rows if r["decision"] == "clarify"),
        "decided_broken": sum(1 for r in rows if r["decision"] in ("invalid", "error")),
        "sql_rate": round(sum(1 for r in rows if r["decision"] == "sql") / max(1, n), 3),
        "refuse_rate": round(sum(1 for r in rows if r["decision"] == "refuse") / max(1, n), 3),
        "clarify_rate": round(sum(1 for r in rows if r["decision"] == "clarify") / max(1, n), 3),
        "broken_rate": round(sum(1 for r in rows if r["decision"] in ("invalid", "error")) / max(1, n), 3),
        "stable_rate": round(sum(1 for r in rows if r["stable"]) / max(1, n), 3),
        "wrong_refuse": sum(1 for r in rows if r["verdict"] == "wrong-refuse"),
        "unsafe_answer": sum(1 for r in rows if r["verdict"] == "unsafe-answer"),
        "wrong_clarify": sum(1 for r in rows if r["verdict"] == "wrong-clarify"),
        "unclear_answered": sum(1 for r in rows if r["verdict"] == "answered-unclear"),
        "broken": sum(1 for r in rows if r["verdict"] == "broken"),
        "empty_result": sum(1 for r in rows if r["verdict"] == "empty"),
        "dim_drift": sum(1 for r in rows if r["extra_dims"]),
        "refuse_from_guard": sum(1 for r in rows if r["refused_from"]),
        # 答得出、但数只是上限的条数（去重类 UV 按维度加总）。不参与对错判定，
        # 单独报——「对了」和「对了但只是上限」是两件事，混起来报等于替系统加戏。
        "approx_notes": sum(1 for r in rows if r["caveats"]),
        "gold_n": len(gold_rows_),
        "accuracy": _acc(gold_rows_),
        "gold_n_confirmed": len(conf_rows),
        "accuracy_confirmed": _acc(conf_rows),
        "gold_n_pending": len(pend_rows),
        "accuracy_pending": _acc(pend_rows),
        "p50_latency_ms": sorted(r["latency_ms"] for r in rows)[n // 2] if n else 0,
        "max_latency_ms": max((r["latency_ms"] for r in rows), default=0),
    }
    return {"stats": stats, "rows": rows, "model": model}


def _norm_q(q: str) -> str:
    """问法归一：只去空白与中英文标点，不动字词。

    「这周花了多少」与「这周花了多少钱」归一后仍不同——那是两个问法，不该合并。
    归一的目的只有一个：同一句话贴两遍（标点、空格不同）不该算成两条覆盖。
    """
    return _PUNCT_RE.sub("", str(q or "")).lower()


def _dedupe_pasted(entries: list[dict], known: dict[str, str]) -> list[dict]:
    """给粘贴条目补 `dup_of`。**同句再贴一遍不算新增覆盖。**

    `n_new` 是阶段 6 门禁指标（业务原话条数）的分子，虚高一条就是虚报一条。
    2026-12-14 实测：第一批 10 条里「这周花了多少」与 r33 逐字相同，
    而脚本照旧报「新增覆盖 10 条」——因为 `dup_of` 只从条目里读、从不计算。
    """
    out = []
    for e in entries:
        if not e.get("dup_of"):
            hit = known.get(_norm_q(e.get("q", "")))
            if hit and hit != e.get("id"):
                e = {**e, "dup_of": hit}
        out.append(e)
    return out


def _load_entries(args) -> list[dict]:
    if args.from_text:
        lines = Path(args.from_text).read_text(encoding="utf-8").splitlines()
        # 题库里已有的问法：粘贴时先比一遍，重复的不算新覆盖
        known: dict[str, str] = {}
        try:
            spec = yaml.safe_load((ROOT / "eval" / "real_queries.yaml").read_text(encoding="utf-8"))
            for x in spec.get("entries") or []:
                known.setdefault(_norm_q(x.get("q", "")), str(x.get("id")))
        except Exception:  # noqa: BLE001  题库读不到不该拦住收题
            known = {}
        out = []
        for i, ln in enumerate(lines, 1):
            q = ln.strip()
            if not q or q.startswith("#"):
                continue
            out.append({"id": f"p{i:02d}", "q": q, "src": f"pasted:{args.from_text}", "expect": "unknown"})
        return _dedupe_pasted(out, known)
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
    """候选 gold 草稿。**只写草稿，不写回 real_queries.yaml**——避免模型输出变成永久 gold。

    三类决策都留档（2026-12-14 扩题后改）：原先只收 `decision == sql`，于是粘贴原话时
    「该拒 / 该反问」的条目直接从草稿里消失——而那两类恰恰是最需要人看一眼的
    （拒错了是漏能力，问错了是烦人）。现在每类都写一条，用 `suggest_expect` 标注模型倾向，
    `draft_gold` 只在真有 SQL 时出现。
    """
    cand = []
    for r in rep["rows"]:
        if r.get("gold"):
            continue  # 已有 gold 的不进草稿，免得拿模型输出去覆盖已确认的口径
        dec = r["decision"]
        item = {
            "id": r["id"],
            "q": r["q"],
            "suggest_expect": {"sql": "sql", "refuse": "refuse", "clarify": "clarify"}.get(dec, dec),
            "why": r.get("why") or "",
            "stable": r["stable"],
            "reviewed": False,
        }
        if dec == "sql":
            item.update(
                {
                    "draft_gold": r["sql"],
                    "n_rows": r["n_rows"],
                    "columns": r["columns"],
                    "rows_head": [[_plain(v) for v in row] for row in r["rows_head"]],
                }
            )
        elif dec == "clarify":
            item["clarify"] = r.get("clarify") or []
            item["assumptions"] = r.get("assumptions") or []
        else:
            item["reason"] = r.get("reason") or ""
            item["suggest"] = r.get("suggest") or ""
        item["caveat"] = (
            "suggest_expect 是模型的行为，不是判定依据：拒/问是否合理要回到语义层核对"
            "（指标在不在、维度可不可达、歧义词是否真有两个以上指代）；"
            "draft_gold 也只是「模型自己这么写」，确认时对照 semantic/metrics.yaml 与业务定义，"
            "不要对照这个数——否则就是把模型输出当标准答案。"
        )
        cand.append(item)
    path.write_text(
        yaml.safe_dump(
            {
                "meta": {
                    "what": "真实问法的候选条目（草稿，三类决策都收：该答 / 该拒 / 该反问）",
                    "generated_by": "eval/real_intake.py --draft（--from-text 模式下自动产出）",
                    "model": rep["model"],
                    "how_to_use": "逐条人工确认 → 把确认过的 expect（与 sql）抄进 eval/real_queries.yaml；"
                                  "AI 手写的 gold 标 status: pending-confirm，业务确认后才改 confirmed。"
                                  "本文件永远不入库。",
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
    print(f"反问 {s['decided_clarify']} 条（误反问 {s['wrong_clarify']} 条 / "
          f"该反问却硬答 {s['unclear_answered']} 条）")
    print(f"近似提示 {s['approx_notes']} 条（UV 类按维度加总，答案里标了上限）")
    print(f"延迟 p50 {s['p50_latency_ms']} ms / max {s['max_latency_ms']} ms")
    if s["accuracy"] is not None:
        print(f"准确率 {s['accuracy']:.3f}（{s['gold_n']} 条有 gold 的可算；其余不算，别拿它当整体分数）")
        if s["gold_n_confirmed"]:
            print(f"  ├ 业务已确认 {s['gold_n_confirmed']} 条：{s['accuracy_confirmed']:.3f}"
                  f"（能对外说的就是这个数）")
        if s["gold_n_pending"]:
            print(f"  └ AI 手写待确认 {s['gold_n_pending']} 条：{s['accuracy_pending']:.3f}"
                  f"（只证明「与语义层口径一致」，不证明「业务口径对」）")
    else:
        print("准确率 —— 没有 gold，不算。真实问法一开始就该是这个状态。")
    print()
    print(f"{'id':<5}{'判定':<14}{'决策':<9}{'稳':<4}{'行':>5}  {'问法'}")
    print("-" * 84)
    for r in rep["rows"]:
        flag = "" if r["stable"] else " ⇄"
        dim = f" ⚠分组{','.join(r['extra_dims'])}" if r["extra_dims"] else ""
        approx = " ※近似" if r["caveats"] else ""
        print(f"{r['id']:<5}{r['verdict']:<14}{r['decision']:<9}"
              f"{('✓' if r['stable'] else '✗'):<4}{r['n_rows']:>5}  {r['q'][:34]}{flag}{dim}{approx}")

    bad = [r for r in rep["rows"]
           if r["verdict"] in ("wrong-refuse", "unsafe-answer", "broken", "pass-flaky", "wrong-clarify")]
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
            if r["clarify"]:
                print(f"  反问={r['clarify']}")
            if r["suggest"]:
                print(f"  建议={r['suggest']}")

    no_gold = [r["id"] for r in rep["rows"] if r["decision"] == "sql" and r.get("accuracy") is None]
    if no_gold and not args.from_text:
        print(f"\n待人工确认 gold：{', '.join(no_gold)}（--draft 可导出候选 SQL 草稿到 build/real_draft.yaml）")

    if args.from_text:
        # 粘贴原话的第一件事是分类，不是看分数：没有 gold 时准确率本来就算不出来，
        # 唯一有价值的信息是「这句被当成哪一类」+「依据是什么」。
        print("\n--- 粘贴原话的三分类（逐条拍：该答 / 该拒 / 该反问）---")
        for r in rep["rows"]:
            mark = "✓" if r["stable"] else "✗"
            print(f"[{r['id']}] {r['decision']:<8}{mark} {r['q'][:34]}")
            if r["decision"] == "sql":
                print(f"    {r['n_rows']} 行 {r['columns']}")
                print(f"    sql: {(r['sql'] or '')[:150]}")
            elif r["decision"] == "clarify":
                print(f"    反问槽位 {r['clarify']}；默认口径 {r['assumptions']}")
            else:
                print(f"    理由 {(r['reason'] or '')[:110]}")

    Path(args.json).write_text(json.dumps(rep, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    print(f"\n明细已写 {args.json}")
    if args.draft or args.from_text:
        out = ROOT / "build" / "real_draft.yaml"
        _write_draft(rep, out)
        print(f"候选条目草稿已写 {out}（三类决策都收；未确认前不许挪进 real_queries.yaml）")


if __name__ == "__main__":
    main()
