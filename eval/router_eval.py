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

# 有专用 loader 的批次 src。**新增一批必须加在这里**，否则它会静默落进「手写题」。
BATCH_SRC = ("frozen", "frozen3", "real4", "probe4")
EXPECT_MAIN_N = 55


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
        # **显式列批次，不用「排除法」**：原来写的是 `if src.startswith("frozen"): continue`，
        # 2026-12-19 加 `real4` 后它落进 else → 被当成手写题 → 手写题套件从 55 条变 65 条，
        # 还把 rv4-05 算进「doc 抢单」硬断言里误报 FAIL。加一批就必须在这里加一行。
        if src in BATCH_SRC:
            continue
        (hold if src.startswith("holdout") else main).append(e)
    # 手写题条数是硬编码的：它跟规则同写、是「必然满分」的基线，增减只有一种可能——
    # 有人改了题集却没同步这里。断言能让这种漏配立刻炸，而不是静默把别的批混进来。
    if len(main) != EXPECT_MAIN_N:
        raise AssertionError(
            f"手写题 {len(main)} 条，期望 {EXPECT_MAIN_N} 条。"
            f"新增批次请把它的 src 加进 BATCH_SRC；改了手写题请同步 EXPECT_MAIN_N。"
        )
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
    # 用**精确匹配**，不用 startswith：`frozen3` 是另一批（自出题、未据此调规则），
    # 混进来会把「降级为回归集」和「自证风险」两笔账算成一个数。
    return [e for e in (d.get("entries") or []) if str(e.get("src", "")) == "frozen"]


def _load_frozen3() -> list[dict]:
    """新检验批（2026-12-19 自出题）：**当日即已降级为回归集**。

    首跑 0.680（17/25），错 8 条里 5 条同族（「是按 A 还是 B」的选择题式口径），
    据此改了 `router.py`（层 1.7 选择题式 + 换算问法 + 指代重发 + `_ANOMALY_BASE`
    移出「为什么」），复跑 1.000。**和 frozen 走的是同一条路**：先报干净数、
    再据此改规则、然后那批就降级。

    所以现在跑出来的 1.000 只能读成「回归通过」，**不能读成「泛化 1.000」**；
    0.680 也**不能**再当干净读数引用（题已被看光）。泛化水平目前是空的，
    要补只能等业务方给没见过的新原话。
    """
    p = ROOT / "eval" / "router_queries.yaml"
    d = yaml.safe_load(p.read_text(encoding="utf-8"))
    return [e for e in (d.get("entries") or []) if str(e.get("src", "")) == "frozen3"]


def _load_real4() -> list[dict]:
    """业务方原话批（2026-12-19，10 条）：**第一个真正干净过的读数，也是第一个报完就作废的**。

    题来自 `eval/router_real_voice_candidates.yaml`（30 条候选 → 业务方选 10 条），
    expect 由业务方当场说的意图确定（四条有歧义的都问过：15 要反问时间段 /
    26 要查文档 / 19 要先反问 / 01 要解释规则），**不是我按规则倒推的**。

    首跑 **0.500（5/10）**——规则一行没动，那个数是干净的。5 条错题里 3 条真缺口
    （01 包不包 / 05 算一个还是两个 / 24 怎么处理）、1 条偏好冲突（15）、1 条标注可商榷（26）。
    业务方拍板只改 3 条真缺口，改完复跑 **0.800**，剩的就是 15 与 26。

    **据此改过规则 → 当日降级为回归集**：0.500 是历史读数、0.800 是回归读数，
    两个都不能再当「泛化水平」引用。与 frozen、frozen3 同一个循环，第 3 次归零。
    """
    p = ROOT / "eval" / "router_queries.yaml"
    d = yaml.safe_load(p.read_text(encoding="utf-8"))
    return [e for e in (d.get("entries") or []) if str(e.get("src", "")) == "real4"]


def _load_probe4() -> list[dict]:
    """探针批（2026-12-19，20 条）：业务方**没选**的那 20 条候选。**当日即已降级**。

    比 real4 弱一档，差距只有一条：**expect 是我按场景推的，业务方没有逐条确认**。
    题面是业务方拟的候选（他们看过那张表、没反对），规则当时没针对它调过——
    可读作「半干净探针」。

    首跑 **0.800（16/20）**：与 real4 修后的 0.800 完全吻合，且**两批错题一条都不重叠**，
    说明 0.800 是当前规则在业务口吻上的真实水平，缺口是长尾。
    4 条错题经业务方确认为真缺口，修完复跑 **1.000**。

    **据此改过规则 → 当日降级为回归集**：0.800 是历史读数、1.000 是回归读数，
    都不能当泛化引用。样本至此累计 30 条（real4 10 + probe4 20），达到「攒 30 条再一次性改」的门槛。
    """
    p = ROOT / "eval" / "router_queries.yaml"
    d = yaml.safe_load(p.read_text(encoding="utf-8"))
    return [e for e in (d.get("entries") or []) if str(e.get("src", "")) == "probe4"]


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
    # 键按**实际出现过的**标签补全——加了 doc 出口以后，只写三个标签会直接 KeyError，
    # 而这个错只有在某一批题真被判成 doc 时才会暴露（2026-12-19 新检验批第一次触发）。
    conf: dict[str, int] = {f"{a}->{b}": 0 for a in LABELS for b in LABELS}
    for r in rows:
        k = f"{r['expect']}->{r['got']}"
        conf[k] = conf.get(k, 0) + 1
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
    frozen3 = _load_frozen3()
    real4 = _load_real4()
    probe4 = _load_probe4()

    print(f"度量词表 {len(vocab)} 个（来自 build/schema.json，不手写）\n")

    results = {}
    # 这批的套件名单独提成常量：下面 `NON_GATE` 要按名字匹配，
    # 两处各写一遍字符串的话，改一次名字就会静默漏掉（这个坑在 2026-12-19 改标签时差点踩到）。
    S_FROZEN3 = "新检验批（2026-12-19 当日修题后已降级为回归集）"
    S_REAL4 = "业务方原话批（2026-12-19 当日修题后已降级为回归集）"
    S_PROBE4 = "探针批（2026-12-19 当日修题后已降级为回归集）"
    suites = (
        ("手写题（与规则同写）", main, "同写，接近满分是必然，不作门禁"),
        ("留出集（先定期望后调规则）", hold, "已按错题改过规则 → 现在算回归集"),
        ("真实问法（real_queries 的 sql/clarify）", real, "真人口气，作门禁"),
        ("独立检验批（2026-12-19 起已降级为回归集）", frozen,
         "2026-12-16 报 0.800 时是干净泛化证据；修过 5 条后只能读作回归"),
        (S_FROZEN3, frozen3,
         "首跑 0.680 是当时的干净读数；据此修了选择题式一族后复跑 1.000，只能读作回归"),
        (S_REAL4, real4,
         "首跑 0.500 是干净读数（题与 expect 都来自业务方）；据此修了 3 条真缺口后复跑 0.800，只能读作回归"),
        (S_PROBE4, probe4,
         "首跑 0.800 是半干净读数（expect 由我推、未经业务方确认）；据此修了 4 条缺口后复跑 1.000，只能读作回归"),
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
                print(f"    ✗ {r['id']:5s} {r['q'][:26]:28s} 期望 {LABELS.get(r['expect'], r['expect']):2s} "
                      f"判成 {LABELS.get(r['got'], r['got']):2s} | {r['why']}")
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
    #
    # **2026-12-19 修一个空转 bug**：原来遍历的是原始 `entries`，而 `got` 只存在于
    # `score()` 返回的 rows 里 → `e.get("got")` 恒为 None → 这条断言从来没红过，
    # 打印的「0 条」是空的，不是干净的。现在遍历评分结果。
    # 门禁只覆盖四批老题。两类批单独报数、不给否决权，但**理由不同**，都写在下面：
    #   - `S_FROZEN3`：已降级（据此改过规则），写题的人知道规则长什么样。
    #   - `S_REAL4`：**恰恰因为它是干净的**。进门禁 → FAIL → 下一轮照着它改规则 →
    #     它也降级 → 仓库里又归零。所以先只报数，攒够样本再一次性改（见 `_load_real4`）。
    NON_GATE = {
        S_FROZEN3: "已降级",
        S_REAL4: "已降级（据此改过规则）；降级前也不进门禁，否则会逼下一轮照着它改、改完又归零",
        S_PROBE4: "已降级（据此改过规则）；降级前也不进门禁——expect 由我推，拿它判门禁等于自己给自己出题",
    }

    def _leaks(name: str) -> list[str]:
        return [f"{name}/{r['id']}: {r['q'][:24]}"
                for r in results[name]["rows"]
                if r["expect"] in ("sql", "caliber") and r["got"] == "doc"]

    leaked = [s for name in results if name not in NON_GATE for s in _leaks(name)]
    if leaked:
        print(f"doc 抢单：{len(leaked)} 条取数/口径题被判成 doc —— FAIL")
        for s in leaked[:10]:
            print(f"    ✗ {s}")
    else:
        print("doc 抢单：0 条取数/口径题被判成 doc —— PASS")
    new_leaks = [s for name in NON_GATE if name in results for s in _leaks(name)]
    if new_leaks:
        print(f"doc 抢单（不进退出码的批）：{len(new_leaks)} 条 —— 只报数，不影响退出码")
        for s in new_leaks[:10]:
            print(f"    · {s}")

    print(f"门禁（真实问法）：{real_acc:.3f}" + (" PASS" if real_acc >= 0.85 else " FAIL（< 0.85）"))
    return 0 if (real_acc >= 0.85 and not leaked) else 1


if __name__ == "__main__":
    sys.exit(main())
