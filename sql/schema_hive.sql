-- ============================================================
-- 游戏广告域 行业数据集市 DDL（Hive / Spark SQL 生产版）
-- 本文件由 scripts/gen_hive_ddl.py 从 sql/schema.sql 自动派生，请勿手改。
-- 库（项目名）：adadm；表名按层区分 mid_* / adm_* / dim_*，不带项目前缀。
-- 分区：事实表按 dt（string, 8 位 yyyyMMdd）分区；维表不分区。
-- 数据全部为合成数据，不含任何真实业务数据。
-- ============================================================

CREATE DATABASE IF NOT EXISTS adadm;

CREATE TABLE IF NOT EXISTS adadm.dim_industry_df (
    industry_id     int,
    industry_name   string
);

CREATE TABLE IF NOT EXISTS adadm.dim_principle_df (
    principle_id    string,   -- 委托人（广告主）
    principle_name  string,
    industry_id     int,
    principal_type  string,               -- 直客 / 代理
    contract_start  date,
    contract_end    date
);

CREATE TABLE IF NOT EXISTS adadm.dim_game_df (
    game_id         string,
    game_name       string,
    game_type       string,               -- IAA / IAP
    principle_id    string
);

CREATE TABLE IF NOT EXISTS adadm.dim_ad_pos_df (
    ad_pos_id       string,   -- 广告位 / 媒体位
    ad_pos_name     string,
    game_id         string,
    pos_type        string                -- 开屏 / 激励视频 / 插屏 / Banner
);

CREATE TABLE IF NOT EXISTS adadm.dim_group_df (
    group_id        string,   -- 投放单元
    group_name      string,
    principle_id    string,
    parent_unit_id  string,               -- 父子单元：父
    status          string
);

CREATE TABLE IF NOT EXISTS adadm.dim_ad_df (
    ad_id           string,   -- 游戏创意
    ad_name         string,
    group_id        string,
    principle_id    string,
    ad_type         string,               -- 视频 / 图片 / 原生
    status          string
);

CREATE TABLE IF NOT EXISTS adadm.dim_policy_df (
    policy_id       string,
    policy_name     string,
    industry_id     int,
    settle_cycle    string,               -- 季度 / 月度
    status          string,
    effect_start    date,
    effect_end      date
);

CREATE TABLE IF NOT EXISTS adadm.mid_game_1d (
    industry_id     int,
    principle_id    string,
    ad_cost         decimal(18,2),
    ad_expo_cnt     bigint,
    ad_clk_cnt      bigint,
    activate_cnt    bigint,
    media_revenue   decimal(18,2),
    ltv_total       decimal(18,2),
    revisit_uv      bigint,
    base_cost       decimal(18,2)
)
PARTITIONED BY (dt string)
STORED AS PARQUET
TBLPROPERTIES ('parquet.compression'='snappy')
COMMENT '游戏行业分析大宽表：所有应用层共用的通用中间层';

CREATE TABLE IF NOT EXISTS adadm.mid_buy_convert_1d (
    principle_id    string,
    group_id        string,
    ad_id           string,
    parent_unit_id  string,
    child_unit_id   string,
    ad_cost         decimal(18,2),
    ad_expo_cnt     bigint,
    ad_clk_cnt      bigint,
    activate_cnt    bigint,
    pay_cnt         bigint,
    pay_amt         decimal(18,2)
)
PARTITIONED BY (dt string)
STORED AS PARQUET
TBLPROPERTIES ('parquet.compression'='snappy');

CREATE TABLE IF NOT EXISTS adadm.mid_media_monetize_1d (
    game_id         string,
    ad_pos_id       string,
    media_expo_cnt  bigint,    -- 变现侧曝光（广告位被请求/曝光次数），与买量侧 ad_expo_cnt 不是同一个量
    ad_show_cnt     bigint,
    show_uv         bigint,
    media_revenue   decimal(18,2)
)
PARTITIONED BY (dt string)
STORED AS PARQUET
TBLPROPERTIES ('parquet.compression'='snappy');

CREATE TABLE IF NOT EXISTS adadm.mid_attrib_1d (
    principle_id    string,
    group_id        string,
    ad_id           string,
    attrib_type     string,   -- 点击 / 曝光 / 自然
    attrib_window   string,   -- 1d / 24h / 3d / 7d / 30d / 90d / 180d
    attrib_activate_cnt bigint,
    attrib_pay_cnt  bigint,
    attrib_pay_amt  decimal(18,2)
)
PARTITIONED BY (dt string)
STORED AS PARQUET
TBLPROPERTIES ('parquet.compression'='snappy');

CREATE TABLE IF NOT EXISTS adadm.mid_ltv_1d (
    principle_id    string,
    game_id         string,
    game_type       string,   -- IAA / IAP
    attrib_window   string,
    ltv_amt         decimal(18,2),
    pay_uv          bigint
)
PARTITIONED BY (dt string)
STORED AS PARQUET
TBLPROPERTIES ('parquet.compression'='snappy');

CREATE TABLE IF NOT EXISTS adadm.mid_revisit_1d (
    game_id         string,
    revisit_src     string,   -- 联动 / 广告 / 桌面快捷方式
    revisit_uv      bigint,
    revisit_cnt     bigint
)
PARTITIONED BY (dt string)
STORED AS PARQUET
TBLPROPERTIES ('parquet.compression'='snappy');

CREATE TABLE IF NOT EXISTS adadm.mid_traffic_1d (
    game_id         string,
    channel         string,
    dau             bigint,
    new_uv          bigint,
    active_uv       bigint,
    pay_uv          bigint
)
PARTITIONED BY (dt string)
STORED AS PARQUET
TBLPROPERTIES ('parquet.compression'='snappy');

CREATE TABLE IF NOT EXISTS adadm.mid_policy_base_1d (
    policy_id       string,
    policy_object_id string,
    principle_id    string,
    base_cost       decimal(18,2),
    base_revenue    decimal(18,2),
    base_share_amt  decimal(18,2)
)
PARTITIONED BY (dt string)
STORED AS PARQUET
TBLPROPERTIES ('parquet.compression'='snappy');

CREATE TABLE IF NOT EXISTS adadm.mid_settle_detail_1d (
    policy_id       string,
    settle_id       string,
    principle_id    string,
    settle_amt      decimal(18,2),
    expect_amt      decimal(18,2),
    diff_amt        decimal(18,2)
)
PARTITIONED BY (dt string)
STORED AS PARQUET
TBLPROPERTIES ('parquet.compression'='snappy');

CREATE TABLE IF NOT EXISTS adadm.mid_user_tag_1d (
    user_id         string,
    tag_type        string,   -- 广告染色 / 人群包
    tag_value       string,
    expire_date     date
)
PARTITIONED BY (dt string)
STORED AS PARQUET
TBLPROPERTIES ('parquet.compression'='snappy');

CREATE TABLE IF NOT EXISTS adadm.adm_custom_disclose_ds (
    principle_id    string,
    industry_id     int,
    -- 观察族：消耗
    ad_cost_1d      decimal(18,2),
    ad_cost_7d      decimal(18,2),
    ad_cost_30d     decimal(18,2),
    ad_cost_90d     decimal(18,2),
    ad_cost_180d    decimal(18,2),
    ad_cost_7d_avg  decimal(18,2),
    ad_cost_30d_avg decimal(18,2),
    -- 归因族：LTV（IAA）
    ltv_iaa_1d      decimal(18,2),
    ltv_iaa_24h     decimal(18,2),
    ltv_iaa_3d      decimal(18,2),
    ltv_iaa_7d      decimal(18,2),
    ltv_iaa_30d     decimal(18,2),
    ltv_iaa_90d     decimal(18,2),
    ltv_iaa_180d    decimal(18,2),
    -- 归因族：LTV（IAP）
    ltv_iap_1d      decimal(18,2),
    ltv_iap_24h     decimal(18,2),
    ltv_iap_3d      decimal(18,2),
    ltv_iap_7d      decimal(18,2),
    ltv_iap_30d     decimal(18,2),
    ltv_iap_90d     decimal(18,2),
    ltv_iap_180d    decimal(18,2),
    -- 归因族：LTV（合计）
    ltv_total_1d    decimal(18,2),
    ltv_total_24h   decimal(18,2),
    ltv_total_3d    decimal(18,2),
    ltv_total_7d    decimal(18,2),
    ltv_total_30d   decimal(18,2),
    ltv_total_90d   decimal(18,2),
    ltv_total_180d  decimal(18,2),
    -- 归因族：ROI（买变比 = 变现 LTV / 买量消耗）
    roi_1d          decimal(18,4),
    roi_24h         decimal(18,4),
    roi_3d          decimal(18,4),
    roi_7d          decimal(18,4),
    roi_30d         decimal(18,4),
    roi_90d         decimal(18,4),
    roi_180d        decimal(18,4)
)
PARTITIONED BY (dt string)
STORED AS PARQUET
TBLPROPERTIES ('parquet.compression'='snappy')
COMMENT '对客披露宽表，粒度：委托人 × 日期';

CREATE TABLE IF NOT EXISTS adadm.adm_buy_attrib_summary_ds (
    industry_id     int,
    ad_pos_id       string,
    principle_id    string,
    ad_cost_1d      decimal(18,2),
    ad_cost_7d      decimal(18,2),
    ad_cost_30d     decimal(18,2),
    activate_cnt_1d bigint,
    activate_cnt_7d bigint,
    attrib_rate_1d  decimal(18,4),
    attrib_rate_7d  decimal(18,4),
    pay_cnt_7d      bigint,
    pay_rate_7d     decimal(18,4)
)
PARTITIONED BY (dt string)
STORED AS PARQUET
TBLPROPERTIES ('parquet.compression'='snappy');

CREATE TABLE IF NOT EXISTS adadm.adm_policy_settle_ds (
    policy_id       string,
    industry_id     int,
    settle_cycle    string,
    settle_amt      decimal(18,2),
    base_amt        decimal(18,2),
    policy_ratio    decimal(18,4),
    achieve_rate    decimal(18,4),
    payout_cnt      bigint
)
PARTITIONED BY (dt string)
STORED AS PARQUET
TBLPROPERTIES ('parquet.compression'='snappy');

CREATE TABLE IF NOT EXISTS adadm.adm_policy_factor_ds (
    policy_id       string,
    factor_code     string,
    factor_value    decimal(18,4),
    effect_start    date,
    effect_end      date,
    version         string
)
PARTITIONED BY (dt string)
STORED AS PARQUET
TBLPROPERTIES ('parquet.compression'='snappy');

CREATE TABLE IF NOT EXISTS adadm.adm_algo_feature_ds (
    user_id         string,
    ad_pos_id       string,
    time_win        string,
    feat_cost_7d    decimal(18,4),
    feat_expo_7d    bigint,
    feat_clk_7d     bigint,
    label_activate  int
)
PARTITIONED BY (dt string)
STORED AS PARQUET
TBLPROPERTIES ('parquet.compression'='snappy');

CREATE TABLE IF NOT EXISTS adadm.mid_buy_convert_group_1d (
    group_id             string,
    principle_id         string,
    ad_cost              decimal(18,2),
    ad_expo_cnt          bigint,
    ad_clk_cnt           bigint,
    activate_cnt         bigint,
    pay_cnt              bigint,
    pay_amt              decimal(18,2)
)
PARTITIONED BY (dt string)
STORED AS PARQUET
TBLPROPERTIES ('parquet.compression'='snappy');
