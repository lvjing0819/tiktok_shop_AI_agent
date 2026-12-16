"""Full authorized raw-order and platform-ledger capture, without destructive migration."""
import asyncio
import time
from datetime import datetime,timezone,timedelta
from uuid import uuid4
from app import store,order_ledger as ledger,analytics_sources as source


async def pages(workspace,shop,path,field,query,body=None):
    token='';seen_tokens=set();seen_ids=set();expected=None;count=0
    while True:
        response=await source.request(workspace,shop,path,{**query,**({'page_token':token} if token else {})},body)
        data=response['data'];rows=data.get(field)
        total=data.get('total_count')
        if isinstance(total,int):
            if expected is None:expected=total
            elif expected!=total:raise ledger.LedgerError('分页期间记录总数变化，停止本次同步，请核实后重新查询')
        if rows is None and (total==0 or token and not data.get('next_page_token') and total==count):rows=[]
        if not isinstance(rows,list):raise ledger.LedgerError('平台分页没有返回有效列表')
        for row in rows:
            id=ledger.identifier(row.get('id'),'分页记录 ID')
            if id in seen_ids:raise ledger.IdentityConflict('platform_pagination',{'id':id},['分页重复记录'])
            seen_ids.add(id)
        count+=len(rows)
        yield data,rows
        following=data.get('next_page_token')
        if not following:
            if expected is not None and expected!=count:raise ledger.LedgerError('平台分页记录数不完整，停止本次同步')
            return
        if following in seen_tokens:raise ledger.LedgerError('平台分页游标重复，停止同步')
        seen_tokens.add(following);token=following


async def sync_shop(workspace,shop_id,*,from_time=1688169600,to_time=None,progress=lambda **kw:None):
    from app.order_financial_summary import active as summary_active
    if summary_active(workspace, shop_id): raise ledger.LedgerError('该店铺已切换至新汇总表，旧捕获任务已停用')
    to_time=to_time or int(time.time())
    state={'id':str(uuid4()),'shop_id':shop_id,'from_time':from_time,'to_time':to_time,
           'status':'running','orders_inserted':0,'flows_inserted':0,'orders_seen':0,'flows_seen':0,'started_at':time.time()}
    def save(**updates):
        state.update(updates);store.save(state,'canonical_sync',workspace);progress(**state)
    save()
    try:
        async for _,rows in pages(workspace,shop_id,'/order/202309/orders/search','orders',
            {'page_size':'100','sort_field':'create_time','sort_order':'ASC'},
            {'create_time_ge':from_time,'create_time_lt':to_time}):
            for offset in range(0,len(rows),50):
                ids=[r['id'] for r in rows[offset:offset+50]]
                response=await source.request(workspace,shop_id,'/order/202507/orders',{'ids':','.join(ids)})
                details=response['data'].get('orders')
                if not isinstance(details,list) or len(details)!=len(ids) or {r.get('id') for r in details}!=set(ids):
                    raise ledger.LedgerError('订单详情与请求订单集合不一致，停止写入')
                added=0
                with store.db(write=True) as conn:
                    for order in details:added+=ledger.record_order(conn,workspace,shop_id,order)
                save(orders_seen=state['orders_seen']+len(details),orders_inserted=state['orders_inserted']+added)
        # Statement date is only a retrieval cursor. Attribution remains order creation date.
        # Include all published statements since the API's historical floor so later
        # reimbursements on older orders are not lost.
        cursor=1688169600
        while cursor<to_time:
            end=min(cursor+31*86400,to_time)
            async for _,statements in pages(workspace,shop_id,'/finance/202309/statements','statements',
                {'statement_time_ge':cursor,'statement_time_lt':end,'page_size':'100','sort_field':'statement_time','sort_order':'ASC'}):
                for statement in statements:
                    statement_id=ledger.identifier(statement.get('id'),'账单 ID')
                    async for data,flows in pages(workspace,shop_id,f'/finance/202501/statements/{statement_id}/statement_transactions','transactions',
                        {'page_size':'100','sort_field':'order_create_time','sort_order':'ASC'}):
                        envelope={**data,'currency':data.get('currency') or statement.get('currency'),
                                  'create_time':data.get('create_time') or statement.get('statement_time')}
                        # Full page is atomic: a key collision cannot commit a half-page.
                        before=state['flows_inserted']
                        with store.db(write=True) as conn:
                            for flow in flows:
                                before+=ledger.record_transaction(conn,workspace,shop_id,statement_id,flow,
                                    currency=envelope['currency'],statement_generated_at=envelope['create_time'])
                        save(flows_seen=state['flows_seen']+len(flows),flows_inserted=before)
            cursor=end
        save(status='completed',finished_at=time.time())
        return state
    except ledger.IdentityConflict as exc:
        save(status='blocked',error_code='BUSINESS_KEY_CONFLICT',table=exc.table,business_key=exc.key,changed_fields=exc.fields)
        raise
    except Exception as exc:
        save(status='blocked',error_code='SOURCE_READ_FAILED',error_type=type(exc).__name__)
        raise
