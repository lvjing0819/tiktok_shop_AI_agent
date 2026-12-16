"""API field terminology, independent of visibility and execution permissions."""
import json
import re
import time
from functools import lru_cache
from pathlib import Path

CATALOG=Path(__file__).with_name('api_field_names.json')
ORDER='platform_order_headers_v1'
ITEM='platform_order_line_items_v1'
IDENTITY={'create_time','order_create_time','id','order_id','line_item_id','shop_id','workspace','workspace_id','sku_id','product_id','statement_id','transaction_id'}
SENSITIVE=re.compile(r'(?:access_token|refresh_token|app_secret|api_key|password|payment_auth_code|buyer_email|buyer_message|recipient_address|phone_number|first_name|last_name|full_address|address_line|address_detail|postal_code|user_id)',re.I)
MONEY=re.compile(r'(?:amount|price|discount|commission|fee|tax|payment$|currency$|quantity$)',re.I)
NAMES={
'id':'平台记录标识','order_id':'订单标识','line_item_id':'订单商品明细标识','shop_id':'店铺标识','workspace':'工作区','workspace_id':'工作区标识',
'sku_id':'SKU标识','product_id':'商品标识','statement_id':'结算单标识','transaction_id':'财务流水标识',
'authentication_required':'是否需要身份验证','buyer_email':'买家邮箱','buyer_message':'买家留言',
'cancel_order_sla_time':'取消订单时限','cancel_reason':'取消原因','cancel_time':'取消时间','cancellation_initiator':'取消发起方',
'channel_entity_national_registry_id':'渠道主体国家登记标识','collection_due_time':'揽收截止时间','collection_time':'实际揽收时间',
'commerce_platform':'交易平台','create_time':'创建时间','order_create_time':'订单创建时间','delivery_option_id':'配送选项标识',
'delivery_option_name':'配送选项名称','delivery_type':'配送类型','delivery_time':'送达时间','fast_collection_sla_time':'快速揽收时限',
'fast_rts_sla_time':'快速备货时限','fulfillment_type':'履约类型','has_updated_recipient_address':'收件地址是否已更新',
'is_buyer_request_cancel':'买家是否申请取消','is_cod':'是否货到付款','is_on_hold_order':'是否暂挂订单',
'is_refundable_sample':'是否可退款样品','is_replacement_order':'是否补发订单','is_sample_order':'是否样品订单',
'order_type':'订单类型','packages':'包裹列表','package_id':'包裹标识','paid_time':'支付时间','payment':'支付信息',
'buyer_service_fee':'买家服务费','currency':'币种','original_shipping_fee':'原始运费','original_total_product_price':'原始商品总价',
'platform_discount':'平台优惠','product_tax':'商品税费','seller_discount':'商家优惠','shipping_fee':'运费',
'shipping_fee_cofunded_discount':'共同承担的运费优惠','shipping_fee_platform_discount':'平台运费优惠',
'shipping_fee_seller_discount':'商家运费优惠','shipping_fee_tax':'运费税费','sub_total':'小计','tax':'税费','total_amount':'总金额',
'payment_auth_code':'支付授权码','payment_method_code':'支付方式代码','payment_method_name':'支付方式名称',
'recipient_address':'收件地址信息','address_detail':'地址详情','address_line1':'地址第一行','address_line2':'地址第二行',
'address_line3':'地址第三行','address_line4':'地址第四行','delivery_preferences':'配送偏好','drop_off_location':'投递位置',
'district_info':'行政区划信息','address_level':'行政区划层级','address_level_name':'行政区划层级名称','address_name':'行政区划名称',
'iso_code':'ISO代码','first_name':'名字','first_name_local_script':'本地文字名字','last_name':'姓氏','last_name_local_script':'本地文字姓氏',
'full_address':'完整地址','name':'名称','phone_number':'电话号码','postal_code':'邮政编码','region_code':'地区代码',
'request_cancel_time':'申请取消时间','rts_sla_time':'备货时限','rts_time':'备货完成时间','shipping_due_time':'发货截止时间',
'shipping_provider':'物流服务商','shipping_provider_id':'物流服务商标识','shipping_provider_name':'物流服务商名称',
'shipping_type':'运输类型','status':'订单状态','tracking_number':'运单号','tts_sla_time':'交运时限','update_time':'平台更新时间',
'user_id':'用户标识','warehouse_id':'仓库标识','display_status':'商品展示状态','gift_retail_price':'赠品零售价','is_gift':'是否赠品',
'original_price':'原价','package_status':'包裹状态','product_name':'商品名称','sale_price':'成交价','seller_sku':'商家SKU编码',
'shipping_vat_amount':'运费增值税金额','shipping_vat_rate':'运费增值税税率','sku_image':'SKU图片','sku_name':'SKU名称','sku_type':'SKU类型',
'record':'平台原始记录','context':'查询上下文','sku_transactions':'SKU财务明细','fee_tax_amount':'SKU费用及税费金额',
'fee_and_tax_amount':'订单费用及税费金额','revenue_amount':'收入金额','settlement_amount':'净结算金额','shipping_cost_amount':'物流费用金额',
'fee_tax_breakdown':'费用及税费明细','fee':'费用','revenue_breakdown':'收入明细','shipping_cost_breakdown':'物流费用明细',
'quantity':'数量','total_count':'总记录数','supplementary_component':'补充费用组成','type':'交易类型',
'affiliate_commission_amount':'联盟佣金','affiliate_ads_commission_amount':'联盟广告佣金',
'affiliate_commission_amount_before_pit':'扣除个人所得税前联盟佣金','affiliate_commission_deposit':'联盟佣金暂存额',
'affiliate_commission_release':'联盟佣金释放额','affiliate_partner_commission_amount':'联盟合作伙伴佣金',
'platform_commission_amount':'平台佣金','transaction_fee_amount':'交易手续费','refund_administration_fee_amount':'退款管理费',
'subtotal_before_discount_amount':'优惠前商品小计','refund_subtotal_before_discount_amount':'优惠前退款小计',
'seller_discount_amount':'商家优惠金额','seller_discount_refund_amount':'商家优惠返还金额',
'actual_shipping_fee_amount':'实际运费','customer_paid_shipping_fee_amount':'买家支付运费','return_shipping_fee_amount':'退货运费',
'referral_fee_amount':'推荐服务费','total':'合计','created_at':'创建时间','updated_at':'更新时间','source':'数据来源',
'payload':'结构化内容','sealed':'加密原始内容','fields':'字段列表','token':'令牌','enabled':'是否启用','version':'版本',
}
WORDS=dict(zip(
'amount actual adjustment ads affiliate ai amplification anti app article autopilot auto before bonus brand business buyer campaign cashback category cedular claim cod cofunded commission component cost coupon cps credit customer customs deposit distant dt duty dynamic epr exchange external failed fault fbt fbm fee fix flash free fuel funded fulfillment funded gift gmv growth gst guarantee handling hazmat import incentive income infrastructure installation insurance international isr item iva key label leg live logistics mall managed marketing max merchant new non noncompliance offset order overall paid partner paylater per period pit platform pob post pre product promo promotion rate referral refund refunded reimbursement release replacement resource retail return revenue sales seller semi service sfp shipping shop shoppable signature smart sold special specials sp spoint sst standard store subtotal subsidy supplementary surcharge tap target tax tiktok total transaction tsp user vat video vn voucher withheld xtra weight dimension id code time name updated observed calculated retrieved synced lease state kind hash base net balance safety stock reserved warehouse country zone complete evidence origin cursor checked last next policy rule review action status record scope generation nullable primary parent'.split(),
'金额 实际 调整 广告 联盟 AI 放大 反 应用 条款 自动运营 自动 之前 奖励 品牌 业务 买家 活动 返现 类目 分类税 申领 货到付款 共同承担 佣金 组成 成本 优惠券 CPS 信用 客户 海关 暂存 偏远 DT 关税 动态 EPR 换货 外部 失败 责任 FBT FBM 费用 固定 限时 免费 燃油 资助 履约 资助 赠品 GMV 增长 商品服务税 保障 处理 危险品 进口 激励 所得 基础设施 安装 保险 国际 ISR 商品 IVA 重点 标签 分段 直播 物流 商城 托管 营销 Max 商家 新 非 不合规 抵扣 订单 整体 已付 合作伙伴 先买后付 每笔 期间 个人所得税 平台 POB 发布 预售 商品 促销 推广 比率 推荐 退款 已退款 赔付 释放 补发 资源 零售 退货 收入 销售 商家 半 服务 SFP 运输 店铺 可购物 签收 智能 已售 专项 特卖 SP 积分 销售服务税 标准 店铺 小计 补贴 补充 附加 TAP 目标 税费 TikTok 合计 交易 TSP 用户 增值税 视频 越南 优惠券 Xtra 预扣 重量 尺寸 标识 代码 时间 名称 更新 观察 计算 读取 同步 租约 处理状态 类别 校验值 基础 净额 余额 安全 库存 预留 仓库 国家 时区 完整 证据 来源 游标 核验 最近 下次 策略 规则 审核 动作 状态 记录 范围 代次 可为空 主键 上级'.split()))

WORDS.update({'22':'第22条','ad':'广告','breakdown':'明细','cancel':'取消','card':'卡','cfp':'CFP','clearance':'清关',
'confirmation':'确认','creator':'达人','delivery':'配送','discount':'优惠','dumping':'倾销','led':'主导','note':'备注','package':'包裹',
'page':'分页','payable':'应付','payment':'支付','program':'项目','reserve':'预留金','room':'房间','self':'自行','settlement':'结算','statement':'结算单','token':'令牌','type':'类型',
'sealed':'加密','change':'变更','changes':'变更列表','evidence':'证据','public':'公开','signature':'签名','fingerprint':'指纹','sequence':'序号','previous':'上一条','actor':'操作者','resource':'资源','decision':'决策','event':'事件','events':'事件','head':'头部','root':'根节点','attempt':'尝试','run':'任务运行','step':'执行步骤','identity':'身份','reason':'原因','error':'错误','description':'说明','expiry':'到期','expires':'到期','checksum':'校验值','hash':'哈希值','data':'数据','date':'日期','index':'索引','snapshot':'快照','result':'结果','reserved':'预留','free':'免费','channel':'渠道','created':'创建','modified':'修改','count':'数量','ids':'标识列表','parent':'上级','key':'键','owner':'所属方','permission':'权限','permissions':'权限列表','rights':'权限','nonce':'随机校验码','account':'账户','at':'时间','compensation':'赔付','destination':'目标','entity':'实体','generated':'生成','ns':'命名空间','operation':'操作','protocol':'协议','received':'接收','recorded':'记录','ref':'引用','sku':'SKU','source':'来源'})


@lru_cache(maxsize=1)
def seed():
    entries = json.loads(CATALOG.read_text()) if CATALOG.exists() else {}
    entries.update({
        'platform_financial_records_v1.id':{'name':'平台财务流水ID','source_path':'transactions[].id'},
        'platform_financial_records_v1.statement_id':{'name':'结算单ID','source_path':'data.id'},
        'platform_financial_records_v1.payment_id':{'name':'付款单ID','source_path':'statements[].payment_id'},
        'platform_financial_records_v1.payment_time':{'name':'付款时间','source_path':'statements[].payment_time'},
    })
    # Derived columns participate in the same maintained terminology catalog.
    from app import order_financial_summary as summary
    by_column = {v['column']: v for v in summary.FIELD_SPEC}
    for column in summary.summaries.c:
        name = summary.NAMES.get(column.name) or NAMES.get(column.name)
        if name:
            entries.setdefault(summary.TABLE_NAME + '.' + column.name, {'name': name,
                'source_path': by_column.get(column.name, {}).get('path')})
    from app import affiliate_orders as affiliate
    for column, name in affiliate.NAMES.items():
        entries.setdefault(affiliate.TABLE_NAME+'.'+column, {'name':name})
    entries.setdefault(affiliate.TABLE_NAME+'.id', {'name':'订单ID'})
    for field, name in affiliate.SKU_NAMES.items():
        entries.setdefault(affiliate.TABLE_NAME+'.skus[].'+field, {'name':name})
    return entries


def spec(table,path):
    entry=seed().get(table+'.'+path) or seed().get('*.'+path)
    leaf=re.sub(r'\[\d*\]','[]',path).split('.')[-1].removesuffix('[]')
    contextual=('订单标识' if table==ORDER and path=='id' else '平台商品明细标识' if table==ITEM and path=='id' else '包裹标识' if path.endswith('packages[].id') else '订单创建时间' if table==ORDER and path=='create_time' else '结算状态' if 'financ' in table and leaf=='status' else None)
    exact=seed().get(table+'.'+path)
    override=_name_scope.get().get((table,path))
    name=override or (exact or {}).get('name') or contextual or (entry or {}).get('name') or NAMES.get(leaf)
    if not name:
        words=leaf.split('_');name=''.join(WORDS.get(w,w.upper()) for w in words)
        if not re.search('[\u4e00-\u9fff]',name):name=name+'属性'
    category='identity' if leaf in IDENTITY else 'sensitive' if SENSITIVE.search(path) else 'money' if MONEY.search(leaf) else 'time' if leaf.endswith(('_time','_at')) else 'mutable'
    if table not in (ORDER,ITEM):category='immutable_finance' if 'financ' in table or 'transaction' in table else category
    return {'name':name,'field':path,'table':table,'category':category,'source':'agent_maintained_terminology' if override else 'maintained_catalog' if entry else 'system_terms'}


def label(table,path):return spec(table,path)['name']


def visible(table,path,value):
    if spec(table,path)['category']=='sensitive' or re.search(r'(?:secret|password|token|api_key)',path,re.I):return '已脱敏'
    if isinstance(value,dict):return {k:visible(table,path+'.'+k,v) for k,v in value.items()}
    if isinstance(value,list):return [visible(table,path+'[]',v) for v in value]
    return value


def reviewable(table,path,value):
    if spec(table,path)['category'] in ('identity','sensitive','immutable_finance'):return False
    if isinstance(value,dict):return all(reviewable(table,path+'.'+k,v) for k,v in value.items())
    if isinstance(value,list):return False  # Array identities need a separate business decision.
    return value is None or isinstance(value,(str,int,float,bool))


def register(conn,workspace,table,value,prefix=''):
    """Record names and shapes only, never API values, for automatic maintenance."""
    from app import store,completion_review as cr
    from sqlalchemy import select
    cache=conn.info.get('api_field_registration_cache')
    if not cache or cache[0] is not conn.get_transaction():
        cache=(conn.get_transaction(),{});conn.info['api_field_registration_cache']=cache
    if workspace not in cache[1]:cache[1][workspace]={r[0] for r in conn.execute(select(store.records.c.id).where(store.records.c.kind=='api_field_name',store.records.c.shop==workspace))}
    seen=cache[1][workspace]
    if isinstance(value,dict):
        for key,item in value.items():
            path=(prefix+'.' if prefix else '')+key;metadata=spec(table,path)
            legacy=cr.checksum([table,path])
            identity=legacy if legacy in seen else cr.checksum([workspace,table,path])
            if identity not in seen:
                store.put(conn,'api_field_name',{'id':identity,**metadata,'type':type(item).__name__,'first_seen_at':time.time()},workspace)
                seen.add(identity)
            if isinstance(item,(dict,list)):register(conn,workspace,table,item,path)
    elif isinstance(value,list):
        for item in value:register(conn,workspace,table,item,prefix+'[]')


def diff_tree(table,path,before,after):
    """Every shown leaf has its Chinese name, original path and masked values."""
    if spec(table,path)['category']=='sensitive':return []
    if not isinstance(before,(dict,list)) and not isinstance(after,(dict,list)):return []
    rows=[]
    def walk(a,b,p):
        if spec(table,p)['category']=='sensitive':
            if a!=b:rows.append({'field':p,'label':label(table,p),'before':'已脱敏','after':'已脱敏','is_time':False})
        elif isinstance(a,dict) or isinstance(b,dict):
            av=a if isinstance(a,dict) else {};bv=b if isinstance(b,dict) else {}
            for key in sorted(set(av)|set(bv)):walk(av.get(key),bv.get(key),p+'.'+key)
        elif isinstance(a,list) or isinstance(b,list):
            av=a if isinstance(a,list) else [];bv=b if isinstance(b,list) else []
            for i in range(max(len(av),len(bv))):walk(av[i] if i<len(av) else None,bv[i] if i<len(bv) else None,p+'['+str(i)+']')
        elif a!=b:rows.append({'field':p,'label':label(table,p),'before':visible(table,p,a),'after':visible(table,p,b),'is_time':p.endswith(('_time','_at'))})
    walk(before,after,path)
    return rows


def listing(workspace,table=None):
    from app import store,completion_review as cr
    rows={}
    for key,value in seed().items():
        if key.startswith('*.'):continue
        # Longest known table prefix: API paths can themselves contain dots.
        name,path=key.split('.',1)
        if table and name!=table:continue
        meta=spec(name,path);rows[(name,path)]={'id':cr.checksum([workspace,name,path]),**meta,'revision':0}
    for row in store.list_records('api_field_name',workspace):
        if not table or row['table']==table:rows[(row['table'],row['field'])]=row
    result=[]
    for row in rows.values():
        item=dict(row);item['version']=cr.checksum([item['table'],item['field'],item['name'],item.get('revision',0)])
        result.append(item)
    return {'items':sorted(result,key=lambda r:(r['table'],r['field'])),'count':len(result),'values_included':False}


def maintain_name(workspace,table,path,name,expected,assert_current=None):
    from app import store,completion_review as cr
    name=name.strip()
    if not re.search('[\u4e00-\u9fff]',name) or len(name)>60 or name in {'其他字段','未知字段','待补充中文说明'} or re.search(r'[\x00-\x1f]',name):raise ValueError('请提供明确的中文字段名称')
    current=next((r for r in listing(workspace,table)['items'] if r['field']==path),None)
    if not current:raise LookupError('字段尚未登记')
    if current['version']!=expected:raise ValueError('中文名称版本已变化，请重新读取')
    with store.db(write=True) as conn:
        if assert_current:assert_current(conn)
        latest=store.get(current['id'],'api_field_name',workspace,conn) or current
        version=cr.checksum([latest['table'],latest['field'],latest['name'],latest.get('revision',0)])
        if version!=expected:raise ValueError('中文名称版本已变化')
        revised={**latest,'name':name,'revision':latest.get('revision',0)+1,'updated_at':time.time(),'source':'agent_maintained_terminology'}
        revised.pop('version',None)
        store.put(conn,'api_field_name',revised,workspace)
        store.put(conn,'api_field_name_revision',{'id':cr.checksum([current['id'],revised['revision']]),'field':path,'table':table,
            'before':latest['name'],'after':name,'revision':revised['revision'],'updated_at':time.time()},workspace)
    return {'field':path,'table':table,'name':name,'business_data_changed':False,'rules_changed':False}


from contextlib import contextmanager
from contextvars import ContextVar
_name_scope=ContextVar('api_field_names_scope',default={})


@contextmanager
def names_scope(workspace):
    from app import store
    token=_name_scope.set({(r['table'],r['field']):r['name'] for r in store.list_records('api_field_name',workspace)})
    try:yield
    finally:_name_scope.reset(token)
