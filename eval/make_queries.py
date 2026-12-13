"""生成 Schema 召回评测集（阶段 2）。

两类来源，分开报数，不能混着看：
  template —— 30 个指标 × 3 种问法形态（多少 / 别名 / 排名），测「语义层写得够不够」
  hard     —— 不含指标名、只给业务意图，测「零模型能不能泛化」

`src` 一律标 synthetic：这些题是构造的，不是业务方原话。阶段 6 拿到真实问法后要替换，
否则口语会「太标准」，召回分数虚高。

用法：
    uv run python eval/make_queries.py          # 重新生成 eval/queries.yaml
"""

from __future__ import annotations

import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from adquest.retrieval import build_units, load_schema  # noqa: E402

# 手工的「不含指标名」问法：gold 是期望召回的指标/维度。
# 这些是刻意挑的难例——只给意图，零模型大概率挂，正好用来量化「缺口有多大」。
HARD_CASES: list[tuple[str, list[str], str]] = [
    ("钱花得值不值", ["roi", "ltv_total", "ad_cost"], "single"),
    ("投放效果怎么样", ["roi", "ctr", "ad_cost"], "ambiguous"),
    ("帮我看下买量花了多少钱", ["ad_cost"], "single"),
    ("哪个游戏最赚钱", ["ltv_total", "game_id"], "single"),
    ("投放的钱什么时候能赚回来", ["roi", "ltv_total", "ad_cost"], "single"),
    ("点的人多不多", ["ad_clk_cnt", "ctr"], "single"),
    ("曝光之后有多少人点了", ["ad_expo_cnt", "ad_clk_cnt", "ctr"], "single"),
    ("结算金额对不对得上预期", ["settle_amt", "expect_amt", "diff_amt"], "single"),
    ("任务的完成情况好不好", ["achieve_rate"], "single"),
    ("用户激活之后还回来吗", ["revisit_uv", "revisit_rate", "retention_1d"], "single"),
    ("每个广告位能挣多少", ["ecpm", "media_revenue", "ad_pos_id"], "single"),
    ("人均能贡献多少钱", ["arpu"], "single"),
]


def main() -> int:
    schema = load_schema(ROOT)
    units = build_units(schema)
    field_names = {u.name for u in units if u.kind == "field"}

    metrics = schema.get("metrics", [])
    queries: list[dict] = []
    n = 0

    def add(q: str, gold: list[str], qtype: str, src: str, note: str = "", mode: str = "all") -> None:
        nonlocal n
        n += 1
        # gold 统一成 base_name：评测时 metric 与同名 field 互认；`a|b` 表示同一位置的可选项
        queries.append(
            {
                "id": f"q{n:03d}",
                "q": q,
                "gold": sorted({g for g in gold if g}),
                "gold_mode": mode,
                "type": qtype,
                "src": src,
                **({"note": note} if note else {}),
            }
        )

    for m in metrics:
        name, cn = m["name"], m["cn"]
        aliases = m.get("aliases", [])
        add(f"最近 7 天{cn}是多少", [name], "single", "template", "中文名 + 窗口")
        if aliases:
            add(f"帮我看下{aliases[0]}", [name], "single", "template", "业务别名")
        # 维度的 id 与 name 都算对：业务问「哪个游戏」时，给出名字比给出 id 更有用
        add(f"{cn}排名前十的游戏", [name, "game_id|game_name"], "multi", "template", "指标 + 维度")
        if m.get("family") == "observation" and any(w.endswith("d") for w in m.get("windows", [])):
            add(f"近 30 天日均{cn}", [name], "single", "template", "日均口径")

    for q, gold, qtype in HARD_CASES:
        add(q, gold, qtype, "hard", "只给意图，不含指标名", mode="any")

    payload = {
        "meta": {
            "version": 1,
            "note": "template 为构造问法，hard 为不含指标名难例；均为 synthetic，阶段 6 用真实问法替换",
            "scoring": "gold 用 base_name 比较：metric:ad_cost 与 field:*.ad_cost 互认",
            "count": len(queries),
        },
        "queries": queries,
    }

    out = ROOT / "eval" / "queries.yaml"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(
        yaml.safe_dump(payload, allow_unicode=True, sort_keys=False, width=120),
        encoding="utf-8",
    )

    by_src: dict[str, int] = {}
    by_type: dict[str, int] = {}
    for q in queries:
        by_src[q["src"]] = by_src.get(q["src"], 0) + 1
        by_type[q["type"]] = by_type.get(q["type"], 0) + 1

    print(f"已写 {out.relative_to(ROOT)}：{len(queries)} 条")
    print(f"  来源: {by_src}")
    print(f"  类型: {by_type}")
    # 自检：gold 里的名字必须真实存在，防止评测集指向不存在的对象
    known = {u.name for u in units}
    bad = [
        (q["id"], g)
        for q in queries
        for g in q["gold"]
        for alt in g.split("|")
        if alt not in known
    ]
    if bad:
        print(f"  !! gold 指向不存在的名字（{len(bad)} 处）：{bad[:5]}")
        return 1
    print(f"  gold 自检通过（{len(known)} 个已知名字）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
