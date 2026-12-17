#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""阶段 3 自测：Developer 单角色最小闭环（冻结 spec → DDL + SQL → 静态校验 → 沙箱执行）。

覆盖飞书阶段 3 验收项：
  1. 单条任务（A1）DDL + 加工 SQL 在沙箱执行成功：建表、行数、主键唯一、逐列对账一致
  2. 产物落文件（runs/<run_id>/files/ddl.sql / load.sql），不靠上下文传递
  3. 静态校验 0 违规：R1–R19（复用 check_sql）+ check_naming + check_dialect
  4. 反例必拦：命名不合规 / 方言禁用写法 / 窗口越界（各 1 例以上）
  5. 只读冻结规格：未冻结 / 冻结文件被改都拒绝；未授权 restricted 列被拦
  6. 超出最小闭环形态（B1 多窗口派生列）显式抛错，不硬写一条看起来对的 SQL

用法：python eval/test_devagent_stage3.py
"""

from __future__ import annotations

import copy
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
# P1-2：Developer 默认走 LLM；单测/离线基线注入确定性构建（不联网、可复现）
os.environ.setdefault("ADQUEST_DEV_MODE", "deterministic")

import duckdb  # noqa: E402

from adquest.devagent import developer  # noqa: E402
from adquest.devagent.sandbox import WORK_SCHEMA  # noqa: E402
from adquest.devagent.spec import analyst, validate  # noqa: E402

sem = validate.load_semantics()
entries = {e["id"]: e for e in analyst.load_tasks()}

def main() -> int:
    ok = total = 0

    def chk(name: str, cond: bool, note: str = "") -> None:
        nonlocal ok, total
        total += 1
        ok += bool(cond)
        print(f"{'OK  ' if cond else 'FAIL'} {name}" + (f" — {note}" if note and not cond else ""))

    # ---------- 1. A1 草案与冻结 ----------
    spec_a1 = analyst.draft_spec(entries["A1"], sem)
    chk("A1 草案过规格校验且显式授权 pay_amt（restricted_columns）",
        validate.validate_spec(spec_a1, sem=sem) == []
        and spec_a1.get("restricted_columns") == ["pay_amt"],
        str(spec_a1.get("restricted_columns")))

    with tempfile.TemporaryDirectory() as td:
        td_path = Path(td)
        specs = td_path / "specs"
        runs = td_path / "runs"
        analyst.freeze(spec_a1, specs, confirm=True, frozen_at="2026-12-16T00:00:00+08:00")

        # 只拿冻结 spec：未冻结（只有 json 无 manifest）必须拒
        draft_only = td_path / "draft_only"
        draft_only.mkdir()
        (draft_only / "A1.json").write_text(
            json.dumps(spec_a1, ensure_ascii=False), encoding="utf-8")
        unfrozen_blocked = False
        try:
            developer.run_frozen("A1", draft_only, run_id="should_fail", runs_dir=runs)
        except analyst.SpecError:
            unfrozen_blocked = True
        chk("未冻结的 spec 被 Developer 拒绝（只读冻结目录）", unfrozen_blocked)

        # 冻结文件被改一字节也必须拒（Developer 入口再验一次）
        tampered = td_path / "tampered"
        analyst.freeze(spec_a1, tampered, confirm=True)
        p = tampered / "A1.json"
        p.write_text(p.read_text(encoding="utf-8").replace("5000", "5001") +
                     "\n", encoding="utf-8")
        tamper_blocked = False
        try:
            developer.run_frozen("A1", tampered, run_id="should_fail2", runs_dir=runs)
        except analyst.SpecError:
            tamper_blocked = True
        chk("冻结文件被改后被 Developer 拒绝（校验和不符）", tamper_blocked)

        # ---------- 2. 最小闭环执行 ----------
        res = developer.run_frozen("A1", specs, run_id="stage3_A1", runs_dir=runs)
        chk("A1 闭环返回成功且静态校验 0 违规",
            res["validation"]["ok"] and res["validation"]["violations"] == [])
        chk("回刷窗口=full 取源表全跨度（20260527–20261212）",
            {k: res["window"][k] for k in ("start", "end", "mode")}
            == {"start": "20260527", "end": "20261212", "mode": "full"},
            str(res["window"]))
        chk("产物落文件 ddl.sql / load.sql（runs/stage3_A1/files/）",
            (runs / "stage3_A1" / "files" / "ddl.sql").exists()
            and (runs / "stage3_A1" / "files" / "load.sql").exists())
        chk("文件内容与返回的 SQL 一致",
            (runs / "stage3_A1" / "files" / "ddl.sql").read_text(encoding="utf-8") == res["ddl_sql"]
            and (runs / "stage3_A1" / "files" / "load.sql").read_text(encoding="utf-8") == res["load_sql"])
        chk("规格检索片段非空且命中源表单元（混合或 BM25 兜底）",
            res["context"]["backend"] in ("hybrid", "bm25-only")
            and any(u["unit"] == "field:mid_buy_convert_1d.group_id" for u in res["context"]["units"]),
            f"{res['context']['backend']} / {[u['unit'] for u in res['context']['units']][:3]}")
        chk("目标表 DDL 含 dt 字符串分区 + 主键(group_id, dt)",
            "dt VARCHAR" in res["ddl_sql"] and "PRIMARY KEY (group_id, dt)" in res["ddl_sql"])

        # ---------- 3. 执行结果验收（在 run 的工作副本上查） ----------
        con = duckdb.connect(res["work_db"], read_only=True)
        try:
            tables = [r[0] for r in con.execute(
                "select table_name from information_schema.tables where table_schema = ?",
                [WORK_SCHEMA]).fetchall()]
            chk("沙箱工作 schema dev 中建出目标表",
                tables == ["mid_buy_convert_group_1d"], str(tables))

            rows = con.execute(
                "select count(*) from dev.mid_buy_convert_group_1d").fetchone()[0]
            expect_rows = con.execute(
                "select count(*) from (select group_id, dt from adadm.mid_buy_convert_1d "
                "group by 1, 2)").fetchone()[0]
            chk("装载行数 = 底表按 (group_id, dt) 分组数", rows == expect_rows and rows > 0,
                f"{rows} vs {expect_rows}")

            dup = con.execute(
                "select count(*) from (select group_id, dt from dev.mid_buy_convert_group_1d "
                "group by 1, 2 having count(*) > 1)").fetchone()[0]
            chk("主键（group_id, dt）唯一", dup == 0, f"重复组 {dup}")

            null_pk = con.execute(
                "select count(*) from dev.mid_buy_convert_group_1d "
                "where group_id is null or dt is null").fetchone()[0]
            chk("主键列无 NULL", null_pk == 0)

            null_principle = con.execute(
                "select count(*) from dev.mid_buy_convert_group_1d where principle_id is null"
            ).fetchone()[0]
            chk("输出保留 principle_id 且非空", null_principle == 0)

            src_agg = con.execute(
                "select round(sum(ad_cost),2), sum(ad_expo_cnt), sum(ad_clk_cnt), "
                "sum(activate_cnt), sum(pay_cnt), round(sum(pay_amt),2) "
                "from adadm.mid_buy_convert_1d").fetchone()
            tgt_agg = con.execute(
                "select round(sum(ad_cost),2), sum(ad_expo_cnt), sum(ad_clk_cnt), "
                "sum(activate_cnt), sum(pay_cnt), round(sum(pay_amt),2) "
                "from dev.mid_buy_convert_group_1d").fetchone()
            chk("六项度量逐列对账一致（消耗/曝光/点击/激活/付费笔数/付费金额）",
                src_agg == tgt_agg, f"{src_agg} vs {tgt_agg}")

            per_key_src = con.execute(
                "select group_id, dt, round(sum(ad_cost),2) s from adadm.mid_buy_convert_1d "
                "group by 1,2 order by 1,2 limit 5").fetchall()
            per_key_tgt = con.execute(
                "select group_id, dt, round(ad_cost,2) s from dev.mid_buy_convert_group_1d "
                "order by 1,2 limit 5").fetchall()
            chk("逐组抽样对账一致（前 5 组 ad_cost）", per_key_src == per_key_tgt)
        finally:
            con.close()

        # ---------- 4. 反例：命名 / 方言 / 窗口越界必须被拦 ----------
        ddl_bad_name = res["ddl_sql"].replace(
            "dev.mid_buy_convert_group_1d", "dev.mid_buy_convert_group")
        errs = developer.validate_ddl(spec_a1, developer.plan_build(spec_a1, sem), ddl_bad_name)
        chk("命名不合规（缺 _1d 后缀）被 check_naming 规则拦下",
            any("[NAME]" in e or "[DDL]" in e for e in errs), str(errs[:2]))

        ddl_bad_layer = res["ddl_sql"].replace(
            "dev.mid_buy_convert_group_1d", "dev.adm_buy_convert_group_1d")
        errs = developer.validate_ddl(spec_a1, developer.plan_build(spec_a1, sem), ddl_bad_layer)
        chk("表名层前缀与规格不一致被拦下",
            any("不一致" in e for e in errs), str(errs[:2]))

        plan_a1 = developer.plan_build(spec_a1, sem)
        load_nvl = res["load_sql"].replace("SUM(ad_cost) AS ad_cost", "SUM(nvl(ad_cost, 0)) AS ad_cost")
        errs = developer.validate_load_sql(spec_a1, plan_a1, load_nvl, res["window"])
        chk("方言禁用写法 nvl( 被静态校验拦下（check_dialect + R5）",
            any("DIALECT" in e or "R5_DIALECT" in e for e in errs), str(errs[:2]))

        load_bad_window = res["load_sql"].replace("'20261212'", "'20261213'")
        errs = developer.validate_load_sql(spec_a1, plan_a1, load_bad_window, res["window"])
        chk("窗口越界（dt=20261213 超出 20260527–20261212）被 R19 拦下",
            any("R19_DT_OUT_OF_WINDOW" in e for e in errs), str(errs[:2]))

        # 修正验证：窗口内（落在窗口内但非默认值）不误报
        load_in_window = res["load_sql"].replace("'20260527'", "'20260601'")
        errs = developer.validate_load_sql(spec_a1, plan_a1, load_in_window, res["window"])
        chk("窗口内改写 dt 起止不误报（判据是越界不是不许改）", errs == [], str(errs[:2]))

        # 窗口规则：last_n=30 与越界拒绝
        w30 = developer.resolve_window({"mode": "last_n", "n": 30}, ("20260527", "20261212"))
        chk("last_n=30 计算正确（20261113–20261212）",
            w30["start"] == "20261113" and w30["end"] == "20261212", str(w30))
        too_wide = False
        try:
            developer.resolve_window({"mode": "last_n", "n": 500}, ("20260527", "20261212"))
        except developer.DeveloperError:
            too_wide = True
        chk("last_n 超出源表数据起点被拒（推不出边界不硬算）", too_wide)

        # ---------- 5. 列权限：未授权 restricted 必须被拦 ----------
        spec_no_auth = copy.deepcopy(spec_a1)
        spec_no_auth.pop("restricted_columns", None)
        errs = developer.validate_load_sql(spec_no_auth, plan_a1, res["load_sql"], res["window"])
        chk("未授权 restricted 列 pay_amt 被 R4_RESTRICTED 拦下",
            any("R4_RESTRICTED" in e and "pay_amt" in e for e in errs), str(errs[:2]))
        plan_blocked = False
        try:
            developer.plan_build(spec_no_auth, sem)
        except developer.DeveloperError:
            plan_blocked = True
        chk("计划阶段就拒绝未授权的 restricted 列（不先生成再拦）", plan_blocked)

        # ---------- 6. 修复一轮：只修确定性方言，不静默改窗口 ----------
        repaired = developer.repair_once(load_nvl, ["[DIALECT] NVL("])
        chk("repair_once 把 nvl( 修为 coalesce( 且复校通过",
            repaired is not None and "coalesce(" in repaired
            and developer.validate_load_sql(spec_a1, plan_a1, repaired, res["window"]) == [])
        chk("repair_once 不修窗口越界（不静默改日期）",
            developer.repair_once(load_bad_window, ["[R19_DT_OUT_OF_WINDOW] x"]) is None)

        # ---------- 7. 超出最小闭环形态显式抛错 ----------
        spec_multi = copy.deepcopy(spec_a1)
        spec_multi["source_tables"] = ["mid_traffic_1d", "mid_game_1d"]
        spec_multi.pop("build", None)
        multi_blocked = False
        try:
            developer.plan_build(spec_multi, sem)
        except developer.DeveloperError:
            multi_blocked = True
        chk("多源但未声明 build 计划（不在最小闭环）→ 显式抛错，不硬写错 SQL", multi_blocked)

        # ---------- 8. 「最近 N 天」必须按真实分区取（2026-12-17） ----------
        # 旧实现按日历天相减：分区一断档，「最近 7 天」覆盖的分区数就不是 7。
        # 这类错不报错、SQL 全合法，只是答案错——所以拿断档样本钉住。
        gappy = ["20261101", "20261102", "20261110", "20261120", "20261121", "20261122"]
        w = developer.resolve_window({"mode": "last_n", "n": 3}, ("20261101", "20261122"),
                                     partitions=gappy)
        chk("last_n=3 取末 3 个真实分区（断档不影响），起点 20261120",
            w["start"] == "20261120" and w["end"] == "20261122" and w["basis"] == "partitions",
            str(w))
        cal = developer.resolve_window({"mode": "last_n", "n": 3}, ("20261101", "20261122"))
        chk("无分区清单时退回日历天减法并标 basis=calendar（不静默冒充分区口径）",
            cal["basis"] == "calendar" and cal["start"] == "20261120", str(cal))
        n_over = False
        try:
            developer.resolve_window({"mode": "last_n", "n": 9}, ("20261101", "20261122"),
                                     partitions=gappy)
        except developer.DeveloperError:
            n_over = True
        chk("last_n 超过可用分区数按分区数判（不是按日历跨度判）", n_over)

        # ---------- 9. P1-2：Developer 默认 LLM 生成（注入假模型验证首轮/重试/红线） ----------
        old_mode = os.environ.pop("ADQUEST_DEV_MODE", None)
        try:
            chk("ADQUEST_DEV_MODE 未设时默认 llm（不再默认确定性规则）",
                developer.sqlgen_mode() == "llm")
            os.environ["ADQUEST_DEV_MODE"] = "weird"
            bad_mode = False
            try:
                developer.sqlgen_mode()
            except developer.DeveloperError:
                bad_mode = True
            chk("ADQUEST_DEV_MODE 非法值显式报错（不静默猜模式）", bad_mode)
        finally:
            if old_mode is None:
                os.environ.pop("ADQUEST_DEV_MODE", None)
            else:
                os.environ["ADQUEST_DEV_MODE"] = old_mode

        calls: list[dict] = []

        def stub(seq):
            def _chat(messages, **kw):
                calls.append({"messages": messages, "kw": kw})
                txt = seq(len(calls) - 1) if callable(seq) else seq
                class _R:
                    text = txt
                    model = kw.get("model", "stub")
                    prompt_tokens = 120
                    completion_tokens = 80
                    cached_tokens = 0
                    reasoning_tokens = 0
                    latency_ms = 3
                return _R()
            return _chat

        good = json.dumps({"ddl_sql": res["ddl_sql"], "load_sql": res["load_sql"]})
        bad = json.dumps({"ddl_sql": res["ddl_sql"],
                          "load_sql": res["load_sql"] + "\nQUALIFY 1=1"})
        src0 = (plan_a1.get("sources") or [plan_a1["source"]])[0]

        calls.clear()
        out = developer.llm_generate(plan_a1, res["window"], spec_a1, chat_fn=stub(good))
        p0 = "\n".join(m["content"] for m in calls[0]["messages"])
        chk("LLM 生成首轮通过：generated_by=llm / attempts=1 / 只用生成档",
            out["generated_by"] == "llm" and out["attempts"] == 1
            and out["model"] == developer.llm.PRIMARY_MODEL
            and out["ddl_sql"] == res["ddl_sql"] and out["load_sql"] == res["load_sql"],
            str(out.get("model")))
        chk("Prompt 含目标表 / 窗口 / 源表列 / 授权受限列（只给规格与计划，不给对话）",
            spec_a1["target"]["table"] in p0 and res["window"]["start"] in p0
            and src0 in p0 and "pay_amt" in p0 and "messages" not in p0)

        calls.clear()
        out2 = developer.llm_generate(plan_a1, res["window"], spec_a1,
                                      chat_fn=stub(lambda i: bad if i == 0 else good))
        retry_msg = "\n".join(m["content"] for m in calls[1]["messages"])
        chk("首轮静态校验不过 → 带错误清单重写，第 2 轮通过（attempts=2，日志两轮）",
            out2["attempts"] == 2 and len(calls) == 2
            and "上一轮产物的静态校验错误" in retry_msg and "QUALIFY" in retry_msg
            and out2["log"][0]["ok"] is False and out2["log"][1]["ok"] is True,
            retry_msg[-160:])

        blocked = ""
        try:
            developer.llm_generate(plan_a1, res["window"], spec_a1, chat_fn=stub(bad),
                                   max_attempts=2)
        except developer.DeveloperError as exc:
            blocked = str(exc)
        chk("连续 2 轮静态校验不过 → 抛 DeveloperError（不静默退回确定性兜底）",
            "2 轮" in blocked, blocked[:120])

        esc = False
        try:
            developer.llm_generate(plan_a1, res["window"], spec_a1, chat_fn=stub(good),
                                   model=developer.llm.ESCALATE_MODEL)
        except developer.DeveloperError:
            esc = True
        chk("Developer 拒绝升级档（Qwen4-Max 红线不越过）", esc)

        calls.clear()
        developer.llm_generate(plan_a1, res["window"], spec_a1, chat_fn=stub(good),
                               feedback=[{"rule": "tester", "message": "抽查行数不一致-xyz"}])
        fb_msg = "\n".join(m["content"] for m in calls[0]["messages"])
        chk("评审打回理由进入下一轮 prompt", "抽查行数不一致-xyz" in fb_msg)

        os.environ["ADQUEST_DEV_MODE"] = "llm"
        try:
            calls.clear()
            res_llm = developer.run_spec(spec_a1, run_id="stage3_llm_stub",
                                         runs_dir=td_path / "runs_llm", chat_fn=stub(good))
            chk("run_spec 默认模式=LLM：注入假模型生成并沙箱执行成功（行数对齐）",
                res_llm["generation"]["generated_by"] == "llm"
                and res_llm["rows"] == res["rows"] and len(calls) == 1,
                str(res_llm.get("generation")))
        finally:
            os.environ["ADQUEST_DEV_MODE"] = "deterministic"

    print(f"\n{ok} / {total} 通过")
    return 0 if ok == total else 1


if __name__ == "__main__":
    raise SystemExit(main())
