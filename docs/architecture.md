# 架构总览

> 本文回答两个问题：**这套东西由哪些部件组成、它们怎么连起来**；以及**产物都落在磁盘哪里**。
> 与 README 的分工：README 讲「为什么这么做」（定位与取舍），本文讲「实际长什么样」。
> 状态标记带日期，`⬜` 表示尚未实现——不要读到一段文档就当成既成事实。

最后核对：**2026-12-13**。

---

## 一、三层结构

| 层 | 解决什么 | 关键约束 | 落地位置 |
|---|---|---|---|
| **语义层（资产）** | 业务口径、粒度、窗口、枚举、权限，变成机器可读 | DDL 与语义层单一来源派生，改一处必须处处一致 | `semantic/*.yaml` → `build/schema.json` |
| **检索层（找得到）** | 一句口语 → Top-K 候选单元（字段 / 指标） | 换 embedding 必须全量重建；pii 与未暴露表**连索引都不进** | `build/retrieval_index.json`、`build/vectors_*.json` |
| **运行时层（算得对）** | 候选 → 受控 SQL → 校验 → 执行 → 自证 / 拒答 | 方言以 Hive 为第一公民；时间边界由代码算，不交给模型 | `src/adquest/`（待建） |
| **评测层（可复现）** | 把「我觉得还行」变成分数与门禁 | 出题、裁判必须与生成侧异族；结果集比对优先于 LLM 判分 | `eval/`（阶段 6 扩充） |

一句话：**语义层是唯一真相，检索层决定模型能看见什么，运行时层决定模型能写出什么，评测层决定我们敢不敢信。**

---

## 二、构建期：三路产物，同源派生

```mermaid
flowchart TB
    A["表与字段定义<br/>semantic/tables.yaml"] --> L["语义层加载器<br/>semantic/loader.py"]
    B["指标口径定义<br/>semantic/metrics.yaml"] --> L
    C["建表语句<br/>sql/schema.sql"] --> L
    L -->|"一致校验后产出"| S["运行时唯一真相<br/>build/schema.json"]
    S --> H["Hive DDL 派生器<br/>scripts/gen_hive_ddl.py<br/>→ sql/schema_hive.sql"]
    H --> V["跨引擎回归<br/>scripts/check_dialect.py<br/>7 条断言"]
    S --> I["检索索引构建器<br/>index/build_index.py<br/>→ 201 单元 · 68 KB"]
    S --> E["向量索引构建器<br/>index/build_vectors.py<br/>→ 201×1024 · 2.64 MB"]
    S --> W["可查 / 禁查清单<br/>build/whitelist.json<br/>163 可查 · 5 PII"]
```

**为什么三路都从 `schema.json` 出发**：如果检索直接读 yaml、DDL 直接读 yaml、白名单再读一遍，就会出现「检索用的文本没经过校验」的漏洞——语义层里写错一个字段名，索引照建、检索照召回，错误一路流到 SQL。所以 `build_units()` 只认 `schema.json`，它是校验后的产物。

**DDL 是产物不是源**：`sql/schema_hive.sql` 由 `gen_hive_ddl.py` 从 `build/schema.json` 生成，反向由 `check_dialect.py` 在两种引擎上各跑一遍同一份语义断言。手改 Hive DDL 会被回归打回。

---

## 三、运行期：一条查询走完的七步、四道闸

```mermaid
flowchart LR
    Q["业务一句话"] --> R["① 语义检索<br/>检索层 retrieval/<br/>Top-5 单元 · 已实现"]
    R --> P["② 提示词组装<br/>静态摘要在最前<br/>保前缀缓存 · 阶段 3"]
    P --> G["③ 受控生成<br/>Qwen4-35B-A3B<br/>阶段 3"]
    G --> C["④ 静态校验<br/>白名单 / 方言 / 时间边界<br/>阶段 4"]
    C -->|"不通过"| F["⑤ 自修复<br/>回填错误重试 ≤2 轮<br/>阶段 4"]
    F --> G
    C -->|"通过"| X["⑥ 双引擎执行<br/>sqlglot 转 DuckDB<br/>阶段 4"]
    X --> Z["⑦ 结果自证 / 拒答<br/>口径说明 + 扫描行数<br/>阶段 5"]
    Z --> ANS["答案卡<br/>数字 + 用了哪版口径<br/>阶段 5"]
```

**为什么闸门必须是代码**：模型输出是概率性的，能确定性拦住错误的只有代码。七步里只有 ②③ 依赖模型，其余全是确定性逻辑——这就是「换更强的模型」替代不了任何一道闸的原因。

- **① 语义检索**：已实现，`0.991 / 0.929`（Recall@5 / MRR）。
- **④ 静态校验**：`build/whitelist.json`（163 可查字段）与 `denylist.json` 是**生成侧的地板**，宁可拒答不可瞎写。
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
│   ├── tables.yaml         #   22 表 184 字段，含 granularity、exposure、enum
│   ├── metrics.yaml        #   30 指标，含 expr、family、windows、aliases、formal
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

```mermaid
flowchart LR
    T["题库<br/>eval/queries.yaml<br/>真实 ≥60%"] --> RUN["跑全链路<br/>生成 → 校验 → 执行"]
    RUN --> CMP["结果集比对<br/>硬判分优先"]
    RUN --> Q{"该不该反问"}
    CMP --> J["语义等价兜底<br/>LLM 双裁换序<br/>kappa ≥ 0.6"]
    Q --> J
    J --> S["分数<br/>eval/schema_recall.py<br/>准确率 / 拒答率 / 幻觉率"]
    S --> GATE{"过门禁"}
    GATE -->|"否"| BLOCK["阻断合并<br/>回归门禁"]
    GATE -->|"是"| OK["记录基线"]
```

**关键点**：分数必须能反驳自己。`--selftest` 式的反向验证要在评测里也做一遍——用一批已知错误的 SQL 喂进裁判，如果裁判把它们全判对，说明裁判本身坏了，此时所有分数作废。这在阶段 6 实现。

---

## 七、尚未落地、但架构里留了位置的部件

| 部件 | 预留在哪 | 何时做 |
|---|---|---|
| 槽位约束（维度词占位，解决「排名前十的游戏」召回维度被挤出） | 检索层 → 生成层之间 | 阶段 3 |
| 提示词前缀缓存（静态 schema 摘要在前，命中 0.02 元/百万） | 运行期 ② | 阶段 3 |
| 自修复循环（错误信息回填，≤2 轮） | 运行期 ⑤→③ | 阶段 4 |
| 结果卡（口径 + 扫描行数 + 是否估算） | 运行期 ⑦ | 阶段 5 |
| 拒答策略（pii / 未暴露表 / 无对应指标） | 运行期 ⑦ | 阶段 5 |
| 升级审批（Qwen4-Max 需人工确认） | 运行期 ③ 之外的独立入口 | 阶段 3 一并做 |
| 服务化界面（只露业务视角，不露 SQL） | 最外层 | 阶段 7 |

---

## 八、四条贯穿全链的硬约束

1. **时间边界由代码算**。`dt` 是 8 位字符串，多天同表，靠字典序定序。「最近 7 天」在代码里算成 `yyyyMMdd` 再拼进 SQL，绝不交给模型口算——模型算日期会错，而且错得很像对的。
2. **单一来源派生**。DDL、索引、白名单全从 `build/schema.json` 出。任何「这里也有一份」都是未来的不一致。
3. **不确定的就不给**。`pii` 字段不进索引、不进 prompt；未暴露表连「存在」都不让模型知道；算不出来就拒答并给出最接近的两个候选。**能算数、不点名。**
4. **升级档必须问人**（用户 2026-12-13 定的红线）。调 Qwen4-Max **不得静默、不得自动兜底**，必须先拿到明确确认；未获确认时的行为是**拒答并说明「该问题需要更强模型，待确认」**，而不是换个模型硬答。
   注意这条不是成本控制——真原因是**贵模型会把错误藏起来**：一个本该被静态校验拦下的问题，在 Max 手里可能「看起来跑通了」，于是校验闭环的意义被绕过。
   落点：`config/models.yaml` 的 `policies.escalation_requires_user_approval` 与 `roles.sql_generation.escalate.requires_approval`，由 `scripts/check_models.py` 断言（漏了即 FAIL，反向自测 6/6）。
