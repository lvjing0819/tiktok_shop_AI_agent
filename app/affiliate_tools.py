"""Only the product-operations role can prepare/start/read these campaigns."""
from app import affiliate_campaigns as campaigns
from app.tool_registry import Tool


def tools():
    identifier={'type':'string','pattern':'^[0-9a-f]{64}$'}
    return [
        Tool('affiliate.prepare','实时核实授权、商品、类目、联系邮箱和额度，冻结达人邀请条件。商品必须由当前任务给出SKU或平台商品ID，不能使用固定商品。默认粉丝至少10001、女装及内衣、标准佣金15%、广告佣金5%、免费样品需卖家审核、每批48至50人。必须明确目标人数或带时区的停止时间。只预检，不发送。',('product',),campaigns.Request.model_json_schema(),campaigns.prepare,effect='draft',timeout_seconds=240,version=campaigns.VERSION),
        Tool('affiliate.invite','启动已完成预检且经过当前计划写入审批的达人邀请任务。参数绑定affiliate.prepare的draft_id、revision和draft_hash。后台仅按冻结条件执行，按同店铺＋达人＋商品排重，先补齐不足48人的批次；每批最多50人，限流退避，未知写入先核实。持续任务最多24小时、最多1500次平台调用；达到人数或停止时间即停止新邀请。返回queued/running只表示任务启动，不能报告邀请成功。',('product',),{'type':'object','properties':{'draft_id':identifier,'revision':{'type':'integer','const':1},'draft_hash':identifier},'required':['draft_id','revision','draft_hash'],'additionalProperties':False},campaigns.start,effect='external_write',timeout_seconds=30,version=campaigns.VERSION),
        Tool('affiliate.status','读取原邀请任务的真实回执、平台核实的去重成功人数、合作ID/人数、待核实状态及CSV下载地址。状态查询不新建邀请，不把启动数或候选数当成功数。',('product',),{'type':'object','properties':{'campaign_id':identifier},'required':['campaign_id'],'additionalProperties':False},campaigns.status,timeout_seconds=30,version=campaigns.VERSION),
    ]
