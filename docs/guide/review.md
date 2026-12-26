# 通知、数据库 AI 助手与审核

## 数据冲突

订单、财务、联盟达人订单共用 `frontend/src/NotificationCard.tsx`。由 `DatabasePanel.tsx` 管理列表与历史。通知使用原有铃铛。字段中文在上，原字段名在下。简明展示对象、旧值、新值、原因、建议和影响范围。

| 环节 | 对应代码与检查 |
|---|---|
| 分类 | `database_notifications.py` 区分 `order_capture` 冲突、`financial_decision`、`affiliate_order_decision` 与同步故障。缺少订单身份时不可推断变更 |
| 生成方案 | `conflict_assistant.py` 负责后台分析，`database_resolution.py` 负责订单，`conflict_domains.py` 负责财务和联盟。模型只解释和建议。手动重新查询不执行 |
| 确认 | 核对当前工作区、事件版本、方案 ID、10 分钟有效期及再次查询结果。仅用户明确确认才能执行规则外变更。自定义文字不能直接写库 |
| 执行 | 订单可单笔处理或采纳受支持的公共规则，展示表、字段、作用范围及条件。财务与联盟只处理已核实的单笔。保留历史，回读数据 |
| 审核 | 执行前冻结目标。规则要有当前版本同步消费者加载证据。审核 Agent 独立重读数据，依据目标、结果及证据审核。失败、不可用或缺证据时保留通知，重试审核不重复写入 |
| 归档 | 本次执行全部通过后转只读历史。源事件自行结束要单独标明，不能算作本入口已写入 |

排查时以通知 ID 定位 `records_v2` 中的 `database_resolution`，沿 `plan_id`、`attempt_id` 查 `database_notice_attempt`、`completion_review`、`database_notice_archive`。先看 `writes_committed`，再看回读与规则加载、`review_pending`、审核结论及 `verified`。审核未通过不代表已回滚。

同步故障走 `capture_progress.py`。查看进度只读，立即重试才请求同步。展示最近成功时间、失败原因和下次计划。区分重试同步与重试审核。

## 其他 Agent 任务

`completion_review.py` 使用执行前的任务背景、描述、目标和真实交付证据。不得拿历史记忆或执行者自述证明完成。`OperationsPanel.tsx` 与 `CompletionReview.tsx` 分开展示执行和审核状态。旧任务补建审核单要注明来源，手动审核不重跑业务。

详见[冲突审核](../database-conflict-review.md)和[手动审核](../manual-completion-review.md)。测试覆盖 `test_database_conflicts.py`、`test_database_resolution.py`、`test_notification_lifecycle.py`、`test_manual_reviews.py` 及前端 `database-console.test.mjs`。
