"""项目一 · 数据研发全链路多 Agent（devagent）。

adquest 仓内子 agent（2026-12-16 定，见飞书《项目一 数据研发全链路多 Agent 执行计划》
token AYZgdDysToNoRYxkD0ocVYTGnjb）。与项目二（generation / retrieval / service）
共用同一仓库、语义层（semantic/）、静态校验与评测门禁；本包只承载多 Agent 编排与 harness。

已交付（2026-12-16，阶段 0–7 收口 + B/C 类执行覆盖扩展）：
- eval/tasks.yaml          —— 20 条任务集（A/B/C/D 各 5 条，逐条带可执行判据）
- spec/spec.schema.json    —— 任务规格契约 spec.json（v1 冻结版；refresh_range 必填）
- spec/validate.py         —— 规格校验器（字段 / 命名 / 语义层对照 / 回刷范围 / 原文留档）
- spec/analyst.py          —— Analyst：需求原文 → spec 草案 → 人工确认后冻结（sha256 清单）
- sandbox.py               —— 阶段 2 沙箱：每 run 一份 work.duckdb、工具白名单、
                              读写分离（adadm 只读 / 写只落工作 schema dev）、
                              PII / restricted 列权限守卫
- developer.py             —— 阶段 3 Developer 最小闭环：冻结 spec + 语义层检索片段 →
                              ddl.sql / load.sql → 静态校验（R1–R19 + 命名 + 方言）→
                              沙箱执行（A1：单源表分组汇总；其余形态显式抛错）
- tester.py                —— 阶段 4 Tester：只拿 SQL + 规格 + 沙箱 → 生成 20 份 tests.yaml
                              （固定判据原样留档 + 派生用例）→ 自建沙箱副本重放 →
                              report.json（期望/实际/证据 SQL/差异行样例）
- reviewer.py              —— 阶段 5 Reviewer：七类确定性规则（naming / dialect / write_scope /
                              scan_volume / permission / lineage / test_coverage）→ verdict.json
                              （pass / reject + 理由）；rubric 只留语义一项
- rubric.py                —— 语义 rubric：裁判异族（deepseek / glm 来自 models.yaml judging）
                              + 换序双判（spec_first / sql_first 各判一次，翻面即不算过）
- loop.py                  —— 阶段 5 有限次修复循环：Analyst 只跑 1 次 → Developer ↔ Tester ↔
                              Reviewer，限 2 次打回后转人工；feedback.json 只带最新理由；
                              state.json / trace.jsonl / verdict.json 落 runs/<run_id>/
- router.py                —— 阶段 6 Router 入口：六类意图 + 主体鉴权（内部角色 / 外部只收需求单或转人工 /
                              未知角色越权）+ D 类 5 条判据（歧义反问给选项 / PII·粒度·非日分区拒答给替代 /
                              指标诊断转项目二并实检入口可达）；只做入口判断不产 SQL（sql=None），
                              route.json 落盘；develop 且匹配已注册任务才可 dispatch 进阶段 5 循环
- build 计划（阶段 3 扩展，spec 可选 build 块）：多源合并（UNION ALL 防扇出）、滚动窗口（1d/7d/30d +
  7d_avg）、比率派生（NULLIF 防除零）、按列过滤聚合（CASE WHEN sum/max/count_distinct）、星型 LEFT JOIN 与
  维表链带入列（右表按 join keys 聚合先防扇出；维表按唯一键连接带列）、add_columns 加法派生、
  reconcile_columns 显式对账（report/zero）；覆盖 14/14 单表任务（A2/A3/A4/A5 + B1–B5 + C1–C4 全部可自动建，
  A1 走最小闭环；0 manual 固定判据）；
  Tester 对应派生 window_recompute / avg_recompute / ratio_safe / join_row_count / join_fanout /
  dim_lookup / value_coverage / source_recompute / source_ratio / reconcile_source / diff_source /
  static.filter_literals / semantic_metric_sync / semantic_loader_shape 用例
- harness.py               —— 阶段 7 Harness 运行时加固：显式状态图（NODES / EDGES / transition）；
                              检查点 checkpoint.json（每节点原子落盘，resume 校验产物 sha256 跳已完成节点）；
                              上下文契约（每角色只拿声明输入，拒对话性键）；Budget 步数/token/成本硬上限；
                              trace 逐事件 model / tokens / latency_ms / cost_cny / ok / inputs + 产物 sha；
                              replay_trace 逐跳回放；读前审批校验（analyst.verify_approval）
- 14 份冻结 spec 落 build/devagent/specs（analyst --freeze --confirm，sha256 manifest）；
  tests.yaml / report.json 落 build/devagent/tests/<task_id>/（均在 gitignore 的 build/ 下）

阶段 8（2026-12-16 收口）：
- batch.py               —— 20 条任务 ×3 跑批（14 单表 loop + C5 四条守卫子进程 + D1–D5 出口）+
                             单 Agent 同题对照（同生成档 qwen4-35b-a3b，一次 prompt，输入=需求原文+冻结 spec+
                             语义层 Top 8 片段+数据窗口，不给 tests.yaml；判分静态→执行→既有 tests.yaml→
                             Reviewer 七规则）+ 汇总/对照口径（一次通过率、一致率、人工干预、自修成功率 N/A）
- webapp.py              —— 本地 HTML 演示服务（标准库 HTTP，零外部依赖）：/、/health、/api/report、
                             /api/tasks、/api/task/<id>、POST /api/run/<id>（现场跑一条落 demo_ 目录）；
                             启动 `python -m adquest.devagent.webapp` → http://127.0.0.1:8760
- eval/devagent_gate.py  —— 一键门禁 `uv run python eval/devagent_gate.py [--offline]` → 结果卡
                             build/devagent_gate_card.md + report.json（与项目二 build/gate_card.md 分开）
- eval/test_devagent_stage8.py —— 阶段 8 自测 55/55（口径/判分/门禁离线端到端/服务端点）

阶段 8.5（2026-12-16 交互工作台）：
- workflow.py            —— 交互工作台会话状态机：输入需求 → ① Router → ② Analyst 起草 →
                              人工审批① 自然语言重起草（redraft_spec：换任务 / 输出列与指标增删 / 追加验收）+
                              确认冻结（approve_spec / reject_spec）→ ③ Developer → ④ Tester →
                              ⑤ Reviewer → 人工审批② 打回重修 / 转人工（decide_repair）→
                              人工审批③ 终审放行（final_approve）→ done；每步只跑一环，会话产物落
                              runs/console/<sid>/（session.json / trace.jsonl / specs / tests / attempts / sandboxes）
- webapp_page.py         —— 本地服务单页（两页签：默认「交互工作台」+「评测看板」；需求框 Enter 提交 + 错误 toast）
- webapp.py              —— 1.2.0：新增 /api/console/tasks、/api/console/sessions、/api/console/sessions/<sid>、
                              POST /api/console/sessions、POST /api/console/sessions/<sid>/<action> 十个动作；/health 增 console
- eval/test_devagent_console.py —— 阶段 8.5 自测 60/60（状态机各卡点 / 自然语言重起草 / 打回重修 / 修复上限 / 真服务端点端到端）

阶段 8.6（2026-12-16 门禁自动核验 + 工作台缺口 + 云端前视觉改版）：
- `generation/llm.py` 新增 LLM 调用台账 `audit()`（环境变量 `ADQUEST_LLM_AUDIT` 设置时追加 JSONL）：
  `call_request` / `call_done` / `escalation_request`；`model == ESCALATE_MODEL` 仍先记台账再抛
  `NeedsApproval`，不改变任何调用决策
- `src/adquest/devagent/caliber.py` —— 口径核验器（read_only 打开 DuckDB，7 项：表集合 / 字段名·顺序·类型 /
  唯一键 count distinct 对账 / dt 非空且分区连续 / known_gaps 全 NULL↔登记 / 指标 formal 字段·窗口可解析 /
  指标 grains ↔ 表 *_id 列）；CLI `python -m adquest.devagent.caliber --db <path> [--json]`；合成库 7/7
- `eval/devagent_gate.py` —— 门禁边界两项自动核验：升级率（LLM 调用台账，升级请求/(调用+升级请求) ≤
  `config/models.yaml` `sql_generation.gates.escalation_rate_max`）、真实库口径（`--prod-db` /
  `ADQUEST_PROD_DB` 接入生产库快照跑 caliber）；无调用/未接入仍标「未自动核验」并写明合成库自洽 N/N；
  报告新增 `boundary` 块
- `workflow.py` —— 重起草口语写法扩展（把字句 / 后置定语 / 删除验收 等）；会话归档 / 取消归档 / 删除；
  `list_sessions(include_archived=)`；`ddl_preview(spec)` 生成目标表建表 DDL（与 Developer 实际生成一致）+
  源表结构 DDL，会话详情带 `ddl_preview`；`webapp.py` 1.3.0 增 archive / delete / ddl-preview 端点与列表过滤；
  新建会话省略 role 默认 data_engineer（拥有全流程权限）
- `webapp_page.py` —— 浅色玻璃拟态 + 柔和渐变背景 + 左侧导航（品牌 / 页签 / 6 Agent 编队 / 引擎在线卡）+
  顶栏 + Hero + 渐变边框输入卡（不设角色选择入口，固定数据研发工程师身份）+ 会话条（＋新需求 / 归档 / 删除 /
  显示已归档）+ 6 节点执行链路 + 审批① spec 摘要 tiles + 目标表/源表 DDL 预览（随 JSON 编辑实时刷新）+
  快捷指令 chips + 产物卡 + trace 日志 + 浅色重样式评测看板（纯手写无外链）
- 自测：`eval/test_devagent_gate_auto.py` 15/15、`eval/test_devagent_console.py` 74/74、
  `eval/test_devagent_stage8.py` 55/55

阶段 8.7（2026-12-16 新需求 LLM 起草（方案 A）+ 已有需求相似度推荐已上线表与查询 SQL）：
- `spec/new_demand.py` —— 新需求起草：生成档 `qwen4-35b-a3b`（绝不升 Max，`NeedsApproval` 透传）按语义层目录
  起草精简 JSON（target / source_tables / metrics / refresh_range / build / restricted_columns?）；
  `normalize_spec` 补全 task_id（`N<yymmdd>_<4位hex>`）/ output_columns（类型中文名从语义层派生）/
  acceptance（按 build 生成，对齐 tester 覆盖关键词）；`validate_new_spec` = `validate_spec` +
  Developer 预演（`plan_build/build_ddl/_source_span/resolve_window/build_load_sql`，不执行）+
  `tester.derive_tests` 固定判据无 manual；失败带错误回喂重试（默认 2 次，temperature=0），仍失败
  `NewDemandError` 草案不落盘；留档 usage/log
- `spec/validate.py` / `spec.schema.json` —— 任务号正则放行 `N\d{6}_[a-z0-9]{4}`，新任务号跳过 tasks.yaml 对照
- `demand.py` —— 已有需求相似度命中（SequenceMatcher 归一化相似度 > 90%，精确命中/点名表名 = 1.0）+
  已上线表推荐：`table_status` 只读查 `adadm.<table>`（有数据才算上线）；命中且上线 → 推荐已有表 +
  只选 `exposure=query` 列、近 7 分区、LIMIT 200 的查询 SQL，并只读实测返回行数与前 3 行样例；
  命中未上线不推荐直查；未命中但点名已上线表也推荐；都不命中提示按新需求起草
- `tester.py` —— `generate_tests(..., entry=)` 支持新任务号（由调用方传最小 entry）
- `analyst.py` —— `_build_output_columns` 增维表 join 带入列类型元数据查找
- `workflow.py` —— 会话增 `recommendation / draft_source / new_demand`；`step_router` 算推荐并写日志；
  `step_analyst(sid, task_id=None, new=False)` 新需求走 LLM 起草，否则优先采用推荐任务（`via_recommend`）；
  `redraft_spec` 支持新需求「重新起草」重置回 LLM 初稿；`approve_spec` 对新需求生成 tests.yaml + manifest 确认
- `webapp.py` 1.4.0 —— `POST /api/console/sessions/<sid>/analyst` 支持 `{task_id?}` 或 `{new: true}`
- `webapp_page.py` —— 推荐已有表卡（SQL / 复制 / 实测结果与样例行 / 用推荐表起草规格 / 按新需求起草（LLM））、
  新需求入口与候选目标表上线徽标、审批① 来源标记（新需求 · LLM 起草 或 采用已上线表推荐）、结果卡来源 pill
- 自测：`eval/test_devagent_new_demand.py` 42/42；回归 `test_devagent_console.py` 74/74、
  `test_devagent_stage8.py` 55/55、`test_devagent_gate_auto.py` 15/15

阶段 0–8.7 已收口（2026-12-16）。
"""

__version__ = "0.14.0"
