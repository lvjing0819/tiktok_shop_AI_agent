import json
from fastapi import APIRouter,Depends,HTTPException,Query
from sqlalchemy import select,func
from app import store,order_ledger as ledger


def router(scope):
    r=APIRouter(prefix='/api/order-ledger',tags=['Canonical orders and platform financial records'])
    @r.get('/summaries')
    def summaries(shop_id:str=Query(pattern=r'^[0-9]{1,40}$'),page:int=Query(default=1,ge=1),page_size:int=Query(default=50,ge=1,le=100),workspace=Depends(scope)):
        clause=ledger.key_clause(ledger.summaries,workspace,shop_id)
        with store.db() as conn:
            total=conn.execute(select(func.count()).select_from(ledger.summaries).where(*clause)).scalar_one()
            rows=conn.execute(select(ledger.summaries.c.payload).where(*clause).order_by(ledger.summaries.c.order_id).offset((page-1)*page_size).limit(page_size))
            return {'rows':[json.loads(row[0]) for row in rows],'total':total,'coverage':'observed_records_only'}
    @r.get('/orders/{order_id}')
    def order(order_id:str,shop_id:str=Query(pattern=r'^[0-9]{1,40}$'),workspace=Depends(scope)):
        with store.db() as conn:
            row=conn.execute(select(ledger.orders).where(*ledger.key_clause(ledger.orders,workspace,shop_id,order_id=order_id))).mappings().first()
            if not row:raise HTTPException(404,'当前工作区没有该订单')
            # Full order details remain local; model tools do not expose this endpoint.
            return {'order':ledger.unseal(row['sealed'])['order'],'observed_at':row['observed_at']}
    @r.get('/orders/{order_id}/financials')
    def financials(order_id:str,shop_id:str=Query(pattern=r'^[0-9]{1,40}$'),workspace=Depends(scope)):
        with store.db() as conn:
            rows=conn.execute(select(ledger.transactions).where(*ledger.key_clause(ledger.transactions,workspace,shop_id,order_id=order_id)))
            return {'rows':[{'statement_id':row._mapping['statement_id'],'transaction_id':row._mapping['transaction_id'],
                'compensation_time':row._mapping['compensation_time'],'statement_generated_at':row._mapping['statement_generated_at'],
                'first_observed_at':row._mapping['observed_at'],**ledger.unseal(row._mapping['sealed'])} for row in rows]}
    @r.get('/sync-status')
    def status(workspace=Depends(scope)):
        return {'runs':store.list_records('canonical_sync',workspace)}
    return r
