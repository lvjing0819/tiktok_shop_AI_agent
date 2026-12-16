"""Order-grain canonical data and immutable platform financial transactions.

Business keys are database primary keys. Different content under an existing key
is an error, never an upsert. Only derived summaries may be recalculated.
"""
import hashlib
import json
import re
import time
from decimal import Decimal, InvalidOperation
from sqlalchemy import Table, Column, String, Text, Float, UniqueConstraint, select, update
from app import store, shop_api

orders = Table('platform_orders_v2', store.metadata,
    Column('workspace',String(64),primary_key=True),Column('shop_id',String(40),primary_key=True),
    Column('order_id',String(40),primary_key=True),Column('create_time',Float,nullable=False),
    Column('status',String(40)),Column('currency',String(3)),Column('sealed',Text,nullable=False),
    Column('content_hash',String(64),nullable=False),Column('observed_at',Float,nullable=False))
transactions = Table('platform_financial_transactions_v2', store.metadata,
    Column('workspace',String(64),primary_key=True),Column('shop_id',String(40),primary_key=True),
    Column('statement_id',String(40),primary_key=True),Column('transaction_id',String(40),primary_key=True),
    Column('order_id',String(40),index=True),Column('type',String(80)),Column('currency',String(3),nullable=False),
    Column('statement_generated_at',Float),Column('compensation_time',Float),
    Column('sealed',Text,nullable=False),Column('content_hash',String(64),nullable=False),
    Column('observed_at',Float,nullable=False),UniqueConstraint('workspace','shop_id','transaction_id'))
summaries = Table('platform_order_financial_summaries_v2', store.metadata,
    Column('workspace',String(64),primary_key=True),Column('shop_id',String(40),primary_key=True),
    Column('order_id',String(40),primary_key=True),Column('create_time',Float,nullable=False),
    Column('currency',String(3)),Column('payload',Text,nullable=False),
    Column('source_hash',String(64),nullable=False),Column('calculated_at',Float,nullable=False))


class LedgerError(ValueError):pass
class IdentityConflict(LedgerError):
    def __init__(self,table,key,fields):
        self.table,self.key,self.fields=table,key,fields
        super().__init__(f'{table} 同一业务唯一键内容不同，停止写入；变更字段：'+', '.join(fields))


def encoded(data):return json.dumps(data,ensure_ascii=False,sort_keys=True,separators=(',',':'),allow_nan=False)
def digest(data):return hashlib.sha256(encoded(data).encode()).hexdigest()
def seal(data):return shop_api.cipher().encrypt(encoded(data).encode()).decode()
def unseal(data):return json.loads(shop_api.cipher().decrypt(data.encode()))
def identifier(value,label):
    if not isinstance(value,str) or not re.fullmatch(r'[0-9]{1,40}',value):raise LedgerError(label+'缺少有效平台标识')
    return value

def timestamp(value,label):
    if value is None:return None
    if isinstance(value,bool) or not isinstance(value,(int,float)) or not 0<value<1e12:raise LedgerError(label+'格式无效')
    return value

def key_clause(table,workspace,shop_id,**ids):
    return (table.c.workspace==workspace,table.c.shop_id==shop_id,*(table.c[k]==v for k,v in ids.items()))

def immutable_insert(conn,table,values,key):
    old=conn.execute(select(table).where(*key).with_for_update()).mappings().first()
    if old:
        if old['content_hash']!=values['content_hash']:
            before,after=unseal(old['sealed']),unseal(values['sealed'])
            changed=[k for k in set(before)|set(after) if before.get(k)!=after.get(k)]
            raise IdentityConflict(table.name,{k:values[k] for k in table.primary_key.columns.keys()},sorted(changed))
        return False
    conn.execute(table.insert().values(**values));return True


def validate_items(order):
    items=order.get('line_items')
    if not isinstance(items,list):raise LedgerError('订单没有完整商品明细列表')
    seen=set()
    for item in items:
        if not isinstance(item,dict):raise LedgerError('商品明细格式无效')
        identity=identifier(item.get('id'),'订单明细 ID')
        identifier(item.get('sku_id'),'SKU ID')
        if identity in seen:raise IdentityConflict('order_line_items',{'order_id':order['id'],'line_id':identity},['重复平台明细 ID'])
        seen.add(identity)
    return items


def record_order(conn,workspace,shop_id,order,observed_at=None):
    from app.order_financial_summary import active as summary_active
    if summary_active(workspace, shop_id, conn): raise LedgerError('订单已切换至新汇总表，旧订单写入已停止')
    identity=identifier(order.get('id'),'订单 ID');validate_items(order)
    created=timestamp(order.get('create_time'),'订单创建时间')
    if created is None:raise LedgerError('订单创建时间缺失')
    currency=(order.get('payment') or {}).get('currency')
    data={'order':order}
    values={'workspace':workspace,'shop_id':shop_id,'order_id':identity,'create_time':created,
        'status':order.get('status'),'currency':currency,'sealed':seal(data),'content_hash':digest(data),
        'observed_at':observed_at or time.time()}
    inserted=immutable_insert(conn,orders,values,key_clause(orders,workspace,shop_id,order_id=identity))
    if inserted:rebuild(conn,workspace,shop_id,identity)
    return inserted


def record_transaction(conn,workspace,shop_id,statement_id,transaction,*,currency,statement_generated_at=None,observed_at=None):
    from app.order_financial_summary import active as summary_active
    if summary_active(workspace, shop_id, conn): raise LedgerError('订单已切换至新汇总表，旧财务写入已停止')
    statement_id=identifier(statement_id,'账单 ID');identity=identifier(transaction.get('id'),'平台财务记录 ID')
    order=transaction.get('order_id');adjustment=transaction.get('adjustment_order_id')
    if order and adjustment and order!=adjustment:raise LedgerError('财务记录的订单关联字段不一致，停止关联')
    related=order or adjustment
    if related:related=identifier(related,'财务关联订单 ID')
    if not isinstance(currency,str) or not re.fullmatch(r'[A-Z]{3}',currency):raise LedgerError('账单币种缺失')
    if transaction.get('currency') not in (None,'',currency):raise LedgerError('流水币种与账单币种不一致')
    # Only an explicit compensation timestamp can populate compensation_time.
    # Statement creation and synchronization times are separately named fields.
    compensated=timestamp(transaction.get('compensation_time'),'平台赔付发生时间')
    generated=timestamp(statement_generated_at,'账单生成时间')
    data={'transaction':transaction,'currency':currency,'statement_generated_at':generated}
    values={'workspace':workspace,'shop_id':shop_id,'statement_id':statement_id,'transaction_id':identity,
        'order_id':related,'type':transaction.get('type'),'currency':currency,'statement_generated_at':generated,
        'compensation_time':compensated,'sealed':seal(data),'content_hash':digest(data),'observed_at':observed_at or time.time()}
    prior=conn.execute(select(transactions.c.statement_id).where(transactions.c.workspace==workspace,transactions.c.shop_id==shop_id,transactions.c.transaction_id==identity)).scalar_one_or_none()
    if prior is not None and prior!=statement_id:
        raise IdentityConflict(transactions.name,{'workspace':workspace,'shop_id':shop_id,'transaction_id':identity},['同一平台财务记录 ID 出现在不同账单'])
    inserted=immutable_insert(conn,transactions,values,key_clause(transactions,workspace,shop_id,statement_id=statement_id,transaction_id=identity))
    if inserted and related:rebuild(conn,workspace,shop_id,related)
    return inserted


def number(value):
    try:
        n=Decimal(str(value))
        return n if n.is_finite() else None
    except (InvalidOperation,ValueError):return None


def rebuild(conn,workspace,shop_id,order_id):
    from app.order_financial_summary import active as summary_active
    if summary_active(workspace, shop_id, conn): return None
    order=conn.execute(select(orders).where(*key_clause(orders,workspace,shop_id,order_id=order_id))).mappings().first()
    if not order:return None
    raw=unseal(order['sealed'])['order'];items=validate_items(raw);skus={}
    for item in items:
        quantity=item.get('unit_count')
        if quantity is None:
            physical=item.get('sub_item_info')
            quantity=len(physical) if isinstance(physical,list) and physical else 1
        if isinstance(quantity,bool) or not isinstance(quantity,int) or quantity<1:raise LedgerError('商品数量格式无效')
        row=skus.setdefault(item['sku_id'],{'sku_id':item['sku_id'],'quantity':0,'line_item_ids':[],
            'product_id':item.get('product_id'),'sku_name':item.get('sku_name'),'seller_sku':item.get('seller_sku')})
        for field in ('product_id','seller_sku'):
            if row[field] is not None and item.get(field) is not None and row[field]!=item[field]:
                raise IdentityConflict('order_sku_group',{'order_id':order_id,'sku_id':item['sku_id']},[field])
        row['quantity']+=quantity;row['line_item_ids'].append(item['id'])
    flows=conn.execute(select(transactions).where(*key_clause(transactions,workspace,shop_id,order_id=order_id))
        .order_by(transactions.c.statement_id,transactions.c.transaction_id)).mappings().all()
    totals={'order_settlement':Decimal(0),'order_adjustments':Decimal(0),'net':Decimal(0)}
    known={k:True for k in totals}; adjustments=[];fingerprints=[order['content_hash']]
    for flow in flows:
        if flow['currency']!=order['currency']:raise LedgerError('订单与关联财务币种不同，停止汇总')
        tx=unseal(flow['sealed'])['transaction'];value=number(tx.get('settlement_amount'))
        part='order_settlement' if tx.get('type')=='ORDER' else 'order_adjustments'
        if value is None:known[part]=False;known['net']=False
        else:totals[part]+=value;totals['net']+=value
        fingerprints.append(flow['content_hash'])
        if part=='order_adjustments':adjustments.append({'statement_id':flow['statement_id'],
            'transaction_id':flow['transaction_id'],'type':flow['type'],'amount':tx.get('settlement_amount'),
            'compensation_time':flow['compensation_time'],'statement_generated_at':flow['statement_generated_at'],
            'first_observed_at':flow['observed_at']})
    result={'order_id':order_id,'shop_id':shop_id,'create_time':order['create_time'],'currency':order['currency'],
        'sku_items':list(skus.values()),'quantity':sum(s['quantity'] for s in skus.values()),
        **{k:format(v,'f') if flows and known[k] else None for k,v in totals.items()},
        'financial_record_count':len(flows),'order_level_adjustments':adjustments,
        'coverage':'observed_records_only','note':'金额为已获取的关联流水合计；完整性须结合财务同步状态。'}
    fingerprint=digest(fingerprints)
    clause=key_clause(summaries,workspace,shop_id,order_id=order_id)
    old=conn.execute(select(summaries.c.source_hash).where(*clause)).scalar_one_or_none()
    if old==fingerprint:return result
    values={'workspace':workspace,'shop_id':shop_id,'order_id':order_id,'create_time':order['create_time'],
        'currency':order['currency'],'payload':encoded(result),'source_hash':fingerprint,'calculated_at':time.time()}
    if old is None:conn.execute(summaries.insert().values(**values))
    else:conn.execute(update(summaries).where(*clause).values(**values))
    return result


def ingest_statement(conn,workspace,shop_id,data,statement_id):
    if data.get('id') not in (None,statement_id):raise LedgerError('返回账单 ID 与请求不一致')
    rows=data.get('transactions')
    if rows is None and data.get('total_count')==0:rows=[]
    if not isinstance(rows,list):raise LedgerError('账单没有返回有效流水列表')
    seen=set()
    for row in rows:
        if not isinstance(row,dict):raise LedgerError('财务流水格式无效')
        identity=identifier(row.get('id'),'平台财务记录 ID')
        if identity in seen:raise IdentityConflict('statement_response',{'statement_id':statement_id,'transaction_id':identity},['响应中重复流水 ID'])
        seen.add(identity)
    for row in rows:record_transaction(conn,workspace,shop_id,statement_id,row,
        currency=data.get('currency'),statement_generated_at=data.get('create_time'))


def dashboard_snapshot(workspace,shop_id,source,window,zone):
    """Publish only after the latest full raw capture for this shop succeeded."""
    if source not in ('orders','finance') or not zone:return None
    runs=[r for r in store.list_records('canonical_sync',workspace) if r.get('shop_id')==shop_id]
    latest=max(runs,key=lambda r:r.get('started_at',0),default=None)
    if not latest or latest.get('status')!='completed':return None
    from app.analytics_cache import limits
    lo,hi=limits(window,zone)
    if lo<latest['from_time'] or lo>latest['to_time']:return None
    # Current-day completeness is always "as of latest successful capture".
    with store.db() as conn:
        selected=conn.execute(select(orders).where(orders.c.workspace==workspace,orders.c.shop_id==shop_id,
            orders.c.create_time>=lo,orders.c.create_time<hi)).mappings().all()
        ids={r['order_id'] for r in selected}
        if source=='orders':
            from app.analytics_sources import clean_details
            data={'rows':[clean_details(unseal(r['sealed'])['order']) for r in selected]}
        else:
            rows=[]
            linked=conn.execute(select(transactions).join(orders,
                (transactions.c.workspace==orders.c.workspace)&(transactions.c.shop_id==orders.c.shop_id)&(transactions.c.order_id==orders.c.order_id))
                .where(orders.c.workspace==workspace,orders.c.shop_id==shop_id,orders.c.create_time>=lo,orders.c.create_time<hi)).mappings()
            for r in linked:
                tx=unseal(r['sealed'])['transaction']
                rows.append({**tx,'currency':r['currency'],'statement_id':r['statement_id'],
                    'linked_order_id':r['order_id'],'statement_generated_at':r['statement_generated_at'],
                    'compensation_time':r['compensation_time'],'first_observed_at':r['observed_at']})
            financial_summaries=[json.loads(r[0]) for r in conn.execute(select(summaries.c.payload).where(
                summaries.c.workspace==workspace,summaries.c.shop_id==shop_id,summaries.c.create_time>=lo,summaries.c.create_time<hi))]
            data={'rows':rows,'statements':[],'canonical':True,'date_basis':'order_created_date_local_v2',
                'summaries':financial_summaries,'cohort_order_count':len(ids),
                'unsettled_order_count':sum(r['financial_record_count']==0 for r in financial_summaries)}
    return {'shop_id':shop_id,'source':source,'start_date':str(window.start_date),'end_date':str(window.end_date),
        'complete':True,'retrieved_at':latest['finished_at'],'storage':'canonical_three_tables',
        'evidence':[{'sync_id':latest['id']}],'data':data}
