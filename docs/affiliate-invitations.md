# 商品运营 Agent：达人邀请

`affiliate.prepare`、`affiliate.invite`、`affiliate.status` 仅属于 `product` 角色。商品由每次任务的商家 SKU 或平台商品 ID 指定，流程没有内置店铺、商品、SKU、邮箱、达人名单或类目 ID。

准备工具实时核实当前工作区的独立店铺授权、实际店铺与市场、唯一商品、上架状态、实际类目树、店铺业务联系邮箱和额度。商家 SKU 不能当商品 ID；多商品匹配返回选项。类目 ID 及其全部直接子类目来自平台返回；无法匹配、缺少邮箱或参数有歧义时等待用户确认。

沿用本次已确认的默认业务规则：粉丝至少 10001；女装及内衣；标准佣金 15%、广告佣金 5% 独立设置；邀请截止 2029-12-09（店铺当地时区）；免费样品、卖家审核。可公开配置的条件在准备结果中展开，冻结为 draft_hash，启动时必须审批这些实际条件。样品自动批准不在工具能力范围内。

每次必须给目标人数 `target_count` 或带时区的 `stop_at`。任务最多运行 24 小时、最多进行 1500 次平台调用；这些界限会在准备结果中显示。有限人数必须能精确拆成每批 48–50 人，例如 99=50+49、100=50+50；95 无法满足，返回确认要求，不自行凑数或超发。连续任务不以内置的 100 人为上限。

## 执行与回执

1. 准备工具只读预检，不发送邀请。`affiliate.invite` 是外部写工具，沿用 Harness 的当前版本、计划哈希和已解析参数审批。相同执行标识只启动同一个后台任务。
2. 固定后台服务 `python -m app.affiliate_worker` 随 `scripts/run.py` 启动；使用独立进程和单机文件锁。它只执行已审批、冻结的业务任务，不执行模型代码或任意命令。没有给原只读沙箱 API 网关增加任意写权限。
3. 达人按批准的粉丝数、市场和类目分页搜索；同时携带平台返回的 page_token、search_key，不增加 GMV、销量、性别等限制。全局保留已见标识，游标到尾后同条件重新查询仍排重。
4. 每次写入前实时核查有效合作、额度、商品状态、单个达人资格和整批额度。按店铺＋达人＋商品排重；不够 48 人不新建，先补齐本任务不足的合作，保留已有达人。
5. 写前持久保存唯一名称、完整请求和意图。只有详情接口核实实际名单、两种佣金、商品有效性、截止时间、样品审核后，才增加成功人数。创建成功或启动后台任务本身都不代表全部邀请完成。
6. 网络错误、HTTP 状态、TikTok 业务码分别保存。搜索限流按退避和 Retry-After 重试；明确写入限流也先查询平台，再决定后续重试。超时、内部错误和结果不明只核实原合作，不能直接重发。平台拒绝日期、资格不明或人工改动原合作时转为 needs_review，不擅自更改条件。
7. 停止时间前、HTTP 发送前均检查截止时间。取消或到期不撤回已发邀请；已提交请求继续只读核实。未完成目标、未补齐或未明确写入会如实显示，不算完成。

任务、原始回执及名单使用现有 `records_v2` 的独立 kind 保存并加密；没有新增业务表或修改订单／财务表结构。写入与核实追加最小 agent_event 元数据。后台任务使用独立、准备时可审阅的时间与平台调用上限；父任务的工具调用预算仍用于预检和启动，不授予 Agent 无限循环或任意远程调用。父计划取消、修订或拒绝会阻止新写入。

## 使用

向商品运营 Agent 提出店铺、商品和目标，例如指定“这个店铺的某商家 SKU，按已确认规则邀请 100 人”。Leader 先发现店铺，再 `affiliate.prepare`，将输出的 `draft_id`、`revision`、`draft_hash` 绑定给 `affiliate.invite`。平台 ID、商品名称和实际类目只取 API 返回。后续用 `affiliate.status` 查看原任务。

只读状态：`GET /api/affiliate/campaigns/{campaign_id}`。名单：`GET /api/affiliate/campaigns/{campaign_id}/creators.csv`。停止后续写入：`POST /api/affiliate/campaigns/{campaign_id}/cancel`。这些接口均沿用现有工作区认证。CSV 只包含核实的成功名单；显示文本防止电子表格公式执行，规范 API 原文仍保留在加密记录中。

服务升级需要 API、通用 Agent worker 与 Affiliate worker 加载新代码；不能把模拟测试称为新 Agent 工具已完成真实平台验收。已有独立持续邀请任务不会自动迁移或重复启动；不停止或改动它及订单／财务同步。

本机旧服务由独立进程启动且 Codex 无权控制时，可在本机终端运行 `.venv/bin/python scripts/reload_agent_tools.py`。脚本先核对项目目录、固定模块、独立父进程和任务空闲状态，仅重载 API、通用 Agent worker 和 Affiliate worker；不操作捕获调度器或独立邀请执行器。`--check` 只检查，不发送进程信号。由联合启动器管理或有活动 Agent 任务时拒绝重载，避免停止其他任务。

2026-12-09 本轮加载状态：最终代码版本为 1.0.0。旧 API／通用 worker 的进程控制被执行环境以 Operation not permitted 拒绝，仍需本机重载；不要将旧服务已经显示工具名称视为最终版本已经加载。额外测试服务已收回，独立持续邀请与同步进程保留。邀请工具及对话路由33项测试通过；另两项旧回归失败在基线工具代码中同样复现，未修改其既有行为。新 Agent 工具未额外发送真实邀请验收。

官方接口已核对：

- [搜索达人 202608](https://partner.tiktokshop.com/docv2/page/search-creators-in-creator-marketplace-202608)
- [查询邀请额度 202607](https://partner.tiktokshop.com/docv2/page/get-weekly-creator-outreach-quota-202607)
- [检查资格 202610](https://partner.tiktokshop.com/docv2/page/check-creator-outreach-eligibility-202610)
- [创建定向合作 202508](https://partner.tiktokshop.com/docv2/page/create-target-collaboration-202508)
- [更新定向合作 202508](https://partner.tiktokshop.com/docv2/page/update-target-collaboration-202508)

创建使用 target_commission_rate / shop_ads_commission_rate；更新使用 commission_rate / target_ad_commission_rate；不混用字段。样品始终 has_free_sample=true、is_sample_approval_exempt=false、use_product_sample_setting=false。
