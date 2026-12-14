"""静态校验器自测：good 必须放行、bad 必须按预期错误码拦下。

与 eval/run_stage3.py 的分工：
  run_stage3  测「模型 + 校验 + 执行」整条链路，分数会随模型变化；
  本文件      只测 validate.py 的规则本身，**不调模型、不连库**，秒级可跑。
分开的理由：链路的失败要归因到「模型写错」还是「校验器失灵」，得有个不含模型的基线。
"""

from __future__ import annotations

import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from adquest.generation.validate import check_sql  # noqa: E402
from adquest.retrieval import load_schema  # noqa: E402


def main() -> int:
    spec = yaml.safe_load((ROOT / "eval" / "bad_sql.yaml").read_text(encoding="utf-8"))
    schema = load_schema()
    fails = 0
    good_n = bad_n = 0

    for e in spec["entries"]:
        res = check_sql(str(e["sql"]), schema, required_filters=e.get("require"))
        codes = {v.code for v in res.violations}
        if e["id"].startswith("good"):
            good_n += 1
            if not res.ok:
                fails += 1
                print(f"✗ {e['id']}: 正确写法被误拦 —— {'；'.join(res.errors())[:150]}")
        else:
            bad_n += 1
            expect = set(e.get("expect") or [])
            if res.ok:
                fails += 1
                print(f"✗ {e['id']}: 坏 SQL 被放行")
            elif expect and not (expect & codes):
                fails += 1
                print(f"✗ {e['id']}: 拦下了但错误码不符，期望 {sorted(expect)} 实得 {sorted(codes)}")

    print(f"\n校验器自测：good {good_n} 条 / bad {bad_n} 条 → "
          f"{'全部符合预期' if fails == 0 else f'{fails} 条不符合预期'}")
    return 1 if fails else 0


if __name__ == "__main__":
    raise SystemExit(main())
