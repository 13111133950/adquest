#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""校验器的反向自测：证明「YAML 与 DDL 漂移」真的会被拦下。

只测"能通过"是假验证——校验器可能什么都没检查。这里故意制造六类漂移，
每种都必须让 loader 以退出码 1 失败：

  tables.yaml（语义层 ↔ 物理表）：
  1. 字段名拼错（语义层有、物理库无）
  2. 字段顺序错位（顺序变了但集合相同，最隐蔽）
  3. 类型写成 int（实际 bigint）

  metrics.yaml（指标 ↔ 词表口径）：
  4. 一个别名挂两个指标（检索会同时召回，谁也说不清该用哪个）
  5. 指标缺 grains（不知道能按什么维度算）
  6. grains 多写了表里没有的维度（会生成跑不通的 SQL）
  7. 第二时间轴不表态（LTV 同时按 dt 与 attrib_window 切分，不声明就把多窗口相加）
  8. 默认过滤写了表里没有的列（照样是「声明与物理不符」）
  9. 默认过滤去钉分组维度（该用 grains，不是默认值）

  tables.yaml（可用性声明，2026-12-14 新增）：
 10. 唯一键在真库不唯一（join 守卫的前提若为假，守卫只是给猜测背书）
 11. 唯一键写了不存在的列
 12. join 的 on_cols 列不存在（键写错时 join 会静默返回 0 行）
 13. known_gaps 登记了已经有值的列（过期守卫会掩盖新缺陷）
 14. known_gaps 登记项缺 since/why/fix（缺口没有修法就会一直挂着）

 注：原来第 14 类是「全 NULL 列未登记」，2026-12-14 修完造数后库里已无全 NULL 列，
 造不出这个反例，所以换成「登记项缺字段」。`loader.py` 4e 的「未登记 → fail」分支仍在，
 等下一次真出现全 NULL 列时靠它接住（那时应把这两条反例补回来）。

用法：python scripts/test_loader.py
"""
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC_T = ROOT / "semantic" / "tables.yaml"
SRC_M = ROOT / "semantic" / "metrics.yaml"

def _add_stale_gap(s: str) -> str:
    """登记一条指向**有值**列的缺口 → 过期守卫应拦下（修好了就必须删条目）。"""
    return s.replace("known_gaps: []", """known_gaps:
  - table: mid_ltv_1d
    column: dt
    since: "2026-12-14"
    why: 故意登记一个已经有值的列
    fix: 删掉这条""", 1)


def _add_gap_missing_fields(s: str) -> str:
    """登记项缺 fix → 应拦下（缺口必须带修法，否则条目会一直挂着没人处理）。"""
    return s.replace("known_gaps: []", """known_gaps:
  - table: mid_ltv_1d
    column: dt
    since: "2026-12-14"
    why: 故意缺 fix 字段""", 1)


TABLE_CASES = [
    ("字段名拼错", lambda s: s.replace("{n: ad_clk_cnt, cn: 点击量", "{n: ad_click_cnt, cn: 点击量", 1)),
    ("字段顺序错位", lambda s: s.replace(
        "      - {n: ad_cost, cn: 投放消耗", "      - {n: PLACEHOLDER, cn: 投放消耗", 1)
        .replace("      - {n: ad_expo_cnt, cn: 曝光量, type: bigint}\n      - {n: ad_clk_cnt, cn: 点击量, type: bigint}\n      - {n: PLACEHOLDER",
                 "      - {n: ad_clk_cnt, cn: 点击量, type: bigint}\n      - {n: ad_expo_cnt, cn: 曝光量, type: bigint}\n      - {n: ad_cost", 1)
        .replace("cn: 点击量, type: bigint}\n      - {n: ad_expo_cnt, cn: 曝光量, type: bigint}\n      - {n: ad_cost, cn: 投放消耗, type: decimal(18,2)}",
                 "cn: 点击量, type: bigint}\n      - {n: ad_expo_cnt, cn: 曝光量, type: bigint}\n      - {n: ad_cost, cn: 投放消耗", 1)),
    ("类型写错", lambda s: s.replace(
        "{n: ad_expo_cnt, cn: 曝光量, type: bigint}", "{n: ad_expo_cnt, cn: 曝光量, type: int}", 1)),
    ("唯一键真库不唯一", lambda s: s.replace(
        "grain: game_id\n    unique_keys: [[game_id]]",
        "grain: game_id\n    unique_keys: [[principle_id]]", 1)),
    ("唯一键列不存在", lambda s: s.replace(
        "grain: game_id\n    unique_keys: [[game_id]]",
        "grain: game_id\n    unique_keys: [[gameId]]", 1)),
    ("join 键列不存在", lambda s: s.replace(
        "on_cols: [[industry_id, industry_id]]", "on_cols: [[industryId, industry_id]]", 1)),
    ("缺口登记已过期", _add_stale_gap),
    ("缺口登记缺字段", _add_gap_missing_fields),
]

METRIC_CASES = [
    ("别名一词两指标", lambda s: s.replace(
        "aliases: [展示, show]", "aliases: [展示, show, 曝光]", 1)),
    ("指标缺 grains", lambda s: s.replace("    grains: [ad, group, principle]\n", "", 1)),
    ("grains 多写维度", lambda s: s.replace(
        "    grains: [ad, group, principle]", "    grains: [ad, group, principle, game]", 1)),
    ("多时间轴未表态", lambda s: s.replace("    default_filters: {attrib_window: '7d'}\n", "", 1)),
    ("默认过滤列不存在", lambda s: s.replace(
        "default_filters: {attrib_window: '7d'}", "default_filters: {attrib_win: '7d'}", 1)),
    ("默认过滤钉分组维度", lambda s: s.replace(
        "default_filters: {attrib_window: '7d'}", "default_filters: {game_id: 'G0001'}", 1)),
]


def run(path, kind):
    flag = "--tables" if kind == "tables" else "--metrics"
    p = subprocess.run([sys.executable, "semantic/loader.py", flag, str(path)],
                       cwd=ROOT, capture_output=True, text=True)
    return p.returncode, p.stdout + p.stderr


def main():
    ok = fail = 0
    groups = [(SRC_T, "tables", TABLE_CASES), (SRC_M, "metrics", METRIC_CASES)]
    for src, kind, cases in groups:
        base = src.read_text(encoding="utf-8")
        for name, mutate in cases:
            mutated = mutate(base)
            if mutated == base:
                print(f"⚠ {name}：变异未生效，用例无效")
                fail += 1
                continue
            with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False,
                                             encoding="utf-8") as f:
                f.write(mutated)
                tmp = Path(f.name)
            code, out = run(tmp, kind)
            tmp.unlink(missing_ok=True)
            caught = code != 0
            print(f"{'OK ' if caught else 'FAIL'} {name}：退出码 {code}，"
                  f"{'已拦下' if caught else '竟然通过了（校验有漏洞）'}")
            ok += caught
            fail += (not caught)

        code, out = run(src, kind)
        good = code == 0
        print(f"{'OK ' if good else 'FAIL'} 原始 {src.name}：退出码 {code}，"
              f"{'正常通过' if good else '正常文件被误判'}")
        ok += good
        fail += (not good)

    print(f"\n{ok} / {ok + fail} 通过")
    return 0 if fail == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
