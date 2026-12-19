# eval/ · 跨阶段评测物登记表

> 一个仓库里最容易「各写各的」的就是评测物：题库散在不同目录、条数只在某次对话里说过、
> 分数没人知道是哪版题库跑的。本文件是**唯一登记处**——新增/修改任何评测物，先在这里登记，再写进对应阶段的文档。
> 状态时点：2026-12-14。

## 一、登记表

| 阶段 | 评测物 | 落盘位置 | 条数 | 来源 | 入库 |
|---|---|---|---|---|---|
| 0.5 分区与方言 | 跨引擎一致性回归 | `scripts/check_dialect.py` | **7**（6 正例 + 1 静默失败反例） | 手写，每条对应一个真实坑 | ✅ |
| 1 语义层 | 语义层强一致自测 | `semantic/loader.py` + `scripts/test_loader.py` | **16**（14 类破坏 + 2 份原始；2026-12-14 增 5 类：唯一键不唯一 / 唯一键列不存在 / join 键列不存在 / 缺口登记过期 / 全 NULL 未登记） | 手写 | ✅ |
| 1 模型配置 | 四角色配置断言 | `scripts/check_models.py --selftest` | **6**（5 类破坏 + 原始） | 手写 | ✅ |
| 2 Schema 检索 | 召回题库 | `eval/queries.yaml` | **111**（template 99 + hard 12） | **脚本从 30 指标反推**（synthetic） | ✅ |
| 2 Schema 检索 | L2 组合可达（不是独立文件） | `eval/schema_recall.py` 默认输出 | 参与判定 **32** 条（multi 30 + single 2） | 由 gold + `metrics.yaml` 的 `grains` 推导 | ✅ |
| 3/4 端到端 | 端到端题库（带 gold SQL） | `eval/gold_sql.yaml` + `eval/run_stage3.py` | **41**（33 SQL + 8 该拒；其中 10 条标 `hard`） | 手写，synthetic（阶段 4 由 10 条扩到 41） | ✅ |
| 3/4 静态校验 | 校验器反例集 | `eval/bad_sql.yaml` + `eval/test_validator.py` | **72**（33 good + 39 bad，覆盖 R1–**R19**；R18 挂 `R6_DT` 报、R19 窗口越界 5 条单测；join / 滚动列 / 单值分组各 3~5 条；2026-12-14 加 4 条钉「哪个/谁/最 = 第一名」、3 条钉「累计≠日均」、3 条钉「默认窗口不许缩成单日」+ 1 条「未定义别名」+ 4 条钉 R17「要分组却 limit 1」并顺带钉住「最近≠最值」的误报 + 3 条钉 R3 扩「无前缀列必须属于查询里的表」）+ **R16 单日窗口豁免 5 条内联反例**（2026-12-16 加：单日窗口 + 单分区问法豁免 / 7 天护栏仍拦））+ **gold 33/33**（题库正解必须全过，防规则收得过紧） | 手写，每条对应一类真实错法（R11–R14 与派生表用例来自真实问法实测） | ✅ |
| 4 自修复 | 修复循环边界自测 | `eval/test_repair.py` | **25**（拒答不重试 / 无进展即停 / 只追加尾部 / 不含 gold；2026-12-14 加 1 条：R7 修不动时结局是拒答而非 `invalid`） | 手写，stub 替身，不调模型不连库 | ✅ |
| 4 自修复 | 两档对照结果 | `build/eval_stage4_norepair.json` / `build/eval_stage4.json` | 41 条 × 3 次 × 2 档 | `run_stage3.py --repairs 0/2` | ⬜（`build/` 不入库） |
| 4 硬题切片 | 口径陷阱单独报分 | `eval/hard_slice.py` + 上面两个 json | **10** 条（`hard: true`：单日求和 / 去重列日均 / 双曝光口径 / 宽表取最新 / 窗口对比与显式窗口） | 由题库 `hard` 标记切片，不另建题库 | ✅ |
| 3/4 结果比对 | 比对器反向自测 | `eval/test_compare.py` | **16**（Decimal 当数值 / 舍入容差 / 计数严格 / 形态宽松 / gold 无数值判错 / 维度键 `*_id` 剔除） | 手写，每条对应一类「尺子会错的方向」 | ✅ |
| 3 输出容错 | JSON 提取反向自测 | `eval/test_json.py` | **9**（围栏 / 前缀 / 双对象 / 数组 / 截断） | 手写 | ✅ |
| 5 自证与拒答 | 反问出口自测 | `eval/test_clarify.py` | **181**（判定表 28：该问的 10 类（含承接 / 行话 / 指代 6 条）+ 必须闭嘴的 16 类（含「点名了指标就不是承接」4 条、「说了按 ROI 就别再问亏」1 条反例）；**单选项护栏 4**；**质量护栏 15**（「量」的选项不许含 LTV/笔数、每条反问必须给默认口径；r49 默认写明跟前天比 + 补进去真触发两段对比）；**选项可点护栏 39**（每个选项补进问句后该槽位必须消失；`dead` 选项必须仍被拦住；`accept` 默认口径必须真消解）；**题库护栏 92**：`gold_sql` 41 + `real_queries` 里 expect=sql/refuse 的 50，一条都不许反问；管道 3） | 手写，铺在真实语料上，不调模型不花钱 | ✅ |
| 5 自证与拒答 | 「数据没到就拒 + 数是上限就说」自测 | `eval/test_caveat.py` | **26**（数据未到 9：今天/今日/当天、数据追平、显式日期不受影响、昨天与最近 N 天不受影响；是否在问今天 6；近似提示 11：UV 按维度加总要提示、粒度用 where 钉死则不提示、别名前缀、子查询写法、可加列与 `count(*)` 不提示、同表只提示一次） | 手写；连真语义层，不调模型 | ✅ |
| 5 自证与拒答 | 拒答话术自测 | `eval/test_refuse.py` | **21**（14 单元：哪些违规该转拒答 / 哪些必须留 `invalid`；2 退化：纯字符串输入、`CONVERTIBLE` 白名单不许私自扩；2 管道级：桩掉 `llm.chat` 死咬扇出 → 必须 `refuse`，死咬 R14 → 必须仍 `invalid`；3 对账：拒答话术不推 principle_id + 两个反例） | 手写，stub 替身，不调模型（要连库读真表） | ✅ |
| 6 真实问法 | 真实问法题集（可无 gold） | `eval/real_queries.yaml` + `eval/real_intake.py` | **62**（38 该答 / 13 该拒 / 11 该反问；**37 条有 gold，全部 `confirmed`**，`accuracy_pending` = 0；另 24 条无 gold——13 该拒 + 10 该反问 + 1 该答 `pending-gold`（r54，模型出的 SQL 不当 gold）） | 前 31 条＝业务方挑选的候选池；r32–r52＝**口语变体（非原话）**；**r53–r61＝业务方口述原话**（第 1 批）、**r62＝第 2 批原话**（对账式质疑，2026-12-15 业务方拍板拒答），四类来源分开报 | 🟢 62 条 ×3；r32 按业务拍板改判拒答（「今天」数据没到就拒） |
| 6 真实问法 | 100 条候选池（供挑选，未选中不进题库） | `eval/real_candidates.yaml/.md` | **100**（A–J 十组；含单次实测标注） | 模拟业务口吻，经本人挑 30 条 | ✅ |
| 6 真实问法 | 口径确认表（写 gold 的前置） | `eval/gold_confirm_2.md` | **17**（r32–r48：5 个需拍板的问题 + 11 条只需知情；真库值全部实跑核对） | 手写 → 业务方 2026-12-14 回 `b a a b a`，据此改 r32 判拒答、r44/r48 加「上限」提示，其余转 `confirmed` | 🟢 已确认 |
| 6 真实问法 | **第一批业务方原话** | `eval/real_questions.txt`（第 1 批，10 条） | **10**（业务方口述 2026-12-14；去注释后逐行一条，未改动通顺） | **真实原话**（不是变体、不是模拟）；其中 `p32`「这周花了多少」与题库 `r33` 逐字相同，查重后记 `dup_of`，新增 **9** → 已落库 r53–r61 | 🟢 已落库 |
| 6 真实问法 | 第一批原话的拍板表 | `eval/real_confirm.md` | **10 条逐条判定** + P1–P4 拍板结果与落地位置 + 2 个技术发现（`mid_game_1d` 表名骗人 / 粘贴通道不查重） | 手写，2026-12-14；结论来自 10 条 ×3 实测；业务方回「四个都按推荐」→ A/B/A/A | 🟢 已拍板并落地 |
| 7 服务化 | 服务自测 | `eval/test_service.py` | **57**（A 健康：快照日真查库 / 可查 20 与物理 22 分开报 / 检索模式必须能解释；B 五种结局：`sql` 数值类型不降级、`clarify` 零调用、`refuse` 原因、`invalid` 不报 500、异常兜 JSON 且不吐 traceback；C SSE：事件顺序 = 真实步骤、末尾必有 `answer`、反问路径无 `generate`、过审才推 SQL；D 按钮：选项点回去该槽位必须消失、「就按默认」必须进到出数路径、`dead` 选项必须点不动；E 回放：`today` 默认 400 / 开启后能复现「数据没到」/ 格式错 400；F 观测：`on_event` 抛异常不影响取数；G 首页离线可开、无外链 CDN；H 配置：`ADQUEST_W_VEC` 真被读——设 0 时运行时真走 BM25、`/health` 报 bm25-only，退化理由不甩锅给 ollama；I 缺件：缺 `schema.json` / 缺 key 一律 **503**（不是 500），`/health`、`/ask`、SSE 三条路径都要说清缺什么、怎么补；J 语义层明细：20 可查表数与 /health 一致、2 张整表不暴露不混入、每表有字段与粒度、39 条关联键两端都是真表、默认示例含跨表问法） | 手写；TestClient + 桩模型，连真库真语义层，不调模型 | ✅（要 `uv sync --extra service --group dev`） |
| 6 真实问法 | 口径确认表（首批） | `eval/gold_confirm.md` | **21**（该答题逐条：建议口径 / 实测返回 / 待拍板）+ 10 条该拒与歧义的答法 | 手写 → 业务勾选（2026-12-14 21 条全认）→ 据此**手写** gold；不拿模型输出当 gold | 🟢 已确认 |
| 6 真实问法 | 入口判定逻辑自测 | `eval/test_real_intake.py` | **28**（判定表 17 + 维度漂移 5 + 多数派签名 2 + **粘贴查重 4**；含「空结果不算通过」2 条 + 子查询分组不算漂移 1 条 + 反问 5 条：该反问算过、硬答记 `answered-unclear`、该答被反问记 `wrong-clarify`、**未标注 expect 被反问只记 `recorded`**；查重 4 条：标点不同 / 空格不同 / 多一个字 / 题库没有） | 手写，stub 替身，不调模型不连库 | ✅ |

| 项目一 阶段 0 | 20 条任务集（A/B/C/D 各 5） | `src/adquest/devagent/eval/tasks.yaml` | **20**（A 建中间层 5 / B 建应用层 5 / C 改口径与回刷 5 / D 该反问·该拒·该转 5；每条带可执行验收判据） | 来源 A：按 5 年游戏广告域数仓经验反推，`label: paraphrase`（业务方逐条确认后可升 `real`）；上游表 / 字段 / 指标名逐条核过语义层 | ✅ |
| 项目一 阶段 1 | 规格契约 + Analyst 自测 | `eval/test_devagent_stage1.py` | **27**（14 条单表 spec 全过校验 / 原文逐字留档 / 映射 ≥5 例 / 9 类反例必拦 / 冻结需人工确认 + sha256 篡改检测 / D1–D5 出口） | 手写，对照 semantic 与 tasks.yaml；不调模型不连网 | ✅ |
| 项目一 阶段 2 | 沙箱与工具权限自测 | `eval/test_devagent_stage2.py` | **29**（work 建表 / 读写分离 / 工具白名单 / 语义层文件禁读写 / 12 类越权 SQL 必拒 / restricted 授权对照 / reset 可重置 / 底库字节不变） | 手写；真 DuckDB 副本，不调模型 | ✅ |
| 项目一 阶段 3 | Developer 最小闭环自测 | `eval/test_devagent_stage3.py` | **28**（冻结 spec 只读 + 篡改拒绝 / A1 DDL+SQL 沙箱建表 8000 行 / 主键唯一 / 六项度量对账 / 产物落文件 / 命名·方言·窗口越界各拦 / 未授权 restricted 被 R4 拦 / 修复只修方言不改窗口 / B4 显式抛错） | 手写；真 DuckDB 副本 + 临时冻结目录，检索可联网（缺 key 退 BM25） | ✅ |
| 项目一 阶段 4 | Tester 评测自测 | `eval/test_devagent_stage4.py` | **38**（20 条各产 tests.yaml / 固定判据逐字留档 mutable=false 且 manual 如实标 / A1 好 SQL 19 用例全过 report.json / 注入 5 类坏 SQL 必挂：漏过滤·跨天sum·粒度垮塌·除零·漏join / 未授权 restricted+PII+方言静态拦 / 执行失败仍产结构化报告） | 手写；真 DuckDB 副本 + 临时冻结目录；不调模型（静态全确定性，向量可退 BM25） | ✅ |
| 向量化后端 | 硅基流动 bge 后端自测 | `eval/test_embedding_backend.py` | **8**（models.yaml 配置 / 默认 siliconflow bge / 分批与排序 / rerank 解析 / 缺条报错 / 缺 key 退回 ollama / strict） | 手写；桩掉 `_post`，不联网 | ✅ |
| 项目一 阶段 5 | Reviewer 规则层 + 有限次修复循环自测 | `eval/test_devagent_stage5.py` | **58**（七类规则好产物全绿 / 注入缺陷必拦：命名·方言·写入范围·扫描量·权限·血缘·测试覆盖 / 死循环恰好 2 次修复后转人工 / trace 证明 Analyst 只跑 1 次 / 修复只重跑 Developer+Tester / feedback 只带最新理由 / rubric 异族 + 换序双判） | 手写；真 DuckDB 副本 + 临时冻结目录 + stub 裁判，不调模型 | ✅ |
| 项目一 阶段 6 | Router 入口自测 | `eval/test_devagent_stage6.py` | **31**（D1–D5 全对：反问 3 问带选项 / PII·粒度·非日分区拒答带理由与替代 / 指标诊断转项目二；越权未知角色给理由；外部角色 2 例拦在链路外 + 需求单只收单；影响分析 1 例转人工未进主链路；转项目二入口实检可达；20 条任务集路由；route.json 落盘 + CLI；A1 dispatch 进阶段 5 通过） | 手写；临时冻结目录 + 真 DuckDB（A1 dispatch）；不调模型 | ✅ |
| 项目一 B 类覆盖 | B 类 build 计划执行覆盖自测 | `eval/test_devagent_bc.py` | **32**（B1/B2/B3/B5 带 build 计划冻结；B4/C1–C4 显式 DeveloperError 不猜；四题 Developer 建表装载行数对 + 静态 0 违规；B1 窗口/均值·B2 日均·B3 多源比率逐行复算 0 不符；Tester 负例改窗口/改比率必挂；ratio_safe 分母 0 必挂；四题阶段 5 闭环 pass / attempts=1；B3 lineage 两源 + scan 9600 行） | 手写；真 DuckDB 副本 + 临时冻结目录，不调模型 | ✅ |
| 项目一 阶段 8 | 跑批口径 + 单 Agent 对照 + 结果卡 + 本地服务自测 | `eval/test_devagent_stage8.py` | 见运行输出（20 条三分类 / 汇总与一致率 / 自修成功率 N/A / 单 Agent 三种任务判分正反例 / 输入同题不给用例 / gate --offline 端到端临时落盘 / webapp 全端点 + POST 现场运行） | 手写；临时冻结 spec/tests；gate 段不调模型；webapp 真起 HTTP 服务（port=0） | ✅（2026-12-16） |
| 项目一 阶段 8 | 一键门禁与结果卡 | `eval/devagent_gate.py` | **20 条 ×3**：多 Agent（14 单表 loop + C5 守卫 4 条子进程 + D1–D5 出口）+ 单 Agent 真调 `qwen4-35b-a3b` 同题对照（需求原文 + 冻结 spec + 语义层片段 + 数据窗口，**不给测试用例**）；判据写死（一次通过率 ≥0.95 / 一致率 ≥0.90 / 平均人工干预 ≤1.0 / 自修成功率仅报数；单 Agent 通过率·差值·成本·一致率为信息项）；**阶段 8.6 起边界两项自动核验**：升级率由 LLM 调用台账统计（`ADQUEST_LLM_AUDIT`，升级请求/(调用+升级请求) ≤ models.yaml 阈值；无调用仍标未自动核验），真实库口径由 `caliber.py --prod-db` 7 项核验（未接入仍标未自动核验 + 合成库自洽 N/N）；报告带 `boundary` | `uv run python eval/devagent_gate.py`（全套）/ `--offline`（只多 Agent）/ `--prod-db <path>`；出 `build/devagent_gate_card.md` + `build/devagent_gate_report.json`（与项目二 `build/gate_card.md` 分开，不混报） | ✅（2026-12-16） |
| 项目一 阶段 8.6–8.13 | 交互工作台（逐环执行 + 人工审批 + 人工确认卡点 + 手工改 SQL + 返回上一步 + 自然语言重起草 + 归档删除 + HiveSQL DDL 预览 + `ddl_sync` 反向同步）自测 | `eval/test_devagent_console.py` | **97**（新阶段 8.13：推荐卡主操作区仅保留复制 SQL 按钮 / `#btn-draft-new` 在折叠内 / 旧 `.nb-opt`·`#btn-use-rec`·`keepViewport` 已移除 / `scrollToExecHead` + `#bench-exec-head`；阶段 8.12：来源徽标文案；阶段 8.11：`ddl_sync` 往返零改动 / 改列 COMMENT / 改列类型 / 删输出列 / 无 build 自动派生度量列只读拒绝 / 删粒度键与乱加列拒绝，HTTP `POST .../ddl-sync` 合法与非法 DDL，页面 1.4.3 元素（`ws-tabs` / SVG 流程图 / `spec-ddl-edit` / `spec-json-fold` / `hcheck-report` / `testerReportInner` / `reviewerVerdictInner` / 两条新建路径说明 / 按钮进度文案）；任务目录 / 自由文本候选；Router 出口 D1/D2/D5/C5/外部角色/越权；人工审批① 非法编辑与 task_id 不一致被拒、确认冻结写 manifest + 生成 tests.yaml + 省略确认人默认「数据研发工程师」；**DDL 预览**：目标表 HiveSQL 口径（`CREATE TABLE IF NOT EXISTS adadm.<target>` / 字段 `COMMENT` / `PARTITIONED BY (dt STRING COMMENT …)` / `STORED AS PARQUET;`，无 PRIMARY KEY）+ `sandbox_ddl` 保留 DuckDB 沙箱 DDL + 源表结构（restricted 标注），重起草后不可生成的草案预览 ok=False 并指出列不在源表，HTTP `ddl-preview` 端点可用；自然语言重起草 redraft_spec：换任务 / 加删输出列与指标 / 追加验收 / 口语写法（把字句·后置定语·「这个指标」·删除验收第 N 条·去掉验收） / 异常不落盘 / 冻结后拒改；会话归档 / 取消归档 / 删除（目录移除、重复删 not_found）；A1 单步全链路 attempts=1 交付；驳回终止；打回重修链（Reviewer 打回→同意→Developer 失败→再重修→通过）；修复上限 2 次自动转人工；HTTP 各端点含 redraft-spec + ddl-preview + archive + delete + include_archived 过滤 + 409/404/400；页面断言含 btn-new/btn-archive/btn-delete/show-archived、无 req-role 角色入口、有 HiveSQL / 加工口径（LOAD SQL）/ 固定判据 / 用例明细 / 核查依据，无 `approver-name` / 引擎在线 / side-foot / 终审人） | 手写；临时目录 + 真 DuckDB + 桩 Reviewer 构造打回，不调模型 | ✅（2026-12-16） |
| 项目一 阶段 8.6 | 门禁边界自动核验自测（升级率台账 + 真实库口径） | `eval/test_devagent_gate_auto.py` + `src/adquest/devagent/caliber.py` | **15**（台账统计 60/0、45+15=0.25、缺失→None；`llm.request_escalation` / `chat(Max)` 必 NeedsApproval 且写 escalation_request；边界判据 5 分支：0/60 通过、25% 失败、无调用未自动核验、--prod-db 通过带库名、--prod-db 失败带原因；caliber 合成库 7/7 键序、缺文件、复制库插重复行唯一键失败、删表失败；门禁 `--offline --prod-db` 集成 rc=0 + report.boundary + manual=3 + 结果卡边界口径） | 手写；临时目录 + 真 DuckDB 副本；不调模型；gate 集成段跑一批 `--offline --repeat 1` | ✅（2026-12-16） |

| 项目一 阶段 8.7–8.13 | 新需求 LLM 起草（方案 A）+ 交付放行发布上线 + 带 build 的 DDL 反向同步 + 命中任务优先模板自测 | `eval/test_devagent_new_demand.py` | **57**（新阶段 8.13：页面 1.4.5 断言（按钮在折叠内、旧说明卡移除、`scrollToExecHead`）；阶段 8.12：join 派生表 + 授权受限列（pay_amt / principle_name）预演静态校验通过（R3 白名单补齐授权列）/ 受限列未授权预演即拦 / 命中已有需求 `new=True` 优先按命中任务 A1 模板创建（不调 LLM，`from_new_request=True`、`mode=hit_task_first`）/ 命中任务模板不可用回退 LLM 并记 `hit_task_skipped`；阶段 8.11：带 build 的 `ddl_sync` 改列 COMMENT / 列改名同步 `day_columns`·`output_columns` 引用 / 删列同步移除 / 乱加列 400 提示在 build 声明；页面 1.4.3 元素；相似度口径 normalize/similarity/阈值；推荐：C1 原文命中且目标表已上线 → 推荐已有表 + 查询 SQL 实测 70 行含 WHERE/ORDER/LIMIT，A2 命中但目标表未上线不推荐直查，点名 `mid_game_1d` 推荐且 SQL 剔除 restricted `base_cost`，自由文本不命中；table_status 不存在/非法/0 行不算上线（临时库）；临时库造出 A1 目标表后同一需求改为推荐；新需求 normalize+validate：单源 / 维表两跳 / 维表带列+比率 三例 0 错误，编造表·列·指标·PII·restricted 未授权·缺 build·缺粒度键·非法 task_id 全拒；`draft_new_spec` mock：一次通过 / 失败带错误回喂重试通过 / 两次失败抛错带 log / 禁升级档 Max 不调模型 / NeedsApproval 透传 / 调用失败 / 空需求；workflow 新需求端到端（Router 未命中 → new=true 起草 → draft_source llm_new + base_spec 留档 → 重起草追加验收 / 重新起草重置 → 审批冻结写 manifest + 新任务号 tests.yaml → Developer 2400 行 → Tester 15/15 → Reviewer 7/7 → 终审 done；起草失败不落盘；带 build 新需求禁自然语言增删输出列；C1 推荐默认采用 via_recommend；新需求 HiveSQL DDL 断言；**交付放行发布上线**：副本库 + `ADQUEST_BASE_DB` 跑通全链 → `final_approve` 后 `adadm.mid_traffic_channel_1d` 有数据、`final.published` 记 rows、日志「目标表上线」、点名该表推荐命中 online_table 且 query_ok，重复发布幂等 `already_online`）；HTTP `POST analyst {new:true}` / ddl-preview / approve-spec / 409 / 页面断言（推荐卡、复制 SQL、新需求入口、来源标记、无引擎卡/无确认人） | 手写；真 DuckDB + 临时库；模型调用用 mock chat_fn / mock `draft_new_spec`，不联网 | ✅（2026-12-16） |
| 项目一 阶段 8.13 P1 | 真实浏览器（CDP）UI 回归：新需求入口按钮点击后的 DOM / 加载反馈 / 滚动位置 | `eval/test_devagent_ui_cdp.py` | **12**（headless Edge/Chrome + CDP websocket：推荐卡主操作区仅复制 SQL / LLM 按钮在默认折叠 details 内 / 旧 `.nb-opt`·`btn-use-rec` 不存在 / 点折叠按钮 → spec_draft 且命中任务 C1 按模板创建 / 新需求页按钮直接露出 / 点击瞬间按钮禁用 + `⏳ LLM 起草中…` + 常驻 toast / 起草完成 `llm_new` + DDL 编辑器出现 + 加载态清除 / 审批① 冻结后同样回到执行链路顶部；无浏览器时 SKIP 退出 0） | 手写；临时 webapp 服务 + stub `draft_new_spec`（延迟 0.8s 模拟耗时），不调外部模型 | ✅（2026-12-17） |
| 项目一 阶段 8.14 | Developer 默认 LLM 生成（P1-2）+ 窗口 last_n 按真实分区（在 `test_devagent_stage3.py` 40/40）+ 交付表自动登记语义库自测（P0-1） | `eval/test_semantic_register.py` / `eval/test_devagent_stage3.py` | **9** / **40**（登记：临时克隆仓库真跑 loader+check_naming——补 csv/schema/tables/hive 五步 verified、YAML 条目 grain/唯一键/受限列 exposure/中文名、幂等不重复、全 NULL 列 / grain 不唯一 / 非法前缀拒绝且不碰文件、Hive 派生失败逐字节回滚、publish 接线只在真实底库触发；stage3 新增：未设模式默认 `llm`、非法模式报错、注入假模型首轮通过、校验错误回喂第 2 轮过、2 轮不过抛错不退回确定性、拒升级档 Max、评审打回理由进 prompt、`run_spec` 默认模式注入假模型沙箱执行行数对齐） | 手写；`ADQUEST_DEV_MODE=deterministic` 注入 / 临时目录克隆仓库 + 假 `chat_fn`，不联网 | ✅（2026-12-17） |
| 项目二 知识库 阶段 0 | 语料 front matter 六标签自检 | `scripts/check_corpus.py` | **10 篇**（十必填字段齐全 / `kind` 在 policy·flow·faq 内 / `authority` 在四级分层内 / `acl` 为列表且域已知 / `version` 形如 vX.Y / 日期格式 / `effective_to` 不早于 `effective_from` / `doc_id` 唯一且等于文件名 / 正文至少一个二级标题）；`--stats` 打语料统计表。首次运行即抓到 `faq-access-001` 的 `authority` 写成非分级值「数据治理组」，按分层改文件未放宽断言 | 手写；只读 `corpus/`，不调模型 | ✅（2026-12-17，已挂门禁第 18 套「语料标签」） |



| 8 评测门禁 | 一键门禁与结果卡 | `eval/gate.py` | 14 套离线自测 + L1 检索（阈值 import 自 `schema_recall.py`，只此一份）+ 41×3 合成 + 62×3 真实；哪项未自动核验也照写 | `uv run python eval/gate.py --offline`（33 s）/ `uv run python eval/gate.py`（全套）；出 `build/gate_card.md` + `build/gate_report.json` | 🟢 升级率与生产库口径明确标「未自动核验」，不写假 PASS |

**为什么没有 `refusal.yaml`**（2026-12-14 删掉这条「待建」）：拒答不能按「一份文件」测，只能按两个方向测，
两个方向都已各有落点——① **哪些问法该拒**：`real_queries.yaml` 里 10 条 `expect: refuse`
（指标不存在 / 粒度不可达 / 金额受限 / PII / 时间粒度不存在 / 维度不存在 / 数据没到），
和 37 条该答一起被同一把尺子量（该拒不拒 = 错）；② **拦下之后话术对不对**：`test_refuse.py` 18 条，
管的是 `Violation → refuse` 这个转换只对 5 个「数仓真给不了」的码开放（`CONVERTIBLE`），
其余（R1–R6 / R8 / R9 / R14）必须留在 `invalid`——把「模型写错」说成「数据没有」是撒谎，
且会让缺陷永远留在池子里。
曾按「pii / 未暴露表 / 粒度不可达」三类规划过这份独立题集，最后没落：落出来就是把那 10 条抄一遍，
再多一处「两份账对不上」的隐患。**宁缺一份文件，不要两份互相打架的账。**

## 二、三条纪律

1. **来源必须标注**。`synthetic`（脚本构造/我写的）与 `real`（业务方原话）分开计数，混着报等于虚报。
2. **条数与分类必须写进对应阶段的文档**，不只写在这个表里。上一版的教训：阶段 2 分数写了、题库来源没写，看的人只能猜。
3. **文档里的每个数字，脚本必须能算出来**。算不出来的数字（比如手算的全覆盖率）视为不可复现，不进文档。

## 三、四套评测物不是一回事

| | `eval/gold_sql.yaml` | `eval/bad_sql.yaml` | `eval/test_repair.py` | `eval/real_queries.yaml` |
|---|---|---|---|---|
| 测什么 | 模型 + 校验 + 修复 + 执行**整条链路** | `validate.py` 的**规则本身** | 修复循环的**边界**（stub 替身） | **真实问法**上的链路与稳定性 |
| 依赖 | 模型、数据库 | 无（不调模型、不连库，秒级） | 无（假的模型响应） | 模型、数据库（多数条目无 gold） |
| 分数含义 | 分数高说明链路好 | 「该拦的全拦了、该放的全放了」 | 「不该修的不修、修不动就停」 | 「接得住原话、答得稳」——37 条有 gold、**报准确率**；另 25 条判出口（该拒 / 该反问，r62 已拍板拒答） |
| 什么时候跑 | 改 prompt / 换模型 / 改检索后 | **改任何校验规则后必跑** | **改 `repair.py` 或 `ask()` 循环后必跑** | 每拿到一批业务原话 |

分开的原因：链路失败要能归因到「模型写错」还是「校验器失灵」，得有个不含模型的基线。
s08 就是靠这套分离才看清的——先是校验器误判（规则太紧），修完之后模型仍写错（真错）。

## 四、分类口径（阶段 2 题库）

| 维度 | 取值 | 含义 |
|---|---|---|
| `src` | `template` / `hard` | 构造问法 / 只给意图，**分开报分** |
| `type` | `single` / `multi` / `ambiguous` | 单对象 / 指标+维度 / 该不该反问 |
| `gold_mode` | `all` / `any` | 全中才算对 / 命中任一即算对 |

阶段 2 实际分布：template 99（中文名 30 + 别名 30 + 指标维度 30 + 日均 9）、hard 12；
type = single 80 / multi 30 / ambiguous 1；gold_mode = all 99 / any 12。

## 五、L1 / L2 / L3 三层，报分必须带层号

| 层 | 判什么 | 不判什么 | 现在（2026-12-14） |
|---|---|---|---|
| L1 检索 | 该召回的单元进没进 Top-K | 找对了能不能算 | Recall@5 0.977 / 全覆盖@5 0.964 / MRR 0.932（bge-m3 混合，2026-12-16；旧 qwen 档 0.991/0.982/0.938） |
| L2 组合 | 「指标 × 维度」在语义层声明上成不成立 | SQL 写得对不对 | 可达率 = **0.406**（32 条参与） |
| L3 端到端 | 真跑出数、结果对、该拒的拒了 | 分母够不够大 | **1.000**（**41 条** × 3 次取多数；最近一批稳定率 1.000，此前一批 0.976 的唯一翻转来自 s33 的抽样，`violations` 三次全空；修复 0 触发；硬题切片 10/10） |

三条规矩：

1. **报分必须写层号**。写「召回 0.99」不写层，等于虚报——0.99 是 L1，L2 只有 0.41。
2. **L2 不跑检索**，只依赖 gold + `metrics.yaml` 的 `grains`。所以 BM25 与混合检索跑出来都是 0.406：
   它是数据建模指标，换算法不会变，只有补键或缺省口径能变。
3. **别拿 L1 题库当 L3 题集**。111 条里有 19 条 gold 组合在物理上不可达，跑端到端会出现 19 条
   「链路失败」，而系统行为是对的（拒答正确）。那是评测口径制造的假失败。

**L3 的分数必须带采样口径**（2026-12-14 起）：`--repeat 3` 取多数，并报稳定率。
原因见 [`docs/pitfalls.md`](../docs/pitfalls.md) 第 3 条——`temperature=0` 不保证可复现，
单次跑分是抽样不是结论。

## 知识库（RAG）路径的评测（2026-12-17 起，阶段 1–8；2026-12-18 统一收尾）

**进离线门禁的是 `test_*` 断言与 `kb_gate.py --offline`**——门禁必须百秒内跑完且不依赖外部服务，
否则「跑个守卫」会先要求有网络和密钥。`kb_recall.py` / `kb_generate.py` / `kb_judge.py` 三个要服务或要模型，
由 `kb_gate.py` 统一串联出 `build/kb_gate_card.md`（阈值在 `config/kb_gates.yaml`，不硬编码进脚本）。

| 评测物 | 判什么 / 内容 | 进门禁 |
|---|---|---|
| `eval/kb_queries.yaml` | 题库 **115 条**：fact 60 / multihop 17 / noanswer 15 / caliber 16 / conflict 7；每条另带 `expect`（**分流期望：doc 78 / caliber 22 / any 15**——`any` 是语料外题，规则看不见库里有没有，不参与分流评分；标签为模型自标，非人工金标）；每条带 `source`（**synthetic 105 + real 10**：real 10 条是业务方从 `eval/kb_real_voice_candidates.yaml` 30 条候选里选定的 rv-02/03/09/19/20/21/22/23/26/27；synthetic 占 91.3% >40%，门禁结果卡强制披露「不得对外宣称准确率」）与 `acl`；四类各 ≥15 | 否（数据） |
| `eval/kb_recall.py` | 四档检索 Recall@5 / MRR / 拒答阈值可分性（115 题；实测 bm25 0.9048/0.8387 → **hybrid 0.9583/0.9137 最优**） | 否（要向量服务） |
| `eval/kb_generate.py` | 生成引用命中 / 假引用率 / 拒答正确率（99 题＝115 去 16 条 caliber；收紧提示词后实测 cite_hit **0.9762** / fake **0.0000** / refuse_ok **0.9798**，答 82 拒 17） | 否（要密钥、慢） |
| `eval/kb_judge.py` + `src/adquest/kb/judge.py` | 忠实度裁判：**异族两裁**（`config/models.yaml` `roles.judging`：商汤 sensenova-6.8-flash-lite 主 / 百炼 ZHIPU/GLM-5.3-Flash 副，拒与生成侧 qwen 同族）× **两序**（`evidence_first` / `answer_first`）；**裁判输入含生成时的「今天」+ 程序裁决文本**（缺了会把「按 today 判出的现行/未生效」误判成证据外推断；提示词须明示这两块与证据原文**同等效力**，否则裁判照样按「证据原文里没有」判不忠实；证据必须带 `doc_id`，否则 `arbitrate()` 认不出文档、裁决文本恒空）；双裁都过才算忠实，报换序翻转率与两裁 Cohen's kappa；人工抽检按 `human_sample_rate` **分层抽样**（题型 × AI 判定，保证有方差）出 `build/kb_judge_human.yaml`（给 `--score-human` 读）+ `build/kb_judge_human.md`（人看的标注表，**不放 AI 结论**避免锚定）；`--refresh-ai` 只刷 AI 标签、不动人工标注；`--resummarize` 只按已有 rows 重算 summary（改口径不重判，忠实率分母写明剔除的调用失败数）；`--human-only` / `--resample-human` 重出人工抽检表（未标注 → 门禁标「未核验」）；**`--random-human N`** 另抽一份**简单随机**表 `build/kb_judge_human_random.yaml`（不分层、不看 AI 结论、`--seed` 固定可复现，编号 `r01…` 与分层表 `h01…` 区分）——随机表的人工忠实率**可外推**到总体并配 `judge.wilson_ci()` 的 95% 区间（正态近似在 p=1 时退化成 `[1,1]`，Wilson 给 `[0.796,1.0]`）；`--score-human --human-file <表>` 分别算分，随机表结果写 `kb_judge.json` 的 `human_random` 独立字段、不覆盖门禁读的 `human` | 否（要密钥、慢） |
| `eval/kb_judge_panel.py` | 裁判**区分度面板**（25 条，真标签来自构造，不参与门禁）：从**已知忠实**的条目里做确定性文本手术注入缺陷——`control` 10 条原文不动测**特异度**、`easy` 5 条末尾追加无出处的行业断言（五条变体轮换，否则测的是「认不认得这句」）、`hard` 5 条把依据末条换成**另一份文档**的句子并把 `[n]` 重映射到目标答案里**真实存在**的 `[1]`（`[1][1][1]` 合并，否则裁判因格式怪而不是内容不支持判不忠实）、`hard2` 5 条把依据里**一个数字 `+1`**（优先改带量词的、跳过日期与版本号、新数字若在被引证据里出现过就跳过）；实测 **特异度 10/10 · 敏感度·明显 5/5 · 隐蔽 5/5 · 数字 5/5**，两裁 kappa **1.0（n=24，有反例、可读）**，产出 `build/kb_judge_panel.{json,md}`；`--dry-run` 只打印注入句。**几个数必须一起读**（特异度低＝裁判爱喊不忠实，敏感度再高也不值钱）；三臂敏感度全满分 = **天花板**，读不出「裁判强」还是「注入显眼」，kappa 也在天花板——**不能替换真实忠实率** | 否（要密钥） |
| `eval/kb_gate.py` + `config/kb_gates.yaml` | 一键门禁出 `build/kb_gate_card.md` + `kb_gate_report.json`；`--offline` 只跑 10 套离线断言，默认串联 recall/generate/judge（`--reuse` 复用已有 JSON）；synthetic 占比强制披露；**T3 人工项为报告制**（`gates.human_kappa_mode: report`，卡上打 📋 而不是 ❌——人工全判同一值时 kappa 必然退化到 0/±1、双方全判 True 时 kappa=AC1=一致率=1.0 又没有区分度，退化来自边际分布而非样本量，改回 `gate` 即恢复旧判法）；卡内另披露**两裁 kappa 退化**（0/0）与**裁判区分度面板**（读 `build/kb_judge_panel.json`，报特异度 / 敏感度两档 / kappa，写明「人为注入、不是真实忠实率、不参与 PASS/FAIL」）；`--reuse` **从 rows 重算 summary**（旧 JSON 缺新字段会静默漏披露） | **是**（`--offline` 形态） |
| `eval/test_chunk.py` | 切块反向可查 / FAQ 不合并 / 六标签齐全 / chunk_id 稳定 | **是** |
| `eval/test_kb_answer.py` | 切句 / 引用可核 / 假引用必拦 / 阈值闸 / 权限闸（含反向）/ 版本冲突三段 | **是** |
| `eval/test_kb_arbitrate.py` | 冲突裁决 **9**：权威度排序 / 版本 supersedes 与生效区间 / 同级张力两说并列不静默择一 / 过期判定 / `format_arbitration` 注入提示词 | **是** |
| `eval/test_kb_acl.py` | 角色权限与审计 **13**：`roles.yaml` 域裁剪 / 未知角色 400 / `/api/kb/doc` 403·404·400 / 审计 JSONL 只落元数据不落正文 | **是** |
| `eval/test_kb_incr.py` | 增量索引 **22**：doc 级 sha256 只重切变更文档 / 块级向量缓存放 `kb_vectors_<model>_<dim>.json` / 快照 corpus_vN / 回滚 / 原子替换 / changelog | **是** |
| `eval/test_kb_queries.py` | 题库质量 **17**：字段齐全 / 题面不重复 / gold 全为子块且前缀一致 / caliber metric ∈ `build/caliber.json` / acl 合法 / 每类 ≥15 / 打印 source 占比 | **是** |
| `eval/test_kb_judge.py` | 裁判自测 **107**：读真 models.yaml 两裁异族/端点分开/不与生成侧同族 / 两序 prompt 同料异序 / 生成时上下文两序都带且不参与换序 / **系统提示词写明裁决块与证据同等效力、且具体规则仍须出自证据原文** / **引用编号跳号要还原原始 n（证据块标 `[E4]` 而非重编 `[E1]`）、同一父块两个 n 合并成一条证据** / 证据带 `doc_id` 且上下文含程序裁决、单文档不凭空造冲突 / **调用失败剔除分母但翻面不剔除、有 False 时失败也照算** / **`is_scored` 抽样与汇总共用一套口径**、分层抽样必含不忠实且优先「两裁都说 False」、确定性 / **人工边际为常量时 kappa=0 而一致率 0.75（退化）、并列 AC1=0.68** / **Wilson 区间：15/15 给 `[0.7961,1.0]` 而非 `[1,1]`、0/15 给 `[0,0.2039]`、k 与 n-k 镜像、越界给 None** / **随机抽样＝SRS（等于 `Random(seed).sample`，不混分层）、同 seed 可复现、剔除调用失败、不重复** / **`degen_note()` 两个退化方向都要点名：双边（人工与 AI 都全判同一值）→ 1.0 无区分度、单边 → kappa 不可读看 AC1、有区分度时不提示** / **两裁 kappa 的 0/0：子集全 True/True 必须标 `kappa_degenerate`、有反例不许标、全部翻面时子集为空不谎报** / **区分度面板：对照一字不动、`easy` 只在末尾追加且不带 `[n]`、五条变体互不相同、`hard` 只换末条且 donor 末条逐字相同、编号重映射并合并 `[1][1]`、**数字臂只动一个数字且不碰引用与版本号、新数字若在证据里出现过就跳过、改不动就抛错换一条**、四臂 10-5-5-5 且同 seed 可复现、已知不忠实的条目绝不进面板、打分只认「两条序都判不忠实」** / 句子切分丢标签行 / `--refresh-ai` 不动人工标注 / `parse_reply` 各分支与截断 JSON 兜底 / 翻转与 kappa / 异常可数 | **是** |
| `eval/test_kb_gate.py` | 门禁判据自测 **17**：人工项三态（标注不足→未核验 / 够数→报告 / `gate` 模式→真判）/ **`report` 模式下 kappa=0 与双边退化 1.0 都不计入 fails** / **`gate` 模式仍照样判红（判据可回退，不是删掉了——否则就是「永远不红」的假测试）** / 结果卡四态不串（📋·✅·⚠️·❌）/ `human_kappa_mode` 从 yaml 读进来 / 拿真实分层表（n=8, kappa=0）回归一遍 | **是** |
| `eval/test_kb_fusion.py` | 两条路径融合 **8**：`/api/ask` 四值统一入口（doc/caliber 响应形状）/ 窄角色检索侧裁剪拒答且不调模型 / 未知角色 400 / SSE 首事件 `route` / 审计落盘无正文 | **是** |
| `eval/test_kb_ui.py` | 引用上标渲染 / 侧栏字段完整 / 403 与 404 分别提示 / 角色切换与程序裁决块渲染 / **md 渲染（列表·加粗·小标题·行内代码，且列表项里的 `[n]` 仍是可点上标）** / **引用侧栏的原文也走同一渲染器（`.mdh`·`li`·不残留 `###`·`[n]` 保持字面量不当上标）** / **上标去噪（句内同编号只留首次、组内升序、跨句各自保留出处、不删正文）**（**35** 条；需 node + linkedom，缺则 SKIP） | **是** |
| `eval/test_router_doc.py` | doc 分支**七**组断言：四值封闭 / 既有取数/口径题**零抢单**（**不含** `frozen3`/`real4`/`probe4` 三类批——`frozen3` 自出题、后两者业务方原话批，都在 2026-12-19 因修题降级为回归集，只报数不否决，被判 doc 的条数写在 detail 里；批名单在 `NO_VETO` 常量里，**加新批必须同步加进去**，否则它会被当手写题否决） / **KB 分流准确率 ≥0.85（`kb_queries.yaml` 的 `expect`，模型自标）** / 口径优先于 doc / **业务方实问 5 条全判 doc（人工金标，`kb_route_smoke.yaml`）** / **长句兜底走 doc 不交取数** / **口径·反问边界 26 条（13 正 + 13 反）**：层 1.7 选择题式（选项必须是口径名词）、**「X 不 X」布尔问法**、**计数口径（选项是计数单位「一个还是两个」）**、互相换算、指代不清、异常缺基线、**处置流程（「该找谁/谁审批」无条件放行，「怎么处理」须没点名度量才放行）** 各条新判据的正例，每条配反例守「别扩过头」 | **是** |

三条规矩：

1. **引用命中比「有没有挂编号」重要。** `[n]` 挂满了但挂错文件比不挂更危险——
   它看起来更可信。`kb_generate.py` 同时报 `cite_hit`（引文含 gold）与
   `fake_cite_rate`（出过假编号的占比，应为 0）。
2. **拒答阈值只能用余弦标定，不能用 RRF 排序分。** RRF 分只在 `1/61~2/61` 的窄带，
   只表达「两路排名都靠前」，不表达「真的相关」。实测拿它标定会得到
   「无答案 0.0328 > 有答案 0.0299」的必然重叠。见 `docs/stage-kb-1-3.md` §2.4。
3. **口径题不进检索评测。** 语料里一条公式都没有（`gen_caliber.py` 断言守着），
   口径题按设计走 `build/caliber.json`。把它们算进 Recall 会制造一个假缺口，
   而且余弦不低（5 条里 3 条过阈值），反而会诱使人去调阈值。
4. **失败必须可数，不能只打一行日志。** `KBIndex.rerank_fail` 累计精排失败次数，
   `kb_recall.py` 在非 0 时把该档标为「数字无效」并要求重跑。
   起因是实测踩到：rerank 服务连抛 7 次 400，`_rerank` 按设计静默回退，
   `hybrid+rr` 的 0.9485/0.9216 其实是「部分题精排、部分没精排」的混合物，
   报表上看起来仍是一档干净数字，那轮差点被写成「rerank 收益变小了」。
5. **跨函数传字段要有断言，不能靠注释。** `render_prompt()` 注释写着「版本必须给」，
   但它读的 `c["version"]` 是 `build_context()` 造的，而那个函数一直没下发版本字段——
   版本行空了两个月没人发现。`test_kb_answer.py` 第 9 组按「召回到 → 传进 ctx →
   拼进提示词」三段各设一条断言，任何一段断了都会立刻红。
   照这个思路，凡是「A 依赖 B 产出的字段」的地方都该有一条跨两个函数的断言。
