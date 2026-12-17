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
- `spec/validate.py` / `spec.schema.json` —— 任务号正则放行 `N\\d{6}_[a-z0-9]{4}`，新任务号跳过 tasks.yaml 对照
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

阶段 8.8（2026-12-16 左侧竖向 Agent 工作流实时进度）：
- `webapp_page.py` —— 侧边栏「Agent 编队」名单替换为竖向工作流节点 `#side-flow`（`sideFlowModel` / `renderSideFlow`）：
  需求受理 → Router → Analyst → 审批① → Developer → Tester → Reviewer → 审批② → 审批③ → 交付完成，
  `done` 绿勾 / `active` 脉冲（人工节点琥珀）/ `error` 红 / `pending` / `skip`，节点副文案实时摘要；
  右上进度标签 `未开始 / 3 / 10 / 执行中… / 已交付`（`busyOn/busyOff` 同步）；修 stale 文案「0 外部模型调用」
- 自测：`eval/test_devagent_console.py` 页面断言补 `side-flow` / `Agent 工作流` / `sf-node`（74/74 不变）

阶段 8.9（2026-12-16 审批/结果透明化 + 交付即上线，webapp 1.4.1）：
- `workflow.py` —— `_hive_type` / `_sql_comment` / `_hive_target_ddl` / `_source_ddl` 统一 HiveSQL 口径
  （`CREATE TABLE IF NOT EXISTS adadm.<target>`、每列 `COMMENT`、表 `COMMENT`、`PARTITIONED BY (dt STRING COMMENT …)`、
  `STORED AS PARQUET;`）；`ddl_preview` 增 `sandbox_ddl` 保留 DuckDB 沙箱 DDL；`DEFAULT_OPERATOR = 数据研发工程师`
  （全部审批省略操作人 / 确认人 / 终审人默认该值）；新增 `publish_delivery`：`final_approve` 在底库事务内重放
  冻结产物（`dev.` → `adadm.`）发布目标表（幂等，已上线跳过，失败记 `final.published.error` 不回滚交付），
  支持 `ADQUEST_BASE_DB` / `ADQUEST_NO_PUBLISH` 测试隔离
- `demand.py` —— `recommend` 点名表名补底库已上线物理表（新需求交付表未登记语义层也能点名推荐）；`_db_path` 用 `base_db_path()`
- `sandbox.py` —— `base_db_path()`（`ADQUEST_BASE_DB` 覆写底库路径）
- `webapp.py` 1.4.1 —— 审批参数省略默认数据研发工程师；`final-approve` 返回/记录发布结果
- `webapp_page.py` —— 审批① HiveSQL DDL 预览（无确认人输入）；删侧栏左下引擎卡；③ Developer 主展示加工口径（LOAD SQL）+
  建表 DDL 折叠；④ Tester 固定判据表 + 用例明细 + 每条 SQL；⑤ Reviewer 七规则核查依据表（`RULE_DESC` / `ruleEvidence`）；
  审批②/③ 无操作人/终审人输入；交付完成与侧栏显示「已上线 adadm.X（N 行）」
- 自测：`eval/test_devagent_new_demand.py` 42 → 44/44；`test_devagent_console.py` 74/74；`stage8` 55/55；`gate_auto` 15/15

阶段 8.10（2026-12-16 人工确认卡点 + 返回上一步 + 可手工改 SQL/DDL + 用语规范，webapp 1.4.2）：
- `workflow.py` —— 状态机增加三个「人工确认」阶段：③ 产物 `await_developer_confirm`（`confirm_developer`，可传
  `ddl_sql` / `load_sql` 手工修改，改动需过 `developer.validate_output` 静态校验否则 400 草案不变；记录
  `edited / edited_by / ddl_sha256 / load_sha256 / confirmed_by`）、④ 结果 `await_tester_confirm`（`confirm_tester`）、
  ⑤ 裁决 `await_reviewer_confirm`（`confirm_reviewer`：pass → `await_final_approval`；reject → `await_repair_decision`
  或修复用尽 `human_required`）；`step_developer / step_tester / step_reviewer` 跑完都停在确认阶段不自动跳步；
  新增 `step_back`（`BACK_MAP` 确定性前驱 + `await_repair_decision` 按 verdict 动态判定；回到 spec_draft 解冻
  manifest / 删 spec / tests.yaml / attempts；回到 await_developer 清 ddl/load/tester_report/verdict 并重置 attempt 记录；
  终态 done/exit/spec_rejected/human_required 不支持）；`_detail` 增 `can_back / back_to`；日志新增
  `confirm_developer / confirm_tester / confirm_reviewer / step_back`；文案「规格」→「DDL」（重起草正则保留
  「规格」别名兼容）
- `webapp.py` 1.4.2 —— 新增 `POST .../confirm-developer`（`{ddl_sql?, load_sql?, by?}`）、`confirm-tester`、
  `confirm-reviewer`、`back` 四个动作
- `webapp_page.py` —— 会话条 `#btn-back`（返回上一步，带确认）；命中已有需求且表已上线时推荐卡主按钮改
  「📋 复制查询 SQL 直接取数」，新建入口收进 `<details class="new-build">`「仍要新建表 / 重新开发（不推荐）」折叠；
  三个确认面板：③ `#dev-ddl` / `#dev-load` 可编辑 textarea + `#btn-confirm-dev`、④ `#btn-confirm-tester`、
  ⑤ `#btn-confirm-reviewer`；`STAGE_LABEL` / 侧栏 `sideFlowModel` / `nodeStates` 补三阶段；页面 39 处「规格」→「DDL」
- `demand.py / router.py / spec/analyst.py / spec/new_demand.py / spec/validate.py` —— 用户可见文案同步「规格」→「DDL」
- `caliber.py` —— 表集合核验：语义层表必须齐全（缺表失败），库内另有未登记语义层的表（交付上线新表 / 生产库未建模表）
  只提示不判失败
- 自测：`eval/test_devagent_new_demand.py` 44 → 48/48；`test_devagent_console.py` 74 → 87/87（新增 confirm_* /
  step_back / 手工改 SQL 合法与非法 / HTTP back 链）；`stage8` 55/55；`gate_auto` 15/15；stage1–7 + bc 全绿；
  内嵌 JS `node --check` 通过

阶段 8.11（2026-12-16 可编辑 HiveSQL DDL 为核心的审批① + 动态流程图 + 报告内嵌确认框，webapp 1.4.3）：
- `workflow.py` —— 新增 `ddl_sync(spec, ddl)`：解析审批① 的 HiveSQL 建表 DDL（`_parse_hive_ddl` / `_hive_to_spec_type`，
  列 名+类型+COMMENT、`DECIMAL(p,s)`、`PARTITIONED BY (dt …)`、忽略 `--` 注释行）→ 反向同步 spec JSON：改列
  COMMENT / 类型 / 列顺序、改目标表名（已注册任务不可改，校验层前缀与合法表名）、删列（粒度键与 build 依赖拒绝）、
  有 build 时列改名同步 `day_columns / window / ratio / add / joins / output_columns` 引用（`_ddl_rename_in_build`）、
  删列同步移除（`_ddl_drop_in_build`）；新增列：有 build 要求去 JSON 的 build 声明来源/聚合，最小闭环只允许源表
  `query` 列或已授权 `restricted` 列；**无 build（A1 最小闭环）的自动派生度量列**（`developer.plan_build` 推出、
  不在 `output_columns` 中的列）类型/COMMENT 由语义层决定、只读，改动报错提示可改输出列；不同步 metrics/mapping；
  以 `analyst.assert_valid` + `ddl_preview` 兜底；返回 `{spec, preview, changes}`；非法 DDL 抛 WorkflowError(bad_request)
- `developer.py` —— `plan_build` 最小闭环分支：`output_columns` 里的输出列 type/cn 以规格为准（此前取源表语义层），
  保证改 DDL 注释/类型同步 JSON 后 `ddl_preview` 立即反映；未在 output_columns 中的自动派生度量列仍取语义层
- `webapp.py` 1.4.3 —— 新增 `POST .../ddl-sync`（`{spec?, ddl}` → `{ok, spec, preview, changes}`，不落盘）
- `webapp_page.py` —— **布局**：左栏 242→332px 全给 `AGENT 工作流 · 动态流程图`（`renderSideFlow` 重写为 SVG：
  `viewBox 0 0 300 H`，主链 9 节点 + Reviewer 右侧紧凑卡「审批②」+ 其底部回环到 Developer 的虚线 `ff-loop`
  （live 时带箭头与流动动画），渐变描边/脉冲/已完成绿/人工卡点琥珀虚线/error 红/skip 半透；进度条 + 图例；
  点击 live 节点滚到确认面板）；删除左侧「工作区」导航，工作区切换（交互工作台 / 评测看板）移到顶栏右上角
  `#ws-tabs`（`.ws-tab` 分段控件）；**审批①**：核心交互改为可编辑 HiveSQL DDL `#spec-ddl-edit`
  （`renderDdlPreview` 重写：`setDdl/keepText/keepStatus/keepNote`），输入 debounce 420ms 调 `ddl-sync`
  （`syncDdlNow`：`ddlSeq` 防乱序回写，成功同步 `specDraft` 与 JSON 文本、刷新 spec-tile、状态显示
  「JSON 已同步 · 改动 N 处」），失败显示原因并保持 `ddlDirty`；JSON 收进默认折叠
  `<details class="spec-json-fold">`（高级模式），改 JSON debounce 调 `ddl-preview` 反向刷新 DDL；
  `btn-approve-spec` 前若 `ddlDirty` 先强制同步、不通过则拦下冻结；源表 DDL 收进 `<details>`；
  **命中已有需求**：新建折叠内改成两路径并列 `.nb-opt`——①「复用任务模板：按 X 起草」（`#btn-use-rec`，
  不调模型秒出）②「LLM 全新起草：按本次需求原文从零生成」（`#btn-draft-new`，4–10 秒，结构可能不同），各带说明；
  **确认框内嵌报告**：抽 `testerReportInner(rep)` / `reviewerVerdictInner(v)`，④ `await_tester_confirm` 框内嵌
  Tester 报告（`#hcheck-tester-report`）、⑤ `await_reviewer_confirm` 框内嵌 Reviewer 裁决
  （`#hcheck-reviewer-report`）、审批② 打回面板 `<details>` 展开裁决明细、终审框内嵌两份报告，
  按钮放标题右侧 `.hcheck-btn`；卡列表不再重复展示这些报告；
  **doAction 第 4 参 btn**：点击后禁用 + `⏳ 文案`（`analyst new` → LLM 起草中… 等），`toast(msg, isErr, sticky)`
  支持常驻提示、`busyOn` 同步 flash+toast；所有动作按钮传 btn
- 自测：`eval/test_devagent_console.py` 87 → 96/96（新增 ddl_sync 往返/改注释/改类型/删列/自动派生列只读/拒绝项、
  HTTP ddl-sync 与非法 DDL、页面 1.4.3 元素）；`test_devagent_new_demand.py` 48 → 53/53（带 build 的
  ddl_sync 改注释/改名同步 build 引用/删列/乱加列被拒）；stage1–8 + bc + gate_auto 全绿；内嵌 JS `node --check` 通过

阶段 8.12（2026-12-17 命中已有需求后的新表入口 + 授权受限列静态校验修复 + 预演静态校验 + 执行后恢复滚动，webapp 1.4.4）：
- `webapp_page.py` —— 推荐卡主操作区直接露出按钮「✨ 按新需求起草新 DDL（LLM）」（`#btn-draft-new`，与「📋 复制查询 SQL 直接取数」并列，
  不再藏在折叠里）；折叠内保留「复用任务模板」`#btn-use-rec` 与 LLM 路径说明；审批① 来源徽标增
  「按新需求起草 · 命中已有任务优先按模板创建」；新增 `keepViewport(saved)`：`doAction` 执行前记录 `window.scrollY`，
  重渲染后恢复（页面变短时回到当前确认面板顶部而不是沉到最底），修复「每步确认后跳到页面最下面」
- `workflow.py` —— `step_analyst(new=True)`：若 Router 推荐命中已有需求（`recommendation.hit`，取 `recommended.task_id`
  或 `task_id`）且该任务是单表任务，**优先按命中任务模板创建 DDL**（不调 LLM；`draft_source = {kind: registry,
  from_new_request: True}`，`new_demand = {mode: hit_task_first, hit_task_id}`，日志 summary 记「优先按任务 X 模板创建」）；
  命中任务模板不可用（非单表 / 校验失败）才退回 `new_demand.draft_new_spec` LLM 起草并记 `new_demand.hit_task_skipped`
- `developer.py` —— `_extended_schema_and_whitelist(plan, authorized)`：把规格 `restricted_columns` 显式授权、且存在于源表
  schema 的受限列补进对应表的校验白名单（仅 devagent 校验用，不改 `build/whitelist.json`）。修复「授权受限列（pay_amt /
  principle_name）在带别名或 join 派生表的 SQL 中被 R3_COLUMN 误报不在白名单」导致 freeze 后 Developer 反复失败
  （2026-12-17 会话 N261217_dda9 实测）
- `spec/new_demand.py` —— `validate_new_spec` 预演加入 `developer.validate_output`（静态校验：R3 白名单 / R5 方言 /
  R4 受限列 / 命名等），LLM 草案不合规在起草阶段就带错误重试，不再等冻结后才在 Developer 报错
- 自测：`eval/test_devagent_console.py` 96 → 97/97（1.4.4 页面元素：按钮露出顺序 / `keepViewport` / 来源徽标文案）；
  `eval/test_devagent_new_demand.py` 53 → 57/57（join 派生表 + 授权受限列静态校验回归 / 未授权受限列预演即拦 /
  命中已有需求 new=True 优先命中任务模板 / 模板不可用回退 LLM）；stage1–8 + bc + gate_auto 全绿；Node `--check` 通过

阶段 8.13（2026-12-17）：
- 推荐卡主操作区只留「复制查询 SQL 直接取数」；「✨ 按新需求起草新 DDL（LLM）」收进「仍要新建表 / 重新开发」折叠，
  折叠内原「复用任务模板 / LLM 全新起草」两张说明卡与 `btn-use-rec` 移除（命中已有任务优先按模板创建已合并进新按钮）
- 页面执行 / 确认后统一滚回「执行链路」顶部（`#bench-exec-head`，`scrollToExecHead` 扣顶栏高度），
  替代原 `keepViewport`（恢复原阅读位置仍会停在页面靠下的确认按钮处）
- 自测：`eval/test_devagent_console.py` 97/97、`eval/test_devagent_new_demand.py` 57/57（页面 1.4.5 断言）；stage1–8 + bc + gate_auto 全绿

阶段 8.14（2026-12-17，P0-1 / P1-2 / last_n 三项）：
- `semantic_register.py`（P0-1）—— 交付表发布上线后**自动登记语义库**：`workflow.publish_delivery` 成功且落真实底库
  （非 `ADQUEST_BASE_DB` 临时副本）时调用 `register`：从真库体检（表存在 / 列合法 / grain 键 count distinct 唯一 /
  无全 NULL 列 / 前缀 mid·adm·dim）→ 导 `data/<table>.csv` → 追加 `sql/schema.sql` DDL → 往 `semantic/tables.yaml`
  的 `joins:` 前插表条目（列从真库实际结构派生、中文名取 spec `output_columns`、restricted 列标 exposure、
  唯一键取 grain 键）→ 重生成 `sql/schema_hive.sql` → 跑 `semantic/loader.py` + `scripts/check_naming.py` 验证；
  任一不过逐字节回滚三份文本并删 csv（发布本身不回滚）。指标不自动登记（口径须业务确认）。
  `scripts/load.py` 去 `== 22` 硬断言改 `≥22` + 每表必须有 CSV；`eval/test_service.py` `/health` 表总数改 `≥22`
- `developer.py`（P1-2）—— Developer **默认走生成档模型**（`ADQUEST_DEV_MODE` 默认 `llm`）：`llm_generate` 把冻结规格 +
  建表计划 + 源表列 + 窗口 + 授权受限列 + 上一轮错误/评审打回理由交给 `qwen4-35b-a3b`（T=0，拒升级档 Max），
  输出 JSON `{ddl_sql, load_sql}`；静态校验（`validate_output`，新增缺列检查）或沙箱执行（`execute_fn`，每轮新
  `Sandbox` 拷干净底库）不过就把错误清单回喂重写（≤2 轮），仍不过抛 `DeveloperError` 不静默退回确定性；
  `ADQUEST_DEV_MODE=deterministic` 保留确定性构建为单测/离线基线注入（8 个 devagent 测试 + `devagent_gate.py --offline`
  自动注入）；`run_spec` 结果带 `generation`（generated_by/model/attempts/usage）与 `usage` 供 loop 预算计费；
  `workflow.step_developer` 记 generation 并在日志写明 LLM(model·第 N 轮) 或确定性注入；`devagent_gate.py` 结果卡
  限制文案改为「模型口径」（非 offline 多 Agent 与单 Agent 同模型）
- `resolve_window` / `spec/new_demand.py`（last_n 口径，2026-12-17）—— ① `last_n` 改按源表**真实分区**取末 N 个
  （`recent_partitions`，`basis: partitions`；无分区清单退回日历天减法并标 `basis: calendar`），Tester 复用同一实现；
  ② `new_demand.normalize_spec` 从需求原文确定性抽取「最近 N 天」（含中文数字「三十」等）覆盖模型给的
  `refresh_range`，模型给 full 也纠正

- 8.15 页面再迭代（webapp 1.5.0，2026-12-17）：左侧 Agent 工作流 SVG 与右侧执行链路重合 → 移除，左侧改**会话管理**
  （`renderSideSessions`：会话列表 + 当前高亮 + ＋新需求 / 显示已归档 / 归档 / 删除；主区 session-bar 移除）；
  左上品牌 `ADQUEST` → **数据梦工厂**；审批①「让 Analyst 重起草」去 primary 高亮；③ Developer 产物卡核心产物 =
  加工口径（LOAD SQL），前端 `fmtSql` 格式化单行 LLM SQL（只改展示、不动落盘产物/sha）；修复上线报
  `Table ... does not exist`：`_rewrite_sql_to_adadm` 从按行删 CREATE SCHEMA 改为按语句删（P1-2 LLM 的 ddl.sql
  是单行多语句，按行会把 CREATE TABLE 一起吞掉）。
  另加 `workflow.republish_session` + `POST .../republish` + 交付完成卡「🔄 重试发布上线」（done 且上线失败可重试，幂等）。
- `webapp_page.py`（8.15）：会话管理侧栏（`.sess-item` / `#side-sessions`）、`fmtSql` SQL 格式化（SELECT 列表 /
  CREATE TABLE 列清单逐行缩进、子句换行、字符串字面量遮蔽保护）、③ 产物卡重构、审批① 重起草按钮改普通 btn。

- 8.16 模板草案改 DDL 另建新表 + 页面收紧（webapp 1.5.1，2026-12-17）：审批① 允许改目标表名 /
  粒度 / 指标 / 来源 → 自动另起新任务号（N…）按新表走冻结与下游（Tester tests.yaml 按冻结 spec
  动态派生；未偏离任务集时仍保持原任务号）；redraft 支持「粒度改为 …」；前端加表粒度输入行
  （`#spec-grain-edit`）、derived 来源徽标；会话阶段条 / 左侧会话卡片收紧（需求摘要 3 行 clamp）。

- 8.17 修复自动登记 GBK 回滚 + 左侧会话卡片改版（webapp 1.5.2，2026-12-17）：`semantic_register._run`
  子进程强制 `PYTHONIOENCODING=utf-8` / `PYTHONUTF8=1`（Windows webapp 子进程 GBK 下 `loader.py`
  打印非 GBK 字符抛 UnicodeEncodeError 被误判校验失败并回滚登记）；`loader.py` / `check_naming.py`
  输出标记改 ASCII `[OK]` / `[FAIL]`；侧栏 332 → 244px，会话卡片去掉左上角会话号、时间挪到左上角、
  去掉底部 `task_id · 时间` 行、需求摘要 3 → 2 行 clamp；真实库 `adadm.mid_buy_convert_group_1d`
  重发上线并完成语义库登记（23 表）。自测 console 105/105、ui_cdp 14/14、semantic_register 10/10。

阶段 0–8.17 已收口（2026-12-17）。阶段 8.14（P0-1 / P1-2 / last_n）、8.15（页面再迭代）同日完成。
"""

__version__ = "0.16.3"
