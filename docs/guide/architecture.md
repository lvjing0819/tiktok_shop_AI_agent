# 项目架构与启动

## 从哪里开始

| 操作 | 入口 | 下游 |
|---|---|---|
| 工作台对话、任务 | `frontend/src/main.tsx`、`app/main.py` | `conversation.py`、`workflow.py`、`harness.py`、`tool_registry.py` |
| 数据库和通知 | `DatabasePanel.tsx`、`NotificationCard.tsx` | `database_routes.py` → `database_notifications.py`、`database_resolution.py` |
| 经营看板 | `frontend/src/analytics.js` | `analytics_routes.py` → `analytics.py` → `analytics_sources.py` |
| 数据持久化 | `app/store.py` | SQLAlchemy 业务表及 `records_v2` 中按类型保存的任务、证据和状态 |

未带路径的 Python 文件在 `app/`，前端组件在 `frontend/src/`。模型由 `app/model.py` 读取项目配置。同步和汇总由代码按计划执行，模型只参与指定的分析、对话和审核。

## 五个常驻角色

| 角色 | 启动模块 | 负责 |
|---|---|---|
| api | `app.main:app` | HTTP、工作区鉴权、后台检查已提交的核验事项 |
| worker | `app.worker` | Agent 任务、冲突建议、独立审核队列 |
| capture | `app.capture_scheduler` | 订单、财务、联盟达人订单的定时采集与重试 |
| summary | `app.summary_supervisor` | 监督汇总服务，处理需要重算的订单 |
| affiliate | `app.affiliate_worker` | 达人合作邀请。联盟订单采集由 capture 负责 |

## 启动和核验

在本工作树双击 [启动 A-Brain.command](../../启动%20A-Brain.command)。它调用 `scripts/start_abrain.py --reload-stale --open`，使用 `scripts/run.py` 中的角色清单。入口按项目配置确认端口、复用服务并检查旧版本。不要同时手动拉起第二套进程。

1. 先确认本工作树、数据库和服务归属。Git 工作树只能分开代码，端口、数据库、授权及进程仍可能共享。
2. 查 `GET /api/system/runtime` 的各角色、实例和实际版本。新开的命令行进程只代表磁盘代码。服务心跳不能证明某笔数据同步成功。
3. 未就绪时只看 `work/agent-services/<角色>.log` 的相关片段。若进程核查因权限失败，保留现有服务，报告未加载的角色。不盲杀进程。
4. 核查业务时再对照任务回执、最新成功时间、目标表回读。定时服务说明见[采集调度](../capture-scheduler.md)。

首次安装、依赖与环境变量见[项目说明](../../README.md)。旧版本架构说明仅用于追溯。
