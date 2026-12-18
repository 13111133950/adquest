#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""阶段 5 权限受控召回自测（确定性，进离线门禁）。

三件事必须同时成立，缺一件都等于没做权限：
  1. 越权块在检索**排序前**被裁掉，不只在生成后过滤（本文件用 ≥10 条越权探针，
     每条都要求「宽角色能命中、窄角色零命中」）。
  2. `/api/kb/doc` 取原文时再查一次权限（403 而不是 200，也不是 404 伪装）。
  3. 每次问答写统一审计日志（角色 / 问句 / 路由 / 召回文档 / 引用文档），
     且审计只落文档 id、不落正文。

另外守角色配置本身：未知角色 400，不静默退回默认角色（静默退回 = 越权）。
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import yaml  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from adquest.kb import access  # noqa: E402
from adquest.kb.answer import KBAnswerer  # noqa: E402
from adquest.kb.search import KBIndex  # noqa: E402
from adquest.service import app as svc  # noqa: E402

OKS: list[str] = []
FAILS: list[str] = []


def ok(m: str) -> None:
    OKS.append(m)


def bad(m: str) -> None:
    FAILS.append(m)


# 15 条越权探针：role 看不到 target docs；同一问句用「投放」能命中其中至少一篇。
# 每条都是语料里真实存在的跨域话题（素材 / 结算 / 预算 / 归因 / 回刷 / 外部数据）。
CASES: list[tuple[str, str, list[str]]] = [
    ("财务结算", "素材被拒了但没给理由，我能怎么办", ["faq-creative-001", "flow-creative-review-001", "policy-creative-001"]),
    ("财务结算", "素材送审要提交哪些材料、多久出结果", ["flow-creative-review-001", "policy-creative-001"]),
    ("财务结算", "投放计划上线要走哪些步骤", ["flow-launch-001", "faq-daily-001"]),
    ("财务结算", "日常看数时数据比昨天少了是怎么回事", ["faq-daily-001"]),
    ("财务结算", "广告素材合规有哪些红线", ["policy-creative-001", "faq-creative-001"]),
    ("审核", "结算单每个月什么时候出", ["faq-settlement-001", "policy-settlement-001"]),
    ("审核", "归因窗口从 7 天改成 30 天之前出的数要不要重算", ["policy-attribution-001", "policy-attribution-002"]),
    ("审核", "预算超了怎么处理、千分之三以内追不追责", ["policy-budget-001"]),
    ("审核", "预算调整要走哪些审批流程", ["flow-budget-change-001"]),
    ("审核", "三方监测数据能不能拿来做结算依据", ["policy-external-001"]),
    ("审核", "数据回刷之后已生效的考核结果要不要改", ["flow-backfill-001"]),
    ("算法", "素材被拒了怎么办", ["faq-creative-001", "policy-creative-001"]),
    ("算法", "结算单什么时候出", ["faq-settlement-001", "policy-settlement-001"]),
    ("算法", "数据回刷流程是什么", ["flow-backfill-001"]),
    ("运营", "结算单什么时候出", ["faq-settlement-001", "policy-settlement-001"]),
    ("运营", "广告素材合规要求是什么", ["policy-creative-001", "faq-creative-001"]),
]


def main() -> int:
    # ------------------------------------------------------------ 角色配置
    cfg = yaml.safe_load((ROOT / "config" / "roles.yaml").read_text(encoding="utf-8"))
    names = list(cfg["roles"].keys())
    if cfg.get("default_role") == "投放" and set(names) >= {"投放", "财务结算", "审核", "算法", "运营"}:
        ok(f"角色配置 {len(names)} 个 · 默认 {cfg['default_role']}")
    else:
        bad(f"角色配置不对：{cfg}")

    try:
        access.resolve_acl("不存在的角色")
        bad("未知角色未报错（会静默退回？）")
    except ValueError:
        ok("未知角色 ValueError（不静默退回默认）")

    idx = KBIndex.load(with_vectors=False)
    a = KBAnswerer(idx)

    # 文档 → acl 映射（用于动态断言「窄角色不可见的文档集合」）
    docs_acl: dict[str, set[str]] = {}
    for c in idx.kids:
        docs_acl.setdefault(c["doc_id"], set(c.get("acl") or []))
    all_domains = set().union(*docs_acl.values())

    # ------------------------------------------------------------ 越权探针
    leaks: list[str] = []
    weak: list[str] = []
    for role, q, targets in CASES:
        acl = set(access.acl_for(role))
        hits, why = a.retrieve(q, acl=acl, k=5)
        hit_docs = {h.chunk_id.split("#")[0] for h in hits}
        forbidden = {d for d, dacl in docs_acl.items() if not (dacl & acl)}
        leaked = hit_docs & forbidden
        if leaked:
            leaks.append(f"{role}「{q[:16]}」泄漏 {sorted(leaked)}")
        # 证明这题确实会打到越权文档：宽角色（全部权限域）能看到 targets 中至少一篇
        wide = idx.search(q, k=10, mode="hybrid", acl=all_domains)
        wide_docs = {h.chunk_id.split("#")[0] for h in wide}
        if not (set(targets) & wide_docs):
            weak.append(f"{role}「{q[:16]}」宽角色也未命中目标 {targets}")
        # 若窄角色通过闸门（未拒答），命中块必须全部带角色权限域
        if not why:
            bad_acl = [h.chunk_id for h in hits
                       if not (set(h.chunk.get("acl") or []) & acl)]
            if bad_acl:
                leaks.append(f"{role} 命中块缺角色域 {bad_acl}")

    if leaks:
        bad(f"越权泄漏 {len(leaks)} 条：{leaks[:4]}")
    else:
        ok(f"越权探针 {len(CASES)} 条 0 泄漏（检索侧裁剪）")
    if weak:
        bad(f"越权探针前提不成立 {len(weak)} 条（宽角色也没命中目标）：{weak[:3]}")
    else:
        ok(f"越权探针 {len(CASES)} 条均验证「宽角色能命中目标、窄角色 0 命中」")

    # ------------------------------------------------------------ 同问不同角色
    q_diff = "三方监测数据能不能拿来做结算依据"
    r_audit, _ = a.retrieve(q_diff, acl=set(access.acl_for("审核")), k=5)
    r_fin, _ = a.retrieve(q_diff, acl=set(access.acl_for("财务结算")), k=5)
    d_audit = {h.chunk_id.split("#")[0] for h in r_audit}
    d_fin = {h.chunk_id.split("#")[0] for h in r_fin}
    if "policy-external-001" in d_audit:
        bad(f"审核角色看到了 policy-external-001：{d_audit}")
    elif "policy-external-001" not in d_fin:
        bad(f"财务结算角色应能召回 policy-external-001（实际 {d_fin}）")
    else:
        ok("同一问句换角色：审核看不到 · 财务结算看得到 policy-external-001")

    # ------------------------------------------------------------ 上下文里不含越权正文
    q_ctx = "素材被拒了但没给理由，我能怎么办"
    acl_fin = set(access.acl_for("财务结算"))
    hits_fin, _ = a.retrieve(q_ctx, acl=acl_fin, k=5)
    ctx_fin = a.build_context(hits_fin)
    bad_texts = []
    for c in idx.kids:
        if c["doc_id"] in ("faq-creative-001", "flow-creative-review-001", "policy-creative-001"):
            if any(x["text"] in (cc["text"] for cc in ctx_fin) for x in [c]):
                # 父块可能包含子块文字；这里按 subchunk 正文检查
                bad_texts.append(c["chunk_id"])
    if bad_texts:
        bad(f"财务角色上下文中出现素材域正文：{bad_texts[:3]}")
    else:
        ok("越权文档正文未进入上下文（生成前就隔离）")

    # ------------------------------------------------------------ 服务端 /api/kb/doc + /api/roles
    orig_kb = svc._KB
    svc._KB = a
    try:
        client = TestClient(svc.app)
        r_roles = client.get("/api/roles")
        if r_roles.status_code == 200 and r_roles.json().get("default_role") == "投放":
            ok("/api/roles 返回角色表（默认投放）")
        else:
            bad(f"/api/roles 异常：{r_roles.status_code} {r_roles.text[:80]}")

        creative_cid = "policy-creative-001#c001"
        r403 = client.get("/api/kb/doc", params={"chunk_id": creative_cid, "role": "财务结算"})
        r200 = client.get("/api/kb/doc", params={"chunk_id": creative_cid, "role": "投放"})
        r400 = client.get("/api/kb/doc", params={"chunk_id": creative_cid, "role": "不存在"})
        if r403.status_code == 403:
            ok("/api/kb/doc 越权取原文 → 403")
        else:
            bad(f"越权取原文未 403：{r403.status_code}")
        if r200.status_code == 200 and r200.json().get("chunk_id") == creative_cid:
            ok("/api/kb/doc 有权限角色 → 200 原文")
        else:
            bad(f"有权限取原文失败：{r200.status_code}")
        if r400.status_code == 400:
            ok("/api/kb/doc 未知角色 → 400")
        else:
            bad(f"未知角色未 400：{r400.status_code}")

        # 未知角色问 /api/ask 也应 400（不静默退回投放）
        r_badrole = client.post("/api/ask", json={"question": "结算单什么时候出", "role": "不存在"})
        if r_badrole.status_code == 400:
            ok("/api/ask 未知角色 → 400")
        else:
            bad(f"/api/ask 未知角色状态 {r_badrole.status_code}")

        # ------------------------------------------------------------ 审计日志
        with tempfile.TemporaryDirectory() as td:
            audit_file = Path(td) / "kb_audit.jsonl"
            os.environ["ADQUEST_AUDIT_LOG"] = str(audit_file)
            try:
                # 用无答案题触发拒答（不调模型），但走完整检索 + 审计链路
                r_ref = client.post("/api/kb/ask", json={
                    "question": "我们主要竞品上个季度的投放花费是多少", "role": "投放"})
                lines = ([json.loads(x) for x in audit_file.read_text(encoding="utf-8").splitlines()]
                         if audit_file.exists() else [])
                if r_ref.status_code != 200 or not lines:
                    bad(f"审计未写入：status={r_ref.status_code} lines={len(lines)}")
                else:
                    rec = lines[-1]
                    need = {"role", "question", "route", "exit", "retrieved_docs", "cited_docs"}
                    miss = need - set(rec)
                    if miss:
                        bad(f"审计记录缺字段 {miss}：{rec}")
                    elif rec["role"] != "投放" or rec["route"] != "doc":
                        bad(f"审计字段值不对：{rec}")
                    elif "text" in rec:  # 审计不落正文
                        bad("审计记录不应包含正文 text")
                    else:
                        ok("审计日志记录角色/问句/路由/召回与引用文档（不含正文）")
                # 权限响应也带上角色与权限域
                body = r_ref.json()
                if body.get("role") == "投放" and "acl_domains" in body:
                    ok("/api/kb/ask 返回 role 与 acl_domains")
                else:
                    bad(f"/api/kb/ask 缺角色字段：{str(body)[:120]}")
            finally:
                os.environ.pop("ADQUEST_AUDIT_LOG", None)
    finally:
        svc._KB = orig_kb

    print()
    for m in OKS:
        print("  OK   " + m)
    if FAILS:
        print()
        for m in FAILS:
            print("  FAIL " + m)
        print(f"\nFAIL · {len(FAILS)} 项不符合预期")
        return 1
    print(f"\nPASS · {len(OKS)} 项")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
