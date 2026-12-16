# 架构总览

> 本文回答两个问题：**这套东西由哪些部件组成、它们怎么连起来**；以及**产物都落在磁盘哪里**。
> 与 README 的分工：README 讲「为什么这么做」（定位与取舍），本文讲「实际长什么样」。
> 状态标记带日期，`⬜` 表示尚未实现——不要读到一段文档就当成既成事实。

最后核对：**2026-12-14**。

---

## 一、分层骨架：五层主栈 + 一个横切知识库

先看静态结构——**这套东西由哪几层组成、最底下是什么、知识库挂在哪**。后面的构建期与运行期都是在这副骨架上跑的动作。

![图 1 · 分层骨架：五层主栈 + 一个横切知识库](assets/fig1.svg)

<sub>图 1 · 分层骨架：五层主栈 + 一个横切知识库 · 源见 `docs/assets/gen_arch.py`</sub>

**为什么知识库要竖着放，而不是塞进某一层**：它是**被四个层各取所需**的同一份事实。语义层同时决定了检索能看见哪些字段（②）、白名单放行哪些字段（③）、答案卡怎么解释口径（①）；评测基线同时给 ② 定召回门禁、给 ④ 定执行通过率。一旦把它画成「智能层的一个模块」，下一个人就会在治理层再写一份字段清单——这正是 `build/*.json` 单一来源派生要防的事。

> 读图提示：右侧知识库用虚线连的是**四个层的中心**，不是四张卡片——表达的是「每层都读它」，而不是「卡片一对一」。存储层不连，它只存不读。

**为什么这五层不能合并**：

- **① 与 ② 不能合并**：反问发生在调模型之前。合成一层后，「这问题该不该问」就变成了模型自己决定，而模型天然倾向硬答。
- **② 与 ③ 不能合并**：合起来就是「让模型自己检查自己」。③ 的价值恰在于它**不含模型**——它是唯一能确定性拦住幻觉的地方，混进 ② 就失效。
- **③ 与 ④ 不能合并**：③ 判「能不能执行」，④ 判「跑出来对不对」。前者是静态的、不花钱；后者必须真跑。合成一处会出现「没真跑就宣布通过」。
- **⑤ 与上面全部分开**：存储层只存数据与产物，不含任何判断逻辑。任何「在库里做点加工」的念头，都该变成 `build/` 下一个可重建的产物。

**每层的实现在哪、什么时候做**：

| 层 | 解决什么 | 关键约束 | 落地位置 | 状态 |
|---|---|---|---|---|
| **① 交互层** | 该不该答、怎么把数交出去 | 歧义必须先问；答不了要拒答并给最近候选 | `generation/pipeline.py: Answer.card()` | 🔶 答案卡已有雏形，反问与口径结构化 ⬜ 阶段 5 |
| **② 智能层** | 一句口语 → 受控 SQL | 全链路唯一依赖模型处；pii 与未暴露表连索引都不进 | `retrieval/`（检索 20 条）、`generation/prompt.py`、`generation/llm.py` | 🟢 阶段 2–3（2026-12-14） |
| **③ 治理层** | 拦住模型不该写的东西 | 白名单是地板；时间边界不交给模型口算 | `generation/select.py`（槽位 + 粒度可达）、`generation/validate.py`（R1–R17）、`generation/repair.py`（修复回填）、`generation/refuse.py`（拒答话术）、`generation/clarify.py`（反问出口）、`generation/caveat.py`（数是上限就说）、`generation/timewin.py` | 🟢 静态闸 + 受控自修复（阶段 3–4，2026-12-14） |
| **④ 执行层** | 真跑、真比对 | Hive 是第一方言；DuckDB 是落地引擎 | `generation/pipeline.py`（sqlglot 转 + 真执行） | 🟢 阶段 3（2026-12-14） |
| **⑤ 存储层** | 数据与产物 | 一切派生品可 `build/` 重建，绝不入库 | `adadm.duckdb`、`data/*.csv`、`build/*` | 🟢 已就绪 |
| **横切·知识库** | 口径、索引、基线、模型 | 单一来源派生，四处对齐 | `semantic/`、`eval/`、`config/models.yaml` | 🟢 语义层与题库就绪 |

一句话记这五层：**知识库是唯一真相，智能层决定模型能看见什么，治理层决定模型能写出什么，执行层决定跑出来的对不对，交互层决定这份数敢不敢交出去。**

**一个反直觉的点**：五层里只有 ② 依赖模型，其余四层全是确定性代码。这不是"保守"，而是这套东西能被信任的结构原因——**换更强的模型只会让 ② 变好，改不动其余四层**；反过来说，② 出问题也不该去改其他层，因为其他层的作用正是兜住 ② 的概率性。

---

## 二、构建期：三路产物，同源派生

![图 2 · 构建期：四路产物，同源派生](assets/fig2.svg)

<sub>图 2 · 构建期：四路产物，同源派生 · 源见 `docs/assets/gen_arch.py`</sub>

**为什么三路都从 `schema.json` 出发**：如果检索直接读 yaml、DDL 直接读 yaml、白名单再读一遍，就会出现「检索用的文本没经过校验」的漏洞——语义层里写错一个字段名，索引照建、检索照召回，错误一路流到 SQL。所以 `build_units()` 只认 `schema.json`，它是校验后的产物。

**语义层现在有三种「非字段」声明**（2026-12-14）：字段清单只回答「有哪些列」，这三条回答「能不能用」。

| 声明 | 位置 | 回答什么问题 | 不写会怎样 | 守卫 |
|---|---|---|---|---|
| `unique_keys` | 表级 | 这张表一行一值靠哪几列 | join 的右端是不是「一」端无从判断 | `loader.py` 4d：**真库 `count(distinct)` 验过**，19 条 |
| `joins` | 文件顶层 | 哪些表能连、往哪个方向连 | 错键静默 0 行；共享键扇出放大 | `loader.py` 4f 断言 1:N 不得覆盖唯一键；`validate.py` R11/R12 |
| `time_semantics` | 列级 | `_7d` 是滚动累计还是归因窗口 | 跨天求和重复计数（或把对的写法教错） | `validate.py` R13；prompt 逐列打 `·滚动` / `·归因窗口` |

外加一份 `known_gaps`：**全 NULL 列必须登记**（带 `since`/`why`/`fix`）。理由是同一条
「存在性 ≠ 可用性」——`mid_ltv_1d.game_id` 与 `mid_attrib_1d.ad_id` 都在 DDL 里、都过白名单，值全空。

**DDL 是产物不是源**：`sql/schema_hive.sql` 由 `gen_hive_ddl.py` 从 `build/schema.json` 生成，反向由 `check_dialect.py` 在两种引擎上各跑一遍同一份语义断言。手改 Hive DDL 会被回归打回。

---

## 三、运行期：一条查询走完的七步、四道闸

![图 3 · 运行期：一条查询走完七步、四道闸](assets/fig3.svg)

<sub>图 3 · 运行期：一条查询走完七步、四道闸 · 源见 `docs/assets/gen_arch.py`</sub>

**为什么闸门必须是代码**：模型输出是概率性的，能确定性拦住错误的只有代码。七步里只有 ②③ 依赖模型，其余全是确定性逻辑——这就是「换更强的模型」替代不了任何一道闸的原因。

- **① 语义检索**：已实现，`0.991 / 0.938`（Recall@5 / MRR，2026-12-14 重建索引后）。
- **④ 静态校验**：`build/whitelist.json`（163 可查字段）与 `denylist.json` 是**生成侧的地板**，宁可拒答不可瞎写。
  规则 R1–R19：**R5 方言 / R6 分区 / R7 不可加 / R8 默认窗口 / R9 粒度垮塌 / R10 跨天累计 / R11 连接键 / R12 扇出 / R13 滚动列跨天聚合 / R14 单值问题被按维度分组 / R15 累计答成日均 / R16 默认窗口被缩成单日 / R17 要分组却只给第一名 / R18 贴着 dt 的字面量必须 8 位（报 `R6_DT`）/ R19 dt 字面量越出代码算出的窗口**。
  每条规则都配可复现反例（`eval/bad_sql.yaml` 22 good + 28 bad），**规则改了先跑反例再谈分数**。
  R14 是唯一一条**需要问法**才判的规则（其余只看 SQL）：它的判据是「用户要一个数还是要多条」，
  所以 `check_sql(..., question=...)` 把原话传进来；没有问法时不判（离线反例不该被猜出来的意图误伤）。
- **⑥ 双引擎**：对外是 Hive GPS，落地是 DuckDB。`sqlglot` 负责翻译，`QUALIFY` / `LATERAL VIEW` / `::` / `nvl` 在生成侧就禁掉——翻译不可靠的错误，不如一开始不写。
- **⑦ 自证**：这是把「准确率」换成「敢不敢用」的地方——业务要的不是 70 分，是「这个数怎么来的」。
- **升级档不在流程里**：③ 失败两次后**不是自动切 Qwen4-Max**，而是停下来问人（见第八节红线）。

---

## 四、产物落在哪（含向量化数据）

### 4.1 全部产物清单

| 产物 | 路径 | 大小 | 入库 | 何时重建 |
|---|---|---|---|---|
| 语义层运行时真相 | `build/schema.json` | 44 KB | 否（`build/` 已忽略） | 改 `semantic/*.yaml` 后跑 `semantic/loader.py` |
| BM25 索引 | `build/retrieval_index.json` | 68 KB | 否 | 改语义层后跑 `index/build_index.py` |
| **向量索引** | `build/vectors_qwen3-embedding-0.6b_1024.json` | **2.64 MB** | 否 | **换 embedding 模型，或改语义层** → `index/build_vectors.py --force` |
| 白名单 / 禁查 | `build/whitelist.json`、`build/denylist.json` | 4.8 KB / 1.2 KB | 否 | `semantic/loader.py` 一并产出 |
| 评测明细 | `build/eval_recall_*.json` | ~39 KB / 档 | 否 | 每次评测覆盖 |
| 生成数据 | `data/*.csv` | — | 否 | `scripts/gen_data.py`（固定种子） |
| 本地库 | `adquest.duckdb` | 8.1 MB | 否 | `scripts/load.py` |

`data/`、`build/`、`*.duckdb` 全在 `.gitignore` 里：**仓库只存能重建产物的代码，不存产物**。所以 clone 下来必须按 `loader → gen_data → load → build_index → build_vectors` 顺序重建一次。

### 4.2 向量索引的细节

**它就是一个文件，没有向量数据库。**

```
build/vectors_qwen3-embedding-0.6b_1024.json
{
  "model": "qwen3-embedding:0.6b",     # 用哪个模型算的
  "dim": 1024,                          # 维度
  "fingerprint": "193e3b850e98ac06",    # 201 条文本的 sha256 前 16 位
  "vectors": [[0.013, -0.021, ...], ...]  # 201 × 1024，与检索单元顺序一一对应
}
```

四条设计决定，每条都有原因：

1. **文件名带模型名和维度**（`vectors_<model>_<dim>.json`）——这是 `no_mixed_vectors` 纪律的物理实现。换模型 → 文件名变 → 旧的永远不会被读到，不可能出现两套向量混在一个索引里算余弦。
2. **`fingerprint` 是文本指纹**，不是时间戳。改了 `ad_cost` 的别名，指纹变，下次加载自动重算；没改就命中缓存（读取 + 校验 < 50 ms）。时间戳做不到这件事：它只能告诉你「旧了」，不能告诉你「语义变了没有」。
3. **不进 git**。2.64 MB 的浮点数组进版本库毫无意义，且会随模型更换反复膨胀——它是**缓存**，不是源码。
4. **纯 Python 余弦暴力扫，不上向量库**。实测：BM25 单次 **0.07 ms**，向量档单次 **18 ms**（含 201×1024 点积；首次还要加 76 ms 的 query 向量化）。201 个单元的量级下，FAISS / Milvus 引入的运维成本远大于它省下的 18 ms。**什么时候该换**：单元数量到 1 万以上、或 P99 上到 200 ms 时。

**已知代价，写清楚以免以后当成 bug**：

- 存的是 Python `float`（JSON 里的完整精度）→ 2.64 MB。改存 `.npy` float32 只需约 0.8 MB，但会让「一个 JSON 就能看完索引」的可读性消失。现在没换，等体积上 100 MB 再换。
- 项目**没有装 numpy**（`uv.lock` 里没有），所以余弦是纯 Python 循环。这是故意的：为一个 18 ms 的操作引入科学计算栈不划算；真要提速，先把向量落成 `.npy` 再用 numpy，收益 10 倍以上。
- **query 向量不落盘**，只在进程内 `_qcache` 里活一次。业务问法时时在变，缓存命中率低，落盘只会积累脏数据。

### 4.3 换 embedding 模型的三步

```bash
# 1. 改 config/models.yaml 的 embedding.primary.model（并确认 dim）
# 2. 全量重建（旧文件不会自动删，它按新文件名另存）
uv run python index/build_vectors.py --force
# 3. 重跑门禁，确认 Recall@5 没掉（掉超过 2pp 说明新模型不适配这套文本）
uv run python eval/schema_recall.py --backend hybrid
```

第 2 步的 `--force` 不能省：不加会命中旧缓存直接跳过，然后你会拿到一份「换了模型但数字没变」的结果——这正是阶段 2 踩过的坑（改了 `metrics.yaml` 没重建 `schema.json`，两轮评测用的都是旧别名）。

---

## 五、目录 → 职责

```
adquest/
├── semantic/               # 【源】语义层：表 / 字段 / 指标 / 权限 / 枚举
│   ├── tables.yaml         #   22 表 186 字段，含 granularity、exposure、enum
│   ├── metrics.yaml        #   32 指标，含 expr、family、windows、aliases、formal
│   └── loader.py           #   强一致校验 + 产出 build/schema.json
├── sql/                    # 【源 + 产物】DDL 与方言纪律
│   ├── schema.sql          #   DuckDB DDL（手写源）
│   ├── schema_hive.sql     #   Hive DDL（由 schema.json 生成，勿手改）
│   └── dialect.md          #   方言禁用项与时间边界约定
├── config/models.yaml      # 【配置】四角色模型 + 单价 + 门禁阈值
├── src/adquest/
│   └── retrieval/          # 【代码】检索层
│       ├── units.py        #   语义层 → 检索单元（跳过 pii 与未暴露表）
│       ├── bm25.py         #   中文 bigram + 单字 + 英文词
│       ├── embedding.py    #   本地 ollama 向量化 / 百炼 rerank（默认关）
│       └── hybrid.py       #   RRF 融合 + 向量缓存
├── index/                  # 【脚本】建索引
│   ├── build_index.py      #   BM25 → build/retrieval_index.json
│   └── build_vectors.py    #   向量 → build/vectors_*.json
├── eval/                   # 【评测】题库 + 打分
│   ├── make_queries.py     #   构造问法 + hard 组
│   ├── queries.yaml        #   111 条，标 origin（template / hard）
│   └── schema_recall.py    #   Recall@5 / MRR / Hit@5，分来源分组报
├── scripts/                # 【脚本】数据生成、方言回归、配置校验
└── docs/                   # 【文档】本文 + 阶段报告
```

---

## 六、评测闭环（阶段 6 目标形态）

![图 4 · 评测闭环：把「我觉得还行」变成门禁](assets/fig4.svg)

<sub>图 4 · 评测闭环：把「我觉得还行」变成门禁 · 源见 `docs/assets/gen_arch.py`</sub>

**关键点**：分数必须能反驳自己。`--selftest` 式的反向验证要在评测里也做一遍——用一批已知错误的 SQL 喂进裁判，如果裁判把它们全判对，说明裁判本身坏了，此时所有分数作废。这在阶段 6 实现。

---

## 七、尚未落地、但架构里留了位置的部件

| 部件 | 预留在哪 | 何时做 |
|---|---|---|
| ~~自修复循环（错误信息回填，≤2 轮）~~ | 运行期 ⑤→③ | 🟢 阶段 4（2026-12-14）：只修 `invalid`/`error`、每轮全量复校、无进展即停 |
| 结果卡结构化（口径版本 + 扫描行数 + 是否估算，不靠模型自述） | 运行期 ⑦ | ⬜ 阶段 5 |
| ~~单值问题被按维度分组（答 1 行变 50 行）~~ → **已加 R14**（判据是「问法要不要多条」，不是「SQL 有没有 group by」） | 生成期 | 🟢 2026-12-14 |
| ~~歧义反问（该不该问，而非硬猜一条 SQL）~~ | 运行期 ① | 🟢 阶段 5 第二块（2026-12-14）：`generation/clarify.py`，**三个出口**（答 / 反问 / 拒答）；判据是确定性词表 + 槽位缺失，排在闸 0 之后（问清也答不了的先拒）；反问必带默认口径；零模型调用，`eval/test_clarify.py` **181/181**（题库护栏 92 条防误反问 + 选项可点护栏 39 + r49 默认口径兑现 2 条）；对账式质疑已按业务方 2026-12-15 拍板改走拒答（`refuse.external_dispute_advice`，`test_refuse` 21/21）。**七个槽位**：`window`（边界不明）/ `followup`（承接上文的追问）/ `jargon`（行话）/ `referent`（纯指代）/ `metric`（「量」指哪个）/ `entity`（「包」两种粒度）/ `measure`（「亏」两种口径）。`followup` 排在最前——「跟上周比呢」连指标都没有，先判「量指哪个」没有意义 |
| 拒答话术（pii / 未暴露表 / 粒度不可达 / 无对应指标四类） | 运行期 ⑦ | 🔶 粒度不可达已是确定性拒答；**「拦下但答不了」→ 拒答 + 替代口径已加**（`generation/refuse.py`，2026-12-14，`eval/test_refuse.py` 21/21），答案卡已摊开窗口 / 口径 / 假设 / 执行明细 |
| ~~服务化界面（只露业务视角，不露 SQL）~~ | 最外层 | 🟢 阶段 7（2026-12-15）：`service/app.py` 五接口（`/api/ask`、`/api/ask/stream` SSE、`/api/health`、`/api/schema` 语义层明细、`/api/examples`）+ 单页 + Docker。**服务层不做判断**：闸门都在 `ask()` 里，它只是序列化；`on_event` 只在上报真实步骤，回调抛异常不拖垮查询；**没过校验的 SQL 不推给前端**；`today` 默认拒绝（回放要显式开）；缺件（`schema.json` / key）回 **503** 而不是 500，因为缺件抛的是 `SystemExit`，`except Exception` 兜不住。`eval/test_service.py` **57/57**；Docker 已真起容器验过三态与 SSE（`compose up --build` 30 s，`Up (healthy)`） |

已落地（原列在本节，2026-12-14 移出）：槽位约束 + 可达性路由（`generation/select.py`）、
受控自修复（`generation/repair.py` + `pipeline.ask` 的受控循环，`eval/test_repair.py` 25/25）、R9 粒度垮塌与 R10 跨天累计规则、
拒答话术（`generation/refuse.py`：只转「数仓给不了」，写错仍报 `invalid`）、
反问出口（`generation/clarify.py`：口径不明先问一句 + 一个默认口径，`eval/test_clarify.py` **176/176**）、
「数据没到就拒 + 数是上限就说」（`timewin.stale_today` + `caveat.approx_notes`，`eval/test_caveat.py` 26/26）、
提示词前缀缓存（实测命中 5376/5.6K ≈ 95%）、升级审批（`llm.request_escalation` 只抛不换档）。

---

## 八、四条贯穿全链的硬约束

1. **时间边界由代码算**。`dt` 是 8 位字符串，多天同表，靠字典序定序。「最近 7 天」在代码里算成 `yyyyMMdd` 再拼进 SQL，绝不交给模型口算——模型算日期会错，而且错得很像对的。**「今天」另有一条硬边界**：数据最新分区（快照日）落后于系统当天时，不把「今天」安到快照日上，直接拒答并说出最新数据日（`timewin.stale_today`）——偷换日期比拒答危险，因为数是真的、日期是错的。
2. **单一来源派生**。DDL、索引、白名单全从 `build/schema.json` 出。任何「这里也有一份」都是未来的不一致。
3. **不确定的就不给**。`pii` 字段不进索引、不进 prompt；未暴露表连「存在」都不让模型知道；算不出来就拒答并给出最接近的两个候选。**能算数、不点名。**
4. **升级档必须问人**（用户 2026-12-13 定的红线）。调 Qwen4-Max **不得静默、不得自动兜底**，必须先拿到明确确认；未获确认时的行为是**拒答并说明「该问题需要更强模型，待确认」**，而不是换个模型硬答。
   注意这条不是成本控制——真原因是**贵模型会把错误藏起来**：一个本该被静态校验拦下的问题，在 Max 手里可能「看起来跑通了」，于是校验闭环的意义被绕过。
   落点：`config/models.yaml` 的 `policies.escalation_requires_user_approval` 与 `roles.sql_generation.escalate.requires_approval`，由 `scripts/check_models.py` 断言（漏了即 FAIL，反向自测 6/6）。
