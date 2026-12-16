#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""阶段 8.6 自测：门禁边界两项自动核验（升级率 + 真实库口径）。

  1. LLM 调用台账：llm.audit / request_escalation / chat(Max) 记 escalation_request；
     _summarize_llm_audit 统计 调用 / 升级请求 / 升级率（0.0、0.25、无台账）。
  2. 边界判据：有调用 → 升级率 ≤ 20% 真门禁（0 通过 / 25% 失败）；无调用 → 未自动核验；
     真实库口径：无 --prod-db → 未自动核验 + 合成库自洽 N/N；有 --prod-db → 通过 / 失败。
  3. caliber.check_db：合成库 7/7 通过；复制库后破坏唯一键 / 删表 → 对应项失败。
  4. 门禁集成：--offline --prod-db <复制库> → 报告 boundary.prod_caliber ok，真实库口径判据 ✅，
     离线模式下升级率与单 Agent 仍标未自动核验（manual = 3）。

不调外部模型；临时目录清理干净。
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

import duckdb

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "eval"))

import devagent_gate as gate  # noqa: E402
from adquest.devagent import caliber  # noqa: E402
from adquest.generation import llm  # noqa: E402

RESULTS: list[tuple[str, bool, str]] = []


def chk(name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((name, bool(ok), str(detail)))
    print(("OK   " if ok else "FAIL ") + name + (("  | " + str(detail)[:160]) if detail and not ok else ""))


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="test_gate_auto_"))
    try:
        # ---------- 1. LLM 调用台账 ----------
        led = tmp / "audit.jsonl"
        rows = [{"event": "call_request", "model": "qwen4-35b-a3b"} for _ in range(60)]
        led.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
                       encoding="utf-8")
        a = gate._summarize_llm_audit(led)
        chk("台账：60 次调用 0 升级 → requests=60 / escalations=0 / rate=0.0",
            a["requests"] == 60 and a["escalations"] == 0 and a["total"] == 60
            and a["rate"] == 0.0 and a["models"].get("qwen4-35b-a3b") == 60, str(a))
        led2 = tmp / "audit2.jsonl"
        rows2 = ([{"event": "call_request", "model": "qwen4-35b-a3b"} for _ in range(45)]
                 + [{"event": "escalation_request", "model": "qwen4-max"} for _ in range(15)])
        led2.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows2) + "\n",
                        encoding="utf-8")
        a2 = gate._summarize_llm_audit(led2)
        chk("台账：45 调用 + 15 升级请求 → rate=0.25（分母 = 调用 + 升级请求）",
            a2["requests"] == 45 and a2["escalations"] == 15 and a2["total"] == 60
            and a2["rate"] == 0.25, str(a2))
        a0 = gate._summarize_llm_audit(tmp / "missing.jsonl")
        chk("台账：缺失/未设置 → total=0、rate=None（不伪造 0）",
            a0["total"] == 0 and a0["rate"] is None
            and gate._summarize_llm_audit(None)["total"] == 0)

        # ---------- 2. llm 审计埋点 ----------
        old_env = os.environ.get("ADQUEST_LLM_AUDIT")
        probe = tmp / "probe_audit.jsonl"
        os.environ["ADQUEST_LLM_AUDIT"] = str(probe)
        try:
            raised1 = raised2 = False
            try:
                llm.request_escalation("单测：需要更强模型")
            except llm.NeedsApproval:
                raised1 = True
            try:
                llm.chat([{"role": "user", "content": "hi"}], model=llm.ESCALATE_MODEL)
            except llm.NeedsApproval:
                raised2 = True
            lines = [json.loads(x) for x in probe.read_text(encoding="utf-8").splitlines() if x.strip()]
            evs = [x.get("event") for x in lines]
            chk("升级入口必拦（NeedsApproval）且写台账 escalation_request（request_escalation + chat）",
                raised1 and raised2 and evs == ["escalation_request", "escalation_request"]
                and all(x.get("model") == llm.ESCALATE_MODEL for x in lines), str(lines))
        finally:
            if old_env is None:
                os.environ.pop("ADQUEST_LLM_AUDIT", None)
            else:
                os.environ["ADQUEST_LLM_AUDIT"] = old_env

        # ---------- 3. 边界判据分支 ----------
        syn_ok = {"ok": True, "passed": 7, "total": 7, "failed": []}
        good = gate._boundary_checks(audit=a, synthetic_caliber=syn_ok)
        esc_c = next(c for c in good if c[1].startswith("升级率"))
        real_c = next(c for c in good if c[1] == "真实库口径")
        chk("判据：0/60 升级 → 升级率 ≤20% 通过；无 prod-db → 真实库未自动核验但明示合成库自洽",
            esc_c[3] is True and "0.0000" in esc_c[2]
            and real_c[3] is False and "未自动核验" in real_c[2] and "合成库口径自洽 7/7" in real_c[2],
            str(good))
        over = gate._boundary_checks(audit=a2, synthetic_caliber=syn_ok)
        esc_over = next(c for c in over if c[1].startswith("升级率"))
        chk("判据：15/60 升级（25%）→ 升级率判据失败（真门禁，不是提示）",
            esc_over[3] is False and "0.2500" in esc_over[2], str(esc_over))
        zero = gate._boundary_checks(audit={"total": 0, "rate": None}, synthetic_caliber=syn_ok)
        esc_zero = next(c for c in zero if c[1].startswith("升级率"))
        chk("判据：无模型调用 → 升级率标「未自动核验」（不写假 0.0000）",
            esc_zero[3] is False and "未自动核验" in esc_zero[2])
        prod_ok = gate._boundary_checks(
            audit=a, prod_db=tmp / "prod_good.duckdb",
            prod_caliber={"ok": True, "passed": 7, "total": 7, "failed": []},
            synthetic_caliber=syn_ok)
        real_prod = next(c for c in prod_ok if c[1] == "真实库口径")
        chk("判据：提供 --prod-db 且核验通过 → 真实库口径 ✅（注明库名与项数）",
            real_prod[3] is True and "通过" in real_prod[2]
            and "prod_good.duckdb" in real_prod[2] and "7/7" in real_prod[2], str(real_prod))
        prod_bad = gate._boundary_checks(
            audit=a, prod_db=tmp / "prod_bad.duckdb",
            prod_caliber={"ok": False, "passed": 5, "total": 7,
                          "failed": ["粒度唯一键：mid_game_1d 不唯一"]},
            synthetic_caliber=syn_ok)
        real_bad = next(c for c in prod_bad if c[1] == "真实库口径")
        chk("判据：--prod-db 核验失败 → 真实库口径 ❌ 并带上失败原因",
            real_bad[3] is False and "失败" in real_bad[2] and "5/7" in real_bad[2]
            and "唯一键" in real_bad[2], str(real_bad))

        # ---------- 4. caliber 口径核验 ----------
        cal = caliber.check_db(ROOT / "adquest.duckdb")
        keys = [c["key"] for c in cal["checks"]]
        chk("caliber：合成库 7/7 项全部通过（表/字段/唯一键/日期覆盖/known_gaps/指标/粒度）",
            cal["ok"] is True and cal["passed"] == 7 and cal["total"] == 7
            and keys == ["tables", "columns", "unique_keys", "date_coverage",
                         "known_gaps", "metrics", "grains"], str(cal.get("failed")))
        chk("caliber：缺库文件 → 失败信息里带「文件不存在」",
            caliber.check_db(tmp / "no_such.duckdb")["ok"] is False
            and "文件不存在" in caliber.check_db(tmp / "no_such.duckdb")["failed"][0])

        good_copy = tmp / "prod_ok.duckdb"
        shutil.copy2(ROOT / "adquest.duckdb", good_copy)
        con = duckdb.connect(str(good_copy))
        con.execute("insert into adadm.mid_game_1d select * from adadm.mid_game_1d limit 1")
        con.close()
        bad_dup = caliber.check_db(good_copy)
        chk("caliber：复制库插入重复行破坏唯一键 → 口径核验失败且指出「唯一键」",
            bad_dup["ok"] is False
            and any("唯一键" in x for x in bad_dup["failed"]), str(bad_dup["failed"])[:220])

        drop_copy = tmp / "prod_drop.duckdb"
        shutil.copy2(ROOT / "adquest.duckdb", drop_copy)
        con = duckdb.connect(str(drop_copy))
        con.execute("drop table adadm.mid_game_1d")
        con.close()
        bad_drop = caliber.check_db(drop_copy)
        chk("caliber：复制库删表 → 表集合项失败（缺表 mid_game_1d）",
            bad_drop["ok"] is False
            and any("表集合" in x for x in bad_drop["failed"]), str(bad_drop["failed"])[:220])

        # ---------- 5. 门禁集成（--offline + --prod-db） ----------
        # good_copy 已在第 4 段被插重复行污染，这里另复制一份干净库
        clean_copy = tmp / "prod_clean.duckdb"
        shutil.copy2(ROOT / "adquest.duckdb", clean_copy)
        card = tmp / "card.md"
        rep_p = tmp / "report.json"
        rc = gate.main(["--offline", "--repeat", "1", "--prod-db", str(clean_copy),
                        "--runs-dir", str(tmp / "runs"),
                        "--specs-dir", str(ROOT / "build" / "devagent" / "specs"),
                        "--tests-dir", str(ROOT / "build" / "devagent" / "tests"),
                        "--card", str(card), "--json", str(rep_p)])
        rep = json.loads(rep_p.read_text(encoding="utf-8"))
        card_txt = card.read_text(encoding="utf-8")
        chk("门禁集成：--offline --prod-db（好库）→ rc=0，真实库口径判据 ✅，报告带 boundary",
            rc == 0 and rep["boundary"]["prod_caliber"]["ok"] is True
            and any(c[1] == "真实库口径" and c[3] is True and str(c[2]).startswith("通过")
                    for c in rep["checks"])
            and rep["boundary"]["synthetic_caliber"]["ok"] is True, f"rc={rc} {rep['verdict']}")
        chk("门禁集成：离线模式升级率仍未自动核验（manual=3），结果卡写明边界口径",
            rep["manual"] == 3
            and any(c[1].startswith("升级率") and "未自动核验" in str(c[2]) for c in rep["checks"])
            and "边界 · 口径：`--prod-db` 指定库" in card_txt and "通过" in card_txt
            and "--prod-db" in rep["command"]
            and "不等于生产口径已确认" in card_txt
            and "5/7" not in card_txt)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    passed = sum(1 for _, ok, _ in RESULTS if ok)
    print(f"\n{passed} / {len(RESULTS)} 通过")
    return 0 if passed == len(RESULTS) else 1


if __name__ == "__main__":
    raise SystemExit(main())
