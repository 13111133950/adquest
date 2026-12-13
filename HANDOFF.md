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
uv run python semantic/loader.py         # 应全绿
uv run python scripts/test_loader.py     # 应 4/4
uv run python scripts/check_models.py    # 应 PASS
uv run python scripts/check_naming.py    # 应 ✅（库 adadm + mid_/adm_/dim_ 前缀）
```

## 2. 当前进度

已完成：阶段 0（范围与备料）、0.5（分区与方言）、1（语义层 22 表 / 184 字段 / 30 指标）。
**下一步：阶段 2 Schema 检索** —— 先做零模型 BM25 基线测 Recall@5，不要直接接 embedding。
门禁：Recall@5 ≥90%、MRR ≥0.70。rerank 暂不引入（缺口 >10% 再说）。

## 3. 已锁定纪律（不回退）

1. **库（项目名）`adadm`，表名不带项目前缀**：`mid_*_1d` / `adm_*_ds` / `dim_*_df`；SQL 一律全限定 `adadm.<表名>`。由 `check_naming.py` 守卫。
2. `dt` 是 8 位 `yyyyMMdd` 字符串，多天同表、靠 `dt` 分区；不物理分表。
3. 时间边界由**代码**算成 `yyyyMMdd` 再拼 SQL，不交给模型口算。
4. 对外 SQL 以 **Hive/Spark SQL 为第一方言**，本地 sqlglot 转 DuckDB；禁 `QUALIFY` / `LATERAL VIEW` / `::` / `nvl`。
5. DDL 单一来源：`sql/schema.sql` → `gen_hive_ddl.py` → `schema_hive.sql`。**派生文件禁止手改**。
6. 暴露三档 `query / restricted / pii`，规则是"**能算数、不点名**"。
7. 四角色模型不混用；**裁判必须与生成侧异族**（配置在 `config/models.yaml`）。
8. 指标三属性保留：`additive: false` / `cross_table: true` / `formal: false`。
9. 计划类文档不写工时与全职兼职双排期。
10. **提交即推送**：每次改动 commit 后直接 `git push origin main`，不留只在本地；远端 `git@github.com:13111133950/adquest.git`。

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
