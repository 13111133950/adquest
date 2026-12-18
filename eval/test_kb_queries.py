#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""知识库题集本身的门禁（项目二 知识库路径 · 阶段 7）。

为什么题集也要有断言：若 gold 指向不存在的块、或某类题悄悄少于 15 条、
或 source 标签漏写，Recall / 口径命中照常算出一个「看着挺好」的数，
但那个数测的不是系统能力。这把尺子先得自己是对的。

守七件事：
  1. 字段齐全：q / type / gold / acl / source；caliber 还要 metric
  2. 四类题每类 ≥15（事实 / 多跳 / 无答案 / 口径型[caliber+conflict]），总 60–200
  3. gold 全部存在、必须是**子块**（父块 #p 不可检索）、且 doc_id 与 chunk 一致
  4. 有答案类（fact/multihop/conflict）gold 非空；无答案类 gold 为空
  5. caliber 题的 metric 必须在 build/caliber.json 的 metrics 里
  6. 题面无重复；source ∈ {real, paraphrase, synthetic}，并如实打印 synthetic 占比
  7. acl 非空，且每个权限域在 config/roles.yaml 的并集里

用法：uv run python eval/test_kb_queries.py
"""

from __future__ import annotations

import json
import sys
from collections import Counter
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
QUERIES = ROOT / "eval" / "kb_queries.yaml"
CORPUS = ROOT / "build" / "corpus.json"
CALIBER = ROOT / "build" / "caliber.json"
ROLES = ROOT / "config" / "roles.yaml"

ok = fail = 0


def chk(name: str, cond: bool, detail: str = "") -> None:
    global ok, fail
    ok += bool(cond)
    fail += (not cond)
    print(f"{'OK  ' if cond else 'FAIL'} {name}" + (f"  <- {detail}" if detail and not cond else ""))


qs = (yaml.safe_load(QUERIES.read_text(encoding="utf-8")) or {}).get("queries") or []
corpus = json.loads(CORPUS.read_text(encoding="utf-8"))
by_id = {c["chunk_id"]: c for c in corpus["chunks"]}
calib = (json.loads(CALIBER.read_text(encoding="utf-8")) or {}).get("metrics") or {}
roles = (yaml.safe_load(ROLES.read_text(encoding="utf-8")) or {}).get("roles") or {}
acl_universe = {d for r in roles.values() for d in (r.get("acl") or [])}

TYPES = ("fact", "multihop", "noanswer", "caliber", "conflict")
SOURCES = ("real", "paraphrase", "synthetic")

chk("题集非空", len(qs) > 0, str(len(qs)))
chk("题量 60–200", 60 <= len(qs) <= 200, str(len(qs)))
chk("全部题有 source 字段", all(q.get("source") for q in qs),
    str([i for i, q in enumerate(qs) if not q.get("source")]))
chk("source 取值合法", all(q.get("source") in SOURCES for q in qs),
    str(sorted({q.get("source") for q in qs if q.get("source") not in SOURCES})))
chk("type 取值合法", all(q.get("type") in TYPES for q in qs),
    str(sorted({q.get("type") for q in qs if q.get("type") not in TYPES})))
chk("题面不重复", len({q.get("q") for q in qs}) == len(qs),
    str([q for q, n in Counter(x.get("q") for x in qs).items() if n > 1][:3]))

cnt = Counter(q.get("type") for q in qs)
chk("fact ≥15", cnt["fact"] >= 15, str(cnt["fact"]))
chk("multihop ≥15", cnt["multihop"] >= 15, str(cnt["multihop"]))
chk("noanswer ≥15", cnt["noanswer"] >= 15, str(cnt["noanswer"]))
chk("口径型 caliber+conflict ≥15", cnt["caliber"] + cnt["conflict"] >= 15,
    f"caliber={cnt['caliber']} conflict={cnt['conflict']}")

bad_gold: list[str] = []
wrong_scope: list[str] = []
for q in qs:
    gold = q.get("gold") or []
    for g in gold:
        c = by_id.get(g)
        if not c:
            bad_gold.append(f"{q['q']} -> {g}")
        elif c.get("level") != "child" or "#c" not in g:
            wrong_scope.append(f"{q['q']} -> {g} (level={c.get('level')})")
        elif c.get("doc_id") and not g.startswith(str(c["doc_id"]) + "#"):
            wrong_scope.append(f"{q['q']} -> {g} (doc={c['doc_id']})")
chk("gold 全部存在于 corpus", not bad_gold, "; ".join(bad_gold[:3]))
chk("gold 必须是子块（父块不可检索）", not wrong_scope, "; ".join(wrong_scope[:3]))

need_gold = [q for q in qs if q.get("type") in ("fact", "multihop", "conflict")]
chk("有答案类 gold 非空", all(q.get("gold") for q in need_gold),
    str([q["q"] for q in need_gold if not q.get("gold")][:3]))
chk("noanswer / caliber gold 为空",
    all(not (q.get("gold") or []) for q in qs
        if q.get("type") in ("noanswer", "caliber")))

cal = [q for q in qs if q.get("type") == "caliber"]
chk("caliber 都带 metric", all(q.get("metric") for q in cal))
missing_metric = [q.get("metric") for q in cal if q.get("metric") not in calib]
chk("caliber 的 metric 在 build/caliber.json 里", not missing_metric,
    str(sorted(set(missing_metric))))

bad_acl = [q["q"] for q in qs if not q.get("acl")
           or any(a not in acl_universe for a in q["acl"])]
chk("acl 非空且权限域在 roles.yaml 允许集内", not bad_acl,
    f"allowed={sorted(acl_universe)} bad={bad_acl[:3]}")

src = Counter(q.get("source") for q in qs)
syn_share = round(src["synthetic"] / len(qs), 4)
print(f"\n题集 {len(qs)} 条 · 分类 {dict(cnt)} · 题源 {dict(src)}")
print(f"synthetic 占比 {syn_share:.1%}（{src['synthetic']}/{len(qs)}）"
      + ("  ← >40%，按计划不得对外宣称准确率" if syn_share > 0.4 else ""))
print(f"\n{'PASS' if fail == 0 else 'FAIL'} · {ok}/{ok + fail} 项通过")
sys.exit(0 if fail == 0 else 1)
