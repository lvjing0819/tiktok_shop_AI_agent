"""Authenticated deployment receipts and bounded local-only summary repair requests."""
import time
import json
from sqlalchemy import select
from uuid import uuid4
from fastapi import APIRouter,Depends,HTTPException,Query
from pydantic import BaseModel,Field,ConfigDict
from app import store,order_ledger as raw

class Repair(BaseModel):
    model_config=ConfigDict(extra='forbid')
    shop_id:str=Field(pattern=r'^[0-9]{1,40}$')


def router(scope):
    r=APIRouter(prefix='/api/system',tags=['Project runtime'])
    @r.get('/runtime')
    def runtime(workspace=Depends(scope)):
        from app import runtime_health
        return runtime_health.status(workspace)

    @r.get('/summary-status')
    def summary_status(workspace=Depends(scope)):
        return {'states':store.list_records('summary_service_status',workspace),
            'requests':store.list_records('summary_repair_request',workspace)}

    @r.get('/summary-receipts')
    def receipts(shop_id:str=Query(pattern=r'^[0-9]{1,40}$'),order_id:str|None=Query(default=None,pattern=r'^[0-9]{1,40}$'),workspace=Depends(scope)):
        from app.summary_service import identity
        if order_id:
            row=store.get(identity(workspace,shop_id,order_id),'summary_refresh_receipt',workspace)
            return {'rows':[row] if row else [],'live_platform_query':False}
        rows=[v for v in store.list_records('summary_refresh_receipt',workspace) if v['shop_id']==shop_id]
        return {'rows':sorted(rows,key=lambda v:v['verified_at'],reverse=True)[:100],'live_platform_query':False}

    @r.post('/summary/retry',status_code=202)
    def repair(body:Repair,workspace=Depends(scope)):
        from app.analytics_sources import shops
        if body.shop_id not in {s['id'] for s in shops(workspace)}:raise HTTPException(404,'当前工作区没有此授权店铺')
        with store.db(write=True) as conn:
            pending=[v for p, in conn.execute(select(store.records.c.payload).where(
                store.records.c.kind=='summary_repair_request',store.records.c.shop==workspace))
                if (v:=json.loads(p)).get('shop_id')==body.shop_id and v.get('status') in ('queued','running')]
            if pending:return max(pending,key=lambda v:v['requested_at'])
            value={'id':raw.digest([workspace,body.shop_id,'summary_repair',str(uuid4())]),'shop_id':body.shop_id,
                'status':'queued','requested_at':time.time(),'message':'已排队，尚未完成；只重算汇总，不修改原始数据。'}
            store.put(conn,'summary_repair_request',value,workspace)
            return value
    return r
