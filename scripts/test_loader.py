#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""校验器的反向自测：证明「YAML 与 DDL 漂移」真的会被拦下。

只测"能通过"是假验证——校验器可能什么都没检查。这里故意制造三类漂移，
每种都必须让 loader 以退出码 1 失败：
  1. 字段名拼错（语义层有、物理库无）
  2. 字段顺序错位（顺序变了但集合相同，最隐蔽）
  3. 类型写成 int（实际 bigint）

用法：python scripts/test_loader.py
"""
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "semantic" / "tables.yaml"

CASES = [
    ("字段名拼错", lambda s: s.replace("{n: ad_clk_cnt, cn: 点击量", "{n: ad_click_cnt, cn: 点击量", 1)),
    ("字段顺序错位", lambda s: s.replace(
        "      - {n: ad_cost, cn: 投放消耗", "      - {n: PLACEHOLDER, cn: 投放消耗", 1)
        .replace("      - {n: ad_expo_cnt, cn: 曝光量, type: bigint}\n      - {n: ad_clk_cnt, cn: 点击量, type: bigint}\n      - {n: PLACEHOLDER",
                 "      - {n: ad_clk_cnt, cn: 点击量, type: bigint}\n      - {n: ad_expo_cnt, cn: 曝光量, type: bigint}\n      - {n: ad_cost", 1)
        .replace("cn: 点击量, type: bigint}\n      - {n: ad_expo_cnt, cn: 曝光量, type: bigint}\n      - {n: ad_cost, cn: 投放消耗, type: decimal(18,2)}",
                 "cn: 点击量, type: bigint}\n      - {n: ad_expo_cnt, cn: 曝光量, type: bigint}\n      - {n: ad_cost, cn: 投放消耗", 1)),
    ("类型写错", lambda s: s.replace(
        "{n: ad_expo_cnt, cn: 曝光量, type: bigint}", "{n: ad_expo_cnt, cn: 曝光量, type: int}", 1)),
]


def run(path):
    p = subprocess.run([sys.executable, "semantic/loader.py", "--tables", str(path)],
                       cwd=ROOT, capture_output=True, text=True)
    return p.returncode, p.stdout + p.stderr


def main():
    base = SRC.read_text(encoding="utf-8")
    ok = fail = 0
    for name, mutate in CASES:
        mutated = mutate(base)
        if mutated == base:
            print(f"⚠ {name}：变异未生效，用例无效")
            fail += 1
            continue
        with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False,
                                         encoding="utf-8") as f:
            f.write(mutated)
            tmp = Path(f.name)
        code, out = run(tmp)
        tmp.unlink(missing_ok=True)
        caught = code != 0
        print(f"{'OK ' if caught else 'FAIL'} {name}：退出码 {code}，"
              f"{'已拦下' if caught else '竟然通过了（校验有漏洞）'}")
        ok += caught
        fail += (not caught)

    code, out = run(SRC)
    good = code == 0
    print(f"{'OK ' if good else 'FAIL'} 原始 YAML：退出码 {code}，"
          f"{'正常通过' if good else '正常文件被误判'}")
    ok += good
    fail += (not good)

    print(f"\n{ok} / {ok + fail} 通过")
    return 0 if fail == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
