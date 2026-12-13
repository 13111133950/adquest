# 方言约定：Hive / Spark SQL ↔ DuckDB

> 一句话：**DuckDB 只是本地可执行引擎，不是本项目的 SQL 标准。对外交付的 SQL 一律以 Hive 方言书写，本地执行前用 sqlglot 自动转写。**
>
> 状态：**2026-12-13 已确认**（`dt` 8 位分区 + 时间边界由代码算），两项作为项目纪律锁定，后续阶段不再讨论。

## 一、为什么不定"DuckDB 标准"

| 做法 | 问题 |
|---|---|
| 只写 DuckDB SQL | 面试官/评审一看就问"你在 Hive 上跑过吗"；`QUALIFY`、`::` 这类写法生产上直接报错 |
| 只写 Hive SQL 不验证 | 没法证明 SQL 真能跑，评测的"执行准确率"就是纸面数字 |
| 手工维护两套 | 必然漂移，改一处忘一处，最后本地能跑生产跑不了 |

所以采用第三条路：**单一来源（DuckDB 可执行）+ 自动派生（Hive 生产 DDL）+ 转译执行（SQL）**，每一步都能被脚本验证。

## 二、库名与表名（2026-12-13 定）

| 项 | 约定 | 理由 |
|---|---|---|
| 库 | **`adadm`**（项目名） | 数仓要能按项目隔离；DuckDB `CREATE SCHEMA` / Hive `CREATE DATABASE` 一一对应 |
| 表名 | **不带项目前缀**，只按层：`mid_*_1d` / `adm_*_ds` / `dim_*_df` | 项目名已经落在库里，再重复一遍前缀是冗余 |
| 引用 | **一律全限定 `adadm.<表名>`** | 不依赖当前库/搜索路径，同一份 SQL 两边表现一致 |

守卫：`scripts/check_naming.py` —— DDL / Hive / 物理库 / 语义层四处必须对齐；旧前缀残留、漏写库名、表名层前缀非法，任一即 fail。
`--selftest` 故意破坏 4 类（表名写回旧前缀 / Hive 缺 CREATE DATABASE / 语义层带库名 / 源码残留），全部被拦下。

## 三、四条硬约定

### 1. 分区字段统一 `dt`，类型 string，格式 **8 位 `yyyyMMdd`**

- **多天数据放在同一张表里，靠 `dt` 区分分区**，不做物理分表。当前事实表各 200 个分区（20260527 ~ 20261212），单日 120 行。
- Hive 侧：`PARTITIONED BY (dt string)`，`dt` 不出现在列清单里（物理上落成 `dt=20261212/` 目录）。
- DuckDB 侧：`dt VARCHAR`，作为普通列——因为它没有分区目录概念，但**语义与写法完全一致**。

两边查询写法一模一样：

```sql
where dt = '20261212'
where dt between '20261206' and '20261212'
```

8 位定长字符串按字典序比较等价于按日期比较，这是本项目最省事的一点——**不用任何日期函数就能做时间过滤**。

### 2. `dt` 只做字符串比较，**不做日期运算**；时间边界由代码算

```sql
-- ✅ 规范：代码算好 30 天前的日期，作为字面量传入
where dt >= '20261112'

-- ❌ 反例 1：格式串了（带横线）——不报错，直接返回空结果
where dt between '2026-11-12' and '2026-12-12'

-- ❌ 反例 2：在 dt 上套日期函数——8 位格式下 date_sub/date_format 都不可靠
where dt >= date_format(date_sub('20261212', 30), 'yyyyMMdd')
```

这两类错误最危险的地方是**不抛异常**，查询"成功"但数字是空的或错的。所以规则必须前置到生成侧：模型只输出 `{{start_dt}}` 占位，日期由 Python 算：

```python
start = (date(2026, 12, 12) - timedelta(days=30)).strftime("%Y%m%d")  # 20261112
```

这也是可审计性问题：时间边界进了日志，可断言、可回放，不会因为模型口算日期而漂。

### 3. 只用双引擎共有子集，单边写法一律禁

| 禁用 | 原因 | 替代 |
|---|---|---|
| `QUALIFY` | DuckDB 专有，Hive 无 | 子查询 + `row_number()` |
| `LATERAL VIEW explode` | Hive 专有，DuckDB 无 | 预展开成维表，或 `unnest()` |
| `::` 强转 | PG/DuckDB 语法 | `CAST(x AS type)` |
| `nvl()` | Oracle 写法 | `coalesce()` |
| `date_sub` / `date_format` 作用于 `dt` | 8 位格式下语义不稳 | 边界由代码算，SQL 只拿字面量 |

### 4. 金额一律 `decimal(18,2)`，比率现算不落列

聚合后金额不转 float，避免 0.01 级误差在多表 join 后放大；`ctr`/`roi`/`cpa` 一律用分子分母各自取窗口值现算（对应列命名规范第 2 条）。

## 四、差异对照表（写 SQL 时照着避坑）

| 项 | Hive / Spark SQL | DuckDB | 本项目写法 |
|---|---|---|---|
| 字符串 | `string` | `VARCHAR` | DDL 各自派生，SQL 层无感 |
| 整数 | `bigint` / `int` | `BIGINT` / `INTEGER` | 同上 |
| 金额 | `decimal(18,2)` | `DECIMAL(18,2)` | 同上 |
| 分区 | `PARTITIONED BY (dt string)`，物理目录 | 列内 `dt VARCHAR`，无分区目录 | DDL 派生，SQL 一致 |
| 主键 | 不强制约束 | 支持 `PRIMARY KEY` | 只在 DuckDB 版保留 |
| 建表 | `CREATE TABLE IF NOT EXISTS` | 同 | 派生时统一 |
| 日期减法 | `date_sub(d, n)` | `d - INTERVAL n DAY` | **不用**，边界由代码算 |
| 日期格式化 | `date_format(d,'yyyyMMdd')` | `strftime(d,'%Y%m%d')` | **不用**，同上 |
| 整数除法 | `int/int` → double | 同 | 无需处理 |
| 取整 | `round(x, 2)` | 同 | 直接用 |
| 空值排序 | 升序时 NULL 在前 | 默认 NULL 在后 | 显式写 `NULLS LAST` |
| 字符串拼接 | `concat(a,b)` / `\|\|` | 同 | 直接用 |
| 装载 | `INSERT OVERWRITE ... PARTITION(dt=...)` | `COPY ... (format csv, header true)` | 只在脚本层 |
| 注释 | 列 `COMMENT`、表 `COMMENT` | `COMMENT ON TABLE` | DDL 派生 |

## 五、验证入口

```bash
python scripts/gen_hive_ddl.py    # 从 schema.sql 派生 schema_hive.sql（22 张表 / 15 张分区表）
python scripts/check_dialect.py   # 6 条 SQL 在 Hive 解析 + DuckDB 执行双跑，附 1 条反例
python scripts/check_naming.py    # 库名 adadm + 表名 mid_/adm_/dim_ 守卫，附 4 类破坏自测
```

`check_dialect.py` 当前结果：**7 / 7 通过**。6 条正向用例都带结果断言（不是"能执行"就算过）：

| 用例 | 断言 |
|---|---|
| 单表聚合 + 分区等值 | 返回 5 个委托人 |
| 分区区间过滤 | 7 日消耗 > 0 |
| 多表关联 | 4 个行业，join 无丢失 |
| 窗口宽表 | 总消耗 ÷ 日均 **恒等于 30.0** |
| 归因窗口行转列 | 180d LTV 全大于 7d |
| 时间边界由代码算 | 31 天 = **3720 行**（120 行/天） |

反例：用 `'2026-11-12'` 过滤 8 位 `dt` → **0 行**（不报错，静默空结果）。

## 六、这条约定在简历/面试里怎么说

> 「语义层与 SQL 生成统一以 Hive/Spark SQL 为第一方言，本地用 DuckDB 做可执行验证，两者经 sqlglot 转译，并配 6 条跨引擎回归用例（含结果断言）；分区统一 `dt` 8 位字符串模拟数仓分区，把时间边界计算收在代码侧，避免模型口算日期与隐式类型转换。」

比"我用 DuckDB 做了个 NL2SQL demo"高一个层次——因为说的不是工具，是**口径纪律**。
