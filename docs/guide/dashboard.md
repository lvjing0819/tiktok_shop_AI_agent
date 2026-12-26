# 经营看板

## 查询路径

`frontend/src/analytics.js` 的 `load` → `GET /api/analytics/dashboard` → `app/analytics_routes.py` → `analytics.report` → `period` → `analytics_sources.snapshot`。对照 `app/metrics.py` 和 `app/metric_definitions.json` 检查比较口径。首次显示后还有 `ensureData` 和任务轮询。

- 订单和结算切换后读取 `platform_order_financial_summaries_v1`。联盟读取 `platform_affiliate_orders_v1`。六张表中有上游明细及中间结果，不需要每次查完六张表。
- 在 `data_source_migration.py` 检查整批切换记录，再核对每店的 `order_summary_cutover`、`affiliate_order_cutover` 与接口返回的 `coverage.storage`。三店同批切换。不要单店切换、重复启动旧轮询或静默回退旧缓存。
- 订单及结算按店铺当地订单创建期归属，包含跨期结算。状态取最近同步值。各状态互斥，数量和等于总订单量。签收与完成分列。数量比较增长率，占比比较百分点。分母为零保持未知。
- 渠道 GMV、商品关联视频若有明确 `unavailable_reason`，说明无法按订单创建期归属。分开显示未适用、数据缺失和实际读取失败。不要补零或按 SKU 推断视频因果。

## 排障顺序

| 表现 | 先查 |
|---|---|
| 红框失败但订单完整 | `sync_monitor.active` 的来源、店铺和任务。旧 `order_poll` 或 `analytics` 历史告警可能仍在库中。已迁移数据看 `capture_sync_alert` 和 `capture_schedule.last_clean_at` |
| 金额或订单量不符 | 确认店铺、币种、时区和日期边界，再核对汇总待重算、查询状态、来源覆盖和订单明细 |
| 切换日期后慢 | 区分选日重绘、应用周期请求、后台汇总、浏览器渲染和后续自动刷新 |

## 日历性能交接 · 2026-12-22

当时本地只读测试马来西亚 12 月 15–21 日约 4.23 秒，1–15 日约 4.52 秒，重复约 5.65 秒。只测报表函数，未计网络和浏览器。数据规模及机器负载会改变结果。

已切换汇总表的店铺由 `period_sources` 调用 `period_snapshots`，同店同周期仅查询一次订单及财务字段，三个周期共三次。单项下钻仍按来源取数。`ensure` 对该表仅读财务状态和覆盖元数据，不解封订单或组装财务明细。未引入跨请求缓存。轮询有版本时按版本变化取报表，无版本时看进度，已有报表且初始进度为零时跳过重复请求，结束时重读。快速切期继续按请求代次隔离。

复测时区分本地函数与浏览器端到端耗时。核对三个周期完整店铺结果、未结算和费用未知值。长周期还需单独验证，不能由查询次数推断耗时降幅。

相关测试为 `tests/test_analytics.py`、`tests/test_analytics_cache.py`、`tests/test_sync_monitor.py` 和 `frontend/tests/analytics-interactions.test.mjs`。
