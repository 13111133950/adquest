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
rerank 实测否决）、阶段 3（受控生成）、阶段 4（受控自修复 + 扩题：端到端 **41 条** ×3 次取多数 → 执行 **1.000** /
准确 **1.000** / 拒答 **1.000** / 稳定率 **1.000**；自修复开/关两档同分、触发 0 次；硬题切片 10/10）。
静态校验 R1–R10 反例自测 **27/27**、比对器 **16/16**、JSON 提取 **9/9**、修复器 **24/24**、语义层 **11/11**。
以上均为 2026-12-14 A1 改名重建索引 + 比对器换尺子后的实测值。
**注意：12-14 换了比对器，旧分数不可直接相减**——旧 `_nums()` 只收 int/float，金额列是 `Decimal` 被整列跳过，
8 条 SQL 题里 6 条从未参与比较（见坑台账第 2 条）。

**阶段 3 的六条硬事实，接手前必看**（详见 `docs/stage3-generation.md`）：
1. **比对器认不认 `Decimal`，直接决定分数真不真**：金额列是 `DECIMAL(38,2)`，duckdb 返回
   `decimal.Decimal`。旧 `_nums()` 只收 int/float，整列被跳过，gold 与答案两侧同时空集 → 判「相等」。
   8 条 SQL 题里 6 条因此**从未参与比较**。现口径：`_flat()` 收 Decimal / 逐值相对容差 1e-5 /
   gold 无数值判错，反例自测 `eval/test_compare.py` **16/16**。**改比对口径必须先跑它。**
   （16 条里新增 4 条是阶段 4 扩题抓到的：`_flat` 的 docstring 写着「忽略维度列」，实现只忽略了非数值列，
   int 型 `industry_id` 被当成数值比 → 正确答案判错。现按列名剔 `dt` / `*_id`。）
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
- **L3 端到端** = **1.000**（**41 条** × 3 次取多数；执行 1.000、准确 1.000、拒答 1.000、稳定率 1.000；
  自修复开/关两档同分、触发 0 次；硬题切片 10/10。阶段 3 的 0.900 差在 s08，最终靠**改 prompt 硬规则第 4 条**解决，不是靠重试）

L2 不是算法指标：BM25 与混合检索跑出来都是 0.406，因为 30 个指标里 **18 个的来源表不含 `game_id`**，
题库 19 条「…排名前十的游戏」物理上不可达。**别拿 111 条 L1 题库当 L3 题集跑**——会出现 19 条假失败。
`metrics.yaml` 的 `grains` 是这件事的唯一凭据，`loader.py` 断言它与表列逐个一致，写多写少都 fail。

**阶段 2 的题库要说清来源，别当成真实问法**：111 条全部由 `eval/make_queries.py` 从
`build/schema.json` 的 30 个指标反推（template 99 = 中文名 30 + 别名 30 + 指标维度 30 + 日均 9；
hard 12 = 手写「只给意图」），落 `eval/queries.yaml`。**synthetic，不是业务方原话**，
阶段 6 必须替换。线上门禁按全覆盖率定，不按单一 Recall@5。

**阶段 4 的六条硬事实，接手前必看**（详见 `docs/stage4-repair.md`）：
1. **修复提示词是规格，不是安慰话**：第一版提示写「要么按 dt 分组、**要么用 avg**」，模型照抄成
   `avg(show_uv)`——校验放行、执行成功、结果 45511 而 gold 1092269（正好差 24 倍，该表每天 24 行维度）。
   执行通过率涨到 1.000 的同时准确率原地不动、稳定率 1.000→0.900。**给模型开「或改用 X」就等于开逃逸口。**
2. **每条规则的「逃逸面」要和「禁止面」一起封**：为此增 **R9_AGG_GRAIN**（不可加列在未按 dt 分组的
   查询里被 avg/max/min 直接聚合 → 拦），与 R7 共用「是否 group by dt」判据；
   `bad_sql.yaml` 扩到 **11 good + 16 bad**，27/27。
3. **R7 会拦下数值正确的 `sum(x)/7`，这是故意的**：窗口缺分区时它静默偏小、且把天数硬编码成常数。
   规则可以严，**前提是给出路**（嵌套子查询写法）。真库可复核三个数：`avg(原始列)`=45511.2、
   `sum/7`=1092268.71、gold=1092269。记住：**校验器判形态、不判数值；形态不对不代表数错，形态对更不代表数对。**
4. **修入口比修出口便宜一个数量级**（最终收口）：把「日均怎么算」写进 prompt 硬规则第 4 条后，
   s08 **首版即对**、p50 回到 1298 ms、修复循环 0 次触发；而靠回填修的那版每次要多一次调用（p50 +9%、
   最慢 +74%）。所以顺序是**先入口后出口**：入口修已知错误模式，出口兜未知模式，两层都要有。
   代价：改 prompt 会让静态段缓存命中一次性归零（换掉每次修复的常驻开销，划算）。

5. **扩题（10 → 41）当场抓出 5 处缺陷，全部修在规则侧，不是「模型不行」**：
   ① R7 把 `sum(dau) where dt = 'x'`（昨天日活）误拦——不可加是**跨天**问题，同日求和正确 → 加 `_single_day()`；
   ② R9 把 `avg(dau)`（内层已按 dt+渠道 汇总的派生列）误拦 → 加 `_on_physical_table()`，可加性只约束物理列；
   ③ `sum(daily_new_uv)`（7 天新增累计）漏判——「先按天汇总再跨天 sum」是跨天 sum 的另一种写法 → 新规则 **R10**；
   ④ 槽位把**指标名里的维度词**当分组指令（「政策结算金额」→ `group by policy_id`）→ `_strip_declared_names()`；
   ⑤ 比对器把 int 型 `*_id` 当数值 → 按列名剔除（见上面第 1 条）。
   记忆点：**扩题的价值不在分数，在它逼出的误判；规则只在「被反例顶住」时才算成立。**
6. **41 条全对 ≠ 泛化**：题库 synthetic 且与 prompt 同源（规则照这些错法写的）。它证明语义层自洽 + 规则覆盖，
   不证明真实口语可用；阶段 6 必须用真实问法替换 ≥60%。

修复成本：41 条 ×3 次两档各 240,453 输入 token（**缓存命中 99.1%**）、p50 1.37–1.41 s、修复 0 次触发；
阶段 3 小样本里那一次真重试的代价是 p50 +9%、最慢 +74%（回填只追加尾部、静态段一字未动，
**当初若把回填塞进 system 段，每次修复都要全价重算**）。

**下一步：阶段 5 结果自证与拒答话术。** 门禁沿用：执行通过率 ≥95%（当前 1.000）、结果准确率 ≥70%（1.000）、
稳定率 ≥90%（1.000）、升级率 <20%（**升级需用户确认**）。**41 条已打满，同源题再加也不会再见顶**——
阶段 6 的前置件**真实问法入口**已于 2026-12-14 建好并自测 18/18（`eval/real_queries.yaml` +
`eval/real_intake.py` + 收件箱 `eval/real_questions.txt`，说明见 `docs/real-questions.md`），**但内容空着**：
首批 30 条已于同日接入并跑完 3 次取多数（`real_queries.yaml` 现 31 条）：**误拒 0、该拒未拒 2、空结果 1、坏掉 0、稳定性 0.935、p50 1.67 s**；
修复档把 4 条从未稳/坏掉拉回，证明修复循环在真实口语上有效。三条新发现（`docs/real-questions.md` §八）：
① `mid_ltv_1d.game_id` 28000 行全 NULL 而 grains 声明含 game → 「按游戏看 LTV」永远 0 行；
② 错 join 键（`group_id = game_id`，执行成功返回 0 行）与共享键扇出（真库放大 1.2 倍）两个方向都无守卫；
③ 宽表 `_7d` 双语义：`ad_cost_7d` 滚动累计（取最新一天）vs `ltv_*_7d` 归因窗口（可跨天求和），同后缀含义相反。
**21 条仍是 `pending-gold`，准确率一个数都不能报。** 真实问法只能从业务方那里拿，
拿不到时别用合成题填空——填了就又变成「自己考自己」。阶段 5 的活是「答案卡自证」：把窗口、口径、
假设、执行证据摊开，让业务方不用看 SQL 也能判断这个数能不能用；拒答侧把「退粒度 / 换指标」两条路
从阶段 3 的静态话术升级成按题生成的建议。
另：**`temperature=0.0` 不等于可复现**。单次跑分只能当抽样，报分要写「几次里的几次」，门禁按 3 次多数。

**四套评测物别混**：`eval/gold_sql.yaml`（41 条，测整条链路，调模型）
vs `eval/bad_sql.yaml`（27 条，只测 `validate.py` 规则本身，不调模型、不连库）。
第三套更别混：`eval/test_repair.py`（24 条，stub 替身测修复循环的**边界**，不调模型、不连库）。
第四套是**另一种题源**而不是另一种尺子：`eval/real_queries.yaml`（业务方原话，多数没有 gold）
——它只报链路与稳定性，**不报准确率**；`real_intake.py --draft` 出来的 SQL 是草稿，
拿它当 gold 再算准确率等于自证。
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
16. **校验规则改动 = 规格改动**（2026-12-14 阶段 4 定）：加或改一条 R 规则时，
    (a) 规则的**禁止面**和**逃逸面**必须同时写清，且不得给「或改用 X」这类开放选项——
    R7 旧提示写「要么按 dt 分组、要么用 avg」，模型照抄 `avg(show_uv)`，校验放行、数错 24 倍；
    (b) `bad_sql.yaml` 补一条反例钉住新边界，**同时补一条 good 防收得过紧**；
    (c) 跑 `eval/test_validator.py` 与 `eval/test_repair.py` 两套再报分。

## 4. 还缺的输入（只有用户能给）

- 🔴 **真实口语问法 10–30 条**（业务方原话），卡阶段 6。**收题入口已建好**（2026-12-14）：
  贴进 `eval/real_questions.txt`（一行一条，原话，不许改通顺）→ `uv run python eval/real_intake.py --from-text eval/real_questions.txt`。
  现在缺的只有原话本身：`eval/real_queries.yaml` 只有 1 条 confirmed，新增覆盖 0。
  别用合成题填这个空（等于把「自己考自己」再演一遍），理由见 `docs/real-questions.md` 第四节。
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
