#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""阶段 8.7 自测：方案 A（新需求 LLM 起草）+ 已有需求相似度命中推荐（含查询 SQL）。

覆盖：
  1. demand：归一化 / 相似度口径（> 90% 才算命中）、Basis（task_id / table_name / raw_similarity）
  2. 推荐已有表：命中已有需求且目标表已上线（C1）→ 推荐已有表 + 查询 SQL 实测可执行；
     点名物理表（mid_game_1d）→ 推荐 + SQL 只选 exposure=query 列（剔除 restricted / pii）；
     命中但目标表未上线（A1）→ 不推荐直查，给提示；自由文本不命中 → 交给新需求起草
  3. 用临时库验证「目标表一上线就从提示切换为推荐已有表」
  4. new_demand：新任务号格式 / 精简 JSON 规范化（单源、维表 join、比率）/ 严格校验
     （编造表名、编造列、PII、restricted 未授权、缺 build、缺粒度键、指标不在语义层、task_id 格式）
  5. draft_new_spec（mock LLM）：一次通过 / 失败带错误重试通过 / 两次都坏抛错 /
     禁止升级档 Max / NeedsApproval 透传 / 调用失败兜底
  6. workflow 端到端：自由文本 → 新需求起草 → spec_draft（draft_source=llm_new，留档 base_spec）
     → 重起草（加验收 / 重新起草重置为新需求初稿）→ 审批①冻结（manifest + 新任务号 tests.yaml）
     → Developer → Tester → Reviewer → 终审交付；起草失败不落盘
  7. 推荐默认采用：C1 原文 → Router 推荐已上线表 → step_analyst() 不传 task_id 自动采用推荐任务
  8. HTTP + 页面：POST analyst {new: true}、ddl-preview、approve-spec；页面含推荐卡 / 查询 SQL 复制 /
     新需求起草入口

用法：python eval/test_devagent_new_demand.py
"""

from __future__ import annotations

import copy
import json
import re
import shutil
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from pathlib import Path

import duckdb

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "eval"))

from adquest.devagent import demand, reviewer, webapp, workflow  # noqa: E402
from adquest.devagent.spec import analyst, new_demand, validate as spec_validate  # noqa: E402
from adquest.generation import llm  # noqa: E402

entries = {e["id"]: e for e in analyst.load_tasks()}

# 合法的新需求模型输出（单源聚合）
DOC_TRAFFIC = {
    "target": {"layer": "mid", "table": "mid_traffic_channel_1d", "grain": "game_id × channel × dt"},
    "source_tables": ["mid_traffic_1d"],
    "metrics": ["new_uv"],
    "refresh_range": {"mode": "full"},
    "build": {
        "sources": [{"alias": "t", "table": "mid_traffic_1d"}],
        "day_columns": [
            {"name": "dau", "alias": "t", "col": "dau", "agg": "sum"},
            {"name": "new_uv", "alias": "t", "col": "new_uv", "agg": "sum"},
            {"name": "active_uv", "alias": "t", "col": "active_uv", "agg": "sum"},
            {"name": "pay_uv", "alias": "t", "col": "pay_uv", "agg": "sum"},
        ],
        "output_columns": ["game_id", "channel", "dt", "dau", "new_uv", "active_uv", "pay_uv"],
    },
}
NEW_TEXT = "按游戏和渠道看每天各渠道的流量表现（DAU、新增、活跃、付费用户）"


def _expect_error(fn, code: str | None = None):
    try:
        fn()
    except workflow.WorkflowError as exc:
        if code is not None and exc.code != code:
            return None
        return exc
    return None


def _http(base: str, path: str, *, method: str = "GET", body=None):
    data = None
    headers = {}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(base + path, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            raw = r.read().decode("utf-8")
            try:
                return r.status, json.loads(raw)
            except Exception:  # noqa: BLE001
                return r.status, raw
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8")
        try:
            return e.code, json.loads(raw)
        except Exception:  # noqa: BLE001
            return e.code, raw


class _Reply:
    def __init__(self, text: str, model: str = llm.PRIMARY_MODEL):
        self.text = text
        self.model = model
        self.prompt_tokens = 6900
        self.completion_tokens = 320
        self.latency_ms = 3500


def main() -> int:
    ok = total = 0

    def chk(name: str, cond: bool, note: str = "") -> None:
        nonlocal ok, total
        total += 1
        ok += bool(cond)
        print(f"{'OK  ' if cond else 'FAIL'} {name}" + (f" — {note}" if note and not cond else ""))

    tmp = Path(tempfile.mkdtemp(prefix="new_demand_test_"))
    cdir = tmp / "console"
    sem = spec_validate.load_semantics()
    try:
        # ================= 1. 相似度口径 =================
        chk("demand.normalize / similarity：去空白标点转小写，完全一致 = 1.0，空串 = 0",
            demand.normalize(" 帮我建表，A1！\n") == "帮我建表a1"
            and demand.similarity("ABC 123", "abc123") == 1.0
            and demand.similarity("", "x") == 0.0
            and 0.0 < demand.similarity("按行业看每天的投放消耗", "按行业统计每天的消耗") < 1.0)
        r_free = demand.recommend("帮我建一张按投放单元看买量转化的日表")
        chk("自由文本（相似度 34% ≤ 90%）不命中：hit=False、无推荐、候选 top1=A1、提示按新需求起草",
            r_free["hit"] is False and r_free["recommended"] is None
            and r_free["candidates"][0]["task_id"] == "A1"
            and r_free["candidates"][0]["similarity"] < 0.90
            and "新需求" in r_free["note"] and r_free["threshold"] == 0.90)

        # ================= 2. 推荐已有表（真实库） =================
        r_c1 = demand.recommend(entries["C1"]["raw"], task_id="C1")
        rm = r_c1.get("recommended") or {}
        chk("命中已有需求 C1 且目标表已上线 → 优先推荐已有表 + 可执行查询 SQL",
            r_c1["hit"] is True and r_c1["task_id"] == "C1" and r_c1["basis"] == "task_id"
            and r_c1["similarity"] == 1.0 and rm.get("kind") == "registered_task"
            and rm.get("table") == "adm_custom_disclose_ds" and rm.get("online") is True
            and rm.get("rows", 0) > 0 and rm.get("query_ok") is True and rm.get("query_rows", 0) > 0
            and "adadm.adm_custom_disclose_ds" in rm.get("query_sql", "")
            and "WHERE dt BETWEEN" in rm.get("query_sql", "")
            and "ORDER BY dt DESC" in rm.get("query_sql", "")
            and rm.get("query_sql", "").rstrip().endswith("LIMIT 200;")
            and 0 < len(rm.get("sample_rows") or []) <= 3
            and len(rm.get("sample_columns") or []) == len(rm["sample_rows"][0]),
            str(rm)[:200])

        r_a1 = demand.recommend(entries["A1"]["raw"], task_id="A1")
        chk("命中已有需求 A1 但目标表未上线 → 不推荐直查，提示可按任务 A1 起草开发",
            r_a1["hit"] is True and r_a1["task_id"] == "A1" and r_a1["recommended"] is None
            and "尚未上线" in r_a1["note"] and "A1" in r_a1["note"]
            and r_a1["candidates"][0]["table_online"] is False
            and r_a1["candidates"][0]["target_table"] == "mid_buy_convert_group_1d")

        r_tab = demand.recommend("从 mid_game_1d 看每天各行业的投放消耗与激活量")
        rm2 = r_tab.get("recommended") or {}
        chk("未命中任务但点名已上线物理表 mid_game_1d → 推荐直查；SQL 只选 query 列（剔除 restricted base_cost）",
            r_tab["hit"] is True and r_tab["task_id"] is None and r_tab["basis"] == "table_name"
            and rm2.get("kind") == "online_table" and rm2.get("table") == "mid_game_1d"
            and rm2.get("query_ok") is True and rm2.get("query_rows", 0) > 0
            and "adadm.mid_game_1d" in rm2.get("query_sql", "")
            and "base_cost" not in rm2.get("query_sql", "")
            and "base_cost" not in (rm2.get("sample_columns") or [])
            and "dt" in rm2["sample_columns"] and "industry_id" in rm2["sample_columns"])

        # ================= 3. 表状态 / SQL 生成 / 上线切换 =================
        st_no = demand.table_status("no_such_table_1d")
        st_bad = demand.table_status("../evil")
        chk("table_status：不存在的表 / 非法表名 → online=False 并说明原因",
            st_no["online"] is False and st_no["rows"] == 0 and "不在库里" in st_no["reason"]
            and st_bad["online"] is False and "不合规" in st_bad["reason"])
        try:
            demand.build_query_sql("t; drop table x", ["dt"])
            sql_err = None
        except demand.DemandError as exc:
            sql_err = exc
        chk("build_query_sql：非法标识符被拒（DemandError）",
            sql_err is not None and demand.build_query_sql(
                "mid_game_1d", ["dt", "game_id"], grain=["dt", "game_id"], dt_max="20261212"
            ).count("game_id") >= 2)

        # 用临时库模拟「A1 目标表已上线」→ 提示切换为推荐
        tmpdb = tmp / "mini.duckdb"
        spec_a1 = analyst.draft_spec(entries["A1"])
        out_names = [c["name"] for c in spec_a1["output_columns"]]
        con = duckdb.connect(str(tmpdb))
        con.execute("CREATE SCHEMA adadm")
        con.execute("CREATE TABLE adadm.mid_buy_convert_group_1d ("
                    + ", ".join(f'"{c}" VARCHAR' if c != "dt" else '"dt" VARCHAR' for c in out_names)
                    + ")")
        row = ["g1" if c == "group_id" else ("20261212" if c == "dt" else "1") for c in out_names]
        con.execute(f"INSERT INTO adadm.mid_buy_convert_group_1d VALUES ({', '.join(['?'] * len(row))})", row)
        con.execute("CREATE TABLE adadm.empty_t (dt VARCHAR)")
        con.close()
        st_empty = demand.table_status("empty_t", db_path=tmpdb)
        chk("table_status（临时库）：0 行表不算上线",
            st_empty["rows"] == 0 and st_empty["online"] is False and "无数据" in st_empty["reason"])
        r_tmp = demand.recommend(entries["A1"]["raw"], task_id="A1", db_path=tmpdb)
        rm3 = r_tmp.get("recommended") or {}
        chk("目标表一上线 → 同一需求改为推荐已有表，查询 SQL 在临时库实测返回 1 行",
            r_tmp["hit"] is True and rm3.get("table") == "mid_buy_convert_group_1d"
            and rm3.get("query_ok") is True and rm3.get("query_rows") == 1
            and "adadm.mid_buy_convert_group_1d" in rm3.get("query_sql", "")
            and "WHERE dt BETWEEN '20261206' AND '20261212'" in rm3.get("query_sql", ""))

        # ================= 4. 新需求规范化 + 严格校验 =================
        tid_ok = "N261216_ab12"
        chk("new_task_id 格式：N<yymmdd>_<4位hex>",
            bool(re.match(r"^N\d{6}_[a-z0-9]{4}$", new_demand.new_task_id())))

        sp_traffic = new_demand.normalize_spec(
            copy.deepcopy(DOC_TRAFFIC), NEW_TEXT, tid_ok, sem)
        errs_t = new_demand.validate_new_spec(sp_traffic, sem=sem)
        chk("新需求规范化（单源聚合）：校验 0 错误，输出列类型/中文名由语义层派生，验收判据自动生成且全覆盖",
            errs_t == [] and sp_traffic["task_id"] == tid_ok and sp_traffic["schema_version"] == "1"
            and sp_traffic["raw"]["business_ask"] == NEW_TEXT
            and sp_traffic["partition"] == {"column": "dt", "format": "yyyyMMdd"}
            and [(c["name"], c["type"], c["cn"]) for c in sp_traffic["output_columns"]][3] == ("dau", "bigint", "日活用户数")
            and sp_traffic["acceptance"][0] == "沙箱建表成功"
            and sp_traffic["acceptance"][1] == "主键（game_id, channel, dt）唯一"
            and any("全部度量列" in a for a in sp_traffic["acceptance"])
            and sp_traffic["acceptance"][-1] == "dt 跨度与源表窗口一致"
            and set(sp_traffic["build"]["output_columns"]) == {c["name"] for c in sp_traffic["output_columns"]},
            str(errs_t)[:200])

        doc_dim = {
            "target": {"layer": "mid", "table": "mid_industry_traffic_1d", "grain": "industry_id × dt"},
            "source_tables": ["mid_traffic_1d", "dim_game_df", "dim_principle_df"],
            "metrics": ["new_uv"], "refresh_range": {"mode": "full"},
            "build": {
                "sources": [{"alias": "t", "table": "mid_traffic_1d"},
                            {"alias": "g", "table": "dim_game_df"},
                            {"alias": "p", "table": "dim_principle_df"}],
                "joins": [
                    {"left": "t", "right": "g", "keys": ["game_id"], "how": "left", "columns": ["principle_id"]},
                    {"left": "t", "right": "p", "keys": ["principle_id"], "how": "left", "columns": ["industry_id"]},
                ],
                "day_columns": [{"name": "dau", "alias": "t", "col": "dau", "agg": "sum"},
                                {"name": "new_uv", "alias": "t", "col": "new_uv", "agg": "sum"}],
                "output_columns": ["industry_id", "dt", "dau", "new_uv"],
            },
        }
        sp_dim = new_demand.normalize_spec(copy.deepcopy(doc_dim), "按行业看每天的流量 DAU 与新增用户数",
                                           "N261216_ac01", sem)
        errs_dim = new_demand.validate_new_spec(sp_dim, sem=sem)
        chk("新需求规范化（维表两跳 join 到行业粒度）：校验 0 错误，维表带入列作为粒度键有类型中文名",
            errs_dim == [] and [c["name"] for c in sp_dim["output_columns"]][0] == "industry_id"
            and sp_dim["output_columns"][0].get("type") and sp_dim["output_columns"][0].get("cn"),
            str(errs_dim)[:200])

        doc_ratio = {
            "target": {"layer": "mid", "table": "mid_ad_pos_monetize_1d", "grain": "ad_pos_id × game_type × dt"},
            "source_tables": ["mid_media_monetize_1d", "dim_game_df"],
            "metrics": [], "refresh_range": {"mode": "full"},
            "build": {
                "sources": [{"alias": "m", "table": "mid_media_monetize_1d"},
                            {"alias": "g", "table": "dim_game_df"}],
                "joins": [{"left": "m", "right": "g", "keys": ["game_id"], "how": "left", "columns": ["game_type"]}],
                "day_columns": [
                    {"name": "media_revenue", "alias": "m", "col": "media_revenue", "agg": "sum"},
                    {"name": "ad_show_cnt", "alias": "m", "col": "ad_show_cnt", "agg": "sum"},
                    {"name": "media_expo_cnt", "alias": "m", "col": "media_expo_cnt", "agg": "sum"},
                ],
                "ratio_columns": [{"name": "show_ratio", "num": "ad_show_cnt", "den": "media_expo_cnt"}],
                "output_columns": ["ad_pos_id", "game_type", "dt", "media_revenue", "ad_show_cnt", "show_ratio"],
            },
        }
        sp_ratio = new_demand.normalize_spec(copy.deepcopy(doc_ratio),
                                             "按广告位看每天各变现类型的收入、展示量，以及展示量占曝光的比率",
                                             "N261216_ac02", sem)
        errs_ratio = new_demand.validate_new_spec(sp_ratio, sem=sem)
        chk("新需求规范化（维表带列 + 比率列）：校验 0 错误（Developer 预演 + 测试派生均过）",
            errs_ratio == [] and any(c["name"] == "show_ratio" for c in sp_ratio["output_columns"]),
            str(errs_ratio)[:200])

        # --- 校验拒绝各类非法输出 ---
        s_bad_src = copy.deepcopy(sp_traffic)
        s_bad_src["source_tables"].append("mid_nope_1d")
        e_src = new_demand.validate_new_spec(s_bad_src, sem=sem)
        s_bad_col = copy.deepcopy(sp_traffic)
        s_bad_col["build"]["day_columns"][0]["col"] = "nope_col"
        e_col = new_demand.validate_new_spec(s_bad_col, sem=sem)
        s_bad_tab = copy.deepcopy(sp_traffic)
        s_bad_tab["target"]["table"] = "foo_bar"
        e_tab = new_demand.validate_new_spec(s_bad_tab, sem=sem)
        s_bad_met = copy.deepcopy(sp_traffic)
        s_bad_met["metrics"] = [{"name": "fake_metric"}]
        e_met = new_demand.validate_new_spec(s_bad_met, sem=sem)
        s_bad_tid = copy.deepcopy(sp_traffic)
        s_bad_tid["task_id"] = "X9"
        e_tid = new_demand.validate_new_spec(s_bad_tid, sem=sem)
        chk("校验拒绝：编造源表 / 编造列 / 目标表名不合规 / 指标不在语义层 / task_id 非法",
            e_src and "mid_nope_1d" in e_src[0]
            and e_col and "nope_col" in e_col[0]
            and e_tab and "命名不合规" in e_tab[0]
            and e_met and "fake_metric" in e_met[0]
            and e_tid and "task_id 不合规" in e_tid[0],
            f"{e_src[:1]} | {e_col[:1]} | {e_tab[:1]} | {e_met[:1]} | {e_tid[:1]}")
        try:
            new_demand.normalize_spec({"target": DOC_TRAFFIC["target"], "source_tables": ["mid_traffic_1d"],
                                       "metrics": [], "refresh_range": {"mode": "full"}}, NEW_TEXT, tid_ok, sem)
            e_nobuild = None
        except new_demand.NewDemandError as exc:
            e_nobuild = exc
        d_nograin = copy.deepcopy(DOC_TRAFFIC)
        d_nograin["build"]["output_columns"] = ["dt", "dau"]
        sp_nograin = new_demand.normalize_spec(d_nograin, NEW_TEXT, "N261216_aa04", sem)
        e_nograin = new_demand.validate_new_spec(sp_nograin, sem=sem)
        chk("校验拒绝：缺 build 计划（NewDemandError）、输出缺粒度键",
            e_nobuild is not None and "build" in str(e_nobuild)
            and e_nograin and "缺粒度键" in e_nograin[0], str(e_nograin)[:120])

        doc_pii = {
            "target": {"layer": "mid", "table": "mid_tag_stat_1d", "grain": "tag_type × dt"},
            "source_tables": ["mid_user_tag_1d"], "metrics": [], "refresh_range": {"mode": "full"},
            "build": {"sources": [{"alias": "u", "table": "mid_user_tag_1d"}],
                      "day_columns": [{"name": "uid_cnt", "alias": "u", "col": "user_id", "agg": "count_distinct"}],
                      "output_columns": ["tag_type", "dt", "uid_cnt"]},
        }
        sp_pii = new_demand.normalize_spec(doc_pii, "按标签类型看每天的用户数", "N261216_bb01", sem)
        e_pii = new_demand.validate_new_spec(sp_pii, sem=sem)
        doc_r = {
            "target": {"layer": "mid", "table": "mid_game_cost_1d", "grain": "industry_id × dt"},
            "source_tables": ["mid_game_1d"], "metrics": [], "refresh_range": {"mode": "full"},
            "build": {"sources": [{"alias": "g", "table": "mid_game_1d"}],
                      "day_columns": [{"name": "base_cost", "alias": "g", "col": "base_cost", "agg": "sum"}],
                      "output_columns": ["industry_id", "dt", "base_cost"]},
        }
        sp_r_no = new_demand.normalize_spec(copy.deepcopy(doc_r), "按行业看每天的基础消耗", "N261216_bb02", sem)
        e_r_no = new_demand.validate_new_spec(sp_r_no, sem=sem)
        doc_r_ok = copy.deepcopy(doc_r)
        doc_r_ok["restricted_columns"] = ["base_cost"]
        sp_r_ok = new_demand.normalize_spec(doc_r_ok, "按行业看每天的基础消耗", "N261216_bb03", sem)
        e_r_ok = new_demand.validate_new_spec(sp_r_ok, sem=sem)
        chk("校验拒绝：PII 列永不出现；restricted 列未授权拒绝、显式授权后放行",
            e_pii and "PII" in e_pii[0]
            and e_r_no and "restricted" in e_r_no[0] and "base_cost" in e_r_no[0]
            and e_r_ok == [] and sp_r_ok.get("restricted_columns") == ["base_cost"],
            f"{e_pii[:1]} | {e_r_no[:1]} | {e_r_ok[:1]}")

        # ================= 5. draft_new_spec（mock LLM） =================
        good_text = json.dumps(DOC_TRAFFIC, ensure_ascii=False)
        calls: list[dict] = []

        def _chat_ok(messages, **kw):
            calls.append({"messages": copy.deepcopy(messages), **kw})
            return _Reply("```json\n" + good_text + "\n```")

        res_ok = new_demand.draft_new_spec(NEW_TEXT, chat_fn=_chat_ok)
        sp_ok = res_ok["spec"]
        chk("draft_new_spec 一次通过：生成档模型 + temperature=0 + JSON 代码块解析 + usage/log 留档 + 新任务号",
            res_ok["attempts"] == 1 and res_ok["model"] == llm.PRIMARY_MODEL
            and res_ok["usage"]["prompt_tokens"] == 6900 and res_ok["usage"]["completion_tokens"] == 320
            and res_ok["log"][0]["ok"] is True and res_ok["errors"] == []
            and len(calls) == 1 and calls[0]["temperature"] == 0.0
            and calls[0]["max_tokens"] == new_demand.MAX_TOKENS
            and calls[0]["messages"][0]["role"] == "system"
            and "语义层" in calls[0]["messages"][1]["content"]
            and bool(re.match(r"^N\d{6}_[a-z0-9]{4}$", sp_ok["task_id"]))
            and sp_ok == res_ok["spec"] and res_ok["task_id"] == sp_ok["task_id"])

        seq = {"n": 0}

        def _chat_retry(messages, **kw):
            seq["n"] += 1
            if seq["n"] == 1:
                bad = copy.deepcopy(DOC_TRAFFIC)
                bad["build"]["day_columns"][0]["col"] = "nope_col"
                return _Reply(json.dumps(bad, ensure_ascii=False))
            calls.append({"messages": copy.deepcopy(messages), **kw})
            return _Reply(good_text)

        calls.clear()
        res_retry = new_demand.draft_new_spec(NEW_TEXT, chat_fn=_chat_retry)
        chk("draft_new_spec 失败带错误重试：第 1 次校验不过 → 回喂错误 + assistant 原文 → 第 2 次通过",
            res_retry["attempts"] == 2 and len(res_retry["log"]) == 2
            and res_retry["log"][0]["ok"] is False and res_retry["log"][0]["errors"]
            and "nope_col" in " ".join(res_retry["log"][0]["errors"])
            and res_retry["log"][1]["ok"] is True
            and len(calls) == 1 and len(calls[0]["messages"]) == 4
            and calls[0]["messages"][2]["role"] == "assistant"
            and "未通过校验器" in calls[0]["messages"][3]["content"]
            and "nope_col" in calls[0]["messages"][3]["content"])

        def _chat_always_bad(messages, **kw):
            bad = copy.deepcopy(DOC_TRAFFIC)
            bad["source_tables"] = ["mid_nope_1d"]
            return _Reply(json.dumps(bad, ensure_ascii=False))

        try:
            new_demand.draft_new_spec(NEW_TEXT, chat_fn=_chat_always_bad, max_attempts=2)
            e_always = None
        except new_demand.NewDemandError as exc:
            e_always = exc
        chk("draft_new_spec 两次都坏 → NewDemandError（带 errors + log，不落盘）",
            e_always is not None and len(e_always.log) == 2 and e_always.errors
            and all(not x["ok"] for x in e_always.log)
            and "已尝试 2 次" in str(e_always), str(e_always)[:120])

        esc_called = {"n": 0}

        def _chat_never(messages, **kw):
            esc_called["n"] += 1
            return _Reply(good_text)

        try:
            new_demand.draft_new_spec(NEW_TEXT, model=llm.ESCALATE_MODEL, chat_fn=_chat_never)
            e_esc = None
        except new_demand.NewDemandError as exc:
            e_esc = exc

        def _chat_boom(messages, **kw):
            raise RuntimeError("网络断开")

        def _chat_approval(messages, **kw):
            raise llm.NeedsApproval("需要用户确认升级")

        e_boom = e_approval = None
        try:
            new_demand.draft_new_spec(NEW_TEXT, chat_fn=_chat_boom)
        except new_demand.NewDemandError as exc:
            e_boom = exc
        try:
            new_demand.draft_new_spec(NEW_TEXT, chat_fn=_chat_approval)
        except llm.NeedsApproval as exc:
            e_approval = exc
        try:
            new_demand.draft_new_spec("  ", chat_fn=_chat_never)
            e_empty = None
        except new_demand.NewDemandError as exc:
            e_empty = exc
        chk("draft_new_spec 红线：禁止升级档 qwen4-max（不调模型）；调用失败 → NewDemandError；NeedsApproval 透传；空需求拒绝",
            e_esc is not None and "升级档" in str(e_esc) and esc_called["n"] == 0
            and e_boom is not None and "调用模型失败" in str(e_boom) and e_boom.log == []
            and e_approval is not None
            and e_empty is not None and "不能为空" in str(e_empty),
            f"{e_esc} | {e_boom} | {e_empty}")

        # ================= 6. workflow 端到端（新需求） =================
        new_spec = copy.deepcopy(sp_traffic)
        new_spec["task_id"] = "N261216_beef"
        orig_draft = workflow.new_demand.draft_new_spec
        mock_res = {
            "spec": copy.deepcopy(new_spec), "task_id": "N261216_beef", "attempts": 1,
            "model": llm.PRIMARY_MODEL,
            "usage": {"model": llm.PRIMARY_MODEL, "prompt_tokens": 6900, "completion_tokens": 320, "latency_ms": 3500},
            "log": [{"attempt": 1, "ok": True, "errors": [], "usage": {"model": llm.PRIMARY_MODEL}}],
            "errors": [],
        }
        workflow.new_demand.draft_new_spec = lambda text, **kw: copy.deepcopy(mock_res)
        try:
            s = workflow.create_session(NEW_TEXT, "data_engineer", console_dir=cdir)
            nid = s["id"]
            s = workflow.step_router(nid, console_dir=cdir)
            rec0 = s.get("recommendation") or {}
            chk("新需求自由文本：Router → routed_develop，推荐未命中（hit=False，候选里有 A1 但不自动采用）",
                s["stage"] == "routed_develop" and s["task_id"] is None
                and rec0.get("hit") is False and rec0.get("recommended") is None
                and bool(rec0.get("candidates")))
            err_none = _expect_error(lambda: workflow.step_analyst(nid, console_dir=cdir), "bad_request")
            chk("未选任务也未传 new=true → bad_request，文案提示可按新需求起草",
                err_none is not None and "新需求起草" in str(err_none))

            s = workflow.step_analyst(nid, new=True, console_dir=cdir)
            nd = s.get("new_demand") or {}
            d = cdir / nid
            chk("step_analyst(new=True) → spec_draft：draft_source=llm_new、留档 new_demand（base_spec 不外泄）、未冻结",
                s["stage"] == "spec_draft" and s["task_id"] == "N261216_beef"
                and s["spec"]["target"]["table"] == "mid_traffic_channel_1d"
                and s["draft_source"]["kind"] == "llm_new"
                and s["draft_source"]["model"] == llm.PRIMARY_MODEL
                and s["draft_source"]["attempts"] == 1
                and nd.get("text") == NEW_TEXT and "base_spec" not in nd
                and len(nd.get("log") or []) == 1
                and s["approval"] is None
                and not (d / "specs" / "manifest.json").exists()
                and not (d / "specs" / "N261216_beef.json").exists()
                and any(e["role"] == "Analyst" and e["action"] == "draft_new_spec"
                        and e.get("draft_source") == "llm_new" for e in s["steps"]))
            pv = s.get("ddl_preview") or {}
            chk("新需求审批①：起草后即带目标表 DDL 预览（CREATE TABLE dev.mid_traffic_channel_1d / 主键 / 源表结构）",
                pv.get("ok") is True
                and "CREATE TABLE dev.mid_traffic_channel_1d" in (pv.get("target_ddl") or "")
                and "PRIMARY KEY (game_id, channel, dt)" in (pv.get("target_ddl") or "")
                and (pv.get("source_ddl") or [{}])[0].get("table") == "mid_traffic_1d",
                str(pv)[:160])

            s = workflow.redraft_spec(nid, instruction="验收加一条：建表后行数大于 0", by="李一飞", console_dir=cdir)
            chk("新需求重起草：追加验收 → 仍 spec_draft，draft_source 保留 llm_new 并记 edited_by",
                s["spec"]["acceptance"][-1] == "建表后行数大于 0"
                and s["draft_source"]["kind"] == "llm_new" and s["draft_source"].get("edited_by") == "李一飞")
            s = workflow.redraft_spec(nid, instruction="重新起草", by="李一飞", console_dir=cdir)
            chk("新需求重起草：「重新起草」重置回 LLM 初稿（追加的验收被清掉）",
                s["spec"]["acceptance"][-1] == "dt 跨度与源表窗口一致"
                and "建表后行数大于 0" not in s["spec"]["acceptance"]
                and s["task_id"] == "N261216_beef"
                and any("重置为新需求初稿" in (e.get("summary") or "") for e in s["steps"]))
            err_addcol = _expect_error(
                lambda: workflow.redraft_spec(nid, instruction="输出列加上 pay_uv", console_dir=cdir),
                "bad_request")
            chk("新需求带 build 计划：自然语言增删输出列被拒，提示由 build.output_columns 决定（草案不变）",
                err_addcol is not None and "build" in str(err_addcol)
                and workflow.get_session(nid, console_dir=cdir)["spec"]["task_id"] == "N261216_beef")

            s = workflow.approve_spec(nid, confirmed_by="李一飞", console_dir=cdir)
            man = json.loads((d / "specs" / "manifest.json").read_text(encoding="utf-8"))
            rec_m = man["entries"]["N261216_beef"]
            tests_doc = (d / "tests" / "N261216_beef" / "tests.yaml").read_text(encoding="utf-8")
            chk("人工审批① 冻结新需求：写 manifest（确认人/时间/sha256）+ 按新任务号生成 tests.yaml",
                s["stage"] == "await_developer" and s["approval"]["confirmed_by"] == "李一飞"
                and rec_m["confirmed_by"] == "李一飞" and len(rec_m["sha256"]) == 64
                and json.loads((d / "specs" / "N261216_beef.json").read_text(encoding="utf-8"))["task_id"]
                == "N261216_beef"
                and "沙箱建表成功" in tests_doc and len(tests_doc) > 100
                and any(e["action"] == "approve_spec" and e.get("new_demand") is True for e in s["steps"])
                and _expect_error(lambda: workflow.redraft_spec(nid, instruction="重新起草", console_dir=cdir),
                                  "stage") is not None,
                str(rec_m)[:120])

            s = workflow.step_developer(nid, console_dir=cdir)
            cur = next(a for a in s["attempts"] if a["attempt"] == 0)
            chk("新需求 Developer：生成 DDL/LOAD SQL、沙箱建表 > 0 行、静态校验通过",
                s["stage"] == "await_tester"
                and "CREATE TABLE" in s["artifacts"]["ddl_sql"].upper()
                and "mid_traffic_channel_1d" in s["artifacts"]["ddl_sql"]
                and "adadm.mid_traffic_1d" in s["artifacts"]["load_sql"]
                and cur["rows"] > 0 and cur["validation"]["ok"] is True,
                f"rows={cur.get('rows')} val={cur.get('validation')}"[:160])
            s = workflow.step_tester(nid, console_dir=cdir)
            rep = s["artifacts"]["tester_report"] or {}
            chk("新需求 Tester：独立沙箱跑 tests.yaml，固定判据 + 派生用例全过",
                s["stage"] == "await_reviewer" and rep.get("verdict") == "pass"
                and rep["summary"]["total"] > 0
                and rep["summary"]["passed"] == rep["summary"]["total"],
                str(rep.get("summary")) + str(rep.get("exec_error"))[:80])
            s = workflow.step_reviewer(nid, console_dir=cdir)
            vd = s["artifacts"]["verdict"] or {}
            chk("新需求 Reviewer：naming / dialect / write_scope / scan_volume / permission / lineage / test_coverage 七规则全过",
                s["stage"] == "await_final_approval" and vd.get("verdict") == "pass"
                and vd["summary"]["rules_passed"] == vd["summary"]["rules_total"]
                and len(vd["summary"]) and vd["summary"]["rules_total"] == len(reviewer.RULES),
                str(vd.get("reasons"))[:200])
            s = workflow.final_approve(nid, by="李一飞", console_dir=cdir)
            chk("新需求终审交付：done，attempts=1、修复 0，日志含 draft_new_spec 与 approve_spec",
                s["stage"] == "done" and s["status"] == "done" and s["attempts_used"] == 1
                and s["repairs_used"] == 0 and s["final"]["approved_by"] == "李一飞"
                and any(e["action"] == "draft_new_spec" for e in s["steps"]))

            # 起草失败：不落盘、停在 routed_develop
            def _fail(text, **kw):
                raise new_demand.NewDemandError("模拟：两次都未通过校验", errors=["e1"])

            workflow.new_demand.draft_new_spec = _fail
            s2 = workflow.create_session(NEW_TEXT, "data_engineer", console_dir=cdir)
            fid2 = s2["id"]
            workflow.step_router(fid2, console_dir=cdir)
            err_fail = _expect_error(lambda: workflow.step_analyst(fid2, new=True, console_dir=cdir),
                                     "bad_request")
            still = workflow.get_session(fid2, console_dir=cdir)
            chk("新需求起草失败：WorkflowError 透传原因，会话停在 routed_develop，不写 spec / manifest",
                err_fail is not None and "模拟" in str(err_fail)
                and still["stage"] == "routed_develop" and still["spec"] is None
                and still.get("new_demand") is None
                and not (cdir / fid2 / "specs" / "manifest.json").exists())
        finally:
            workflow.new_demand.draft_new_spec = orig_draft

        # ================= 7. 推荐默认采用（真实库 C1） =================
        s = workflow.create_session(entries["C1"]["raw"], "data_engineer", console_dir=cdir)
        cid = s["id"]
        s = workflow.step_router(cid, console_dir=cdir)
        rc = s.get("recommendation") or {}
        chk("C1 原文 → Router 推荐已上线表 adm_custom_disclose_ds（含 SQL），日志 summary 带推荐说明",
            rc.get("hit") is True and (rc.get("recommended") or {}).get("table") == "adm_custom_disclose_ds"
            and (rc.get("recommended") or {}).get("query_ok") is True
            and any("推荐已上线表 adadm.adm_custom_disclose_ds" in (e.get("summary") or "")
                    for e in s["steps"] if e["role"] == "Router"))
        s = workflow.step_analyst(cid, console_dir=cdir)
        chk("step_analyst() 不传 task_id → 优先采用推荐任务 C1（draft_source via_recommend=True）",
            s["stage"] == "spec_draft" and s["task_id"] == "C1"
            and s["draft_source"] == {"kind": "registry", "task_id": "C1", "via_recommend": True}
            and s["spec"]["target"]["table"] == "adm_custom_disclose_ds"
            and any("采用已上线表推荐任务" in (e.get("summary") or "") for e in s["steps"]))

        # ================= 8. HTTP + 页面 =================
        srv = webapp.make_server("127.0.0.1", 0, report_path=tmp / "report.json",
                                 runs_dir=tmp / "runs", specs_dir=tmp / "specs",
                                 tests_dir=tmp / "tests", single_dir=tmp / "single",
                                 console_dir=cdir)
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        workflow.new_demand.draft_new_spec = lambda text, **kw: copy.deepcopy(mock_res)
        try:
            st, html = _http(base, "/")
            chk("页面（1.4.0）：含推荐已有表卡 / 查询 SQL 复制 / 新需求起草入口 / LLM 来源标记 / 轻量提示",
                st == 200 and isinstance(html, str)
                and "推荐已有表" in html and "复制查询 SQL" in html and "rec-sql" in html
                and "按新需求起草（LLM）" in html and "btn-draft-new" in html and "btn-copy-sql" in html
                and "rec-card" in html and "new-req" in html and "draft_source" in html
                and "query_sql" in html and "new: true" in html
                and "采用已上线表推荐" in html and "新需求 · LLM 起草" in html
                and "请先选择任务或按新需求起草" in html)

            st, rj = _http(base, "/api/console/sessions", method="POST",
                           body={"text": NEW_TEXT, "role": "data_engineer"})
            hid = rj["session"]["id"]
            st, rj = _http(base, f"/api/console/sessions/{hid}/router", method="POST", body={})
            chk("HTTP：新需求会话 router → 200，详情含 recommendation（hit=False）",
                st == 200 and rj["session"]["stage"] == "routed_develop"
                and rj["session"]["recommendation"]["hit"] is False)
            st, rj = _http(base, f"/api/console/sessions/{hid}/analyst", method="POST", body={"new": True})
            chk("HTTP：POST analyst {new: true} → 200 spec_draft，draft_source=llm_new，spec 为新任务号",
                st == 200 and rj["session"]["stage"] == "spec_draft"
                and rj["session"]["draft_source"]["kind"] == "llm_new"
                and rj["session"]["spec"]["task_id"] == "N261216_beef")
            st, rj = _http(base, f"/api/console/sessions/{hid}/analyst", method="POST", body={"new": True})
            chk("HTTP：已进 spec_draft 再点 analyst → 409 stage",
                st == 409 and rj["ok"] is False and rj.get("code") == "stage")
            st, rj = _http(base, f"/api/console/sessions/{hid}/ddl-preview", method="POST", body={})
            pv_h = (rj or {}).get("preview") or {}
            chk("HTTP：新需求 ddl-preview → 200，带目标表建表 DDL",
                st == 200 and pv_h.get("ok") is True
                and "CREATE TABLE dev.mid_traffic_channel_1d" in (pv_h.get("target_ddl") or ""))
            st, rj = _http(base, f"/api/console/sessions/{hid}/approve-spec", method="POST",
                           body={"confirmed_by": "HTTP测试员"})
            chk("HTTP：新需求 approve-spec → 200 await_developer，manifest 记新任务号",
                st == 200 and rj["session"]["stage"] == "await_developer"
                and rj["session"]["approval"]["confirmed_by"] == "HTTP测试员"
                and (cdir / hid / "specs" / "manifest.json").exists())
            st, rj = _http(base, "/api/console/sessions", method="POST",
                           body={"text": entries["C1"]["raw"], "role": "data_engineer"})
            cid2 = rj["session"]["id"]
            _http(base, f"/api/console/sessions/{cid2}/router", method="POST", body={})
            st, rj = _http(base, f"/api/console/sessions/{cid2}", method="GET")
            rc2 = (rj.get("session") or {}).get("recommendation") or {}
            st, rj3 = _http(base, f"/api/console/sessions/{cid2}/analyst", method="POST", body={})
            chk("HTTP：C1 会话详情带推荐卡数据（query_sql / sample_rows），POST analyst {} 自动采用推荐任务",
                st == 200 and (rc2.get("recommended") or {}).get("query_ok") is True
                and "SELECT " in (rc2.get("recommended") or {}).get("query_sql", "")
                and rj3["session"]["task_id"] == "C1"
                and rj3["session"]["draft_source"]["via_recommend"] is True)
        finally:
            srv.shutdown()
            srv.server_close()
            th.join(timeout=5)
            workflow.new_demand.draft_new_spec = orig_draft
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print(f"\n{ok} / {total} 通过")
    return 0 if ok == total else 1


if __name__ == "__main__":
    raise SystemExit(main())
