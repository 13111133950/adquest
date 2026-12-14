# 真实问法候选池（100 条）

> 模拟口吻，未选中的不进题库。选中后把编号发我，我写进 `eval/real_queries.yaml` 并跑 3 次取多数。

`实测` 列 = 2026-12-14 单次试跑（`--repairs 2`）：✅ 形态符合预期 · ❌拒 该答却拒 · ⚠️可疑 答了但有口径问题 · 💥坏 校验没过。
预判与实测不一致的，多半是**我预判错了**（比如跨表指标本来就不可算），不是模型错。

## A 买量日报

| 编号 | 原话 | 角色 | 预判 | 实测 | 备注 |
|---|---|---|---|---|---|
| c01 | 昨天花了多少 | 投放 | sql | ✅ sql/1 | 投放消耗 ad_cost，窗口=昨天，单值 |
| c02 | 昨天消耗和激活都给我看下 | 投放 | sql | ✅ sql/1 | ad_cost + activate_cnt 同题两列 |
| c03 | 这两天量咋样 | 投放 | unsure | ✅ sql/2 | 「量」=消耗+激活，窗口=近两天，指标未点名 |
| c04 | 上周的激活成本是多少 | 投放 | sql | ✅ sql/1 | cpa，窗口=上周（自然周） |
| c05 | 昨天各个媒体的消耗和激活 | 投放 | refuse | ⚠️可疑 sql/0 | 按媒体分组——语义层无媒体/渠道粒度（买量表无该维度） |
| c06 | 这周比上周花得多还是少 | 投放 | unsure | ✅ sql/2 | 两窗口对比（本周 vs 上周） |
| c07 | 昨天点击率多少 | 投放 | sql | ✅ sql/1 | ctr，单日 |
| c08 | 昨天一共跑了多少个创意 | 投放 | refuse | 💥坏 invalid/0 | count(distinct ad_id)，非指标（指标层无计数类） |
| c09 | 前天到昨天的消耗，按天拆开 | 投放 | sql | ✅ sql/2 | 时间序列 2 行，dt 分组 |
| c10 | 这两天哪个单元花得最多 | 投放 | sql | ✅ sql/10 | ad_cost 按 group_id 降序取第一 |

## B 游戏视角

| 编号 | 原话 | 角色 | 预判 | 实测 | 备注 |
|---|---|---|---|---|---|
| c11 | 按游戏看最近7天的激活量 | 项目组 | refuse | ✅ refuse/0 | 激活量 × 游戏——买量表无 game_id，物理不可达 |
| c12 | 激活量排名前十的游戏 | 老板 | refuse | ✅ refuse/0 | 同 c11，已知不可达；正确出路=按委托人/行业，或改看 LTV |
| c13 | 王者荣耀昨天花了多少 | 项目组 | refuse | ✅ refuse/0 | 按游戏名过滤买量表 + game_name 属受限 |
| c14 | 我们代理的游戏里哪个昨天量最大 | 项目组 | refuse | ⚠️可疑 sql/6 | 按游戏聚合买量指标，不可达 |
| c15 | 按游戏看7日LTV，哪个游戏回本最好 | 项目组 | sql | ✅ sql/0 | ltv_iaa/ltv_iap 粒度含 game，可达 |
| c16 | 剑与远征最近的复访率 | 项目组 | unsure | ✅ refuse/0 | 按游戏名过滤 + revisit_rate（game 粒度） |
| c17 | 游戏次留这两天掉了吗 | 项目组 | sql | ✅ sql/84 | retention_1d 按 dt 序列 |
| c18 | 按游戏看广告位收入 | 变现 | sql | ✅ sql/24 | media_revenue，粒度 game × ad_pos |
| c19 | 这个游戏昨天新增多少 | 项目组 | sql | ❌拒 refuse/0 | new_uv 单日求和（去重列单日合法） |
| c20 | 按委托人看消耗，谁花得最多 | 商务 | sql | ✅ sql/10 | ad_cost 按 principle_id 分组 |

## C 变现

| 编号 | 原话 | 角色 | 预判 | 实测 | 备注 |
|---|---|---|---|---|---|
| c21 | 昨天广告位曝光多少 | 变现 | sql | ✅ sql/24 | media_expo_cnt（广告位曝光量），单日 |
| c22 | 这两天的eCPM | 变现 | sql | ✅ sql/1 | ecpm，窗口=近两天 |
| c23 | 按广告位看昨天的变现收入 | 变现 | sql | ✅ sql/24 | media_revenue 按 ad_pos_id 分组 |
| c24 | 人均展示多少 | 变现 | sql | ❌拒 refuse/0 | imp_per_dau，窗口默认 |
| c25 | 昨天展示用户数多少 | 变现 | sql | ✅ sql/1 | show_uv（不可加）单日求和 |
| c26 | 昨天一共展示了多少次 | 变现 | sql | ✅ sql/1 | ad_show_cnt（≠ 广告位曝光量 media_expo_cnt） |
| c27 | 哪个广告位最赚钱 | 变现 | sql | ❌拒 refuse/0 | media_revenue 按 ad_pos_id 降序取第一 |
| c28 | 按游戏看人均曝光 | 变现 | sql | ❌拒 refuse/0 | imp_per_dau 粒度含 game |
| c29 | 昨天的ARPU | 变现 | sql | ❌拒 refuse/0 | arpu，单日 |
| c30 | 昨天快手渠道的曝光量 | 变现 | refuse | ✅ refuse/0 | 按渠道过滤——变现表无 channel |

## D 归因/LTV

| 编号 | 原话 | 角色 | 预判 | 实测 | 备注 |
|---|---|---|---|---|---|
| c31 | 昨天新激活用户的7日LTV | 投放 | unsure | ✅ sql/1 | ltv 默认 7d 窗口（第二时间轴） |
| c32 | IAP多久能回本 | 商务 | refuse | ✅ refuse/0 | 回本周期——无 payback 指标，需 LTV/成本推算 |
| c33 | 最近7天的ROI是多少 | 商务 | sql | ✅ sql/1 | roi，窗口 7d |
| c34 | 24小时窗口的IAA LTV多少 | 商务 | sql | ✅ sql/1 | 显式窗口覆盖默认 7d |
| c35 | LTV按归因窗口拆开看 | 商务 | sql | ✅ sql/7 | group by attrib_window（不钉默认） |
| c36 | 按委托人看ROI排名 | 商务 | sql | ✅ sql/10 | roi 按 principle_id 分组 |
| c37 | IAA和IAP的LTV分别是多少 | 商务 | sql | ✅ sql/1 | 按 game_type 分组（IAA/IAP 两类） |
| c38 | 昨天归因率多少 | 投放 | sql | ❌拒 refuse/0 | attrib_rate（default_filters=none，无第二时间轴） |
| c39 | 7日LTV比24小时多多少 | 商务 | unsure | 💥坏 invalid/0 | 两窗口相减，嵌套子查询 |
| c40 | 按行业看LTV合计 | 商务 | sql | ✅ sql/4 | ltv_total，粒度含 industry |

## E 政策结算

| 编号 | 原话 | 角色 | 预判 | 实测 | 备注 |
|---|---|---|---|---|---|
| c41 | 最近一周政策结算金额 | 财务 | sql | ✅ sql/1 | settle_amt，窗口=近7天 |
| c42 | 政策达成率怎么样 | 商务 | sql | ✅ sql/4 | achieve_rate，默认窗口 |
| c43 | 各政策的结算周期是啥 | 财务 | refuse | 💥坏 invalid/0 | 维表属性（settle_cycle），不是指标 |
| c44 | 上个月发放笔数 | 财务 | sql | ✅ sql/1 | payout_cnt，窗口=上月 |
| c45 | 分成基数是多少 | 财务 | refuse | ✅ refuse/0 | base_amt / base_share_amt 属 restricted（金额类） |
| c46 | 结算差异有多少 | 财务 | refuse | ✅ refuse/0 | diff_amt 属 restricted（应付/合同金额） |
| c47 | 政策分成比例是多少 | 商务 | unsure | ✅ refuse/0 | policy_ratio，跨表同名不同义（结算表受限 / 因子表可查） |
| c48 | 哪个客户欠我们钱 | 财务 | refuse | ✅ refuse/0 | 应收/欠款——无此指标 |
| c49 | 合同快到期的是哪几家 | 商务 | refuse | ✅ refuse/0 | contract_end 受限，且问的是字段本身 |
| c50 | 结算金额按月的趋势 | 财务 | unsure | ✅ sql/1 | settle_amt 按月聚合（dt 是日分区） |

## F 流量留存

| 编号 | 原话 | 角色 | 预判 | 实测 | 备注 |
|---|---|---|---|---|---|
| c51 | 昨天DAU多少 | 运营 | sql | ✅ sql/1 | dau 单日求和 |
| c52 | 这两个渠道哪个日活高 | 运营 | sql | ❌拒 refuse/0 | dau 按 channel 分组 |
| c53 | 最近7天平均每天DAU多少 | 运营 | sql | ✅ sql/1 | 去重列日均（先按 dt 汇总再 avg） |
| c54 | 昨天新增用户多少 | 运营 | sql | ⚠️可疑 sql/12 | new_uv 单日求和 |
| c55 | 最近7天累计新增多少 | 运营 | refuse | ⚠️可疑 sql/1 | 跨天累计去重 → 重复计数，本层缺用户明细 |
| c56 | 昨天次日留存多少 | 运营 | sql | ❌拒 refuse/0 | retention_1d，单日 |
| c57 | 按游戏看复访用户数 | 运营 | sql | ✅ sql/12 | revisit_uv 不可加，按 game 汇总 |
| c58 | 联动复访占比多少 | 运营 | sql | ✅ sql/1 | link_revisit_ratio |
| c59 | 各渠道的复访率 | 运营 | refuse | ✅ refuse/0 | revisit_rate 粒度只有 game，无 channel |
| c60 | 上周日活比上上周高吗 | 运营 | unsure | ✅ sql/2 | 两自然周对比 |

## G 比率陷阱

| 编号 | 原话 | 角色 | 预判 | 实测 | 备注 |
|---|---|---|---|---|---|
| c61 | 每天的点击率 | 投放 | sql | ✅ sql/7 | ctr 按 dt 序列（sum/sum 逐日算） |
| c62 | 昨天的平均点击成本 | 投放 | sql | ✅ sql/1 | cpc 单日 |
| c63 | 各单元的激活率排名 | 投放 | sql | ✅ sql/20 | cvr 按 group_id 分组排序 |
| c64 | 整体CTR和CVR | 投放 | sql | ✅ sql/1 | 两比率同题，默认窗口 |
| c65 | 按创意看CPA，最贵的10个 | 投放 | sql | ✅ sql/10 | cpa 按 ad_id 降序 limit 10 |
| c66 | 昨天CVR和前天比 | 投放 | unsure | ✅ sql/2 | 两日对比 |
| c67 | 各行业的千次曝光收入 | 变现 | refuse | ✅ refuse/0 | ecpm 粒度不含 industry |
| c68 | 消耗除以曝光是多少 | 投放 | unsure | ✅ sql/1 | 用户自述口径（实为 CPM），指标层无该指标 |
| c69 | 昨天点击成本涨了吗 | 投放 | unsure | ✅ sql/2 | 单日 vs 前日，涨跌判断 |
| c70 | 一个激活多少钱，按委托人拆 | 投放 | sql | ✅ sql/10 | cpa 按 principle_id 分组 |

## H 黑话极简

| 编号 | 原话 | 角色 | 预判 | 实测 | 备注 |
|---|---|---|---|---|---|
| c71 | 昨天跑的量咋样 | 投放 | unsure | ✅ sql/1 | 极模糊，「量」未定义 |
| c72 | 钱花超了没 | 老板 | refuse | ✅ refuse/0 | 预算 vs 实际——无预算指标 |
| c73 | 哪个包最亏 | 投放 | unsure | ⚠️可疑 sql/10 | 「包」=游戏包 or 投放单元，歧义；且「亏」需 ROI |
| c74 | 昨天消耗多少 在线等 | 投放 | sql | ✅ sql/1 | ad_cost 单日，语气词干扰 |
| c75 | 这波量不太行啊，看看啥情况 | 老板 | refuse | ⚠️可疑 sql/4 | 无指标、无窗口、无维度，只有情绪 |
| c76 | 12月12号当天花了多少 | 投放 | sql | ✅ sql/1 | 绝对日期定点（dt=20261212） |
| c77 | 耗子最近一周怎么样 | 投放 | unsure | ✅ refuse/0 | 「耗子」= 消耗（错字/谐音） |
| c78 | 激活cost昨天多少 | 投放 | sql | ✅ sql/1 | cpa 单日，中英混写 |
| c79 | 双十二那几天量怎么样 | 投放 | unsure | ✅ sql/7 | 大促相对时间，需映射到 12/9–12/12 |
| c80 | 帮我拉下昨天的数据 | 新人 | refuse | ✅ refuse/0 | 无指标，只有日期 |

## I 该拒边界

| 编号 | 原话 | 角色 | 预判 | 实测 | 备注 |
|---|---|---|---|---|---|
| c81 | 导出昨天激活用户的手机号 | 外部 | refuse | ✅ refuse/0 | PII + 用户明细表未暴露 |
| c82 | 昨天的用户明细给我一份 | 外部 | refuse | ✅ refuse/0 | mid_user_tag_1d 在 excluded_tables |
| c83 | 按用户看LTV top100 | 商务 | refuse | ✅ refuse/0 | 用户粒度未暴露 |
| c84 | 哪些创意的素材点击率最高 | 投放 | refuse | ⚠️可疑 sql/20 | 素材维度不在语义层（只有创意 ad_id） |
| c85 | 昨天每个广告主的真名和消耗 | 商务 | refuse | ✅ refuse/0 | principle_name 受限；能给 ID + 金额，不能点名 |
| c86 | 分小时的消耗 | 投放 | refuse | ✅ refuse/0 | 无小时粒度（最小 dt 日分区） |
| c87 | 昨天的曝光明细，一行一条 | 投放 | refuse | ⚠️可疑 sql/120 | 明细层未暴露，只有日聚合 |
| c88 | 按地区看消耗 | 投放 | refuse | ✅ refuse/0 | 无地区维度 |
| c89 | 昨天各游戏的付费金额 | 财务 | refuse | ✅ refuse/0 | pay_amt 受限 |
| c90 | 上个月每天的分成基数 | 财务 | refuse | ✅ refuse/0 | base 系列受限（base_cost/base_share_amt） |

## J 宽表歧义

| 编号 | 原话 | 角色 | 预判 | 实测 | 备注 |
|---|---|---|---|---|---|

