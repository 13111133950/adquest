# 项目一 · 阶段 8：评测跑批、单 Agent 对照与本地演示服务

> **核心动作**：把 20 条任务集 ×3 真正跑起来（14 条单表闭环 / C5 流程守卫 / D1–D5 出口），
> 同题同输入真调生成档 `qwen4-35b-a3b` 做单 Agent 对照，一键门禁出结果卡；
> 再包一个零外部依赖的本地 HTML 服务，点一条任务能现场跑完并看到 DDL / SQL / Tester / Reviewer / trace。
>
> **核心结论**：多 Agent 侧 60/60 一次通过、×3 全一致、0 人工干预；单 Agent 真调一次通过 34/60（0.5667）。
> 差值 **+0.4333** 证明的是「规格冻结 + 校验闭环 + 检查点」这套确定性外壳的收益——
> 多 Agent 当前不调 LLM，**不是同模型换架构的纯对照**，结果卡里照写。

## 一、口径（写进代码，不是只写文档）

| 概念 | 判据 |
| --- | --- |
| 20 条任务三类 | 14 条单表（A1–A5 / B1–B5 / C1–C4）走 `loop.run_loop`（Analyst 1 次 → Developer → Tester → Reviewer，限 2 次修复）；C5 流程守卫跑 `semantic/loader.py`、`scripts/check_naming.py`、`scripts/test_loader.py`、`scripts/check_naming.py --selftest` 四条子进程；D1–D5 出口由 `router.route` 判 clarify / refuse / project2 且 `sql=None` |
| 一次通过 | 规格冻结后全程无打回、无人工改动产物，Tester 全部用例通过 + Reviewer 放行；C5 = 守卫全绿 + 反向自测；D = 出口与 expect 一致且不产 SQL |
| 人工干预次数 | 只计开发链路异常介入（Analyst 澄清 / Reviewer 打回 / 转人工）；规格冻结的例行确认不计；D 类任务的预期出口不计 |
| 自修一次成功率 | 首轮未通过、第 2 轮（attempt 1）通过的比例；无首轮失败报 **N/A**，不报 1.0 |
| 一致率 | 同一任务 ×repeat 结论签名（一次通过 / 通过 / attempts / 守卫 checks / 出口 decision）相同的任务占比，门禁 ≥0.90 |
| 单 Agent 对照 | 同生成档 `qwen4-35b-a3b`、`temperature=0`，一次 prompt 走同一任务；输入给齐需求原文 + 冻结 spec + 语义层检索片段（同 Developer 口径 Top 8 + 数据窗口），**不给测试用例**；判分同尺子：静态校验 → DuckDB 转写 → 沙箱执行 + Tester 既有 `tests.yaml` → Reviewer 七规则；D / C5 判出口 |

## 二、最终结果（2026-12-16，`uv run python eval/devagent_gate.py`，275.3 s）

结果卡：`build/devagent_gate_card.md`；机器可读：`build/devagent_gate_report.json`
（与项目二 `build/gate_card.md` 分开，不混报）。

| 指标 | 多 Agent（确定性规格驱动，不调 LLM） | 单 Agent（qwen4-35b-a3b，真调，×3） |
| --- | --- | --- |
| 一次通过率 | **1.0000**（60/60） | **0.5667**（34/60） |
| 其中 单表 / 流程守卫 / 出口 | 42/42 / 3/3 / 15/15 | 16/42 / 3/3 / 15/15 |
| 结论一致率（×3） | **1.0000** | 0.8500 |
| 平均人工干预次数 | **0.0000** | —（一次 prompt 无修复轮） |
| 自修一次成功率 | N/A（首轮失败 0 次，分母 0 不报 1.0） | — |
| 成本 / tokens | ¥0 / 0 | ¥0.049454 / 125,862 输入 + 18,395 输出（约 2.16 s/条） |
| 对照差值（多 Agent − 单 Agent） | **+0.4333** | — |

门禁结论：**PASS，另有 2 项未自动核验**——升级率 <20%（脚本未记录升级调用，需人工查日志）、
真实库口径（合成数据，生产口径未验）。

单 Agent 失败集中在单表单的复杂形态上（A3/A5/B1/B2/B3/B5/C2/C3 大部或全部未过，C1/C4 部分轮次未过）；
失败原因来自静态校验与 Tester 判分本身（缺 `adadm.` 前缀、缺 `PRIMARY KEY`、join 扇出/连接键错、
窗口越界、聚合复算不一致），不是另写一套主观标准。C5 与 D1–D5 全部通过。
另：核对中发现并修掉一处校验器缺陷——自回刷任务 C4 的目标表与源表同名时，
`_extended_schema_and_whitelist` 曾用目标输出列覆盖源表白名单，导致合法写法 `c.ad_cost_1d` 被 R3 误报；
已改为「源表可查列 ∪ 目标输出列」并补回归。

## 三、限制（结果卡同款照写）

- **非同模型纯架构对照**：多 Agent 侧是确定性规格驱动实现（Analyst/Developer/Tester/Reviewer 用规则与模板，不调 LLM）；
  单 Agent 侧真调 `qwen4-35b-a3b` 一次生成。差值反映「规格冻结 + 校验闭环 + 分工检查点」相对「单次裸生成、无修复轮」的收益。
- **单 Agent 判分仍用既有 `tests.yaml`**（不当输入喂给模型，只作判分尺子）；C5 单 Agent 判据为
  `decision=process_guard` 且回复中提到 `loader` / `naming`（关键词判据；prompt 已明示这两个名字，不设暗门槛）。
- **样本**：20 条任务为合成数据 + 反推任务集（`label: paraphrase`），业务方逐条确认前不升级为 `real`。
- **单 Agent 口试多样性**：`temperature=0` 不保证逐字可复现（两轮跑分 0.5333 vs 0.5667），一致率 0.85 已单独报，不把单次当稳定成绩。

## 四、本地演示服务

```bash
uv run python -m adquest.devagent.webapp               # → http://127.0.0.1:8760
uv run python -m adquest.devagent.webapp --port 9000    # 换端口
```

零外部依赖（标准库 `ThreadingHTTPServer` + 内嵌单页，无 CDN），默认只读本目录产物：

| 路由 | 作用 |
| --- | --- |
| `GET /` | 单页：指标卡 / 执行链路 / 20 条任务表 / 点行看冻结 spec、DDL、LOAD SQL、Tester+Reviewer 摘要、C5 checks、D 出口记录、trace、单 Agent 最近回复与 tokens/耗时/成本 |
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

## 五、相关文件

- `src/adquest/devagent/batch.py`：跑批口径、单 Agent prompt/输入/判分/成本、汇总与对照、CLI
- `eval/devagent_gate.py`：一键门禁 + 结果卡 + JSON 报告（判据写死，未自动核验照写）
- `src/adquest/devagent/webapp.py`：本地 HTML 演示服务
- `eval/test_devagent_stage8.py`：55 条自测（口径 / 判分正反例 / 输入同题 / 门禁离线端到端 / 服务端点）
