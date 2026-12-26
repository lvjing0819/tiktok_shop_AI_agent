"""One native statement transaction per row. Never stores order API snapshots."""
import time
from sqlalchemy import Table,Column,String,Text,Float,BigInteger,JSON,Index,select
from app import store,order_ledger as raw

TABLE='platform_financial_records_v1'
TEXT_FIELDS=('type','order_id','adjustment_id','adjustment_order_id','associated_order_id',
    'adjustment_amount','settlement_amount','revenue_amount','shipping_cost_amount','fee_tax_amount',
    'reserve_id','reserve_amount','reserve_status','estimated_release_time')
JSON_FIELDS=('revenue_breakdown','shipping_cost_breakdown','fee_tax_breakdown','supplementary_component')
records=Table(TABLE,store.metadata,
    Column('workspace',String(64),primary_key=True),Column('shop_id',String(40),primary_key=True),
    Column('id',String(40),primary_key=True),Column('statement_id',String(40),nullable=False),
    Column('currency',String(3)),Column('order_create_time',BigInteger),
    *(Column(f,Text) for f in TEXT_FIELDS),*(Column(f,JSON) for f in JSON_FIELDS),
    Column('payment_id',String(40)),Column('payment_time',BigInteger),
    Column('sealed',Text,nullable=False),Column('content_hash',String(64),nullable=False),
    Column('observed_at',Float,nullable=False))
Index('ix_finance_record_order',records.c.workspace,records.c.shop_id,records.c.order_id)
LINK_INDEXES = [Index('ix_finance_record_'+field, records.c.workspace, records.c.shop_id, records.c[field])
                for field in ('adjustment_order_id','associated_order_id')]
Index('ix_finance_record_statement',records.c.workspace,records.c.shop_id,records.c.statement_id)


def prepare(workspace,shop_id,statement_id,transaction,context,statement):
    raw.identifier(shop_id,'店铺ID');raw.identifier(statement_id,'结算单ID')
    if not isinstance(transaction,dict):raise raw.LedgerError('流水必须是transactions[]中的单条对象')
    identity=raw.identifier(transaction.get('id'),'平台财务流水ID')
    if not isinstance(transaction.get('type'),str) or not transaction['type'].strip() or 'sku_transactions' in transaction:
        raise raw.LedgerError('必须是transactions[]中的单条流水，不能写入结算单或订单SKU快照')
    if not isinstance(context,dict) or context.get('id')!=statement_id:raise raw.LedgerError('流水响应结算单ID不匹配')
    if not isinstance(statement,dict) or statement.get('id')!=statement_id:raise raw.LedgerError('付款信息结算单ID不匹配')
    currency=transaction.get('currency') or context.get('currency')
    if statement.get('currency') and currency and statement['currency']!=currency:raise raw.LedgerError('结算单与流水币种不一致')
    for f in ('payment_id','payment_time'):
        v=statement.get(f)
        if v is not None and (not isinstance(v,str) if f=='payment_id' else isinstance(v,bool) or not isinstance(v,int) or v<0):
            raise raw.LedgerError('付款信息字段类型无效：'+f)
    for f in TEXT_FIELDS:
        if transaction.get(f) is not None and not isinstance(transaction[f],str):raise raw.LedgerError('API流水字段类型变化：'+f)
    for f in JSON_FIELDS:
        if transaction.get(f) is not None and not isinstance(transaction[f],dict):raise raw.LedgerError('API流水明细结构变化：'+f)
    # Keep exact returned values and provenance. Context totals never become transactions.
    envelope={k:v for k,v in context.items() if k not in ('transactions','next_page_token')}
    payment={f:statement[f] for f in ('id','currency','payment_id','payment_time') if f in statement}
    doc={'record':transaction,'context':envelope,'statement_payment':payment,
         'provenance':{'record':'/finance/202501/statements/{statement_id}/statement_transactions:transactions[]',
                       'payment':'/finance/202309/statements:statements[]','join':['workspace','shop_id','statement_id']}}
    # Compare native transaction + its identity + approved enrichment, not mutable page metadata.
    digest=raw.digest([transaction,statement_id,currency,payment])
    values={f:transaction.get(f) for f in (*TEXT_FIELDS,*JSON_FIELDS,'order_create_time')}
    values.update(workspace=workspace,shop_id=shop_id,id=identity,statement_id=statement_id,currency=currency,
        payment_id=statement.get('payment_id'),payment_time=statement.get('payment_time'),
        sealed=raw.seal(doc),content_hash=digest,observed_at=time.time())
    return values


def insert(conn,workspace,shop_id,statement_id,transaction,context,statement):
    values=prepare(workspace,shop_id,statement_id,transaction,context,statement)
    key=raw.key_clause(records,workspace,shop_id,id=values['id'])
    old=conn.execute(select(records).where(*key)).mappings().first()
    if old:
        if old['content_hash']==values['content_hash']:return 'unchanged'
        from app.finance_capture import decision
        decision(conn,workspace,shop_id,'RAW_CONTENT_CHANGED',{'transaction_id':values['id'],
            'statement_id':statement_id,'order_id':transaction.get('order_id') or transaction.get('adjustment_order_id') or transaction.get('associated_order_id')},
            {'before':raw.unseal(old['sealed']),'after':raw.unseal(values['sealed'])})
        return 'review'
    conn.execute(records.insert().values(**values))
    return 'inserted'


def sync_transaction(conn, workspace, shop_id, statement, context, tx, removed):
    """Only a verified move may replace an existing native statement reference."""
    from app.sku_statement_reconciliation import comparable
    from app import audit_ledger
    from sqlalchemy import update
    values = prepare(workspace, shop_id, statement['id'], tx, context, statement)
    key = raw.key_clause(records, workspace, shop_id, id=values['id'])
    current = conn.execute(select(records).where(*key).with_for_update()).mappings().first()
    if current is None or current['statement_id'] == statement['id']:
        result = insert(conn, workspace, shop_id, statement['id'], tx, context, statement)
    else:
        old = raw.unseal(current['sealed'])
        old_id = current['statement_id']
        evidence = removed.get(old_id)
        stamp = old['context'].get('create_time')
        if not (evidence and 0 <= time.time()-evidence['checked_at'] <= 600
                and tx['id'] not in evidence['ids']
                and stamp and stamp == statement.get('statement_time') == context.get('create_time')
                and current['currency'] and current['currency'] == values['currency']
                and raw.digest(comparable(tx, old['record'])) == raw.digest(old['record'])):
            return insert(conn, workspace, shop_id, statement['id'], tx, context, statement)
        identity = raw.digest([workspace,shop_id,tx['id'],current['content_hash'],values['content_hash']])
        if store.get(identity,'native_statement_history',workspace,conn):
            raise raw.LedgerError('已处理过的流水关联再次出现，需确认')
        history = dict(id=identity,shop_id=shop_id,transaction_id=tx['id'],old_statement_id=old_id,
                       statement_id=statement['id'],updated_at=time.time(),policy='native-relink-v1',
                       sealed=raw.seal({'before':dict(current),'after':values,'evidence':evidence}))
        store.put(conn,'native_statement_history',history,workspace)
        audit_ledger.append(conn,workspace,'native_statement_history',identity,{'action':'relink','transaction_id':tx['id']})
        conn.execute(update(records).where(*key,records.c.content_hash==current['content_hash']).values(**values))
        result='relinked'
    if result in ('inserted','relinked'):
        saved=conn.execute(select(records).where(*key)).mappings().one()
        if any(saved[k]!=v for k,v in values.items() if k not in ('observed_at','sealed')) or raw.unseal(saved['sealed'])!=raw.unseal(values['sealed']):
            raise raw.LedgerError('原始流水回读不一致')
    return result
