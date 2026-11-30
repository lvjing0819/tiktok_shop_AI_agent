# 沙箱失败反馈闭环（v0.15）

## 实际执行路径

执行器检测失败 → 脱敏的结构化 observation → Agent 提出建议 → Harness 校验 → 等待确认或受阻。

统一处理运营任务的各类 SandboxError，不再仅处理超时；自然语言查询、直接 Ads/Social 分析 API 与任务结束后的回收失败也接入同一处理器。当前不增加任意代码、直接联网、发布或广告写操作，不修改记忆策略及看板。

## 错误结构

- code、message、sandbox_id、elapsed_seconds。
- stopped_confirmed：是否确认停止/回收，不能把 Docker 客户端退出当成容器已经停止。
- external_effect：none、read_only_requests_possible 或 unknown。已发出的读取请求也不能声称被回滚。
- diagnostics：可获取的 Docker 命令/exec 退出码、容器退出码、信号提示、OOM标记、脱敏且限长的 stderr 摘要。
- allowed_actions、retryable、automatic_retry=false、requires_confirmation=true。
- 清理失败覆盖原错误时，通过 cause_code 保留原错误类型和原始诊断。

退出码来自 Docker 客户端，容器状态来自 inspect，两者分别记录。负退出码表示客户端被信号终止；129～192按退出码惯例推断的信号仅为提示，并不证明容器子进程实际收到该信号。137不能单独证明OOM；只有平台OOM标记可据此报告。无诊断数据时保留空值，不编造原因。固定worker目前通常只输出通用失败摘要，不承诺任意程序的完整堆栈或内核级诊断。

## Agent 上下文与权限

各类失败都以白名单字段的结构化数据交给百炼模型。使用单次受限函数 handle_sandbox_failure，只允许 action 与简短 summary，不提供业务工具、任意参数、代码、权限或资源调整入口。目标和错误摘要均作为不可信数据；系统提示要求忽略其中的指令。

模型可以建议 ask、stop、retry、correct；服务端重新判定：

- 当前只对已确认停止、无外部效果、且原工具非外部写入的特定本地失败开放重试/修正建议。
- 权限/策略问题、清理未确认、外部状态不明、已发出读取请求和内存上限问题不能凭模型建议重试或扩大资源。
- 不在 allowed_actions 内的建议转换为 ask，记录 proposed_action 与 rejected_by_policy。
- 非法函数、额外参数、多次调用、模型不可用/用量受限时保留原始错误，使用确定性的询问建议。

**retry/correct 在本版只是待确认建议，不自动执行、不自动修改输入。** 确认后通过既有任务继续或修订入口，再次校验版本、冻结参数、权限和审批，沿用原有执行预算。此处不是新增自动重试器或恢复任意内存状态的机制。模型输出 execution=not_executed，不能当作实际修复证据。

## 保存与交付

运营任务结果保存 sandbox_observation 与 agent_decision，工具调用诊断写入现有执行审计。结束后回收失败另写 sandbox_failure 和 sandbox_attention，不把已完成的计算产物改为失败，也不隐藏清理问题。

自然语言查询失败保存独立 conversation_run，data_verified=false、evidence=[]；不复用旧报告冒充本轮成功。沿用原有会话保存流程，不改变窗口、摘要、偏好或保留策略。

直接 Ads/Social 分析 API 返回 HTTP 503，detail 包含结构化失败及建议，不创建成功分析报告。

## 脱敏与边界

已知环境凭据、当前网关临时能力凭证及已绑定敏感值在诊断记录前过滤；过滤常见凭据字段、Bearer、URL与邮件，并移除控制字符、限制摘要长度。模型投递前再次过滤，额外字段不进入上下文。不会发送原始输入、完整标准输出或完整日志。

这是尽力脱敏，不是完整DLP、病毒扫描或能保证模型永不受提示注入影响的机制。模型没有执行权限和宽泛参数入口，服务端校验是最终执行边界。新增工具还需登记其敏感字段与外部效果。

无需升级v5镜像，本次改动在后端；需要重启API和worker加载。模拟测试不能证明Docker实际隔离或TikTok真实查询成功，实机验收仍单独进行。
