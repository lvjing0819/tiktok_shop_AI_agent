# 数据库与同步规则

六张业务表的主键已按本机 SQLite 表结构核对。以下每个主键都以 `workspace + shop_id` 开头。相同订单号或 SKU 不能跨店匹配。

| 表 | 再加哪些列构成主键 | 每行含义 |
|---|---|---|
| `platform_order_headers_v1` | `order_id` | 一笔订单。保留订单接口的支付、优惠、运费等订单信息 |
| `platform_order_line_items_v1` | `order_id + line_item_id` | 一条平台商品明细。相同 SKU 的不同明细均保留 |
| `platform_financial_records_v1` | `id` | 一笔平台结算流水，含独立调整、赔付 |
| `platform_order_sku_financial_summaries_v1` | `order_id + sku_id` | 同一订单一个 SKU 的基础结算及调整列表 |
| `platform_order_financial_summaries_v1` | `order_id` | 一笔订单及财务汇总，供看板读取 |
| `platform_affiliate_orders_v1` | `order_id` | 一笔联盟订单，保留归因明细数组 `skus` |

`records_v2` 还保存任务、配置、同步状态、加密证据等。旧表可能仍在库中。要确认哪些表参与展示，查[看板读取路径](dashboard.md)。

## 调度和断点

- 订单与商品明细每 4 小时一起更新。财务流水及 SKU 汇总每天北京时间 12:00 触发。联盟达人订单每天北京时间 06:00 回查历史。触发时间不等于完成时间。
- `capture_schedule` 记录调度，`order_capture`、`finance_capture`、`affiliate_order_capture` 记录采集状态。对照店铺、批次、时间窗口、分页、游标及最近完整成功时间。保持边界覆盖，失败页不得越过断点。
- `order_summary_dirty` 标记待重算订单。汇总回读成功后才清理。明细写入成功不能单独证明看板已刷新。

## 哪些变化可自动更新

1. 先按业务键核实身份，再查同次 API 完整记录。相同内容重读不新增。单次响应重复键、不同归属或规则外变化需保留证据并通知。原文缺失、明确空值和零金额要区分。
2. 订单直接字段与类型见 [order_checks.json](../../app/order_checks.json)。收货地址、更新时间及 SKU 图片在批准范围内。买家申请取消标记及申请时间缺失时保留原值，无需拿它们证明订单已取消。
3. 运单号、支付时间、支付方式代码及揽收截止时间只允许补空。运单号两侧都为空时保留原表示。已有值被替换或清空须确认。揽收时间 `collection_time` 与揽收截止时间 `collection_due_time` 分开判断。
4. 买家或系统取消须有已取消状态、原因、时间，全部商品明细取消人和原因一致。待揽收转运输中并清除买家取消信息另走 `order_capture.cleared_on_collection`，核对时间顺序、未实际取消、全部明细身份及状态。不可推广到普通清空。
5. 联盟订单用完整分页和稳定归因唯一匹配。送达时间可补空，结算状态仅按批准方向推进，实际佣金基数、标准佣金和广告佣金仅可补空且币种一致、金额非负。达人改名的历史单笔许可不推广。详见[联盟和财务查询规则](../database-update-rules.md)。

规则证据由 `order_evidence.py` 读取，`order_policy_runtime.py` 核对工作区规则版本与各店加载回执。历史店铺候选不得替代公共规则。详见[公共订单规则](../common-order-rules.md)、[财务](finance.md)、[冲突处理](review.md)。
