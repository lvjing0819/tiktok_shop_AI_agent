# 原始财务表（2026-12-15 确认方案）

- 表：`platform_financial_records_v1`。
- 主键：`workspace, shop_id, id`。`id`严格来自`transactions[].id`；没有`source`或`source_id`。
- 一行是一条原生流水，不按订单/SKU合并；同一订单后续调整或赔付必须保留独立流水ID。
- 原生字段含type、order_id、order_create_time、adjustment_id、adjustment_order_id、associated_order_id、revenue_amount、fee_tax_amount、shipping_cost_amount、adjustment_amount、settlement_amount、reserve相关字段以及各完整嵌套breakdown。所有未映射字段仍完整保存在加密record中，不丢弃原文。
- `statement_id`来自本次流水响应data.id；`currency`优先原生流水，未含则来自响应data.currency。
- `payment_id/payment_time`仅来自同一工作区、店铺和结算单对应的Get Statements结果。原始交易与statement_payment分开保留，未返回不造零。只有确认的这两个付款字段填入平面列。
- `sealed/content_hash/observed_at`为本地保护和采集元数据，不能冒充平台字段；金额按API字符串原值保存，嵌套对象按原结构保存。
- 原文一致重复读取不增行；同一平台ID对应不同内容生成RAW_CONTENT_CHANGED证据，旧值保留。分页游标及总数不属于单笔交易身份，不触发假冲突。
- 仅有工作区、店铺、原生流水ID主键，不用订单ID、SKU ID或结算单ID替代流水ID。

## 本次导入

`scripts/rebuild_raw_finance.py --workspace default --apply`仅调用官方Get Statements和Get Transactions by Statement，从API支持的2023-07-01开始连续半开区间扫描。结算单分页面查到所有ID后，读取各结算单全分页流水；验证响应结算单、分页游标、跨页ID去重及总数，逐页短事务写入。限速每1.05秒发起一个请求，最多4个在途只读请求，共享连接；不发送外部写操作。

API返回和新数据均来自本次实时请求，不从已删除表的备份回填。重复任务由finance-capture/sync.lock保护。报告记录固定截止时间、各店完成结算单数、inserted/unchanged/review计数及失败；未完整读取不得报告全量完成。

旧财务同步入口仍针对已退役的混合模型，三家财务自动计划保持暂停，不能擅自恢复。订单/SKU财务汇总本次均不重算，SKU表前后做全表排序内容哈希核验。订单汇总读取器仅做新schema适配，不伪造缺失的订单财务API证据，不提前宣称看板已迁移。

进度和验收材料：`work/raw-finance-rebuild/`；旧表可恢复备份：`work/retire-financial-raw/20261215-162431/`。运行API、worker等仍需原安全流程重载，文件变更及导入脚本采用新schema不代表旧服务已采用。

## 实际验收

2026-12-15已从官方API全历史扫描取得MY 556、TH 224、MX 1，共781张结算单。新表保存MY 11126、TH 2502、MX 1，共13629条原生流水。MY结算单7605790243500967698首次分页数量不完整，单独实时重读47条后成功写入；保留首次partial报告与独立成功重试回执，不伪装首次即成功。

逐行从数据库解密回读，与原生交易、付款来源及平面字段比较均一致；781张结算单ID集合与新表分组完全一致，每组原生流水数量与API声明total_count一致。实际PK为workspace/shop_id/id，无source或source_id列，无额外业务唯一约束。付款信息未返回的保持NULL；本次API原生type包括SATISFACTION_SUBSIDY，原样保留，未自行改名或套用赔付汇总规则。

SKU汇总13658行、完整行内容SHA256保持36928bf1d40bb4ee003afd41907a1aa1452896ea838e9317ce41287e83ec46aa不变，未重算、未改变其表结构。41项新结构/读入口/元数据/安全重载相关检查通过。三店财务计划仍暂停，未启用旧混合同步器。实际运行服务重载检查因ps Operation not permitted停止，没有终止进程。数据已建好不代表旧服务已加载新代码。

最终回执：work/raw-finance-rebuild/20261215-165203/acceptance.json；逐行核验：readback-audit.json；补查：retry-receipt.json。
