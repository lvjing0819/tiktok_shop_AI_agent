# 财务关联核验规则

2026-12-21 更新。适用于已批准策略的工作区内所有国家和店铺。每次只核对同一工作区、店铺和订单。结算单按账期归集，一笔订单可跨多张结算单。结算单 ID 不能充当流水 ID。

## 哪些变化可以更新

|情形|处理|
|---|---|
|普通关联变化（v5）|付款 ID、付款状态均须存在且一致。付款时间可以变化。|
|所有变更对应的新旧结算单净额都明确为零（v6）|付款 ID、状态、时间可以缺失或变化。其他检查与 v5 一致。|
|一组中含非零结算单|整组按 v5 检查。缺失净额不能当成零。|
|净额相同但 SKU 金额、实际佣金、调整类型或归属变化|保留原值，列明新旧值与影响，请用户确认。|

`statement_time` 是账单生成时间，`payment_time` 是付款时间。不得从缺失的付款时间推断已付款或未结算。

## 每次都要核对

1. 读取历史原文和本次官方 API 的订单财务、结算单及完整分页流水。核对总数和流水 ID 唯一性。证据有效期 600 秒，过期重新查询。新旧关联必须唯一对应。旧单不再包含目标流水，新单流水须与原始记录、订单和 SKU 合计对得上。
2. 用 `order_id`、`adjustment_order_id`、`associated_order_id` 从新旧两侧分别检查订单与关联调整，防止调整被移入或移出。调整单 ID、归属、类型和金额保持一致。其他无关订单的变化不单独阻止本单更新。
3. 结算单币种、生成时间和净额不变。账单层费用与运费可重新分类，但两项合计必须一致。账单调整合计变化必须有逐笔证据。不得把账单层的放宽用于 SKU。
4. 订单和各 SKU 的数量、收入、费用、运费、实际佣金及净额须保持一致。订单费用读 `fee_and_tax_amount`，SKU 费用读 `fee_tax_amount`。缺证据、重复、匹配歧义或未批准差异均停止该笔更新。

## 字段比较例外

以下九项只允许旧数据缺少字段、新数据补入字符串 `"0"`。不接受反向删除、空值或非零值。只在比较时处理，保留原文。

- `fee_tax_breakdown.fee.pfand_deposit_amount`
- `fee_tax_breakdown.fee.pfand_deposit_refund_amount`
- `fee_tax_breakdown.fee.sfp_plus_service_fee_amount`
- `fee_tax_breakdown.fee.small_order_fee_amount`
- `fee_tax_breakdown.tax.icms_tax_amount`
- `fee_tax_breakdown.tax.smart_coupon_fee_tax_amount`
- `fee_tax_breakdown.tax.union_handling_fee`
- `shipping_cost_breakdown.address_correction_fee`
- `shipping_cost_breakdown.peak_season_surcharge`

以下六项仅允许订单财务和 SKU 比较时两侧已有的数值发生变化。不能用于忽略原始调整流水的差异。税前参考佣金不能代替实际佣金。

- `fee_tax_breakdown.fee.affiliate_commission_amount_before_pit`
- `shipping_cost_breakdown.supplementary_component.customer_shipping_fee_offset_amount`
- `shipping_cost_breakdown.supplementary_component.refunded_customer_shipping_fee_amount`
- `shipping_cost_breakdown.supplementary_component.return_refund_subsidy_amount`
- `supplementary_component.platform_discount_amount`
- `supplementary_component.platform_discount_refund_amount`

## 执行与验收

- 新检查使用 [plan_current](../app/sku_statement_reconciliation.py)，只生成方案。逐项比对 `records_v2/sku_statement_policy` 中该工作区的策略定义，缺失或不一致时停止，不自行授权。历史 v1 至 v4 仅用于追溯。
- `apply` 在事务中重新核对策略、证据、原行与方案。只改 `platform_order_sku_financial_summaries_v1` 的 `base_statement_id`、`adjustment_statement_id` 和 `adjustment_details` 内的结算单 ID，同时更新 `source_hash`、`calculated_at`。唯一键为 workspace＋shop_id＋order_id＋sku_id。
- 保留加密历史、审计及运行回执，提交后再次回读。订单财务汇总表按 workspace＋shop_id＋order_id 标记待重算。关联核验通过不等于汇总重算成功。不得覆盖[原始财务流水](finance-capture.md)或将新旧关联重复计入收入。
- 仅在本次确认事项全部核验通过后归档。失败时保留通知，展示原因和下一步。独立核验入口未接入常驻调度，不得据此恢复旧任务或切换看板。

## 两笔单独批准的更新

以下只适用于原回执中的订单和当次证据。再次出现同类变化仍须确认。

- 马来西亚订单尾号 648730。28.84 MYR 的赔付类型从 `PLATFORM_REIMBURSEMENT` 变为 `SATISFACTION_SUBSIDY`，订单净额 18.09 MYR。未设全局类型映射，订单汇总仍需单独检查对新类型的支持。
- 泰国订单尾号 526804。订单净额仍为零，三个 SKU 的运费和净额从零变为 +0.86、+2.55、−3.41 THB。只采用这次平台明细，禁止自行分配差额。

本地回执 `work/sku-statement-reconcile/20261221-v7/receipt.json`。v7 是人工批次编号，不是通用策略版本。历次合计处理 239 组关联、3386 笔订单、3436 条 SKU，包含上述两笔。历史脚本不得重复执行。
