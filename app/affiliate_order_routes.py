"""Workspace-scoped native affiliate order queries, with no legacy cache fallback."""
from fastapi import APIRouter, Depends, Query
from sqlalchemy import select, func, exists, cast
from app import store, affiliate_orders as model


def router(scope):
    r=APIRouter(prefix='/api/affiliate-data',tags=['Captured affiliate orders'])

    @r.get('/orders')
    def listing(shop_id:str=Query(pattern=r'^[0-9]{1,40}$'),
                order_id:str|None=Query(default=None,pattern=r'^[0-9]{1,40}$'),
                sku_id:str|None=Query(default=None,pattern=r'^[0-9]{1,40}$'),
                creator_username:str|None=Query(default=None,min_length=1,max_length=200),
                page:int=Query(default=1,ge=1),page_size:int=Query(default=50,ge=1,le=100),workspace=Depends(scope)):
        table=model.orders
        clause=[table.c.workspace==workspace,table.c.shop_id==shop_id]
        if order_id:clause.append(table.c.order_id==order_id)
        with store.db() as conn:
            if sku_id is not None or creator_username is not None:
                # Both filters must match the SAME attribution row in this order.
                if conn.dialect.name=='postgresql':
                    from sqlalchemy.dialects.postgresql import JSONB
                    lines=func.jsonb_array_elements(cast(table.c.skus,JSONB)).table_valued('value').alias()
                    line_value=cast(lines.c.value,JSONB)
                    predicates=[]
                    if sku_id is not None:predicates.append(line_value['sku_id'].astext==sku_id)
                    if creator_username is not None:predicates.append(line_value['creator_username'].astext==creator_username)
                elif conn.dialect.name=='sqlite':
                    lines=func.json_each(table.c.skus).table_valued('key','value').alias()
                    predicates=[]
                    if sku_id is not None:predicates.append(func.json_extract(lines.c.value,'$.sku_id')==sku_id)
                    if creator_username is not None:predicates.append(func.json_extract(lines.c.value,'$.creator_username')==creator_username)
                else:raise ValueError('当前数据库尚未支持精确归因列表筛选')
                clause.append(exists(select(1).select_from(lines).where(*predicates)))
            total=conn.execute(select(func.count()).select_from(table).where(*clause)).scalar_one()
            columns=[c for c in table.c if c.name!='sealed']
            rows=conn.execute(select(*columns).where(*clause).order_by(table.c.create_time.desc(),table.c.order_id)
                .offset((page-1)*page_size).limit(page_size)).mappings().all()
        return {'table':model.TABLE_NAME,'total':total,'rows':[dict(row) for row in rows],
            'page':page,'page_size':page_size,'live_query':False,'origin':'persisted_live_official_api',
            'coverage':'accepted_orders_only','policy':model.POLICY}

    @r.get('/fields')
    def fields(workspace=Depends(scope)):
        from app.field_catalog import listing
        return {'table':model.TABLE_NAME,'primary_key':['workspace','shop_id','order_id'],
            'fields':listing(workspace,model.TABLE_NAME)['items']}

    @r.get('/sync-status')
    def status(workspace=Depends(scope)):
        return {'runs':store.list_records('affiliate_order_capture',workspace),
            'windows':store.list_records('affiliate_order_window',workspace),'policy':model.POLICY}

    @r.get('/decisions')
    def decisions(shop_id:str=Query(pattern=r'^[0-9]{1,40}$'),page:int=Query(default=1,ge=1),
                  page_size:int=Query(default=20,ge=1,le=100),workspace=Depends(scope)):
        from app.order_ledger import unseal
        rows=[v for v in store.list_records('affiliate_order_decision',workspace) if v['shop_id']==shop_id and v['status']=='pending']
        rows.sort(key=lambda v:(v['created_at'],v['id']))
        return {'total':len(rows),'rows':[{**{k:v for k,v in row.items() if k!='sealed_evidence'},
            'evidence':unseal(row['sealed_evidence'])} for row in rows[(page-1)*page_size:page*page_size]]}
    return r
