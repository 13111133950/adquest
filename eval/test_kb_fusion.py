#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""两条路径融合的门禁（项目二 · 自助取数 + 知识库，统一入口）。

守「一个入口 / 一套角色 / 一条审计 / 同一响应形状」五件事（全部离线，不调真模型）：

  1. 统一入口 `/api/ask`：同一个 URL 同时承接 doc / caliber（sql 由 test_service 守）
  2. doc 出口经统一入口返回时带 `route=doc` + `role/acl_domains` + `citations` +
     `arbitration/conflicts`，且角色确实参与检索裁剪（换窄角色 → 拒答）
  3. caliber 出口经统一入口返回 `route=caliber` + `metric/text`，不检索、不伪造引用
  4. `/api/ask/stream` 首事件 `route` 带当前角色；doc 答案事件与同步入口同形状
  5. 统一入口写同一份审计（role / route / retrieved_docs / cited_docs；不落正文）

用法：uv run python eval/test_kb_fusion.py
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from fastapi.testclient import TestClient  # noqa: E402

from adquest.kb.answer import KBAnswerer  # noqa: E402
from adquest.kb.search import KBIndex  # noqa: E402
from adquest.service import app as svc  # noqa: E402

OKS: list[str] = []
FAILS: list[str] = []


def ok(m: str) -> None:
    OKS.append(m)


def bad(m: str) -> None:
    FAILS.append(m)


DOC_Q = "广告素材合规有哪些红线"
CAL_Q = "点击率的定义是什么"


class _Reply:
    def __init__(self, text: str):
        self.text = text


def main() -> int:
    idx = KBIndex.load()
    kb = KBAnswerer(idx)
    orig_kb = svc._KB
    orig_chat = svc.llm.chat
    svc._KB = kb
    calls = {"n": 0}

    def fake_chat(messages, **kw):
        calls["n"] += 1
        return _Reply("素材送审先走审批流程，提交材料后由审核处理[1]。")

    svc.llm.chat = fake_chat
    with tempfile.TemporaryDirectory() as td:
        audit_file = Path(td) / "audit.jsonl"
        os.environ["ADQUEST_AUDIT_LOG"] = str(audit_file)
        try:
            client = TestClient(svc.app)

            # ---------- 1/2. 统一入口：doc 出口 + 角色裁剪 + 统一响应字段
            r = client.post("/api/ask", json={"question": DOC_Q, "role": "投放"})
            b = r.json() if r.status_code == 200 else {}
            if (r.status_code == 200 and b.get("route") == "doc"
                    and b.get("exit") == "answer" and b.get("role") == "投放"
                    and b.get("acl_domains") == ["投放"]
                    and b.get("citations") and "arbitration" in b and "conflicts" in b):
                ok("/api/ask 统一入口 → doc（带 route/role/acl_domains/citations/arbitration）")
            else:
                bad(f"/api/ask doc 响应异常：{r.status_code} {str(b)[:180]}")

            # 角色真正参与检索裁剪：财务结算看不到素材域 → 拒答，且不调模型
            before = calls["n"]
            r2 = client.post("/api/ask", json={"question": DOC_Q, "role": "财务结算"})
            b2 = r2.json() if r2.status_code == 200 else {}
            if (r2.status_code == 200 and b2.get("route") == "doc"
                    and b2.get("exit") == "refuse" and b2.get("role") == "财务结算"
                    and b2.get("acl_domains") == ["财务结算"]):
                ok("/api/ask doc 换窄角色 → 检索侧裁剪后拒答（role/acl_domains 回传）")
            else:
                bad(f"/api/ask 窄角色未拒答：{r2.status_code} {str(b2)[:180]}")
            if calls["n"] == before:
                ok("窄角色拒答发生在生成前（未调模型）")
            else:
                bad(f"窄角色仍调用了模型 {calls['n'] - before} 次")

            # 未知角色 → 400，不静默退回默认
            r3 = client.post("/api/ask", json={"question": DOC_Q, "role": "不存在"})
            ok400 = r3.status_code == 400
            (ok if ok400 else bad)(
                "/api/ask 未知角色 → 400（不静默退回默认）"
                if ok400 else f"未知角色状态 {r3.status_code}")

            # ---------- 3. caliber 出口经统一入口
            rc = client.post("/api/ask", json={"question": CAL_Q})
            bc = rc.json() if rc.status_code == 200 else {}
            if (rc.status_code == 200 and bc.get("route") == "caliber"
                    and bc.get("exit") == "answer" and bc.get("metric") == "ctr"
                    and "点击率" in (bc.get("text") or "")
                    and bc.get("citations") == [] and bc.get("role") == "投放"):
                ok("/api/ask 统一入口 → caliber（metric/text/role，无引用）")
            else:
                bad(f"/api/ask caliber 响应异常：{rc.status_code} {str(bc)[:180]}")

            # ---------- 4. SSE：首事件 route 带角色；doc 答案事件同形状
            rs = client.post("/api/ask/stream", json={"question": DOC_Q, "role": "投放"})
            events: list[tuple[str, dict]] = []
            ev = ""
            for line in rs.text.splitlines():
                if line.startswith("event:"):
                    ev = line[6:].strip()
                elif line.startswith("data:"):
                    try:
                        events.append((ev, json.loads(line[5:].strip())))
                    except Exception:  # noqa: BLE001
                        pass
            first = events[0] if events else ("", {})
            last = events[-1] if events else ("", {})
            if first[0] == "route" and first[1].get("route") == "doc" \
                    and first[1].get("role") == "投放":
                ok("/api/ask/stream 首事件 route 带 route=doc 与当前角色")
            else:
                bad(f"SSE 首事件异常：{first}")
            if last[0] == "answer" and last[1].get("route") == "doc" \
                    and last[1].get("role") == "投放" and "citations" in last[1] \
                    and "arbitration" in last[1]:
                ok("/api/ask/stream doc 答案事件与同步入口同形状")
            else:
                bad(f"SSE 答案事件异常：{str(last)[:180]}")

            # ---------- 5. 审计：统一入口落 role/route/文档 id，不落正文
            lines = ([json.loads(x) for x in audit_file.read_text(encoding="utf-8").splitlines()]
                     if audit_file.exists() else [])
            doc_recs = [x for x in lines if x.get("route") == "doc"]
            need = {"role", "question", "route", "exit", "retrieved_docs", "cited_docs"}
            if doc_recs and need <= set(doc_recs[-1]):
                rec = doc_recs[-1]
                if rec.get("role") == "投放" and "text" not in rec and rec.get("cited_docs"):
                    ok("统一入口写审计（role/route/retrieved_docs/cited_docs，不含正文）")
                else:
                    bad(f"审计字段值异常：{ {k: rec.get(k) for k in need if k in rec} }")
            else:
                bad(f"统一入口审计未写入或字段缺失：n={len(doc_recs)}")
        finally:
            os.environ.pop("ADQUEST_AUDIT_LOG", None)
    svc.llm.chat = orig_chat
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
