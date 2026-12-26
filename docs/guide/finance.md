# 财务数据与核验

先区分三种 API，再定位要改的表。业务表主键见[六表速查](database.md)。

| API | 用途 | 边界 |
|---|---|---|
| 结算单列表 | 获取账单和付款信息 | 同工作区、同店按 `statement_id` 关联 `payment_id`、`payment_time`。缺失保持未知 |
| 按结算单查流水 | 写 `platform_financial_records_v1` | `transactions[].id` 标识流水。原结算、后续调整、赔付分行。仅保留平台原始正负号，不加入来源列或整单快照 |
| 按订单查财务 | 核对订单金额，按 `sku_transactions` 生成 SKU 汇总 | 一笔订单同一 SKU 可有多条财务明细。与结算流水交叉核对，不能再累计一次 |

## 核对顺序

1. 在 `native_finance_sync.py` 看接口、分页和断点，在 `raw_financial_records.py` 看流水身份及写入。订单、调整和关联订单 ID 含义不同。保留 API 原始交易类型。无订单归属的调整不强行关联。
2. 若没有结算单 ID，保存读取回执并暂缓。不要新增零结算或覆盖原值。区分查询任务的 `deferred` 与订单汇总的 `not_returned`、`not_queried`、`query_failed` 和 `review`。仅有调整且确认无 SKU 明细时核查 `adjustment_only`。
3. 在 `finance_capture.summarize_group` 核对基础及调整。订单费用字段是 `fee_and_tax_amount`，SKU 费用是 `fee_tax_amount`。金额用 Decimal。合计净额为基础净额加每条调整净额一次，数量只取基础。订单金额不复制到每个 SKU，不擅自分摊运费。
4. 零收入可能是有明确退款的基础、单条费用基础或补充调整。纯联盟佣金调整可以同一结算单，净额须等于费用。退款、后补运费、运费与优惠抵消、佣金和退款并存分别按[具体条件](../finance-capture.md)核对。多笔调整逐项保留在 `adjustment_details`。未知组合交用户。
5. 在 `order_financial_summary.py` 核查订单汇总及 [费用字段清单](../../app/order_summary_fields.json)。赔付保留类型、结算时间、调整单 ID、金额。平台、物流和体验赔付按 API 的 `PLATFORM_REIMBURSEMENT`、`LOGISTICS_REIMBURSEMENT`、`SATISFACTION_SUBSIDY` 区分。

## 结算单 ID 变化

- 同一订单可以跨结算单。原始流水重新归集走 `sync_transaction`。要有旧单移除证据，核对同店同流水、币种和账单生成时间。允许的缺失转零字段仅限代码列出的九项。保存加密历史。
- SKU 关联走 `sku_statement_reconciliation.plan_current`。先读[核验规则](../sku-statement-reconciliation.md)。普通情况按 v5。全部相关新旧账单净额都明确为零时才按 v6 放宽付款字段。净额相同不能替代完整核验。历史单笔例外不推广。
- 变更后回读目标行、历史及汇总。金额异常、归属不清、分页不全均需单独处理。不得重放旧批次。

测试从 `test_raw_financial_records.py`、`test_finance_capture.py`、`test_sku_statement_reconciliation.py`、`test_order_financial_summary.py` 中选对应文件。
