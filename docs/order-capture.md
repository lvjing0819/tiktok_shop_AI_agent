# 订单与商品明细同步（2026-12-09）

本轮仅抓取订单，不抓取或重算财务，不修改看板口径/UI。旧原始表保留，不将经过筛选的历史快照冒充完整 API 返回。

- `platform_order_headers_v1`：主键 workspace/shop_id/order_id。加密保存订单原始对象（除 line_items 外全部字段），create_time/status 为原值查询索引。
- `platform_order_line_items_v1`：主键 workspace/shop_id/order_id/line_item_id。每个原始 line_items 对象一行完整加密保存，sku_id/seller_sku 建立独立查询索引。没有原始 quantity 不自行伪造；不同明细即使同 SKU 也分别保存。
- 两表同页同事务写入。原始订单总金额/运费只出现在订单公共信息，不能按明细重复累加。
- 相同身份且内容相同跳过；除下述已批准字段外，内容变化、明细身份集合变化、重复明细/分页身份报错，保留旧值并将同步设为 conflict，等待用户处理，不自动解锁。
- `records_v2` 的 `order_capture` 保存查询区间、分页游标、成功计数、状态与高水位。数据与分页 checkpoint 同一事务提交，进程中断从未完成页继续；OS flock 防止手动和定时运行重叠。

全历史：先不加状态/时间条件、按 create_time 升序查询最早订单；从最早可读取订单开始，以固定截止时刻分7天连续半开区间 `[ge,lt)`，不截断分页。每页按50个 ID 获取 `/order/202507/orders` 完整详情，核对身份集合、时间范围与完整页数。无订单时只记录本次查询截止时间。平台不可读取的历史不能宣称存在于本地。

新订单：高水位前回看24小时，查到本轮固定截止时刻。游标只有在整个区间成功后推进，失败不跳过空档。仅按创建时间增量；重叠区查到的已有订单，按下述已批准字段更新，其他变化仍按冲突规则报告。这不等于对全部历史订单持续扫描状态。平台若将超过24小时才可见的订单插入历史，单靠重叠无法保证捕获，需重新历史核对，不声称 API 存在快照隔离或即时可见保证。

运行：项目目录下 `.venv/bin/python scripts/sync_orders.py`。已完成店铺按4小时截止时间节流；失败恢复同一任务，冲突不自动处理。`--daemon` 可由部署服务守护，每分钟检查持久化截止时间。用户随后授权项目内后台调度，当前标准启动scripts/run.py会带起app.capture_scheduler；订单按每店成功水位＋4小时执行，原Codex触发任务交接后暂停，详见capture-scheduler.md。未安装系统launchd/云端部署服务。

数据库备份在 `../../work/order-ledger-backups/before-order-header-lines-*.sqlite`。同步不会把本轮订单写入尚未确认的财务/汇总表。


## 2026-12-09 用户批准的更新细则与实际经验

- 订单公共数据的 `update_time`、`status`、`collection_time`、`delivery_time`、`rts_time`、`cancel_order_sla_time` 允许随API原值更新（后续字段均经用户逐项批准）。状态查询索引同步更新，不能只改加密原文。
- 商品明细的 `sku_image`、`display_status`、`package_status`、`rts_time` 允许随API原值更新（后续状态及时间字段经用户明确批准）。
- 上述字段可在同一订单内同时变化；任何其他字段变化仍报错，不连带批准金额、数量、SKU身份、其他物流字段等更新。当前策略版本 `2026-12-09-order-tracking-fill-v4`，历史v1/v2/v3记录原样保留。
- 更新前完成整笔订单全部明细校验；变更前后值加密保存至 `records_v2` 的 `order_field_change`，与两表更新同事务提交。记录业务键、字段、观察时间和策略版本。相同数据不重复记变更。
- 仅旧冲突字段全部落在上述允许清单内时恢复原游标；新API返回仍重新完整校验，不能借恢复覆盖其他字段。
- 经验来源：MY订单587646251259626839仅update_time变化；MX订单587648199714834286的明细587648199714899822仅sku_image变化。未核实平台为何改变，不推测原因；获用户明确批准后才放行。
- 授权不涉及原始会话、长期记忆或Agent记忆系统改造；这里是项目同步策略和可追溯更新历史。

- 实际恢复案例：MY订单587657926996297249的status/collection_time/update_time、TH订单587647736221697197的status/delivery_time/update_time已获用户批准。只恢复原断点并重新请求API，不直接按旧冲突字段改值；新发现的其他变化仍停止询问。
- 页面提交失败时内存游标也保留旧值，数据、变更历史与checkpoint一同回滚；不能在异常处理保存时跨过未提交页。

- 用户另行批准商品明细display_status/package_status更新。实时API案例：MY订单587657926996297249明细状态AWAITING_COLLECTION→IN_TRANSIT、包裹PROCESSING→FULFILLING；TH订单587647736221697197明细IN_TRANSIT→DELIVERED、包裹FULFILLING→COMPLETED。与sku_image一起重新校验、原子写入加密前后历史后恢复断点；不放开价格、SKU、数量或明细ID集合变更。


## RTS、取消时限与运单号补全（用户批准，策略v4）

订单rts_time/cancel_order_sla_time、商品明细rts_time允许更新。tracking_number只允许原值缺失、null或空字符串变为非空字符串，原值和新值都原样保存，不裁剪/改写运单号。已有非空运单号被替换或清空仍冲突，不能将tracking_number直接加入无条件白名单；其他类型和空转空变化不借此放行。

旧冲突恢复前先检查本地原运单号为空，恢复后必须请求实时API并重新检查完整订单及所有明细；若实际返回替换、清空或其他未批准变化，整页回滚。加密前后历史与原始数据、游标同事务提交。

实际API例子：泰国587653384146290545从AWAITING_SHIPMENT变为AWAITING_COLLECTION；订单tracking_number由null、商品明细由空字符串补为平台返回运单号，rts_time由null补为时间，cancel_order_sla_time改变。完整预检当前待同步15笔（13笔已有、2笔新增），9笔已有订单具有上述变化。这说明本次是补全，不证明平台具体哪个操作触发，也不是批准将已有单号任意替换。
