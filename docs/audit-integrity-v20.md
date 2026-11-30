# 只追加审计历史与完整性校验 v20

本版新增不可更新的审计事件历史；原有运行状态、任务状态、日志列表继续作为查询投影。事件保存在任务容器外，密钥和签名检查点进一步保存在数据库外。没有增加外部云服务或改动看板、记忆、选品。

## 数据与保护

`audit_events_v1`按workspace/seq保存事件，包含事件ID、记录时间、来源记录及任务ID、最小化摘要、前序哈希、当前哈希、HMAC及密钥标识。

```
H(i) = SHA256(domain || H(i-1) || canonical_event(i))
MAC(i) = HMAC-SHA256(key, domain || H(i))
```

事件使用稳定字段顺序和JSON编码。序号从1连续递增；规范化内容、前序链接和认证值一起校验。数据库事务与记录写入原子关联，SQLite写事务/PG工作区事务锁串行分配序号，跨进程仍维持一条工作区链。

SQLite的BEFORE UPDATE/DELETE触发器拒绝修改删除，并用BEFORE INSERT重复检查阻止REPLACE绕过删除规则。PostgreSQL拦截UPDATE/DELETE/TRUNCATE，设置ENABLE ALWAYS；启动及校验时检查规则。参考[SQLite冲突处理](https://www.sqlite.org/lang_conflict.html)、[PostgreSQL触发器启用规则](https://www.postgresql.org/docs/current/sql-altertable.html)。PostgreSQL适配未在本机真实服务器验收；当前SQLite测试不代表其验收通过。

日志库的表所有者或宿主管理员仍可能删除触发器、改文件、替换程序。此时要靠认证链和独立保管的检查点检测；同机后端及其签名密钥若完全失守，不能提供绝对不可篡改或法律上的不可否认性。HMAC是共享密钥认证，不是第三方可独立验证的公钥签名。

## 记录范围与空间

自动记录sandbox_run、sandbox_call、sandbox_file_event、sandbox_resource_alert、agent_event、tool_trace、agent_call的实质变化。网关请求状态沿用sandbox_call中的网关字段。包括只读命令的安全argv/策略版本、输入输出摘要、任务权限事件、失败及回收状态。

不重复保存文件正文、stdout完整内容、商品/订单大结果、会话、模型密钥或完整代码；工具参数以摘要哈希关联原轨迹。资源周期采样若没有实质状态变化，不追加同样的事件。故障触发时保留必要资源摘要。不是每条系统调用、每个文件read/write的完整行为审计。

原日志投影可以更新，也可以按旧保留策略清理；这些操作不删除audit_events_v1中的历史。清理投影会追加projection_deleted。新历史表没有删除接口、不列入自动清理，不提供“删掉坏日志重新算链”的修复方式。本版历史持续增长；若将来需要长期归档，必须保留链段和独立可信检查点，另行设计，不能直接套用原日志删除策略。

## 密钥与外部检查点

默认`.audit-integrity/`，目录0700，文件0600。密钥、原子更新的签名检查点及已验证的外部参考均不挂进容器；采用文件锁、符号链接/硬链接检查、原子替换和fsync。默认自动创建每数据库32字节随机签名密钥，不通过聊天或Git传递。

可选配置：

```dotenv
AUDIT_INTEGRITY_DIR=.audit-integrity
AUDIT_HMAC_KEY=
AUDIT_DATABASE_ID=
AUDIT_VERIFY_INTERVAL_SECONDS=300
```

若配置AUDIT_HMAC_KEY，须为32随机字节的Base64；不生成本地密钥副本。空值使用目录内的私有密钥。请备份整个完整性目录及数据库；只备份数据库不够。丢失密钥/检查点不会自动生成新密钥来“修好”旧历史；轮换密钥未在本版实现。

数据库身份默认由数据库地址（不含密码，SQLite为绝对路径）确定。搬迁时保留身份：可将导出检查点的database_id填入AUDIT_DATABASE_ID；也可首次部署前配置稳定业务标识。更换身份不能用作绕过旧历史的办法。

默认目录已被Git忽略；如果改用项目内其他目录，应同样排除上传。初版面向同机API/worker共享本地目录，多进程通过锁和单调检查点协调。不是多个主机各自持有独立检查点就能组成的全局不可变日志服务；跨主机需单独部署可靠收集/归档基础设施。

## 提交、失败与恢复

1. 业务投影与新审计事件在同一数据库事务提交。
2. 提交成功后保存签名检查点；事务回滚不会推进检查点。
3. 检查点写失败返回`database_committed=true`、`automatic_retry=false`。数据库可能已持有业务结果，不能据报错盲目重发业务操作。
4. 崩溃可能留下已提交、HMAC有效但未封存的后缀；`valid=true`而`fully_checkpointed=false`明确表示这一窗口。完整校验通过后才可补齐检查点。
5. 存储异常、认证错误、缺行、删尾、已保存外部参考不一致会报错。不存在“忽略错误继续写普通日志”的降级。
6. 新的受审计操作在校验告警未解除时停止。容器物理回收独立于审计写入，不能因为日志坏了就留着危险进程。

每次追加检查不可修改规则、签名检查点与有效后缀，进程首次使用工作区会完整扫描；worker初次及默认每300秒全链校验，任务详情也可按需校验。中段篡改的发现存在全量校验间隔，不保证所有底层修改都瞬时发现。SQLite全量检查保持一致性写锁，较大历史应在部署规划中考虑校验耗时及存储容量。

有效的外部参考检查点会单独保存并持续参与校验，防止一次发现回滚后，下次不带参考的校验又清掉告警。无效签名或其他工作区的参考不用于阻断本来正常的工作区。每工作区最多1000个导入参考，超过时拒绝添加，不删除已保存基准。

## API、界面和CLI

任务中心→任务详情→“审计历史与完整性校验”。按需检查整个工作区链，按任务分页展示事件，可下载签名检查点另存。未通过校验时不展示成可信历史、不允许导出“校验通过”检查点。全量自动检查需重启worker；API/前端也需更新。镜像仍v7，本功能的SQLite验证不依赖Docker，不能代替Docker隔离验收。

- GET `/api/audit/events?after=0&limit=100&run_id=...`：分页元数据，最多200条。
- POST `/api/audit/verify`：`{}`，或`{"expected_checkpoint":{...}}`。
- GET `/api/audit/checkpoint`：当前签名检查点及封存状态。
- GET `/api/audit/status`：上次校验和告警。
- 所有接口沿用工作区所有者认证，无更新、删除或重置历史接口。

```sh
.venv/bin/python -m scripts.audit_integrity verify
.venv/bin/python -m scripts.audit_integrity export --output /absolute/private/location/checkpoint.json
.venv/bin/python -m scripts.audit_integrity verify --expected /absolute/private/location/checkpoint.json
# 仅在链和所有可信基准通过校验时补齐未封存后缀
.venv/bin/python -m scripts.audit_integrity seal
```

导出不会覆盖已有文件。检查点导出含校验信息，不含签名密钥；独立保存有助于检测本地数据库和检查点一起回滚。无法证明从未写入日志的事情，也不能用导出文件阻止管理员停掉整个系统。

## 旧记录迁移

部署前先停旧写入者，初始化新版本，再迁移；恢复新API/worker后才开始连续记录新事件。旧记录只能作为“迁移当时看到的快照”，无法补造当年逐步发生的原始历史。

```sh
.venv/bin/python -m scripts.audit_integrity backfill --workspace default --limit 5000
.venv/bin/python -m scripts.audit_integrity verify --workspace default
```

迁移按100条事务分批，重复运行不会重复导入同一来源记录，直到imported为0。快照明确标记legacy_snapshot/historical_integrity=not_proven；记录时间是迁移时间，不使用旧时间冒充可信记录时间。不删除原业务记录，不迁移会话或记忆正文。

## 验证范围

自动测试覆盖SQLite直接更新/删除/REPLACE拒绝、并发链顺序、回滚不封存、正文修改/序号缺口/删尾/全删/重算链检测、签名基准和密钥丢失、规则缺失、提交后存储失败、参考检查点持久保护、工作区隔离、告警与失败停止、最小化和采样去重、历史快照迁移及前端交互。

这些是数据库/应用层实测与模拟容器路由测试；真实Docker隔离和真实PostgreSQL部署仍分别验收。没有接入外部WORM或远程只写收集服务，不宣称抵御整个宿主机被攻破。

2026-11-30本次本地验收：当前项目SQLite中5条旧工具轨迹已导入为legacy_snapshot，链及检查点校验通过；对历史表的UPDATE、DELETE、REPLACE拦截均通过实际库校验，原轨迹未删除。该结果不证明迁移前内容未被改动。当前环境无法取得现有服务进程清单，未确认运行中的API/worker已加载新代码；需部署重启后再确认新事件持续写入。
