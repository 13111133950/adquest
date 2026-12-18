#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""忠实度裁判的离线自测（不联网、不花钱）。

守五件事：
  1. 裁判从 models.yaml 读两名、异族、且不得与生成侧同族（同族直接抛 JudgeError）
  2. 换序只换材料先后，问题/回答/证据正文一字不少
  3. 回复解析：JSON / 纯文本 / 解析不清（None，不算通过）
  4. 双裁 × 换序：翻转要记录且不算通过；双裁都过才算忠实
  5. Cohen's kappa 与汇总口径（翻转率分母是「裁判×条目」）

用法：uv run python eval/test_kb_judge.py
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from adquest.kb.judge import (  # noqa: E402
    ORDERS, JudgeError, build_messages, cohen_kappa, judge_answer, load_judges,
    parse_reply, summarize_judgments,
)

ok = fail = 0


def chk(name: str, cond: bool, detail: str = "") -> None:
    global ok, fail
    ok += bool(cond)
    fail += (not cond)
    print(f"{'OK  ' if cond else 'FAIL'} {name}" + (f"  <- {detail}" if detail and not cond else ""))


# ---------- 1. 裁判配置 ----------
js = load_judges()
chk("两名裁判且异族", len(js) == 2 and len({j["family"] for j in js}) == 2,
    str([(j["model"], j["family"]) for j in js]))
chk("主裁是 deepseek-v4-pro", js[0]["model"] == "deepseek-v4-pro", js[0]["model"])
chk("副裁是 glm-5.3", js[1]["model"] == "glm-5.3", js[1]["model"])
chk("裁判无一与生成侧同族(qwen)", all(j["family"] != "qwen" for j in js))

# 同族配置必须被拒绝（临时文件，不碰真配置）
import tempfile  # noqa: E402

import yaml  # noqa: E402

with tempfile.TemporaryDirectory() as td:
    p = Path(td) / "models.yaml"
    p.write_text(yaml.safe_dump({
        "roles": {
            "sql_generation": {"primary": {"model": "q", "family": "qwen"}},
            "judging": {
                "primary": {"model": "d", "family": "deepseek"},
                "secondary": {"model": "glm", "family": "deepseek"},
            },
        }
    }), encoding="utf-8")
    try:
        load_judges(p)
        bad_same_family = False
    except JudgeError:
        bad_same_family = True
    chk("裁判同族配置被拒", bad_same_family)

    p.write_text(yaml.safe_dump({
        "roles": {
            "sql_generation": {"primary": {"model": "q", "family": "qwen"}},
            "judging": {
                "primary": {"model": "q2", "family": "qwen"},
                "secondary": {"model": "glm", "family": "glm"},
            },
        }
    }), encoding="utf-8")
    try:
        load_judges(p)
        bad_gen_same = False
    except JudgeError:
        bad_gen_same = True
    chk("裁判与生成侧同族被拒", bad_gen_same)

# ---------- 2. 换序 prompt ----------
sents = ["归因窗口为 30 天[1]。", "历史数据必须重刷[2]。"]
evs = [{"title": "归因政策", "anchor": "政策 > 窗口", "text": "统一为 30 天，窗口变更须重刷历史。"}]
m1 = build_messages("归因窗口几天", sents, evs, order="evidence_first")[1]["content"]
m2 = build_messages("归因窗口几天", sents, evs, order="answer_first")[1]["content"]
chk("两种顺序都含问题/回答/证据",
    all(x in m1 and x in m2 for x in ("归因窗口几天", "[S1]", "[S2]", "[E1]", "统一为 30 天")))
chk("顺序确实不同：证据在前 vs 回答在前", m1 != m2 and m1.index("证据原文") < m1.index("回答（按句编号）")
    and m2.index("回答（按句编号）") < m2.index("证据原文"))

# ---------- 3. 回复解析 ----------
p = parse_reply('{"faithful": true, "unsupported": [], "reason": "全部有依据"}')
chk("JSON faithful=true", p["faithful"] is True and p["unsupported"] == [])
p = parse_reply('{"faithful": false, "unsupported": [2], "reason": "第2句无依据"}')
chk("JSON faithful=false 且记录句子号", p["faithful"] is False and p["unsupported"] == [2])
p = parse_reply('```json\n{"faithful": false, "unsupported": ["1", 3]}\n```')
chk("代码块 + 字符串编号也解析", p["faithful"] is False and p["unsupported"] == [1, 3])
p = parse_reply("不忠实：第二句证据里没有")
chk("纯文本否定", p["faithful"] is False)
p = parse_reply("这句是忠实于证据的")
chk("纯文本肯定", p["faithful"] is True)
p = parse_reply("嗯……我再想想")
chk("解析不清 → None（不算通过）", p["faithful"] is None)
p = parse_reply('{"unsupported": [1]}')
chk("只有 unsupported 也能判不忠实", p["faithful"] is False)
p = parse_reply('{"faithful": false, "unsupported": [7], "reason": "S7提到的版本号（v2.1')
chk("截断 JSON 也能按字段抽到 false/unsupported", p["faithful"] is False and p["unsupported"] == [7])
p = parse_reply('"faithful": false 其余无关')
chk("关键词兜底先认 false（不被 faithful 字样骗成 true）", p["faithful"] is False)
p = parse_reply('{"faithful": true, "unsupported": [2], "reason": "矛盾"}')
chk("faithful=true 但 unsupported 非空 → 判不忠实", p["faithful"] is False)

# ---------- 4. 双裁 × 换序 ----------
sentinels = {"evidence_first": '{"faithful": true, "unsupported": []}',
             "answer_first": '{"faithful": true, "unsupported": []}'}
calls: list[tuple[str, str]] = []


def stub_ask(judge, messages):
    # 通过正文顺序辨认本次是哪一序
    text = messages[1]["content"]
    order = "evidence_first" if text.index("证据原文") < text.index("回答（按句编号）") else "answer_first"
    calls.append((judge["model"], order))
    return sentinels[order]


r = judge_answer("归因窗口", "窗口是 30 天[1]。", evs, ask=stub_ask)
chk("双裁两序全过 → faithful", r["faithful"] is True and r["flip"] is False)
chk("每个裁判都判了两序（2×2=4 次调用）",
    len(calls) == 4 and {c[0] for c in calls} == {"deepseek-v4-pro", "glm-5.3"}
    and {c[1] for c in calls} == set(ORDERS), str(calls))

sentinels["evidence_first"] = '{"faithful": true, "unsupported": []}'
sentinels["answer_first"] = '{"faithful": false, "unsupported": [1], "reason": "无依据"}'
calls.clear()
r = judge_answer("归因窗口", "窗口是 30 天[1]。", evs, ask=stub_ask)
chk("同一裁判两序相反 → flip=True 且不算忠实", r["flip"] is True and r["faithful"] is False)
chk("翻转按裁判记两次（两裁都翻）", sum(1 for j in r["judges"] if j["flipped"]) == 2)

sentinels["evidence_first"] = '{"faithful": true, "unsupported": []}'
sentinels["answer_first"] = '{"faithful": true, "unsupported": []}'


def one_fail_ask(judge, messages):
    if judge["model"] == "glm-5.3":
        return '{"faithful": false, "unsupported": [1], "reason": "无依据"}'
    return '{"faithful": true, "unsupported": []}'


r = judge_answer("归因窗口", "窗口是 30 天[1]。", evs, ask=one_fail_ask)
chk("一裁过一裁不过 → 整体不忠实", r["faithful"] is False and r["flip"] is False)

# 异常不吞：记录 error 且不算通过
order_log = []


def boom_ask(judge, messages):
    order_log.append(1)
    raise RuntimeError("HTTP 500")


r = judge_answer("归因窗口", "窗口是 30 天[1]。", evs, ask=boom_ask)
chk("调用异常 → errors 记录、faithful=False", r["faithful"] is False and len(r["errors"]) == 4)

# ---------- 5. kappa 与汇总 ----------
chk("kappa 完全一致 = 1.0", cohen_kappa([True, False, True, False], [True, False, True, False]) == 1.0)
chk("kappa 完全相反 = -1.0", cohen_kappa([True, False], [False, True]) == -1.0)
k = cohen_kappa([True, True, False, False, True, False, True, True, False, False],
                [True, True, True, False, True, False, False, True, False, False])
chk("kappa 乱序在 (0,1) 且等于手算 0.6", abs(k - 0.6) < 1e-9, str(k))
chk("kappa 空样本 → None", cohen_kappa([], []) is None)

rows = [
    {"faithful": True, "flip": False, "judges": [
        {"flipped": False, "verdict": True}, {"flipped": False, "verdict": True}]},
    {"faithful": False, "flip": True, "judges": [
        {"flipped": True, "verdict": None}, {"flipped": False, "verdict": False}]},
]
s = summarize_judgments(rows)
chk("汇总：忠实率 0.5", s["faithful_rate"] == 0.5, str(s))
chk("汇总：翻转率分母是裁判×条目 1/4=0.25", s["flip_rate"] == 0.25, str(s))
chk("汇总：kappa 只在两裁都不 vague 的对上算", s["kappa_n"] == 1, str(s))
chk("空列表汇总不崩", summarize_judgments([])["n"] == 0)

print(f"\n{'PASS' if fail == 0 else 'FAIL'} · {ok}/{ok + fail} 项通过")
sys.exit(0 if fail == 0 else 1)
