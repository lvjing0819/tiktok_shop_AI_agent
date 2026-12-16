"""Workspace-scoped read-only access to captured finance and review evidence."""
from typing import Literal
from fastapi import APIRouter, Depends, Query, HTTPException
from sqlalchemy import select, func
from app import store, order_ledger as raw, finance_capture as finance


def router(scope):
    r = APIRouter(prefix='/api/finance-data', tags=['Captured finance'])

    @r.get('/order-summary-runtime')
    def order_summary_runtime(workspace=Depends(scope)):
        from app import order_financial_summary as model
        from app.runtime_health import LOADED_RELEASE,disk_release
        return {'loaded_release':LOADED_RELEASE,'expected_release':disk_release(),'policy': model.POLICY, 'table': model.TABLE_NAME, 'workspace': workspace,
            'component': 'analytics_api', 'reader': 'materialized_order_summary'}

    @r.get('/order-summary-fields')
    def order_summary_fields(workspace=Depends(scope)):
        from app import order_financial_summary as model
        return {'table': model.TABLE_NAME, 'policy': model.POLICY, 'fields': model.FIELD_SPEC,
            'amount_source': 'statement_transaction', 'supplementary_component_included': False}

    @r.get('/order-summary-status')
    def order_summary_status(shop_id: str = Query(pattern=r'^[0-9]{1,40}$'), workspace=Depends(scope)):
        from app import order_financial_summary as model
        return model.readiness(workspace, shop_id)

    @r.get('/order-summaries')
    def order_summaries(shop_id: str = Query(pattern=r'^[0-9]{1,40}$'),
                        order_id: str | None = Query(default=None, pattern=r'^[0-9]{1,40}$'),
                        page: int = Query(default=1, ge=1), page_size: int = Query(default=50, ge=1, le=100),
                        workspace=Depends(scope)):
        from app import order_financial_summary as model
        clause = raw.key_clause(model.summaries, workspace, shop_id)
        if order_id: clause += (model.summaries.c.order_id == order_id,)
        with store.db() as conn:
            total = conn.execute(select(func.count()).select_from(model.summaries).where(*clause)).scalar_one()
            columns = [c for c in model.summaries.c if c.name not in ('sealed_order', 'payment_details')]
            rows = conn.execute(select(*columns).where(*clause).order_by(model.summaries.c.order_create_time,
                model.summaries.c.order_id).offset((page - 1) * page_size).limit(page_size)).mappings().all()
        return {'total': total, 'rows': [dict(r) for r in rows], 'policy': model.POLICY,
            'storage': model.TABLE_NAME, 'page': page, 'page_size': page_size}

    @r.get('/records')
    def records(shop_id: str = Query(pattern=r'^[0-9]{1,40}$'),
                source: Literal['statement', 'statement_transaction', 'order_financial'] = 'statement_transaction',
                order_id: str | None = Query(default=None, pattern=r'^[0-9]{1,40}$'),
                page: int = Query(default=1, ge=1), page_size: int = Query(default=20, ge=1, le=100),
                workspace=Depends(scope)):
        if source!='statement_transaction':raise HTTPException(400,'新原始财务表只保存逐笔平台流水，不再混存结算单或订单财务快照')
        clause = [finance.records.c.workspace == workspace, finance.records.c.shop_id == shop_id]
        if order_id:
            clause.append(finance.records.c.order_id == order_id)
        with store.db() as c:
            total = c.execute(select(func.count()).select_from(finance.records).where(*clause)).scalar_one()
            rows = c.execute(select(finance.records).where(*clause).order_by(finance.records.c.id)
                .offset((page - 1) * page_size).limit(page_size)).mappings()
            return {'total': total, 'rows': [{**{k: v for k, v in row.items() if k != 'sealed'},
                **raw.unseal(row['sealed'])} for row in rows], 'date_basis': 'source_native', 'raw': True,
                'live_query': False, 'origin': 'persisted_live_api_capture', 'coverage': 'accepted_records_only'}

    @r.get('/sku-summaries')
    def summaries(shop_id: str = Query(pattern=r'^[0-9]{1,40}$'),
                  order_id: str | None = Query(default=None, pattern=r'^[0-9]{1,40}$'),
                  sku_id: str | None = Query(default=None, pattern=r'^[0-9]{1,40}$'),
                  status: Literal['ready', 'review', 'all'] = 'ready',
                  page: int = Query(default=1, ge=1), page_size: int = Query(default=50, ge=1, le=100),
                  workspace=Depends(scope)):
        clause = [finance.summaries.c.workspace == workspace, finance.summaries.c.shop_id == shop_id]
        if order_id:
            clause.append(finance.summaries.c.order_id == order_id)
        if sku_id:
            clause.append(finance.summaries.c.sku_id == sku_id)
        if status != 'all':
            clause.append(finance.summaries.c.status == status)
        with store.db() as c:
            total = c.execute(select(func.count()).select_from(finance.summaries).where(*clause)).scalar_one()
            rows = c.execute(select(finance.summaries).where(*clause).order_by(finance.summaries.c.order_id, finance.summaries.c.sku_id)
                .offset((page - 1) * page_size).limit(page_size)).mappings()
            return {'total': total, 'rows': [dict(row) for row in rows], 'policy': finance.POLICY,
                'coverage': 'accepted_sku_groups_only', 'excludes_order_level_compensation': True}

    @r.get('/decisions')
    def decisions(shop_id: str = Query(pattern=r'^[0-9]{1,40}$'),
                  page: int = Query(default=1, ge=1), page_size: int = Query(default=20, ge=1, le=100),
                  workspace=Depends(scope)):
        rows = [d for d in store.list_records('financial_decision', workspace)
            if d.get('shop_id') == shop_id and d.get('status') == 'pending']
        rows.sort(key=lambda d: (d['created_at'], d['id']))
        return {'total': len(rows), 'rows': [{**{k: v for k, v in d.items() if k != 'sealed_evidence'},
            'evidence': raw.unseal(d['sealed_evidence'])} for d in rows[(page - 1) * page_size:page * page_size]]}

    @r.get('/sync-status')
    def status(workspace=Depends(scope)):
        return {'runs': store.list_records('finance_capture', workspace)}

    @r.get('/read-receipts')
    def receipts(shop_id: str = Query(pattern=r'^[0-9]{1,40}$'),
                 order_id: str | None = Query(default=None, pattern=r'^[0-9]{1,40}$'),
                 page: int = Query(default=1, ge=1), page_size: int = Query(default=20, ge=1, le=100),
                 workspace=Depends(scope)):
        rows = [d for d in store.list_records('finance_read_receipt', workspace)
            if d.get('shop_id') == shop_id and (not order_id or d.get('order_id') == order_id)]
        rows.sort(key=lambda d: (d['created_at'], d['id']), reverse=True)
        return {'total': len(rows), 'live_query': False, 'rows': [{
            **{k: v for k, v in d.items() if k not in ('sealed_response', 'sealed_archived_record')},
            'response': raw.unseal(d['sealed_response']), 'archived_previous_empty_reply': 'sealed_archived_record' in d
        } for d in rows[(page - 1) * page_size:page * page_size]]}

    return r
