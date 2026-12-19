# HANDOFF · 换会话从这里开始

> **本文件是唯一真相源。** 飞书那份交接文档已删除，2026-12-15 明确不再维护——
> 不要再同步出一份会漂移的副本。冲突时以代码与 `git log` 为准。
> 阶段沿革（每轮改了什么、数字怎么变的）在 [`docs/stage-log.md`](docs/stage-log.md)；
> 仓库 [`README.md`](README.md) 是**对外**的那一面（问题 / 流程图 / 数字 / 怎么验的）。

## 1. 恢复现场（8 条命令全绿即可开工）

```bash
cd D:/study/AI/adquest
uv sync
uv run python scripts/gen_data.py
uv run python scripts/load.py
uv run python scripts/gen_hive_ddl.py
uv run python scripts/check_dialect.py   # 应 7/7
uv run python semantic/loader.py         # 应全绿（23 表 / 195 字段 / 32 指标；可查 21 表、白名单 173、受限 17、PII 5；32/32 grains、21 条唯一键、41 join 边→允许 37 拦 4、12 个滚动列、0 条 known_gaps）
uv run python scripts/test_loader.py     # 应 16/16
uv run python eval/test_refuse.py       # 应 21/21（单元 14 + 退化 2 + 管道 2 + 对账正反 3）
uv run python eval/test_clarify.py      # 应 181/181（判定表 28 + 质量护栏 15 + 题库护栏 92 + 单选项 4 + 选项可点 39 + 管道 3）
uv sync --extra service --group dev      # 阶段 7 的两个 web 依赖，只在跑服务/服务自测时需要
uv run python eval/test_service.py       # 应 58/58（HTTP 形状 / SSE 顺序含 route 首事件 / 按钮可按 / 回放开关 / 观测隔离 / 缺件 503 / 语义层明细）
uv run python eval/gate.py --offline     # 30 套离线自测（约 85 s）应 PASS（含知识库阶段 4–8 与两条路径融合）
uv run python eval/kb_gate.py --offline  # 知识库专用离线卡（10 套断言）；完整模型评测去掉 --offline → build/kb_gate_card.md
uv run python eval/gate.py               # 全套门禁：再加 L1 检索 + 41×3 合成 + 62×3 真实，出 build/gate_card.md
uv run python eval/test_validator.py    # 应 72/72（33 good + 39 bad）+ gold 33/33 + R19 5/5
uv run python scripts/check_models.py    # 应 PASS
uv run python scripts/check_naming.py    # 应 ✅（库 adadm + mid_/adm_/dim_ 前缀）
```

## 2. 当前进度

已完成：阶段 0（范围与备料）、0.5（分区与方言）、1（语义层 22 表 / 184 字段 / 31 指标）、
阶段 2（Schema 检索：**202** 单元（171 字段 + 31 指标；2026-12-15 复跑，召回数字未变）；补词表后 BM25 退到 0.955/0.937，混合到 **0.991/0.938、全覆盖 0.982**；
rerank 实测否决）、阶段 3（受控生成）、阶段 4（受控自修复 + 扩题：端到端 **41 条** ×3 次取多数 → 执行 **1.000** /
准确 **1.000** / 拒答 **1.000** / 稳定率 **0.976**（唯一翻转 s08）；自修复 1 条（s33 首轮跨天 sum 被 R7 拦，回填后转正确拒答）；硬题切片 10/10）。
静态校验 R1–**R19** 反例自测 **72/72**（33 good + 39 bad）+ gold 正解回归 **33/33** + R19 **5/5**、比对器 **16/16**、
JSON 提取 **9/9**、修复器 **25/25**、语义层 **16/16**、拒答话术 **21/21**、反问出口 **181/181**、入口判定 **28/28**、服务化 **57/57**、
数据未到/上限提示 **26/26**。

**阶段 5 已收口（2026-12-14）**：拒答话术（`refuse.py`）+ **反问出口**（`clarify.py`）两块都落地，
系统从「答 / 拒」两个出口变成**三个**（答 / 反问 / 拒答）。
**阶段 6 前置件（真实问法入口）已闭环 + 扩题一轮 + 口径转正**：`eval/gold_confirm_2.md` 的 5 个问题业务方回
`b a a b a`（今天数据没到就拒 / 曝光量指买量曝光 / 激活率分母是点击 / UV 数照给但标上限 / 这周按自然周），
r32–r48 共 17 条转 `confirmed`，**手写 gold 归零**；r32 另改判 `expect: refuse`，题库变成 **61 条（38 该答 / 12 该拒 / 11 该反问）**（含第一批业务原话 r53–r61）。
×3 取多数：**准确率 1.000（37/37，全部业务确认）**、该拒 **12/12**、该反问 **11/11**、误反问 **0**、该反问却硬答 **0**、误拒 0、broken 0、
空结果 0、维度漂移 0、一致性 **1.000**、p50 **1.62 s**、近似提示 4 条（UV 按维度加总）。
这一轮加了两条**确定性**边界，都不是「让模型记得说」：`timewin.stale_today`（问「今天」而快照日落后 → 拒答，
不把今天偷换成两天前）、`caveat.approx_notes`（对 `additive: false` 的列聚合且粒度没被 `where` 钉死 → 答案里标「上限」）。
自测 `eval/test_caveat.py` **26/26**，坑台账 42/43 记了这两条（含第一次判据写错的两处）。同轮修的「答非所问」共五处：
「哪个/谁/最」必须先单行（R14）、「上周」按自然周、「前天到昨天」进时间解析、`new_uv` 进语义层（指标 30 → 31）、
以及 R15（累计答成日均）/ R16（默认窗口被缩成单日）+ R3 补「未定义别名」。
**重跑基线还抓出 4 条 gold 错**（s12 / s27 把「昨天」写成快照日、r14 / r19 把「最近 7 天」写成单日）——**是尺子错不是模型错**，已修并写进坑台账 33。
**2026-12-15：第 11 条真原话（r62）+ README 定稿 + 门禁自动跑。**
业务方补了一条「和bi跟我说的不一致」。系统原来判 `refuse` 并回「请提供 principle_id / industry_id」——
**把系统视角的要求推给业务方**（业务方只会说「g1 那个包」）。一度改判 `clarify`（对的是哪个数？），
**业务方当天拍板：出口就该是拒答**——BI 侧的口径与数不在本层，问清对哪个也核不了，是「给不了」不是「没说清」。
终态：`_hit_dispute` 已撤回，判据只留 `clarify.is_external_dispute` 一份，出口走 `refuse.external_dispute_advice`
的固定话术（明说本层只有投放侧数据）+ 三条本层可算的替代问法（消耗 / ROI / LTV），默认附归因窗口与分母口径。
两个反例写在 `test_refuse`：点名指标的「这周消耗和上周不一致」能重算、走正常答；「哪些包的数据不一致」是要清单。
入库 r62（`confirmed`，`expect: refuse`），题库 **62 条（38 答 / 13 拒 / 11 反问）**。
自测 `test_clarify` 179 → **181**（判定表 28 + r49 默认口径兑现 2 条）、`test_refuse` 18 → **21**（对账 3 条正反守卫）。
**门禁实跑（2026-12-15 11:17，557 s，PASS）**：14 套离线全绿；L1 检索 Recall@5 **0.991** / MRR **0.938**；
41 条合成 ×3 执行 / 准确 / 拒答 / 端到端 / 稳定全 **1.000**（p50 1807 ms，synthetic）；
62 条真实 ×3 业务确认准确 **1.000（37/37）**、该拒 **13/13**、该反问 **11/11**、误判全 0、稳定 **1.000**、p50 1621 ms。
**升级率 <20% 与生产库口径未自动核验**，结果卡写「未自动核验」而不是 PASS。

**2026-12-15 追加：r49–r52 拍板 + r49 默认口径兑现。** 业务方确认 r49「昨天量掉了吗」出口＝反问「量指哪个」、
**默认跟前天比**；r50/r51/r52 出口按 AI 预判（反问 / 拒 / 拒）。四条 status 改 `confirmed`（无 gold，不进准确率分母）。
r49 原来只反问「按曝光量给」，点「就按默认」只出昨天绝对值——答不了「掉没掉」。
`clarify._hit_metric` 认趋势词 + 单日窗口，default 写明跟前天比，accept 补「跟前一天比」触发 `compare_window` 给两段日期。
**accept 不写「跟前天比」**：`resolve_window` 里「前天」优先于「昨天」，会把本期偷换成前天、SQL 的 between 颠倒被 R6 拦。
修到这一步又撞出**校验器通用 bug**：R6 起止颠倒取全文前两个 8 位日期，对比 SQL 的 `case when dt='本期'…dt='上期'`
天然逆序，把合法的 `dt between '上期' and '本期'` 误判——改为只看 between 捕获组，`test_validator` 加 4 条正反例。
实测点默认：本期 20261211 曝光 6287251 / 上期 20261210 曝光 7267812。坑台账 56。
README 定稿：三段巨型状态段落改成「流程图 + 数字分档表 + 评测方法」；约 4 千字阶段明细搬到 `docs/stage-log.md`（一字未改）；
补 `config/.env.example`（README 引用了它，之前不存在）；同轮页面五项改版（改名 / 语义层可查 / 跨表示例 / 执行明细折叠 / SQL 格式化）。
**`eval/gate.py` 一键门禁**：`--offline` 约 91 s 跑全套离线自测（**当前 21 套**：原 14 套 + 口径单一来源 / 分流判定 / 口径链路 + 语料标签 / 切块结构 / 答案出口 + 交付登记语义库）；
默认全套再跑 L1 检索 + 41×3 合成 + 62×3 真实，
出 `build/gate_card.md`。升级率与生产库口径**明确标「未自动核验」**，不写假 PASS。

**当前缺口**：2026-12-14 收到**第一批 10 条业务方原话**（`eval/real_questions.txt`），×3 跑完、逐条判完，
写成 `eval/real_confirm.md`。结果：明确对 **5**、该反问却被拒 **4**（「跟上周比呢 / 这个数不对吧 /
怎么跟昨天差这么多 / 老链路」）、该答却被拒 **1**（「打不正」），**答错数 0、空结果 0、硬答 0、一致性 1.000**。
这批暴露的不是分数是**形态**：10 条里 5 条是承接上文的追问，而系统是单轮——判错的 5 条**没有一条数错，全是出口降级**。
业务方 2026-12-14 回「四个都按推荐」：P1 承接型追问走**反问 + 默认口径**、P2「打不正」走**反问**、
P3「量」的选项**去掉 LTV**、P4「老链路」**反问哪条链路且不再猜**。已落成三类确定性判据
（`clarify` 的 `followup` / `jargon` / `referent` 槽位），**排在模型调用之前**，命中即反问、零模型调用；
自测 `test_clarify` 108 → **136**（判定表 25 + 质量护栏 13 + 题库护栏 91，题库 91 条零误反问）。
10 条落库为 **r53–r61**（「这周花了多少」与 `r33` 逐字重复，`dup_of`，不计新增），题库 **61 条**。
扣掉重复，真新增 **9** 条，**当时**离门禁「原话 ≥10」还差 1 条——2026-12-15 第 11 条 r62 已补上，门禁条数够了。
r49–r52 的 `expect` 是 4 条口语变体的 AI 预判（2 反问 2 拒答）——**2026-12-15 业务方已拍板确认，status 改 confirmed**；它们没有 gold，不影响准确率分母。
扩题同轮修掉三个缺陷：R17（要分组却只给第一名）、`_TIME_ADV_RE`（「最近一周」被当最值词，导致正确写法反被 R14 拦）、比对器精度放宽（1.3809 vs 1.38 不再判错）。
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
- **L3 端到端** = **1.000**（**41 条** × 3 次取多数；执行 1.000、准确 1.000、拒答 1.000、稳定率 **0.976**——
  唯一翻转 s08「7 天展示用户数」；自修复 1 条被拦过（s33 首版把 7 天 `new_uv` 跨天相加，R7 拦下，回填 1 轮后转正确拒答）；
  硬题切片 10/10。阶段 3 的 0.900 也差在 s08，最终靠**改 prompt 硬规则第 4 条**解决，不是靠重试）

L2 不是算法指标：BM25 与混合检索跑出来都是 0.406，因为 30 个指标里 **18 个的来源表不含 `game_id`**，
题库 19 条「…排名前十的游戏」物理上不可达。**别拿 111 条 L1 题库当 L3 题集跑**——会出现 19 条假失败。
`metrics.yaml` 的 `grains` 是这件事的唯一凭据，`loader.py` 断言它与表列逐个一致，写多写少都 fail。

**阶段 2 的题库要说清来源，别当成真实问法**：111 条全部由 `eval/make_queries.py` 从
`build/schema.json` 的 31 个指标反推（template 99 = 中文名 30 + 别名 30 + 指标维度 30 + 日均 9；
hard 12 = 手写「只给意图」），落 `eval/queries.yaml`。**synthetic，不是业务方原话**，
阶段 6 必须替换。线上门禁按全覆盖率定，不按单一 Recall@5。

**阶段 4 的六条硬事实，接手前必看**（详见 `docs/stage4-repair.md`）：
1. **修复提示词是规格，不是安慰话**：第一版提示写「要么按 dt 分组、**要么用 avg**」，模型照抄成
   `avg(show_uv)`——校验放行、执行成功、结果 45511 而 gold 1092269（正好差 24 倍，该表每天 24 行维度）。
   执行通过率涨到 1.000 的同时准确率原地不动、稳定率 1.000→0.900。**给模型开「或改用 X」就等于开逃逸口。**
2. **每条规则的「逃逸面」要和「禁止面」一起封**：为此增 **R9_AGG_GRAIN**（不可加列在未按 dt 分组的
   查询里被 avg/max/min 直接聚合 → 拦），与 R7 共用「是否 group by dt」判据；
   `bad_sql.yaml` 扩到 **22 good + 28 bad**，50/50；另断言 gold 题库 33 条正解全部通过校验器。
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

**阶段 4.5（2026-12-14）：语义层从「字段清单」升级成「可用性声明」——三条硬事实**（详见 `docs/pitfalls.md` 20b/21/22/24/25）：
1. **唯一键必须拿真库验，不能信 `grain`**。`adm_policy_settle_ds` 按 grain 是 policy×industry×cycle×dt，
   真库 **40 行只有 4 个键**（每个委托人追加一行，表里却没有 `principle_id` 列）；同一天又查出
   `mid_attrib_1d.ad_id` **36000 行全 NULL**（真键只能落在 `group_id`）。
   守卫：`loader.py` 4d 跑 `count(distinct)` 对账、4e 扫全 NULL 列并要求登记 `known_gaps`（带 `since`/`why`/`fix`）；
   反向自测 `scripts/test_loader.py` **16/16**（新增 5 类破坏）。判据一句话：
   **基数是 join 安全的前提，前提若是猜的，守卫只是给猜测背书。**
2. **join 只许 N:1，判据是「右侧 ON 列覆盖一个唯一键」**，不是「列名相同」。R11 拦未声明的键
   （r29 `c.group_id = p.game_id` → 执行成功、静默 0 行），R12 拦扇出（r30 → 真库放大 1.2 倍）。
   **扇出会藏进子查询**，两版都出现过：纯投影子查询、以及「套一层 `group by game_id, principle_id`
   但分组键没收敛」的假分组。判据是**派生表自己的唯一键**，不是「有没有 group by」；
   判不了的多表子查询**不猜**（有意留白，见坑 25）。
3. **同一个后缀可以有两种时间语义**。`ad_cost_7d` 是滚动累计（只能取最新一天），`ltv_iaa_7d` 是归因窗口
   （当日 cohort，可跨天求和）。旧 prompt 第 6 条把 `_7d` 一律说成滚动——**等于把正确写法教成错的**。
   现在语义标在列上（`time_semantics: rolling | cohort`），prompt 逐列打 `·滚动` / `·归因窗口`，
   R13 拦「滚动列在非单日、非按天分组的查询里被聚合」。判据：**语义不能写在命名规范里，只能写在列上。**
4. 修守卫时同一个小时在两个方向各错一次：R3 把派生表列当基表字段（r13 由 pass 变 broken），
   R12 被派生表绕过（r30 仍 unsafe）。两条都修在「派生表 ≠ 基表」这一个判据上，教训见坑 25。

**（历史记录·阶段 4 当时写的下一步）阶段 5 结果自证与拒答话术。** 门禁沿用：执行通过率 ≥95%（当前 1.000）、结果准确率 ≥70%（1.000）、
稳定率 ≥90%（1.000）、升级率 <20%（**升级需用户确认**）。**41 条已打满，同源题再加也不会再见顶**——
阶段 6 的前置件**真实问法入口**已于 2026-12-14 建好并自测 18/18（`eval/real_queries.yaml` +
`eval/real_intake.py` + 收件箱 `eval/real_questions.txt`，说明见 `docs/real-questions.md`），**但内容空着**：
首批 30 条已于同日接入（`real_queries.yaml` 现 31 条）。**第一轮：误拒 0、该拒未拒 2、空结果 1、坏掉 0、稳定性 0.935**；
修复档把 4 条从未稳/坏掉拉回。三条新发现（`docs/real-questions.md` §八）：
① `mid_ltv_1d.game_id` 28000 行全 NULL 而 grains 声明含 game → 「按游戏看 LTV」永远 0 行；
② 错 join 键（`group_id = game_id`，执行成功返回 0 行）与共享键扇出（真库放大 1.2 倍）两个方向都无守卫；
③ 宽表 `_7d` 双语义：`ad_cost_7d` 滚动累计（取最新一天）vs `ltv_*_7d` 归因窗口（可跨天求和），同后缀含义相反。
**第二轮（同日，4.5 落地后重跑）：该拒 7/7、该答 21/21、误拒 0、坏掉 0、空结果 0、稳定性 0.871、p50 1.70 s**；
r13/r18/r29/r30 四条对照全部转正（r13/r18 是**误拦**被修，r29/r30 是**扇出/错键**被拦到拒答）。
稳定性 0.871 的 4 条里 3 条只是数值/分组在变，只有 r30 决策在变（`refuse`/`invalid`/`error`）——**规则判定没有来回翻**。
**（历史记录·当时状态）21 条仍是 `pending-gold`，准确率一个数都不能报。**（后于阶段 6 前置件转 `confirmed`，
手写 gold 归零，见上「阶段 6 前置件」块。）真实问法只能从业务方那里拿，
拿不到时别用合成题填空——填了就又变成「自己考自己」。阶段 5 的活是「答案卡自证」：把窗口、口径、
假设、执行证据摊开，让业务方不用看 SQL 也能判断这个数能不能用；拒答侧把「退粒度 / 换指标」两条路
从阶段 3 的静态话术升级成按题生成的建议。
另：**`temperature=0.0` 不等于可复现**。单次跑分只能当抽样，报分要写「几次里的几次」，门禁按 3 次多数。

**4.6（2026-12-14，同日）：造数缺口修完 + 单值守卫上线**——三条硬事实：

1. **「列在」不等于「能用」，判据只能是 `count(col)`**。`mid_ltv_1d.game_id` 28000 行全 NULL、
   `mid_attrib_1d.ad_id` 36000 行全 NULL，而 `grains` 与 DDL 都说它们在——「按游戏看 LTV」「按创意看归因」
   恒 0 行、跑得通、不报错。修法是**拆行并保和**（委托人的 LTV 按它的游戏数均分、每组的归因量按 3 个创意均分）：
   总量不变、粒度变细，只多一层可分组性。同一天 `adm_policy_settle_ds`（40 行只 4 键）按声明的 grain 聚合，
   委托人分层留在 `mid_settle_detail_1d`。`known_gaps` 从 2 条清到 0，`loader` 20/20 唯一键验真库。
   `gen_data.py` 末尾加了可用性自检（空值计数 + 声明键唯一性），**造数缺陷以后自己会喊**。
2. **单值守卫（R14）的判据是「问法要不要多条」，不是「SQL 有没有 group by」**。三个来源任一命中即算要分组
   （槽位 / 维度列名 / 分组意图词：每各按分别哪些排名前N最高占比趋势）；都不命中却出现顶层 group by 即拦。
   三条边界：只判顶层（子查询里分组是先汇总再算的口径手法）、`dt` 豁免、没有问法时不判。
   **入口修好之后 R14 在真实问法上 0 触发**——它在 s27 上没被触发过，因为 prompt 第 10 条先挡住了；
   注入实验（把第 10 条拿掉）也没复现，说明模型本来就不爱分组。**R14 目前只有反例集证据（2 反例 + 3 正例）**，
   这不是缺陷而是纵深防御的正常状态，但**别把它当成绩报**。
3. **指标本身也会假警报，假警报多了真警报就没人看**。`dim_drift` 从 6 条降到 1 条，降的 5 条全是尺子错：
   ① 名称列 vs 主键列（问「按行业」→ 槽位 `industry_id`，模型 `group by industry_name` 是对的）；
   ② 拒答题残留 sql 被当成分组（r29）；③ 槽位 token 不认口语「单元」（`投放单元` 的前缀没剥，r07）。
   修法都落在**判据**上：名称列折回主键再比、只对 `decision=sql` 判漂移、`_CN_PREFIX` 剥两字动作前缀。
   `mentioned_dims()` 也从评测侧搬进 `select.py`——生成与评测**共用一份判据**，否则改一边就漂。

**5 拒答话术（2026-12-14，首块，`generation/refuse.py`）**：修到无路可走时把 `invalid` 翻成
「答不了 + 可以这样问」，两条红线：

1. **只有「数仓给不了」才许说答不了**——结构不可达（R11 连接键 / R12 扇出）+ 口径不可得
   （R7 去重列跨天相加 / R10 按天汇总再相加 / R13 滚动列跨天聚合）。其余（R1–R6 / R8 / R9 / R14）
   是**模型写错了**，改得动，说成「数据没有」是撒谎，还会让缺陷永远留在池子里。
   `CONVERTIBLE` 是白名单：新规则默认不转。
2. **替代口径从语义层推，不写死文案**（维表其他主键 + `grain_cn`）。加一张维表就多一条可选口径。

同时修了话术的上游——**守卫的报错本身**：r30 曾报「`dim_game_df → dim_principle_df` 是一对多：（）」，
边指错、理由为空。根因是方向校验要拿**表别名**取左端，代码却从 `pairs`（存的是列名）里取，
`left_tables` 恒空 → 方向校验整段失效，先命中的是某条 `N:1` 边的反向分支，基数一翻就成了假的 `1:N`。
现在 `Violation` 带 `hint` / `pair`，话术只读字段、不抠字符串；`bad_sql.yaml` 用 `expect_pair`
断言「报的是哪条边」。另一个方向：多键表少写一个键曾被判 `R11 键不认识`（让人去改键，而键是对的），
现在单列「键写了一半」走 R12 并列出缺哪几个。

实测：真实问法该拒 **7/7**、broken **0**（首次全清）；但 `refuse_from_guard` **0 次**——
r29/r30 是模型在修复轮里自己转的拒答。所以只能报「守卫在 + 反例证明转得对」，不能报战果
（同 R14 的处境）。自测 `eval/test_refuse.py` **18/18**：桩掉 `llm.chat` 死咬扇出 → 出口必须 `refuse`；
死咬 R14 分组 → 出口必须仍是 `invalid`——**两个方向都断言，才叫边界**。

**五套评测物别混**：`eval/gold_sql.yaml`（41 条，测整条链路，调模型）
vs `eval/bad_sql.yaml`（50 条 + gold 33/33 回归，只测 `validate.py` 规则本身，不调模型、不连库）。
第三套更别混：`eval/test_repair.py`（25 条，stub 替身测修复循环的**边界**，不调模型、不连库）。
第四套是**另一种题源**而不是另一种尺子：`eval/real_queries.yaml`（业务方原话，多数没有 gold）
——它只报链路与稳定性，**不报准确率**；`real_intake.py --draft` 出来的 SQL 是草稿，
拿它当 gold 再算准确率等于自证。
第五套是**话术**：`eval/test_refuse.py`（18 条，桩掉模型测「什么时候该说答不了」，
含管道级两个方向）。改 `refuse.py` 或 `CONVERTIBLE` 必须跑它——它守的是「不许把写错说成没有」。
**改任何校验规则必须先跑 `eval/test_validator.py`**，否则校验器自己错了没人兜
（s08 就抓到一次误判：R7 曾把「按 dt 分组的日内汇总」也拦了）。

**阶段沿革（devagent 阶段 0–8.11）已移出本文，见 [`docs/stage-log.md`](docs/stage-log.md)。**
不在此重复的原因：那段是 61 KB 逐条「本轮改了什么」，与 stage-log 同一份内容各写一遍，两边必然漂。
**接手要读的不是过程，是下面这部分**：阶段 2 / 3 / 4 / 4.5 的硬事实、分层评测口径、五套评测物别混、当前缺口。
要找某一轮的原始记录（哪条规则哪次改的、分数怎么变的）→ `docs/stage-log.md`，
按开头的 `**0` / `**0.5` / `**1` … `**8.13` 编号块查，一块一段，不按日期。
最近两块（8.12 / 8.13）仍留在下面，因为它们是「现在这套页面长什么样」的直接依据。

**2026-12-17 续十九：阶段 8.12 推荐卡露出新表按钮（命中任务优先模板）+ 授权受限列白名单修复 + 预演静态校验 + 执行后恢复滚动（webapp 1.4.4）。**
> ⚠️ 本块的「新表按钮放主操作区」与「`keepViewport` 恢复滚动」已被续二十（8.13）**推翻**：
> 按钮改回收进 `<details>` 折叠、滚动改成 `scrollToExecHead()`。本块其余内容（白名单修复 / 预演静态校验）仍有效。
- **推荐卡新表入口**：主操作区并列 `#btn-copy-sql-main`「📋 复制查询 SQL 直接取数」与 `#btn-draft-new`「✨ 按新需求起草新 DDL（LLM）」（不再藏在折叠）；折叠留「复用任务模板」`#btn-use-rec`。`workflow.step_analyst(new=True)`：命中已有需求（`recommendation.hit`）且是单表任务时**优先按命中任务模板创建**（不调 LLM，`draft_source={kind:registry, from_new_request:True}`，`new_demand.mode=hit_task_first`，summmary 记「优先按任务 X 模板创建」），模板不可用才退回 LLM 并记 `hit_task_skipped`；审批① 来源徽标加「按新需求起草 · 命中已有任务优先按模板创建」。
- **修复 N261217_dda9 生成加工口径必报 R3_COLUMN**：`build/whitelist.json` 只收 exposure=query 列，规格 `restricted_columns` 授权的受限列（`pay_amt` / `principle_name`）R4 放行但 R3 白名单缺它们（带别名 `s0.pay_amt` 或 join 派生表 `principle_name` 即误报）→ `developer._extended_schema_and_whitelist(plan, authorized)` 把授权且存在于 schema 的受限列补进校验白名单（仅校验用）；`new_demand.validate_new_spec` 预演加入 `developer.validate_output` 静态校验（R3/R4/R5/命名），LLM 草案不合规在起草阶段就带错误重试。
- **执行后不跳页面最底**：`keepViewport(saved)`，`doAction` 前记 `window.scrollY`，重渲染后恢复（页面变短时停在确认面板顶部）。
- **验证**：`test_devagent_console.py` **97/97**、`test_devagent_new_demand.py` **57/57**、stage1–8 + bc 94 + gate_auto 15 全绿；原失败冻结 spec 用修复后 `developer.run_spec` 实跑通过；Node `--check` OK；服务 1.4.4 在 8760（`/health` 1.4.4），HTTP 实测命中 A1 后 `POST analyst {new:true}` → 200 spec_draft task A1 `from_new_request=True` 不调 LLM。必保页面串新增 `id="btn-draft-new">✨ 按新需求起草新 DDL（LLM）</button>` / `keepViewport` / `命中已有任务优先按模板创建`。

**2026-12-17 续二十：阶段 8.13 推荐卡新表按钮收进折叠 + 执行确认后滚回执行链路顶部（webapp 1.4.5）。**
- **推荐卡**：主操作区只留 `#btn-copy-sql-main`「📋 复制查询 SQL 直接取数」；`#btn-draft-new`「✨ 按新需求起草新 DDL（LLM）」收进 `<details class="new-build">` 折叠（仅按钮 + 一行说明）；折叠内旧的两张 `.nb-opt` 卡片（复用任务模板 / LLM 全新起草）与 `#btn-use-rec` 监听、`.new-build-opts`/`.nb-opt` CSS 全部移除。`step_analyst(new=True)` 命中已有任务优先按模板创建的逻辑不变。
- **滚动**：新增 `scrollToExecHead()`（`#bench-exec-head` 执行链路标题，扣 `.topbar` 高度 +12px，rAF×2 + 90ms 兜底），`doAction` 成功重渲染后调用两次（`renderBench` 后与 `refreshSessions` 后）；删除 `keepViewport`。
- **验证**：`test_devagent_console.py` 97/97、`test_devagent_new_demand.py` 57/57、stage1–8 + bc 94 + gate_auto 15 全绿；Node `--check` OK；服务 1.4.5 在 8760。
- **P1 CDP 回归**：新增 `eval/test_devagent_ui_cdp.py`（12/12）：临时 webapp 服务 + 无头 Edge（CDP over websocket，`--remote-debugging-port` + 临时 profile）真实点击；覆盖命中已有需求（折叠内按钮 → spec_draft 命中任务 C1 模板、旧 `.nb-opt`/`btn-use-rec` 不存在）、全新需求（点击瞬间按钮禁用 + `⏳ LLM 起草中…` + 常驻 toast；stub 延迟 0.8s）以及审批① 冻结后视口回到 `#bench-exec-head` 顶部；无浏览器时打印 SKIP 退出 0。必保页面串：`<details class="new-build">` 在 `id="btn-draft-new"` 之前、`nb-opt`/`btn-use-rec`/`keepViewport` 不在页面、`scrollToExecHead` + `bench-exec-head` 在页面。

**2026-12-17 续二十一：阶段 8.14 — 交付表上线自动登记语义库（P0-1）+ Developer 默认 LLM 生成（P1-2）+ 「最近 N 天」按真实分区（last_n）。**
- **P0-1 根因不是「缺表」**：`publish_delivery` 交付放行直接把目标表 `CREATE`+`INSERT` 进真实底库 `adadm.<target>`，绕过「DDL 单一来源 = `sql/schema.sql`」这条纪律；两张演示表（`mid_buy_convert_group_1d` / `mid_traffic_channel_1d`）把 loader / `check_naming` / 反向测试一起弄红，被误读成语义层坏了。本轮已删这两张脏表，库回到 22 张基线、`loader` 与 `check_naming` 恢复通过。
- **自动登记**：新增 `src/adquest/devagent/semantic_register.py`，`publish_delivery` 发布成功且 `db == BASE_DB`（`ADQUEST_BASE_DB` 副本库不登记，结果 `registered.skipped=True`）时调 `register(spec, db)`：先只读体检（表存在 / 列名合法 / 前缀 ∈ mid·adm·dim / grain 键 count distinct 唯一 / 无全 NULL 列 / 非空）→ 导 `data/<table>.csv` → 追加 `sql/schema.sql`（去 PRIMARY KEY）→ 在 `semantic/tables.yaml` 的 `joins:` 前插条目（列从真库 structure 派生、中文名优先 spec `output_columns`、grain 键作 `unique_keys`、受限列标 `exposure: restricted`、带逗号类型加引号防 YAML flow 截断）→ 跑 `gen_hive_ddl.py` 重生成 `sql/schema_hive.sql` → 跑 `semantic/loader.py --db` 与 `scripts/check_naming.py`；任一步不过就三份文本 + csv 逐字节回滚（发布本身不回滚）。**指标不自动登记**（口径须业务确认）。
- **P1-2**：用户要求多 Agent 侧不走确定性规则 → `developer.py` 新增 `sqlgen_mode()`（`ADQUEST_DEV_MODE` 默认 `llm`，非法值报错）与 `llm_generate()`：冻结 spec + 建表计划 + 源表结构（exposure 标记）+ 窗口 + 授权受限列 → 生成档 `qwen4-35b-a3b`（T=0，**拒升级档 Max**）出 JSON `{ddl_sql, load_sql}`；`validate_output`（新增缺列检查）+ 每轮新建干净 `Sandbox` 执行 → 不过把错误清单回喂重写 ≤2 轮，仍不过抛 `DeveloperError`（不静默退回确定性）；`run_spec` 返回 `generation`（`generated_by/model/attempts/usage`）与 `usage`；`step_developer` 日志写「LLM(qwen4-35b-a3b·第 N 轮)」。真实模型冒烟 12–14/14（1–2 轮重写，成本约 ¥0.019；prompt 迭代两轮补了「星型 join 右表先 GROUP BY 子查询防 R11」「维表先按连接键 GROUP BY + `ANY_VALUE` 防 R12 fanout」）。`ADQUEST_DEV_MODE=deterministic` 仅测试注入（8 个 devagent 测试顶部 + `eval/devagent_gate.py --offline`）。**全量 `eval/devagent_gate.py`（20×3 + 单 Agent 对照）P1-2 后未重跑**，README/demo 里 1.0000 / 0.5333 那组数字仍是 2026-12-16 确定性口径，已就地标注。
- **last_n 口径**：`resolve_window` 的 `last_n` 改为按源表**真实分区**取末 N 个（`basis: "partitions"`；无分区清单才退回日历减天并标 `basis: "calendar"`），Tester 复用同一实现（删掉第二份真相）；`new_demand.normalize_spec` 从需求原文确定性抽取「最近 N 天」（含中文数字如「三十」）强制覆盖模型给的 `refresh_range`（模型常给 `full`）。
- **验证**：`eval/gate.py --offline` **PASS · 91 s · 21 套全绿**；console 97/97、new_demand 61/61、stage1 36/36、stage2 29/29、stage3 40/40、stage4 40/40、stage5 58/58、stage6 31/31、stage7 41/41、stage8 55/55、bc 94/94、gate_auto 15/15、`eval/test_semantic_register.py` 9/9。`scripts/load.py` 断言由 `==22` 放宽为 `>=22` + 每表必须有 CSV；`eval/test_service.py` `/health` `tables_total` 改 `≥22`。`__version__ 0.15.3 → 0.16.0`。

**2026-12-17 续二十三：阶段 8.16 模板草案改 DDL → 另建新表 + 页面收紧（webapp 1.5.1）。**
- 命中已有需求 / 选已注册任务模板起草后，审批① 可改 DDL 目标表名 / 粒度 / 表来源 / 输出指标：偏离 tasks.yaml 条目 → `_detach_new_task` 自动另起新任务号 N…（`ddl_sync` / `ddl_preview` / `redraft_spec` / `approve_spec` 全链路支持；redraft 新增「粒度改为 …」）；Tester tests.yaml 始终由冻结 spec 动态派生，新表/新粒度重新生成用例。
- 页面：审批① 加表粒度输入行 `#spec-grain-edit`；`draft_source.kind=derived` 徽标；顶部当前阶段条内联紧凑；左侧会话卡片收紧 + 摘要 3 行。
- 验证：console 105/105，new_demand 65/65，ui_cdp 14/14，node --check OK，gate --offline 全绿。`__version__ 0.16.2`、webapp `1.5.1`。**未提交**（工作区同时有另一会话 staged 改动，提交时只挑本项目文件）。

**2026-12-17 续二十四：修复自动登记 GBK 回滚 + 左侧会话卡片改版（webapp 1.5.2）。**
- 语义库没更新根因：12:41 上线 `adadm.mid_buy_convert_group_1d` 成功，但 `semantic_register._run` 子进程继承 webapp 的 GBK stdout，`semantic/loader.py` 末行打印非 GBK 字符抛 `UnicodeEncodeError` → 被误判校验失败并逐字节回滚（表发布不回滚）。修：`_run` 强制 `PYTHONIOENCODING=utf-8` + `PYTHONUTF8=1`；`loader.py` / `check_naming.py` 输出改 ASCII `[OK]` / `[FAIL]`；`test_semantic_register.py` 加 GBK 回归（10/10）。
- 已按冻结产物重发 `adadm.mid_buy_convert_group_1d`（8000 行）并完成登记（csv/schema/tables/hive/verified，语义库 23 表），session `c261217_124104_9753` 的 `final.published` 已更新。
- 页面：`.sidebar` 332 → 244px；`.sess-item` 去掉左上角会话号与底部 `task_id · 时间` 行，时间挪到左上角、阶段右上；需求摘要 2 行 clamp（截 60 字）。console 105/105、ui_cdp 14/14、gate --offline PASS。

**2026-12-17 续二十二：阶段 8.15 页面再迭代（webapp 1.5.0）— 左侧工作流→会话管理 / 品牌数据梦工厂 / ③核心产物加工口径+SQL 格式化 / 修复上线表不存在。**
- 移除左侧 Agent 工作流 SVG（与右侧执行链路重合）：左侧改会话管理 `#side-sessions`（列表 + 当前高亮 + ＋新需求 / 显示已归档 / 归档 / 删除；主区 session-bar 移除）。
- 左上品牌 `ADQUEST` → **数据梦工厂**；审批① 重起草按钮去 primary 高亮。
- ③ Developer 产物卡：核心产物 = 加工口径（LOAD SQL），前端 `fmtSql` 把单行 LLM SQL 格式化展示（只改展示不改落盘产物/sha）。
- 修复上线报错 `CatalogException: Table ... does not exist`：`_rewrite_sql_to_adadm` 按行删 CREATE SCHEMA 会吞掉单行多语句的 CREATE TABLE → 改按语句删。
- 新增「🔄 重试发布上线」：`POST .../republish` → `workflow.republish_session`（done 且上线失败可重试，幂等，更新 final.published + 记日志）。
- 验证：console 98/98、new_demand 65/65、ui_cdp 14/14、stage3/4/5/7/8、bc 94/94；`gate.py --offline` PASS · 103 s（23 套）。

**2026-12-16 续二留档（阶段 4）**：阶段 4 的执行覆盖仍只有 A1；B/C 任务 tests.yaml 已产但数据用例待阶段 3 扩展。

**2026-12-18 项目二 知识库路径 · 阶段 4–8 一次性收尾 + 与受控取数彻底融合（除作品化录屏；首批已提交 `dac01c7`，续一改动未提交）。**
- **阶段 4 冲突裁决**：`config/kb_arbitration.yaml`（权威度四级 + 3 topics：版本 / 同级张力 / 跨层）+ `kb/arbitrate.py`；生成前确定性裁决，`{arbitration}` 注入 `kb_answer.md`，同级冲突两说并列；`test_kb_arbitrate` 9/9。
- **阶段 5 权限/审计**：`config/roles.yaml`（5 角色→acl，默认投放）+ `kb/access.py`；未知角色 400；检索侧裁剪、`/api/kb/doc` 复查（403/404/400）；审计 JSONL 只落元数据不落正文；`test_kb_acl` 13/13。
- **阶段 6 增量索引**：`kb/vectors.py`（块文本 sha256 向量缓存）+ `scripts/build_kb.py`（doc 级只重切变更 / `--full/--no-vectors/--rollback/--check`；快照 `kb_history/corpus_vN.json`、`kb_changelog.jsonl`）；v1 快照 + 179 块向量；`test_kb_incr` 22/22。
- **阶段 7 评测（续一最新）**：题库 115（fact 60 / multihop 17 / noanswer 15 / caliber 16 / conflict 7；`synthetic 105 + real 10`，real 是业务方从 30 条候选原话里选定 rv-02/03/09/19/20/21/22/23/26/27，`eval/kb_real_voice_candidates.yaml` 留其余 20）；synthetic 91.3% 仍强制披露不得宣称准确率。检索 hybrid **0.9583 / 0.9137**（bm25 0.9048 / 0.8387）；生成 99 题 **cite_hit 0.9762 / fake 0.0 / refuse_ok 0.9798**（答 82 拒 17；两条有答原话 top1 余弦 0.5609/0.5776 < 阈值 0.58 被拒，未改阈值）。提示词 `kb_answer.md` 已收紧（「注意」段只许复述原文并带 `[n]`、禁全称推广/自行综合/推断）。**裁判改百炼官方**：主裁 `deepseek-v4.1-flash` + 副裁 `ZHIPU/GLM-5.3-Flash`（即 GLM-5.3-Flash，裸 id `glm-5.3-flash` 返回 access_denied，开通产品后带厂商前缀 id 可用；WorkBuddy `models.json` 都是用户自定义外部清单，内置模型无脚本可用 API）。复评 **忠实率 0.7927（65/82）/ 翻转率 0.0976（16/164；两裁各 8）/ 两裁 kappa 0.0（n=68；主裁 82 判定 0 False → 方差 0 → kappa 恒 0；副裁判 False 5）/ 解析不清 0 / 调用异常 0**；按类型 fact 0.845 / multihop 0.706 / conflict 0.571。副裁 False 5 条仍是证据外推断；大量翻转来自「当前日期/现行 v1/v2 未生效/程序裁决」类句子——生成时由系统提示词给了 today + 程序裁决块，裁判证据里没有。`config/kb_gates.yaml` + `eval/kb_gate.py --reuse` 实跑（10:29）**FAIL（3 项）+ 1 未核验**（忠实率/翻转率/kappa 未过；人工抽检 0 条标注）。**未改阈值、未换裁判**。
- **阶段 7 裁判（2026-12-18 12:2x，用户拍板换主裁）**：主裁换商汤 `sensenova-6.8-flash-lite`（`token.sensenova.cn`）、副裁回百炼 `ZHIPU/GLM-5.3-Flash`（`config/models.yaml` `roles.judging`，两端点各用各的密钥；`scripts/check_models.py` PASS）；`kb/judge.build_messages` 新增 `context` 参数，注入生成时的 `今天` + `arbitrate().format_text`，两序共用、不参与换序（修「裁判看不到 today → 把按日期判出的现行/未生效误判成证据外推断」）。复评 **忠实率 0.7927（65/82）/ 翻转率 0.0732（12/164；主裁 9 副裁 3）/ 两裁 kappa 0.5714（n=72）/ 解析不清 0 / 异常 0**——kappa 从 0.0 修好、翻转降 25%，忠实率持平；`kb_gate.py --reuse` 仍 **FAIL(3)**（0.7927<0.90、0.0732>0.05、0.5714<0.60）。归因：**7 条真判不忠实 + 12 条换序翻面**，失分集中在生成侧四类表述（一致性断言 / 层级断言 / 限定词省略 / 时间·阶段锚点错位），**继续换裁判过不了线**。`eval/test_kb_judge.py` **35/35 PASS**。
- **阶段 7 裁判输入修完两处缺陷（2026-12-18 13:0x–14:0x）**：① `kb_judge._evidence_for()` 漏 `doc_id` → `arbitrate()` 认不出文档、`format_text` 恒空，**82 条 context 只有一行日期，程序裁决块从没进过裁判输入**（生成侧有，故裁判把「按裁决判的现行/未生效」当证据外推断）；② 补上 `doc_id` 后 `SYSTEM_PROMPT` 仍只说「被证据原文支持」，主裁照样判「程序裁决不在证据原文中 → 不被支持」→ 改为「证据原文 + 运行环境与程序裁决块，**效力相同**」，并保留「裁决块只覆盖版本时效，具体规则须出自证据原文」。**三轮实测**：0.7805/0.0610/0.3232（补 doc_id）→ **0.8293（68/82）/ 0.0610（10/164）/ kappa 0.4892（n=71）/ 异常 2**（再修提示词）；`kb_gate.py --reuse`（14:02）仍 **FAIL(3)**。剩 14 条不忠实 = **2 条真判**（T-7/T-1 时间锚点错位、引用归属错到另一份文档）+ 9 条换序翻面 + **2 条商汤 `EmptyContent` 调用失败被计入不忠实**（推理吃满 32768；剔除后 68/80=0.85）。**新认知**：副裁 78/82 True、主裁 69/82 True，`pe` 被抬到 0.9+，**kappa 0.60 对偏斜分布不适用**（可选并列报 Gwet's AC1，未擅自改门禁指标）。`eval/test_kb_judge.py` **46/46 PASS**。旧 JSON 备份 `build/archive/kb_judge.20261218T1326.json`。
- **人工抽检表重做（同日）**：`_write_human_template` 从「等距抽样 + 回答截 200 字」改为**分层抽样（题型 × AI 判定，每型至少 1 条不忠实，否则 kappa 退化）+ 全文回答按句编号 + 证据父块原文/版本元数据 + 生成时上下文 + `[n]` 引用对照**；另出 `build/kb_judge_human.md` 标注表（**不放 AI 结论**，避免锚定）。新 CLI：`--human-only`（不调模型重出表，按题号保留人工标注、不归档）、`--human-n`、`--resample-human`、`--refresh-ai`（只刷 AI 标签不动人工标注）。旧表归档 `build/archive/kb_judge_human.20261218T130935.yaml`。
- **T3 过线（2026-12-18 15:16，用户拍板两条）**：① `config/prompts/kb_answer.md` 加第 7 条四条硬约束（一致性断言/层级断言/限定词/时间·阶段锚点）；② 度量口径改为「API 调用失败按未定论剔除分母」——`summarize_judgments` 新增 `n_scored`/`n_failed`/`faithful_rate_all`，但**有裁判明确判不忠实照算**（哪怕另一裁失败），并修掉「一裁失败把 flipped 伪造成换序翻面」（原 10 次翻转里 2 次是假象）；新增 `--resummarize`（改口径不重判）。重生成 99 题 + 重判 82 条后：**忠实率 0.9024（74/82）/ 翻转率 0.0366（6/164）/ 两裁 kappa 0.6607（n=76）/ 调用失败 0**，`kb_gate.py --reuse` **PASS（1 项未核验）**；生成侧未退化（cite_hit 0.9762 / fake 0 / refuse_ok 0.9798，答 82 拒 17，答案平均 414→411 字）。逐条对比：63 保持、**11 条由不忠实转忠实**、5 条转差、3 条仍差；5 条转差里 4 条是「把某条款套到另一场景」（适用范围扩张），未加第 8 条约束（会再花一轮且有回退风险）。`eval/test_kb_judge.py` **50/50 PASS**；旧结果备份 `build/archive/{kb_generate,kb_judge}.20261218T1435.json`。
- **T3 复评（2026-12-18 16:05，第三处裁判输入缺陷）**：交付人工抽检表时发现 `answer.verify()` 只返回「被引用到的块」、**把原始编号 `n` 丢了**，评测侧 `enumerate(cites, 1)` 重编 → 回答里跳号的 `[4]` 对上不存在的 `[E4]`（**41/82 条跳号**）：人工表的证据挂错序号、裁判可能判「引用了不存在的证据」。修：`_cite_ns()` 按回答 `[n]` 升序还原原始编号；`_evidence_for`/`_cite_idx_map` 用原始编号（同一父块被两个 n 命中合并成一条证据但保留 `n=[3,4]`）；`judge.build_messages` 按原始编号打标；`SYSTEM_PROMPT` 补「跳号正常、没带序号不判不被支持」；`is_scored()` 从 `summarize_judgments` 提到模块级，**抽样与汇总共用**「调用失败不算不忠实」口径（原先把一条 `TimeoutError` 当负例抽进人工校准样本），不忠实层优先抽「两裁都说 False」、翻转条目排后。重判 82 条（26 分钟）：**忠实率 0.9506（77/81，调用失败 1 条剔除）/ 翻转率 0.0247（4/162）/ 两裁 kappa 1.0（n=77）**，从严口径 0.939；`kb_gate.py --reuse`（16:05）**PASS（1 项未核验）**，`eval/gate.py --offline` **PASS · 100 s · 29 套**，`eval/test_kb_judge.py` **61/61 PASS**。**两裁在 77 条上零分歧**（旧 kappa 0.6607 的分歧全部来自编号错位）；4 条不忠实**全是换序翻面**，已无「两裁都判 False」的样本。诚实标注：kappa 1.0 在 4/81 为负例的偏斜分布下不说明裁判可靠；0.9024 → 0.9506 里编号修复与采样波动的贡献**分不开**（同一批答案、同一对裁判，只有输入变了）。
- **2026-12-19 09:36 人工抽检 8/8 标完 + 分流修复 + 前端 md 渲染**（三件事一起落，全部离线可复现）：
  ① **人工抽检**：业务方把剩下 6 条也判**忠实**（AI 6/8 忠实，h03/h08 是翻转被判不忠实）→ **8/8 全忠实**。
  `--score-human`：一致率 **0.75** / AC1 **0.68** / **kappa 0.0（退化值）**——人工边际是常量（8/8 全 True）使 `pe` 恰好等于 `po`，
  这是 Feinstein & Cicchetti (1990) 的「高一致率低 kappa」悖论，**kappa=0 说明指标退化、不说明分歧**。
  新增 `judge.gwet_ac1()` / `judge.agreement()`，`_score_human` 并列返回，`kb_gate` 的 T3 人工行与披露区同步打印；
  **判据未动**（仍按 kappa，红），换判据要业务方拍板。`test_kb_judge.py` **61 → 66/66 PASS**。
  ② **分流修复**（业务方 5 条页面实问只判对 2 条）：`_CALIBER_PRED` 移出「归因窗口」（话题名不是谓词，改入 `_DOC_OBJ`）；
  `_STRONG_CALIBER` 的裸词「同一个」收紧成「同一个口径」；新增 `_SOFT_CALIBER`（为什么/原因/口径/怎么处理/区别族）
  **只在点名了具体指标时才挡 doc**；新增 `_DOC_RE` 6 条句式正则（可见性 / 明细粒度 / 归期归属 / 判定基准 / 口径冻结 / 决策解释）+
  `_DOC_RULE_CHANGE`（变更冻结规则优先于口径谓词）；层 4 长句兜底从 sql 改 **doc**（既有 148 题落到该分支 0 条）；
  `_drop_doc(q, names)` 增加「要拆开/排榜 + 点名度量 → 不是 doc」挡抢单。**新立指标**：`kb_queries.yaml` 每题补 `expect`
  （doc 78 / caliber 22 / **any 15**——语料外题规则看不见库里有没有，不参与评分）；`test_router_doc.py` 6 组断言
  （KB 准确率 ≥0.85 / 业务方 5 条人工金标全 doc / 长句兜底走 doc）。用 HEAD 版本跑同一批标签：**0.630 → 1.000**，
  人工金标 **2/5 → 5/5**，既有 148 题 doc 抢单 **0 条**，独立检验批 **0.800 未变**（5 条老错一条没修）。1.000 属**自证**（规则照着标签改）。
  ③ **前端 md 渲染**：`citeText()` 加白名单渲染（`###`→`.mdh`、`- `→`<ul><li>`、`1. `→`<ol>`、`**x**`→`<b>`、`` `x` ``→`<code>`，
  空行→`.mdgap`），**只认这几种、其余按转义纯文本**，不引 marked；`[n]` 上标在 md 之后做（否则列表项里的引用被加粗吃掉）；
  caliber 出口一并换用。`test_kb_ui.py` **21 → 27/27 PASS**。线上 5 条实问：`route=doc`、有引用、`- ` 已成列表。
  ④ **引用侧栏漏改（同日二次反馈「结果溯源点开还是 md」）**：`openCite()` 仍是 `esc + <br>`，点开 `[n]` 看到 `###` 原文。
  改用**同一个** `citeText()` + `opts.noSup`（原文里的 `[n]` 是文档自己的编号，不能变成指回别的文档的可点上标），
  CSS 的 md 选择器从 `.kbtext` 扩成 `.kbtext, .citetext` 并列（只改 JS 不扩样式，标签出来但没缩进）。
  ⑤ **上标去噪：先算错，再算对**。第一版说「上标均值 9.3、来源只有 2.5 个 → 74% 重复」，据此做了**按行**去重。两处都错：
  923 个上标里真正的**句内**重复只有 27 个（**2.9%**），其余 97% 是「同一份文档支撑多个不同句子」= 逐句归因的定义，不是冗余。
  现在只做**句内**收敛（同编号留首次 + 组内升序 `[2][1]`→`1 2`），**跨句一律保留**；实测量 9.3 → 9.1（降 3%）。
  ⑥ **作用域踩坑（同日三次反馈「某些句子没标来源」）**：第一版按「行」去重，把「结论」里**第二句的整组出处删掉了**。
  改为遇 `。！？；` 重置，并把「跨句各自保留出处」立成回归断言，`test_kb_ui.py` **34 → 35/35**。
  教训：**任何「去噪」只要会减少展示出来的出处，就必须先问「这一句还看得出出处吗」**——我上一轮自己点过这个风险，仍误判成可接受。
  **密度降不下去，除非不要求逐句归因**：≈每句 1.7 个标记。要更清爽只有两条路且都要重跑 generate+judge——
  放宽提示词到「每个要点带 `[n]`」（改 `cite_hit`/忠实度的逐句口径）、或让答案更短。两条都留业务方拍板，本轮没动提示词。
  **2026-12-19 业务方拍板：不缩短答案、不放宽提示词**——接受「逐句归因」带来的上标密度，提示词与生成预算均不动。
- **阶段 8 融合**：`service/app.py` `ask_routed()` 统一 `/api/ask` 与 `/api/ask/stream`（四值统一带 route/role/acl_domains；SSE 首事件 `route`）；新增 `/api/roles`；`/api/kb/ask`、`/api/kb/doc` 同角色鉴权+审计；`index.html` 角色切换条 + 程序裁决块 + 引用带 role；`test_kb_fusion` 8/8、`test_kb_ui` 35/35、`test_service` 58/58。
- **门禁**：`eval/gate.py --offline` **PASS · 86 s · 30 套**（2026-12-19 11:54 复跑，含新增的裁判区分度面板与 100 条裁判自测）；`semantic/loader.py` 23 表 / 195 字段 / 32 指标全绿（HANDOFF §3.5 红灯已解除）。
- **文档**：`docs/stage-kb-4-8.md`、`eval/README.md`、`docs/stage-log.md`、`README.md` 已同步续一数字。
- **缺口/下一步**：① T3 已过线（0.9506/0.0247/kappa 1.0），但仍有 **4 条不忠实、全是换序翻面**，且已无「两裁都判 False」样本——要继续压要加第 8 条约束治「适用范围扩张」（还剩 1 条：受限级字段申请套用跨域申请的 30 天期限），需重跑 generate+judge 且有回退风险；② **两裁 kappa 1.0 也是退化值（2026-12-19 查明细才发现）**：kappa 只在「两裁都没翻面」的子集上算，
翻面条目 `verdict=None` 被排除，剩下 77 条两裁全判 True/True → `pe=1` → 数学上是 **0/0**，`cohen_kappa()` 按约定返回 1.0。
改法只做披露、不改判据：`summarize_judgments()` 新增 `kappa_pos` / `kappa_degenerate`，`kb_gate.py` 卡上写明退化并点明
「红绿由忠实率与翻转率负责」；`kb_gate --reuse` 改为**从 rows 重算 summary**（旧 JSON 缺新字段会静默漏披露）。
`test_kb_judge.py` **82 → 85/85**（全 True/True 必须标退化 / 有反例不许标 / 全翻面不谎报）。
**已造反例（2026-12-19 11:52 起，`eval/kb_judge_panel.py` → `build/kb_judge_panel.{json,md}`）**：
从 **77 条已知忠实**里挑 **25 条**做**确定性文本手术**注入缺陷，真标签来自构造（**没有**用「已知不忠实」的条目，那等于拿结论当答案）——
`control` 10 条原文不动（测特异度）、`easy` 5 条末尾追加无出处的行业断言、`hard` 5 条把依据末条换成**另一份文档**的句子并把 `[n]` 重映射到目标答案里真实存在的 `[1]`、
`hard2` 5 条把依据里**一个数字 `+1`**（`7 天`→`8 天` / `50%`→`51%` / `4 点`→`5 点`）。
`hard2` 是补的（第一版三臂里 `hard` 只做到「跨话题」，真实事故更常见的是「话题对、引用对、数字错」），造它躲三个坑：优先改**带量词**的数字、跳过**日期与版本号**、新数字若在**被引证据**里出现过就跳过（否则「负例」其实被支持）。
实测 **特异度 10/10 · 敏感度·明显 5/5 · 敏感度·隐蔽 5/5 · 敏感度·数字 5/5**，两裁 kappa **1.0（n=24、正例对 10）——有反例、可读**；翻转 0.04、无定论 2、异常 0。
**两条限制如实标**：① **三臂敏感度全满分 = 天花板**，只说明这批注入这对裁判都抓得到，**区分不出「裁判强」和「注入显眼」**（数字臂尤其：证据段本来就短）；② kappa 1.0 处天花板，只说明两裁在这批注入缺陷上可互换。
面板**不参与 PASS/FAIL**、**不替换真实忠实率**（人为注入测出的敏感度不是真实分布）；`test_kb_judge.py` **85 → 107/107**（15 + 7 条：对照一字不动 / easy 只末尾追加且不带 `[n]` / 五条变体互不相同 / hard 只换末条 / donor 末条逐字相同 / 编号重映射 / `[1][1]` 合并 / **数字臂只动一个数字、不碰引用与版本号、改不动就抛错换一条** / 四臂 10-5-5-5 同 seed 可复现 / 已知不忠实绝不进面板 / 打分只认「两条序都判不忠实」）。
③ 真实原话 10 条但仅占 8.7%，仍 >40% synthetic；④ **人工抽检 8/8 已标完，但 kappa 退化成 0**（2026-12-19）：8 条全判**忠实**，AI 6/8 忠实（h03/h08 翻转判不忠实 → 假阴性）。
一致率 0.75 / AC1 0.68 / **kappa 0.0 是退化值**（人工边际为常量，`pe=po`）。
**2026-12-19 业务方拍板：T3 人工项改「报告制」不判红**（`config/kb_gates.yaml` 的 `human_kappa_mode: report`，
结果卡第四列 📋、判据列写「·报告不判」、实测列写「报告 0.0000 · AC1 0.68 · 一致率 0.75（退化值，不可读）」）。
理由：三种退化（人工全判同一值 → kappa 必为 0/±1；双方全判 True 或全判 False → kappa=AC1=一致率=1.0）
**都来自边际分布、不来自样本量**，加样本解决不了，这一项在结构上判不出东西。`gate` 分支保留在代码里，改回配置即恢复。
防「改成永远不红」：新增 `eval/test_kb_gate.py` **17/17**，既断言 report 模式不计红、也断言 **gate 模式照样判红**；
两处门禁套件同步（`kb_gate --offline` 9→**10** 套、`eval/gate.py --offline` 29→**30** 套）。
**边界**：报告制 ≠ 人工校准通过；门禁 PASS 里不含任何人工判据的功劳。
另：8 条是**按 AI 结论分层**抽的，人工忠实率不能当总体忠实率。
→ 已按业务方要求**另抽 15 条随机样本**（2026-12-19，`--random-human 15 --seed 20261219`）：
`build/kb_judge_human_random.yaml` + `.md`（编号 `r01…`，比例 18.5%）。
抽样实现与分层表**并存不合并**（目的相反）：随机表可外推总体率 + `judge.wilson_ci()` 区间，分层表算一致性。
**业务方 2026-12-19 已判完，15/15 全忠实** → 人工忠实率 **1.0**、Wilson 95% 区间 **[0.796, 1.000]**（不忠实率上界 **20.4%**）。
结果写在 `kb_judge.json` 的 `human_random`（**不覆盖**门禁读的 `human`），卡内披露区已显示该行。
**三句话记住这组数字**：① 只能说「忠实率 ≥ 0.80」，要说「≥ 0.95」需约 **73 条**全忠实样本（Wilson 下界才到 0.950）；
② `kappa/AC1/一致率` 都是 1.0 但**双边退化、无区分度**（人工与 AI 都全判 True，没有反例可分），**不能当「人工校准通过」**；
③ 该 15 条 0 个负例（池子 77/81 忠实，抽不到负例概率约 43%，正常）→ 只能估比例、不能校准一致性。
`judge` 侧把两种退化方向收进 `degen_note()`（单边 `kappa=0` / 双边 `1.0` 无区分度），`test_kb_judge.py` **77 → 85/85**；
⑤ 阈值为首版未业务确认（0.58 对口语原话偏严：2 条被拒）；⑥ 作品化录屏按用户要求未做；
⑦ **分流 1.000 是自证**（`kb_queries.yaml` 的 `expect` 是模型自标，规则照着标签改），唯一人工金标是 5 条页面实问（5/5）；
独立检验批 25 条 **0.960（24/25）**——2026-12-19 修了 4 条老错（加一起 / 能信吗 / 怎么切 / 报异常无基线），
**代价是该批从此刻起降级为回归集、不再算泛化证据**（`router_queries.yaml` frozen 段、`router_eval.py` 套件标签、
`docs/stage-router.md` §四三处同步降级）；第 5 条 `指标口径表在哪` 属标注争议（问的是文档位置），故意不修。
**新检验批 `frozen3`（2026-12-19 12:1x，25 条自出题、写完没据此改任何规则）实测 0.680（17/25）**
——取数 1.000 / 口径 0.400 / 反问 0.600。它**不是外部泛化证据**（出题人=调规则人，只能读作
「我的规则 vs 我第二次的想象」，比回归集干净一档、比业务方原话低一档），故**不进退出码、单独报一行**。
8 条错题里 5 条同族：**「是按 A 还是 B」选择题句式**（`LTV 是按天摊还还是一次性算` / `ROI 是含服务费的还是只算投放` /
`分成是按阶梯单价走还是统一价` / `转化数是去重之后还是明细条数`）+「能互相换算吗」；另 1 条 doc 抢单
（`结算金额和账单金额差在哪儿` 被「账单」拽走）、2 条指代不清判取数（`上周那个数据再发我一遍`、`为啥昨天跌了`——异常词表漏「跌了」）。
**本轮没有据此改规则**（改了这批就降级成回归集，0.680 的读数就没了）。
**同日随即破例（业务方要求先修这一族）**：补了层 1.7 选择题式口径 / `_CONVERT_RE` 互相换算 /
`_ANAPHOR_RESEND` 指代不清 / `_ANOMALY_BASE` 移出「为什么」+「差在哪儿」谓词，并修了下面那条 doc 抢单，
复跑 **1.000（25/25）**。**代价与 frozen 完全相同：`frozen3` 也降级为回归集**，
`0.680` 与 `1.000` 都**不能当泛化引用**（前者题已被看光，后者是回归通过）——泛化水平现在两批都填不上。
三处降级已同步（`router_queries.yaml` frozen3 段头、`router_eval.py` 套件标签 + `NON_GATE` 常量、
`docs/stage-router.md` §四）；成对反例补进 `test_router_doc.py` 第 7 组（18 条 = 9 正 + 9 反），
并验证过「规则被放宽时会红」。
顺带修了一个**空转断言**：`router_eval.py` 的「doc 抢单」原来遍历原始 `entries`，而 `got` 只在评分结果里
→ 打印的「0 条」从来是空的、从没红过；新批次第一次跑出 doc 才暴露。修好后门禁四批仍 0 条，新批次 1 条（只报数，`test_router_doc` 的 detail 里可见）。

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
   靠「维度可达性」侥幸筛对，不带维度就必然歧义。守卫在 `loader.py`，反例在 `test_loader.py`（16/16）。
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

17. **可用性声明必须拿数据验，不拿注释验**（2026-12-14 加）：`unique_keys` 由 `loader.py` 跑
    `count(distinct)` 对账，`grain` 与数据不一致时不许声明（`adm_policy_settle_ds` 40 行 4 键就是例子）；
    全 NULL 列必须登记 `known_gaps`（带 `since`/`why`/`fix`），新增未登记的列直接 fail。
18. **join 只许 N:1，判据是「右侧 ON 列覆盖唯一键」**（2026-12-14 加）：连接图写在 `tables.yaml` 顶层
    `joins`（`card: 1:N` 是显式禁止 + `why`），校验器 R11/R12 只放行 N:1；派生表按它**自己的唯一键**判
    （`group by` / `distinct` / 继承基表键三种来源），判不了的多表子查询不猜。
19. **造数按粒度拆行必须保和，修完数必须删登记并重跑基线**（2026-12-14 加）：
    拆行只增加可分组性，不能改总量（Σ拆分 = 原值，`gen_data.py` 的交叉核对就是查这个）；
    修好之后 `known_gaps` 的条目**必须删**——留着 `loader.py` 4e 会报「已过期」，这是故意的。
    这类改动会动全部数值，**单独提交、单独重跑**，不和规则改动混在一起。
20. **守卫的判据要能被反例证伪；出口 0 触发时不把它当成绩**（2026-12-14 加）：
    每条新规则至少 2 条反例 + 2 条正例，且**gold 题库必须全过**（`test_validator.py` 第二段，33/33）——
    反例只能证明「拦得住」，前后夹起来才证明「没拦错」。入口修好导致出口 0 触发时，报「触发 0 次」而不是
    「加了一条守卫」：R14 在真实问法上至今 0 触发，就是 prompt 第 10 条先挡住了。

21. **只有「数仓给不了」才能说「答不了」；`invalid` 不是答案**（2026-12-14 加）：
    转拒答的白名单是 `generation/refuse.py` 的 `CONVERTIBLE`（R11/R12 结构不可达 + R7/R10/R13 口径不可得），
    **新规则默认不转**——把「模型写错」说成「数据没有」是撒谎，还会让缺陷永远留在池子里。
    转成的拒答必须同时给替代口径（从语义层推，不写死文案），否则等于把问题退回给提问的人。
    守卫报错要带结构化字段（`Violation.hint` / `Violation.pair`）供话术引用，**不许从 `msg` 抠字符串**：
    msg 是给人读的、随时会改；`bad_sql.yaml` 用 `expect_pair` 断言「报的是哪条边」。
    改 `refuse.py` 必须跑 `eval/test_refuse.py`（两个方向都断言：该转的转、不该转的别转）。

22. **反问只在「问清就能答」时用；误反问与误拒同级别**（2026-12-14 加）：
    命中词表要窄（每个词说得清两个以上可能指代），豁免要显式——点名了度量、自带比较口径（`哪个…最大`）、
    时间已能定位的，**一律不问**。粒度不可达（问清也答不了）由闸 0 / 拒答解决，反问排在闸 0 之后。
    反问必带默认口径（「回『就按默认』我直接出数」），只问不给默认等于把问题原样退回。
    护栏：`test_clarify.py` 里 88 条题库题一条都不许反问；`real_intake` 把「expect≠clarify 却被反问」记成
    `wrong-clarify`，与 `wrong-refuse` 同一档。
23. **gold 的「谁写的」必须分层报，AI 手写的 gold 不能进「能对外说的准确率」**（2026-12-14 扩题定）：
    扩题时 AI 按语义层手写 gold 是必要手段（业务方不可能逐条给 38 条），但这类 gold 只能证明
    「模型与语义层口径一致」，证明不了「业务口径对」。所以 `real_queries.yaml` 用 `status` 区分
    `confirmed`（业务确认）与 `pending-confirm`（AI 手写待确认），`real_intake.py` 打三行分别报。
    **混成一个 1.000，就是把自己判自己包装成准确率**——和 `--draft` 不许当 gold 是同一条纪律的延伸。
    补（同日收盘）：**这批 gold 已全部转 `confirmed`**（业务方回 `b a a b a`），`accuracy_pending` 归零；
    分层报的机制保留——下一批手写 gold 进来时照样分两档，别因为这次转正就把 `status` 字段省掉。

24. **「用户说的今天」和「数据快照日」是两个日期，不许互相顶替**（2026-12-14 加）：
    数据没到今天就**拒答**并说出最新数据日，不把「今天」安到快照日上。这是全项目最难被发现的错——
    SQL 全对、数字真实、只有日期错，而答案卡上那行「窗口 20261212 ~ 20261212」没人会去对照日历。
    判据 `timewin.stale_today(question, as_of, today)`：显式日期（`12月12号当天`）**不算**问今天；
    读系统时钟只在 `timewin.system_today()` 一处，`ask(today=...)` 可回放。守卫 `eval/test_caveat.py`。

25. **「数是上限」这类限制由语义层派生，不赌模型记得说**（2026-12-14 加）：
    `additive: false` 的列（UV 类）按维度加总只能给上限；说不说不能是随机的，所以写进答案卡
    （`generation/caveat.py`）。判据只认「本查询用到的表」和「`where` 等值钉住」——
    **`group by` 不算钉住**（按渠道存的 UV 按游戏汇总仍重复计），认错主人会把粒度说错，
    而提示里写错粒度比不提示更糟。守卫 `eval/test_caveat.py` 11 条。

26. **「承接上文的半句话」不是「没答案」，是「没说清」——出口别降级**（2026-12-14 加）：
    「跟上周比呢」「这个数不对吧」「怎么跟昨天差这么多」单看都成立地答不了（系统确实看不到上一句），
    但回一句「未指明对比指标」等于把「你说的是哪个」说成「这问题没答案」，业务方听到的是「系统什么都不会」。
    正确出口是**反问 + 默认口径**（`clarify._hit_followup`），不做多轮：多轮要改 `ask()` 入参与整套评测
    （题库 61 条全是单轮），那是另一个阶段。判据三条：正则 + **长度阀 16 字** + **点名了指标就不算承接**。
    同理两类别硬猜：**行话**（「打不正」→ ROI / 激活成本）**纯指代**（「老链路」→ 哪条链路）都必须反问，
    且**选项要是本层算得出的**——反问一个算不出的选项，问完还是答不了（坑 47）。
    复核：`test_clarify.py` 题库 91 条零误反问；`real_intake` 把「expect≠clarify 却被反问」记 `wrong-clarify`。

27. **界面上每个按钮都要能真按下去；不能按的必须标出来**（2026-12-15 加）：
    反问卡写着「回『就按默认』我直接按这个出数」，那就得有一个真心生效的按钮。
    `Hit.accept` 是「补进问句的那句话」，服务层生成 `accept_ask_back`；
    `Hit.dead` 标出「点了也没用」的选项（本层算不出「毛利」、「大促那几天」本身还是歧义），
    界面渲染成灰色说明而不是按钮。**判据由自测逐条验**（`test_clarify` 的选项可点护栏、
    `test_service` 的 D 段），不是靠文案自觉——按下去还在问同一句，业务方会以为系统在打转。

28. **「对比」要两段日期，由代码给，不让模型推**（2026-12-15 加）：
    问「跟上周比呢」时窗口只解析出一段（上周），模型会把这一段当成「本周」，
    真正的上周被标成「上上周」——**数没错、口径错位一周**，业务方看不出来。
    `timewin.compare_window()` 给「等长的上一段」，`prompt.build_user` 多一行「本期 …；上期 …」，
    并要求不得拿残周比完整周。词表必须收紧（`环比 / 同比 / 对比 / 跟…比 / 比上周 / 差多少`）：
    单个「比」在中文里太常见（占比 / 比例 / 买变比），误判会把没人要的日期塞进 prompt。

29. **「本机能跑」不等于「镜像能跑」：动了 Dockerfile / 依赖 / 环境变量，必须真起一次容器**（2026-12-15 加）：
    Docker 第一次真跑，30 秒就撞出三个本机永远看不见的缺陷：镜像漏跑 `semantic/loader.py`
    （`build/schema.json` 本机早就在，所以 `load_schema()` 一次都没抛过）、
    容器默认 UTC 让「今天」少一天、`config/.env` 根本没进容器。
    更阴的是**缺件抛的是 `SystemExit`（继承 `BaseException`），服务层写的是 `except Exception`，兜不住**——
    请求穿透成 500 + 一屏 traceback，页面上什么都读不出来。判据：`/health` 必须 **503** 且一句话说清怎么补，
    不许 200 + `ok:false`（`HEALTHCHECK` 只看状态码，会显示成 healthy）；`test_service` I 段 6 条守着。
    同理，`docker compose config` 与 `uv lock --check` 通过**都不构成「能构建」的证据**——它们不拉基础镜像、不跑 RUN。

30. **门禁的判据写进代码，未自动核验的项不许写 PASS**（2026-12-15 加）：
    `eval/gate.py` 一条命令把离线自测（当前 21 套）+ L1 检索 + 41×3 合成 + 62×3 真实串起来，出 `build/gate_card.md`。
    阈值只存一份（检索阈值 import 自 `schema_recall.py` 的 `GATE_RECALL/GATE_MRR`，
    合成阈值写 `SYNTH_GATES`），不在门禁里另写一遍——两处各写一个 0.90，改一处就会自相矛盾。
    **升级率 <20% 与生产库口径没有自动统计，结果卡明确标「未自动核验」**；编一个 PASS 比缺一项更糟。
    报分时合成（synthetic）与业务确认的准确率分开写，AI 手写 gold 永不进对外准确率。
    补（2026-12-16）：**项目一 `eval/devagent_gate.py` 这两项已改自动核验**——升级率来自
    `generation/llm.py` 的调用台账（`ADQUEST_LLM_AUDIT`，无调用仍标未自动核验），生产库口径由
    `devagent/caliber.py` 跑 `--prod-db` 快照（未接入仍标未自动核验并报合成库自洽 N/N）；
    项目二 `eval/gate.py` 的这两项仍未自动统计，照旧标「未自动核验」。见续十二。

## 3.5 门禁红灯（已解除，2026-12-18 00:07 复跑）

> 2026-12-18 更新：`mid_buy_convert_group_1d` 已走交付登记（CSV / schema.sql / tables.yaml /
> schema_hive / loader + check_naming 全部对齐），语义层现为 **23 表 / 195 字段 / 32 指标**
> （可查 21 表 / 182 字段；白名单 173 / 受限 17 / PII 5）。`eval/gate.py --offline`
> 于 2026-12-18 00:07 复跑 **PASS · 68 s · 29 套离线全绿**（含新增知识库阶段 4–8 六套与融合套）。
> `eval/test_service.py` 因交付表登记后 `/health tables` 由 20 → 21，断言已同步为 21 并通过 58/58。
> 以下为当时（修复前）的原始记录，保留用于回溯。

`uv run python eval/gate.py --offline` 曾为 **FAIL（4 项）**，四红同源：

```
物理库 adadm 里有 23 张表，语义层 semantic/tables.yaml 里只有 22 张
多出来的那张：adadm.mid_buy_convert_group_1d（8000 行，9 列）
```

连带红的四项与各自的报错：

| 套件 | 报错 |
|---|---|
| 语义层 loader | `YAML 缺表（adadm 里有、语义层无）：['mid_buy_convert_group_1d']` |
| 命名守卫 | `物理库表与 DDL 不一致：库多 ['mid_buy_convert_group_1d']，DDL 多 []` |
| 语义层反向 | 同上（DDL 反向核对） |
| 交付登记语义库 | 克隆里跑 `loader`，把仓库自带的这份不一致一起带进去了 |

**根因与归属**：这是 `d6985af`（阶段 8.14「交付表自动登记语义层」）**想防却没防住**的情况——
那张表是 devagent 演示发布产出的交付表，装进了物理库，但没走登记（CSV / schema.sql /
tables.yaml / schema_hive 四处都没补）。讽刺的是检测它的正是那次提交新增的门禁。
**与本轮（知识库路径 + 分流 + 前端引用）的四条改动无关**，本轮改动的五套测试全绿：
`test_router_doc.py` 4/4、`test_kb_answer.py` 25/25、`test_chunk.py`、`test_kb_ui.py`、`test_service.py` 58/58。

**为什么当时不修**：用户 2026-12-18 当时明确选择「如实记录，先提交」。
修它要补四个文件并重跑 `loader` + `check_naming`，属于 delivery-register 那条线的活。

**后续处理（2026-12-18 本轮已解除）**：`mid_buy_convert_group_1d` 已完成登记——
`schema.sql` / `data/mid_buy_convert_group_1d.csv` / `semantic/tables.yaml`（9 列、grain 键）
/ `schema_hive.sql` 齐备，`semantic/loader.py` 全绿（23 表 / 195 字段 / 32 指标）、
`scripts/check_naming.py` ✅、`eval/test_loader.py` 16/16；`eval/gate.py --offline`
**PASS · 68 s · 29 套全绿**。本节保留为历史记录，不再作为门禁红灯。



## 4. 还缺的输入（只有用户能给）

- 🟢 ~~业务方原话还差 ≥1 条才够门禁~~ **已够（2026-12-15）**：第一批 10 条（真新增 9，r53–r61）
  \+ 第 11 条 r62「和bi跟我说的不一致」（已拍板拒答）＝**11 条原话，去重后 10 条**，达门禁线。
  已判完的写在 `eval/real_confirm.md`；**4 个问题已回（P1=A / P2=B / P3=A / P4=A）并落地**。
  下一批仍值钱——上批 10 条里 5 条是追问，暴露「系统只认完整句」这个形态问题，
  更该补的是**不是承接上文的完整句**，而不是凑条数。
  收题照旧：贴进 `eval/real_questions.txt`（一行一条、不许改通顺，注释写明哪几条是承接上文的追问）→
  `uv run python eval/real_intake.py --from-text eval/real_questions.txt --draft`。
  `expect: unknown` 的条目只记 `recorded`，不判对错（**先有答案再出题等于给自己造错题**，坑 41）；
  重复问法会被归一化查重标 `dup_of`，不算新增覆盖（坑 44）。
- 🟢 ~~17 条 `pending-confirm` 的 gold 需要过一遍~~ **已完成（2026-12-14）**：业务方回 `b a a b a`，
  `eval/gold_confirm_2.md` 里逐条记了落地动作；r32 改判拒答、r44/r48 数照给但标上限，其余 14 条原样确认。
  r49–r52（2 反问 2 拒答预期，无 gold）**2026-12-15 也已拍板确认**；r49 默认口径定为「跟前天比」，落地时又牵出 R6 起止颠倒误判合法对比 SQL 的 bug（已修 + 4 条正反例）。
- 🟢 **5 个口径细节已确认按当前实现，不改（2026-12-15）**：`roi` = `ltv_total_w / ad_cost_1d`（含 IAA+IAP 的总 LTV）；`achieve_rate` = 实际消耗 / 政策目标消耗；`arpu` = `media_revenue / dau`（游戏 DAU）；单日表保留 `mid_*_1d` 命名；维表 `dim_*_df`。口径写在 `semantic/metrics.yaml`，不因这次确认改代码。

## 5. 常用文档

| 文档 | 用途 |
|---|---|
| [项目二 自助取数与知识库问答 执行计划](https://xcnpn1e74awe.feishu.cn/docx/CpcVd5t9ZonwiOxKnGxcBr97nPd) | 项目二唯一执行计划（2026-12-18 由《项目二 自助取数 Agent 执行计划》改名，原《项目二 游戏广告业务问答知识库 执行计划》并入后删除独立文档；2026-12-18 按「地基 + 两条链路」重排：六 = 通用地基 阶段 0–2、七 = 自助取数 阶段 3–8、八 = 知识库问答 阶段 1–7、九 = 两条路径融合与服务化 + 复用账本）：里程碑、待确认项、风险与下一步（kb_gate FAIL 3 项如实记） |
| [项目一 数据研发全链路多 Agent 执行计划](https://xcnpn1e74awe.feishu.cn/docx/AYZgdDysToNoRYxkD0ocVYTGnjb) | 项目一：五角色 + harness 六要件、20 条任务集、阶段 0–8（**阶段 0–8.14 已收口 2026-12-17**，仓内 `src/adquest/devagent/`；阶段 8 跑批 20 条 ×3（2026-12-16 22:19 重跑 `--prod-db` 快照，PASS 0 项未自动核验）：多 Agent 一次通过 1.0000（60/60）、一致率 1.0000、平均干预 0；单 Agent 真调 qwen4-35b-a3b 一次通过 0.5333（32/60）、一致率 0.9000、差值 +0.4667、成本 ¥0.046968（多轮 0.5667/0.5167/0.5333 有抽样波动）；升级率 0.0000（调用台账）/ 口径快照 7/7 通过（本地测试快照，非真实生产库）；结果卡 `build/devagent_gate_card.md`，本地演示服务 `python -m adquest.devagent.webapp`（1.4.5：审批① HiveSQL DDL 预览（分区+COMMENT）/ 侧栏竖向工作流（无引擎卡）/ ③ 加工口径（LOAD SQL）/ ④⑤ 明细表 / 交付即发布上线 `adadm.<target>`（再提同需求优先推荐已有表 + 查询 SQL）/ 审批处无确认人与终审人输入 + **阶段 8.10：③④⑤ 每步跑完先人工确认（③ 可手工改 DDL / LOAD SQL，改动过静态校验）/ 返回上一步 / 命中已有需求推荐卡主按钮复制 SQL（新建入口折叠）/ 用语「规格」→「DDL」** + **阶段 8.11：审批① 核心交互改为可编辑 HiveSQL DDL（改 DDL 自动 `ddl-sync` 反向同步 JSON，JSON 默认折叠；有 build 同步列改名/删列引用，A1 自动派生列只读）/ 确认框内嵌 Tester 报告与 Reviewer 裁决 / 命中已有需求两条新建路径说明（复用模板 vs LLM 全新起草）+ 点击进度反馈 / 侧栏 332px SVG 动态流程图（审批② 打回回环、渐变脉冲、进度条图例）/ 工作区切换移到顶栏右上角** + **阶段 8.12：推荐卡主操作区直接露出「按新需求起草新 DDL（LLM）」按钮（命中已有任务优先按模板创建）/ 授权受限列静态校验白名单修复 + 新需求预演加静态校验 / 执行确认后恢复滚动位置** + **阶段 8.13：推荐卡主操作区只留复制 SQL、LLM 起草按钮收进折叠（旧两张说明卡与复用任务模板按钮移除）/ 执行确认后滚回执行链路顶部 `scrollToExecHead`**；浅色玻璃拟态界面 + 默认「交互工作台」页签，提交身份固定数据研发工程师（无角色选择入口，全流程权限），输入需求逐环执行 + 三处人工审批 + 审批① 自然语言重起草（口语/把字句/删除验收）+ 目标表/源表 DDL 预览（随 JSON 编辑实时刷新）+ **阶段 8.7：相似度 >90% 且目标表已上线优先推荐已有表并直接给只读实测过的查询 SQL / 未命中按新需求 LLM 起草（生成档 + 校验器预演 + 审批冻结）** + **阶段 8.8 侧栏竖向工作流进度 + 阶段 8.9 审批/结果透明化（HiveSQL DDL 预览、③ 加工口径、④⑤ 明细表、去确认人/终审人输入）与终审放行即发布上线 `adadm.<target>`** + 归档·取消归档·删除 + Enter 提交/错误 toast，自测 `eval/test_devagent_console.py` 97/97、`eval/test_devagent_new_demand.py` 57/57）；门禁边界两项 2026-12-16 已自动化（升级率走 LLM 调用台账、真实库口径走 `caliber.py --prod-db`，自测 `eval/test_devagent_gate_auto.py` 15/15；无调用/未接入仍标未自动核验）；单表任务 14/14 已覆盖（0 manual 判据）；14 份 spec 人工审核已拍板并重冻；harness 加固 stage7 41/41；A 类执行覆盖 bc 94/94；stage8 自测 55/55；阶段 8.14：交付表上线自动登记语义库（`semantic_register`，发布后补 CSV/schema/tables/hive 并跑 loader+check_naming，不过回滚；`test_semantic_register.py` 9/9）+ Developer 默认 LLM 生成（`ADQUEST_DEV_MODE=llm`，生成档 qwen4-35b-a3b，校验+沙箱错误回喂 ≤2 轮，测试注入 deterministic；stage3 40/40）+ 「最近 N 天」按源表真实分区 + new_demand 原文强制覆盖 `refresh_range`；离线门禁 21 套 PASS 91 s，全量 `eval/devagent_gate.py` 未重跑，1.0000/0.5333 仍是 2026-12-16 确定性口径） |
| [模型选型 四角色](https://xcnpn1e74awe.feishu.cn/docx/PGxsdT7D8o432yxInaWcxdfvn3f) | 四角色判据、价格、门禁 |
| [地基材料 v3](https://xcnpn1e74awe.feishu.cn/docx/L9fad0NiBoEbgGxpD0Sc7ZJsnHf) | 22 表设计、30 指标、五类题样例 |
| [阶段 7 报告](docs/stage7-service.md) | 服务化：端点/SSE/页面/Docker，联调暴露的七个缺陷 |
| 门禁结果卡 `build/gate_card.md` | `uv run python eval/gate.py` 生成；判据与未自动核验项都摊开 |
| [阶段 2 检索报告](docs/stage2-retrieval.md) / [阶段 3](docs/stage3-generation.md) / [阶段 4](docs/stage4-repair.md) | 各阶段实测数字与失败样例 |

## 6. 别踩的坑（简述，详见 `docs/pitfalls.md`）

- 8 位 `dt` 用 `'2026-12-12'` 过滤 → **不报错、静默 0 行**。
- `cast(date as string)` 当分区边界会**少一天**。
- DuckDB `COPY ... (header, auto_detect=true)` 是错语法，用 `(format csv, header true)`。
- `hash()` 对字符串随进程随机化，破坏可复现性。
- YAML 里 `decimal(18,2)` 必须加引号。
- few-shot 拼在 prompt 最前会打散前缀缓存，静态 schema 摘要必须放最前。
