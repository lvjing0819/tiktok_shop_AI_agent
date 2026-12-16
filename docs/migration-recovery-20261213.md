# 2026-12-13 看板迁移排障与恢复

## 已确认的证据

- `work/agent-services/api.log`多次出现`database is locked`，调用栈指向通知观察／历史归档的写事务。
- 当前SQLite为DELETE日志模式，版本3.45.3；本次没有改变数据库模式或数据库引擎。旧缓存Rows在调用方聚合期间持续持有SQL读事务，可能阻塞其他进程提交。
- 马来西亚、墨西哥财务根任务保存`error=OperationalError`、`upstream_code=e3q8`。e3q8是SQLAlchemy异常文档代码，不能当TikTok业务码。原始SQLite错误码未保存，无法仅凭该根任务记录断言具体原因；API日志存在锁冲突，不表示每一笔历史财务错误均已证明是同一原因。
- 马来西亚订单587711501982205300：保存的API冲突证据中状态由AWAITING_COLLECTION变为CANCELLED，取消时间由缺失变为有值；买家取消申请标记、申请时间缺失，地址多项由有值变为空。未实时重查本订单，不能据此断言是买家改地址或平台隐私脱敏；未接受清空、未扩大自动更新规则。

## 本轮实现

1. 缓存只加载选定日期范围的SQL结果，释放连接后再逐条解析／供调用方聚合，不在Python生成器yield期间长期持读锁。
2. 未变化的通知观察、已存在的归档先走只读检查；确有变化时仍在写事务中再次核验，保持并发代次与幂等约束。
3. `store.save`、任务claim使用显式写事务，避免先读后临时升级写锁；不自动重放含业务副作用的事务，不改审计提交后错误的处理。
4. 数据库错误独立分类：DATABASE_BUSY、DATABASE_ERROR、DATABASE_READ_ONLY、DATABASE_FULL、DATABASE_CORRUPT、DATABASE_CONSTRAINT。只保存SQLite数字码／错误名，不保存SQL、参数、完整异常原文或密钥。SQLAlchemy e3q8不再冒充平台业务码。
5. 旧OperationalError＋e3q8仅展示为DATABASE_ERROR，不补造SQLITE_BUSY根因。订单已进入conflict时不再显示先前遗留网络错误；未来冲突落库也覆盖旧error_info为ORDER_REVIEW_REQUIRED。

没有启用WAL：本次选择缩短事务和减少无效写锁，不在运行中升级SQLite／修改全库日志模式。若以后采用WAL，应先核对所用SQLite版本及全部连接的部署方案；[SQLite官方WAL说明](https://sqlite.org/wal.html)记载了相关版本条件。

## 实际数据修复

修复前备份：`work/order-summary-repair/before-*.sqlite`，0600。仅重新生成已授权的新订单财务汇总，不修改订单、商品明细或财务原文。

- 泰国缺少5笔汇总已按新原始表生成，逐笔由原rebuild进行写入回读校验。
- 另外刷新473条待计算汇总，无计算错误；随后查询待刷新队列为0。后台继续同步后可以产生新的合法刷新项，不把这一时刻的0视为永不再出现。
- 修复后同一时刻订单／订单财务汇总条数：马来西亚12838／12838，泰国2626／2626，墨西哥14／14。
- 结果：`work/order-summary-repair/missing-orders-result.json`、`refresh-result.json`。

## 验证及限制

相关261项后端测试通过；补充旧错误展示修复后，195项针对性测试通过。测试覆盖实际SQLite锁冲突错误分类、无SQL／参数泄露、生成器暂停时另一个连接仍可提交、无变化通知不申请写锁、原子回滚／同步断点及既有订单财务约束。

扩大到workflow/harness/business_sync/audit共61项时，54通过、7失败；失败均为既有审核状态期望差异（published变review_failed、completed变waiting_input等）。在同一项目中仅于测试进程内还原本轮store.save/claim改动后，同样7项失败、54通过；未改真实源文件或生产数据库，未扩展修复审核系统。

修复尚未证明加载到正在运行的旧API／worker。当前环境进程核查受限制，未重启任何服务。检查时Agent服务空闲，捕获服务仍有活跃租约；不能强停正在运行的泰国财务任务。

## 接下来按顺序处理

1. 本机终端执行项目的安全重载（空闲API／Agent worker），加载短事务及错误展示修复：

```sh
cd "/Users/mac/Documents/Codex/2026-11-17/t/outputs/tiktok_shop_AI_agent"
.venv/bin/python scripts/reload_agent_tools.py
```

脚本若提示任务非空闲，遵循保护提示，不强行结束任务。独立达人邀请任务不在本次操作范围。

2. 泰国财务继续现有任务，马来西亚／墨西哥使用既有同家族排队和断点恢复，不重复启动同一捕获。新增技术修复不赋予覆盖原始财务的权限；新业务冲突仍交用户确认。全量读取是否完成须以真实结束状态、覆盖和回读结果为准。
3. 对上述取消订单先实时复查，再逐项确认是否更新取消时间／状态，以及地址与申请信息的空值是否接受。建议不默认形成自动清空地址的长期规则；未经确认不执行本次字段替换。
4. 汇总刷新完成并加载新API后，联盟先按独立条件迁移。订单／财务须待完整性、消费者加载和冲突检查通过再切，绝不把补齐行数当作财务已经全量完成。
