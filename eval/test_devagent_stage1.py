#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""阶段 1 自测：spec 契约 + Analyst 冻结流程。

覆盖飞书阶段 1 的验收项，并给校验器写反例（「能拦下」与「没拦错」两边都测）：
  1. 14 条单表任务（A1–A5 / B1–B5 / C1–C4）草案全过校验；D 类 5 条走出口、C5 是流程守卫
  2. 业务原话能映射到语义层表 / 字段 / 指标（≥5 例），原文逐字留档可回溯
  3. 引用不存在的指标 / 字段缺失 / 命名不合规 / 回刷范围违规 / 原文被改 → 全部拒绝（≥3 类反例）
  4. 冻结必须人工确认；manifest 记 sha256；冻结后被改一个字节即拒绝（下游只读）
  5. D1 缺信息必反问，不产出任何 SQL；D2–D5 出口写死（拒答 / 转项目二）

用法：python eval/test_devagent_stage1.py
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from adquest.devagent.spec import analyst, validate  # noqa: E402

sem = validate.load_semantics()
entries = analyst.load_tasks()
by_id = {e["id"]: e for e in entries}
SPEC_IDS = [f"A{i}" for i in range(1, 6)] + [f"B{i}" for i in range(1, 6)] + [f"C{i}" for i in range(1, 5)]


def main() -> int:
    ok = total = 0

    def chk(name: str, cond: bool, note: str = "") -> None:
        nonlocal ok, total
        total += 1
        ok += bool(cond)
        print(f"{'OK  ' if cond else 'FAIL'} {name}" + (f" — {note}" if note and not cond else ""))

    # ---------- 1. 任务分层 ----------
    spec_tasks = [e for e in entries if analyst.is_spec_task(e)]
    d_tasks = [e for e in entries if e.get("category") == "D"]
    guard = [e for e in entries if e["id"] not in {x["id"] for x in spec_tasks} and e.get("category") != "D"]
    chk("20 条任务分层：14 单表 spec + 5 D 负例 + 1 流程守卫",
        len(entries) == 20 and sorted(x["id"] for x in spec_tasks) == sorted(SPEC_IDS)
        and len(d_tasks) == 5 and [x["id"] for x in guard] == ["C5"],
        f"spec={[x['id'] for x in spec_tasks]} guard={[x['id'] for x in guard]}")

    # ---------- 2. 草案全绿 ----------
    drafts = {x["id"]: analyst.draft_spec(x, sem) for x in spec_tasks}
    bad = {tid: validate.validate_spec(s, sem=sem) for tid, s in drafts.items()}
    bad = {k: v for k, v in bad.items() if v}
    chk("14 条 spec 草案全部通过校验", not bad, str(bad)[:300])

    chk("每份 spec 原文逐字等于 tasks.yaml（原文留档可回溯）",
        all(drafts[tid]["raw"]["business_ask"] == by_id[tid]["raw"] for tid in SPEC_IDS))
    chk("每份 spec 至少 1 条可执行验收判据",
        all(isinstance(drafts[tid]["acceptance"], list) and drafts[tid]["acceptance"] for tid in SPEC_IDS))
    chk("C3 新增指标 pay_rate_7d 标 new: true、窗口 7d",
        any(m.get("name") == "pay_rate_7d" and m.get("new") is True and m.get("window") == "7d"
            for m in drafts["C3"]["metrics"]),
        str(drafts["C3"]["metrics"]))
    chk("C4 回刷范围 = 近 30 个分区（last_n: 30）",
        drafts["C4"]["refresh_range"] == {"mode": "last_n", "n": 30}, str(drafts["C4"]["refresh_range"]))

    # ---------- 3. 原话 → 语义层映射 ----------
    with_hits = [tid for tid in SPEC_IDS if drafts[tid].get("mapping")]
    chk("业务原话映射到语义层表/字段/指标 ≥5 例", len(with_hits) >= 5, f"实际 {len(with_hits)} 例")
    a1_targets = {(m["kind"], m["target"]) for m in drafts["A1"].get("mapping", [])}
    chk("A1 原话「消耗 / 曝光 / 点击」映射到指标 ad_cost / ad_expo_cnt / ad_clk_cnt",
        {("metric", "ad_cost"), ("metric", "ad_expo_cnt"), ("metric", "ad_clk_cnt")} <= a1_targets,
        str(sorted(a1_targets)))
    chk("映射目标全部能在语义层查到",
        all(
            (m["kind"] == "table" and m["target"] in sem["tables"])
            or (m["kind"] == "field" and m["target"] in sem["query_cols"])
            or (m["kind"] == "metric" and m["target"] in sem["metrics"])
            for tid in SPEC_IDS for m in (drafts[tid].get("mapping") or [])
        ))

    # ---------- 4. 反例：校验器必须拦下 ----------
    base = drafts["A1"]

    def reject_case(name: str, mutate) -> None:
        spec = json.loads(json.dumps(base))
        mutate(spec)
        errs = validate.validate_spec(spec, sem=sem)
        chk(f"拒绝：{name}", bool(errs), "竟然通过（校验器有漏洞）")

    reject_case("缺必填字段 refresh_range", lambda s: s.pop("refresh_range"))
    reject_case("引用不存在的指标", lambda s: s["metrics"].append({"name": "roi_magic_7d"}))
    reject_case("表名命名不合规", lambda s: s["target"].update({"table": "mid_buy_convert"}) or s.update(
        {"source_tables": ["mid_buy_convert_1d"]}))
    reject_case("表名前缀与目标层不一致", lambda s: s["target"].update({"layer": "adm"}))
    reject_case("A 类不许标 new 指标", lambda s: s["metrics"].append({"name": "new_metric_x", "new": True}))
    reject_case("refresh_range 与任务集缺省规则不一致", lambda s: s.update({"refresh_range": {"mode": "last_n", "n": 7}}))
    reject_case("restricted_columns 里混入 PII", lambda s: s.update({"restricted_columns": ["user_id"]}))
    reject_case("raw 原文被改写（不可回溯）", lambda s: s["raw"].update({"business_ask": "随便改写的需求"}))
    reject_case("mapping 指向不存在的表", lambda s: s["mapping"].append({"term": "x", "kind": "table", "target": "dim_nope_df"}))

    # ---------- 5. 冻结：人工确认 + 校验和 + 篡改检测 ----------
    with tempfile.TemporaryDirectory() as td:
        out = Path(td)
        try:
            analyst.freeze(base, out)
            no_confirm_blocked = False
        except analyst.SpecError:
            no_confirm_blocked = True
        chk("未人工确认不许冻结（confirm 缺省拒绝）", no_confirm_blocked)

        rec = analyst.freeze(base, out, confirm=True, frozen_at="2026-12-16T00:00:00+08:00")
        got = analyst.load_frozen("A1", out)
        chk("冻结写 manifest 记 sha256，回读等于原草案", got == base and len(rec["sha256"]) == 64, rec)

        bad_spec = json.loads(json.dumps(base))
        bad_spec["metrics"].append({"name": "roi_magic_7d"})
        try:
            analyst.freeze(bad_spec, out, confirm=True)
            invalid_blocked = False
        except analyst.SpecError:
            invalid_blocked = True
        chk("不合规 spec 即便 confirm 也拒绝冻结", invalid_blocked)

        path = out / "A1.json"
        path.write_text(path.read_text(encoding="utf-8").replace("mid_buy_convert_group_1d", "mid_buy_convert_group_9d"),
                        encoding="utf-8")
        try:
            analyst.load_frozen("A1", out)
            tamper_blocked = False
        except analyst.SpecError as e:
            tamper_blocked = "被改" in str(e)
        chk("冻结文件被改一个字节即拒绝（sha256 校验）", tamper_blocked)

        missing_blocked = False
        try:
            analyst.load_frozen("B1", out)
        except analyst.SpecError:
            missing_blocked = True
        chk("未冻结任务读取被拒（状态文件 + 校验和）", missing_blocked)

    # ---------- 6. D 类负例出口 ----------
    routes = {e["id"]: analyst.route_negative(e) for e in d_tasks}
    chk("D1–D5 出口全部与任务集 expect 一致（反问 / 拒答 / 转项目二）",
        all(routes[e["id"]]["decision"] == e["expect"] for e in d_tasks),
        str({k: v["decision"] for k, v in routes.items()}))
    chk("D1 缺信息必反问且不产出任何 SQL",
        routes["D1"]["decision"] == "clarify" and routes["D1"]["sql"] is None)
    chk("D5 应转项目二（不进 Developer）",
        routes["D5"]["decision"] == "route" and "项目二" in routes["D5"]["reason"])

    non_table_blocked = False
    try:
        analyst.draft_spec(by_id["D1"])
    except analyst.SpecError:
        non_table_blocked = True
    chk("非单表任务不许生成 spec（D1 走反问出口）", non_table_blocked)

    print(f"\n{ok} / {total} 通过")
    return 0 if ok == total else 1


if __name__ == "__main__":
    raise SystemExit(main())
