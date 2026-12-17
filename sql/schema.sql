-- ============================================================
-- 游戏广告域 行业数据集市 DDL（DuckDB）
-- 库（项目名）：adadm；表名不带项目前缀，按层区分 mid_ / adm_ / dim_
-- 规范 v3：中间层 mid_*_1d，应用层 adm_*_ds，维表 dim_*_df
-- 分区：dt VARCHAR，8 位 yyyyMMdd（如 20261212），多天数据同表、按 dt 区分
-- 方言：本文件为 DuckDB 可执行版；Hive 版由 scripts/gen_hive_ddl.py 派生
-- 列窗口：_1d 当日；_7d/_30d/_90d/_180d 为近 N 天汇总（不加 _sum）；
--         _7d_avg 等为日均；ltv_*/roi_* 为归因族，窗口 _1d/_24h/_3d/_7d/_30d/_90d/_180d
-- 数据全部为合成数据，不含任何真实业务数据。
-- ============================================================

CREATE SCHEMA IF NOT EXISTS adadm;   -- 库名即项目名；Hive 侧对应 CREATE DATABASE

-- ---------- 维表 7 张（不分区） ----------
CREATE OR REPLACE TABLE adadm.dim_industry_df (
    industry_id     INTEGER PRIMARY KEY,
    industry_name   VARCHAR
);

CREATE OR REPLACE TABLE adadm.dim_principle_df (
    principle_id    VARCHAR PRIMARY KEY,   -- 委托人（广告主）
    principle_name  VARCHAR,
    industry_id     INTEGER,
    principal_type  VARCHAR,               -- 直客 / 代理
    contract_start  DATE,
    contract_end    DATE
);

CREATE OR REPLACE TABLE adadm.dim_game_df (
    game_id         VARCHAR PRIMARY KEY,
    game_name       VARCHAR,
    game_type       VARCHAR,               -- IAA / IAP
    principle_id    VARCHAR
);

CREATE OR REPLACE TABLE adadm.dim_ad_pos_df (
    ad_pos_id       VARCHAR PRIMARY KEY,   -- 广告位 / 媒体位
    ad_pos_name     VARCHAR,
    game_id         VARCHAR,
    pos_type        VARCHAR                -- 开屏 / 激励视频 / 插屏 / Banner
);

CREATE OR REPLACE TABLE adadm.dim_group_df (
    group_id        VARCHAR PRIMARY KEY,   -- 投放单元
    group_name      VARCHAR,
    principle_id    VARCHAR,
    parent_unit_id  VARCHAR,               -- 父子单元：父
    status          VARCHAR
);

CREATE OR REPLACE TABLE adadm.dim_ad_df (
    ad_id           VARCHAR PRIMARY KEY,   -- 游戏创意
    ad_name         VARCHAR,
    group_id        VARCHAR,
    principle_id    VARCHAR,
    ad_type         VARCHAR,               -- 视频 / 图片 / 原生
    status          VARCHAR
);

CREATE OR REPLACE TABLE adadm.dim_policy_df (
    policy_id       VARCHAR PRIMARY KEY,
    policy_name     VARCHAR,
    industry_id     INTEGER,
    settle_cycle    VARCHAR,               -- 季度 / 月度
    status          VARCHAR,
    effect_start    DATE,
    effect_end      DATE
);

-- ---------- 中间层 10 张（mid_*_1d，单日粒度，按 dt 分区） ----------
CREATE OR REPLACE TABLE adadm.mid_game_1d (
    dt              VARCHAR,   -- 分区字段 yyyyMMdd
    industry_id     INTEGER,
    principle_id    VARCHAR,
    ad_cost         DECIMAL(18,2),
    ad_expo_cnt     BIGINT,
    ad_clk_cnt      BIGINT,
    activate_cnt    BIGINT,
    media_revenue   DECIMAL(18,2),
    ltv_total       DECIMAL(18,2),
    revisit_uv      BIGINT,
    base_cost       DECIMAL(18,2)
);
COMMENT ON TABLE adadm.mid_game_1d IS '游戏行业分析大宽表：所有应用层共用的通用中间层';

CREATE OR REPLACE TABLE adadm.mid_buy_convert_1d (
    dt              VARCHAR,   -- 分区字段 yyyyMMdd
    principle_id    VARCHAR,
    group_id        VARCHAR,
    ad_id           VARCHAR,
    parent_unit_id  VARCHAR,
    child_unit_id   VARCHAR,
    ad_cost         DECIMAL(18,2),
    ad_expo_cnt     BIGINT,
    ad_clk_cnt      BIGINT,
    activate_cnt    BIGINT,
    pay_cnt         BIGINT,
    pay_amt         DECIMAL(18,2)
);

CREATE OR REPLACE TABLE adadm.mid_media_monetize_1d (
    dt              VARCHAR,   -- 分区字段 yyyyMMdd
    game_id         VARCHAR,
    ad_pos_id       VARCHAR,
    media_expo_cnt  BIGINT,    -- 变现侧曝光（广告位被请求/曝光次数），与买量侧 ad_expo_cnt 不是同一个量
    ad_show_cnt     BIGINT,
    show_uv         BIGINT,
    media_revenue   DECIMAL(18,2)
);

CREATE OR REPLACE TABLE adadm.mid_attrib_1d (
    dt              VARCHAR,   -- 分区字段 yyyyMMdd
    principle_id    VARCHAR,
    group_id        VARCHAR,
    ad_id           VARCHAR,
    attrib_type     VARCHAR,   -- 点击 / 曝光 / 自然
    attrib_window   VARCHAR,   -- 1d / 24h / 3d / 7d / 30d / 90d / 180d
    attrib_activate_cnt BIGINT,
    attrib_pay_cnt  BIGINT,
    attrib_pay_amt  DECIMAL(18,2)
);

CREATE OR REPLACE TABLE adadm.mid_ltv_1d (
    dt              VARCHAR,   -- 分区字段 yyyyMMdd
    principle_id    VARCHAR,
    game_id         VARCHAR,
    game_type       VARCHAR,   -- IAA / IAP
    attrib_window   VARCHAR,
    ltv_amt         DECIMAL(18,2),
    pay_uv          BIGINT
);

CREATE OR REPLACE TABLE adadm.mid_revisit_1d (
    dt              VARCHAR,   -- 分区字段 yyyyMMdd
    game_id         VARCHAR,
    revisit_src     VARCHAR,   -- 联动 / 广告 / 桌面快捷方式
    revisit_uv      BIGINT,
    revisit_cnt     BIGINT
);

CREATE OR REPLACE TABLE adadm.mid_traffic_1d (
    dt              VARCHAR,   -- 分区字段 yyyyMMdd
    game_id         VARCHAR,
    channel         VARCHAR,
    dau             BIGINT,
    new_uv          BIGINT,
    active_uv       BIGINT,
    pay_uv          BIGINT
);

CREATE OR REPLACE TABLE adadm.mid_policy_base_1d (
    dt              VARCHAR,   -- 分区字段 yyyyMMdd
    policy_id       VARCHAR,
    policy_object_id VARCHAR,
    principle_id    VARCHAR,
    base_cost       DECIMAL(18,2),
    base_revenue    DECIMAL(18,2),
    base_share_amt  DECIMAL(18,2)
);

CREATE OR REPLACE TABLE adadm.mid_settle_detail_1d (
    dt              VARCHAR,   -- 分区字段 yyyyMMdd
    policy_id       VARCHAR,
    settle_id       VARCHAR,
    principle_id    VARCHAR,
    settle_amt      DECIMAL(18,2),
    expect_amt      DECIMAL(18,2),
    diff_amt        DECIMAL(18,2)
);

CREATE OR REPLACE TABLE adadm.mid_user_tag_1d (
    dt              VARCHAR,   -- 分区字段 yyyyMMdd
    user_id         VARCHAR,
    tag_type        VARCHAR,   -- 广告染色 / 人群包
    tag_value       VARCHAR,
    expire_date     DATE
);

-- ---------- 应用层 5 张（adm_*_ds，当日 + 近 N 天多周期宽表） ----------
CREATE OR REPLACE TABLE adadm.adm_custom_disclose_ds (
    dt              VARCHAR,   -- 分区字段 yyyyMMdd
    principle_id    VARCHAR,
    industry_id     INTEGER,
    -- 观察族：消耗
    ad_cost_1d      DECIMAL(18,2),
    ad_cost_7d      DECIMAL(18,2),
    ad_cost_30d     DECIMAL(18,2),
    ad_cost_90d     DECIMAL(18,2),
    ad_cost_180d    DECIMAL(18,2),
    ad_cost_7d_avg  DECIMAL(18,2),
    ad_cost_30d_avg DECIMAL(18,2),
    -- 归因族：LTV（IAA）
    ltv_iaa_1d      DECIMAL(18,2),
    ltv_iaa_24h     DECIMAL(18,2),
    ltv_iaa_3d      DECIMAL(18,2),
    ltv_iaa_7d      DECIMAL(18,2),
    ltv_iaa_30d     DECIMAL(18,2),
    ltv_iaa_90d     DECIMAL(18,2),
    ltv_iaa_180d    DECIMAL(18,2),
    -- 归因族：LTV（IAP）
    ltv_iap_1d      DECIMAL(18,2),
    ltv_iap_24h     DECIMAL(18,2),
    ltv_iap_3d      DECIMAL(18,2),
    ltv_iap_7d      DECIMAL(18,2),
    ltv_iap_30d     DECIMAL(18,2),
    ltv_iap_90d     DECIMAL(18,2),
    ltv_iap_180d    DECIMAL(18,2),
    -- 归因族：LTV（合计）
    ltv_total_1d    DECIMAL(18,2),
    ltv_total_24h   DECIMAL(18,2),
    ltv_total_3d    DECIMAL(18,2),
    ltv_total_7d    DECIMAL(18,2),
    ltv_total_30d   DECIMAL(18,2),
    ltv_total_90d   DECIMAL(18,2),
    ltv_total_180d  DECIMAL(18,2),
    -- 归因族：ROI（买变比 = 变现 LTV / 买量消耗）
    roi_1d          DECIMAL(18,4),
    roi_24h         DECIMAL(18,4),
    roi_3d          DECIMAL(18,4),
    roi_7d          DECIMAL(18,4),
    roi_30d         DECIMAL(18,4),
    roi_90d         DECIMAL(18,4),
    roi_180d        DECIMAL(18,4)
);
COMMENT ON TABLE adadm.adm_custom_disclose_ds IS '对客披露宽表，粒度：委托人 × 日期';

CREATE OR REPLACE TABLE adadm.adm_buy_attrib_summary_ds (
    dt              VARCHAR,   -- 分区字段 yyyyMMdd
    industry_id     INTEGER,
    ad_pos_id       VARCHAR,
    principle_id    VARCHAR,
    ad_cost_1d      DECIMAL(18,2),
    ad_cost_7d      DECIMAL(18,2),
    ad_cost_30d     DECIMAL(18,2),
    activate_cnt_1d BIGINT,
    activate_cnt_7d BIGINT,
    attrib_rate_1d  DECIMAL(18,4),
    attrib_rate_7d  DECIMAL(18,4),
    pay_cnt_7d      BIGINT,
    pay_rate_7d     DECIMAL(18,4)
);

CREATE OR REPLACE TABLE adadm.adm_policy_settle_ds (
    dt              VARCHAR,   -- 分区字段 yyyyMMdd
    policy_id       VARCHAR,
    industry_id     INTEGER,
    settle_cycle    VARCHAR,
    settle_amt      DECIMAL(18,2),
    base_amt        DECIMAL(18,2),
    policy_ratio    DECIMAL(18,4),
    achieve_rate    DECIMAL(18,4),
    payout_cnt      BIGINT
);

CREATE OR REPLACE TABLE adadm.adm_policy_factor_ds (
    dt              VARCHAR,   -- 分区字段 yyyyMMdd
    policy_id       VARCHAR,
    factor_code     VARCHAR,
    factor_value    DECIMAL(18,4),
    effect_start    DATE,
    effect_end      DATE,
    version         VARCHAR
);

CREATE OR REPLACE TABLE adadm.adm_algo_feature_ds (
    dt              VARCHAR,   -- 分区字段 yyyyMMdd
    user_id         VARCHAR,
    ad_pos_id       VARCHAR,
    time_win        VARCHAR,
    feat_cost_7d    DECIMAL(18,4),
    feat_expo_7d    BIGINT,
    feat_clk_7d     BIGINT,
    label_activate  INTEGER
);

CREATE OR REPLACE TABLE adadm.mid_buy_convert_group_1d (
    group_id             VARCHAR,
    dt                   VARCHAR,
    principle_id         VARCHAR,
    ad_cost              DECIMAL(18,2),
    ad_expo_cnt          BIGINT,
    ad_clk_cnt           BIGINT,
    activate_cnt         BIGINT,
    pay_cnt              BIGINT,
    pay_amt              DECIMAL(18,2)
);
