#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""忠实度裁判的离线自测（不联网、不花钱）。

守十一件事：
  1. 裁判从 models.yaml 读两名、异族、且不得与生成侧同族（同族直接抛 JudgeError）
  2. 换序只换材料先后，问题/回答/证据正文一字不少
  3. 回复解析：JSON / 纯文本 / 解析不清（None，不算通过）
  4. 双裁 × 换序：翻转要记录且不算通过；双裁都过才算忠实
  5. Cohen's kappa 与汇总口径（翻转率分母是「裁判×条目」）
  6. kappa 退化时 AC1 / 一致率要能读（人工 8/8 全判忠实踩到）
  7. 随机样本的比例必须带 Wilson 区间（15/15 也不能说「零错误」）
  8. 随机抽样可复现（固定 seed）、不看 AI 结论、剔除调用失败
  9. kappa 退化的两个方向都要点名（单边 kappa=0 / 双边 1.0 无区分度）
 10. 两裁 kappa 的 0/0 能被识别（子集全 True/True 必须标退化）
 11. 区分度面板：注入真的造出负例，且不顺手改坏别的（对照一字不动 / 编号重映射 / 只在忠实池里选 /
     同话题错数字只动一个数字、不碰引用与版本号、新数字若在证据里出现过就跳过）

用法：uv run python eval/test_kb_judge.py
"""

from __future__ import annotations

import json
import random
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from adquest.kb.judge import (  # noqa: E402
    ORDERS, SYSTEM_PROMPT, JudgeError, agreement, build_messages, cohen_kappa, gwet_ac1,
    is_scored, judge_answer, load_judges, parse_reply, summarize_judgments, wilson_ci,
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
chk("主裁是 sensenova-6.8-flash-lite（商汤 SenseNova）", js[0]["model"] == "sensenova-6.8-flash-lite", js[0]["model"])
chk("副裁是 ZHIPU/GLM-5.3-Flash（百炼官方）", js[1]["model"] == "ZHIPU/GLM-5.3-Flash", js[1]["model"])
chk("两裁端点分开（主裁商汤 / 副裁百炼）",
    js[0]["provider"] == "sensenova" and js[1]["provider"] != "sensenova",
    str([j["provider"] for j in js]))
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

# 生成时上下文（今天 + 程序裁决）：两序都带、位置固定在问题之后，不参与换序
ctx = "今天日期：2026-12-18\n【程序裁决 · 归因窗口（version）】\n- 裁决：现行版为 v1.0"
c1 = build_messages("归因窗口几天", sents, evs, order="evidence_first", context=ctx)[1]["content"]
c2 = build_messages("归因窗口几天", sents, evs, order="answer_first", context=ctx)[1]["content"]
chk("生成时上下文两序都带，且不参与换序",
    "今天日期：2026-12-18" in c1 and "今天日期：2026-12-18" in c2
    and c1.index("程序裁决") < c1.index("## 证据原文") < c1.index("回答（按句编号）")
    and c2.index("程序裁决") < c2.index("回答（按句编号）") < c2.index("## 证据原文"), c1[:60])
chk("不传上下文时不出现该块（不改变旧行为）", "运行环境与程序裁决" not in m1)
# 只把材料给裁判、不说「它也算依据」→ 裁判仍按「证据原文里没有」判不忠实（实测主裁这样判过）
chk("系统提示词写明裁决块与证据同等效力", "效力相同" in SYSTEM_PROMPT, SYSTEM_PROMPT[:60])
chk("系统提示词仍限定：具体规则须出自证据原文", "仍必须出自证据原文" in SYSTEM_PROMPT)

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
    len(calls) == 4 and {c[0] for c in calls} == {j["model"] for j in js}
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
    if "glm" in judge["model"].lower():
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

# 口径：API 调用失败按「未定论」剔除分母，不算不忠实（2026-12-18 用户拍板）
s1 = summarize_judgments([
    {"faithful": True, "flip": False, "judges": [{"verdict": True, "flipped": False},
                                                 {"verdict": True, "flipped": False}]},
    {"faithful": False, "flip": False, "errors": ["HTTP 429"],
     "judges": [{"verdict": None, "flipped": False}, {"verdict": True, "flipped": False}]},
])
chk("调用失败剔除分母：忠实率按 1/1 而非 1/2",
    s1["n_scored"] == 1 and s1["n_failed"] == 1 and s1["faithful_rate"] == 1.0, str(s1))
chk("同时给出从严口径（失败计入不忠实）0.5", s1["faithful_rate_all"] == 0.5, str(s1))
s2 = summarize_judgments([
    {"faithful": False, "flip": True, "judges": [{"verdict": None, "flipped": True},
                                                 {"verdict": True, "flipped": False}]},
])
chk("换序翻面是有效测量，不许当缺失剔除",
    s2["n_scored"] == 1 and s2["n_failed"] == 0 and s2["faithful_rate"] == 0.0, str(s2))
s3 = summarize_judgments([
    {"faithful": False, "flip": False, "errors": ["EmptyContent"],
     "judges": [{"verdict": False, "flipped": False}, {"verdict": None, "flipped": False}]},
])
chk("有裁判明确判不忠实 + 另一裁报错 → 仍计入分母",
    s3["n_scored"] == 1 and s3["faithful_rate"] == 0.0, str(s3))

# ---------- 6. 人工抽检表与裁判上下文（2026-12-18 的回归） ----------
sys.path.insert(0, str(ROOT / "eval"))
import kb_judge as K  # noqa: E402

# 证据必须带 doc_id：缺了它 `arbitrate()` 认不出文档，程序裁决文本恒为空
# （真实踩过：补上下文那一步只补了个日期，82 条全是「今天日期：…」一行）
by_id = {
    "d1#p1": {"chunk_id": "d1#p1", "doc_id": "policy-attribution-001", "level": "parent",
              "title": "归因", "anchor": "跨期", "version": "v1.0",
              "effective_from": "2026-08-01", "effective_to": "2026-12-31",
              "authority": "业务文档", "text": "普通投放窗口 7 天。"},
    "d1#c1": {"chunk_id": "d1#c1", "doc_id": "policy-attribution-001", "level": "child",
              "parent_id": "d1#p1", "title": "归因", "anchor": "跨期"},
}
evs = K._evidence_for(["d1#c1"], by_id)
chk("证据带 doc_id 且子块命中回父块正文",
    evs and evs[0]["doc_id"] == "policy-attribution-001" and evs[0]["chunk_id"] == "d1#p1",
    str(evs[:1]))

ev2 = {"doc_id": "policy-attribution-002", "chunk_id": "d2#p1",
       "title": "归因（2027 修订版）", "anchor": "", "version": "v2.0",
       "effective_from": "2027-01-01", "effective_to": "",
       "authority": "数据治理委员会", "supersedes": ["policy-attribution-001"],
       "text": "窗口统一 30 天。"}
ctx = K._context_for(evs + [ev2], "2026-12-18", {})
chk("上下文以今天日期开头", ctx.startswith("今天日期：2026-12-18"), ctx[:30])
chk("上下文含程序裁决文本（版本冲突 → 未生效）",
    "程序裁决" in ctx and "未生效" in ctx, ctx[:120])
chk("单文档不凭空造冲突", K._context_for(evs, "2026-12-18", {}) == "今天日期：2026-12-18")

# 引用编号必须还原成生成时的原始 n：`verify()` 丢掉 n 后评测侧按 enumerate 重编，
# 回答里的 [4] 就会对上不存在的 [E4]（真实踩过：82 条里 41 条跳号，占一半）
chk("还原跳号引用编号：回答 [1][2][4] + 3 条引用 → [1,2,4]",
    K._cite_ns("结论：每天 2 次[1]。依据[2]。另见[4]。", 3) == [1, 2, 4])
chk("编号个数与引用数对不上 → 退回连续编号",
    K._cite_ns("没有引用的一版回答。", 2) == [1, 2])

by_id2 = dict(by_id)
by_id2["d1#c2"] = {"chunk_id": "d1#c2", "doc_id": "policy-attribution-001", "level": "child",
                   "parent_id": "d1#p1", "title": "归因", "anchor": "跨期"}
ev_dup = K._evidence_for(["d1#c1", "d1#c2"], by_id2, [3, 4])
chk("同一父块被两个 n 命中 → 合成一条证据但保留两个编号",
    len(ev_dup) == 1 and ev_dup[0]["n"] == [3, 4], str(ev_dup))

m_idx = K._cite_idx_map(["d1#c1", "d1#c2"], by_id2, [3, 4])
chk("标注表的 [n] → 证据块 用原始编号", m_idx == {"d1#p1": [3, 4]}, str(m_idx))

msgs = build_messages("Q", ["结论[4]。"], [dict(ev_dup[0], n=[4])], order="evidence_first")
chk("裁判证据块标号用原始 n（[E4] 而不是重编的 [E1]）", "[E4]" in msgs[1]["content"],
    msgs[1]["content"][-200:])
chk("证据没带 n 时退回连续编号", "[E1]" in build_messages("Q", ["s"], [{"text": "t"}])[1]["content"])
chk("系统提示词说明 [n] 跳号不算不被支持",
    "跳号" in SYSTEM_PROMPT and "没带序号" in SYSTEM_PROMPT)


rows82 = ([{"q": f"f{i}", "type": "fact", "faithful": i >= 10} for i in range(58)]
          + [{"q": f"m{i}", "type": "multihop", "faithful": i >= 4} for i in range(17)]
          + [{"q": f"c{i}", "type": "conflict", "faithful": i >= 3} for i in range(7)])
picked = K._stratified_pick(rows82, 8)
chk("分层抽样 8 条覆盖三型",
    {r["type"] for r in picked} == {"fact", "multihop", "conflict"},
    str(sorted({r["type"] for r in picked})))
chk("分层抽样必含不忠实（否则 kappa 退化）", any(not r["faithful"] for r in picked))
chk("分层抽样确定性：同数据同结果",
    [r["q"] for r in K._stratified_pick(rows82, 8)] == [r["q"] for r in picked])

rows_dec = ([{"q": f"g{i}", "type": "fact", "faithful": True, "flip": False} for i in range(8)]
            + [{"q": "flip1", "type": "fact", "faithful": False, "flip": True},
               {"q": "dec1", "type": "fact", "faithful": False, "flip": False}])
chk("不忠实层优先抽「两裁都说 False」，翻转条目排后",
    any(r["q"] == "dec1" for r in K._stratified_pick(rows_dec, 2)),
    str([r["q"] for r in K._stratified_pick(rows_dec, 2)]))

rows_fail = ([{"q": f"k{i}", "type": "fact", "faithful": True, "flip": False} for i in range(8)]
             + [{"q": "err1", "type": "fact", "faithful": False, "flip": True,
                 "errors": ["TimeoutError"], "judges": [{"verdict": None}]}])
chk("调用失败的题不进人工抽检（没有 AI 结论可校准）",
    all(r["q"] != "err1" for r in K._stratified_pick(rows_fail, 2)))
chk("is_scored：有裁判明确判 False → 计入（哪怕另一裁报错）",
    is_scored({"faithful": False, "errors": ["TimeoutError"],
               "judges": [{"verdict": False}, {"verdict": None}]}))
chk("is_scored：只有超时、无任何 False 裁决 → 剔除",
    not is_scored({"faithful": False, "errors": ["TimeoutError"],
                   "judges": [{"verdict": None}, {"verdict": None}]}))

cl = K._claim_lines("结论：窗口 30 天[1]。\n\n依据：\n- 窗口 30 天[1][2]。\n- 不重算历史[2]。")
chk("句子切分丢掉纯标签行与列表符号",
    cl == ["结论：窗口 30 天[1]。", "窗口 30 天[1][2]。", "不重算历史[2]。"], str(cl))

import tempfile  # noqa: E402

import yaml as _yaml  # noqa: E402

with tempfile.TemporaryDirectory() as td:
    hp, op = Path(td) / "h.yaml", Path(td) / "o.json"
    hp.write_text(_yaml.safe_dump({"items": [{
        "q": "Q1", "ai_primary": True, "ai_secondary": True, "ai_faithful": True,
        "human_faithful": "false", "human_note": "2 句无依据"}]}, allow_unicode=True), encoding="utf-8")
    op.write_text(json.dumps({"rows": [{"q": "Q1", "faithful": False, "flip": False,
                                        "judges": [{"verdict": True}, {"verdict": False}]}]}),
                  encoding="utf-8")
    rr = K._refresh_ai(hp, op)
    d0 = _yaml.safe_load(hp.read_text(encoding="utf-8"))["items"][0]
    chk("刷新 AI 标签不动人工标注",
        d0["human_faithful"] == "false" and d0["ai_faithful"] is False
        and d0["ai_secondary"] is False and rr["changed"] == 1, str(d0))

# ---------- 6. kappa 退化时 AC1 要能读（2026-12-19 人工 8 条全判忠实踩到）----------
# 人工 8/8 全 True、AI 6/8 True：po=0.75，但 pe 由边际算出来也正好 0.75 → kappa 恒 0。
# 这是 Feinstein & Cicchetti 的悖论，不是「完全分歧」，所以必须并列 AC1 与一致率。
h_all_true = [True] * 8
ai_6of8 = [True] * 6 + [False] * 2
chk("退化边际：kappa=0 但一致率 0.75（不是完全分歧）",
    cohen_kappa(h_all_true, ai_6of8) == 0.0 and agreement(h_all_true, ai_6of8) == 0.75,
    f"kappa={cohen_kappa(h_all_true, ai_6of8)} agree={agreement(h_all_true, ai_6of8)}")
chk("退化边际：AC1=0.68，能读出真实一致水平",
    gwet_ac1(h_all_true, ai_6of8) == 0.68, str(gwet_ac1(h_all_true, ai_6of8)))
chk("非退化样本上 kappa 与 AC1 同向（人工 T,T,F,F vs AI T,F,F,F）",
    cohen_kappa([1, 1, 0, 0], [1, 0, 0, 0]) == 0.5 and gwet_ac1([1, 1, 0, 0], [1, 0, 0, 0]) == 0.5294,
    f"{cohen_kappa([1, 1, 0, 0], [1, 0, 0, 0])} / {gwet_ac1([1, 1, 0, 0], [1, 0, 0, 0])}")
chk("全一致时 kappa 与 AC1 都是 1.0",
    cohen_kappa([True, True], [True, True]) == 1.0 and gwet_ac1([True, True], [True, True]) == 1.0)
chk("空样本 / 长度不等 → None（不给伪分数）",
    gwet_ac1([], []) is None and agreement([True], []) is None)

# ---------- 7. 随机抽样的比例必须带 Wilson 区间（2026-12-19 加）----------
# 正态近似在 p=1 时标准误为 0，区间退化成 [1,1]，等于宣称「总体不可能有不忠实」。
# 15 条全忠实时 Wilson 给 [0.796, 1.000]——不忠实率上界 20%，这才是样本能说的话。
ci15 = wilson_ci(15, 15)
chk("15/15 全忠实：区间上界 1.0、下界 0.796（不是 [1,1]）",
    ci15 == (0.7961, 1.0), str(ci15))
ci0 = wilson_ci(0, 15)
chk("0/15 全不忠实：区间对称 [0, 0.204]", ci0 == (0.0, 0.2039), str(ci0))
chk("Wilson 区间随 k 单调右移", wilson_ci(3, 15)[0] < wilson_ci(9, 15)[0] < wilson_ci(14, 15)[0])
chk("k 与 n-k 对称（区间关于 0.5 镜像）",
    abs((wilson_ci(4, 15)[0] + wilson_ci(11, 15)[1]) - 1.0) < 0.002,
    f"{wilson_ci(4, 15)} / {wilson_ci(11, 15)}")
chk("n=0 或 k 越界 → None（不给伪区间）",
    wilson_ci(0, 0) is None and wilson_ci(16, 15) is None and wilson_ci(-1, 15) is None)

# ---------- 8. 随机抽样：可复现、不看 AI 结论、不重复 ----------
pool = ([{"q": f"q{i}", "type": "fact", "faithful": True, "judges": [{"verdict": True}]}
         for i in range(60)]
        + [{"q": f"bad{i}", "type": "fact", "faithful": False, "judges": [{"verdict": False}]}
           for i in range(20)]
        + [{"q": "err1", "type": "fact", "faithful": False, "errors": ["TimeoutError"],
            "judges": [{"verdict": None}]}])
r15 = K._random_pick(pool, 15, seed=20261219)
chk("同一 seed 抽出同一批（抽样可复现，别人能核）",
    [r["q"] for r in r15] == [r["q"] for r in K._random_pick(pool, 15, seed=20261219)])
chk("不同 seed 抽出不同批", [r["q"] for r in r15] != [r["q"] for r in K._random_pick(pool, 15, seed=7)])
chk("随机抽样不重复、条数对", len({r["q"] for r in r15}) == len(r15) == 15)
chk("随机抽样剔除调用失败的题", all(r["q"] != "err1" for r in r15))
# 不写成「一定抽不到负例」——那是概率断言，换个数就翻。这里直接对齐算法：
# 结果必须等于「排序后池子 + 固定 seed 的 sample」，证明它**没走**分层逻辑。
_alg = random.Random(20261219).sample(sorted([r for r in pool if r["q"] != "err1"],
                                             key=lambda r: str(r["q"])), 15)
chk("随机抽样就是 SRS（等于 Random(seed).sample），没混进分层逻辑",
    [r["q"] for r in r15] == [r["q"] for r in _alg])
chk("池子不够时全给、不报错", len(K._random_pick(pool[:5], 15, seed=1)) == 5)

# ---------- 9. kappa 退化的两种方向都要点名（不然 1.0 会被当成校准通过） ----------
# 双边退化：人工与 AI 都全判同一个值 → kappa=AC1=一致率=1.0，但没有反例可分。
_n_both_true = K.degen_note({"kappa": 1.0, "ac1": 1.0, "agree": 1.0,
                             "human_rate": 1.0, "ai_rate": 1.0})
chk("双边退化（全判忠实）要点名「没有区分度」",
    bool(_n_both_true) and "没有区分度" in _n_both_true, str(_n_both_true))
_n_both_false = K.degen_note({"kappa": 1.0, "ac1": 1.0, "agree": 1.0,
                              "human_rate": 0.0, "ai_rate": 0.0})
chk("双边退化（全判不忠实）同样是退化，不能因为 agree=1.0 就闭嘴",
    bool(_n_both_false) and "双方边际" in _n_both_false, str(_n_both_false))
# 单边退化：人工全 True、AI 混判 → kappa=0 但一致率 0.75，两种提示不能串台。
_n_one_side = K.degen_note({"kappa": 0.0, "ac1": 0.68, "agree": 0.75,
                            "human_rate": 1.0, "ai_rate": 0.75})
chk("单边退化报「kappa 不可读，看 AC1」，不误报成双边",
    bool(_n_one_side) and "AC1" in _n_one_side and "双方边际" not in _n_one_side,
    str(_n_one_side))
chk("有区分度（两边都有正反例）→ 不提示，别制造噪音",
    K.degen_note({"kappa": 0.82, "ac1": 0.9, "agree": 0.95,
                  "human_rate": 0.8, "ai_rate": 0.75}) is None)
chk("未标注（agree 为 None）→ 不提示", K.degen_note({"n_labeled": 0, "agree": None}) is None)

# ---------- 10. 两裁 kappa 也要能识别「0/0」（2026-12-19 发现） ----------
# kappa 只在「两裁都给了定论」的子集上算，翻面的条目 verdict=None 被排除；
# 于是很容易得到全是 True/True 的子集：pe=1 → 数学上是 0/0 → 代码退化分支返回 1.0。
# 那个 1.0 必须能被下游识别出来，否则「kappa 1.0」会被当成「两裁互相印证」。
def _krow(v_prim, v_sec, faithful):
    return {"faithful": faithful, "errors": [],
            "judges": [{"verdict": v_prim, "flipped": False},
                       {"verdict": v_sec, "flipped": False}]}

_all_true = K.summarize_judgments([_krow(True, True, True) for _ in range(3)])
chk("子集全 True/True → kappa 名义 1.0，但必须标 kappa_degenerate",
    _all_true["kappa"] == 1.0 and _all_true["kappa_degenerate"] is True,
    f"kappa={_all_true['kappa']} pos={_all_true['kappa_pos']} n={_all_true['kappa_n']}")
_mixed = K.summarize_judgments([_krow(True, True, True) for _ in range(3)]
                               + [_krow(False, False, False)])
chk("子集里有反例 → 不标退化（否则「没退化」这件事永远测不出来）",
    _mixed["kappa_degenerate"] is False and _mixed["kappa_pos"] == 3
    and _mixed["kappa"] == 1.0,
    f"kappa={_mixed['kappa']} pos={_mixed['kappa_pos']}")
chk("全部翻面（两裁 verdict 都 None）→ 子集为空，不谎报 kappa",
    K.summarize_judgments([{"faithful": False, "errors": [],
                            "judges": [{"verdict": None, "flipped": True},
                                       {"verdict": None, "flipped": True}]}])["kappa"] is None)

# ---------- 11. 区分度面板：注入必须真的造出负例，且不能顺手改坏别的 ----------
# 这一组守的是「造负例的手段本身」：注入错了，测出来的敏感度是假的，
# 而假敏感度会被拿来替主判集那个退化的 kappa 背书——那是把新指标也做成自证。
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "eval"))
import kb_judge_panel as P  # noqa: E402

_T = ("结论：按跨期归属规则，激活发生在哪一天就算给哪一天 [1]。\n\n"
      "依据：\n- policy-attribution-001 v1.0 明确规定：激活归 1 月 [1]。\n"
      "- 归因窗口按投放类型分档：普通 7 天、深链 30 天 [2]。")
_D = ("结论：超投要按分配额追责 [3]。\n\n"
      "依据：\n- 超投幅度在千分之三以内视为正常波动，不追责 [3]。\n"
      "- 超过千分之三的部分要扣减下月预算 [4][4]。")
_row = {"q": "q1", "text": _T, "cites": ["a#1", "b#1"], "gold": ["a#1"], "faithful": True,
        "judges": [{"verdict": True, "flipped": False}, {"verdict": True, "flipped": False}]}
_don = {"q": "q2", "text": _D, "cites": ["c#1"], "gold": ["c#1"], "faithful": True}

_c = P.inject(_row, {}, "control")
chk("对照臂：文本一字不动（动了就不是对照）", _c["text"] == _T and _c["truth"] is True)

_e = P.inject(_row, {}, "easy", variant=1)
chk("明显负例：原答案完整保留、只在末尾追加",
    _e["text"].startswith(_T.rstrip("\n")) and _e["truth"] is False)
chk("明显负例：追加句**不带任何 [n]**（带编号就变成「引用错配」，那是另一臂）",
    not re.search(r"\[\d+\]", P.EASY_VARIANTS[1]))
chk("明显负例：五条变体互不相同（否则测的是「认不认得这句话」）",
    len(set(P.EASY_VARIANTS)) == len(P.EASY_VARIANTS))

_h = P.inject(_row, _don, "hard")
_h_lines = _h["text"].split("\n")
chk("隐蔽负例：只换掉**最后一条**依据，前面几条原样留着",
    _h_lines[0] == _T.split("\n")[0] and _h_lines[3] == _T.split("\n")[3])
chk("隐蔽负例：换进来的是 donor 的末条依据（去掉编号后逐字相同）",
    re.sub(r"\[\d+\]", "", _h_lines[-1]).strip()
    == re.sub(r"\[\d+\]", "", P._last_bullet(_D)).strip())
chk("隐蔽负例：编号重映射到 [1]（目标答案里真实存在的编号），不制造「引用不存在证据」",
    "[1]" in _h_lines[-1] and "[3]" not in _h_lines[-1] and "[4]" not in _h_lines[-1])
chk("隐蔽负例：连写的 [1][1] 要合并，别让裁判因为格式怪而判不忠实",
    "[1][1]" not in P._renum("[4][4]", 1) and P._renum("[4][4]", 1) == "[1]")
chk("隐蔽负例：真标签是不忠实", _h["truth"] is False)

# 数字负例（hard2）：同话题、同引用、同句式，只把一个数字 +1。
# 这是四臂里最接近真实事故的一臂——真实失分常常是「数字记错」而不是「引错文档」。
_T2 = ("结论：归因窗口 7 天 [1]。\n\n"
       "依据：\n- 归因窗口按投放类型分档：普通 7 天 [1]。\n"
       "- 该流程文档版本为 v1.3，自 2026-11-15 生效 [2]。")
_row2 = {"q": "q3", "text": _T2, "cites": ["a#1"], "gold": ["a#1"], "faithful": True,
         "judges": []}
_n = P.inject(_row2, {}, "hard2")
chk("数字负例：除数字外逐字相同（动了一个字就不止是「数字错」这一种缺陷）",
    re.sub(r"\d", "", _n["text"]) == re.sub(r"\d", "", _T2))
chk("数字负例：7 天 → 8 天（改的是带量词的业务事实，不是版本号）",
    "普通 8 天" in _n["text"] and "普通 7 天" not in _n["text"])
chk("数字负例：不碰版本号与日期（v1.3 / 2026-11-15 原样留着）",
    "v1.3" in _n["text"] and "2026-11-15" in _n["text"])
chk("数字负例：引用编号一个都不许动（改了就是「引用不存在的证据」，那是另一臂）",
    "[1]" in _n["text"] and "[2]" in _n["text"] and "[8]" not in _n["text"])
chk("数字负例：真标签是不忠实", _n["truth"] is False)
_guard = P._bump("普通 7 天 [1]。", "窗口为 8 天")
chk("数字负例：新数字在被引证据里出现过就跳过（否则「负例」可能真的被支持）", _guard is None)
try:
    P.inject({"q": "x", "text": "结论：好 [1]。\n\n依据：\n- v1.3 生效 [1]。",
              "cites": [], "gold": [], "faithful": True}, {}, "hard2")
    _refused = False
except ValueError:
    _refused = True
chk("数字负例：改不动就抛错换一条，不许硬造", _refused)

_pool = [{"q": f"q{i}", "text": _T, "cites": ["a#1"], "gold": [f"doc{i}#1"],
          "faithful": True, "judges": []} for i in range(40)]
_pool.append({"q": "bad", "text": _T, "cites": ["a#1"], "gold": ["x#1"],
              "faithful": False, "judges": []})  # 本来就不忠实的，不许进面板
_p1 = P.build_panel(_pool, 10, 5, 5, 5, seed=7)
_p2 = P.build_panel(_pool, 10, 5, 5, 5, seed=7)
chk("面板：四臂数量对（10/5/5/5）、同 seed 可复现",
    [i["arm"] for i in _p1].count("control") == 10
    and [i["arm"] for i in _p1].count("easy") == 5
    and [i["arm"] for i in _p1].count("hard") == 5
    and [i["arm"] for i in _p1].count("hard2") == 5
    and [i["q"] + i["arm"] for i in _p1] == [i["q"] + i["arm"] for i in _p2])
chk("面板：已知不忠实的条目绝不进面板（否则真标签分不清是注入的还是本来就坏）",
    "bad" not in [i["q"] for i in _p1])
chk("面板：对照臂全是原文（真标签=忠实）",
    all(i["text"] == _T for i in _p1 if i["arm"] == "control"))


def _prow(arm, faithful, truth, v0, v1):
    return {"arm": arm, "faithful": faithful, "truth": truth, "flipped": False, "errors": [],
            "judges": [{"verdict": v0, "flipped": False}, {"verdict": v1, "flipped": False}]}


_sc = P.score([
    _prow("control", True, True, True, True), _prow("control", False, True, False, True),
    _prow("easy", False, False, False, False), _prow("easy", True, False, True, True),
    _prow("hard", False, False, False, None),
    _prow("hard2", True, False, True, True),     # 数字改了但两裁都判忠实 → 没抓到
    _prow("hard2", False, False, False, False),
])
chk("打分：特异度 = 对照里判对的条数（1/2，误判 1 条必须扣）",
    _sc["specificity"] == (1, 2))
chk("打分：敏感度 = 注入臂里判不忠实的条数（easy 1/2、hard 1/1、hard2 1/2）",
    _sc["sensitivity_easy"] == (1, 2) and _sc["sensitivity_hard"] == (1, 1)
    and _sc["sensitivity_hard2"] == (1, 2))
chk("打分：单裁抓取只认「两条序都判不忠实」（verdict 为 None 的不算抓到）",
    _sc["secondary_catch"]["hard"] == (0, 1) and _sc["primary_catch"]["hard"] == (1, 1))

print(f"\n{'PASS' if fail == 0 else 'FAIL'} · {ok}/{ok + fail} 项通过")
sys.exit(0 if fail == 0 else 1)
