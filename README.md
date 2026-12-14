# adquest · 语义层驱动的自助取数 Agent

> 领域样例：游戏广告域（22 表 / 184 字段 / 30 指标）

把「业务方一句口语」变成「可信数字 + 口径说明 + 不敢答就拒答」。

多数 NL2SQL 项目停在这一步：模型能写出语法正确的 SQL。但在企业里 SQL 写对只是及格线，真正卡住取数自动化的是下面三件事，而它们都不是模型能力问题：

| 卡点 | 真实表现 | 这里的解法 |
| --- | --- | --- |
| **口径** | 同一个 ROI 三套算法，模型不知道用哪套；报出来的数跟业务手算的对不上 | 30 个指标写成可执行的语义层：窗口、口径族、业务别名，并用 `formal: false` 标出「仍是业务语言、不得当公式执行」 |
| **权限** | 客户真名、合同金额、分成系数不能进 SQL；一刀切拒答又会废掉一半分析 | 三档暴露（163 可查 / 16 受限 / 5 PII），规则是「**能算数、不点名**」：金额可查到 `principle_id`，`principle_name` 直接拒答 |
| **验收** | 数交出去错了，责任落在数据开发身上，于是他宁可自己再核一遍也不用工具 | 结果带口径说明与执行证据；拿不准先反问，够不上置信度就拒答，不硬编一个数交差 |

一句话：**要证明的是「数仓的口径、权限、验收可以变成模型必须遵守的约束」，会写 SQL 只是副产品。**

**当前状态（2026-12-14）**：地基（阶段 0–1）、Schema 检索（阶段 2）、受控生成（阶段 3）、受控自修复（阶段 4）已完成——22 表语义层、双方言 DDL 派生、跨引擎回归 7/7、语义层与 DDL 强一致校验 + 反向自测 11/11、Schema 召回 Recall@5 **0.991** / 全覆盖 **0.982**（[阶段 2 报告](docs/stage2-retrieval.md)）；端到端 **41 条** × 3 次取多数：执行通过率 **1.000**、结果准确率 **1.000**、拒答正确率 **1.000**、端到端 **1.000**、稳定率 **1.000**（自修复开/关两档同分、触发 0 次；硬题切片 10/10），静态校验器 R1–R10 反例自测 **27/27**、比对器自测 **16/16**、修复器自测 **24/24**、语义层自测 **11/11**（[阶段 3 报告](docs/stage3-generation.md) / [阶段 4 报告](docs/stage4-repair.md)）。踩坑与口径沿革见 [坑台账](docs/pitfalls.md)。

未实现：结果自证与拒答话术（阶段 5）、评测体系（阶段 6）。阶段 6 的前置件**真实问法入口**已接首批 **30 条**：`real_queries.yaml` 31 条 × 3 次取多数——误拒 **0**、该拒未拒 **2**、空结果 **1**、稳定性 **0.935**、p50 1.67 s；21 条尚无 gold，只报链路不报准确率，见 [真实问法入口](docs/real-questions.md) §八。详见[当前进度](#当前进度)与[架构总览](docs/architecture.md)。本 README 只把**已跑通的部分**写成既成事实。

> 本仓库所有数据均为**合成数据**（`scripts/gen_data.py` 生成，固定种子可复现），schema 基于真实业务经验脱敏重建，不含任何真实业务数据与客户信息。

## 快速开始

```bash
uv sync                                 # 建 .venv，装 duckdb / pyyaml / sqlglot
uv run python scripts/gen_data.py       # 生成 22 张表的 CSV（约 30 秒）
uv run python scripts/load.py           # 建库 + 装载 + 冒烟查询
uv run python scripts/gen_hive_ddl.py   # 派生出 Hive / Spark SQL 生产版 DDL
uv run python scripts/check_dialect.py  # 6 条 SQL 在 Hive 解析 + DuckDB 执行双跑（含 1 条反例）
uv run python semantic/loader.py        # 语义层 ↔ DDL 强一致校验，产出字段白名单
uv run python scripts/test_loader.py    # 反向自测：字段漂移必须被拦下
uv run python scripts/check_models.py   # 四角色模型配置校验（--selftest 验证校验器本身）
uv run python scripts/check_naming.py   # 命名守卫：库 adadm + mid_/adm_/dim_ 前缀（--selftest 4 类破坏）
uv run python index/build_index.py      # 阶段 2：建 Schema 检索索引（201 单元）+ 打印统计
uv run python eval/make_queries.py      # 阶段 2：生成 111 条 Schema 召回评测集
uv run python eval/schema_recall.py     # 阶段 2：跑 Recall@5 / MRR（门禁 0.90 / 0.70）
uv run python eval/test_validator.py    # 阶段 3/4：静态校验器自测（27 条，秒级）
uv run python eval/test_compare.py      # 阶段 3/4：比对器反向自测（16 条，含维度键剔除）
uv run python eval/test_json.py         # 阶段 3/4：JSON 提取反向自测（9 条，围栏/双对象/截断）
uv run python eval/test_repair.py       # 阶段 4：修复循环边界自测（stub 断言，24 条，不调模型）
uv run python eval/run_stage3.py        # 阶段 3/4：端到端 41 条 ×3 次（调模型，约 ¥0.1；--repairs 0 为对照档）
uv run python eval/hard_slice.py        # 阶段 4：硬题切片（10 条口径陷阱单独算）
uv run python eval/test_real_intake.py  # 阶段 6 前置：真实问法入口判定自测（18 条，不调模型）
uv run python eval/real_intake.py --from-text eval/real_questions.txt   # 阶段 6 前置：跑贴进来的业务原话
uv run python -m adquest.generation.pipeline "最近7天消耗是多少"   # 单条查询（需 PYTHONPATH=src）
```

也可先激活 `.venv`（`.venv\Scripts\activate`）后直接用 `python`。

产物：`adquest.duckdb`（22 张表，120,725 行）。

## 目录结构

```
adquest/
├── pyproject.toml        # 项目与依赖声明（duckdb / pyyaml / sqlglot）
├── uv.lock               # 锁定版本（入库，保证可复现）
├── HANDOFF.md            # 交接说明：恢复现场、当前进度、已锁定纪律
├── src/adquest/          # uv 包骨架（预留：Agent 服务入口）
├── sql/schema.sql        # 22 张表 DDL（DuckDB，本地可执行 / 唯一来源）
├── sql/schema_hive.sql   # 同结构 Hive 生产版（由 gen_hive_ddl.py 派生，勿手改）
├── sql/dialect.md        # 方言约定：dt 分区、日期函数禁令、差异对照表
├── semantic/tables.yaml  # 22 张表：粒度/分区/枚举/字段中文名/暴露级别
├── semantic/metrics.yaml # 30 个指标的语义层（分级、口径、别名、窗口、口径族）
├── semantic/loader.py    # 语义层加载 + 与 DDL 强一致校验 + 白名单产出
├── config/models.yaml    # 四角色模型配置（生成/向量化/出题/裁判 + 门禁阈值）
├── build/*.json          # 产出：schema.json / whitelist.json / denylist.json / retrieval_index.json / vectors_*.json（不入库）
├── scripts/gen_data.py   # 合成数据生成器（stdlib，无依赖）
├── scripts/load.py       # 建库 + 装载 + 4 条冒烟查询
├── scripts/gen_hive_ddl.py   # DuckDB DDL → Hive DDL 派生器
├── scripts/check_dialect.py  # 跨引擎 SQL 回归（Hive 方言书写，DuckDB 执行）
├── scripts/test_loader.py    # 语义层校验器的反向自测（3 类漂移）
├── scripts/check_models.py   # 四角色配置校验 + 自测（同族裁判必被拦下）
├── scripts/check_naming.py   # 命名守卫：库名/表前缀/全限定，四处对齐
├── src/adquest/retrieval/    # 检索层：units（语义层→单元）/ bm25 / hybrid / embedding
├── src/adquest/generation/   # 生成层：select（槽位+粒度可达）/ prompt（静态前缀）/ llm / validate（R1–R10）/ repair（修复循环）/ pipeline
├── index/build_index.py      # 建 Schema 检索索引（BM25）
├── index/build_vectors.py    # 建向量索引（本地 ollama，换模型必须 --force 全量重建）
├── eval/queries.yaml         # 111 条 Schema 召回评测集（template 99 + hard 12，均 synthetic）
├── eval/make_queries.py      # 评测集生成器（带 gold 存在性自检）
├── eval/schema_recall.py     # Recall@5 / MRR 评测，按来源与类型分组，输出失败样例
├── eval/gold_sql.yaml        # 阶段 3/4 端到端题库（41 条：33 条带手写 gold SQL + 8 条该拒，10 条标 hard）
├── eval/run_stage3.py        # 阶段 3 评测：执行通过率 / 结果准确率 / 拒答正确率（同题 3 次取多数）
├── eval/test_compare.py      # 比对器反向自测（Decimal 当数值、舍入容差、计数严格，12 例）
├── eval/test_json.py         # JSON 提取反向自测（围栏 / 前缀 / 双对象 / 数组 / 截断，9 例）
├── eval/bad_sql.yaml         # 静态校验反例集（11 good + 16 bad，覆盖 R1–R10）
├── eval/test_repair.py       # 修复循环边界自测（拒答不重试 / 无进展即停 / 只追加尾部）
├── eval/hard_slice.py        # 硬题切片：hard:true 的题单独报分（口径陷阱不混进总分）
├── eval/test_validator.py    # 校验器自测（不调模型、不连库，秒级）
├── eval/real_queries.yaml    # 阶段 6 前置：真实业务问法（原话照抄；允许无 gold；现仅 1 条 confirmed）
├── eval/real_questions.txt   # 真实问法收件箱：一行一条原话，# 注释（可直接贴）
├── eval/real_intake.py       # 真实问法入口：出 SQL/拒答/坏掉 + 一致性 + 延迟 + 维度漂移；--draft 只出草稿
├── eval/test_real_intake.py  # 入口判定逻辑自测（18 条，stub 替身，不调模型不连库）
├── docs/architecture.md      # 架构总览：分层骨架（五层 + 横切知识库）、构建期/运行期全景、产物落盘、向量索引细节
├── docs/stage2-retrieval.md  # 阶段 2 报告：四档实测 + rerank 为何有害 + 已知缺口
├── docs/stage3-generation.md # 阶段 3 报告：端到端实测 + 粒度不可达 + 思考型模型空 content
├── docs/stage4-repair.md     # 阶段 4 报告：修复两档对照 + 「提示词教错了」+ R9 逃逸口封堵
├── docs/pitfalls.md         # 坑台账：评测口径 / 模型调用 / 校验器 / 成本，只记会重复踩的（含「什么不记」）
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

- **所有事实表按 `dt` 分区，类型 string，格式 8 位 `yyyyMMdd`**（如 `20261212`）；维表不分区。15 张事实表分区、7 张维表不分区。
- **多天数据放同一张表，靠 `dt` 区分分区**，不物理分表。当前每张事实表 200 个分区（`20260527` ~ `20261212`），单日 120 行。
- `dt` 8 位定长字符串的字典序比较等价于日期比较，**时间过滤不依赖任何日期函数**：`where dt between '20261206' and '20261212'`。
- 对外 SQL 以 **Hive/Spark SQL 为第一方言**，本地经 sqlglot 转写成 DuckDB 执行；单边写法（`QUALIFY`、`LATERAL VIEW`、`::`、`nvl`）一律禁用。
- 两条反例已固化为回归用例：① 用 `'2026-11-12'` 带横线格式过滤 8 位 `dt`，**不报错、静默返回 0 行**；② 在 `dt` 上套 `date_sub/date_format`，8 位格式下语义不稳。
  因此时间边界一律由**代码**算成 `yyyyMMdd` 字符串再拼进 SQL，**不交给模型口算**。

详见 [`sql/dialect.md`](sql/dialect.md)。


## 表结构（22 张）

**库（项目名）`adadm`，表名不带项目前缀，按层区分**；SQL 里一律全限定书写 `adadm.<表名>`。

| 层 | 数量 | 命名模式 | 说明 |
| --- | --- | --- | --- |
| 维表 | 7 | `adadm.dim_{实体}_df` | industry / principle / game / ad_pos / group / ad / policy，不分区 |
| 中间层 | 10 | `adadm.mid_{主题}_1d` | 单日粒度（当天数据落在当天分区），粒度到 `ad_id` / `group_id` |
| 应用层 | 5 | `adadm.adm_{场景}_{主题}_ds` | 当日 ＋ 近 7/30/90/180 天的多周期宽表 |

命名由 `scripts/check_naming.py` 守住：DDL / Hive / 物理库 / 语义层四处必须对齐，旧前缀残留或漏写库名即失败。

七个关联键：`principle_id`（委托人）、`group_id`（投放单元）、`ad_id`（创意）、`ad_pos_id`（广告位）、`game_id`、`industry_id`、`policy_id`。

## 语义层与字段权限（阶段 1）

`semantic/` 是「Agent 能看什么」的唯一真相。22 张表 184 个字段全部标注中文名、类型、枚举含义与**暴露级别**：

| 级别 | 含义 | 当前数量 |
| --- | --- | --- |
| `query` | 可出现在生成的 SQL | 163 |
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
| ② 向量化 | **实际索引：本地 ollama `qwen3-embedding:0.6b`**（1024 维，零成本、断网可跑）；云端备选 text-embedding-v4 / bge-m3 | 0（本地）/ 0.5 | 201 条单元全量索引，看 Recall@5；实测向量只补 0.9pp |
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

## 指标分级（30 个）

- **P0（10）**：`ad_cost`、`ad_expo_cnt`、`ad_clk_cnt`、`activate_cnt`、`ltv_iaa`、`ltv_iap`、`ltv_total`、`roi`、`settle_amt`、`achieve_rate`
  → 语义层必须精确，面试会追问，简历只引这几个。
- **P1（13）**：`ctr`、`cpc`、`cvr`、`cpa`、`media_revenue`、`ecpm`、`ad_show_cnt`、`show_uv`、`attrib_rate`、`revisit_uv`、`revisit_rate`、`retention_1d`、`base_amt`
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

| 阶段 | 状态 |
| --- | --- |
| 0 定范围与备料 | 完成（域＝游戏广告；30 指标分级；五类题样例已出） |
| 0.5 分区与方言对齐 | **完成**（`dt` 分区、Hive/DuckDB 双方言 DDL 派生、7 条跨引擎回归） |
| 1 语义层 | **完成**（表级 22 张 / 字段 184 个 / 指标 30 个；白名单 163、受限 16、PII 5；loader 与 DDL 强一致，反向自测 4/4） |
| 2 Schema 检索 | **完成**（201 单元：171 字段 + 30 指标；BM25 0.955/0.949 → 混合 rrf 向量权重 0.3 达 **0.991/0.938**，全覆盖 0.982；rerank 实测有害，已决定不引入；缺口=维度槽位，归阶段 3） |
| 3 受控生成 | **完成**（Qwen4-35B-A3B，thinking 默认关；当天口径：端到端 10 条 ×3 次取多数 → 执行 0.875 / 准确 0.875 / 拒答 1.000 / 稳定率 1.000；静态校验 R1–R8 反例自测 19/19；缺口=无人审自修，归阶段 4 —— 阶段 4 已把它扩到 41 条、R1–R10） |
| 4 校验与自修复 | **完成**（受控修复：只修 `invalid`/`error`、每轮全量复校、无进展即停、拒答不是入口；题库 10 → **41 条**（33 SQL + 8 该拒，含 10 条 hard）；扩题当场抓出 5 处规则/尺子缺陷（单日求和误拦、派生列误拦、跨天累计漏判、槽位把指标名里的维度词当分组、int 型 `*_id` 被当数值），全部修在规则侧；最终 41 条 ×3 次两档均 **1.000**、稳定率 1.000、修复 0 触发；校验器 27/27、比对器 16/16、修复器 24/24） |
| 5 结果自证与拒答 | 待做 |
| 6 评测体系 | 待做（双指标 + 门禁；出题 DeepSeek-v4-pro 异族，裁判双裁换序 + kappa ≥0.6）。**前置件已建并接入首批 30 条**：`real_queries.yaml`（31 条）+ `real_intake.py`（链路/一致性/延迟/维度漂移）+ 100 条候选池 + 收件箱；判定自测 18/18。实测：误拒 0、该拒未拒 2（错 join 键 / 扇出）、空结果 1（LTV 表 game_id 全 NULL）、稳定性 0.935；21 条待人工确认 gold |
| 7 服务化 | 待做 |
| 8 作品化 | 待做 |

## 已知局限（README 主动写，面试是加分项）

- 不支持跨域 join；不支持实时；口径仅覆盖 30 个指标。
- 数据为合成，`roi` 与 LTV 的关系曲线是假设值，不代表真实业务分布。
- `achieve_rate` 分母暂按「政策目标消耗」定义（待业务确认）；`arpu` 的 DAU 口径暂按「游戏 DAU」。
- 通用大宽表 `mid_game_1d` 命名待确认，粒度暂到 `industry × principle`。
