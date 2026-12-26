# 数据库更新规则 · 2026-12-22-v1

同一工作区所有国家和店铺共用。按工作区、店铺和订单隔离，不跨店匹配。配置见 [database_update_rules.json](../app/database_update_rules.json)。规则管理显示项目配置、数据库登记与服务加载状态。数据库登记保存在 records_v2 的 database_update_rules，版本相同而内容不同须停止登记。登记完成不能代替运行进程核验。

## 联盟达人订单 platform_affiliate_orders_v1

仅使用完整、分页数量一致的官方接口回执。按未变的归因字段逐条唯一匹配，订单创建时间与身份保持一致，旧回执不能覆盖较新记录。

- delivery_time 从缺失、null 或 0 补为不早于下单时间的正整数时间戳。
- settlement_status 从 AWAITING PAYMENT 到 To-SETTLE、SETTLED 或 INELIGIBLE，或从 To-SETTLE 到 SETTLED 或 INELIGIBLE。
- actual_commission_base、actual_paid_commission、actual_paid_shop_ads_commission 只允许缺失、null 或空对象补全为非负金额，含零，币种须与 SKU 价格一致。
- 其他变化、已有金额替换或清空、状态回退、归因歧义、达人改名均保留原值并通知确认。泰国一笔订单已按单次授权更新用户名，不推广。
- 每次变更保留加密前后记录，写入后回读。历史覆盖按完整批次连续区间核查，随后重叠查询按时间更新核对值，不能补作缺失的历史覆盖。

## 订单财务汇总 platform_order_financial_summaries_v1

- finance_query_state 按工作区、店铺和订单保存查询结果和证据。成功未返回明细为 not_returned，未经查询为 not_queried，查询失败为 query_failed。不得把无明细认定为零结算。
- 同步结束重新核验 observed_partial 和 query_failed。普通结算需核对流水与 SKU 结算单、金额、币种、数量。仅含调整流水且订单查询确认无 SKU 明细才标记 adjustment_only。冲突仍为 review。
- 状态核验不增加流水、不重复计算金额。泰国一笔订单已按批准的[零元运费调整规则](finance-capture.md)保留两笔原始流水。SKU 只取基础数量，调整金额为 0，净额仍为 112.91 THB。

其他规则见[订单](common-order-rules.md)及[结算单关联](sku-statement-reconciliation.md)。不得据此切换看板来源。
