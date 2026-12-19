#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""分流准确率评测：一句话该走「取数」还是「问口径」。

为什么单独一份评测：
  合并项目二后，入口多了一条路。分流判错**不会报错**——把口径问题判成取数，
  用户拿到一个数却不知道它怎么算的；把取数判成口径，用户拿到一段定义却没数。
  这两种错都只有对着题集才看得见，所以它必须是独立指标，不混进取数准确率。

三份题源，各管一件事（分数不合并报）：
  · eval/router_queries.yaml    口径题 30 + 取数题 15 + 反问题 10，手写、成对设计
  · eval/real_queries.yaml      62 条真实问法，**只取 expect=sql / clarify 的 49 条**——
                                expect=refuse 的 13 条不进本题（拒答由下游闸门判，
                                塞进来会把「分流对不对」和「该不该拒」混成一个分）
  分开报的理由：手写题测的是「规则覆盖到哪些问法」，真实题测的是「真人口气接不接得住」。
  合成一份会掩盖其中一边——这正是 real_queries.yaml 头里写过的那条老账。

判据（写在 router.py，不在本文件）：
  口径 = 度量指代 + 询问谓词；取数 = 时间/数值/维度/排名；两者都不沾的短句 → 反问。
  本文件只负责算分和**列错题**。错题必须能一眼看出是缺哪个词表，
  所以每条错题都打印「判成什么 / 依据 / 原期望」——不打印依据，修起来只能猜。

用法：
    uv run python eval/router_eval.py
    uv run python eval/router_eval.py --show 20 --json build/router_eval.json
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from adquest.generation.router import metric_vocab, route  # noqa: E402
from adquest.retrieval.units import load_schema  # noqa: E402

LABELS = {"sql": "取数", "caliber": "口径", "clarify": "反问"}


def _load_handwritten() -> tuple[list[dict], list[dict]]:
    """手写题拆两档：`与规则同写` 与 `留出（先定期望后调规则）`。

    拆开报是这份评测唯一诚实的地方：前者与词表一起写，分数必然接近满分，
    它证明的是「词表覆盖到自己想到的问法」，不证明泛化；后者是先写题再跑规则，
    才看得出规则接不接得住没见过的说法。合成一个数会把两者混成一个好看的平均数。
    """
    p = ROOT / "eval" / "router_queries.yaml"
    d = yaml.safe_load(p.read_text(encoding="utf-8"))
    main, hold = [], []
    for e in d.get("entries") or []:
        src = str(e.get("src", ""))
        if src.startswith("frozen"):
            continue          # 独立检验批另报，不混进这两档
        (hold if src.startswith("holdout") else main).append(e)
    return main, hold


def _load_real() -> list[dict]:
    """真实问法里只取 sql / clarify 两类。

    expect=refuse 的 13 条**不进本题**，理由见模块头：那批题问的是「该不该拒」，
    与「该走哪条路」是两个问题。硬塞进来只会让两条结论互相污染。
    """
    p = ROOT / "eval" / "real_queries.yaml"
    d = yaml.safe_load(p.read_text(encoding="utf-8"))
    out = []
    for e in d.get("entries") or []:
        exp = str(e.get("expect") or "")
        if exp not in ("sql", "clarify"):
            continue
        out.append({
            "id": e.get("id"), "q": e.get("q"), "expect": exp,
            "src": f"real_queries/{e.get('id')}", "kind": "real",
        })
    return out


def _load_frozen() -> list[dict]:
    """独立检验批：2026-12-16 写完即报数、当时未据此调规则的那 25 条。

    它单独报，不进任何门禁——它是「当时泛化水平」的证据，不是待修的清单。
    为了让分数好看去凑这 25 条，等于把这个指标也变成自证。

    **2026-12-19 已破例一次，账记在这里**：业务方要求修那 5 条，修完 0.800 → 0.960，
    代价是**这一批从此降级为回归集**（我看过它了）。所以现在跑出来的 0.960 只能读成
    「回归通过」，**不能读成「泛化 0.960」**；要报泛化得等下一批（见 `router_queries.yaml`
    frozen 段注释与 `docs/stage-router.md` §四）。
    """
    p = ROOT / "eval" / "router_queries.yaml"
    d = yaml.safe_load(p.read_text(encoding="utf-8"))
    return [e for e in (d.get("entries") or []) if str(e.get("src", "")).startswith("frozen")]


def score(entries: list[dict], vocab: list[str]) -> tuple[list[dict], dict]:
    rows = []
    for e in entries:
        q = str(e["q"])
        exp = str(e["expect"])
        r = route(q, vocab)
        rows.append({**e, "got": r.route, "why": r.why, "hits": list(r.hits), "ok": r.route == exp})

    n = len(rows)
    acc = sum(1 for r in rows if r["ok"]) / n if n else 0.0
    # 混淆矩阵比单个数更有用：它直接指出「往哪个方向错」
    conf = {f"{a}->{b}": 0 for a in LABELS for b in LABELS}
    for r in rows:
        conf[f"{r['expect']}->{r['got']}"] += 1
    per = {}
    for lab in LABELS:
        sub = [r for r in rows if r["expect"] == lab]
        per[lab] = {
            "n": len(sub),
            "acc": (sum(1 for r in sub if r["ok"]) / len(sub)) if sub else None,
        }
    return rows, {"n": n, "acc": acc, "per_expect": per, "confusion": conf}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--show", type=int, default=99, help="最多打印多少条错题")
    ap.add_argument("--json", default="", help="把结果写成 json")
    args = ap.parse_args()

    schema = load_schema()
    vocab = metric_vocab(schema)
    main, hold = _load_handwritten()
    real = _load_real()
    frozen = _load_frozen()

    print(f"度量词表 {len(vocab)} 个（来自 build/schema.json，不手写）\n")

    results = {}
    suites = (
        ("手写题（与规则同写）", main, "同写，接近满分是必然，不作门禁"),
        ("留出集（先定期望后调规则）", hold, "已按错题改过规则 → 现在算回归集"),
        ("真实问法（real_queries 的 sql/clarify）", real, "真人口气，作门禁"),
        ("独立检验批（2026-12-19 起已降级为回归集）", frozen,
         "2026-12-16 报 0.800 时是干净泛化证据；修过 5 条后只能读作回归"),
    )
    for name, entries, note in suites:
        rows, agg = score(entries, vocab)
        results[name] = {"agg": agg, "rows": rows, "note": note}
        print(f"=== {name} ===")
        print(f"总数 {agg['n']} · 分流准确率 {agg['acc']:.3f}  —— {note}")
        for lab, s in agg["per_expect"].items():
            if s["n"]:
                print(f"  {LABELS[lab]:4s} {s['n']:3d} 条 · {s['acc']:.3f}")
        bad = [r for r in rows if not r["ok"]]
        print(f"  错 {len(bad)} 条")
        if bad:
            print(f"  混淆：{ {k: v for k, v in agg['confusion'].items() if v and k.split('->')[0] != k.split('->')[1]} }")
            for r in bad[: args.show]:
                print(f"    ✗ {r['id']:5s} {r['q'][:26]:28s} 期望 {LABELS[r['expect']]:2s} 判成 {LABELS[r['got']]:2s} | {r['why']}")
        print()

    if args.json:
        out = ROOT / args.json if not Path(args.json).is_absolute() else Path(args.json)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps({
            "metric_vocab_size": len(vocab),
            "suites": {k: v["agg"] for k, v in results.items()},
            "fails": {k: [r for r in v["rows"] if not r["ok"]] for k, v in results.items()},
        }, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"已写 {out.relative_to(ROOT) if str(out).startswith(str(ROOT)) else out}")

    # 退出码：门禁只看真实问法。手写题与独立检验批都不进——
    # 前者必定接近满分（与规则同写），后者是历史证据而非待修清单，
    # 拿任何一个当门禁，都会逼着以后的人去「修」不该修的东西。
    real_acc = results["真实问法（real_queries 的 sql/clarify）"]["agg"]["acc"]

    # 加 doc 分支后的额外硬约束：**取数与口径题一条都不许被判成 doc**。
    # 这不是准确率，是「新增出口不许抢既有出口的活」。doc 与 sql 共用业务词
    # （消耗 / 结算 / 政策 / 媒体），加词表时最容易在这里悄悄犯错，
    # 而犯错的表现是「用户问昨天的数，拿到一篇流程文档」——不报错，只是答错。
    # 所以单列成一条断言：任一条被判 doc 就算门禁失败，哪怕整体准确率仍是 1.000。
    leaked = []
    for name, entries, _ in suites:
        for e in entries:
            if str(e.get("expect")) in ("sql", "caliber") and str(e.get("got")) == "doc":
                leaked.append(f"{name}/{e['id']}: {e['q'][:24]}")
    if leaked:
        print(f"doc 抢单：{len(leaked)} 条取数/口径题被判成 doc —— FAIL")
        for s in leaked[:10]:
            print(f"    ✗ {s}")
    else:
        print("doc 抢单：0 条取数/口径题被判成 doc —— PASS")

    print(f"门禁（真实问法）：{real_acc:.3f}" + (" PASS" if real_acc >= 0.85 else " FAIL（< 0.85）"))
    return 0 if (real_acc >= 0.85 and not leaked) else 1


if __name__ == "__main__":
    sys.exit(main())
