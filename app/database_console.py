"""Workspace-scoped database metadata. No raw payloads, arbitrary SQL or DDL."""
import time
from sqlalchemy import inspect, Table, MetaData, select, func
from app import store

TABLES = {
    'platform_affiliate_orders_v1': ('联盟达人订单表','一笔订单一行；完整保留达人、SKU、内容归因及预估／实际佣金列表，只写实时API返回。','orders'),
    'platform_order_financial_summaries_v1': ('订单财务汇总表','一笔订单一行；订单、SKU列表及结算费用独立列。仅由新原始表生成；补充说明不重复计费。','finance'),
    'platform_order_headers_v1': ('订单表','完整订单公共信息，包括支付、金额、物流等 API 返回。','orders'),
    'platform_order_line_items_v1': ('订单商品明细表','一条平台商品明细一行，保留 SKU 及完整商品明细。','orders'),
    'platform_financial_records_v1': ('原始财务表','一条平台财务流水一行；工作区＋店铺＋transactions[].id唯一，付款单ID及付款时间按结算单关联。','finance'),
    'platform_order_sku_financial_summaries_v1': ('订单＋SKU财务汇总表','按已批准规则记录基础金额、调整明细及净结算。','finance'),
    'platform_orders_v2': ('订单原始旧表','早期订单捕获，保留历史；不是当前完整订单主表。','orders'),
    'platform_financial_transactions_v2': ('平台财务流水旧表','早期财务模型，保留历史。','finance'),
    'platform_order_financial_summaries_v2': ('订单财务汇总旧表','早期订单级财务模型，保留历史。','finance'),
    'order_snapshots_v1': ('订单快照旧表','用于原经营查询的订单快照，不等同于完整原始返回。','orders'),
    'order_financials_v1': ('订单成本录入表','人工记录订单成本及结算数据。','finance'),
    'goods_v1': ('商品资料表','内部商品名称与已确认业务事实。','inventory'),
    'skus_v1': ('SKU资料表','内部商品与商家 SKU 的关联。','inventory'),
    'sku_mappings_v1': ('SKU映射表','关联内部 SKU 与外部渠道编码。','inventory'),
    'warehouses_v1': ('仓库表','仓库名称、国家与类型。','inventory'),
    'warehouse_stock_v1': ('仓库库存表','SKU 实物现货、预留与安全库存。','inventory'),
    'stock_reservations_v1': ('库存预留表','订单关联的库存预留。','inventory'),
    'stock_transfers_v1': ('库存调拨表','仓库之间的 SKU 调拨。','inventory'),
    'inventory_events_v1': ('库存事件表','实物库存操作及关联对象。','inventory'),
    'records_v2': ('通用业务记录表','任务、授权配置、同步状态等分类记录；这里只显示结构和统计。','system'),
    'jobs_v2': ('后台任务表','后台作业状态及执行租约。','system'),
    'audit_events_v1': ('审计事件表','不可修改的历史事件及完整性校验。','system'),
    'analytics_days_v1': ('每日数据覆盖表','按来源、店铺和日期记录覆盖情况。','system'),
    'analytics_entities_v1': ('经营数据缓存','已读取的不同来源经营实体。','system'),
}
FIELDS = {
    'workspace':'工作区ID','shop':'工作区关联标识','shop_id':'平台店铺ID','id':'记录ID',
    'order_id':'订单ID','line_item_id':'平台商品明细ID','sku_id':'SKU ID','seller_sku':'商家SKU编码',
    'create_time':'订单创建时间','order_create_time':'订单创建时间','status':'状态','state':'处理状态',
    'sealed':'加密的完整原始返回','content_hash':'原始内容校验值','source_hash':'来源数据校验值',
    'observed_at':'本地保存／更新观察时间','updated_at':'最近更新时间','created_at':'创建时间',
    'calculated_at':'汇总计算时间','retrieved_at':'读取时间','synced_at':'同步时间',
    'source':'来源类型','source_id':'来源记录ID','statement_id':'结算单ID','transaction_id':'平台流水ID',
    'transaction_type':'API交易类型','type':'交易类型','currency':'币种','quantity':'数量',
    'product_id':'商品ID','product_name':'商品名称','sku_name':'SKU名称','name':'名称',
    'base_revenue_amount':'基础收入','base_fee_tax_amount':'基础费用及税费','base_shipping_cost_amount':'基础运费',
    'base_settlement_amount':'基础净结算','base_statement_id':'基础结算单ID',
    'adjustment_amount':'调整金额合计','adjustment_type':'调整类型','adjustment_statement_id':'调整结算单ID',
    'adjustment_details':'逐条调整明细列表','net_settlement_amount':'合计净结算',
    'kind':'记录类别','payload':'结构化记录内容','revision':'版本号','code':'SKU编码／原因代码',
    'facts':'商品业务事实','warehouse_id':'仓库ID','country':'国家代码','on_hand':'实物现货数量',
    'warehouse_reserved':'仓库预留数量','safety_stock':'安全库存','lease':'租约到期时间','token':'租约校验标识',
    'day':'统计日期','zone':'店铺时区','complete':'数据完整性标识','evidence':'来源证据',
    'run_id':'关联运行ID','event_id':'事件ID','seq':'审计序号','event_hash':'当前事件校验值',
    'prev_hash':'前序事件校验值','mac':'消息认证码','key_id':'签名密钥标识',
}
from app.order_financial_summary import NAMES as SUMMARY_NAMES, FIELD_SPEC as SUMMARY_FIELDS
FIELDS.update(SUMMARY_NAMES)


def catalog(workspace):
    from app.field_catalog import names_scope
    with names_scope(workspace):return _catalog(workspace)


def _catalog(workspace):
    rows=[]
    # Introspect only the configured project database; never accept SQL or paths.
    with store.db() as conn:
        inspector=inspect(conn)
        for name in sorted(inspector.get_table_names()):
            table=Table(name,MetaData(),autoload_with=conn)
            scope=next((table.c[k] for k in ('workspace','workspace_id','shop') if k in table.c),None)
            known=name in TABLES
            scoped=scope is not None and known
            count=None;updated=None
            if scoped:
                count=conn.execute(select(func.count()).select_from(table).where(scope==workspace)).scalar_one()
                time_col=next((k for k in ('observed_at','updated_at','calculated_at','retrieved_at','synced_at') if k in table.c),None)
                if time_col:
                    updated=conn.execute(select(func.max(table.c[time_col])).where(scope==workspace)).scalar_one()
            label,description,category=TABLES.get(name,(name,'系统内部表；未配置工作区统计规则，仅展示结构。','system'))
            columns=[{'name':c.name,'description':__import__('app.field_catalog',fromlist=['label']).label(name,c.name),
                      'type':str(c.type),'primary_key':bool(c.primary_key),'nullable':bool(c.nullable)} for c in table.columns]
            if name == 'platform_order_financial_summaries_v1':
                source_fields = {v['column']: v for v in SUMMARY_FIELDS}
                for column in columns:
                    spec = source_fields.get(column['name'])
                    if spec: column.update(source_path=spec['path'], contributory=spec['contributory'])
            rows.append({'name':name,'label':label,'description':description,'category':category,'row_count':count,
                         'updated_at':updated,'columns':columns,'column_count':len(columns),
                         'primary_key':[c['name'] for c in columns if c['primary_key']],
                         'scope':'current_workspace' if scoped else 'schema_only'})
    order=list(TABLES)
    rows.sort(key=lambda t:order.index(t['name']) if t['name'] in TABLES else len(order))
    return {'tables':rows,'table_count':len(rows),'workspace':workspace,'retrieved_at':time.time(),'read_only':True,'api_fields':__import__('app.field_catalog',fromlist=['listing']).listing(workspace)['items']}


async def catalog_tool(ctx,args):
    value=catalog(ctx['workspace'])
    api_names=value.pop('api_fields',[])
    value['api_field_count']=len(api_names)
    if args.get('table'):
        value={**value,'tables':[t for t in value['tables'] if t['name']==args['table']]}
    return {'status':'completed','data':value,'data_verified':True,'summary':'已读取当前数据库真实表结构及工作区统计。','evidence':[]}


def tools():
    from app.tool_registry import Tool
    return [Tool('database.catalog','只读查询当前工作区数据库目录、字段含义、唯一键、行数和本地更新时间；不返回凭据或原始正文。',
        ('product','content','ads'),{'type':'object','properties':{'table':{'type':'string','maxLength':120}},'additionalProperties':False},catalog_tool),
        Tool('database.field_catalog','读取已登记API字段中文名称、原始字段路径及名称版本；无业务值。',('product','content','ads'),{'type':'object','properties':{'table':{'type':'string','maxLength':120}},'additionalProperties':False},field_catalog_tool),
        Tool('database.field_name','维护已登记字段的中文名称，仅改术语目录，不修改原始数据、字段类型或规则；需先读取名称版本。',('product',),{'type':'object','properties':{'table':{'type':'string','maxLength':120},'field':{'type':'string','maxLength':500},'name':{'type':'string','maxLength':60},'version':{'type':'string','maxLength':100}},'required':['table','field','name','version'],'additionalProperties':False},field_name_tool,effect='draft')]


async def field_catalog_tool(ctx,args):
    from app.field_catalog import listing
    return {'status':'completed','data':listing(ctx['workspace'],args.get('table')),'data_verified':True,'summary':'已读取系统维护的中文字段名称和原始路径，不包含业务值。','evidence':[]}


async def field_name_tool(ctx,args):
    from app.field_catalog import maintain_name
    result=maintain_name(ctx['workspace'],args['table'],args['field'],args['name'],args['version'],ctx.get('assert_current'))
    return {'status':'completed','data':result,'data_verified':True,'summary':'已更新字段中文名称，未改变数据、权限或更新规则。','evidence':[]}
