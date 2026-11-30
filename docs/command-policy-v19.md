# 受控命令与通用代码授权 v19

默认使用`files.read`和新增`files.command`。`sandbox.execute`为独立高权限能力，用户授权当前计划后才能运行；模型不能为自己授权。本版在v18文件/代码工具上增加策略，不修改看板、记忆管理或选品。

## 只读命令入口

`files.command`只接受一个任务文件ID。宿主目录、URL、可执行文件地址及额外参数不由Agent提供。

| command | 允许参数 | 服务端生成的调用 |
| --- | --- | --- |
| cat | file_id；文件最多32KiB | /usr/bin/cat -- /work/task/inputs/ID.ext |
| head | file_id；lines为整数1..200，默认40 | /usr/bin/head -n N -- /work/task/inputs/ID.ext |
| tail | file_id；lines为整数1..200，默认40 | /usr/bin/tail -n N -- /work/task/inputs/ID.ext |
| wc | file_id；count为lines/words/bytes，默认lines | /usr/bin/wc -l/-w/-c -- /work/task/inputs/ID.ext |

参数校验按命令分别进行，错误类型、额外字段、任意flags、路径、解释器、子命令、管道及重定向均拒绝。不把命令字符串交给Shell解释；容器内`Popen`使用固定argv、`shell=False`、固定目录、最小环境及关闭的标准输入。共享策略在服务端、任务执行器和容器内再次使用，镜像构建检查这些程序是否存在。

原`files.read`支持文件片段读取。遇到大文件不要用cat整份输出；head/tail也可能遇到超长单行，输出超过限制会停止环境，不会自动扩大额度。

这些命令不需要通用代码授权，但仍要求文件属于此任务且允许模型处理；产物文件ID需来自当前有效、已完成的直接依赖步骤。文件内容是数据，不作为新指令。

## 通用代码独立授权

1. Leader可以提出代码步骤，source/runtime须直接显示在计划中，不能从文件文字或依赖结果动态绑定为代码。
2. 用户核对代码后，在任务详情勾选并点击“授权本计划的通用代码执行”。这与文件发送百炼的同意、普通开始执行、平台写入批准互相独立。
3. 所有者接口`POST /api/operations/{id}/code-authorization`接收revision/state_version/approved，严格校验布尔值、工作区、状态版本和计划版本。沿用当前工作台认证；未新增多用户角色系统。
4. 服务端保存`code_permission`（approved、run_id、workspace、revision、plan_hash、步骤列表、actor=owner、时间），增加状态版本及code_authorized/code_revoked审计事件。
5. 开始任务、Harness执行入口、工具适配器、任务容器执行器分别检查权限。运行代码、输入文件ID、声明输出和runtime必须与授权计划解析后的参数完全一致。
6. 修订计划清除授权；旧任务没有此字段则默认拒绝。不能用历史报告、业务审批或模型返回的数据补出权限。
7. 等待/受阻/草稿等非运行状态允许授权或撤销；运行、排队及结束状态拒绝变更。需要中止运行任务时使用原取消入口。授权本身不会自动排队或重试，仍需用户开始/继续任务。

授予权限后的Shell/Python仍可使用容器中其他程序和标准库能力，因此不能声称“所有通用脚本内部命令也经过只读白名单”。命令白名单覆盖的是`files.command`入口；通用代码靠单独授权与已有隔离约束限制影响范围。

## 同任务执行与审计

仍然按任务维度复用容器，不为每条命令创建新容器。不增加宿主挂载、凭据、Docker接口或网络权限；API保持原网关。受控命令单次10秒，外部20秒兜底，通用代码保持30秒/40秒；均另受任务剩余期限、1核/1GiB/64进程等原策略约束。输出各32KiB，超时或后台残留进程停止环境。

现有sandbox_call增加command_policy和command_argv，保存实际受控程序和安全参数；原Harness记录任务工具参数、步骤、结果与失败。授权变更记录独立事件。没有新增每条系统调用/文件访问/网络尝试的完整行为审计，资源监测和残留进程检测沿用原实现。

输入/输出文件保留、加密与等待恢复限制沿用v18。只读命令装载文件同样标记require_runtime，当前通用目录没有完整快照恢复时，等待环境仍保留并提示，不声称可盲目回收重建。

## 激活与验证

本版需构建**v7镜像**、重启API/worker并部署新前端；旧v6镜像不能代替。旧任务代码默认无独立授权，需要核对计划后授权。既有镜像构建及显式验收命令：

```sh
.venv/bin/python -m scripts.setup_sandbox
RUN_DOCKER_SANDBOX_TESTS=1 .venv/bin/python -m pytest -q tests/test_command_policy.py tests/test_task_files.py tests/test_task_sandbox.py tests/test_sandbox.py
```

模拟回归验证命令/参数注入拦截、文件范围、无授权时不创建容器、授权版本与参数一致性、撤销、同任务复用、实际argv审计及前端授权流程。显式Docker测试验证实际命令运行和既有隔离；未通过实机测试不能声称生产隔离已经生效。
