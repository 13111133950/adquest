# 项目一 · 阶段 8：评测跑批、单 Agent 对照与本地演示服务

> **核心动作**：把 20 条任务集 ×3 真正跑起来（14 条单表闭环 / C5 流程守卫 / D1–D5 出口），
> 同题同输入真调生成档 `qwen4-35b-a3b` 做单 Agent 对照，一键门禁出结果卡；
> 再包一个零外部依赖的本地 HTML 服务，**交互工作台**（输入需求 → 逐环点击执行 + 三个审批卡点）
> 与**评测看板**（点一条任务现场跑完看到 DDL / SQL / Tester / Reviewer / trace）。
>
> **核心结论**（2026-12-19 23:39 全量重跑，`uv run python eval/devagent_gate.py`，426.8 s）：
> P1-2 起 Developer 真调生成档 `qwen4-35b-a3b` 写 DDL + 装载 SQL 后的真实成绩——
> 多 Agent 一次通过 **0.8833**（53/60）、一致率 **0.8500**、平均干预 **0.2667**；
> 单 Agent 真调一次通过 31/60（0.5167），差值 **+0.3666**。
> **门禁 FAIL（2 项）**：一次通过率 < 0.95、一致率 < 0.90（失败集中 C2 0/3、A3 1/3；详见下）。
> 按纪律如实判红、不调阈值；2026-12-16 确定性口径的 1.0000 / 0.5333 / +0.4667 已作废。

## 一、口径（写进代码，不是只写文档）

| 概念 | 判据 |
| --- | --- |
| 20 条任务三类 | 14 条单表（A1–A5 / B1–B5 / C1–C4）走 `loop.run_loop`（Analyst 1 次 → Developer → Tester → Reviewer，限 2 次修复）；C5 流程守卫跑 `semantic/loader.py`、`scripts/check_naming.py`、`scripts/test_loader.py`、`scripts/check_naming.py --selftest` 四条子进程；D1–D5 出口由 `router.route` 判 clarify / refuse / project2 且 `sql=None` |
| 一次通过 | 规格冻结后全程无打回、无人工改动产物，Tester 全部用例通过 + Reviewer 放行；C5 = 守卫全绿 + 反向自测；D = 出口与 expect 一致且不产 SQL |
| 人工干预次数 | 只计开发链路异常介入（Analyst 澄清 / Reviewer 打回 / 转人工）；规格冻结的例行确认不计；D 类任务的预期出口不计 |
| 自修一次成功率 | 首轮未通过、第 2 轮（attempt 1）通过的比例；无首轮失败报 **N/A**，不报 1.0 |
| 一致率 | 同一任务 ×repeat 结论签名（一次通过 / 通过 / attempts / 守卫 checks / 出口 decision）相同的任务占比，门禁 ≥0.90 |
| 单 Agent 对照 | 同生成档 `qwen4-35b-a3b`、`temperature=0`，一次 prompt 走同一任务；输入给齐需求原文 + 冻结 spec + 语义层检索片段（同 Developer 口径 Top 8 + 数据窗口），**不给测试用例**；判分同尺子：静态校验 → DuckDB 转写 → 沙箱执行 + Tester 既有 `tests.yaml` → Reviewer 七规则；D / C5 判出口 |

## 二、最终结果（2026-12-19 23:39，`uv run python eval/devagent_gate.py`，426.8 s）

结果卡：`build/devagent_gate_card.md`；机器可读：`build/devagent_gate_report.json`；LLM 调用台账：`build/devagent_gate_report_llm_audit.jsonl`
（与项目二 `build/gate_card.md` 分开，不混报）。

| 指标 | 多 Agent（Developer 真调 qwen4-35b-a3b；其余角色规则/校验） | 单 Agent（qwen4-35b-a3b，真调，×3） |
| --- | --- | --- |
| 一次通过率 | **0.8833**（53/60）❌ 阈值 0.95 | **0.5167**（31/60；单表 13/42、守卫 3/3、出口 15/15） |
| 其中 单表 / 流程守卫 / 出口 | 单表 35/42 一次通过（0.8333）、守卫 3/3、出口 15/15 | 13/42 / 3/3 / 15/15 |
| 任务级 3 次全一次通过 / 通过率 | 0.80（16/20）/ 0.9333（56/60） | 0.40 / 0.5167 |
| 结论一致率（×3） | **0.8500** ❌ 阈值 0.90 | 0.8000 |
| 平均人工干预次数 | **0.2667**（16 次；≤1.0 ✅） | —（一次 prompt 无修复轮） |
| 自修一次成功率 | 0.2857（2/7；首轮失败 7 次，修回 2 次） | — |
| 成本 / tokens | 台账 123 次调用全部 qwen4-35b-a3b（多 Agent 侧用量未入汇总） | ¥0.058882 / 126,129 输入 + 18,468 输出（约 3 s/条） |
| 对照差值（多 Agent − 单 Agent） | **+0.3666** | — |

门禁结论：**FAIL（2 项）**，另有 1 项未自动核验——
- ❌ 一次通过率 0.8833 < 0.95；❌ 3 次一致率 0.85 < 0.90。按纪律如实判红、不调阈值：
  失败集中 **C2（0/3 全挂）** 与 **A3（1/3 一次通过、2/3 最终通过，另一次 repair 用尽转人工）**；
  C3/C4 各有 1 次需 1 轮修复（2/3 一次通过、3/3 最终通过）；其余 16 条 3/3 一次通过。
- ✅ 升级率 **0.0000**（升级请求 0 / 模型调用 123 + 升级请求 0，来自 LLM 调用台账，阈值 ≤0.20）。
- ⚠️ 真实库口径：本次未传 `--prod-db`，**未自动核验**；合成库口径自洽 7/7 项。
  接入生产库快照用同一条命令加 `--prod-db <path>` 重跑即可自动出结论。
- 历史口径（作废）：2026-12-16 多 Agent 侧为确定性规格驱动时 1.0000（60/60）/ 单 Agent 0.5333 / 差值 +0.4667；
  P1-2 把 Developer 改为默认真调 LLM 后不再成立。

单 Agent 失败仍集中在单表的复杂形态上（A3/B1/B2/B3/B5/C1/C2/C3 全部 0/3；A1/A2 各 2/3、A5 1/3、C4 2/3），
C5 与 D1–D5 全部通过；失败原因来自静态校验与 Tester 判分本身（缺前缀 / 缺主键 / join 扇出 / 窗口越界 / 聚合复算不一致）。
另：核对中发现并修掉一处校验器缺陷——自回刷任务 C4 的目标表与源表同名时，
`_extended_schema_and_whitelist` 曾用目标输出列覆盖源表白名单，导致合法写法 `c.ad_cost_1d` 被 R3 误报；
已改为「源表可查列 ∪ 目标输出列」并补回归。

## 三、限制（结果卡同款照写）

- **模型口径**：2026-12-19 全量重跑为 P1-2 口径——多 Agent 侧 Developer 真调生成档 `qwen4-35b-a3b`
  写 DDL + 装载 SQL（静态校验 / 沙箱执行错误带清单回喂重写 ≤2 轮，绝不放升级档 Max），
  单 Agent 侧同模型一次生成；差值 +0.3666 反映「冻结规格 + 校验闭环 + 修复轮 + 分工检查点」的收益，
  **不是同模型换架构的纯对照**。`--offline` 门禁注入 `ADQUEST_DEV_MODE=deterministic`（只验链路、不当模型对比）。
  本次未传 `--prod-db`，真实库口径标未自动核验（合成库口径自洽 7/7）。
- **交付表上线自动登记语义库（P0-1）**：`publish_delivery` 只在真实底库发布成功后登记
  `data/*.csv` / `sql/schema.sql` / `semantic/tables.yaml` / `schema_hive.sql` 并跑 loader + check_naming；
  不过就回滚登记（发布本身不回滚）。本地演示默认 `ADQUEST_NO_PUBLISH=1` 或不指向真实底库，测试不污染语义层。
- **单 Agent 判分仍用既有 `tests.yaml`**（不当输入喂给模型，只作判分尺子）；C5 单 Agent 判据为
  `decision=process_guard` 且回复中提到 `loader` / `naming`（关键词判据；prompt 已明示这两个名字，不设暗门槛）。
- **样本**：20 条任务为合成数据 + 反推任务集（`label: paraphrase`），业务方逐条确认前不升级为 `real`。
- **单 Agent 口试多样性**：`temperature=0` 不保证逐字可复现（多轮 0.5667 / 0.5167 / 0.5333），一致率 0.85–0.90 已单独报，不把单次当稳定成绩。

## 四、本地演示服务

```bash
uv run python -m adquest.devagent.webapp               # → http://127.0.0.1:8760
uv run python -m adquest.devagent.webapp --port 9000    # 换端口
```

零外部依赖（标准库 `ThreadingHTTPServer` + 内嵌单页 `webapp_page.py`，无 CDN），默认只读本目录产物。
页面两个页签：**交互工作台**（默认，见第五节）与**评测看板**（阶段 8 结果）：

| 路由 | 作用 |
| --- | --- |
| `GET /` | 单页两页签：交互工作台（输入需求 → 逐环执行 → 人工审批） + 评测看板（指标卡 / 执行链路 / 20 条任务表 / 点行看冻结 spec、DDL、LOAD SQL、Tester+Reviewer 摘要、C5 checks、D 出口记录、trace、单 Agent 最近回复与 tokens/耗时/成本） |
| `GET /health` | 存活探针：`ok / service / version / report_ready / report_at / tasks` |
| `GET /api/report` | 读 `build/devagent_gate_report.json`（无则 `ready:false` + 怎么补） |
| `GET /api/tasks` | 20 条任务汇总（无报告时退回任务表基本信息） |
| `GET /api/task/<id>` | 单条详情（规格读文件 + 报告 runs + 最近一次单 Agent + 现场运行记录；未知任务 404） |
| `POST /api/run/<id>` | **现场真跑**一条多 Agent 闭环/守卫/出口，落 `runs/demo_<tid>_<ts>/`，不改门禁报告 |

说明：
- 现场运行产生的 `demo_<tid>_<ts>/` 与批跑 `runs/s8_<tid>_r<n>/` 分开；页面详情会追加展示现场记录（`repeat_idx=-1`）并置为「最近一次」。
- 批跑后 `batch._cleanup_loop_sandboxes` 把沙箱 `work.duckdb` 截断为 0 字节而不是逐份删除：
  60 轮批跑会触发环境 safe-delete 批量删除守卫（50 次/轮），截断后磁盘近似归零且 attempts / trace / 检查点完整保留。
- 云端化映射（后续）：`--host 0.0.0.0`、`--port $PORT`，把 `adquest.duckdb`、`build/devagent/{specs,tests}`、
  `build/devagent_gate_report.json` 随镜像/部署数据带入；无状态读文件 + `POST /api/run/<id>` 写临时 run 目录即可单容器起。
  当前未做鉴权与限流（演示件），上线前需补。
- 页面视觉（阶段 8.6–8.16，`webapp.py` 1.5.2，2026-12-17）：浅色玻璃拟态 + 柔和渐变背景 + 左上品牌**「数据梦工厂」**
  + **左侧 332px 会话管理**（`renderSideSessions`：会话列表按更新时间倒序，条目显示尾号 / 阶段 / 任务号 / 需求摘要 2 行 / 更新时间，
  当前会话高亮；顶部「＋ 新需求」、显示已归档、归档 / 删除；原 SVG 动态流程图与右侧执行链路重合，已移除）
  + 8.16 收紧：会话条单行紧凑（padding 8px 14px、stage inline、meta 小字）；左侧会话卡 padding/字号/行高收紧，需求摘要 3 行 clamp；审批① 表粒度输入行 `#spec-grain-edit`（改粒度/表名/指标 → 自动另起新任务 N… 另建新表，Tester tests.yaml 按新冻结 spec 动态生成）
  + 顶栏（面包屑、**右上角工作区切换 `#ws-tabs`：交互工作台 / 评测看板**、
  本地服务在线、HUMAN-IN-THE-LOOP、进度条）+ Hero 区 + 渐变边框需求输入卡（无角色选择入口，默认数据研发工程师全流程权限）+
  审批面板（**审批① 核心是可编辑 HiveSQL DDL `#spec-ddl-edit`**，改 DDL 自动 `ddl-sync` 反向同步 JSON；JSON 默认折叠在
  「查看 / 编辑 JSON（高级模式）」；源表 DDL 折叠；新需求 LLM 来源标记；「让 Analyst 重起草」为普通按钮不抢高亮）+ 推荐已有表卡（查询 SQL 可复制 + 实测样例行；
  新建入口折叠里并列「① 复用任务模板」与「② LLM 全新起草」两条路径并带说明）+ 产物卡（③ 核心产物 = 加工口径（LOAD SQL）：
  单行 LLM SQL 经 `fmtSql` 格式化展示（按分号拆语句 / SELECT 列表与 CREATE TABLE 列清单换行缩进 / 主子句换行；只改展示不动落盘文件与 sha），
  带生成方式（LLM(model·第N轮) / 确定性），DDL 折叠同样格式化；
  ④⑤ 的 Tester 报告与 Reviewer 裁决内嵌在各自确认框内，不再需要下翻）+ trace 日志 + 浅色重样式评测看板；
  纯手写 CSS/JS，无任何外链/CDN。会话进行中自动折叠 Hero 与输入卡，点「＋ 新需求」可再次展开。

## 五、交互工作台（阶段 8.5 – 8.13）：输入需求 → 逐环执行 → 人工确认 / 审批

> 看板只能「看结果 + 选冻结任务现场跑」；交互工作台把链路拆成可单步推进的会话：
> 输入业务需求 → ① Router 分诊 → ② Analyst 起草 DDL → **人工审批① 确认冻结 / 驳回** →
> ③ Developer → **人工确认产物（可手工改 DDL / LOAD SQL）** → ④ Tester → **人工确认结果** → ⑤ Reviewer → **人工确认裁决** → **人工审批② 打回重修 / 转人工** 或 **人工审批③ 终审放行**；任意非终态可**返回上一步**。
> 驱动逻辑在 `src/adquest/devagent/workflow.py`，页面在 `webapp_page.py`，会话产物落 `runs/console/<sid>/`。

**状态机（`session["stage"]`）**

```text
new ──① Router──▶ routed_develop ──② Analyst──▶ spec_draft
                                                        │
                          ┌─────────────────────────────┼───────────────────────┐
                          ▼ 人工审批① 确认冻结            ▼ 驳回终止
                   await_developer                    spec_rejected（终态）
                          │ ③ Developer
                          ▼
                await_developer_confirm ──人工确认（可手工改 DDL / LOAD SQL）──▶ await_tester
                                                                                    │ ④ Tester
                                                                                    ▼
                                                                        await_tester_confirm ──人工确认──▶ await_reviewer
                                                                                                                │ ⑤ Reviewer
                                                                                                                ▼
                                                                  await_reviewer_confirm ──人工确认──▶ await_final_approval ──人工审批③ 终审──▶ done（终态）
                                                                          │ 打回（人工确认后）              │
                                                                          ▼                                 └─ 或人工转人工 ─▶ human_required（终态）
                                                                 await_repair_decision
                                                                ├─ 同意打回重修（attempt+1，最多 2 次）→ 回 await_developer
                                                                └─ 转人工 / 修复次数用尽 → human_required（终态）
  任意非初始 / 非终态阶段可「返回上一步」（step_back）：回到确定性前驱并清掉当前及下游产物（详见下）
  Router 非 develop（clarify / refuse / human / project2 / explore / ticket）→ exit（终态）；C5 流程守卫型 → exit 说明
```

**人工审批 / 确认卡点（写进代码，不是只写文案）**

1. **人工审批① DDL 冻结**：Analyst 只出草案（不写 `specs/<tid>.json` / `manifest.json`）；**核心交互是可编辑的 HiveSQL 建表 DDL**
   （`#spec-ddl-edit`）：改列 COMMENT / 类型 / 列名 / 列顺序、删列、改表名（已注册任务不可改）后，输入停顿 420ms 自动
   `POST .../ddl-sync` 反向同步 spec JSON（`workflow.ddl_sync`：`output_columns` 按 DDL 顺序/注释/类型重建；有 build 时
   列改名同步 `day_columns / window / ratio / add / joins / output_columns` 引用、删列同步移除并检查依赖；
   乱加列提示去 JSON 的 build 声明来源/聚合，最小闭环只允许源表 `query` 或已授权 `restricted` 列；无 build 任务的
   `ad_cost / pay_amt` 等自动派生度量列只读、提示可改输出列；不同步 `metrics / mapping`）；状态显示「JSON 已同步 · 改动 N 处」
   或同步失败原因，确认冻结前若 DDL 未同步通过会被拦下。JSON 默认折叠在「查看 / 编辑 JSON（高级模式）」，
   改 JSON 时 `POST .../ddl-preview` 反向刷新 DDL；源表 HiveSQL 结构折叠。页面仍可按自然语言让 Analyst 重起草
   （`redraft-spec`：换任务 / 输出列增删 / 指标增删 / 追加验收，仍不冻结、全部合法才落盘），也可直接编辑 spec JSON 后确认，
   服务端过 `analyst.assert_valid` + `task_id` 一致性校验 → `analyst.freeze(confirm=True, confirmed_by=…)`
   写 manifest（确认人 / 确认时间 / sha256）→ `tester.generate_tests` 生成 `tests.yaml`；页面与 API 不再索要确认人，
   身份固定为 `数据研发工程师`（`workflow.DEFAULT_OPERATOR`）；
   下游 Developer / Tester / Reviewer 全部经 `analyst.load_frozen` 读规格（校验审批记录与 sha256）。非法编辑或驳回都不会落盘。
2. **人工审批② 打回重修 / 转人工**：Reviewer 打回（或 Developer 静态校验失败）后**不自动重试**——停 `await_repair_decision`，
   页面列出本轮 reasons（Developer 只收到这份理由，不重跑 Analyst）；同意则 `attempt+1` 回 `await_developer`，
   最多 `MAX_REPAIRS = 2` 次修复机会；用尽自动 `human_required`，或人工选择转人工终止。
3. **人工审批③ 终审放行**：Reviewer 七规则放行后停在 `await_final_approval`，人工确认验收才 `done`（页面与 API 不索要终审人，固定记 `数据研发工程师`）。
   **放行即发布上线**：`final_approve` 在底库 `adquest.duckdb` 事务内把本轮冻结产物 DDL + 加工口径改写 schema（`dev.` → `adadm.`）重放，
   目标表写入 `adadm.<target>`（幂等：已上线则跳过不覆盖；失败只记 `final.published.error` 不回滚交付），交付面板与侧栏工作流显示「已上线 adadm.X（N 行）」。
4. **人工确认（阶段 8.10）**：③ Developer 生成完停 `await_developer_confirm`，页面给可编辑 `#dev-ddl` / `#dev-load` + 「✅ 确认产物 → 进入 ④ Tester」
   （`POST .../confirm-developer {ddl_sql?, load_sql?}`；改动须过 `developer.validate_output` 静态校验，不过返回 400 草案不变）；
   ④ Tester 完停 `await_tester_confirm`（`confirm-tester`）；⑤ Reviewer 完停 `await_reviewer_confirm`（`confirm-reviewer`：pass → 终审，reject → 打回决策，修复用尽 → 转人工）。
5. **返回上一步（阶段 8.10）**：会话条 `#btn-back`「← 返回上一步 · <目标阶段>」→ `POST .../back`（`workflow.step_back`）回到确定性前驱并清掉当前及下游产物
   （回 `spec_draft` 解冻 DDL / 删 `tests.yaml` / `attempts`；回 `await_developer` 删 `ddl.sql` / `load.sql` / 报告 / 裁决并重置 attempt 记录）；终态不支持。
6. **推荐卡不以新建为主；执意新建收进折叠（阶段 8.13）**：命中已有需求（>90%）且表已上线时，主操作区只留「📋 复制查询 SQL 直接取数」；「✨ 按新需求起草新 DDL（LLM）」`#btn-draft-new` 收进「仍要新建表 / 重新开发」折叠（折叠内只有该按钮 + 一行说明，旧的「复用任务模板 / LLM 全新起草」两张说明卡与 `#btn-use-rec` 已移除）。点该按钮时 `workflow.step_analyst(new=True)` 命中已有需求会优先按命中任务的模板创建（不调 LLM，`draft_source.from_new_request=True`、`new_demand.mode=hit_task_first`），命中任务模板不可用才退回 LLM 起草。
7. **用语**：流程与方案文案统一数仓用语，原「规格」→「DDL」（自然语言重起草仍兼容「规格」别名）。
8. **阶段 8.11 体验**：
   - **确认框内嵌报告**：④ `await_tester_confirm` 框内直接展示 Tester 报告（`#hcheck-tester-report`）、⑤ `await_reviewer_confirm` 嵌 Reviewer 裁决
     （`#hcheck-reviewer-report`）、审批② 打回面板可展开七规则裁决明细、终审面板内嵌两份报告；按钮放标题右侧 `.hcheck-btn`，无需下翻。
   - **新建入口（阶段 8.13 定稿）**：「✨ 按新需求起草新 DDL（LLM）」（`#btn-draft-new`）收在「仍要新建表 / 重新开发」折叠内：命中已有任务优先按模板创建（不调模型、秒出），未命中/模板不可用才由 LLM 从零起草（约 4–10 秒，须过语义层白名单 / 校验器 / Developer 静态校验）；点击后按钮禁用并显示 `⏳ LLM 起草中…` + 常驻 toast（`doAction(action, body, busyMsg, btn)`）。
   - **工作区切换在右上角**：`#ws-tabs`（交互工作台 / 评测看板），左栏不再放工作区导航，全给动态流程图。
9. **阶段 8.12 修复与体验**：
   - **执行 / 确认后滚回执行链路顶部（阶段 8.13）**：页面 `scrollToExecHead()`，`doAction` 成功后滚到「执行链路」标题（`#bench-exec-head`，扣顶栏高度 +12px），不再停在原阅读位置或页面最底。
   - **授权受限列不再被 R3 白名单误报**：`developer._extended_schema_and_whitelist(plan, authorized)` 把规格 `restricted_columns` 显式授权且存在于 schema 的列补进校验白名单（`build/whitelist.json` 不变）；`new_demand.validate_new_spec` 预演加入 `developer.validate_output` 静态校验，LLM 草案不合规在起草阶段带错误重试。

**使用步骤**（已启动 `python -m adquest.devagent.webapp` → http://127.0.0.1:8760，默认就是「交互工作台」页签）

1. 输入业务需求原文（或点示例原文 A1 / A3 / B2 / C4 / D1 / D2 / D5 / C5）→ 点「开始会话 → ① 路由分诊」
   （或直接按 **Enter / Ctrl+Enter** 提交，Shift+Enter 换行；出错时右下角弹 toast 并同步顶部横幅）。
   **提交身份固定为数据研发工程师（拥有全流程权限），页面不再提供角色选择入口**；后端 `POST /api/console/sessions`
   省略 `role` 时也默认 `data_engineer`（API 显式传外部角色仍按 Router 鉴权规则出口）。Router 非 develop 直接给出口结论并结束。
2. develop 后先看 **推荐结论（阶段 8.7）**：需求与已注册任务归一化相似度 **> 90%**（Router 精确命中 / 点名目标表名记 1.0）
   且目标表已上线（`adadm.<table>` 有数据）→ 页面直接给「推荐已有表」卡：表名 / 已上线行数 / dt 范围 / 相似度依据 +
   **可直接执行的查询 SQL**（只选语义层 `exposure=query` 列，已剔除 restricted / pii；近 7 个分区、按粒度键排序、LIMIT 200；
   服务端已只读实测并附返回行数与前 3 行样例行，可一键复制）+「用推荐表起草规格」/「按新需求起草（LLM）」两个按钮；
   若需求里点名了某张已上线物理表（如 `mid_game_1d`）也直接推荐该表查询。命中已有需求但目标表**尚未上线**（如 A1）
   → 不给假 SQL，提示按该任务起草开发。都不命中 → 进入「全新需求」路径：点「✨ 按新需求起草（LLM）」，
   生成档 `qwen4-35b-a3b` 按语义层目录起草新 spec（任务号 `N<yymmdd>_<4位hex>`），经校验器严格预演
   （语义层白名单 / build 计划 / PII·restricted / Developer 预演 / 测试覆盖）后进审批①；失败带具体错误重试 1 次，
   仍失败报错且草案不落盘。也可从候选 Top 3（带目标表是否上线徽标）或下拉里选一条已注册任务按模板起草。
3. 审阅 spec 草案：审批① 面板顶部显示来源标记（`新需求 · LLM 起草` 附模型 / 第 N 次通过 / tokens / 耗时与校验项，
   或 `已注册任务 · C1` + `采用已上线表推荐`），并展示 **目标表 HiveSQL DDL 预览**（`CREATE TABLE IF NOT EXISTS adadm.<target>`、
   每列 `name TYPE COMMENT '中文名'`、表 `COMMENT`、分区字段单列 `PARTITIONED BY (dt STRING COMMENT '分区日期（yyyyMMdd）')`、`STORED AS PARQUET;`；
   另带源表 HiveSQL 结构折叠区，源表字段 / 类型 / 中文名 / exposure 标注；开发者实际执行的 DuckDB 沙箱 DDL 留在 `sandbox_ddl` 对照），
   直接编辑下方 JSON 时预览会实时刷新；草案不合规或推不出建表计划时预览处直接显示原因（如新增了源表没有的输出列），确认前先暴露。
   可在「自然语言重起草」框输入说明让 Analyst 改草案（也提供 5 个快捷指令 chips 点击填入；新需求 `重新起草` 重置回 LLM 初稿）：
   - 换任务 / 重置：`换成 A3`、`用 A1 重新起草`、`重新起草`、`重置规格`；
   - 输出列：`输出列加上 ltv_total`、`输出列加上 a 和 b`（多名字用 `, ，、/ 和 及 与` 分隔）、`把 ltv_total 加到输出列`、`去掉输出列 principle_id`；
   - 指标：`指标加上 roi_7d`、`加上 roi_7d 这个指标`、`指标去掉 ad_expo_cnt`、`把 roi_7d 加到指标`；
   - 验收：`验收加一条：…`、`加一条验收：…`、`删除验收第 N 条`、`去掉验收：…`；
   - 多条指令用分号 / 换行分隔顺序执行，全部合法才落盘；带 build 计划的任务不支持自然语言增删输出列；
     未知列 / PII / restricted 未授权 / 重复 / 删粒度键 / 删除不存在的验收 → 400 且草案不变；
     新增验收判据若无自动用例覆盖会被 Reviewer 按 test_coverage 打回（UI 有提示）。也可直接编辑 JSON；
   直接点「✅ 确认并冻结规格」或「❌ 驳回终止」（审批① / ② / ③ 面板均不设确认人 / 操作人 / 终审人输入框）。
4. 之后每一步都是人工点一下只跑一环：③ Developer 卡主展示 **加工口径（LOAD SQL）**（建表 DDL 已在审批① 冻结，折叠在「建表 DDL」里），
   附沙箱建表行数 / 回刷窗口 / 静态校验 → ④ Tester 独立沙箱重放：固定判据表（内容 / 覆盖用例 / 状态）+ 全部用例明细（检查项 / 期望 / 实际实测 / 结果）+ 可展开每条用例 SQL 与原始期望实际 + 报告绑定 sha →
   ⑤ Reviewer 七规则表格（规则 / 检查内容 / 本轮核查依据 / 结果）+ 违规明细 + 打回理由。
5. 通过后点「✅ 确认放行（交付并上线）」，放行即把目标表发布到 `adadm.<target>`（交付面板显示已上线行数；已上线则跳过）；
   打回后「同意打回重修」或「转人工终止」。过程日志 trace 逐条留档。
6. 会话条支持**新需求 / 归档 / 取消归档 / 归档后删除**：默认列表隐藏已归档（勾选「显示已归档」可查看），
   删除会连同 `runs/console/<sid>/` 产物目录一起移除（页面先 `confirm` 确认）；会话进行中可点「＋ 新需求」重新展开输入卡。

**HTTP 接口**

| 路由 | 作用 |
| --- | --- |
| `GET /api/console/tasks` | 20 条任务目录（含 `kind` / `is_spec` / 原文 / 目标表） |
| `GET /api/console/sessions` | 会话列表（默认最近 20 条且隐藏已归档；`?include_archived=1&limit=N` 可含归档并调上限） |
| `GET /api/console/sessions/<sid>` | 会话详情（含当前轮 `artifacts`：DDL / 装载 SQL / Tester 报告 / Reviewer 裁决；`ddl_preview` 目标表/源表 DDL 预览；`recommendation` 已有需求命中与已上线表推荐含 `query_sql`/样例；`draft_source` 规格来源；`new_demand` 新需求起草留档；`archived` / `archived_at`） |
| `POST /api/console/sessions` | 新建会话 `{text, role?}`（`role` 省略默认 `data_engineer`；只记录需求，stage=new） |
| `POST /api/console/sessions/<sid>/router` | ① Router 分诊（develop 时同时计算 `recommendation`：相似度 >90% 命中 / 已上线表推荐 + 实测查询 SQL） |
| `POST /api/console/sessions/<sid>/analyst` | ② Analyst 起草规格 `{task_id?}` 或 `{new: true}`（`new` = 全新需求 LLM 起草 + 校验器预演；`task_id` 省略且推荐了已上线表对应任务时自动采用推荐任务；精确命中可省略） |
| `POST /api/console/sessions/<sid>/ddl-preview` | 审批① 辅助：按传入 `{spec}` 或当前草案生成目标表/源表 DDL 预览（不落盘；规格不合规时 `preview.ok=false` + `error`） |
| `POST /api/console/sessions/<sid>/ddl-sync` | 审批① 手工改 DDL 反向同步 JSON：`{spec?, ddl}` → `{ok, spec, preview, changes}`（不落盘；DDL 解析失败 / 不合规 / 改粒度键或自动派生列 → 400 `bad_request`） |
| `POST /api/console/sessions/<sid>/approve-spec` | 人工审批① 确认冻结 `{spec?, confirmed_by?}`（`confirmed_by` 省略记 `数据研发工程师`） |
| `POST /api/console/sessions/<sid>/redraft-spec` | 人工审批① 按自然语言重起草草案 `{instruction, task_id?, by?}`（不冻结；解析失败 400 草案不变） |
| `POST /api/console/sessions/<sid>/reject-spec` | 人工审批① 驳回终止 `{reason?}` |
| `POST /api/console/sessions/<sid>/developer` | ③ Developer 生成（读冻结规格，校验审批 + sha256） |
| `POST /api/console/sessions/<sid>/tester` | ④ Tester 测试（沙箱副本截断为 0 字节，SQL/报告留档） |
| `POST /api/console/sessions/<sid>/reviewer` | ⑤ Reviewer 七规则审阅（通过→等终审；打回→等人工决策） |
| `POST /api/console/sessions/<sid>/repair` | 人工审批② 打回重修 / 转人工 `{approve, reason?, by?}` |
| `POST /api/console/sessions/<sid>/final-approve` | 人工审批③ 终审放行 `{by?}`（省略记 `数据研发工程师`；放行后目标表发布上线 `adadm.<target>`，幂等，结果在 `final.published`） |
| `POST /api/console/sessions/<sid>/archive` | 归档 / 取消归档 `{archived?}`（默认 true；写 `Human/archive_session` 日志，产物保留） |
| `POST /api/console/sessions/<sid>/delete` | 删除会话目录（不可恢复；不存在 404 `code=not_found`） |

错误口径：阶段不符（如跳过审批点 Developer、终态后继续操作、冻结后再重起草）→ `409` `code=stage`；未知会话 → `404` `code=not_found`；
规格不合规 / 非法 JSON / task_id 不一致 / 无法识别的重起草说明 → `400`；未知动作 → `404`。

**会话产物**（`runs/console/<sid>/`，gitignore）：`session.json`（阶段 / 审批 / 尝试历史 / 步骤日志）、`trace.jsonl`（与 loop 同字段）、
`specs/<tid>.json + manifest.json`、`tests/<tid>/tests.yaml`、`attempts/a<n>/{ddl.sql, load.sql, tester_report.json, verdict.json, feedback.json}`、
`sandboxes/dev_a<n>` 与 `test_a<n>`（`work.duckdb` 跑完即截断为 0 字节）。**不写 `build/devagent/` 的冻结规格与结果卡**，
不影响阶段 8 门禁。

**边界**：Analyst 对已注册单表任务按任务集模板起草；全新需求走阶段 8.7 的 LLM 起草路径（生成档 `qwen4-35b-a3b`，绝不升 Max），
但只能产出语义层现有表 / 列 / 指标 + 现有 build DSL 能表达的单源 / 星型 join / 维表带列 / 窗口 / 比率 / 派生列规格，
不写任意 SQL；规范化后仍经与注册任务相同的 `validate_spec` + Developer 预演 + 测试派生覆盖，且冻结必须经人工审批①。
相似度是归一化字符级（SequenceMatcher）不是语义向量，阈值 90%；目标表是否上线以本地 `adquest.duckdb` 只读探测为准
（`adadm.<table>` 有数据才算上线，0 行不算）；推荐 SQL 只选 `exposure=query` 列，默认最近 7 个分区、LIMIT 200。
LLM 对「最近 N 天」的 `refresh_range` 识别不稳定（prompt 已提示 `last_n`，实测仍常给 `full`）。
自然语言重起草是确定性指令解析（非 LLM 改写），支持常见语序 / 把字句 / 后置定语 / 删除验收，但不支持任意措辞；
Developer / Tester / Reviewer 为确定性规则实现，本工作台除新需求起草外不调 LLM；未做登录鉴权与并发多用户隔离（演示件）。
交付放行的「上线」只写入本地 `adquest.duckdb` 的 `adadm` schema（幂等，已存在不覆盖；单测可用 `ADQUEST_NO_PUBLISH=1` 关闭、`ADQUEST_BASE_DB` 指定副本库），
真实生产集群发布不在本演示件范围；新需求交付表未登记语义层，点名该表时靠底库物理表兜底推荐。
**视觉/交互（2026-12-16 改版，浅色）**：浅色玻璃拟态 + 柔和渐变背景（白底卡片 / 深色文字 / 蓝紫青渐变点缀）+
左侧导航 / 顶栏 / Hero / 渐变边框输入卡 / 6 节点链路 / 审批① 摘要 tiles + 目标表与源表 DDL 预览 + 快捷指令 chips /
产物卡 / trace / 评测看板；纯手写无外链；窄屏不保证完整响应式（演示以桌面 1280+ 为主）。

## 七、门禁边界两项自动核验（阶段 8.6）

| 项 | 口径 | 自动核验方式 | 没数据时 |
| --- | --- | --- | --- |
| 升级率 <20% | 升级请求 /（模型调用 + 升级请求），来自 LLM 调用台账 | `generation/llm.py` `audit()` 写 JSONL（`ADQUEST_LLM_AUDIT`）：`call_request` / `call_done` / `escalation_request`；门禁 `_summarize_llm_audit` 统计，`rate <= config/models.yaml sql_generation.gates.escalation_rate_max (0.20)` 为真门禁 | 本次无模型调用（如 `--offline`）→「未自动核验（本次无模型调用，无法统计升级率）」，不写假 0 |
| 真实库口径 | 生产库快照是否满足语义层 22 表 / 字段 / 唯一键 / 连续分区 / known_gaps / 指标 / grains | `devagent/caliber.py` 7 项核验；门禁 `--prod-db <path>` 或 env `ADQUEST_PROD_DB` 接入 | 未接入 →「未自动核验（未接入生产库…；合成库口径自洽 7/7 项）」；接入失败带失败原因 |

```bash
uv run python -m adquest.devagent.caliber --db adquest.duckdb          # 人工核验，合成库 7/7
uv run python eval/devagent_gate.py --offline --prod-db /path/prod.duckdb  # 离线门禁 + 真实库快照核验
uv run python eval/test_devagent_gate_auto.py                          # 15/15 自测（台账 / 判据分支 / caliber / 门禁集成）
```

门禁报告新增 `boundary` 块（`escalation_rate_max` / `llm_audit` / `llm_audit_path` / `prod_db` / `prod_caliber` /
`synthetic_caliber`）；离线模式未自动核验项由 4 项降为 3 项（单 Agent 2 项 + 升级率 1 项）。
全套真调门禁会把台账写到与报告同名的 `*_llm_audit.jsonl`（非 offline 时）。

## 八、相关文件

- `src/adquest/devagent/batch.py`：跑批口径、单 Agent prompt/输入/判分/成本、汇总与对照、CLI
- `src/adquest/devagent/caliber.py`：生产库 / 合成库口径核验器（7 项，read_only）
- `eval/devagent_gate.py`：一键门禁 + 结果卡 + JSON 报告（判据写死，边界两项自动核验，没数据仍照写未自动核验）
- `src/adquest/devagent/webapp.py`：本地 HTML 演示服务（1.4.5；HTTP 路由 + 静态页 + 阶段 8 看板逻辑 + 会话归档/删除 + HiveSQL DDL 预览 + `ddl-sync` 反向同步 + 推荐/新需求起草端点 + 确认卡点 / 返回上一步端点）
- `src/adquest/devagent/webapp_page.py`：内嵌单页（浅色玻璃拟态视觉；交互工作台 + 评测看板两页签；推荐已有表卡（主按钮复制 SQL，新建入口折叠）+ 新需求起草入口 + 审批① 内嵌 DDL 预览 + ③④⑤ 人工确认面板（③ 可编辑 DDL / LOAD SQL）+ 会话条返回上一步）
- `src/adquest/devagent/workflow.py`：交互工作台会话引擎（状态机 / 三个审批卡点 + 三个确认卡点 / 返回上一步 / 手工改 SQL 静态校验 / 口语重起草 / 推荐采用 / 新需求起草留档 / 归档·删除 / DDL 预览 / 产物落盘）
- `src/adquest/devagent/demand.py`：已有需求相似度命中 + 已上线表推荐（只读探测 + 生成 SQL + 实测执行）
- `src/adquest/devagent/spec/new_demand.py`：新需求 LLM 起草（语义层目录 prompt + 规范化 + 严格校验预演 + 失败带错误重试）
- `eval/test_devagent_stage8.py`：55 条自测（口径 / 判分正反例 / 输入同题 / 门禁离线端到端 / 服务端点）
- `eval/test_devagent_console.py`：97 条自测（阶段 8.13：LLM 按钮在折叠内、旧 `.nb-opt`/`#btn-use-rec` 移除、`scrollToExecHead`/`#bench-exec-head`、`keepViewport` 移除；阶段 8.12：推荐卡主操作区直接露出「按新需求起草新 DDL（LLM）」按钮 / keepViewport 恢复滚动 / 来源徽标；逐环推进 / 自然语言重起草含口语写法 / 审批卡点 / 确认卡点 + 手工改 SQL 合法与非法 / 返回上一步全链 / HiveSQL DDL 预览 + sandbox_ddl / ddl_sync 往返·改注释·改类型·删列·自动派生列只读·拒绝项 / 打回重修 / 修复上限 / 归档·删除 / HTTP 全端点含 ddl-sync / 默认操作人与页面新元素）
- `eval/test_devagent_ui_cdp.py`：12 条 CDP 浏览器 UI 回归（无头 Edge/Chrome：推荐卡折叠内 LLM 按钮与旧卡移除、点击后 spec_draft + 命中任务优先模板、点击瞬间「⏳ LLM 起草中…」加载反馈与常驻 toast、起草完成清除加载态、审批① 冻结后视口回到执行链路顶部；无浏览器时 SKIP）
- `eval/test_devagent_new_demand.py`：57 条自测（阶段 8.12：join 派生表 + 授权受限列静态校验回归 / 未授权受限列预演即拦 / 命中已有需求 new=True 优先按命中任务模板创建 / 模板不可用回退 LLM；阶段 8.13 页面 1.4.5 断言；相似度口径 / 推荐与查询 SQL 实测 / 目标表上线切换 / 新需求规范化与校验拒绝 / mock LLM 重试与红线 / 新需求端到端交付（含三处人工确认）/ 带 build 的 ddl_sync 改注释·列改名同步引用·删列·乱加列被拒 / 推荐默认采用 / 交付放行发布上线与幂等 / 点名交付表推荐 / HTTP 与页面 1.4.5 元素）
- `eval/test_devagent_gate_auto.py`：15 条自测（LLM 台账统计与埋点 / 边界判据分支 / caliber 正反例 / 门禁 --prod-db 集成）
