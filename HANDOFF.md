# HANDOFF · 换会话从这里开始

> 完整交接文档（含背景、证据、坑、开场提示词）在飞书：
> 《项目一 交接文档 自助取数Agent》https://xcnpn1e74awe.feishu.cn/docx/EpLMdDSqJot950xCk8vcHRC4nie
> 本文只放**恢复现场必需**的内容，冲突时以代码与 `git log` 为准。

## 1. 恢复现场（8 条命令全绿即可开工）

```bash
cd D:/study/AI/adquest
uv sync
uv run python scripts/gen_data.py
uv run python scripts/load.py
uv run python scripts/gen_hive_ddl.py
uv run python scripts/check_dialect.py   # 应 7/7
uv run python semantic/loader.py         # 应全绿（含 30/30 grains + 108 词条一义一名）
uv run python scripts/test_loader.py     # 应 11/11
uv run python scripts/check_models.py    # 应 PASS
uv run python scripts/check_naming.py    # 应 ✅（库 adadm + mid_/adm_/dim_ 前缀）
```

## 2. 当前进度

已完成：阶段 0（范围与备料）、0.5（分区与方言）、1（语义层 22 表 / 184 字段 / 30 指标）、
阶段 2（Schema 检索：201 单元；补词表后 BM25 退到 0.955/0.937，混合到 **0.991/0.938、全覆盖 0.982**；
rerank 实测否决）、阶段 3（受控生成：端到端 10 条 ×3 次取多数 → 执行 **0.875** / 准确 **0.875** / 拒答 **1.000** /
稳定率 **1.000**，静态校验 R1–R8 反例自测 **19/19**、比对器 **12/12**、JSON 提取 **9/9**、语义层 **11/11**）。
以上均为 2026-12-14 A1 改名重建索引 + 比对器换尺子后的实测值。
**注意：12-14 换了比对器，旧分数不可直接相减**——旧 `_nums()` 只收 int/float，金额列是 `Decimal` 被整列跳过，
8 条 SQL 题里 6 条从未参与比较（见坑台账第 2 条）。

**阶段 3 的六条硬事实，接手前必看**（详见 `docs/stage3-generation.md`）：
1. **比对器认不认 `Decimal`，直接决定分数真不真**：金额列是 `DECIMAL(38,2)`，duckdb 返回
   `decimal.Decimal`。旧 `_nums()` 只收 int/float，整列被跳过，gold 与答案两侧同时空集 → 判「相等」。
   8 条 SQL 题里 6 条因此**从未参与比较**。现口径：`_flat()` 收 Decimal / 逐值相对容差 1e-5 /
   gold 无数值判错，反例自测 `eval/test_compare.py` 12/12。**改比对口径必须先跑它。**
2. 「消耗/激活 按游戏」**在数仓里不存在**：`ad_cost` 的 4 张表都没 `game_id`，`dim_game_df` 只能经
   `principle_id` 相连（一对多，会放大数值）。判据 = **维表主键必须在事实表列里**，判不过直接拒答
   （`select.py: granularity_check`），**不花钱调模型**。
3. `qwen4-35b-a3b` 是思考型模型：`reasoning_content` 与 `content` 分离，**推理 token 计入 max_tokens**，
   预算被吃光时返回**空字符串且不报错**（`llm.EmptyContent`）。默认 `enable_thinking: false`；
   要开就把 `max_tokens` 抬到 3000+。
4. 前缀缓存实测命中 **5376/5.6K ≈ 95%**，单次成本 ≈ ¥0.0005。改 prompt 时**静态段必须一字不动**，
   few-shot 与 schema 摘要都在静态段里。
5. 变现表的曝光列自 **2026-12-14** 起叫 **`media_expo_cnt`（广告位曝光量）**，原名 `ad_expo_cnt` 与买量表
   同名不同义（买量 13.98 亿成本侧 / 变现 5.74 亿收入侧）。全仓只剩买量侧两处 `ad_expo_cnt`
   （`mid_buy_convert_1d` 与 `mid_game_1d`，同一含义不同粒度，允许）。改名链路是
   `sql/schema.sql` → `gen_hive_ddl.py` 派生 → `gen_data.py` 列名 → `load.py` 重建 → `loader.py` 校验，
   **只改语义层不改 DDL 会被 loader 直接拦下**（这是设计，不是麻烦）。
6. **有第二时间轴的表，指标必须表态**（2026-12-14）：`mid_ltv_1d` 同时按 `dt` 与 `attrib_window`
   （1d/24h/3d/7d/30d/90d/180d）切分。不钉窗口时 `sum(ltv_amt)` 把七行全加——s06 实测 **6.9 倍**、
   SQL 完全合法、不报错。三道守卫：`metrics.yaml` 的 `default_filters`（`ltv_iaa`/`ltv_iap` = 7d，
   `attrib_rate` 显式 `none` 待业务确认）→ `loader.py` 断言「表里有 `*_window` 列的指标必须表态」
   → `validate.py` **R8**「SQL 里必须出现该列」。新增指标若来源表带 `*_window`，不表态 loader 直接 fail。

**分层评测口径（2026-12-14 新增，报分必须带层号）**：
- **L1 检索** Recall@5 **0.991** / 全覆盖@5 **0.982** / MRR **0.938**（找没找到单元）
- **L2 组合可达** = **0.406**（32 条参与；找对了「指标 × 维度」算不算得出）
- **L3 端到端** = **0.900**（10 条冒烟 × 3 次取多数；执行 0.875、准确 0.875、稳定率 1.000）

L2 不是算法指标：BM25 与混合检索跑出来都是 0.406，因为 30 个指标里 **18 个的来源表不含 `game_id`**，
题库 19 条「…排名前十的游戏」物理上不可达。**别拿 111 条 L1 题库当 L3 题集跑**——会出现 19 条假失败。
`metrics.yaml` 的 `grains` 是这件事的唯一凭据，`loader.py` 断言它与表列逐个一致，写多写少都 fail。

**阶段 2 的题库要说清来源，别当成真实问法**：111 条全部由 `eval/make_queries.py` 从
`build/schema.json` 的 30 个指标反推（template 99 = 中文名 30 + 别名 30 + 指标维度 30 + 日均 9；
hard 12 = 手写「只给意图」），落 `eval/queries.yaml`。**synthetic，不是业务方原话**，
阶段 6 必须替换。线上门禁按全覆盖率定，不按单一 Recall@5。

**下一步：阶段 4 校验与自修复** —— 把 `invalid` 的结果回填错误信息，重试 ≤2 轮。
门禁：执行通过率 ≥95%（当前 0.875）、结果准确率 ≥70%（当前 0.875）、稳定率 ≥90%（当前 1.000）、升级率 <20%（**升级需用户确认**）。
s08 是现成样本（3/3 稳定写 `sum(show_uv)/7`，被 R7 拦下，违规文案明确）：
把 `[R7_ADDITIVE] show_uv 禁止跨天 sum；要么按 dt 分组先算单日，要么用 avg` 回填给它，
一轮就该改成子查询版。**「知道错在哪但没人告诉它」的样本能修，「不知道为什么错」的修不了。**
门禁看两个数：执行通过率（是否修好）与稳定率（是否靠运气）。
另：**`temperature=0.0` 不等于可复现**。单次跑分只能当抽样，报分要写「几次里的几次」，门禁按 3 次多数。

**阶段 3 的两套评测物别混**：`eval/gold_sql.yaml`（10 条，测整条链路，调模型）
vs `eval/bad_sql.yaml`（16 条，只测 `validate.py` 规则本身，不调模型、不连库）。
**改任何校验规则必须先跑 `eval/test_validator.py`**，否则校验器自己错了没人兜
（s08 就抓到一次误判：R7 曾把「按 dt 分组的日内汇总」也拦了）。

## 3. 已锁定纪律（不回退）

1. **库（项目名）`adadm`，表名不带项目前缀**：`mid_*_1d` / `adm_*_ds` / `dim_*_df`；SQL 一律全限定 `adadm.<表名>`。由 `check_naming.py` 守卫。
2. `dt` 是 8 位 `yyyyMMdd` 字符串，多天同表、靠 `dt` 分区；不物理分表。
3. 时间边界由**代码**算成 `yyyyMMdd` 再拼 SQL，不交给模型口算。
4. 对外 SQL 以 **Hive/Spark SQL 为第一方言**，本地 sqlglot 转 DuckDB；禁 `QUALIFY` / `LATERAL VIEW` / `::` / `nvl`。
5. DDL 单一来源：`sql/schema.sql` → `gen_hive_ddl.py` → `schema_hive.sql`。**派生文件禁止手改**。
6. 暴露三档 `query / restricted / pii`，规则是"**能算数、不点名**"。
7. 四角色模型不混用；**裁判必须与生成侧异族**（配置在 `config/models.yaml`）。
8. 指标三属性保留：`additive: false` / `cross_table: true` / `formal: false`。
9. **指标必须声明 `grains`，中名与别名必须一义一名**（2026-12-14 加）：`grains` 写明该指标能按哪些
   业务维度分组，`loader.py` 断言它与来源表的 `*_id` 列**逐个对上**，写多（写不出）写少（本可答却拒）都 fail。
   别名一次都不能挂在两个指标上——`展示量` 曾同时是 `ad_expo_cnt` 的别名和 `ad_show_cnt` 的中文名，
   靠「维度可达性」侥幸筛对，不带维度就必然歧义。守卫在 `loader.py`，反例在 `test_loader.py`（11/11）。
10. 计划类文档不写工时与全职兼职双排期。
11. **不自动提交**（2026-12-13 用户改过一次，以这条为准）：改文件照常写本地，但**不要每次改完就 commit**。
    攒到用户开口「提交」或里程碑评审时，先给 diff 摘要 + 建议的 commit message，**经用户确认**再 `git commit`，
    提交后直接 `git push origin main`（远端 `git@github.com:13111133950/adquest.git`，不留只在本地）。
    理由：提交是「重要版本」的标记，随手提交会把真实节点埋掉，也让用户失去对仓库节奏的控制。
12. **调升级档（Qwen4-Max）必须先得到用户确认**，不得静默升级、不得在脚本里自动兜底。
    配置写在 `config/models.yaml` 的 `policies.escalation_requires_user_approval` 与
    `roles.sql_generation.escalate.requires_approval`，由 `check_models.py` 断言（漏了就 FAIL）。
    未获确认时的行为是**拒答并说明「该问题需要更强模型，待确认」**，不是换个模型硬答。
13. **文档排版规矩**（2026-12-13 定）：
    - 一个二级标题下**最多 5 个三级标题**。超出的内容不要继续加标题，降级成「**加粗 + 数字编号**」段落
      （飞书 XML 里飞书不支持自定义字号，加粗就是"大号"的可用替代）。
    - 阶段内容多时用三级标题切分（阶段本身占三级，所以子块是 `h4`；h4 同样受"≤5"约束）。
    - 需要特别关注的点用**黄色底色**标注：`<span background-color="yellow">…</span>`，
      服务端归一成 `rgb(255,233,40)`，回读按这个值校验（不是字符串 "yellow"）。
    - 二级标题数量本身可以增加（如把一个 10 阶段的 h2 拆成三个 h2），但**不要靠无限加深层级**解决长度问题。
14. **评测物必须登记**：任何题库/回归用例，先登记到 `eval/README.md`（阶段 / 落盘位置 / 条数 / 来源 / 是否入库），
    再写进对应阶段的文档小节（各阶段小节里都有「本阶段评测物」一行）。**来源必须标 `synthetic` 还是 `real`。**
    文档里出现的每个分数，脚本必须能算出来；算不出来的（如手算的全覆盖率）不进文档。
15. **坑台账：踩到就记，当场记**（2026-12-14 定，`docs/pitfalls.md`）：
    - 只记**会重复踩**的坑——换人、换模型、换数据还会重现的。字段拼错、列名漏改、某条数算错**不记**
      （修完就没了，记了只会淹没真坑）；只有当它能**改变判断**时才升格成方法性结论。
    - 每条三段：现象（可复现）/ 正确做法 / 证据（日期 + 命令或数字）。不写复盘抒情。
    - 已固化成守卫的，注明守卫位置（`test_loader.py`、`bad_sql.yaml`、`check_naming.py`）——守卫比文档可靠。
    - 交付或评审前逐条对照：「这版有没有再犯」。犯了的，分数先别报。

## 4. 还缺的输入（只有用户能给）

- 🔴 **真实口语问法 10–30 条**（业务方原话），卡阶段 6。
- 🟡 5 个口径细节：`roi` 是否含 IAA、`achieve_rate` 分母、`arpu` 的 DAU 口径、单日表是否保留 `mid`、维表命名。阶段 8 前定死即可。

## 5. 常用文档

| 文档 | 用途 |
|---|---|
| [执行计划](https://xcnpn1e74awe.feishu.cn/docx/CpcVd5t9ZonwiOxKnGxcBr97nPd) | 9 阶段详解、里程碑、待确认项 |
| [模型选型 四角色](https://xcnpn1e74awe.feishu.cn/docx/PGxsdT7D8o432yxInaWcxdfvn3f) | 四角色判据、价格、门禁 |
| [地基材料 v3](https://xcnpn1e74awe.feishu.cn/docx/L9fad0NiBoEbgGxpD0Sc7ZJsnHf) | 22 表设计、30 指标、五类题样例 |
| [交接文档](https://xcnpn1e74awe.feishu.cn/docx/EpLMdDSqJot950xCk8vcHRC4nie) | 完整版：背景、实测证据、6 个坑、开场提示词 |

## 6. 别踩的坑（简述，详见交接文档第七节）

- 8 位 `dt` 用 `'2026-12-12'` 过滤 → **不报错、静默 0 行**。
- `cast(date as string)` 当分区边界会**少一天**。
- DuckDB `COPY ... (header, auto_detect=true)` 是错语法，用 `(format csv, header true)`。
- `hash()` 对字符串随进程随机化，破坏可复现性。
- YAML 里 `decimal(18,2)` 必须加引号。
- few-shot 拼在 prompt 最前会打散前缀缓存，静态 schema 摘要必须放最前。
