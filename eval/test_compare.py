"""比对器的反向自测：证明它真的在比较，而不是「都能过」或「都不过」。

为什么必须给尺子写反例（docs/pitfalls.md 第 2 条）：
旧实现只认 int/float，而金额列是 DECIMAL(38,2) → duckdb 返回 decimal.Decimal
→ 两侧数值集都被清空 → 判「相等」。8 条 SQL 题里 6 条**从未被比较过**。
尺子错的方向还是「更宽松」，分数看着更高，所以没人会去查。

这里同时锁三件事：
  1. Decimal 当数值（金额可比）
  2. 舍入位数不同算对，口径错算错（容差的方向两边都要测）
  3. 形态差异（列序、行序、维度列位置）不算错，数量不符算错

用法：python eval/test_compare.py
"""

from __future__ import annotations

import sys
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "eval"))

from run_stage3 import _flat, _match  # noqa: E402

# (名称, 答案行, gold 行, 期望是否一致[, 答案列名, gold 列名])
CASES = [
    (
        "Decimal 与 float 同值（金额列的真实形态）",
        [[Decimal("2425.42")]],
        [[2425.42]],
        True,
    ),
    (
        "舍入位数不同：gold round(0)=1092269 vs 答案 round(2)=1092268.71",
        [[1092268.71]],
        [[1092269.0]],
        True,
    ),
    (
        "口径错一倍（同量级但差 100%），不许被容差吸收",
        [[2184538.0]],
        [[1092269.0]],
        False,
    ),
    (
        "计数差 1（多算一天）必须判错——计数没有「舍入位数」这回事",
        [[4801]],
        [[4800]],
        False,
    ),
    (
        "比率差 5.7%（0.0130 vs 0.0123），绝对容差不许放它过",
        [[0.0130]],
        [[0.0123]],
        False,
    ),
    (
        "列序与行序打乱不算错",
        [[Decimal("1.00"), 2], [Decimal("3.00"), 4]],
        [[4, Decimal("3.00")], [2, Decimal("1.00")]],
        True,
    ),
    (
        "多个值时逐值容差：2% 偏差 > 1e-5 放不过",
        [[100.0, 200.0]],
        [[100.0, 204.0]],
        False,
    ),
    (
        "数值个数不符（答案多带一列聚合）必须判错",
        [[100.0, 200.0]],
        [[100.0]],
        False,
    ),
    (
        "答案没出数（空结果）",
        [],
        [[100.0]],
        False,
    ),
    (
        "gold 无数值 → 判错并说明，不静默放过",
        [[100.0]],
        [["某个游戏名"]],
        False,
    ),
    (
        "NULL 与布尔不计入数值（避免把 True 当 1 比）",
        [[None, True, Decimal("5.00")]],
        [[Decimal("5.00")]],
        True,
    ),
    # ---- 维度键列不参与评分（阶段 4 扩题实测：s14 正确答案被判错）----
    (
        "答案多带 industry_id、gold 只给度量 → 仍算对（维度键列剔除）",
        [[1, Decimal("585756.38")]],
        [[Decimal("585756.38")]],
        True,
        ["industry_id", "industry_cost"],
        ["c"],
    ),
    (
        "两侧都带 id（同 id 同值）→ 算对",
        [[1, Decimal("585756.38")]],
        [[1, Decimal("585756.38")]],
        True,
        ["industry_id", "c"],
        ["industry_id", "c"],
    ),
    (
        "剔除维度键后度量仍不符 → 判错（剔列不许把错答案放过）",
        [[1, Decimal("777777.00")]],
        [[Decimal("585756.38")]],
        False,
        ["industry_id", "industry_cost"],
        ["c"],
    ),
    (
        "gold 只有维度键、没有度量 → 判错并说明（不许静默判过）",
        [[1]],
        [[1]],
        False,
        ["industry_id"],
        ["industry_id"],
    ),
]


def main() -> int:
    ok = 0
    for case in CASES:
        name, ans_rows, gold_rows, want = case[:4]
        acols, gcols = (case[4], case[5]) if len(case) > 4 else (None, None)
        got, note = _match(ans_rows, gold_rows, acols, gcols)
        good = got == want
        ok += good
        print(f"{'OK ' if good else 'FAIL'} {name}")
        if not good or note:
            print(f"     判定={got}（期望 {want}）{('  ' + note) if note else ''}")

    # 反向证明：_flat 真的把 Decimal 收进来了（否则下面所有用例都是空集比较）
    n = len(_flat([[Decimal("1.50"), 2, None, True]]))
    flat_ok = n == 2
    print(f"{'OK ' if flat_ok else 'FAIL'} _flat 收 Decimal 与 int、跳过 NULL/bool：得到 {n} 个（期望 2）")
    ok += flat_ok

    total = len(CASES) + 1
    print(f"\n{ok} / {total} 通过")
    return 0 if ok == total else 1


if __name__ == "__main__":
    raise SystemExit(main())
