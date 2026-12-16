"""项目一 · 数据研发全链路多 Agent（devagent）。

adquest 仓内子 agent（2026-12-16 定，见飞书《项目一 数据研发全链路多 Agent 执行计划》
token AYZgdDysToNoRYxkD0ocVYTGnjb）。与项目二（generation / retrieval / service）
共用同一仓库、语义层（semantic/）、静态校验与评测门禁；本包只承载多 Agent 编排与 harness。

已交付（2026-12-16，阶段 0–3 收口）：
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

Tester / Reviewer / Router 与 harness 要件（阶段 4–8）后续逐个落地。
"""

__version__ = "0.3.0"
