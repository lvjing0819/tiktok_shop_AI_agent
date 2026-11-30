# 任务文件与Shell/Python v18

本版把文件工具与代码工具接入现有Leader计划和Harness。商品运营、内容、广告角色可使用；不增加独立Agent，不改看板或记忆管理。

## 使用流程

任务中心 → 新建任务 → 填写目标 → 选择文件 → 勾选允许本次文件内容及执行输出用于百炼分析 → 生成执行计划 → 核对代码和参数 → 确认并开始执行。完成后在任务详情的“任务文件”下载产物。

尚未确定固定文件夹，因此本版仅手动上传，不扫描Downloads、桌面或其他目录。支持UTF-8 TXT、CSV、JSON、Markdown；CSV/JSON计算用Python标准库，文件读取接口本身返回文本片段。PDF、Excel、压缩包、图片、视频及额外Python包未接入；不允许容器自行安装依赖。

## 执行与数据路径

- `POST /api/task-files`：JSON包含name/content_b64/allow_model，流式接收上限1,500,000字节；不信任Content-Length。默认无模型授权。
- `POST /api/operations/plan`：增加file_ids。Leader只获得文件ID/名称/大小/校验信息等元数据，尚不读取正文。创建任务与绑定附件在同一事务完成；附件不能跨任务重新绑定。
- `files.read`：对已绑定且允许模型使用的文件读取offset/max_chars片段；默认12,000字符，最多16,000。
- `sandbox.execute`：runtime为python或shell；source为计划中直接可审阅代码，禁止动态绑定source/runtime。file_ids为本次输入，outputs为预声明输出名。
- `GET /api/operations/{run}/files`：输入附件和正式输出元数据。
- `GET /api/task-files/{id}/download`：所有者授权、下载附件，不内联渲染，禁止缓存。
- `DELETE /api/task-files/{id}`：删除未绑定附件或已结束任务文件，未结束任务引用受保护。

宿主仅执行固定Docker控制命令。代码通过私有stdin复制到对应任务容器，标准库Python用隔离模式运行，Shell使用/bin/sh。工作目录固定`/work/task`；输入名为`inputs/<file_id>.<原扩展名>`；输出写`outputs/<声明名称>`。不挂载宿主目录、令牌、实际数据库或Docker socket。可信空闲进程与请求执行器设置不可转储，阻止同UID代码直接读取其内存/描述符；异常时仍停止任务，不允许残留后台进程。不直接放行网络；业务API继续使用已有请求代理与网关。代码不能代替平台授权和审批。

同任务已加载文件和临时工作目录共享，不声称在任务内部又为每个工具隔离文件。文件ID接口仅允许此任务上传附件，以及当前版本已完成直接依赖步骤的产物；旧attempt产物不能通过该接口交接。下游文件ID使用`file_refs[n].file_id`，`storage_kind=task_file`与原定价文件接口分开。

## 限额与失败处理

- 单文件1MiB，最多8个输入；任务输入总量4MiB；单次最多8个正式输出，总量4MiB。
- 工作区最多128个可用文件、64MiB原始正文；Fernet及Base64使实际存储更大，不等于64MiB磁盘硬配额。SQLite写事务和PostgreSQL工作区配额锁串行检查；底层存储仍应有磁盘监控。
- 沿用1核CPU、1GiB内存、64进程/线程、128MiB工作临时空间与16MiB临时目录限额、共享容器容量和外部资源监测。
- 单次脚本30秒，外部执行器40秒兜底，另受整个任务剩余期限约束。stdout/stderr各32KiB；子进程文件大小1MiB、文件描述符128、禁core dump。
- 超时、输出超限、后台残留进程触发结构化错误并停止整个容器；不退回宿主、不自动重试。脚本非零退出保留子进程退出码和限长脱敏错误，不冒充Docker客户端退出码。
- PID命名空间/cgroups负责硬限制；不声称seccomp可以按频率限fork。受限容器仍不能保证不存在内核漏洞。

输出只导出预声明普通文件，拒绝目录穿越、符号链接、硬链接、大小或哈希异常。服务端再次检查UTF-8、明显凭据和活动内容后加密保存。该检查不是杀毒器或完整DLP；需用户先移除不必要个人数据。CSV等下载文件仍应按不可信来源处理，不自动打开/执行。

## 保存、清理和恢复边界

数据库保存元数据、校验值、绑定关系及审计；正文用现有SANDBOX_ARTIFACT_KEY（回退ADS_TOKEN_ENCRYPTION_KEY）加密保存在.sandbox-files。不写明文进数据库或Git；缺少密钥拒绝保存。请保管加密密钥，轮换不能直接丢弃旧密钥。

上传、绑定、提供执行输入、产物发布、下载、删除记录文件级事件，代码调用与资源记录沿用Harness。不是每个read/write系统调用的完整审计，也不把输出等同长期记忆。

任务结束时容器临时文件销毁；已交付附件/产物保留，用户可以删除已结束任务文件。新通用附件暂未加入旧定价文件自动清理适配器；本版以配额与显式删除限制增长，不声称已有完整自动保留策略。异常断电可能遗留无记录的加密文件，磁盘对账清理待补。

通用代码可创建未知必要文件，当前没有完整目录/进程快照恢复。修改计划时不会复用代码步骤的旧结果冒充恢复；需要确认新计划重新执行，同执行标识的receipt恢复也会受阻，避免暗中重复执行。因此使用文件/代码工具后标记require_runtime；等待时保留环境并提示，达到15分钟也不盲目回收。完成/取消正常销毁；安全或资源事故仍可强制终止，丢失状态不冒充可恢复。

## 激活和验收

2026-11-30本机检查结果：未连接可用Docker运行环境，真实隔离尚未验收。代码回归与模拟引擎仅验证边界、协议及同任务复用。

启动Docker后，在项目目录执行：

```sh
.venv/bin/python -m scripts.setup_sandbox
RUN_DOCKER_SANDBOX_TESTS=1 .venv/bin/python -m pytest -q tests/test_task_files.py tests/test_task_sandbox.py tests/test_sandbox.py
```

构建脚本使用v6镜像。需要重启API与worker，部署本版前端。显式Docker测试覆盖Shell/Python/文件导出、同任务复用、网络/凭据路径及超时，既有测试验证内核限制。没有Docker时必须受阻，不能将跳过项视为成功。
