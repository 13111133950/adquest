"""知识库生成质量评测（项目二 · 阶段 3）。

**这个脚本不进离线门禁**——它调真实模型，慢（每题 2–4 秒）、要密钥、花钱。
进门禁的东西必须 30 秒内跑完且不依赖外部服务，否则「跑个守卫」会先要求有网络。

## 它判什么，不判什么

它**不判**「答得好不好」。自然语言的「好」没有程序判据，用模型当裁判
是把自己的可信度押在另一个模型上。这个脚本判的四件事都有确定性判据：

    cite_rate   有结论的句子中，带合法 [n] 的比例。程序可判。
    cite_valid  回答里出现的 [n] 是否全部落在本轮上下文内。程序可判。
    cite_hit    引用的块是否包含 gold 块。程序可判（gold 来自题集）。
    refuse_ok   无答案题是否拒答、有答案题是否不拒。程序可判。

真正的「答案对不对」靠人读，`--show` 会把回答打出来供人核。
这一层留给人，不假装能自动化。

## 为什么 cite_hit 比 cite_rate 重要

`cite_rate = 1.0` 只说明「每句都挂了编号」。编号可以挂错。
`cite_hit` 才说明「挂的编号是不是那份对的文件」。
两者都看：只有 rate 高而 hit 低，说明模型在**随便挂编号**——
这是最危险的状态，因为它看起来比不挂编号更可信。

用法：
    uv run python eval/kb_generate.py                 # 全部有答案题
    uv run python eval/kb_generate.py --n 8 --show    # 抽 8 题并打印回答
    uv run python eval/kb_generate.py --type multihop
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from adquest.generation.llm import chat  # noqa: E402
from adquest.kb.answer import CITE_RE, KBAnswerer, split_sentences  # noqa: E402

QUERIES = ROOT / "eval" / "kb_queries.yaml"
BUILD = ROOT / "build"


def main() -> int:
    ap = argparse.ArgumentParser(description="知识库生成质量评测（调模型）")
    ap.add_argument("--n", type=int, default=0, help="只跑前 N 题（0=全部）")
    ap.add_argument("--type", default="", help="只跑某类型：fact/multihop/noanswer")
    ap.add_argument("--show", action="store_true", help="打印回答正文供人核")
    ap.add_argument("--k", type=int, default=5)
    ap.add_argument("--json", default=str(BUILD / "kb_generate.json"))
    args = ap.parse_args()

    data = yaml.safe_load(QUERIES.read_text(encoding="utf-8")) or {}
    qs = data.get("queries") or []
    if args.type:
        qs = [q for q in qs if q.get("type") == args.type]
    # 口径题不跑：它们按设计不该由语料回答（分流后走 caliber 出口），
    # 在这里跑只会得到「拒答」并拉低所有指标，制造一个假缺口。
    qs = [q for q in qs if q.get("type") != "caliber"]
    if args.n:
        qs = qs[: args.n]
    if not qs:
        print("没有可跑的题")
        return 1

    a = KBAnswerer()
    rows = []
    print(f"跑 {len(qs)} 题（k={args.k}）…\n")

    for i, item in enumerate(qs, 1):
        q = str(item["q"])
        gold = list(item.get("gold") or [])
        typ = item.get("type")
        acl = set(item.get("acl") or []) or None

        r = a.ask(q, acl=acl, k=args.k,
                  llm=lambda p: chat([{"role": "user", "content": p}],
                                     max_tokens=900).text)

        sents = [s for s in split_sentences(r.text) if CITE_RE.search(s)]
        all_nums = [int(m.group(1)) for m in CITE_RE.finditer(r.text)]
        cited_ids = {c.chunk_id for c in r.citations}
        gold_hit = bool(gold) and bool(cited_ids & set(gold))
        should_refuse = typ == "noanswer"

        rows.append({
            "q": q, "type": typ, "exit": r.exit, "gold": gold,
            "cites": sorted(cited_ids), "n_cite": len(all_nums),
            "n_sent_cited": len(sents),
            "unsupported": r.unsupported,
            "uncited": len(r.uncited_sentences),
            "top_cos": round(r.hits[0].cos, 4) if r.hits else None,
            "gold_hit": gold_hit,
            "refuse_ok": (r.exit == "refuse") if should_refuse else (r.exit != "refuse"),
            "text": r.text,
        })

        mark = "拒答" if r.exit == "refuse" else ("答" if r.exit == "answer" else r.exit)
        extra = ""
        if r.unsupported:
            extra = f" 假引用{r.unsupported}"
        elif should_refuse:
            extra = "" if r.exit == "refuse" else " ← 该拒未拒"
        elif r.exit == "answer" and gold and not gold_hit:
            extra = " ← 未引到 gold"
        print(f"  {i:>2}/{len(qs)} [{typ[:4]}] {mark} cos={rows[-1]['top_cos']} "
              f"引{len(all_nums)}处{sents and '句' or ''} {q[:28]}{extra}")

        if args.show:
            print("      " + (r.text or "(空)").replace("\n", "\n      ")[:900])
            print()

    # ---------------------------------------------------------------- 汇总
    answered = [r for r in rows if r["exit"] == "answer"]
    pos = [r for r in rows if r["type"] != "noanswer"]
    neg = [r for r in rows if r["type"] == "noanswer"]

    def rate(xs: list[bool]) -> float:
        return round(sum(1 for x in xs if x) / len(xs), 4) if xs else 0.0

    summary = {
        "n": len(rows),
        "answered": len(answered),
        "refused": sum(1 for r in rows if r["exit"] == "refuse"),
        # 引用有效性：出过假编号的回答占比（越低越好，应为 0）
        "fake_cite_rate": rate([bool(r["unsupported"]) for r in rows]),
        # 引用命中：有 gold 的题里，引文是否包含 gold 块
        "cite_hit": rate([r["gold_hit"] for r in pos]),
        # 拒答正确率：无答案题拒了、有答案题没拒
        "refuse_ok": rate([r["refuse_ok"] for r in rows]),
        "noanswer_refused": rate([r["refuse_ok"] for r in neg]),
        "pos_answered": rate([r["refuse_ok"] for r in pos]),
        # 每答一次平均带几处引用、几句无引用
        "avg_cites": round(sum(r["n_cite"] for r in answered) / len(answered), 2)
        if answered else 0.0,
        "avg_uncited": round(sum(r["uncited"] for r in answered) / len(answered), 2)
        if answered else 0.0,
        "by_type": {
            t: {
                "n": sum(1 for r in rows if r["type"] == t),
                "answered": sum(1 for r in rows if r["type"] == t and r["exit"] == "answer"),
                "cite_hit": rate([r["gold_hit"] for r in rows if r["type"] == t]),
            }
            for t in sorted({r["type"] for r in rows})
        },
    }

    print("\n" + "=" * 62)
    print(f"题 {summary['n']} · 答 {summary['answered']} · 拒 {summary['refused']}")
    print(f"引用命中（引文含 gold）  {summary['cite_hit']:.4f}"
          f"   ← 核心指标，比「有没有挂编号」重要")
    print(f"假引用率（应为 0）      {summary['fake_cite_rate']:.4f}")
    print(f"拒答正确率              {summary['refuse_ok']:.4f}"
          f"  （无答案 {summary['noanswer_refused']:.4f} / 有答案 {summary['pos_answered']:.4f}）")
    print(f"平均引用数 {summary['avg_cites']} · 平均无引用句 {summary['avg_uncited']}")
    print("\n分类型：")
    for t, v in summary["by_type"].items():
        print(f"  {t:<10} n={v['n']:>3} 答={v['answered']:>3} 引用命中={v['cite_hit']:.3f}")

    BUILD.mkdir(exist_ok=True)
    out = Path(args.json)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(
        json.dumps({"summary": summary, "rows": rows}, ensure_ascii=False, indent=1),
        encoding="utf-8")
    # 打印相对路径只是为了让日志好读；传进来的若是相对路径，relative_to 会抛 ValueError
    # （实测踩过，脚本末尾报错会让前面跑出的 75 题结果看起来像失败了）。
    try:
        shown = out.resolve().relative_to(ROOT).as_posix()
    except ValueError:
        shown = out.as_posix()
    print(f"\n结果落 {shown}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
