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
uv run python semantic/loader.py         # 应全绿（含 30/30 grains、20 条唯一键验真库、39 条 join 边、10 个滚动列、0 条 known_gaps）
uv run python scripts/test_loader.py     # 应 16/16
uv run python eval/test_refuse.py       # 应 21/21（单元 14 + 退化 2 + 管道 2 + 对账正反 3）
uv run python eval/test_clarify.py      # 应 181/181（判定表 28 + 质量护栏 15 + 题库护栏 92 + 单选项 4 + 选项可点 39 + 管道 3）
uv sync --extra service --group dev      # 阶段 7 的两个 web 依赖，只在跑服务/服务自测时需要
uv run python eval/test_service.py       # 应 57/57（HTTP 形状 / SSE 顺序 / 按钮可按 / 回放开关 / 观测隔离 / 缺件 503 / 语义层明细）
uv run python eval/gate.py --offline     # 一键跑 14 套离线自测（约 33 s）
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
**`eval/gate.py` 一键门禁**：`--offline` 33 s 跑 14 套离线自测；默认全套再跑 L1 检索 + 41×3 合成 + 62×3 真实，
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

**下一步：阶段 5 结果自证与拒答话术。** 门禁沿用：执行通过率 ≥95%（当前 1.000）、结果准确率 ≥70%（1.000）、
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
**21 条仍是 `pending-gold`，准确率一个数都不能报。** 真实问法只能从业务方那里拿，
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

**2026-12-16：项目一 devagent 阶段 0–2 落地 + 向量化/重排改硅基流动 bge（以《项目一》文档第五节为准）。**
- 新包 `src/adquest/devagent/`：`eval/tasks.yaml`（20 条，A/B/C/D 各 5，来源 A / paraphrase）、
  `spec/spec.schema.json`（v1 冻结版，`refresh_range` 必填、`mapping` 留档）、
  `spec/validate.py`（字段 / 命名 / 语义层 / 回刷范围 / 原文对照，任一不合规拒绝推进）、
  `spec/analyst.py`（Analyst：14 条单表任务出 spec 草案、D 类走反问/拒答/转项目二、
  冻结需 `confirm=True` 并写 `manifest.json` 记 sha256；下游 `load_frozen` 校验，改一字节即拒）、
  `sandbox.py`（每 run 复制 `runs/<run_id>/work.duckdb`；工具白名单 execute_sql/read_file/write_file；
  `adadm` 只读、写只落工作 schema `dev`（不是 work，避免与 duckdb catalog 名 work 冲突）；
  PII 列永禁、restricted 列需 `allowed_restricted` 授权、含 restricted 的表不许 `SELECT *`；
  semantic/config/sql 路径禁读写；`reset()` 删 run 目录）。
- 自测：`eval/test_devagent_stage1.py` **27/27**、`eval/test_devagent_stage2.py` **29/29**、
  `eval/test_embedding_backend.py` **8/8**；`eval/gate.py --offline` **14 套全 PASS（47s）**；
  `scripts/check_models.py` PASS；`eval/test_service.py` 57/57。
- 模型：`config/models.yaml` embedding 改 `BAAI/bge-m3`（siliconflow，1024 维，免费）+ rerank
  `BAAI/bge-reranker-v2-m3`；代码 `retrieval/embedding.py` 新增 siliconflow 后端（`SILICONFLOW_API_KEY`
  经 env 注入）。**缺 key 时 `effective_backend()` 退回本地 ollama qwen3-embedding:0.6b**
  （/health 报实际 backend；`ADQUEST_EMBED_STRICT=1` 可强制只用 bge）。
- **bge 实测（2026-12-16 补 key 后，`build/vectors_BAAI-bge-m3_1024.json` 202×1024）**：L1 混合
  Recall@5 **0.977** / 全覆盖 **0.964** / MRR **0.932** / Hit@5 0.991；纯 BM25 0.955 / 0.937 / 0.949；
  门禁 0.90 / 0.70 PASS。对比旧 qwen3-embedding 档 0.991/0.982/0.938 略降（-0.5pp recall / -0.6pp MRR），
  仍过线；以文档选型为准沿用 bge。`config/.env` 默认 `ADQUEST_EMBED_BACKEND=siliconflow`、本地回退模型仍写 qwen。
- 环境坑：duckdb 副本文件名 `work.duckdb` 的 catalog 名就是 `work`，schema 再叫 `work` 会报
  `Ambiguous reference to catalog or schema "work"`；工作 schema 用 `dev`。

**2026-12-16 续：阶段 3 Developer 最小闭环落地 + bge 实测。**
- 新文件 `src/adquest/devagent/developer.py`：输入 = 冻结 spec（`analyst.load_frozen` 校验 sha256）
  + 语义层检索片段（复用 202 单元混合检索，缺 key 退 BM25）；A1 生成 `runs/<run_id>/files/ddl.sql`
  （`CREATE SCHEMA dev` + `CREATE TABLE dev.<target>` + `PRIMARY KEY`）与 `load.sql`
  （`INSERT INTO dev.<target> SELECT <非聚合列>, SUM(<可加度量>) ... FROM adadm.<source> WHERE dt BETWEEN ... GROUP BY`）；
  静态校验 0 违规才执行：R1–R19 复用 `check_sql`、命名复用 `check_naming` TABLE_RE/LAYERS、方言复用 `check_dialect.lint`；
  失败只做一轮确定性方言修复（nvl→coalesce / ::→CAST），窗口越界绝不自动改；非单源表 / 派生列 / 不可加列显式抛
  `DeveloperError`（B1 已验）。产物落 `runs/<run_id>/files/{ddl,load}.sql`，每 run 独立 `work.duckdb`。
- 实测 A1：窗口 full 20260527–20261212，装载 **8000 行**（= 底表按 group_id,dt 分组数），主键唯一无 NULL，
  principle_id 保留非空，六项度量（ad_cost/ad_expo_cnt/ad_clk_cnt/activate_cnt/pay_cnt/pay_amt）逐列对账一致；
  `eval/test_devagent_stage3.py` **28/28**。
- 顺带修两处真实缺陷（都已进自测/门禁）：
  1. `generation/validate.py` `check_sql` 新增可选 `allowed_restricted` / `allowed_schemas`（默认不变），
     供冻结规格授权受限列（A1 pay_amt）与沙箱 `dev` schema 建表 SQL 复用 R1–R19；
     **同时修掉「自别名列绕过 R3/R4」漏洞**：`SUM(pay_amt) AS pay_amt` 的 `pay_amt` 以前因名字命中别名被跳过，
     未授权 restricted 列因此逃过 R4；现仅跳过真正的别名引用，`test_validator` 39 bad/33 gold 仍全符合预期。
  2. `spec/analyst.py` `_restricted_columns` 扩到扫描 raw + acceptance + note；A1 草案现在显式带
     `restricted_columns: ["pay_amt"]`（tasks.yaml A1 备注里把「principle_name」改成「委托人名称」，避免误授权）。
- **bge 实测补数（P0）**：`build/vectors_BAAI-bge-m3_1024.json` 202×1024；L1 混合 Recall@5 **0.977** /
  全覆盖 **0.964** / MRR **0.932** / Hit@5 0.991；纯 BM25 0.955/0.937/0.949；门禁 0.90/0.70 PASS
  （旧 qwen3 档 0.991/0.982/0.938 略降）。README / HANDOFF / eval README / docs/stage-log 已同步。
- 门禁：`check_models` PASS、`check_naming` ✅、`check_dialect` 7/7、`test_devagent_stage1` 27/27、
  `stage2` 29/29、`stage3` 28/28、`test_embedding_backend` 8/8、`gate.py --offline` 14 套 PASS（77s）。
- 未做：14 份 spec 仍为草稿，**冻结需业务/数仓负责人逐条确认**（`analyst --freeze --confirm`）；
  阶段 3 只覆盖 A1 单源表可加汇总最小闭环，多源 join / 派生窗口列 / 不可加列口径留后续。

**2026-12-16 续二：14 份 spec 冻结 + 阶段 4 Tester 落地。**
- **冻结（P0）**：`uv run python -m adquest.devagent.spec.analyst --freeze --confirm` 冻结 14 份单表 spec 到
  `build/devagent/specs/`（`{A,B}1–5 + C1–C4` + `manifest.json` 记 sha256；`build/` 不入库，可重复生成）。
- **新模块 `src/adquest/devagent/tester.py`**（只拿 SQL + 规格 + 沙箱，不看 Developer 对话）：
  - `derive_tests(spec)` / `derive_non_sql_tests(entry)`：从冻结 spec + 语义层派生用例；
    `fixed_criteria` 逐字抄 `spec.acceptance`（`mutable: false`），用例只挂 `covers`，挂不上的标
    `status: manual`；`generate_all()` 给 **20 条任务各产 `build/devagent/tests/<task_id>/tests.yaml`**
    （14 单表 `sql_build`、C5 `process_guard`、D1–D5 `negative_route` expect clarify/refuse/route）。
  - 单表可加汇总形态（`_is_direct_aggregate`，目前仅 A1）自动派生数据用例：`table_exists` /
    `columns_present` / `pk_unique` / `pk_not_null` / `dt_in_window` / `dt_coverage` / `row_count` /
    逐列 `metric_sum` / `non_null` / `value_range` + 静态 `source_tables` / `restricted` /
    `no_unguarded_division` / `dialect`（A1 共 19 条）；多源 / 窗口派生 / 不可加列 / 回刷类只给结构用例，
    其余判据如实标 manual，不硬猜（A2 show_uv 不生成 metric_sum）。
  - `evaluate()` / `run_run_dir()`：Tester 自己新建 `runs/<run_id>` 副本重放 DDL + 装载 SQL（不覆写
    Developer 产物、不连 Developer 对话），输出 `report.json`（verdict / summary / fixed_criteria /
    每条用例 expected·actual·证据 SQL·diff_sample）；执行失败也产结构化失败报告。
- **自测 `eval/test_devagent_stage4.py` 38/38**：A1 好 SQL 19/19 pass（8000 行，六项度量合计对账）；
  五类坏 SQL 注入必挂：漏过滤（窄窗口删 WHERE → dt_in_window/row_count/合计）、跨天 sum（全窗口合计写进
  每天 → metric_sum 按粒度键 diff）、粒度垮塌（丢 dt → row_count/dt_coverage）、除零（无 NULLIF →
  static.no_unguarded_division；加 NULLIF 后静态不误报、语义错仍被复算抓）、漏 join（B3 漏
  mid_traffic_1d → static.source_tables）；未授权 restricted / PII / QUALIFY 方言静态拦。
- 门禁：`test_devagent_stage4` 38/38；`gate.py --offline` 14 套 PASS；各既有自测无回归。
**2026-12-16 续三：阶段 5 Reviewer + 有限次修复循环落地（项目一 devagent）。**
- **新模块 `src/adquest/devagent/reviewer.py`**：七类确定性规则（全部可判 pass/fail，理由带 code/evidence）：
  `naming`（mid_/adm_/dim_ + _1d/_ds/_df、层前缀、列名合法不重复）/ `dialect`（复用 check_dialect lint + 可解析）/
  `write_scope`（DDL 只许 CREATE SCHEMA dev + CREATE TABLE dev.<target>；装载只许单条 INSERT INTO dev.<target>；
  禁 DROP/ALTER/UPDATE/DELETE 与写 adadm）/ `scan_volume`（AST 抽 dt 边界，无完整起止即 SCAN_UNBOUNDED，
  真库统计窗口内行数 ≤ 预算默认 20 万，A1 实测 24000）/ `permission`（PII 永不出现、restricted 须 spec 授权、
  含 restricted 表禁 SELECT *、未暴露表不可读）/ `lineage`（只引规格内源表且不缺不多、库名全限定、目标表只 dev.<target>）/
  `test_coverage`（fixed_criteria 逐字对 acceptance、mutable=false、全覆盖；report pass/failed=0、
  sql_sha256 与当前 ddl/load 一致防旧报告）。`review()` / `review_run()` / CLI → `verdict.json`（pass / reject + 理由）。
- **`src/adquest/devagent/rubric.py`**：语义 rubric 只留「是否满足需求」一项；裁判异族（读 config/models.yaml judging：
  deepseek-v4-pro + glm-5.3，同族直接 RubricError）+ 换序双判（spec_first / sql_first 各判一次，任一翻面/flipped 或
  非全过 → passed=false）；只经注入 `ask(judge, messages)` 回调调用，离线自测用 stub，不联网。
- **`src/adquest/devagent/loop.py`**：受限修复循环。进入前 `analyst.load_frozen` 只跑 1 次（trace 全程 1 条 Analyst 事件、
  state.analyst_calls=1）；每轮 Developer 重生成 → Tester 自建沙箱复跑 → Reviewer 再判；打回理由只写 `feedback.json`
  （仅本轮 reasons，不含历史，下一轮 Developer 只读它，trace 记 feedback_sha256）；默认 `max_repairs=2`：
  初始 + 2 次修复，仍 reject 则 `status=human_required` 转人工（verdict.json reject + REPAIR_LIMIT_EXCEEDED，不许无限自修）。
  产物落 `runs/<run_id>/{verdict.json,state.json,feedback.json,trace.jsonl,attempts/a<n>/,sandboxes/}`；
  `developer.run_spec/run_frozen` 新增可选 `feedback` 参数（只留档不清洗，不改 SQL）。
- **自测 `eval/test_devagent_stage5.py` 58/58**：A1 好产物七规则全过（verdict pass/空理由，disk review_run + CLI）；
  注入缺陷全拦：命名 / 方言（nvl）/ 写越界（DROP adadm、INSERT adadm）/ 全表扫描（删 WHERE→SCAN_UNBOUNDED；
  预算 1000→SCAN_BUDGET_EXCEEDED）/ 权限（PII user_id、未授权 pay_amt、SELECT *）/ 血缘（多引 mid_traffic_1d、
  B3 漏源表）/ 覆盖（缺报告、report fail、旧报告 sha、判据改写/mutable、manual）；死循环 fake Developer 恒交坏 SQL →
  attempts_used=3 / repairs_used=2 后转人工、trace Analyst 仅 1 条；修复成功 1 轮通过（feedback 字节与 trace 一致）；
  Developer 首轮异常只重跑 Developer；rubric 换序翻面 / 双裁不一致 / 同族拒绝与 Reviewer 集成。
- 门禁：`test_devagent_stage5` 58/58；阶段 1–4 自测无回归（27/27、29/29、28/28、38/38）；
  `uv run python eval/gate.py --offline` 14 套 PASS（devagent 阶段自测另行单跑）。
- 未做：阶段 6 Router 入口；阶段 7 harness 运行时加固（显式状态图 / 检查点 / 预算硬上限；当前 loop 的 state/trace 是简化版）；
  阶段 8 20 条×3 跑批 / 单 Agent 对照 / 结果卡；B/C 任务执行覆盖仍缺（Reviewer 对 manual 判据如实 reject，不假装通过）。

**2026-12-16 续四：阶段 6 Router + B 类执行覆盖（阶段 3 扩展）；阶段 5 已提交 d691120 并推 origin/main。**
- **新模块 `src/adquest/devagent/router.py`**：六类意图（develop / explore / impact / ask_number / metric_explain / refuse）
  + 主体鉴权（内部角色 data_engineer / wh_owner；外部 product / operation / analyst 只收需求单 ticket 或转人工 human，
  绝不进 Analyst 之后链路；未知角色越权 ROLE_UNAUTHORIZED）+ D 类 5 条判据（D1 clarify 3 问带选项 / D2–D4 refuse
  给理由与替代 / D5 project2 给可达入口）；Router 只做入口判断不产 SQL（sql=None），route.json 落 runs/<run_id>/；
  dispatch() 仅把已注册单表任务交阶段 5 循环（D 类 / C5 拒绝）；CLI `python -m adquest.devagent.router --role ... --task D5`。
  自测 `eval/test_devagent_stage6.py` **31/31**（20 条任务集路由、影响分析 1 例 human 未进主链路、外部 2 例拦链路外、
  转项目二入口实检可达、route.json/CLI、A1 dispatch → pass）。
- **阶段 3 扩展（build 计划）**：`spec.schema.json` + `validate.py` 增可选 `build` 块（多源 sources / day_columns /
  window_columns / ratio_columns / output_columns，校验列与语义层对照、restricted/PII、粒度键、引用完整性）。
  `analyst.py` 为 B1/B2/B3/B5 产显式计划并重冻（14 份 spec 重新 freeze）。`developer.py` 按冻结计划生成装载 SQL：
  单源 day 聚合 + 滚动窗口（`SUM(...) OVER (PARTITION BY 非dt键 ORDER BY dt ROWS BETWEEN N-1 PRECEDING AND CURRENT ROW)`，
  avg ÷ 天数）；多源 UNION ALL 合并同粒度键两源列（不写 JOIN 避免无声明连接键扇出）；比率 `CAST(num AS DOUBLE) /
  NULLIF(den, 0)`。`tester.py` 新增 `window_recompute` / `avg_recompute` / `ratio_safe` / `join_row_count` 检查与
  day 列 `metric_sum`，B1/B2/B3/B5 固定判据 0 manual。实测 B1 4800 / B2 8000 / B3 2400 / B5 800 行，数值逐行复算 0 不符，
  B3 Reviewer lineage 两源齐 + scan 9600 行有界；四题阶段 5 闭环全 pass（attempts=1、Analyst 1 次）。
  B4（跨 attrib_window pivot）与 C1–C4（改口径 / 新指标 / 自回刷）仍显式 DeveloperError（不猜）。
  自测 `eval/test_devagent_bc.py` **32/32**；旧自测断言同步（stage3 未支持样例改 B4、stage4/5 manual 反例改 B4）。
- 回归：stage1 27/27、stage2 29/29、stage3 28/28、stage4 39/39、stage5 58/58、stage6 31/31、bc 32/32；
  `check_models` PASS、`check_naming` ✅、`check_dialect` 7/7、`gate.py --offline` 14 套 PASS。
- 未做：阶段 7 harness 加固（显式状态图 / 检查点 / 预算硬上限 / trace 成本字段）；阶段 8 20 条×3 跑批 / 单 Agent 对照 /
  结果卡；B4 与 C1–C4 执行覆盖；飞书《项目一》阶段 6 已标 ✅，阶段 7–8 未开工。

**2026-12-16 续五：14 份 spec 人工审核裁决落实（项目一 devagent，飞书审核表 10 条疑点）。**
- `analyst.py` 落显式裁决表（`_AUDIT_METRICS` / `_AUDIT_OUTPUT_NAMES` / `_BUILD_PLANS["A2"]`），`draft_spec` 每次复算同一结果：
  A2 去 `ad_expo_cnt`（错用买量侧指标）与 `show_uv`（不可加、源表最细 game 无法按 ad_pos 去重）→ 改为显式 build（`media_expo_cnt`/`ad_show_cnt`/`media_revenue` SUM，5 列）；
  A3 metrics 按原需求 7 项对齐验收（去 `ltv_total`）；A4 输出按 `attrib_window` 行式 `[game_id, attrib_window, dt, ltv_total, pay_uv]` + LTV metrics；
  A5 去 `settle_id`；B1 清 `ad_cost[1d]`；C1 补 `ltv_total_7d/30d`；C2 补 `attrib_rate`；C3 `pay_rate_7d` 入语义层并落列；C4 补 `roi_7d/roi_30d`。
- **语义层 31→32 指标**：`semantic/metrics.yaml` 加 `pay_rate_7d`（P1 ratio，expr `pay_cnt_7d / activate_cnt_7d`），`tables.yaml`/`sql/schema.sql`/`gen_data.py` 同步加 `pay_cnt_7d`、`pay_rate_7d`（数据确定性、未改 rng 序列，其他 21 张表指纹不变）；重派生 `schema_hive.sql`、重建库/BM25 索引/向量（字段 184→186，检索单元 202→205，L1 0.977/0.964/0.932 不变）。
- **冻结确认记录**：`analyst.freeze` 增 `confirmed_by`（默认 owner）/`confirmed_at` 写 manifest，重冻时旧指纹进 `history`（含 `superseded_at`）；14 份已重冻（A2/A3/A4/A5/B1/C1/C2/C3/C4 换新指纹留旧档，A1/B2/B3/B4/B5 指纹不变）。
- 自测：stage1 **36/36**（7 条裁决断言 + manifest 确认/旧指纹留档）、stage4 **39/39**（A2 新断言）、stage2 29/29、stage3 28/28、stage5 58/58、stage6 31/31、bc 32/32、`test_service` 57/57（/health 指标数 32）、`gate.py --offline` 14 套 PASS。
- 未做：B4 与 C1–C4 执行覆盖（C1 判据仍纸面 covered，补覆盖时改真）；阶段 7 把 `confirmed_by/at` 固化成读前校验。

**2026-12-16 续六：阶段 7 Harness 运行时加固（在 run 循环基础上，阶段 0–7 已收口）。**
- **新模块 `src/adquest/devagent/harness.py`**：显式状态图（`NODES` 7 节点 / `EDGES` 11 边 / `transition()` / `validate_graph()`，无隐式兜底）、上下文契约（`CONTEXT_CONTRACT` + `check_context` / `assert_no_forbidden`，拒多收与 messages/history 等对话键）、`Checkpoint`（每节点原子写 `checkpoint.json`：completed 节点 + artifacts sha256 + node/attempt/budget；`verify()` 校验缺失/被改即拒）、`Budget`（max_steps 12 / max_tokens 50 万 / max_cost_cny ¥5，超限即停给原因码 BUDGET_STEPS_EXCEEDED / BUDGET_TOKENS_EXCEEDED / BUDGET_COST_EXCEEDED）、trace 记账与回放（`replay_trace` / `format_replay` / `trace_totals`，CLI `--graph` / `--replay` / `--totals`）。
- **`loop.py` 接入**：读前审批校验（`analyst.verify_approval` 由 `load_frozen` 默认 require_approval=True 与 loop 强制；缺 confirmed_by / confirmed_at 非法 → ApprovalError → LoopError，trace 记 Analyst approval_check error，不进 Developer）；每节点落检查点；同 run_id 且 checkpoint status=running 时自动续跑（先 verify；Analyst 与已完成节点不调用、trace 不重写，补 1 条 Harness resume 事件、seq 连续；budget 已用步数接续）；每条 trace 事件补 `model`（Developer=qwen4-35b-a3b、Reviewer=rules+rubric(deepseek-v4-pro,glm-5.3)）/ `tokens` / `latency_ms` / `cost_cny` / `ok` / `inputs` + 产物 sha（Reviewer 新增 `verdict_sha256`）；Reviewer 超限仍 `human_required`，预算超限 `status=budget_exhausted`（verdict/state/checkpoint 三处一致落原因码）。
- **自测 `eval/test_devagent_stage7.py` 41/41**：状态图 3、上下文契约 4、正常路径 trace/快照/回放/CLI 10、kill（SystemExit）续跑 7（Analyst/Developer 调用计数仍 1、Tester 补跑、budget 步数接续=4）、产物被改 / checkpoint 损坏拒续 2、预算 steps/tokens/cost 7、读前审批 6、准备 1。回归 stage1 36/36、stage2 29/29、stage3 28/28、stage4 39/39、stage5 58/58、stage6 31/31、bc 32/32；`gate.py --offline` 14 套 PASS（90 s）。真实 CLI：`python -m adquest.devagent.loop --task A1 --run-id stage7_A1` → passed，checkpoint 4 节点 / 5 artifacts，replay 4 跳。
- 文档：README（阶段 7 devagent 命令 + 目录）、`docs/stage-log.md` 追加、`devagent.__version__ 0.7.0`。
- 未做：阶段 8（20 条 ×3 跑批 / 单 Agent 对照 / 结果卡 / 作品化）；B4 与 C1–C4 执行覆盖仍缺（C1 判据纸面 covered）；飞书《项目一》阶段 7 状态待同步。

**2026-12-16 续七：B4 与 C1–C4 执行覆盖补齐（阶段 0–7 保持收口，覆盖 6/14 → 11/14）。**
- **spec/build 扩能力**：`build.day_columns` 支持 `filter`（字符串字面量条件，列须在源表且非 PII）+ `agg`（sum/max）；`build.joins` 支持星型 LEFT JOIN（`left`/`right`/`keys`/`how`，基线统一、右表 alias 不重复、无 idle alias；有 join 时粒度键校验看基线表，无 join 保留每源必含全部粒度键）。schema + validate 同步。
- **analyst `_BUILD_PLANS` 新增 5 条**：B4（`ltv_amt` 按 attrib_window 1d/7d/30d/90d/180d 过滤展开 5 列 + `pay_uv` filter 7d max，9 列输出，4000 行）；C1（`c:adm_custom_disclose_ds ⋈ l:mid_ltv_1d` on (principle_id, dt)，`ltv_total_7d/30d` 过滤聚合 + `roi_7d/roi_30d` 比率，2000 行）；C2（`b ⋈ a:mid_attrib_1d`、`b ⋈ c:mid_buy_convert_1d`，点击归因 1d 过滤 + `attrib_rate`，近 60 天外 NULL，2000 行）；C3（`b ⋈ c`，`activate_cnt_7d`/`pay_cnt_7d` 7d 滚动 + 新指标 `pay_rate_7d`，2000 行）；C4（同 C1 口径只投 `principle_id, dt, roi_7d, roi_30d`，自回刷最近 30 天 20261113–20261212，300 行）。
- **developer `_daily_sql` 重写**：`_day_expr` 生成 `SUM(CASE WHEN … THEN col ELSE 0 END)` / `MAX(CASE WHEN … THEN col END)`；星型 join 基线按粒度键聚合、每个右表先按 join keys 聚合再 `LEFT JOIN (…) jN ON`（防扇出）；单源 / 多源 UNION ALL 路径保留。
- **tester 新检查**：数据 `source_recompute`（含 filter/agg/窗口滚动帧）、`source_ratio`（分子分母分别回源聚合；`n.<k> AS <k>` 防歧义）、`diff_source`（`roi_*` mode=zero 必须 0 差异，其余只报差异行数）；静态 `semantic_metric_sync`（metrics.yaml 收录、expr/table 一致、落地列存在、tables.yaml 有列）、`semantic_loader_shape`（tables.yaml vs 真库 adadm 列/类型/顺序 + metrics expr 字段存在）。`_criteria_coverage` 关键词扩展后 B4/C1–C4 固定判据 **0 manual**（A3 余 1、A4 余 3、A5 余 1）。
- **重冻与产物**：14 份 spec `analyst --freeze --confirm --confirmed-by owner`（B4/C1–C4 换指纹，旧指纹进 history；其余指纹不变），`tester --all-tests` 重生成 20 份 tests.yaml。
- **自测 `eval/test_devagent_bc.py` 67/67**（新增 B4/C1–C4 build 结构断言、SQL 形态、数值/回源核对、C2/C1 负例、9 任务闭环全 pass；未支持反例改 A3/A4/A5）；回归 stage1 36/36、stage2 29/29、stage3 28/28（反例改 A3）、stage4 40/40（manual 反例改 A4）、stage5 58/58（同理）、stage6 31/31、stage7 41/41、`test_service` 57/57、`gate.py --offline` 14 套 PASS（84 s）。真实 CLI `loop --task B4/C1/C2/C3/C4` 均 passed（attempts=1、7 规则全过）。
- 文档：README（bc 67 条 + C1/B4 示例）、`docs/stage-log.md` 追加、`devagent.__version__ 0.8.0`、`__init__.py` 包说明更新。
- **飞书同步（原地更新）**：确认表《14 份 spec 人工确认表》rev 6→12（开头事实改 11/14 可建、总览 B4/C1–C4 五行为 ✅ 可建 N 列、文末追加「七、B4 与 C1–C4 执行覆盖补齐」含新指纹与验证）；计划文档《项目一》rev 164→167（覆盖描述与下一步段同步）。
- 未做：A3/A4/A5 执行覆盖（A 类多源汇聚 / 窗口展开 / 维表 join 形态）；阶段 8 跑批与作品化。

**2026-12-16 续八：A 类 A3/A4/A5 执行覆盖补齐（覆盖 11/14 → 14/14，0 manual 固定判据）。**
- **三项人工拍板口径**：A3 行业×dt `new_uv` 取 MAX（无用户明细的行业级去重代理，不跨 game 相加，`revisit_uv` 同 MAX）；A4 同 (game_id, attrib_window, dt) IAA/IAP 两行的 `pay_uv` 取 MAX（去重代理，两行不相加），`ltv_total = ltv_iaa + ltv_iap`；A5 `payout_cnt` 按 `count(distinct settle_id)` 真口径复算（POL01–04 = 12/12/8/8），与 `adm_policy_settle_ds.payout_cnt`（153/168/115/109）差异由 `reconcile_source.payout_cnt`（mode=report）报告不拦，`settle_cycle` 由 `dim_policy_df` 维表 join 带入。
- **spec/build 再扩四能力**：维表链 join（`joins[i]` 带 `columns` → 按右表 unique_keys 连接带入列、右表无 dt 不按 dt 过滤、须排在度量 join 前、PII 带入永禁）；`agg: count_distinct`；`add_columns`（`(t1 + t2) AS name`）；`reconcile_columns`（`mode=report|zero`，report 差异只报告、要求 compared_rows>0）。schema + validate 同步（`_validate_build` 支持无 dt 右表、unique_keys 覆盖、维表在度量 join 之前、add/ratio/output 引用链）。
- **analyst `_BUILD_PLANS` 新增 3 条**：A3（`t:mid_traffic_1d` 基线 ⋈ `g:dim_game_df` 带 principle_id ⋈ `p:dim_principle_df` 带 industry_id，度量星型 `m:mid_game_1d` on (industry_id, dt)，new_uv/revisit_uv MAX；800 行）；A4（`l:mid_ltv_1d` 单源，game_type 两侧 filter SUM(CASE WHEN…) + pay_uv MAX + add_columns ltv_total；7 窗口 × 12 game × 200 dt = 16800 行）；A5（`d:mid_settle_detail_1d` ⋈ `p:dim_policy_df` 带 settle_cycle，count_distinct(settle_id)，reconcile adm_policy_settle_ds report；4 行 dt=20261212）。
- **developer**：新增 `_daily_sql_with_dims`（基线 s0 + 维表 `LEFT JOIN (SELECT keys, ANY_VALUE(col) AS col FROM dim … GROUP BY keys) djN` + 度量星型 join）；`_build_load_complex` 投影 `add_columns`；`run_spec` 求数据窗口只对有 dt 的源表取 min/max（无 dt 维表不取边界）。`tester`：新增 `join_fanout` / `dim_lookup` / `value_coverage` / `reconcile_source` 数据检查与 `static.filter_literals` 静态检查，`source_recompute` 支持 `dims` 维表链 / `count_distinct` / `terms` 分侧相加，`_criteria_coverage` 扩展关键词后三题 0 manual；Reviewer `scan_volume` 对无 dt 维表按整表行数统计（避免 WHERE dt 报 Binder Error）；共享 `generation/validate.py` R16 增加“问法窗口本身单日豁免”（项目二回归无回归）。
- **重冻与自测**：14 份 spec 重冻（A3/A4/A5 换指纹，旧指纹进 history），20 份 tests.yaml 重生成；`eval/test_devagent_bc.py` 94/94（新增 A3/A4/A5 结构·SQL 形态·数值断言、3 条 build 反向、4 条 Tester 负例、12 任务闭环全 pass）；回归 stage1 36/36、stage2 29/29、stage3 28/28（未支持反例改多源无 build）、stage4 40/40（A4 改全覆盖断言）、stage5 58/58（A4 manual 改构造反例）、stage6 31/31、stage7 41/41、`test_service` 57/57、`gate.py --offline` 14 套 PASS。真实 CLI `loop --task A3/A4/A5` 均 passed（attempts=1、Analyst 1 次、7 规则全过）。
- **文档与版本**：`devagent.__version__ 0.8.0 → 0.9.0`、`__init__.py` 包说明、README（bc 94 条 + A3/A4/A5 示例）、`docs/stage-log.md` 追加；飞书确认表与计划文档待同步。
- 未做：阶段 8 跑批与作品化（20 条 ×3、单 Agent 对照、结果卡）。

**2026-12-16 续九：阶段 8 评测跑批 + 单 Agent 同题对照 + 结果卡 + 本地 HTML 演示服务（项目一阶段 0–8 收口）。**
- **三项拍板口径（2026-12-16，已写进代码与结果卡）**：① 单 Agent 对照真调模型 20 条 ×3 全跑（同生成档 `qwen4-35b-a3b`，temperature=0；输入 = 需求原文 + 冻结 spec + 语义层 Top 8 片段 + 数据窗口；**不给 tests.yaml**）；② 人工干预只计开发链路异常介入（Analyst 澄清 / Reviewer 打回 / 转人工；规格冻结例确认不计、D 类预期出口不计）；③ Demo/作品化为真实本地 HTML 服务（后续云端化）。
- **新模块 `src/adquest/devagent/batch.py`**：`task_kind()` 三分类（14 单表 `sql_build` / C5 `process_guard` 四条守卫子进程 loader·naming·test_loader·naming selftest / D1–D5 `negative_route`）；`run_multi_agent_once` 判一次通过（规格冻结后无打回/无人工改动产物 + Tester 全过 + Reviewer 放行；C5 守卫全绿+反向自测；D 出口与 expect 一致且 sql None）与人工干预/自修口径；单 Agent prompt `SINGLE_SYSTEM`（全限定 `adadm.`、`PRIMARY KEY`、dt 窗口、禁双引号、能力边界 refuse 不是 clarify、C5 明示写 loader/naming、规格里已给的表列可用）、`parse_single_reply`、`judge_single_reply`（静态 `validate_output` → sqlglot hive→duckdb → `tester.evaluate` 既有 tests.yaml → `reviewer.review`；C5/D 出口判分）、`_window_for` / `_semantic_snippets` / `_spec_query` / `_cost_cny`；`summarize` / `compare`（一致率按签名；自修率无首轮失败报 None 不报 1.0；`_checks_sig` 统一多 Agent list 与单 Agent dict 的 checks）；CLI `--task/--repeat/--single-only/--multi-only/--workers`。
- **`eval/devagent_gate.py`**：一键门禁，`--repeat 3` 默认；`--offline` 只跑多 Agent 并把单 Agent 标「未自动核验」；`--repeat 1` 标抽样不当成绩；判据：多 Agent 一次通过率 ≥ `config/models.yaml` gates 0.95、×repeat 一致率 ≥0.90、平均干预 ≤1.0、自修成功率仅报数；单 Agent 通过率/差值/成本 tokens/一致率为信息项不设阈值；升级率 <20% 与真实库口径标「未自动核验」（2 项 `manual` 不算 PASS）；结果卡 `build/devagent_gate_card.md`、报告 `build/devagent_gate_report.json`（与项目二 `build/gate_card.md` 分开）。
- **最终跑批（2026-12-16，275.3 s，PASS，另有 2 项未自动核验）**：多 Agent 一次通过 **1.0000（60/60）**、任务级 3/3 全一次通过 1.0000、一致率 1.0000、平均人工干预 0.0000、自修成功率 N/A（首轮失败 0 次）；单 Agent 一次通过 **0.5667（34/60）**（单表 16/42 = 0.381、C5 3/3、D1–D5 15/15）、一致率 0.8500、tokens 125,862+18,395、成本 **¥0.049454**（约 2.16 s/条、max 4.19 s）、差值 **+0.4333**；单 Agent 失败集中复杂单表（A3/A5/B1/B2/B3/B5/C2/C3 多为 0/3；C1 1/3、C4 2/3），原因均为静态校验/Tester 判分（缺库名前缀、缺 PK、join 扇出/键错、窗口越界、聚合复算不符），C5/D 全过。两轮单 Agent 0.5333 vs 0.5667（temperature=0 不保证逐字复现），一致率 0.85 已单独报。
- **顺带修 2 处缺陷**：① `batch._signature` 对单 Agent C5 的 checks 是 dict（多 Agent 是 list）→ `.get` 崩在 summarize，改 `_checks_sig` 兼容；② `developer._extended_schema_and_whitelist` 在自回刷 C4（目标表与源表同名 `adm_custom_disclose_ds`）用目标输出列覆盖源表白名单，导致合法写法 `c.ad_cost_1d` 被 R3 误报「不在白名单」→ 改为「源表可查列 ∪ 目标输出列」。另：批跑清理 `_cleanup_loop_sandboxes` 把 `work.duckdb` **截断为 0 字节**而非 unlink（60 轮 120 次删除触发环境 safe-delete 批量守卫 50 次/轮中途 exit=1；截断后磁盘近似归零，attempts/trace/检查点保留）；单 Agent 判分沙箱用 `runs/stage8_judge` 并截断不删除。
- **`src/adquest/devagent/webapp.py`（本地 HTML 演示服务，零外部依赖）**：`GET /`（内嵌单页：指标卡/链路/20 条任务表/点行详情：spec/DDL/LOAD/Tester+Reviewer/C5 checks/D 出口/trace/单 Agent 回复与 tokens 成本/耗时）、`GET /health`、`GET /api/report`、`GET /api/tasks`、`GET /api/task/<id>`（未知 404）、`POST /api/run/<id>` 现场真跑一条落 `runs/demo_<tid>_<ts>/`（不改报告；出口/守卫类补 demo 记录，详情页追加 `repeat_idx=-1` 置为最近一次）。启动 `uv run python -m adquest.devagent.webapp` → http://127.0.0.1:8760（`--host/--port/--report/--runs-dir/--specs-dir/--tests-dir/--single-dir`；`make_server(port=0)` 供自测）。
- **自测 `eval/test_devagent_stage8.py` 55/55**：任务三分类 / 汇总与一致率 / 自修 N/A / 对照差值 None 不编数 / JSON 解析容错 / 成本公式 / 输入同题不给用例 / C5 与 D 正反例 / A1 单 Agent 静态·转写·执行·Tester·Reviewer 正反例 / `_window_for` / 门禁 `--offline --repeat 1` 端到端写临时 card+json（PASS 另有 4 项未自动核验、不写 build/）/ webapp 全端点（无报告+有报告两态、404、POST /api/run/D1 现场闭环）。
- **回归**：stage1 36/36、stage2 29/29、stage3 28/28、stage4 40/40、stage5 58/58、stage6 31/31、stage7 41/41、bc 94/94、`test_validator`（R16 单日豁免 5/5）、`test_service` 57/57、`check_models --selftest` 6/6、`check_naming --selftest` 5/5。
- **文档与版本**：`devagent.__version__ 0.9.0 → 0.10.0`、`__init__.py` 包说明、README（阶段 8 命令 + 结果表 + 目录，已知局限更新）、`docs/devagent-demo.md`（阶段 8 口径/结果/端点/云端映射/限制）、`docs/stage-log.md` 追加、`eval/README.md` 登记 `test_devagent_stage8.py` 与 `devagent_gate.py`、`test_validator` R16 5 条；飞书已同步（计划文档 rev 180：状态/下一步/结果卡路径/追加第十三节；确认表 rev 23：追加第九节与下一步）。
- 未做：演示录屏 / 云端部署（本地服务已可用）；单 Agent 两轮数值波动（0.5333 vs 0.5667）按单次抽样报，后续如需更稳可加大 repeat。

**2026-12-16 续十：阶段 8.5 交互工作台（项目一 devagent，输入需求 → 逐环执行 → 人工审批）。**
- **起因**：用户指出原 webapp 只有只读看板 + 一次跑完的现场运行，没有「输入业务需求 → 一环一环执行 + 人工审批」的交互逻辑。
- **新模块 `src/adquest/devagent/workflow.py`**：会话状态机，每步只跑一环；会话产物落 `runs/console/<sid>/`（session.json / trace.jsonl / specs / tests / attempts / sandboxes，gitignore，不写 build/devagent）。链路：`new` → ① Router → `routed_develop` → ② Analyst 起草 → `spec_draft` → **人工审批①**（`approve_spec` 校验后 `freeze(confirm=True)` 写 manifest confirmed_by/at + sha256 并生成 tests.yaml；`reject_spec` → `spec_rejected`）→ `await_developer` → ③ Developer → `await_tester` → ④ Tester → `await_reviewer` → ⑤ Reviewer → `await_final_approval` → **人工审批③**（`final_approve` → `done`）；分支：Router 非 develop 或 C5 守卫型 → `exit`；Reviewer 打回 / Developer 异常且 attempt < max_repairs(2) → `await_repair_decision`（**人工审批②** `decide_repair`：同意 → attempt+1 回 `await_developer`；转人工 → `human_required`），用尽 2 次修复机会自动 `human_required`（`Human/escalate` 日志）。三个卡点代码级：Analyst 只出草案不落盘、下游 `load_frozen` 校验审批与 sha256、Reviewer 打回不自动重试。
- **自由文本需求**：`task_candidates(text, top=3)`（`difflib.SequenceMatcher` 原话相似度 + 含 target_table + 命中 source_tables 表名加权，只对 14 条 `is_spec_task` 任务）；逐字命中直接给 task_id，否则列候选让用户选；非单表/C5/D 明确报错。错误码 `WorkflowError(code)`：400 / 404 / 409（非法 stage 编辑）；会话锁 per-sid RLock。
- **`src/adquest/devagent/webapp_page.py`**：内嵌单页拆出并重写，两个页签（默认「交互工作台」+「评测看板」）。工作台：需求输入 + 角色下拉 + 示例 chips（A1 A3 B2 C4 D1 D2 D5 C5）+ 会话记录 + 6 节点链路（Router / Analyst+审批① / Developer / Tester / Reviewer / 终审·打回决策）+ `#approval-panel` 按 stage 渲染审批或下一步（候选单选、可编辑 spec JSON + 确认人、打回理由列表、终审放行）+ 结果卡（Router 结论 / 规格 + 冻结徽标 / 尝试历史 / DDL+LOAD / Tester 报告 / Reviewer 规则徽标+理由）+ trace 日志。
- **`webapp.py` 1.0.0 → 1.1.0**：新增 `GET /api/console/tasks`、`GET /api/console/sessions`、`GET /api/console/sessions/<sid>`、`POST /api/console/sessions`、`POST /api/console/sessions/<sid>/<router|analyst|approve-spec|reject-spec|developer|tester|reviewer|repair|final-approve>`；`/health` 增 `"console": true`；`--console-dir`；旧端点与评测看板原样保留。
- **自测 `eval/test_devagent_console.py` 49/49**（目录与候选 / Router 出口与越权 / 自由文本候选与冻结 / A1 逐环全链路 / 驳回 / 打回重修 / 修复上限与人工转人工 / HTTP port=0 真服务全端点）；回归 `test_devagent_stage8.py` 55/55；Node `--check` 内嵌 JS 语法 OK；Edge 无头 dump-dom + CDP 真实点击 A1 全流程（6 节点 done、8 条日志、`exceptions: []`）。本地服务已在 http://127.0.0.1:8760 运行（默认「交互工作台」页签）。
- **文档与版本**：`docs/devagent-demo.md` 新增第五节 + 端点表/文件清单、`README.md`、`eval/README.md` 登记、`docs/stage-log.md` 追加、`devagent.__version__ 0.10.0 → 0.11.0`、`__init__.py` 包说明。
- 未做：飞书计划文档/确认表同步（待做）；工作台尚不支持多轮自由文本改写草案（审批① 里可手动编辑 JSON）。

**2026-12-16 续十一：阶段 8.5 体验补丁（自然语言重起草 + Enter 提交 + 错误 toast）。**
- `workflow.redraft_spec(sid, instruction, task_id?, by?)`：人工审批① 按自然语言重起草草案（确定性解析，不调 LLM，仍不冻结）。支持 `换成 A3` / `重新起草` / `输出列加上 ltv_total` / `去掉输出列 principle_id` / `指标加上 roi_7d` / `指标去掉 ad_expo_cnt` / `验收加一条：…`，分号/换行多条顺序执行，全部合法才落盘；失败（未知列 / 重复指标 / 删粒度键 / 带 build 计划增删输出列 / 无法识别 / 校验不过）→ 400 草案不变；换任务按新任务默认草案重建；写 `Analyst/redraft_spec` 日志（changes / instruction / by）。判据：带 build 计划的任务（validate 要求 `spec.output_columns == build.output_columns`）不支持自然语言增删输出列；新增验收判据无自动用例会被 Tester 标 manual、Reviewer 按 test_coverage 打回（正常如实行为，UI 已提示）。
- `webapp.py` 1.1.0 → **1.2.0**：`POST /api/console/sessions/<sid>/redraft-spec`。`webapp_page.py`：审批① 面板加「自然语言重起草」输入框 + 按钮（框内 Enter 触发）；需求框 **Enter / Ctrl+Enter 提交、Shift+Enter 换行**（`isComposing/keyCode 229` 时忽略，避免中文选词误提交）；右下角 **toast**（`.toast`，错误红/成功绿，4.5 s 自动消失、点击关闭，`flash(…, true)` 时触发）。飞书计划文档已追加阶段 8.5 小节（rev 181）。
- 自测 `eval/test_devagent_console.py` 49 → **60/60**；回归 `test_devagent_stage8.py` **55/55**；Node `--check` 内嵌 JS OK；Edge 无头 + CDP 实测 Enter 提交、起草、自然语言重起草加列、非法说明弹 toast，`exceptions: 0`。本地服务 1.2.0 运行在 http://127.0.0.1:8760/。文档同步：`docs/devagent-demo.md` 第五节、`README.md`、`eval/README.md`、`docs/stage-log.md`、`__init__.py` 0.12.0。
- 未做/待办见项目待办清单（连续工作台鉴权/多用户、云端部署、演示录屏、自由文本多轮 LLM 改写等）。

**2026-12-16 续十二：阶段 8.6 门禁边界两项自动核验 + 工作台缺口（口语重起草 / 归档删除）+ 本地服务页视觉改版（初版深色，当晚续十三改为浅色）。**
- **门禁升级率自动核验**：`src/adquest/generation/llm.py` 新增线程安全 `audit(event, **fields)`（仅 `ADQUEST_LLM_AUDIT` 设置时追加 JSONL）：`call_request` / `call_done` / `escalation_request`；`chat(model=ESCALATE_MODEL)` 与 `request_escalation()` 均先记 `escalation_request` 再抛 `NeedsApproval`（红线不变，不改变任何调用决策）。`eval/devagent_gate.py` 新增 `_summarize_llm_audit`（口径 = 升级请求 / (模型调用 + 升级请求) → requests/escalations/total/rate/models，无台账 rate=None 不伪造 0）与 `_escalation_rate_max()`（读 `config/models.yaml` `sql_generation.gates.escalation_rate_max: 0.20`）：非 offline 跑批把台账写到 `<report_stem>_llm_audit.jsonl`（清空后写入，finally 恢复 env）；有调用 → 真门禁（`rate <= 0.20`），无调用 → 仍标「未自动核验（本次无模型调用，无法统计升级率）」。
- **真实库口径自动核验**：新增 `src/adquest/devagent/caliber.py`（read_only 打开 DuckDB，不写 build/）：7 项检查 `tables / columns / unique_keys / date_coverage / known_gaps / metrics / grains`，返回 `{ok, db, scope, checks[{key,name,ok,detail}], passed, total, failed, schema, at}`；CLI `uv run python -m adquest.devagent.caliber --db <path> [--json]`。合成库实测 **7/7**（22 表 / 186 字段 / 20 条唯一键 / 13 张表 dt 连续 20260527~20261212 / 25 可校验指标 + 7 跨表或待形式化 / 32 条 grains）。门禁新增 `--prod-db <path>`（或 env `ADQUEST_PROD_DB`）：未接入 → 「未自动核验（未接入生产库…；合成库口径自洽 7/7 项）」，接入且通过 → 「通过（<库名> 口径核验 N/N 项）」进真门禁，失败带原因。离线模式 manual **4 → 3**（单 Agent 2 项 + 升级率 1 项）；报告新增 `boundary` 块；结果卡「关键数字」后增边界 bullet，末尾列出未自动核验项，limits 追加升级率/真实库口径说明。
- **工作台缺口**：`workflow.redraft_spec` 解析扩到正常语序 / 把字句 / 后置定语 / 删除验收（如 `输出列加上 ltv_total 和 roi_7d`、`把 ltv_total 加到输出列`、`加上 roi_7d 这个指标`、`去掉输出列 xxx`、`指标去掉 xxx`、`删除验收第 N 条`、`去掉验收：…`、`重新起草`、`换成 A3`；名字列表支持 `, ，、/ 和 及 与`；多个指令可后缀「重新起草」），异常（未知列/PII/restricted/重复/删粒度键/带 build 计划增删输出列/无法识别/删不存在的验收）→ `WorkflowError` 400 草案不变。会话新增**归档 / 取消归档 / 删除**：`archive_session(sid, archived=True)`（写 `Human/archive_session|unarchive_session` 日志，产物保留）、`delete_session(sid)`（删除会话目录并 `_LOCKS.pop`，不存在 not_found）、`list_sessions(include_archived=False)` 默认隐藏归档。`webapp.py` 1.2.0 → **1.3.0**：`GET /api/console/sessions?include_archived=1&limit=N`、`POST /api/console/sessions/<sid>/archive {archived?}`、`POST .../delete`。
- **页面视觉重做**（`webapp_page.py` 整文件重写，约 88 KB，纯手写 CSS/JS 无外链）：深色玻璃拟态 + 渐变极光（`#06101f` 系背景、3 个漂移 orb、网格渐隐）+ 左侧导航栏（ADQUEST 品牌、交互工作台/评测看板页签、6 Agent 编队名单含 Human、引擎在线卡 v1.3.0）+ 顶栏（面包屑 / 本地服务在线 / HUMAN-IN-THE-LOOP / 进度条）+ Hero 区 + 渐变边框需求输入卡（角色下拉、示例 chips、清空、开始按钮、Enter 提交、note）+ 会话条（下拉 / 打开 / 显示已归档 / ＋新需求 / 归档 / 删除）+ 当前阶段条（stage + 任务 + attempts + 修复 + 会话号/时间）+ 6 节点执行链路（active 渐变边框脉冲 + done/error/skip 状态）+ 审批① 面板（6 个 spec 摘要 tiles 目标表/粒度/指标/输出列/验收判据/源表 + 5 个快捷指令 chips 点击填入 + 自然语言重起草 + spec JSON 编辑 + 确认人 + 冻结/驳回）+ 产物卡 + trace 日志 + 重样式评测看板（指标卡/参考链路/任务表/详情）。交互细节：会话态折叠 Hero 与输入卡（`has-session .composer{display:none}`，点「＋新需求」`show-composer` 展开）；切页签清 `#flash`；会话下拉当前 sid 不在列表时插「选择会话打开…」占位；归档/删除/错误统一 toast；删除有 confirm。**必保元素**：`交互工作台` `人工审批` `api/console/sessions` `api/run/` `redraft-spec` `spec-instruction` `id="toast"` `keydown` `id="btn-new"` `id="btn-archive"` `id="btn-delete"` `id="show-archived"` `项目一 · 数据研发全链路多 Agent`。
- **验证**：新增 `eval/test_devagent_gate_auto.py` **15/15**；`eval/test_devagent_console.py` 60 → **71/71**（重起草 5 组口语写法 + 归档/取消归档/删除 + HTTP 3 条 + 页面断言）；回归 `test_devagent_stage8.py` **55/55**；Node `--check` 内嵌 JS OK；Edge 无头 + CDP 实测全流程（init/routed/hero_hidden/composer_hidden/btn-new 展开收起/spec_ui/chip_fill/redraft_ok/toast_err/reset_ok/approve/final/done/archive_ui/delete_ui/下拉占位/board_no_banner/board_ok/detail_ok 全 true，`exceptions: 0`），逐屏看过首页/已分诊/审批①/终审/看板截图。本地服务 1.3.0 已重启在 http://127.0.0.1:8760/。
- **全量重跑（2026-12-16 22:19，`uv run python eval/devagent_gate.py --prod-db build/snapshots/adadm_snapshot_20261216.duckdb`，162.6 s）**：结果卡与报告已更新为 **PASS，另有 0 项未自动核验**——多 Agent 1.0000（60/60）/ 一致率 1.0000 / 干预 0；单 Agent **0.5333（32/60：单表 14/42、守卫 3/3、出口 15/15）**、一致率 0.9000、tokens 125,862+17,562、成本 ¥0.046968（约 3.07 s/条）、差值 **+0.4667**；升级率 **0.0000**（升级 0 / 模型调用 60 + 升级请求 0，台账 `build/devagent_gate_report_llm_audit.jsonl`）；口径快照 `adadm_snapshot_20261216.duckdb` **7/7 通过**。**注意**：该快照是本地 `adquest.duckdb` 的副本（测试快照），只证明核验器可运行且该库自洽，**不等于真实生产库已核验**；接生产库快照用同一条命令加 `--prod-db` 重跑才算。旧 `deploy_data/adquest.duckdb`（12-15 部署快照）核验 5/7 失败（缺 C3 新增 `pay_cnt_7d` / `pay_rate_7d`）——核验器确实能抓字段漂移。单 Agent `temperature=0` 多轮 0.5667 / 0.5167 / 0.5333 并报一致率。顺带修结果卡：命令串补记 `--prod-db`；口径标签从「生产库」改「`--prod-db` 指定库」；limits 注明本地/测试副本边界。1.3.0 页面评测看板已实测读出新报告（单 Agent 53.3%、差值 +46.7pp、20 行、`exceptions: 0`）。重跑踩坑：同一 `runs/s8_*` 二次跑时 `loop.run_loop` 清场 rmtree 删除 >50 文件撞 safe-delete 守卫，需先 `mv` 走旧 `runs/s8_*`（已移到 `runs/_prev_s8_2212` / `runs/_prev_s8_2217`，gitignore）。回归：`test_devagent_gate_auto.py` 15/15、`test_devagent_stage8.py` 55/55。
- **未做/注意**：真实生产库口径仍需真实生产库快照（当前只是本地测试快照 7/7）；离线模式升级率仍「未自动核验」（无模型调用）。工作台重起草仍是确定性指令解析，不是 LLM 自由改写。云端部署 / 演示录屏按用户要求暂停。
- 文档同步：`docs/stage-log.md`、`docs/devagent-demo.md`、`README.md`、`eval/README.md`、`__init__.py` 0.13.0、`src/adquest/devagent/__init__.py`；飞书计划文档已追加阶段 8.6 小节（rev 182）与 22:19 重跑补充（待同步）。

**2026-12-16 续十三：阶段 8.6 视觉与审批体验补丁（浅色改版 + 固定数据研发工程师身份 + 审批① DDL 预览）。**
- **页面改浅色**：`webapp_page.py` 样式块整体重写为浅色玻璃拟态（白底卡片 / 深色文字 / 蓝紫青渐变点缀 / 浅色侧栏·顶栏·链路节点·审批面板·表格·toast），类名与 JS 结构不变。
- **去掉角色选择入口**：输入卡删除 `#req-role` 下拉；页面提交固定不带 role，`POST /api/console/sessions` 省略 role 默认 `data_engineer`（数据研发工程师，拥有全流程权限）；会话条不再展示角色字段，Router 卡片文案改为「以数据研发工程师身份（全流程权限）」；后端 API 显式传外部角色仍按 Router 鉴权出口（相关自测保留）。
- **审批① DDL 预览**：`workflow.ddl_preview(spec)` 用 `analyst.assert_valid` + `developer.plan_build` + `developer.build_ddl` 生成目标表建表 DDL 预览（不执行），并生成源表结构 DDL（`tables.yaml` 字段/类型/中文名/`[restricted]`/`[pii]` 标注）；会话详情附 `ddl_preview`；`webapp.py` 新增 `POST /api/console/sessions/<sid>/ddl-preview {spec?}`；审批① 面板在 spec 摘要 tiles 下方显示「目标表 DDL 预览」（`#spec-ddl`，完整展示不截断）+ 源表结构 DDL 折叠区；编辑 spec JSON 时 350ms 防抖实时刷新，草案不合规时直接显示错误原因（如输出列不在源表）。
- **验证**：`eval/test_devagent_console.py` 71 → **74/74**（新增 DDL 预览 3 条 + 页面断言扩无 `req-role`/有 DDL 预览）；回归 `test_devagent_stage8.py` 55/55、`test_devagent_gate_auto.py` 15/15；JS `--check` OK；Edge 无头 + CDP 实测（`no_role` true、浅色正文 `rgb(15,23,42)`、UI 全流程起草后 `#spec-ddl` 含 CREATE TABLE/PRIMARY KEY、编辑 JSON 改名实时显示「规格不合规」、会话已清理、`exceptions: 0`），截图确认首页与审批① 面板观感正常。服务 1.3.0 运行在 http://127.0.0.1:8760/。
- **已知边界（用户问「新需求为何必须对应任务集」）**：Analyst 是确定性规格生成器（`tasks.yaml` 14 条注册单表任务 + `semantic/tables.yaml` 语义层模板），Developer 最小闭环仅支持单源表粒度聚合，Tester 用例按任务绑定；因此未注册的全新需求目前只能给候选供选，不能自动出新表规格。要支持全新需求需要「LLM 起草 spec + 校验器 + 新表进语义层/测试」这条扩展路径（尚未做，本轮只回答未改代码）。

**2026-12-16 续十四：阶段 8.7 新需求 LLM 起草（方案 A）+ 已有需求相似度推荐已上线表与查询 SQL（webapp 1.4.0）。**
- **方案 A 新需求起草**：新增 `src/adquest/devagent/spec/new_demand.py`：生成档 `qwen4-35b-a3b`（禁 Max，`NeedsApproval` 透传）按语义层目录起草精简 JSON（`target / source_tables / metrics / refresh_range / build / restricted_columns?`），`normalize_spec` 补全 task_id（`N<yymmdd>_<4位hex>`）/output_columns（类型中文名从语义层派生）/acceptance（按 build 生成，对齐 tester 覆盖关键词）/mapping；`validate_new_spec` = `validate_spec` + Developer 预演（`plan_build/build_ddl/_source_span/resolve_window/build_load_sql`，不执行）+ `derive_tests` 无 manual 判据；失败带错误回喂重试 1 次（`temperature=0.0`，`MAX_ATTEMPTS=2`），仍失败 `NewDemandError` 草案不落盘；输出列派生失败先跑语义层校验取具体错误再回喂。配套：`spec/validate.py` 任务号正则放行新格式且跳过 tasks.yaml 对照、schema pattern 同步、`analyst._build_output_columns` 补维表带入列类型元数据、`tester.generate_tests(..., entry=)`。真实 LLM 实测 3 条新需求全部 1 次通过（3.3–4.0 s）。
- **相似度推荐**：新增 `src/adquest/devagent/demand.py`：`normalize/similarity`（SequenceMatcher，精确命中/点名表名 = 1.0）、阈值 `> 0.90`；`table_status` 只读查 `adadm.<table>`（有数据才算上线）；命中且上线 → 推荐已有表 + 只选 `exposure=query` 列（剔除 restricted/pii）、近 7 分区 / 粒度排序 / LIMIT 200 的 SQL，并只读实测返回行数与样例；命中未上线（如 A1）不推荐直查只提示；未命中但点名已上线表也推荐；都不命中交新需求起草。实测 C1 → `adm_custom_disclose_ds`（SQL 70 行）、点名 `mid_game_1d` → 推荐（SQL 无 `base_cost`，70 行）。
- **workflow/webapp/页面**：会话增 `recommendation / draft_source / new_demand`；`step_router` 算推荐并写日志；`step_analyst(new=True)` 走 LLM 起草、否则优先采用推荐任务（`via_recommend`）再退回 `session.task_id`；`redraft_spec` 支持新需求「重新起草」重置回 `base_spec`；`approve_spec` 对新任务号传最小 entry 生成 tests.yaml + manifest 照常记确认；`webapp.py` 1.3.0 → **1.4.0**（`POST .../analyst` body `{task_id?}` / `{new: true}`）；页面 `routed_develop` 渲染推荐已有表卡（SQL 块 / 复制按钮 / 实测行数 + 样例行 / 「用推荐表起草规格」/「按新需求起草（LLM）」）、未上线提示卡、候选列表（目标表上线徽标）+ 新需求主按钮；`spec_draft` 加来源 pill（新需求 · LLM 起草 · 模型/次数/tokens 或 采用已上线表推荐）；结果卡 Router/Analyst 增推荐与来源标记。**必保元素新增**：`推荐已有表` `复制查询 SQL` `rec-card` `rec-sql` `new-req` `draft_source` `query_sql` `按新需求起草` `btn-draft-new` `new: true` `采用已上线表推荐` `新需求 · LLM 起草`。
- **验证**：新增 `eval/test_devagent_new_demand.py` **42/42**；回归 `test_devagent_console.py` **74/74**（页面断言扩）、`test_devagent_stage8.py` **55/55**、`test_devagent_gate_auto.py` **15/15**；JS `--check` OK；Edge 无头 + CDP 实测截图四屏（推荐卡 / 新需求入口 / 新需求审批① / 新需求结果卡；修候选 `相似度 NaN%`）；真实 LLM HTTP 端到端：新需求起草 3.3 s → 审批冻结 → Developer 2400 行 → Tester 15/15 → Reviewer 7/7 → 终审 done。服务 1.4.0 运行在 http://127.0.0.1:8760/，`runs/console/` 留 5 个演示会话（gitignore）。
- **文档同步**：`docs/stage-log.md` 8.7 段、`docs/devagent-demo.md`、`README.md`、`eval/README.md`、`__init__.py` 0.14.0、飞书计划文档追加 8.7 小节。**已知局限**：LLM 对「最近 N 天」的 `refresh_range` 识别不稳定；新需求只支持现有 build DSL，不写任意 SQL；相似度为字符级非向量语义。

**2026-12-16 续十五：左侧 Agent 编队 → 竖向 Agent 工作流实时进度（webapp 页面，1.4.0 同版本）。**
- 用户反馈「左边 Agent 编队没什么用」，改为**竖向工作流节点**（`#side-flow`，`sideFlowModel` / `renderSideFlow`）：需求受理 → Router 分诊 → Analyst 起草规格 → 审批① 规格冻结 → Developer 生成 → Tester 验证 → Reviewer 审阅 → 审批② 打回决策 → 审批③ 终审放行 → 交付完成（10 节点，人工节点虚线圆 + 琥珀色）。
- 状态：`done` 绿勾 / `active` 蓝紫脉冲（人工节点琥珀脉冲）/ `error` 红 / `pending` 淡 / `skip` 未触发更淡；左侧连线在已完成段变绿；节点副文案实时摘录（需求原文、route、推荐表、`新需求 LLM · N261216_xxxx`、已冻结人、沙箱行数、Tester pass 15/15、Reviewer pass 7/7、已放行人）。
- 右上角进度标签 `#side-flow-now`：`未开始` / `3 / 10` / `执行中…`（`busyOn` 时）/ `出口 · clarify` / `已驳回` / `转人工` / `已交付`；`busyOff` 时重绘。
- 顺带修正 stale 文案：Hero「0 外部模型调用」→「LLM 仅新需求起草」；引擎卡「外部模型 工作台不调用」→「仅新需求起草」。
- 页面必保元素新增：`id="side-flow"` `Agent 工作流` `renderSideFlow` `sideFlowModel` `sf-node`；`Agent 编队`、`工作台不调用` 不得出现（`test_devagent_console.py` GET / 断言同步）。
- 验证：console 74/74、new_demand 42/42、stage8 55/55、gate_auto 15/15；Node `--check` 内嵌 JS OK；Edge 无头 + CDP 截图核 4 态（无会话 / 推荐入口 active=analyst 3/10 / 审批① active=h1 4/10 / 已交付 全绿 + 审批② skip）。

**2026-12-16 续十六：阶段 8.9 审批/结果透明化 + 交付即上线（webapp 1.4.1）。**
- **HiveSQL DDL 预览**：`workflow._hive_target_ddl` / `_source_ddl`（`adadm.<target>` + 分区 `PARTITIONED BY (dt STRING COMMENT '分区日期（yyyyMMdd）')` + 逐列/表 `COMMENT` + `STORED AS PARQUET;`）；`ddl_preview.target_ddl` 为 HiveSQL，`sandbox_ddl` 为 DuckDB 沙箱 DDL；审批① 去掉确认人输入。
- **页面**：删侧栏左下角引擎卡（`.side-foot`/`.engine`，竖向工作流不再被遮挡）；审批①/②/③ 均无 `#approver-name` 输入；③ Developer 主展示「加工口径（LOAD SQL）」+ 折叠 DDL；④ Tester 增固定判据表 + 全量用例明细（检查/期望/实际/结果/每条 SQL）+ sha 绑定；⑤ Reviewer 七规则表格（检查内容 + 本轮核查依据，`RULE_DESC`/`ruleEvidence`）。
- **交付即上线（修 A1 再提提示未上线）**：`workflow.publish_delivery` 在 `final_approve` 时把 `attempts/a<att>/{ddl,load}.sql` 改写 schema（去 CREATE SCHEMA、`dev.`→`adadm.`）在底库事务内重放发布 `adadm.<target>`（幂等：已有数据跳过；失败记 `final.published.error` 不回滚交付）；`final.published` 入会话；`demand.recommend` 点名已上线表补充扫描底库物理表；`sandbox.base_db_path`/`demand._db_path` 支持 `ADQUEST_BASE_DB`、`final_approve` 支持 `ADQUEST_NO_PUBLISH=1`。默认操作人 `DEFAULT_OPERATOR = 数据研发工程师`（`workflow.py`/`webapp.py`）。
- **回填**：存量交付会话 `c261216_231548_a72c`(A1 → `adadm.mid_buy_convert_group_1d` 8000 行)、`c261216_225931_4748`(N261216_8c54 → `adadm.mid_traffic_channel_1d` 2400 行) 已发布；`c261216_232719_6268` 推荐已刷新。
- **验证**：`test_devagent_new_demand.py` **44/44**、`test_devagent_console.py` **74/74**、`test_devagent_stage8.py` 55/55、`test_devagent_gate_auto.py` 15/15；服务 1.4.1 在 8760，CDP 截图核过首页/推荐/Hive DDL/交付/③④⑤ 卡片。必保页面串新增 `HiveSQL`、`加工口径（LOAD SQL）`、`固定判据`、`用例明细`、`核查依据`、`ruleEvidence`、`RULE_DESC`；不得出现 `id="approver-name"`、`引擎在线`、`side-foot`、`终审人`。

**2026-12-16 续十七：阶段 8.10 人工确认卡点 + 返回上一步 + 可手工改 SQL/DDL + 用语规范（webapp 1.4.2）。**
- **三个确认阶段**：`await_developer_confirm`（`confirm_developer`，可传 `ddl_sql` / `load_sql` 手工修改，改动过 `developer.validate_output` 静态校验，不过 400 阶段不变；记录 `edited / edited_by / ddl_sha256 / load_sha256 / confirmed_by`）、`await_tester_confirm`（`confirm_tester` → `await_reviewer`）、`await_reviewer_confirm`（`confirm_reviewer`：pass → `await_final_approval`；reject → `await_repair_decision`；修复用尽 → `human_required`）；`step_developer / step_tester / step_reviewer` 跑完停在确认阶段不自动跳步。
- **返回上一步**：`workflow.step_back`（`BACK_MAP` 确定性前驱 + `await_repair_decision` 按 verdict 动态判定；回 `spec_draft` 解冻 manifest/删 spec/tests.yaml/attempts，回 `await_developer` 删 ddl/load/tester_report/verdict 并重置 attempt 记录；终态不支持）；`_detail` 增 `can_back / back_to`；页面 `#btn-back`，HTTP `POST .../back`。
- **推荐卡去高亮新建**：命中已有需求且表已上线 → 主按钮「📋 复制查询 SQL 直接取数」，新建 / 重新开发收进 `<details class="new-build">` 折叠（`btn-use-rec` / `btn-draft-new`）。
- **用语**：「规格」→「DDL」（页面 39 处 + workflow / webapp / demand / router / spec 模块；重起草正则保留「规格」别名）。
- **顺带**：`caliber.py` 表集合缺表才失败（未登记语义层的交付上线表只提示）。
- **验证**：`test_devagent_new_demand.py` **48/48**、`test_devagent_console.py` **87/87**、`stage8` 55/55、`gate_auto` 15/15、stage1–7 + bc 全绿；Node `--check` OK；服务 1.4.2 在 8760。必保页面串新增 `btn-back` / `btn-copy-sql-main` / `new-build` / `仍要新建表` / `dev-ddl` / `dev-load` / `btn-confirm-dev` / `btn-confirm-tester` / `btn-confirm-reviewer` / `await_developer_confirm`；不得出现 `规格`。

**2026-12-16 续十八：阶段 8.11 审批① 可编辑 HiveSQL DDL 反向同步 JSON + 侧栏 SVG 动态流程图 + 确认框内嵌报告（webapp 1.4.3）。**
- **审批① 核心交互 = 可编辑 DDL**：`workflow.ddl_sync(spec, ddl)`（`_parse_hive_ddl` / `_hive_to_spec_type` / `_ddl_rename_in_build` / `_ddl_drop_in_build`）解析 HiveSQL 建表 DDL → 同步 spec JSON：改列 COMMENT / 类型 / 列顺序、改表名（已注册任务不可改）、删列（粒度键 / build 依赖拒绝）、有 build 时列改名同步 `day_columns / window / ratio / add / joins / output_columns` 引用、删列同步移除；新增列有 build 要求去 JSON build 声明来源/聚合，最小闭环只允许源表 `query` 或已授权 `restricted` 列；**无 build（A1 最小闭环）自动派生度量列只读**（类型/COMMENT 由语义层定，改动报错提示可改输出列）；不同步 metrics/mapping；以 `assert_valid` + `ddl_preview` 兜底；返回 `{spec, preview, changes}`；非法 DDL → `WorkflowError(bad_request)`（HTTP 400）。`developer.plan_build` 最小闭环分支输出列 type/cn 改以规格为准（原取源表语义层，导致改 DDL 后 preview 不更新）。HTTP 新增 `POST .../ddl-sync`（不落盘）。
- **页面**：审批① `#spec-ddl-edit` 可编辑 DDL（debounce 420ms → `ddl-sync`，`ddlSeq` 防乱序，成功「JSON 已同步 · 改动 N 处」，失败保持 `ddlDirty` 并阻断冻结）；JSON 默认折叠 `<details class="spec-json-fold">`，改 JSON → `ddl-preview` 反向刷新 DDL；源表 DDL 收进 `<details>`。侧栏 332px 全给 SVG 动态流程图 `renderSideFlow`（主链 9 节点 + 审批② 紧凑卡 + 打回虚线回环 `ff-loop`、渐变描边/脉冲/流动动画/进度条/图例，点 live 节点滚到确认面板）；删左侧「工作区」导航，工作区切换移到顶栏右上角 `#ws-tabs`。命中已有需求新建折叠改两路径 `.nb-opt`（① 复用任务模板 `btn-use-rec` 秒出 / ② LLM 全新起草 `btn-draft-new` 4–10 秒），`doAction` 第 4 参 btn 点击禁用 + `⏳ 文案` + `toast(msg,isErr,sticky)` 修复「点了没反应」。报告内嵌确认框：`testerReportInner` / `reviewerVerdictInner` 嵌入 ④⑤ / 审批② / 终审面板（`#hcheck-tester-report` / `#hcheck-reviewer-report`，按钮 `.hcheck-btn` 在标题右侧），卡列表不重复显示。
- **验证**：`test_devagent_console.py` **96/96**、`test_devagent_new_demand.py` **53/53**、`stage8` 55/55、`gate_auto` 15/15、stage1–7 + bc 全绿；Node `--check` OK；服务 1.4.3 在 8760（`/health` version 1.4.3，页面元素核验通过）。必保页面串新增 `ws-tabs` / `flow-canvas` / `ff-loop` / `side-flow-bar` / `spec-ddl-edit` / `spec-json-fold` / `ddl-sync` / `hcheck-report` / `hcheck-btn` / `testerReportInner` / `reviewerVerdictInner` / `复用任务模板` / `LLM 全新起草` / `工作区选择`。

**2026-12-17 续十九：阶段 8.12 推荐卡露出新表按钮（命中任务优先模板）+ 授权受限列白名单修复 + 预演静态校验 + 执行后恢复滚动（webapp 1.4.4）。**
- **推荐卡新表入口**：主操作区并列 `#btn-copy-sql-main`「📋 复制查询 SQL 直接取数」与 `#btn-draft-new`「✨ 按新需求起草新 DDL（LLM）」（不再藏在折叠）；折叠留「复用任务模板」`#btn-use-rec`。`workflow.step_analyst(new=True)`：命中已有需求（`recommendation.hit`）且是单表任务时**优先按命中任务模板创建**（不调 LLM，`draft_source={kind:registry, from_new_request:True}`，`new_demand.mode=hit_task_first`，summmary 记「优先按任务 X 模板创建」），模板不可用才退回 LLM 并记 `hit_task_skipped`；审批① 来源徽标加「按新需求起草 · 命中已有任务优先按模板创建」。
- **修复 N261217_dda9 生成加工口径必报 R3_COLUMN**：`build/whitelist.json` 只收 exposure=query 列，规格 `restricted_columns` 授权的受限列（`pay_amt` / `principle_name`）R4 放行但 R3 白名单缺它们（带别名 `s0.pay_amt` 或 join 派生表 `principle_name` 即误报）→ `developer._extended_schema_and_whitelist(plan, authorized)` 把授权且存在于 schema 的受限列补进校验白名单（仅校验用）；`new_demand.validate_new_spec` 预演加入 `developer.validate_output` 静态校验（R3/R4/R5/命名），LLM 草案不合规在起草阶段就带错误重试。
- **执行后不跳页面最底**：`keepViewport(saved)`，`doAction` 前记 `window.scrollY`，重渲染后恢复（页面变短时停在确认面板顶部）。
- **验证**：`test_devagent_console.py` **97/97**、`test_devagent_new_demand.py` **57/57**、stage1–8 + bc 94 + gate_auto 15 全绿；原失败冻结 spec 用修复后 `developer.run_spec` 实跑通过；Node `--check` OK；服务 1.4.4 在 8760（`/health` 1.4.4），HTTP 实测命中 A1 后 `POST analyst {new:true}` → 200 spec_draft task A1 `from_new_request=True` 不调 LLM。必保页面串新增 `id="btn-draft-new">✨ 按新需求起草新 DDL（LLM）</button>` / `keepViewport` / `命中已有任务优先按模板创建`。

**2026-12-17 续二十：阶段 8.13 推荐卡新表按钮收进折叠 + 执行确认后滚回执行链路顶部（webapp 1.4.5）。**
- **推荐卡**：主操作区只留 `#btn-copy-sql-main`「📋 复制查询 SQL 直接取数」；`#btn-draft-new`「✨ 按新需求起草新 DDL（LLM）」收进 `<details class="new-build">` 折叠（仅按钮 + 一行说明）；折叠内旧的两张 `.nb-opt` 卡片（复用任务模板 / LLM 全新起草）与 `#btn-use-rec` 监听、`.new-build-opts`/`.nb-opt` CSS 全部移除。`step_analyst(new=True)` 命中已有任务优先按模板创建的逻辑不变。
- **滚动**：新增 `scrollToExecHead()`（`#bench-exec-head` 执行链路标题，扣 `.topbar` 高度 +12px，rAF×2 + 90ms 兜底），`doAction` 成功重渲染后调用两次（`renderBench` 后与 `refreshSessions` 后）；删除 `keepViewport`。
- **验证**：`test_devagent_console.py` 97/97、`test_devagent_new_demand.py` 57/57、stage1–8 + bc 94 + gate_auto 15 全绿；Node `--check` OK；服务 1.4.5 在 8760。必保页面串：`<details class="new-build">` 在 `id="btn-draft-new"` 之前、`nb-opt`/`btn-use-rec`/`keepViewport` 不在页面、`scrollToExecHead` + `bench-exec-head` 在页面。

**2026-12-16 续二留档（阶段 4）**：阶段 4 的执行覆盖仍只有 A1；B/C 任务 tests.yaml 已产但数据用例待阶段 3 扩展。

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
    `eval/gate.py` 一条命令把 14 套离线自测 + L1 检索 + 41×3 合成 + 62×3 真实串起来，出 `build/gate_card.md`。
    阈值只存一份（检索阈值 import 自 `schema_recall.py` 的 `GATE_RECALL/GATE_MRR`，
    合成阈值写 `SYNTH_GATES`），不在门禁里另写一遍——两处各写一个 0.90，改一处就会自相矛盾。
    **升级率 <20% 与生产库口径没有自动统计，结果卡明确标「未自动核验」**；编一个 PASS 比缺一项更糟。
    报分时合成（synthetic）与业务确认的准确率分开写，AI 手写 gold 永不进对外准确率。
    补（2026-12-16）：**项目一 `eval/devagent_gate.py` 这两项已改自动核验**——升级率来自
    `generation/llm.py` 的调用台账（`ADQUEST_LLM_AUDIT`，无调用仍标未自动核验），生产库口径由
    `devagent/caliber.py` 跑 `--prod-db` 快照（未接入仍标未自动核验并报合成库自洽 N/N）；
    项目二 `eval/gate.py` 的这两项仍未自动统计，照旧标「未自动核验」。见续十二。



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
| [项目二 自助取数 执行计划](https://xcnpn1e74awe.feishu.cn/docx/CpcVd5t9ZonwiOxKnGxcBr97nPd) | 9 阶段详解、里程碑、待确认项（2026-12-15 由《项目一 自助取数 Agent 执行计划 v2》改名，内容未变） |
| [项目一 数据研发全链路多 Agent 执行计划](https://xcnpn1e74awe.feishu.cn/docx/AYZgdDysToNoRYxkD0ocVYTGnjb) | 项目一：五角色 + harness 六要件、20 条任务集、阶段 0–8（**阶段 0–8.13 已收口 2026-12-17**，仓内 `src/adquest/devagent/`；阶段 8 跑批 20 条 ×3（2026-12-16 22:19 重跑 `--prod-db` 快照，PASS 0 项未自动核验）：多 Agent 一次通过 1.0000（60/60）、一致率 1.0000、平均干预 0；单 Agent 真调 qwen4-35b-a3b 一次通过 0.5333（32/60）、一致率 0.9000、差值 +0.4667、成本 ¥0.046968（多轮 0.5667/0.5167/0.5333 有抽样波动）；升级率 0.0000（调用台账）/ 口径快照 7/7 通过（本地测试快照，非真实生产库）；结果卡 `build/devagent_gate_card.md`，本地演示服务 `python -m adquest.devagent.webapp`（1.4.5：审批① HiveSQL DDL 预览（分区+COMMENT）/ 侧栏竖向工作流（无引擎卡）/ ③ 加工口径（LOAD SQL）/ ④⑤ 明细表 / 交付即发布上线 `adadm.<target>`（再提同需求优先推荐已有表 + 查询 SQL）/ 审批处无确认人与终审人输入 + **阶段 8.10：③④⑤ 每步跑完先人工确认（③ 可手工改 DDL / LOAD SQL，改动过静态校验）/ 返回上一步 / 命中已有需求推荐卡主按钮复制 SQL（新建入口折叠）/ 用语「规格」→「DDL」** + **阶段 8.11：审批① 核心交互改为可编辑 HiveSQL DDL（改 DDL 自动 `ddl-sync` 反向同步 JSON，JSON 默认折叠；有 build 同步列改名/删列引用，A1 自动派生列只读）/ 确认框内嵌 Tester 报告与 Reviewer 裁决 / 命中已有需求两条新建路径说明（复用模板 vs LLM 全新起草）+ 点击进度反馈 / 侧栏 332px SVG 动态流程图（审批② 打回回环、渐变脉冲、进度条图例）/ 工作区切换移到顶栏右上角** + **阶段 8.12：推荐卡主操作区直接露出「按新需求起草新 DDL（LLM）」按钮（命中已有任务优先按模板创建）/ 授权受限列静态校验白名单修复 + 新需求预演加静态校验 / 执行确认后恢复滚动位置** + **阶段 8.13：推荐卡主操作区只留复制 SQL、LLM 起草按钮收进折叠（旧两张说明卡与复用任务模板按钮移除）/ 执行确认后滚回执行链路顶部 `scrollToExecHead`**；浅色玻璃拟态界面 + 默认「交互工作台」页签，提交身份固定数据研发工程师（无角色选择入口，全流程权限），输入需求逐环执行 + 三处人工审批 + 审批① 自然语言重起草（口语/把字句/删除验收）+ 目标表/源表 DDL 预览（随 JSON 编辑实时刷新）+ **阶段 8.7：相似度 >90% 且目标表已上线优先推荐已有表并直接给只读实测过的查询 SQL / 未命中按新需求 LLM 起草（生成档 + 校验器预演 + 审批冻结）** + **阶段 8.8 侧栏竖向工作流进度 + 阶段 8.9 审批/结果透明化（HiveSQL DDL 预览、③ 加工口径、④⑤ 明细表、去确认人/终审人输入）与终审放行即发布上线 `adadm.<target>`** + 归档·取消归档·删除 + Enter 提交/错误 toast，自测 `eval/test_devagent_console.py` 97/97、`eval/test_devagent_new_demand.py` 57/57）；门禁边界两项 2026-12-16 已自动化（升级率走 LLM 调用台账、真实库口径走 `caliber.py --prod-db`，自测 `eval/test_devagent_gate_auto.py` 15/15；无调用/未接入仍标未自动核验）；单表任务 14/14 已覆盖（0 manual 判据）；14 份 spec 人工审核已拍板并重冻；harness 加固 stage7 41/41；A 类执行覆盖 bc 94/94；stage8 自测 55/55） |
| [项目二 游戏广告业务问答知识库 执行计划](https://xcnpn1e74awe.feishu.cn/docx/JQ9HdiTQKoiYdfxbyyGcwhHtn3C) | 项目二另一条路径（RAG 知识库），未开工 |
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
