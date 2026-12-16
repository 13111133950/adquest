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
  7d_avg）、比率派生（NULLIF 防除零）、按列过滤聚合（CASE WHEN sum/max）、星型 LEFT JOIN（右表先按
  join keys 聚合）；覆盖 B1–B5 与 C1–C4（共 9 条可自动建，A3/A4/A5 仍显式 DeveloperError）；
  Tester 对应派生 window_recompute / avg_recompute / ratio_safe / join_row_count / source_recompute /
  source_ratio / diff_source / semantic_metric_sync / semantic_loader_shape 用例
- harness.py               —— 阶段 7 Harness 运行时加固：显式状态图（NODES / EDGES / transition）；
                              检查点 checkpoint.json（每节点原子落盘，resume 校验产物 sha256 跳已完成节点）；
                              上下文契约（每角色只拿声明输入，拒对话性键）；Budget 步数/token/成本硬上限；
                              trace 逐事件 model / tokens / latency_ms / cost_cny / ok / inputs + 产物 sha；
                              replay_trace 逐跳回放；读前审批校验（analyst.verify_approval）
- 14 份冻结 spec 落 build/devagent/specs（analyst --freeze --confirm，sha256 manifest）；
  tests.yaml / report.json 落 build/devagent/tests/<task_id>/（均在 gitignore 的 build/ 下）

阶段 8 跑批与作品化后续落地；A3/A4/A5 执行覆盖待扩（A 类多源汇聚 / 窗口展开 / 维表 join 形态）。
"""

__version__ = "0.8.0"
