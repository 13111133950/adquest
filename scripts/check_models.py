#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""四角色模型配置校验（config/models.yaml）。

只写文档不做校验，等于把「生成和裁判用同一个模型」这种致命配置留成口头约定。
本脚本把三条纪律变成可执行断言：

  1. 四个角色必须齐全：sql_generation / embedding / eval_generation / judging
  2. 裁判必须与生成侧异族，且主副裁互不同族（防 self-preference bias）
  3. 每个角色必须带 gates 阈值；embedding 必须声明重建索引规则
  4. **升级档必须声明 requires_approval: true**（调 Max 前必须拿到用户确认）

任一条不满足即退出码 1。

附加：--selftest 故意改坏配置，验证校验器不是摆设（5 类错误必须全部拦下）。
"""

import argparse
import copy
import sys
import tempfile
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
CFG = ROOT / "config" / "models.yaml"

REQUIRED_ROLES = ["sql_generation", "embedding", "eval_generation", "judging"]


def check(cfg):
    """返回错误列表，空表示通过。"""
    errs = []
    roles = cfg.get("roles") or {}

    missing = [r for r in REQUIRED_ROLES if r not in roles]
    if missing:
        errs.append(f"缺角色: {missing}")
        return errs  # 后面依赖角色存在，直接返回

    # --- 纪律 1：生效模型必须写清 family，否则异族检查无从判断 ---
    for r in REQUIRED_ROLES:
        for slot in ("primary", "secondary", "escalate"):
            m = roles[r].get(slot)
            if isinstance(m, dict) and not m.get("family"):
                errs.append(f"{r}.{slot} 未声明 family，无法校验同族冲突")

    # --- 纪律 2：裁判异族 ---
    gen_family = roles["sql_generation"].get("primary", {}).get("family")
    judging = roles["judging"]
    jp = judging.get("primary", {}).get("family")
    js = judging.get("secondary", {}).get("family")

    if jp and jp == gen_family:
        errs.append(f"裁判主模型与生成同族（{jp}）→ self-preference bias")
    if jp and js and jp == js:
        errs.append(f"主副裁同族（{jp}）→ 双裁无交叉校验意义")

    # 评测集生成侧与生成侧同族同样会「自产自证」
    eg = roles["eval_generation"].get("primary", {}).get("family")
    if eg and eg == gen_family:
        errs.append(f"评测集生成与生成侧同族（{eg}）→ 出题先天适配被测模型")

    # --- 纪律 3：门禁阈值与 embedding 重建规则 ---
    for r in REQUIRED_ROLES:
        if not roles[r].get("gates"):
            errs.append(f"{r} 缺 gates 阈值")

    rules = roles["embedding"].get("rules") or []
    if "reindex_required_on_model_change" not in rules:
        errs.append("embedding 缺 reindex_required_on_model_change 规则")
    if "no_mixed_vectors" not in rules:
        errs.append("embedding 缺 no_mixed_vectors 规则")

    jrules = judging.get("rules") or []
    if "swap_order_required" not in jrules:
        errs.append("judging 缺 swap_order_required 规则（位置偏差不可省）")

    # --- 纪律 4：升级档必须人工确认（用户 2026-12-13 定的红线）---
    if not (cfg.get("policies") or {}).get("escalation_requires_user_approval"):
        errs.append("policies 缺 escalation_requires_user_approval：Max 调用必须经用户确认")
    esc = roles["sql_generation"].get("escalate")
    if isinstance(esc, dict) and not esc.get("requires_approval"):
        errs.append("sql_generation.escalate 未声明 requires_approval: true（不得静默升级）")

    return errs


def report(cfg):
    roles = cfg["roles"]
    print("角色              模型                        单价(入/出)        门禁")
    print("-" * 78)
    for r in REQUIRED_ROLES:
        m = roles[r].get("primary", {})
        price = (
            f"{m.get('input', '-')}/{m.get('output', '-')}"
            if "output" in m
            else f"{m.get('input', '-')}/- (dim {m.get('dim', '-')})"
        )
        gates = ", ".join(f"{k}={v}" for k, v in roles[r].get("gates", {}).items())
        print(f"{r:<17} {m.get('model', '-'):<28} {price:<18} {gates}")

    esc = roles["sql_generation"].get("escalate") or {}
    if esc:
        approval = "需用户确认 ✅" if esc.get("requires_approval") else "未声明确认 ❌"
        print(f"{'  └ escalate':<17} {esc.get('model', '-'):<28} "
              f"{str(esc.get('input')) + '/' + str(esc.get('output')):<18} {approval}")


def selftest(cfg):
    """4 类破坏性变异，每一种都必须被 check() 抓到。"""
    cases = []

    def mutate(fn):
        c = copy.deepcopy(cfg)
        fn(c)
        return c

    cases.append((
        "删掉 embedding 角色",
        mutate(lambda c: c["roles"].pop("embedding")),
    ))
    cases.append((
        "裁判改成与生成同族（qwen）",
        mutate(lambda c: c["roles"]["judging"]["primary"].update({"model": "qwen4-max", "family": "qwen"})),
    ))
    cases.append((
        "主副裁同族",
        mutate(lambda c: c["roles"]["judging"]["secondary"].update({"model": "deepseek-v4-flash", "family": "deepseek"})),
    ))
    cases.append((
        "删掉 swap_order_required",
        mutate(lambda c: c["roles"]["judging"]["rules"].remove("swap_order_required")),
    ))
    cases.append((
        "升级档漏掉 requires_approval",
        mutate(lambda c: c["roles"]["sql_generation"]["escalate"].pop("requires_approval")),
    ))

    ok = 0
    for name, broken in cases:
        errs = check(broken)
        caught = bool(errs)
        print(f"{'OK  ' if caught else 'FAIL'} {name}：{'已拦下 → ' + errs[0] if caught else '竟然通过（校验有漏洞）'}")
        ok += caught

    good = not check(cfg)
    print(f"{'OK  ' if good else 'FAIL'} 原始配置：{'正常通过' if good else '正常配置被误判 → ' + str(check(cfg))}")
    ok += good
    print(f"\n{ok} / {len(cases) + 1} 通过")
    return 0 if ok == len(cases) + 1 else 1


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=str(CFG))
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args()

    path = Path(args.config)
    cfg = yaml.safe_load(path.read_text(encoding="utf-8"))

    if args.selftest:
        return selftest(cfg)

    errs = check(cfg)
    if errs:
        print("FAIL 模型配置不合规：")
        for e in errs:
            print("  -", e)
        return 1

    report(cfg)
    print("\nPASS 四角色齐全、裁判异族、门禁阈值与 embedding 重建规则齐全")
    return 0


if __name__ == "__main__":
    sys.exit(main())
