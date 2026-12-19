# adquest · 数据研发多 Agent 与自助取数知识库（两个作品项目）

[![offline-gate](https://github.com/13111133950/adquest/actions/workflows/offline-gate.yml/badge.svg)](https://github.com/13111133950/adquest/actions/workflows/offline-gate.yml)

> **本仓库包含两个独立评测的项目**（共用一套语义层与数据，各出各的结果卡，分数不混报）：
>
> | 项目 | 一句话定位 | 代码 | 文档 / 入口 | 评测门禁 |
> | --- | --- | --- | --- | --- |
> | **项目二 · 游戏广告业务知识库与自助取数**（本 README 主体） | 语义层 + 受控 NL2SQL + 业务知识库 RAG，统一入口 `/api/ask` | `src/adquest/{generation,retrieval,service,kb}/` | 本 README（下一节「一次查询发生了什么」）· [阶段日志](docs/stage-log.md) | `eval/gate.py`（30 套离线）/ `eval/kb_gate.py` |
> | **项目一 · 数据研发全链路多 Agent** | 从业务口语到上线交付表：多角色 + 三审批交互工作台 + 自动登记语义层 | `src/adquest/devagent/` | [一页看懂](#p1-overview) · [演示说明](docs/devagent-demo.md) | `eval/devagent_gate.py`（20 任务 ×3 + 单 Agent 对照） |

> 领域样例：游戏广告域（23 表 / 195 字段 / 32 指标；可查 21 表，白名单 173 字段 / 受限 17 / PII 5）
>
> 作品集归属：本仓库是项目二「游戏广告业务知识库与自助取数」的完整实现——**受控取数路径**（语义层驱动的 NL2SQL）+ **业务知识库问答路径**（RAG，`src/adquest/kb/`），两条路径共用语义层、同一角色权限、同一审计与**统一入口** `/api/ask`（按问法分流到取数 / 口径 / 知识库 / 反问）和同一页面。项目一「数据研发全链路多 Agent」代码同仓 `src/adquest/devagent/`（对外编号口径 2026-12-15 定；说明见 [docs/devagent-demo.md](docs/devagent-demo.md)，本 README 的「项目一 devagent」节）。

把「业务方一句口语」变成「可信数字 + 口径说明 + 不敢答就拒答」。

> **本仓库所有数据均为合成数据**（`scripts/gen_data.py` 固定种子可复现），schema 按真实业务经验脱敏重建，不含任何真实业务数据与客户信息。
>
> 写法约束：**本 README 只把已跑通、且能用一条命令复现的部分写成既成事实**；没验过的不写，验了一半的标出来。

多数 NL2SQL 项目停在这一步：模型能写出语法正确的 SQL。但在企业里 SQL 写对只是及格线，真正卡住取数自动化的是下面三件事，而它们都不是模型能力问题：

| 卡点 | 真实表现 | 这里的解法 |
| --- | --- | --- |
| **口径** | 同一个 ROI 三套算法，模型不知道用哪套；报出来的数跟业务手算的对不上 | 32 个指标写成可执行的语义层：窗口、口径族、业务别名，并用 `formal: false` 标出「仍是业务语言、不得当公式执行」 |
| **权限** | 客户真名、合同金额、分成系数不能进 SQL；一刀切拒答又会废掉一半分析 | 195 个字段按权限分三档（**173 可进 SQL / 17 受限 / 5 永不进 prompt**），规则是「**能算数、不点名**」：金额可查到 `principle_id`，`principle_name` 直接拒答 |
| **验收** | 数交出去错了，责任落在数据开发身上，于是他宁可自己再核一遍也不用工具 | 结果带口径说明与执行证据；拿不准先反问，够不上置信度就拒答，不硬编一个数交差 |

一句话：**要证明的是「数仓的口径、权限、验收可以变成模型必须遵守的约束」，会写 SQL 只是副产品。**

## 一次查询发生了什么

```mermaid
flowchart TD
  Q["业务方一句口语<br/>最近7天消耗是多少"] --> G1{"闸 -1<br/>数据到了吗"}
  G1 -- 未到 --> R1["拒答<br/>今天（20261215）的数据还没到"]
  G1 -- 到了 --> G2{"闸 0<br/>粒度可达吗"}
  G2 -- 不可达 --> R2["拒答 + 替代口径<br/>本层没有设备维度，可看包 / 游戏"]
  G2 -- 可达 --> G3{"闸 0.5<br/>口径说清了吗"}
  G3 -- 没说清 --> A1["反问 + 默认口径<br/>跟上周比呢 → 比哪个指标？"]
  G3 -- 说清 --> S["检索 205 单元<br/>BM25 + 向量（w_vec 0.3）"]
  S --> P["生成<br/>静态前缀 + 两段日期（对比类）"]
  P --> V{"静态校验 R1–R19"}
  V -- 不过 --> F["受控修复<br/>只修 invalid / error，无进展即停"]
  F --> V
  V -- 过了 --> E["转方言（Hive → DuckDB）执行"]
  E --> C["答案卡<br/>数 + 口径 + 假设 + 上限提示 + SQL"]
```

三个出口的判据都在代码里，**不在模型手里**：

| 出口 | 谁决定 | 真实输出 |
|-|-|-|
| **答** | 闸门全过 + 校验通过 | 「最近7天消耗是多少」→ `1935737.19`，附 `dt between '20261206' and '20261212'` 与口径 |
| **反问** | 确定性词表命中 + 槽位缺失（`clarify.py`，**零模型调用**） | 「和bi跟我说的不一致」→ 对的是哪个数？三个可算选项 + 默认口径 |
| **拒答** | 结构不可达 / 口径不可得（`refuse.py`） | 「今天消耗多少」→ 今天（20261215）的数据还没到 |

## 数字

全部来自一次命令行输出，不是估算。**最后一列是给自己的约束**：合成题库的分不能和业务确认的分混着报，样本小的要标样本量。

| 层面 | 指标 | 当前数字 | 能对外说吗 |
|-|-|-|-|
| 语义层 | 覆盖 | 23 表 / 195 字段 / 32 指标；**可查 21 表**（2 张整表不暴露；白名单 173 / 受限 17 / PII 5） | ✅ |
| 语义层 | 与 DDL 强一致 | 表名 / 字段名 / **顺序** / 类型逐项对账 + 反向自测 **16/16** | ✅ |
| 检索 | Recall@5 / 全覆盖 / MRR | **0.977 / 0.964 / 0.932**（硅基流动 bge-m3 混合，2026-12-16 重建 205 单元索引；纯 BM25 0.955 / 0.937 / 0.949），111 条评测集 | ✅ |
| 生成 | 41 条合成题库 ×3 | 执行 **1.000** / 准确 **1.000** / 拒答 **1.000** / 端到端 **1.000** / 稳定 **1.000**（2026-12-15 11:17 这轮；上轮 0.976） | ⚠️ 必须说「合成」 |
| 生成 | 真实问法 **62** 条 ×3 | 准确 **1.000（37/37 全部业务确认）** / 该拒 **13/13** / 该反问 **11/11** / 误反问 **0** / 稳定 **1.000** / p50 **1.621 s** | ✅ 样本只有 37 条 |
| 出口 | 三个出口 | 判据是确定性词表 + 槽位，**零模型调用** | ✅ |
| 工程 | 静态校验 | R1–**R19**，反例 **72/72** + gold **33/33** + R19 窗口越界 **5/5** | ✅ |
| 工程 | 分层自测 | 校验 72 / 比对 16 / 修复 25 / 语义 16 / 拒答 **21** / 反问 **179** / 服务 **58** / 缺口 26 / 收题 28 | ✅ |
| 服务 | 一键起 | `docker compose up --build` **30 s**，容器 healthy，三态 + SSE 实测 | ✅ |
| 工程 | 评测门禁 | `eval/gate.py` 一键 30 套离线 + L1 检索 + 41×3 + 62×3，实测 **PASS**，2 项标「未自动核验」 | ✅ 结果卡 `build/gate_card.md` |
| 题库 | 业务原话 | **11 条**，入库 10 条（r53–r62；1 条与 r33 逐字重复不计新增） | ✅ 门禁要 10 条，已够 |

> 每轮数字的由来与变化见 [阶段日志](docs/stage-log.md)。**41/41 是单次抽样，不当成绩报。**

**知识库问答路径（RAG，阶段 1–8，2026-12-19 更新）**——题库 115 条：**业务方选定原话 10 条（`source: real`，8.7%）+ 合成题 105 条（91.3%）**，合成占比 >40% 按计划**不得对外宣称准确率**，只报内部基线：

| 层面 | 指标 | 当前数字 | 能对外说吗 |
|-|-|-|-|
| 知识库 检索 | Recall@5 / MRR（bge-m3 hybrid，115 题） | **0.9583 / 0.9137**（bm25 0.9048 / 0.8387） | ⚠️ 合成占 91.3% |
| 知识库 生成 | 引用命中 / 假引用率 / 拒答正确率（99 题，答 82 拒 17） | **0.9762 / 0.0000 / 0.9798** | ⚠️ 合成占 91.3% |
| 知识库 忠实度 | 异族双裁 × 换序双判（商汤 sensenova-6.8-flash-lite 主 / 百炼 ZHIPU/GLM-5.3-Flash 副；82 条答出） | 忠实率 **0.9506** / 翻转率 **0.0247** 过线；两裁 kappa 名义 **1.0** 但是 **0/0 退化值**（77 条两裁全判忠实，`pe=1`） | ✅ 门禁 PASS（红绿由忠实率与翻转率负责，退化值已披露） |
| 知识库 裁判区分度 | 25 条构造真标签面板（对照 / 明显 / 隐蔽 / 数字，不参与门禁） | 特异度 10/10 · 敏感度 明显 5/5 · 隐蔽 5/5 · 数字 5/5；两裁 kappa 1.0（n=24，有反例可读）；三臂全满分=天花板，读不出「裁判强」还是「注入显眼」 | ℹ️ 只作面板读数 |
| 知识库 人工抽检 | 分层 8 条 + 随机 15 条 | 分层 8/8 全判忠实 → 一致率 0.75 / AC1 0.68 / kappa **0.0（退化值）**；随机 15/15 全忠实 → 人工忠实率 **1.0**、Wilson 95% **[0.796, 1.000]**，kappa/AC1/一致率 1.0 属双边退化（无负例，不具区分度） | ✅ 报告制（人工项报数不判红）；只能说「≥ 0.80」，要「≥ 0.95」需约 73 条全忠实 |
| 知识库 分流 | 统一入口 `/api/ask` 判得对不对（100 条带 `expect` 标签 + 5 条业务方实问） | 改前 **0.630** → 改后 **1.000**；业务方实问 5 条 **2/5 → 5/5**；既有 148 题 doc 抢单 0 条 | ⚠️ 标签是模型自标（1.000 属自证）；人工金标只有 5 条 |
| 知识库 分流·泛化 | 三个独立批次首跑 | 自出题批首跑 **0.680** → 修后 1.000；业务方原话批首跑 **0.500** → 修 3 条真缺口后 0.800；探针批（业务方未选的 20 条）首跑 **0.800** → 修 4 条缺口后 1.000 | ⚠️ 三批均已因修题降级为回归集；原话批与探针批首跑**错题不重叠** → 0.800 是业务口吻真实水平、缺口是长尾 |

知识库路径与受控取数共用同一个入口 `/api/ask`（按问法分流到取数 / 口径 / 知识库 / 反问）、同一套角色权限（检索侧裁剪）与同一份审计日志；结果卡 `build/kb_gate_card.md`，施工记录 `docs/stage-kb-4-8.md`。

**成本与延迟（项目二）**

- **在线链路用的模型**：两条路径都走生成档 `qwen4-35b-a3b`（百炼 DashScope，¥0.4 / 百万输入、¥2.4 / 百万输出，前缀缓存命中 ¥0.02）；向量走硅基流动免费档 `BAAI/bge-m3`；rerank 实测有害未引入；异族裁判只在离线评测里跑（商汤 + 百炼），不在在线取数链路里。
- **单次取数**：真实问法 62 条 ×3 **p50 1.621 s**（含检索 + 生成 + 校验 + 沙箱执行）；按 6.5K 输入 / 0.4K 输出、重试系数 1.3 估算约 **¥0.0046 / 次**，1000 次约 **¥4.6**（8 成输入走前缀缓存约 **¥2.1**）；一次全套离线/在线门禁（检索 + 41×3 + 62×3）约 **¥3**。以上单价来自 2026-12 百炼公开价目，投用前以控制台当日价核对。
- **演示服务**：`docker compose up --build` **30 s** 起容器并 healthy；页面顶部直接显示数据到哪天、检索是 `hybrid` 还是退了 `bm25-only`（不静默降级）。

## 怎么验的

评测最容易骗自己，所以每一步都设了反向约束。

**① 题库分三层，各防一种自欺**

| 题库 | 规模 | 防的是什么 |
|-|-|-|
| 合成题库 `gold_sql.yaml` | 41 条（33 SQL + 8 该拒，10 条 hard） | 防「只会简单题」：口径陷阱单独切片报分 |
| 口语变体 | 21 条（按群聊口吻改写） | 防「只认教材句」 |
| 真实问法 `real_queries.yaml` | 62 条（38 该答 / 13 该拒 / 11 该反问） | 防「自己出题自己高分」 |

**② gold 分两档，「谁写的」决定能不能对外说**

`confirmed`（业务方确认，现 37 条）与 `pending-confirm`（AI 按语义层手写）分开报——
混成一个 1.000，就是把自己判自己包装成准确率。当前手写档已归零，但字段保留：
下一批手写 gold 进来时照样分两档。

**③ 判对靠执行结果集，不靠 SQL 字符串**

同一个意思能写出十种 SQL。比对器对 `Decimal` 按精度容差、剔除维度键顺序、
计数严格（`count` 差 1 就是错），且只在 ≥2 位小数时接受「答案精度更低但舍入后一致」。

**④ 每轮 ×3 取多数，一致性单独报**

稳定率比准确率更能说明问题：41 条里 s08「7 天展示用户数」曾在三次里翻过一次（0.976），
这轮抽样 1.000——同一套题不同抽样会变，所以门禁按 3 次多数，报告写「这轮」而不是「永远」。

**⑤ 门禁两个方向都有断言**

Recall@5 ≥ 0.90 / MRR ≥ 0.70；误拒 0、误反问 0；校验器 72 条反例必须全拦、
33 条 gold 必须全过——只加严会误伤真问题，只放松会漏，所以两个方向都要有反例守着。

**⑥ 尺子自己的假警报也要修**

评测器把对的判成错（维度漂移 6 条假警报、保留位数不同判错、拒答题残留 sql）
和真缺陷同等对待：假警报多了，人就不看告警了。


## 快速开始

三条路，按你想看什么挑一条。

**① 看它长什么样（一个容器，30 秒）**

```bash
cp config/.env.example config/.env   # 填 DASHSCOPE_API_KEY；没有这个文件也能起，只是答不了
docker compose up --build            # → http://127.0.0.1:8000
```

页面顶部会自己说明状态（数据到哪天 / 表数 / 检索是 `hybrid` 还是退了 `bm25-only`）。
**向量化 / 重排默认走硅基流动免费 `BAAI/bge-m3` + `BAAI/bge-reranker-v2-m3`**（1024 维，
key 经 `SILICONFLOW_API_KEY` 注入）；缺 key 时自动退回本地 ollama `qwen3-embedding:0.6b`
（旧默认档；`/api/health` 报实际 `embed_backend`，不静默降级）。两者都没有时会退成纯 BM25，
`/health` 明说原因（bge 档混合 0.977 vs 纯 BM25 0.955 的召回差；旧 qwen3-embedding 档曾为 0.991 vs 0.955）。
旧云端档仍兼容：`ADQUEST_EMBED_BACKEND=cloud` + `DASHSCOPE_API_KEY` → `text-embedding-v4`。

**② 本机跑一遍，不调模型（一键 33 s，零成本）**

```bash
uv sync
uv run python scripts/gen_data.py && uv run python scripts/load.py && uv run python semantic/loader.py
uv run python -m adquest.kb.chunk     # 知识库切块 → build/corpus.json（离线门禁前置）
uv run python eval/test_validator.py    # 校验器 72 条 + gold 33/33
uv run python eval/test_clarify.py      # 三个出口的判据 179 条
uv run python eval/test_refuse.py       # 拒答话术 21 条
uv run python eval/gate.py --offline     # 30 套离线自测（约 85 s，含知识库/融合全部断言）
uv run python eval/kb_gate.py --offline  # 知识库路径专用离线卡（10 套断言，可单独出 build/kb_gate_card.md）
```

**③ 复现全部数字（调模型，约 ¥1）**

```bash
uv run python eval/gate.py --repeat 3   # 检索 + 41 条合成 ×3 + 62 条真实 ×3，出 build/gate_card.md
uv run python eval/kb_gate.py           # 知识库路径：115 题检索 + 99 题生成 + 忠实度裁判，出 build/kb_gate_card.md
uv run python eval/kb_judge_panel.py    # 裁判区分度面板 25 条（构造真标签，四臂：对照/明显/隐蔽/数字），出 build/kb_judge_panel.md；不参与门禁
```

<details>
<summary>完整命令清单（构建期 / 检索 / 生成 / 服务，逐条注释）</summary>

```bash
uv run python scripts/gen_hive_ddl.py   # 派生出 Hive / Spark SQL 生产版 DDL
uv run python scripts/check_dialect.py  # 7 条跨引擎回归（6 正例 + 1 反例）双跑
uv run python scripts/test_loader.py    # 反向自测：字段漂移必须被拦下
uv run python scripts/check_models.py   # 四角色模型配置校验（--selftest 验证校验器本身）
uv run python scripts/check_naming.py   # 命名守卫：库 adadm + mid_/adm_/dim_ 前缀（--selftest 4 类破坏）
uv run python eval/make_queries.py      # 生成 111 条 Schema 召回评测集
uv run python eval/test_compare.py      # 比对器反向自测（16 条，含维度键剔除）
uv run python eval/test_json.py         # JSON 提取反向自测（9 条，围栏/双对象/截断）
uv run python eval/test_repair.py       # 修复循环边界自测（25 条，不调模型）
uv run python eval/hard_slice.py        # 硬题切片（10 条口径陷阱单独算）
uv run python eval/test_real_intake.py  # 收题入口判定自测（28 条，不调模型）
uv run python -m adquest.generation.pipeline "最近7天消耗是多少"   # 单条查询（需 PYTHONPATH=src）

# 项目一 devagent（阶段 5：Reviewer 与有限次修复循环）
uv run python eval/test_devagent_stage5.py        # Reviewer 七规则 + 缺陷拦截 + 死循环限 2 次转人工 + rubric 自测（58 条）
uv run python -m adquest.devagent.loop --task A1 --run-id stage5_A1   # Analyst 一次 → Developer↔Tester↔Reviewer，产 verdict/state/trace

# 项目一 devagent（阶段 6：Router 入口 + B/C 类执行覆盖扩展）
uv run python eval/test_devagent_stage6.py        # 六类意图 + 主体鉴权 + D 类 5 条判据 + 转项目二出口可达自测（31 条）
uv run python -m adquest.devagent.router --role data_engineer --task D5 --run-id route_D5   # route.json（不产 SQL）
uv run python eval/test_devagent_bc.py            # A3–A5 + B1–B5 + C1–C4 闭环（多源·窗口·过滤聚合·维表链·星型 join·比率·语义层同步）+ Tester 负例（94 条）
uv run python -m adquest.devagent.loop --task C1 --run-id bc_C1   # 改口径/新指标/自回刷任务闭环
uv run python -m adquest.devagent.loop --task B4 --run-id bc_B4   # 按 attrib_window 过滤聚合展开 5 列
uv run python -m adquest.devagent.loop --task A3 --run-id bc_A3   # 两跳维表链 + 行业×dt 汇聚（UV 取 MAX）
uv run python -m adquest.devagent.loop --task A4 --run-id bc_A4   # game_type 枚举两侧过滤 + 相加派生 + pay_uv MAX
uv run python -m adquest.devagent.loop --task A5 --run-id bc_A5   # 维表带列 join + count_distinct + 对账 report

# 项目一 devagent（阶段 7：Harness 运行时加固）
uv run python eval/test_devagent_stage7.py        # 显式状态图 / 上下文契约 / 检查点续跑 / trace 回放 / 预算硬上限 / 读前审批（41 条）
uv run python -m adquest.devagent.loop --task A1 --run-id stage7_A1   # 产 checkpoint.json + 带 model/tokens/时延/成本的 trace.jsonl
uv run python -m adquest.devagent.harness --replay runs/stage7_A1/trace.jsonl   # 逐跳回放（--graph / --totals）

# 项目一 devagent（阶段 8：评测跑批 + 单 Agent 对照 + 结果卡 + 本地演示服务）
uv run python eval/test_devagent_stage8.py        # 跑批口径 / 单 Agent 判分正反例 / --offline 门禁 / 本地服务端点自测（55 条）
uv run python eval/devagent_gate.py               # 20 条 ×3 多 Agent + 单 Agent 真调 qwen4-35b-a3b 同题对照 → build/devagent_gate_card.md + report.json
uv run python eval/devagent_gate.py --offline     # 只跑多 Agent×3，单 Agent 项标「未自动核验」（不调模型）
uv run python eval/devagent_gate.py --offline --prod-db /path/prod.duckdb   # 附加真实库口径核验（caliber 7 项）
uv run python -m adquest.devagent.caliber --db adquest.duckdb   # 口径核验器单跑（合成库 7/7）
uv run python -m adquest.devagent.webapp          # 本地 HTML 演示服务 → http://127.0.0.1:8760（两页签：交互工作台 + 评测看板）

# 项目一 devagent（阶段 8.5/8.6：交互工作台：输入需求 → 逐环执行 + 人工审批 + 口语重起草 + 归档删除）
uv run python eval/test_devagent_console.py       # 逐环推进 / 自然语言重起草 / 三个审批卡点 / 打回重修 / 修复上限 / 归档删除 / HiveSQL DDL 预览 / HTTP 全端点自测（74 条）
uv run python eval/test_devagent_gate_auto.py     # 门禁边界自动核验：LLM 调用台账 / 升级率判据 / caliber 正反例 / --prod-db 集成（15 条）

# 项目一 devagent（阶段 8.7/8.9/8.10：相似度 >90% 推荐已上线表 + 查询 SQL / 全新需求 LLM 起草 + 交付放行上线 + 逐环人工确认 / 返回上一步）
uv run python eval/test_devagent_new_demand.py    # 推荐 / 查询 SQL 实测 / 新需求规范化与校验拒绝 / mock LLM 重试红线 / 新需求端到端交付（含人工确认卡点）/ 交付发布上线与幂等 / 点名交付表推荐 / HTTP 与页面（57 条）
uv run python -m adquest.devagent.demand "从 mid_game_1d 看每天各行业的投放消耗与激活量"   # 推荐已上线表 + 可执行查询 SQL（--task-id A1 等）
uv run python -m adquest.devagent.spec.new_demand --text "按游戏和渠道看每天各渠道的流量表现（DAU、新增、活跃、付费用户）"  # 新需求 LLM 起草（真实调 qwen4-35b-a3b）
uv run python -m adquest.devagent.webapp          # 默认「交互工作台」页签（浅色界面）：输入需求 → Router(推荐已有表/查询 SQL 或新需求起草)→Analyst→审批冻结(含 DDL 预览)→Developer→Tester→Reviewer→终审

# 阶段 7 服务化（多两个 web 依赖）
uv sync --extra service --group dev
uv run python eval/test_service.py      # 服务自测 57 条（HTTP 形状 / SSE 顺序 / 按钮能按 / 缺件 503 / 语义层明细）
uv run python -m adquest.service.app    # → http://127.0.0.1:8000
ADQUEST_PORT=8010 ADQUEST_W_VEC=0 uv run adquest-serve   # 换端口 / 显式关向量（容器里就这么跑）
```

也可先激活 `.venv`（`.venv\Scripts\activate`）后直接用 `python`。
</details>

<a id="p1-overview" name="p1-overview"></a>
## 项目一 · 数据研发全链路多 Agent（一页看懂）

> 代码在同仓 `src/adquest/devagent/`；详细阶段记录与口径见 [docs/devagent-demo.md](docs/devagent-demo.md)，结果卡 `build/devagent_gate_card.md`。

**要解决的问题**：数据研发接一条需求，不是「模型写一段 SQL」就完了——要澄清口径、冻结规格、建表 + 装载 SQL、测试用例、评审、审批、上线、登记语义层。单 Agent 一次 prompt 卡住的地方往往不是语法，而是**没有可验收的中间产物与人工卡点**。这里用多角色把每一步做成可审、可回退、有产物 sha 的环节，并在 20 条同题任务上跑单 Agent 对照来证明这层外壳的收益。

**架构（一条主链路 + 一个运行时）**

```mermaid
flowchart LR
  U["业务需求"] --> R["Router<br/>六类意图分诊 / 已有需求推荐 / 转项目二"]
  R --> A["Analyst<br/>规格草案 + 审批①<br/>可编辑 HiveSQL DDL 反向同步 JSON"]
  A --> D["Developer<br/>qwen4-35b-a3b 写 DDL + LOAD SQL<br/>校验/执行错误回喂 ≤2 轮"]
  D --> T["Tester<br/>用例从冻结 spec 动态派生"]
  T --> V["Reviewer<br/>七规则核查 + 异族 rubric 双裁接口"]
  V --> G["审批② 打回重修 / 审批③ 终审放行"]
  G --> P["发布上线 adadm.xxx<br/>自动登记语义层（体检不过回滚登记）"]
```

- **运行时**（`harness.py`）：显式状态图、检查点续跑（sha256 校验）、上下文契约、trace 记账（model / tokens / 时延 / 成本 / 产物 sha）、预算硬上限（12 步 / 50 万 tokens / ¥5）、读前审批。
- **交互工作台**（`webapp.py` 1.5.2）：逐环执行 + 三审批（规格冻结 / 打回重修 / 终审放行）+ 三确认（Developer 产物 / Tester 结果 / Reviewer 裁决）+ 返回上一步 + 会话归档；命中已有需求优先推荐已上线表与查询 SQL，新需求由生成档 LLM 起草并严格校验。

**数字**（同题同输入，20 任务 ×3；2026-12-19 全量重跑，详见下方「阶段 8 门禁结果」表）

| 指标 | 多 Agent（Developer 真调 qwen4-35b-a3b） | 单 Agent（qwen4-35b-a3b 一次 prompt） |
| --- | --- | --- |
| 一次通过率 | **0.8833**（53/60）❌ 未达 0.95 | **0.5167**（31/60；单表 13/42） |
| 结论一致率（×3） | **0.8500** ❌ 未达 0.90 | 0.8000 |
| 平均人工干预 | 0.2667（16 次；≤1.0 ✅） | — |
| 成本 / tokens | 台账 123 次调用全部 qwen4-35b-a3b | ¥0.058882 / 126,129+18,468 |
| 对照差值 | **+0.3666** | — |

> **门禁结论：FAIL（2 项），另有 1 项未自动核验**（真实库口径未传 `--prod-db`）。失败集中 C2（0/3）与 A3（1/3 一次通过、2/3 最终通过），C3/C4 各有 1 次 1 轮修复；按纪律不调阈值、如实判红。历史口径作废：2026-12-16 多 Agent 侧确定性规格驱动时的 1.0000（60/60）/ 单 Agent 0.5333 / +0.4667 已不再适用。限制照写：不是同模型换架构的纯对照；样本为合成数据 + 反推任务集。

**失败模式（踩过并已修，代码/测试里都有守卫）**

| 失败模式 | 后果 | 这里的处理 |
| --- | --- | --- |
| LLM 写的建表/装载 SQL 缺前缀、缺主键、维表 join 扇出（R12）、窗口越界 | 上线后数错、口径对不上 | 静态校验 + 沙箱执行错误清单回喂重写 ≤2 轮；仍不过报 `DeveloperError` 转人工，不静默退回模板 |
| 为通过率偷偷升级到 qwen4-max | 贵模型把错误藏起来，本该被拦下的问题看起来跑通了 | 升级需 `NeedsApproval`，代码层直接拦；门禁卡升级率 ≤20%，走 LLM 调用台账核验 |
| 命中已有任务/模板后改 DDL 被「目标表不可改」卡死 | 要改粒度只能另起炉灶 | 偏离模板即 `_detach_new_task` 另起新任务号，Tester 用例按新 spec 动态派生，不沿用旧用例 |
| 交付表上线绕过语义库 | 新表不可查、loader 红灯 | 发布成功即体检 + 追加 `schema.sql` / `tables.yaml` / 派生 Hive DDL + 重跑 loader 与命名守卫，不过回滚登记 |
| 语义登记子进程继承 GBK stdout | loader 打印非 GBK 字符崩 → 被误判失败并回滚 | 子进程强制 `PYTHONIOENCODING=utf-8`，输出统一 `[OK]/[FAIL]`（有 GBK 回归测试） |
| 演示单用户无鉴权；相似度是字符级 `difflib`（>90% 才推荐） | 换种说法可能漏推荐 | 已知局限照写：单用户演示；换向量检索列为后续 |

**怎么跑**

```bash
# 前置：本地库 + 语义层（adquest.duckdb 与 build/ 不入库，新克隆必跑）
uv sync
uv run python scripts/gen_data.py && uv run python scripts/load.py && uv run python semantic/loader.py
# 冻结规格与用例（门禁与评测看板的前置；不入库）
uv run python -m adquest.devagent.spec.analyst --freeze --confirm --confirmed-by owner
uv run python -m adquest.devagent.tester --all-tests
# 交互工作台（默认「交互工作台」页签）
uv run python -m adquest.devagent.webapp    # → http://127.0.0.1:8760
# 离线门禁（不调模型，约 88 s）
uv run python eval/gate.py --offline
# 项目一全量门禁（真调 qwen4-35b-a3b，约 7 分钟 / 426.8 s）
uv run python eval/devagent_gate.py
```

> **CI**（`.github/workflows/offline-gate.yml`）：push / PR 在干净 runner 上 `uv sync` → 现场生成样例库与知识库切块 → Preflight 预检（Secret 非空 + curl bge-m3）→ 跑 `eval/gate.py --offline`（30 套）+ `eval/kb_gate.py --offline`（10 套）→ 上传结果卡与 `gate.log`/`kb_gate.log`；失败时把失败行打成 `::error` 注解，不调生成/裁判模型、不花钱。需在仓库 Secrets 配 `SILICONFLOW_API_KEY`（免费 bge-m3 查句向量）；runner 共享出口 IP 可能被硅基流动 429 限流，`embedding._post` 已做指数退避 + 尊重 Retry-After，workflow 设 `ADQUEST_EMBED_MIN_GAP=0.5`、`ADQUEST_HTTP_ATTEMPTS=6`（最新 run `50511677626` 已绿）。新克隆可构建 23 张表的另一前提：交付表 `data/mid_buy_convert_group_1d.csv` 已随库入库（其余 CSV 由 `gen_data.py` 生成）。

## 项目一 devagent · 阶段 8 门禁结果（2026-12-19 全量重跑：FAIL 2 项）

`uv run python eval/devagent_gate.py`（2026-12-19 23:39 完成，426.8 s）
一次跑完 20 条 ×3（多 Agent 侧 Developer 真调 `qwen4-35b-a3b` + 单 Agent 同题对照 + 边界两项），
产 `build/devagent_gate_card.md` / `build/devagent_gate_report.json`（与项目二 `build/gate_card.md` **分开，不混报**）：

| 指标 | 多 Agent（Developer 真调 qwen4-35b-a3b；其余角色规则/校验） | 单 Agent（qwen4-35b-a3b 一次 prompt，×3） |
| --- | --- | --- |
| 一次通过率 | **0.8833**（53/60）❌ 阈值 0.95 | **0.5167**（31/60；单表 13/42、流程守卫 3/3、出口 15/15） |
| 任务级 3 次全一次通过 / 通过率 | 0.80（16/20）/ 0.9333（56/60） | 0.40 / 0.5167 |
| 结论一致率（×3） | **0.8500** ❌ 阈值 0.90 | 0.8000 |
| 平均人工干预次数 | **0.2667**（16 次；≤1.0 ✅） | —（一次 prompt 无修复轮） |
| 自修一次成功率 | **0.2857**（2/7；首轮失败 7 次，修回 2 次） | — |
| 成本 / tokens | 台账 123 次调用全部 qwen4-35b-a3b（多 Agent 用量未入汇总） | ¥0.058882 / 126,129+18,468（约 3 s/条） |
| 对照差值 | 多 Agent − 单 Agent = **+0.3666** | — |

门禁结论（2026-12-19 23:39，426.8 s）：**FAIL（2 项）**，另有 1 项未自动核验——
- ❌ 一次通过率 0.8833 < 0.95；❌ 3 次一致率 0.85 < 0.90。**按纪律如实判红，不调阈值、不换判据**：
  失败集中在 C2（0/3 全挂）与 A3（1/3 一次通过、2/3 最终通过，另一次 repair 用尽转人工）；
  C3/C4 各有 1 次需 1 轮修复（2/3 一次通过、3/3 最终通过）；其余 16 条 3/3 一次通过。
  单 Agent 失败集中在单表的复杂形态（A3/B1/B2/B3/B5/C1/C2/C3 0/3；A1/A2 2/3、A5 1/3、C4 2/3）。
- ✅ 升级率 **0.0000**（升级请求 0 / 模型调用 123 + 升级请求 0；来自 LLM 调用台账 `build/devagent_gate_report_llm_audit.jsonl`，阈值 ≤0.20）。
- ⚠️ 真实库口径：本次未传 `--prod-db`，**未自动核验**（合成库口径自洽 7/7 项）；接入生产库快照后加 `--prod-db <path>` 重跑即可出结论。
- 历史口径（**作废**）：2026-12-16 多 Agent 侧为确定性规格驱动（不调 LLM）时 1.0000（60/60）/ 单 Agent 0.5333 / 差值 +0.4667；
  2026-12-17 P1-2 把 Developer 改为默认真调 LLM 后该组数字不再成立，以 2026-12-19 这组为准。
- 限制照写：单 Agent 判分仍用既有 `tests.yaml` 作尺子（不喂给模型）；样本为合成数据 + 反推任务集（`label: paraphrase`）；
  单 Agent `temperature=0` 不保证逐字复现（多轮 0.5667 / 0.5167 / 0.5333），成绩按单轮抽照样报并另报一致率（0.80）。

**阶段 8.14（2026-12-17，P0-1 / P1-2 / last_n 三条）**：
- **P1-2 Developer 默认改 LLM**：`ADQUEST_DEV_MODE` 默认 `llm`——生成档 `qwen4-35b-a3b` 按冻结规格 + 建表计划 + 源表列 + 窗口
  写 `ddl_sql` / `load_sql`（JSON，T=0，拒升级档 Max）；静态校验或沙箱执行不过把错误清单回喂重写（≤2 轮），仍不过抛
  `DeveloperError` 不静默退回确定性；`ADQUEST_DEV_MODE=deterministic` 保留为单测 / `--offline` 门禁注入。
  **全量 20×3 门禁（含单 Agent 对照）已于 2026-12-19 重跑**（见上「阶段 8 门禁结果」：0.8833 / 0.5167 / +0.3666，FAIL 2 项）；P1-2 后单角色离线冒烟：
  14 条单表任务 LLM 生成 12–14/14 通过（含 1–2 轮错误重写，失败项为维表 join 扇出 R12）、总成本约 ¥0.019。
- **P0-1 交付表上线自动登记语义库**：`workflow.publish_delivery` 在真实底库发布成功后调 `semantic_register.register`——
  体检（列合法 / grain 键唯一 / 无全 NULL 列 / 前缀）→ 导 `data/<table>.csv` → 追加 `sql/schema.sql` + `semantic/tables.yaml` →
  重生成 `sql/schema_hive.sql` → 跑 loader + check_naming，**不过即回滚登记（发布本身不回滚）**；副本库（`ADQUEST_BASE_DB`）不登记。
  新增自测 `eval/test_semantic_register.py` **9/9** 并挂进离线门禁（`eval/gate.py` 第 21 套「交付登记语义库」）。
- **「最近 N 天」口径修复**：`last_n` 改按源表**真实分区**取末 N 个（`basis: partitions`），不再按日历天相减；
  `new_demand.normalize_spec` 从需求原文确定性抽取「最近 N 天」（含中文数字）覆盖模型给的 `refresh_range`。
- 回归：console 97/97、new_demand 61/61、stage1 36、stage2 29、stage3 40/40、stage4 40/40、stage5 58/58、stage6 31、stage7 41、
  stage8 55、bc 94、gate_auto 15/15、test_semantic_register 9/9；`eval/gate.py --offline` **PASS · 91 s · 21 套离线全绿**。

**阶段 8.15（2026-12-17，页面与功能再迭代 · webapp 1.5.0）**：
- 左侧原 Agent 工作流 SVG（与右侧执行链路高度重合）移除，改为**会话管理**：会话列表（阶段 / 任务号 / 需求摘要 / 更新时间，当前会话高亮）、＋ 新需求、显示已归档、归档 / 删除；原主区「会话记录」条移除。
- 左上角品牌 `ADQUEST` → **数据梦工厂**（副标题仍为 DevAgent · 研发智能体）。
- 审批① 的「🔄 让 Analyst 重起草」由主按钮样式（primary 蓝色高亮）改为普通按钮。
- ③ Developer 产物卡核心产物改为**加工口径（LOAD SQL）**（标题 / 语气 / 标签均标明；带生成方式 LLM(model·第N轮)/确定性），并新增前端 `fmtSql` 把单行 LLM SQL 格式化（按分号拆语句、SELECT 列表 / CREATE TABLE 列清单 / 主子句换行缩进；`<pre>` 与 ③ 确认框 textarea 统一走它，**只改展示不改落盘产物 / sha**）。
- **修复「点上线报 CatalogException: Table ... does not exist」**：`_rewrite_sql_to_adadm` 原来按行删 `CREATE SCHEMA`，P1-2 起 LLM 生成的 `ddl.sql` 是单行多语句（`CREATE SCHEMA ...; CREATE TABLE dev.x (...);`），整行被吞 → 上线只跑 INSERT 找不到目标表；改为按语句删 `CREATE SCHEMA ...;`，只把 `dev.` → `adadm.`。
- 已终审但当时上线失败的会话：交付完成卡出现「🔄 重试发布上线」按钮（`POST .../republish` → `workflow.republish_session`，幂等、按冻结产物重放，成功/失败都更新 `final.published` 并记 `Human/republish` 日志）。
- 自测：console 98/98、new_demand 65/65（新增单行 DDL 上线回归 + 多语句改写断言）、ui_cdp 14/14（真实浏览器：品牌 / 无 side-flow / 左侧会话列表高亮）、stage3/4/5/7 40/40/58/41 等回归绿；`eval/gate.py --offline` 全绿。
**阶段 8.16（2026-12-17，模板草案改 DDL → 另建新表 + 页面收紧 · webapp 1.5.2）**：
- **命中已有需求 / 按已注册任务模板起草后，允许继续改 DDL 另建一张新表**：去掉「已注册任务目标表不可改」限制；改目标表名 / 粒度 / 来源表 / 回刷窗口（偏离 tasks.yaml 条目）时自动另起新任务号 `N<yymmdd>_<hex>`（`workflow._detach_new_task`），按新表 / 新需求路径冻结、Developer、Tester、发布并自动登记语义库；未偏离的编辑（改注释 / 列名 / 指标 / 验收）仍保持原任务号。`ddl-preview` / `ddl_sync` / `redraft_spec` / `approve_spec` 四处均支持；`redraft-spec` 新增「粒度改为 group_id × principle_id × dt」指令。审批① 新增**表粒度**输入行（`#spec-grain-edit`）。
- **Tester 的 tests.yaml 始终由冻结后的 spec 动态派生**（`tester.derive_tests`，不沿用任务集旧用例）：模板改出的新表 / 新粒度 / 新输出列，冻结时重新生成 `tests/<新任务号>/tests.yaml`（用例表名、主键列、输出列、窗口全部跟随新 spec）。
- **页面视觉收紧**：顶部「当前阶段」会话条内联单行（padding 8px 14px、字号/间距减小）；左侧会话卡片 padding/行高收紧、需求摘要由 2 行 → **3 行**（`-webkit-line-clamp: 3`），时间/任务号更小。
- 自测：`test_devagent_console.py` **105/105**（新增命中已有需求模板改表、改粒度 redraft、JSON 直接改粒度、tests.yaml 动态派生等 7 条），new_demand 65/65，ui_cdp 14/14，页面源码断言补粒度输入 / derived 徽标 / 紧凑样式。
**阶段 8.17（2026-12-17，语义库自动登记 GBK 回滚修复 + 侧栏会话卡片改版 · webapp 1.5.2）**：
- **修复自动登记被误判回滚**：12:41 上线的 `adadm.mid_buy_convert_group_1d` 发布成功但语义库没更新——`semantic_register._run` 子进程继承 webapp 的 GBK stdout，`loader.py` 打印非 GBK 字符抛 `UnicodeEncodeError` 被判校验失败并回滚。修：子进程强制 `PYTHONIOENCODING=utf-8` / `PYTHONUTF8=1`，`loader.py` / `check_naming.py` 输出改 `[OK]` / `[FAIL]`；`test_semantic_register.py` 加 GBK 回归 10/10。该表已按冻结产物重发上线（8000 行）并完成语义库登记（`csv/schema/tables/hive/verified`，23 表）。
- **左侧会话卡片改版**：侧栏 332 → **244px**；卡片去掉左上角会话号与底部 `task_id · 时间` 行，时间挪左上角、阶段在右上；需求摘要最多 **2 行**（`-webkit-line-clamp: 2`，截 60 字）。console 105/105、ui_cdp 14/14、gate --offline PASS。

本地演示服务：`uv run python -m adquest.devagent.webapp` → http://127.0.0.1:8760（1.5.2，浅色玻璃拟态视觉，工作区切换在右上角：交互工作台 / 评测看板）：
- **交互工作台**（阶段 8.5–8.16）：输入业务需求 → ① Router 分诊（同时判断是否已有需求：相似度 **>90%** 且目标表已上线 → **优先推荐已有表**并直接给只读实测过的**查询 SQL** + 样例行可复制；点名已上线表也直接推荐；命中但表未上线提示按任务开发；都不命中 → **按新需求起草**：生成档 `qwen4-35b-a3b` 起草新规格（任务号 `N<yymmdd>_<4位hex>`）+ 校验器严格预演（语义层白名单 / build 计划 / PII·restricted / Developer 预演 / 测试覆盖）+ 失败带错误重试 1 次，绝不升 Max）→ ② Analyst 起草规格 → **人工审批① 口语重起草 / 快捷 chips / HiveSQL DDL 预览（分区字段 + 字段 COMMENT）/ 来源标记（新需求 · LLM 起草 或 采用已上线表推荐）/ 确认冻结 / 驳回** →
  ③ Developer（主展示加工口径（LOAD SQL），建表 DDL 折叠）→ **人工确认产物（可手工改 DDL / LOAD SQL，改动过静态校验）** → ④ Tester（固定判据 + 全部用例明细 + 每条 SQL）→ **人工确认测试结果** → ⑤ Reviewer（七规则核查依据表）→ **人工确认审阅裁决** → **人工审批② 打回重修/转人工** 或 **人工审批③ 终审放行**；（放行即发布上线 `adadm.<target>`，幂等；审批①/②/③ 均不索要确认人/操作人/终审人）；
  提交身份固定为数据研发工程师（拥有全流程权限，页面不设角色选择入口）；
  每步人工点击推进一环（会话态自动折叠 Hero 与输入卡，点「＋ 新需求」再展开；需求框 Enter/Ctrl+Enter 提交，错误右下角 toast），
  命中已有需求且表已上线时推荐卡主按钮为「复制查询 SQL 直接取数」，「仍要新建表 / 重新开发（不推荐）」收进折叠入口；会话条支持**返回上一步**（回到前驱阶段并清下游产物，终态不支持）/ 归档 / 取消归档 / 显示已归档 / 删除，会话落 `runs/console/<sid>/`，接口 `/api/console/*`
  （详见 [演示说明](docs/devagent-demo.md) 第五节）；审批① 的 DDL 预览随 JSON 编辑实时刷新（`POST .../ddl-preview`）；
  界面：左上品牌「数据梦工厂」；左侧 244px 为**会话管理**（会话列表：阶段 / 任务号 / 需求摘要 / 更新时间，当前会话高亮，点条目打开；顶部「＋ 新需求」、显示已归档、归档 / 删除；原左侧 Agent 工作流 SVG 与右侧执行链路高度重合，已移除）+ 工作区切换在顶栏右上角（交互工作台 / 评测看板）+ 审批① 以可编辑 HiveSQL DDL 为核心（改 DDL 自动 `ddl-sync` 反向同步 JSON，JSON 默认折叠；「让 Analyst 重起草」为普通按钮，不抢主操作高亮）+ ④⑤ / 终审 / 审批② 确认框内嵌 Tester 报告与 Reviewer 裁决 + 推荐卡主操作区只留复制 SQL、「按新需求起草新 DDL（LLM）」收进折叠（命中已有任务优先按模板创建）+ 执行确认后滚回执行链路顶部 + ③ Developer 产物卡以**加工口径（LOAD SQL）为核心产物**，SQL 展示统一经前端 `fmtSql` 格式化（单行 LLM 输出按子句 / 列 / 表列清单一律换行缩进，建表 DDL 折叠也格式化）+
  顶栏 + Hero + 渐变边框输入卡 + 6 节点执行链路 + 审批面板（spec 摘要 tiles + DDL 预览）+ 产物卡 + trace 日志；
- **评测看板**：`/api/report`、`/api/tasks`、`/api/task/<id>`、`POST /api/run/<id>` 现场跑一条。
详见 [阶段 8 说明](docs/devagent-demo.md)。

<details>
<summary><b>上云（平台一键发布 / 公网链接）</b></summary>

2026-12-15 实测发布成功的配置（平台一键发布，沙箱 Python 3.11、单端口、无 ollama）。
沙箱有四个坑，逐个过：

1. **Python 版本**：沙箱 pyenv 只有 3.11，项目曾带 `.python-version=3.12` → 安装阶段直接失败。
   已删除该文件、`requires-python` 放宽到 `>=3.11`（代码无 3.12 专属语法，本地 3.12 照常跑）。
2. **产物随包上传，不现场造数**：沙箱把 `build/` 当构建产物排除，且现场跑 `cloud_prep.py`
   要 21 次云端向量请求、超过 60 秒启动超时。改为本地先跑一次 `cloud_prep.py`，
   把 `adquest.duckdb` + `build/{schema,whitelist,denylist,vectors_text-embedding-v4_1024}.json`
   复制进 **`deploy_data/`**（非 build 名，不被排除），startCmd 里 `cp` 回目标位置，秒级启动。
   `deploy_data/adquest.duckdb` 因 `*.duckdb` 规则不入库，重建用 `scripts/cloud_prep.py` 后重新 cp。
3. **端口写死 `$PORT` 的值**：平台把端口注入到 Python 进程环境，但**不注入 startCmd 的 shell**——
   `--port "$PORT"` 会展开成空串。分配的端口固定是 `3000`，startCmd 直接写 `--host 0.0.0.0 --port 3000`，
   绕开 `main()` 内部的 PORT 逻辑。
4. **模型配置**：向量化/重排默认硅基流动 bge（startCmd 注入 `SILICONFLOW_API_KEY`）；
   缺 key 会退回本地 ollama（镜像里通常没有，则退成 BM25，`/health` 会说明）。
   旧云端档仍兼容：`ADQUEST_EMBED_BACKEND=cloud` + `DASHSCOPE_API_KEY` → `text-embedding-v4`。

`installCmd`：`pip install -e '.[service]'`（确保 fastapi/uvicorn 装上）。

`startCmd` 形态（密钥由发布配置注入）：

```bash
mkdir -p build && cp deploy_data/*.json build/ && cp deploy_data/adquest.duckdb . && \
export ADQUEST_EMBED_BACKEND=siliconflow SILICONFLOW_API_KEY=... DASHSCOPE_API_KEY=... && \
python -m uvicorn adquest.service.app:app --host 0.0.0.0 --port 3000 --workers 1
```

**访问控制**：当前按用户决定**公网裸奔**——不设 `ADQUEST_ACCESS_CODE`，守卫整体关闭，
连 IP 限流也一起关闭，谁拿到链接都能问、额度无硬上限。要上锁只需在 startCmd 加
`ADQUEST_ACCESS_CODE=...`，会自动启用访问码 + 每 IP 每分钟 `ADQUEST_RATE_LIMIT` 次限流。

`/api/health` 只报 key「配没配」、不回显；验收时 `retrieval` 段应为
`embed_backend: cloud` / `embed_model: text-embedding-v4` / `mode: hybrid`。

</details>

## 目录结构

```
adquest/
├── pyproject.toml        # 项目与依赖声明（duckdb / pyyaml / sqlglot）
├── uv.lock               # 锁定版本（入库，保证可复现）
├── HANDOFF.md            # 交接说明：恢复现场、当前进度、已锁定纪律
├── src/adquest/          # 包本体：generation/（生成·校验·修复·三个出口）、retrieval/（BM25+向量）、service/（阶段 7 HTTP 层 + 单页）
├── src/adquest/devagent/ # 项目一 数据研发多 Agent（阶段 0–8.17）：Analyst 规格冻结（读前审批）+ 新需求 LLM 起草（spec/new_demand.py）/ Developer 最小闭环 + build 计划 / Tester 测试 YAML+报告 / Reviewer 七类规则 + 有限次修复循环 / Router 入口 / demand（相似度 >90% 推荐已上线表 + 查询 SQL）/ harness（状态图·检查点续跑·上下文契约·预算硬上限·逐跳 trace）/ batch（20 条×3 跑批 + 单 Agent 同题对照）/ workflow（交互工作台会话引擎：逐环执行 + 三个审批卡点 + 口语重起草 + 推荐采用 + 新需求留档 + 归档删除）/ caliber（真实库口径 7 项核验）/ webapp + webapp_page（本地 HTML 两页签：浅色玻璃拟态交互工作台 + 评测看板，1.5.2）
├── Dockerfile            # 镜像内自己造数建库；无 ollama 时退 BM25（/api/health 会明说）
├── docker-compose.yml    # docker compose up --build → :8000
├── sql/schema.sql        # 23 张表 DDL（DuckDB，本地可执行 / 唯一来源）
├── sql/schema_hive.sql   # 同结构 Hive 生产版（由 gen_hive_ddl.py 派生，勿手改）
├── sql/dialect.md        # 方言约定：dt 分区、日期函数禁令、差异对照表
├── semantic/tables.yaml  # 23 张表：粒度/分区/枚举/字段中文名/暴露级别
├── semantic/metrics.yaml # 32 个指标的语义层（分级、口径、别名、窗口、口径族）
├── semantic/loader.py    # 语义层加载 + 与 DDL 强一致校验 + 白名单产出
├── config/models.yaml    # 四角色模型配置（生成/向量化/出题/裁判 + 门禁阈值）
├── config/.env.example   # 密钥与 ollama 地址的模板（复制成 .env 再填；.env 不入库也不进镜像）
├── build/*.json          # 产出：schema.json / whitelist.json / denylist.json / retrieval_index.json / vectors_*.json（不入库）
├── scripts/gen_data.py   # 合成数据生成器（stdlib，无依赖）
├── scripts/load.py       # 建库 + 装载 + 4 条冒烟查询
├── scripts/gen_hive_ddl.py   # DuckDB DDL → Hive DDL 派生器
├── scripts/check_dialect.py  # 跨引擎 SQL 回归（Hive 方言书写，DuckDB 执行）
├── scripts/test_loader.py    # 语义层校验器的反向自测（3 类漂移）
├── scripts/check_models.py   # 四角色配置校验 + 自测（同族裁判必被拦下）
├── scripts/check_naming.py   # 命名守卫：库名/表前缀/全限定，四处对齐
├── src/adquest/retrieval/    # 检索层：units（语义层→单元）/ bm25 / hybrid / embedding
├── src/adquest/generation/   # 生成层：select（槽位+粒度可达）/ prompt（静态前缀）/ llm / validate（R1–R19）/ repair（修复循环）/ refuse（拒答话术）/ clarify（三个出口的第三口）/ pipeline
├── index/build_index.py      # 建 Schema 检索索引（BM25）
├── index/build_vectors.py    # 建向量索引（本地 ollama，换模型必须 --force 全量重建）
├── eval/queries.yaml         # 111 条 Schema 召回评测集（template 99 + hard 12，均 synthetic）
├── eval/make_queries.py      # 评测集生成器（带 gold 存在性自检）
├── eval/schema_recall.py     # Recall@5 / MRR 评测，按来源与类型分组，输出失败样例
├── eval/gold_sql.yaml        # 阶段 3/4 端到端题库（41 条：33 条带手写 gold SQL + 8 条该拒，10 条标 hard）
├── eval/run_stage3.py        # 阶段 3 评测：执行通过率 / 结果准确率 / 拒答正确率（同题 3 次取多数）
├── eval/test_compare.py      # 比对器反向自测（Decimal 当数值、舍入容差、计数严格，16 例）
├── eval/test_json.py         # JSON 提取反向自测（围栏 / 前缀 / 双对象 / 数组 / 截断，9 例）
├── eval/bad_sql.yaml         # 静态校验反例集（72 条：33 good + 39 bad，覆盖 R1–R19）
├── eval/test_repair.py       # 修复循环边界自测（拒答不重试 / 无进展即停 / 只追加尾部）
├── eval/hard_slice.py        # 硬题切片：hard:true 的题单独报分（口径陷阱不混进总分）
├── eval/test_validator.py    # 校验器自测（72 条 + gold 33/33 + R19 5 条，不调模型、不连库，秒级）
├── eval/gold_confirm.md      # 真实问法口径确认表（21 条已全认，据此手写 gold）
├── eval/test_refuse.py       # 拒答话术自测（14 单元 + 2 退化 + 2 管道级，桩掉模型）
├── eval/real_candidates.yaml # 真实问法候选池 100 条（A–J 十组，含实测探针记录）
├── eval/real_queries.yaml    # 阶段 6 前置：真实业务问法（62 条：38 该答 / 13 该拒 / 11 该反问；37 条有 gold 全部业务确认，r53–r62 是业务原话）
├── eval/real_questions.txt   # 真实问法收件箱：一行一条原话，# 注释（可直接贴）
├── eval/real_intake.py       # 真实问法入口：出 SQL/拒答/坏掉 + 一致性 + 延迟 + 维度漂移；--draft 只出草稿
├── eval/test_clarify.py      # 反问出口自测（179 条：判定表 / 题库 92 条护栏 / 默认口径兑现 / 选项可点 / 管道，不调模型）
├── eval/test_real_intake.py  # 入口判定逻辑自测（28 条，stub 替身，不调模型不连库）
├── docs/architecture.md      # 架构总览：分层骨架（五层 + 横切知识库）、构建期/运行期全景、产物落盘、向量索引细节
├── docs/stage2-retrieval.md  # 阶段 2 报告：四档实测 + rerank 为何有害 + 已知缺口
├── docs/stage3-generation.md # 阶段 3 报告：端到端实测 + 粒度不可达 + 思考型模型空 content
├── docs/stage4-repair.md     # 阶段 4 报告：修复两档对照 + 「提示词教错了」+ R9 逃逸口封堵
├── docs/pitfalls.md         # 坑台账：评测口径 / 模型调用 / 校验器 / 部署，只记会重复踩的（含「什么不记」）
├── docs/stage-log.md        # 阶段日志：每块改了什么、撞出什么缺陷、数字怎么变的（README 只留结论）
├── docs/stage7-service.md   # 阶段 7 报告：三接口 / SSE 为何不假 / 七个联调缺陷 / Docker 实测
├── data/*.csv            # 生成的数据（不入库）
└── adquest.duckdb        # 本地库（不入库）

`.venv/`、`.idea/`、`data/`、`build/`、`*.duckdb`、`config/.env` 均不入库。
```

## 库与命名

- **库（项目名）`adadm`**：DuckDB 用 `CREATE SCHEMA adadm` 模拟，Hive 用 `CREATE DATABASE adadm`，两边写法一致。
- **表名不带项目前缀**，只按层区分：`mid_*_1d`（中间层）/ `adm_*_ds`（应用层）/ `dim_*_df`（维表）。
- **SQL 一律全限定**写 `adadm.<表名>`，不依赖当前库/搜索路径——这也是「同一份 SQL 两边都能跑」的前提。
- 命名由 `scripts/check_naming.py` 守卫（DDL / Hive / 物理库 / 语义层四处对齐，旧前缀残留即失败）。

## 分区与方言

- **所有事实表按 `dt` 分区，类型 string，格式 8 位 `yyyyMMdd`**（如 `20261212`）；维表不分区。16 张事实表分区、7 张维表不分区。
- **多天数据放同一张表，靠 `dt` 区分分区**，不物理分表。当前每张事实表 200 个分区（`20260527` ~ `20261212`），单日 120 行。
- `dt` 8 位定长字符串的字典序比较等价于日期比较，**时间过滤不依赖任何日期函数**：`where dt between '20261206' and '20261212'`。
- 对外 SQL 以 **Hive/Spark SQL 为第一方言**，本地经 sqlglot 转写成 DuckDB 执行；单边写法（`QUALIFY`、`LATERAL VIEW`、`::`、`nvl`）一律禁用。
- 两条反例已固化为回归用例：① 用 `'2026-11-12'` 带横线格式过滤 8 位 `dt`，**不报错、静默返回 0 行**；② 在 `dt` 上套 `date_sub/date_format`，8 位格式下语义不稳。
  因此时间边界一律由**代码**算成 `yyyyMMdd` 字符串再拼进 SQL，**不交给模型口算**。

详见 [`sql/dialect.md`](sql/dialect.md)。


## 表结构（23 张）

**库（项目名）`adadm`，表名不带项目前缀，按层区分**；SQL 里一律全限定书写 `adadm.<表名>`。

| 层 | 数量 | 命名模式 | 说明 |
| --- | --- | --- | --- |
| 维表 | 7 | `adadm.dim_{实体}_df` | industry / principle / game / ad_pos / group / ad / policy，不分区 |
| 中间层 | 10 | `adadm.mid_{主题}_1d` | 单日粒度（当天数据落在当天分区），粒度到 `ad_id` / `group_id` |
| 应用层 | 5 | `adadm.adm_{场景}_{主题}_ds` | 当日 ＋ 近 7/30/90/180 天的多周期宽表 |

命名由 `scripts/check_naming.py` 守住：DDL / Hive / 物理库 / 语义层四处必须对齐，旧前缀残留或漏写库名即失败。

七个关联键：`principle_id`（委托人）、`group_id`（投放单元）、`ad_id`（创意）、`ad_pos_id`（广告位）、`game_id`、`industry_id`、`policy_id`。

## 语义层与字段权限（阶段 1）

`semantic/` 是「Agent 能看什么」的唯一真相。23 张表 195 个字段全部标注中文名、类型、枚举含义与**暴露级别**：

| 级别 | 含义 | 当前数量 |
| --- | --- | --- |
| `query` | 可出现在生成的 SQL | 165 |
| `restricted` | 存在但默认拒答（客户真名、合同期、分成系数、对账差异） | 16 |
| `pii` | 永不进 SQL / 永不进 prompt（`user_id`、人群标签） | 5 |

两条边界规则：
1. **能算数、不点名**：金额类指标（消耗 / LTV / 结算 / ROI）可查到 `principle_id` 粒度，但 `principle_name`（客户真名）属 `restricted`。
2. **整表不暴露 2 张**：`mid_user_tag_1d`（个人标签）、`adm_algo_feature_ds`（算法特征，含 `user_id` + label）。它们连字段白名单都不进。

**语义层与 DDL 是硬绑定的**：`semantic/loader.py` 逐表比对表名、字段名、**字段顺序**、类型，任一处漂移就退出码 1。
`scripts/test_loader.py` 再反向验证这道门禁不是摆设——故意制造「字段名拼错 / 顺序错位 / 类型写错」三类漂移，**4 / 4 全部被拦下**。

产出 `build/`：`schema.json`（给检索与 Prompt 组装）、`whitelist.json`（阶段 3 生成后校验用）、`denylist.json`（阶段 5 拒答理由）。

**指标里另标注了三个容易埋雷的属性**：
- `additive: false`（2 个 UV 指标）——跨天不可 `sum`，必须带去重口径或按天保留；
- `cross_table: true`（4 个）——分子分母不在同一张表，附 `join_hint`，检索时必须把两张表一起召回；
- `formal: false`（3 个）——口径还是业务语言（如「按阶梯取档」），不得直接当公式执行。

## 模型选型（四角色）

**不存在一个模型通吃**：四个位置判据不同，混用会直接污染评测结论。

| 角色 | 选定 | 单价（元/百万） | 判据 |
| - | - | - | - |
| ① 代码生成（NL2SQL） | **Qwen4-35B-A3B**（Apache 2.0，35B 总参 / 3B 激活）→ 失败升级 Qwen4-Max | 0.4 / 2.4（缓存 0.02）<br>升级档 10.7 / 32 | 高频调用 + 结果可硬校验，便宜模型 + 重试更划算；**本机 18GB 内存可跑同一权重**，断网演示不换模型 |
| ② 向量化 + 重排 | **硅基流动免费 `BAAI/bge-m3`（1024 维）+ `BAAI/bge-reranker-v2-m3`**（2026-12-16 定；key 经 `SILICONFLOW_API_KEY` 注入）；缺 key 退回本地 ollama `qwen3-embedding:0.6b`；旧云端档 `text-embedding-v4` 仍兼容 | 0（免费档） | 202 条单元全量索引看 Recall@5 / MRR ≥ 0.90 / 0.70；**bge-m3 实测 2026-12-16：Recall@5 0.977 / 全覆盖 0.964 / MRR 0.932（纯 BM25 0.955 / 0.937 / 0.949）**，门禁 PASS（旧 qwen3-embedding 基线 0.991/0.982/0.938）；换模型须全量重建缓存 |
| ③ 评测集生成 | DeepSeek-v4-pro | 12 / 24 | **必须与生成侧异族**，防「自产自证」 |
| ④ 评测裁判 | DeepSeek-v4-pro 主 + GLM 副 | 12 / 24 | 能力高于被测 + 异族 + **换序双判** |

三条纪律写成了可执行断言（`scripts/check_models.py`）：**裁判与生成不得同族、主副裁不得同族、embedding 必须声明换模型即全量重建索引**。
`--selftest` 故意制造五类破坏配置，**6 / 6 全部拦下**——包括最容易犯的「把裁判也换成 Qwen 图省事」。

第四条不是技术判据，是流程红线：**调升级档（Qwen4-Max）必须先得到人确认**，不得静默升级。
理由不是省钱——贵模型会把错误藏起来，让一个本该被校验拦下的问题看起来跑通了。未获确认时的行为是**拒答并说明「该问题需要更强模型，待确认」**。这条同样由 `check_models.py` 断言（`escalate.requires_approval` 漏了就 FAIL），不是口头约定。

关键工程点：判分以**执行结果集比对**为主，LLM 只在语义等价 SQL 与「该不该反问」上兜底，所以裁判调用量小、可以用旗舰级；而生成侧用便宜模型，靠重试 + 静态校验 + 白名单拦住错误。两者单价差 13–27 倍，但各自在正确的位置上——**升级档单次成本是主力的 13 倍，所以「升级率 <20%」不是保险系数，是成本闸门**。

## 列命名规范（三条硬规则）

| 后缀 | 语义 |
| --- | --- |
| `_1d` / `_7d` / `_30d` / `_90d` / `_180d` | 观察窗口；**`_xxd` 本身即聚合，不加 `_sum`** |
| `_7d_avg` / `_30d_avg` | 观察窗口的日均 |
| `_1d` / `_24h` / `_3d` / `_7d` / `_30d` / `_90d` / `_180d` | **归因窗口**（转化当天 / 24h / 3d / …） |

1. **`_1d` 有两种语义，靠指标族区分**：`ad_cost_1d` 是当日消耗（观察族），`ltv_iap_1d` 是转化当天 LTV（归因族）。语义层用 `family` 字段锁定，不让模型猜。
2. **比率型指标不存窗口聚合列**：`ctr` / `cpa` / `roi` 一律用分子分母各自取窗口值现算，禁止 `ctr_7d_avg` 这类列（「7 日 CTR 的平均」无数学意义）。
3. **ROI 属归因族**：`roi_7d = ltv_total_7d / ad_cost_1d`，不可与 `ad_cost_7d` 直接相除。

## 指标分级（32 个）

- **P0（11）**：`ad_cost`、`ad_expo_cnt`、`ad_clk_cnt`、`activate_cnt`、`ltv_iaa`、`ltv_iap`、`ltv_total`、`roi`、`settle_amt`、`achieve_rate`、`new_uv`
  → 语义层必须精确，面试会追问，简历只引这几个。
- **P1（14）**：`ctr`、`cpc`、`cvr`、`cpa`、`media_revenue`、`ecpm`、`ad_show_cnt`、`show_uv`、`attrib_rate`、`pay_rate_7d`、`revisit_uv`、`revisit_rate`、`retention_1d`、`base_amt`
- **P2（7）**：`arpu`、`imp_per_dau`、`link_revisit_ratio`、`policy_ratio`、`payout_cnt`、`diff_amt`、`industry_cost`

详见 `semantic/metrics.yaml`。

## 已实现的自洽约束（`gen_data.py` 自动校验）

- **LTV 归因窗口单调**：`ltv_*_1d <= ltv_*_24h <= ... <= ltv_*_180d`，0 异常
- **ROI 窗口单调**：`roi_1d <= ... <= roi_180d`，0 异常
- **观察窗口对得上**：`ad_cost_7d` 与按明细重算结果逐分一致
- **结算不超基数**：`settle_amt <= expect_amt`，0 异常
- **粒度自洽**：`Σ(ad_id 级消耗) == Σ(group_id 级消耗)`
- **量级合理**：CPC 0.5–3 元、eCPM 10–80 元、`roi_180d` 多在 0.5–1.3

## 当前进度

> 每个阶段只留一句**核心动作**和一句**核心结论**；数字与缺口在下面的明细里。

| 阶段 | 核心动作 | 核心结论 | 状态 |
| --- | --- | --- | --- |
| 0 定范围与备料 | 先把「答什么 / 不答什么」写死：域收窄到游戏广告，32 个指标逐个标口径与暴露级别 | 口径与权限是**输入**而不是产物——先有边界，模型才有可遵守的约束 | 完成 |
| 0.5 分区与方言对齐 | 一份 DDL 派生 Hive / DuckDB 两版；SQL 一律全限定、禁日期函数 | 方言差异必须在**书写规范**里消灭一次，否则后面每条 SQL 都要判两遍 | 完成 |
| 1 语义层 | 23 张表 / 195 字段 / 32 指标写成 yaml（2 张整表不暴露 → 可查 21 张 / 白名单 173 字段），`loader` 与 DDL 逐字段对账并产出白名单 | 语义层要当唯一来源，且必须**能被证伪**——反向自测（漂移必须被拦）比「校验通过」更有信息量 | 完成 |
| 2 Schema 检索 | 语义层直接切成 205 个检索单元，BM25 与向量做 rrf 混合（w_vec=0.3） | **rerank 实测有害、决定不引入**；剩下的丢分是「维度槽位」，检索救不了 | 完成 |
| 3 受控生成 | 静态校验 R1–R8 挡在模型与库之间，口径写进 prompt 静态前缀 | 分水岭不是模型写不写得出 SQL，是**口径能不能变成可判定的规则**；拦住 ≠ 答得出 | 完成 |
| 4 校验与自修复 | 只修 `invalid` / `error` 的受控修复循环 ＋ 题库 10 → 41 条 | 涨分的是**入口**（prompt + 规则）不是重试（修复 0 触发）；扩题比调参更能暴露缺陷 | 完成 |
| 4.5 语义层可用性守卫 | 唯一键 / join 基数 / 列时间语义三条「非字段」声明进语义层，校验器加到 R13 | **存在性 ≠ 可用性**：基数要拿真库验、语义要标在列上；扇出会藏进子查询 | 完成 |
| 4.6 造数缺口 + 单值守卫 | 造数缺口按声明粒度拆行保和；R14 用「问法要不要多条」判单值 | 「列在」≠「能用」，判据只能是 `count(col)`；**尺子的假警报和真缺陷一样要修** | 完成 |
| 5 结果自证与拒答 | 修到无路可走时，把「数仓给不了」翻译成拒答 + 替代口径（`refuse.py`）；「模型写错」仍留 `invalid` | **拦下不是交付**：只有结构不可达 / 口径不可得才许说「答不了」，而且必须给替代口径 | 完成（结果卡已摊开窗口/口径/假设/执行明细） |
| 6 评测体系 | 真实问法入口先跑通（62 条 ×3 + 原话收件箱 + 三分类草稿） | **不收自己出的题**：gold 按「谁写的」分两档报，样本小就说样本小 | 完成（`eval/gate.py` 一条命令出结果卡） |
| 7 服务化 | 三个出口包成 HTTP（`/api/ask`、`/api/ask/stream` SSE、`/api/health`、`/api/schema`、`/api/examples`）+ 零依赖单页 + Docker 一条命令起 | 服务层只该做搬运：界面能承诺「数据没到就拒 / 问不清先问 / 数只是上限就说」，是因为闸门在 `ask()` 里，不是页面写了文案 | 完成 |
| 8 作品化 | 3 分钟演示录屏 + 对外结果卡（还没做） | 前面所有证据要能被别人在几分钟内看到，而不是靠读文档 | 待做 |

### 各阶段明细

每块改了什么、撞出什么缺陷、数字怎么变的，见 **[阶段日志](docs/stage-log.md)**（约 4 千字，含每轮的日期与题库规模；README 只留结论）。

## 已知局限

主动写在这里，因为「知道自己不知道什么」比多刷两个点更能说明这套东西是怎么搭的。

**数据是合成的，不是生产数据。**
分布、ROI 与 LTV 的关系曲线都是按业务经验设的假设值（`gen_data.py` 固定种子，可复现）。
能证明的是「口径与权限可以变成模型必须遵守的约束」，证明不了「这套口径在真实库里成立」。

**样本量小，而且大半是自造题。**
有 gold 的真实问法只有 37 条、业务原话只有 11 条。合成题库的 1.000 不能和它相加，
也不能当准确率对外说——所以上面的数字表把它们拆成两行报。单次抽样的 41/41 只说明「没坏」。

**只做单轮。**
「跟上周比呢」这类承接上文的话，靠「反问 + 默认口径」补一次，不是真的改 `ask()` 支持多轮。
真做多轮要动入参与整套评测方式（题库 62 条全是单轮），那是另一个阶段的事——
所以现在的做法是**承认看不到上一句**，而不是假装记得。

**检索已接近上限，向量贡献有限。**
纯 BM25 0.955 / 混合 0.977（bge-m3，2026-12-16）——向量只补了 2.2pp，而且 rerank 实测**有害**（旧档 0.991→0.968），干脆不引入。
剩下的丢分是「维度槽位」（问了渠道、但语义层没有这一维），检索救不了，只能靠反问。

**口径还有四个没定死。**
`achieve_rate` 的分母（暂按政策目标消耗）、`arpu` 的 DAU 口径（暂按游戏 DAU）、
`mid_game_1d` 的命名与粒度（表名叫 game，粒度却是 `industry × principle`，列里没有 `game_id`）、
单日表是否保留 `mid`。都是等业务拍板的事，写进 `eval/real_confirm.md`，不猜。

**不支持跨域 join、不支持实时。**
域收窄到游戏广告；所有表都是离线日分区（`dt` 粒度），没有分钟级数据源——
所以「实时的有没有」走拒答并说明原因，而不是拿昨天的数顶上。

**升级档必须人工确认。**
调 `Qwen4-Max` 要先有人点头（`config/models.yaml` 的 `policies`，`check_models.py` 断言）。
不是为了省钱：贵模型会把错误藏起来，让本该被校验拦下的问题看起来跑通了。

**还没做的。**
项目二阶段 8 作品化（3 分钟演示录屏 + 对外结果卡）尚未做。项目一阶段 8 已有结果卡
`build/devagent_gate_card.md` 与本地演示服务（`python -m adquest.devagent.webapp`，1.5.2 浅色界面，含「交互工作台」逐环执行 + 人工审批（审批① 可编辑 HiveSQL DDL 反向同步 JSON）+ 人工确认卡点（③ 可手工改 DDL / LOAD SQL）+ 返回上一步
+ 口语重起草 + 权限固定为数据研发工程师 + 审批① HiveSQL DDL 预览 + ③ 加工口径 ④⑤ 明细卡 + 终审放行即发布上线 + 相似度 >90% 推荐已上线表与查询 SQL + 全新需求 LLM 起草 + 归档删除，与「评测看板」两页签），但演示录屏与云端部署按要求暂停、未做。
项目一的门禁边界两项已改为自动核验（升级率走 LLM 调用台账；真实库口径接 `--prod-db` 跑 `caliber.py`）——
前者有模型调用才是真判据（离线仍标未自动核验），后者要对**生产库快照**接 `--prod-db` 才算 PASS
（未接入仍标未自动核验并写明合成库自洽 7/7）；项目二 `eval/gate.py` 这两项仍照旧标「未自动核验」。
