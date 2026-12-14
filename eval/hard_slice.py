"""硬题切片：把题库里标了 `hard: true` 的题单独算一遍。

为什么单独看：`hard` 标的是「口径容易译错」的题（第二时间轴、去重列日均、宽表取最新一天、
单日求和、双曝光口径）。它们和「最近7天花了多少钱」不是同一种能力，
混在总分里会出现「整体 0.97，其实是 3 条硬题全错、38 条简单题全对」。

口径与本目录其他脚本一致：分母是**该切片里的题数**，分子是多次取多数后通过的题数。
用法：
    python eval/hard_slice.py                                  # 默认读库里最新一次 41 条结果
    python eval/hard_slice.py --json build/eval_stage4.json
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--spec", default=str(ROOT / "eval" / "gold_sql.yaml"))
    ap.add_argument("--json", default=str(ROOT / "build" / "eval_stage4.json"))
    args = ap.parse_args()

    spec = yaml.safe_load(Path(args.spec).read_text(encoding="utf-8"))["entries"]
    hard_ids = {e["id"] for e in spec if e.get("hard")}
    rep = json.loads(Path(args.json).read_text(encoding="utf-8"))
    rows = {r["id"]: r for r in rep["rows"]}

    hit = [rows[i] for i in hard_ids if i in rows]
    ok = [r for r in hit if r["ok"]]
    print(f"硬题切片：{len(ok)}/{len(hit)} 通过（占全库 {len(hard_ids)}/{len(spec)}）")
    for r in hit:
        flag = "✓" if r["ok"] else "✗"
        print(f"  {flag} {r['id']:<4}{r['decision']:<8}{r['votes']:>4}  {r['q']}")
    if len(ok) != len(hit):
        rest = [r for r in rep["rows"] if r["id"] not in hard_ids and not r["ok"]]
        print(f"\n非硬题失败 {len(rest)} 条：" + "、".join(r["id"] for r in rest) if rest else "\n非硬题全部通过")


if __name__ == "__main__":
    main()
