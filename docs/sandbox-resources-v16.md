# 沙箱资源监控与容量限制（v0.16）

## 当前保护

继续使用v5固定任务容器，不增加容器权限、宿主挂载、任意代码或联网能力。已有每容器64进程/线程、1核CPU额度、1GiB内存等cgroups限制保持不变。Docker配置和固定worker核对限额；只有真实Docker验收才能证明实际生效。

本次新增：

1. 执行器在沙箱外通过Docker stats读取进程/线程数量、CPU百分比和内存百分比。使用不可变容器ID并核对项目/任务标签；不执行容器内探针，不要求在已经耗尽PID额度的容器中再创建进程。
2. 进程/线程数量持续接近上限时，先记录资源熔断状态、阻止新调用，再停止并回收整个容器。停止未确认则保持受阻，后台重试，不能把仅退出Docker客户端当作沙箱停止。
3. Docker资源指标连续读取失败时采取保守停止，错误是RESOURCE_MONITOR_UNAVAILABLE，不冒充检测到fork炸弹。
4. 跨工作区共享创建名额，包含准备创建、运行、等待用户/审批、待确认清理的环境，并核对Docker中已有的本应用带标签容器。容量满时拒绝新建、返回CAPACITY_LIMIT和应用内告警，不驱逐受保护的等待环境、不回退宿主机执行。

## 配置与口径

    SANDBOX_MAX_CONTAINERS=4
    SANDBOX_RESOURCE_INTERVAL_SECONDS=2
    SANDBOX_PID_PRESSURE_PERCENT=95
    SANDBOX_PID_PRESSURE_SAMPLES=3
    SANDBOX_MONITOR_ERROR_LIMIT=3

以上为可调整初始值，不是实测最优配置。非法值、0或无限额配置会拒绝执行，不默认为无限制。

- 默认64的95%向上取整为61：连续3个有效采样达到61才熔断；一次高峰仅告警。正常采样会清零连续计数，采样失败或过长中断也会打断连续序列。
- 运行中的工具调用有独立异步观察器，采样间隔默认2秒；等待环境利用现有worker维护循环，间隔约10秒加处理耗时。Docker stats本身有耗时，不能将配置间隔当作严格实时保证。
- CPU、内存作为资源指标；内存达到90%产生提示，单纯CPU跑满或内存偏高不会被判定为fork炸弹，也不会因此终止正常计算。硬内存限制与OOM处理仍由原有机制执行。
- pressure_observations代表采样时观察到进程数接近上限的次数，**不是fork调用次数、创建速率或pids.events触限计数**。快速创建并退出可能在采样间隔间被遗漏；cgroups数量/CPU/内存限制仍是主要保护。
- 不新增“seccomp每秒限制fork次数”。沿用默认seccomp；不使用特权容器、宿主cgroup挂载或复杂用户态系统调用监督器。

## 容量的保证范围

当前部署要求API和worker共用同一个业务数据库、连接同一个Docker运行环境。SQLite以BEGIN IMMEDIATE串行预留；PostgreSQL以事务advisory lock串行预留，再在同一事务写入准备中的sandbox_run，避免并发创建分别看到空位。

Docker中观察到的本应用其他副本容器也保守计入。等待环境占名额；不可恢复状态不会为了给新任务腾位置而被回收。正常关闭确认后释放名额，未确认关闭继续占用。

**这不是Docker宿主机所有容器的内核总量配额，也不是跨独立数据库/独立控制端的分布式准入系统。** 不能让绕过本执行器的进程创建容器后还声称受此准入锁保护。多台Docker主机或多个独立数据库部署需要后续独立资源池调度；Docker Desktop虚拟机总资源也需按机器容量配置，给后端、数据库及系统预留空间。

## 状态、安全停止与恢复

资源熔断记录在sandbox_run，后续执行检查该状态。PROCESS_LIMIT、RESOURCE_MONITOR_UNAVAILABLE、CAPACITY_LIMIT及RESOURCE_POLICY进入v0.15统一失败反馈闭环；模型不能自行增加上限或自动重试。

资源安全处置优先于常规等待保留：若等待中的环境持续异常，即使标记了不可保存状态，也必须停止。不会声称已保存内存快照。必要运行状态随熔断丢失时，同一任务不能通过创建空环境冒充恢复，需重新规划/创建新任务。普通已持久化交付物仍沿用原有版本和恢复校验。

监控租约与采样状态存入数据库，避免API观察器与worker重复累计同一次采样。后台每批最多检查4个环境；不对每条历史记录启动后台任务。Docker调用和停止不在SQL写锁中进行。

## 告警与显示

同一工作区、沙箱和错误类型复用一条告警，更新发生次数，避免每次采样追加日志。恢复正常采样或确认关闭后解除资源压力/监控失败提示，保留已发生熔断的事件记录；容量告警在后续成功准入时解除。

- GET /api/sandbox/alerts：沿用工作台身份认证与工作区隔离，最多返回100条。
- 任务中心显示当前工作区的活动资源告警，以及沙箱的进程数/CPU/内存采样与停止确认状态。
- 不发送邮件、Slack等外部消息，不修改数据看板、订单/财务同步或记忆保留策略。

## 验收与启用

    .venv/bin/python -m pytest tests/test_sandbox_resources.py -q
    RUN_DOCKER_SANDBOX_TESTS=1 .venv/bin/python -m pytest tests/test_sandbox_resources.py tests/test_sandbox.py tests/test_task_sandbox.py -q

模拟覆盖偶发高峰、持续高占用、CPU/内存单独偏高、监控失败与恢复、停止未确认重试、等待名额保护、SQLite并发预留、工作区访问控制、运行中断与结构化失败。PostgreSQL实库并发与真实Docker验收尚未执行；模拟不代表真实隔离生效。

无需更换v5镜像；需重启API与worker加载后端，前端使用新构建。仅启动API时，运行中调用仍有观察器，但等待环境需要worker在线才能持续检查。当前Docker未就绪，未进行TikTok真实查询或真实容器资源攻击验收。
