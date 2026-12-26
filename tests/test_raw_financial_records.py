import copy,asyncio,json
import pytest
from cryptography.fernet import Fernet
from sqlalchemy import inspect,select,func
from app import store,order_ledger as raw,finance_capture as old
from app import raw_financial_records as ledger
from scripts.rebuild_raw_finance import Importer
from scripts.verify_raw_finance import audit


@pytest.fixture(autouse=True)
def isolated(tmp_path,monkeypatch):
    monkeypatch.delenv('DATABASE_URL',raising=False)
    monkeypatch.setenv('DATABASE_PATH',str(tmp_path/'test.sqlite'))
    monkeypatch.setenv('SHOP_TOKEN_ENCRYPTION_KEY',Fernet.generate_key().decode())


def inputs(identity='100',statement='30',kind='ORDER'):
    return ({'id':identity,'type':kind,'order_id':'1','order_create_time':100,
        'revenue_amount':'20.90','fee_tax_amount':'-5.17','shipping_cost_amount':'-0.25',
        'settlement_amount':'15.48','fee_tax_breakdown':{'fee':{'platform_commission_amount':'-1.00'}},
        'new_api_field':{'preserved':'unchanged'}},
        {'id':statement,'currency':'MYR','create_time':200,'status':'SETTLED','total_count':1},
        {'id':statement,'currency':'MYR','payment_id':'40','payment_time':300})


def insert(identity='100',statement='30',kind='ORDER'):
    row,ctx,pay=inputs(identity,statement,kind)
    with store.db(write=True) as c:return ledger.insert(c,'w','10',statement,row,ctx,pay)


def test_real_pk_and_no_source_namespace():
    with store.db() as c:
        assert inspect(c).get_pk_constraint(ledger.TABLE)['constrained_columns']==['workspace','shop_id','id']
        assert not {'source','source_id'}&set(ledger.records.c.keys())


def test_original_and_adjustment_separate_rows_even_in_same_statement():
    assert insert()=='inserted'
    assert insert('101',kind='LOGISTICS_REIMBURSEMENT')=='inserted'
    with store.db() as c:
        rows=c.execute(select(ledger.records).order_by(ledger.records.c.id)).mappings().all()
        assert len(rows)==2 and all(r['order_id']=='1' for r in rows)
        assert all(r['statement_id']=='30' and r['payment_id']=='40' and r['payment_time']==300 for r in rows)
        assert c.execute(select(func.count()).select_from(old.summaries)).scalar_one()==0


def test_same_id_in_different_workspace_and_shop_is_isolated():
    row,ctx,pay=inputs()
    with store.db(write=True) as c:
        for w,s in (('w','10'),('w','11'),('other','10')):assert ledger.insert(c,w,s,'30',row,ctx,pay)=='inserted'
    with store.db() as c:assert c.execute(select(func.count()).select_from(ledger.records)).scalar_one()==3


def test_native_values_and_unknown_fields_are_lossless():
    row,ctx,pay=inputs()
    with store.db(write=True) as c:ledger.insert(c,'w','10','30',row,ctx,pay)
    with store.db() as c:r=c.execute(select(ledger.records)).mappings().one()
    assert r['revenue_amount']=='20.90' and r['fee_tax_breakdown']==row['fee_tax_breakdown']
    doc=raw.unseal(r['sealed']);assert doc['record']==row
    assert doc['statement_payment']==pay and doc['context']==ctx
    assert 'sku_transactions' not in doc['record']


def test_repeat_is_noop_and_changed_native_transaction_is_pending_review():
    assert insert()=='inserted';assert insert()=='unchanged'
    row,ctx,pay=inputs();row['settlement_amount']='99'
    with store.db(write=True) as c:assert ledger.insert(c,'w','10','30',row,ctx,pay)=='review'
    with store.db() as c:r=c.execute(select(ledger.records)).mappings().one()
    assert r['settlement_amount']=='15.48'
    assert store.list_records('financial_decision','w')[0]['status']=='pending'


def test_page_metadata_changes_do_not_mutate_or_duplicate_native_flow():
    assert insert()=='inserted'
    row,ctx,pay=inputs();ctx.update(total_count=200,next_page_token='second-page')
    with store.db(write=True) as c:assert ledger.insert(c,'w','10','30',row,ctx,pay)=='unchanged'


def test_missing_payment_stays_null_and_has_no_invented_field_in_raw():
    row,ctx,pay=inputs();pay.pop('payment_id');pay.pop('payment_time')
    with store.db(write=True) as c:ledger.insert(c,'w','10','30',row,ctx,pay)
    with store.db() as c:r=c.execute(select(ledger.records)).mappings().one()
    assert r['payment_id'] is None and r['payment_time'] is None
    assert 'payment_time' not in raw.unseal(r['sealed'])['statement_payment']


@pytest.mark.parametrize('change',['id_missing','wrong_statement','wrong_currency'])
def test_missing_identity_and_wrong_payment_join_rejected_before_insertion(change):
    row,ctx,pay=inputs()
    if change=='id_missing':row.pop('id')
    elif change=='wrong_statement':pay['id']='31'
    else:pay['currency']='THB'
    with pytest.raises(raw.LedgerError):ledger.prepare('w','10','30',row,ctx,pay)


def test_statement_header_or_order_snapshot_cannot_be_inserted_as_a_transaction():
    row,ctx,pay=inputs()
    with pytest.raises(raw.LedgerError):ledger.prepare('w','10','30',pay,ctx,pay)
    with pytest.raises(raw.LedgerError):ledger.prepare('w','10','30',{**row,'sku_transactions':[]},ctx,pay)


def test_legacy_mixed_source_and_order_snapshot_writers_are_disabled():
    with store.db(write=True) as c:
        with pytest.raises(raw.LedgerError):old.store_raw(c,'w','10','statement','30',{})
        with pytest.raises(raw.LedgerError):old.store_order_financial(c,'w','10','1',{})
        assert c.execute(select(func.count()).select_from(ledger.records)).scalar_one()==0
    from app import finance_capture_sync
    with pytest.raises(raw.LedgerError,match='旧混合财务同步已停用'):
        asyncio.run(finance_capture_sync.sync_shop('w','10'))


def test_live_flow_pagination_detects_missing_final_records_and_does_not_write_sku(tmp_path):
    importer=Importer('w',tmp_path,100,{})
    row,ctx,pay=inputs();ctx.update(total_count=2,transactions=[row],next_page_token='')
    async def request(*args):return {'code':0,'data':ctx}
    importer.request=request
    with pytest.raises(raw.LedgerError,match='数量不完整'):asyncio.run(importer.flows('10',pay))
    with store.db() as c:
        assert c.execute(select(func.count()).select_from(ledger.records)).scalar_one()==0
        assert c.execute(select(func.count()).select_from(old.summaries)).scalar_one()==0


def test_order_summary_reader_can_read_new_native_flow_schema_without_old_source_fields():
    from app import order_capture,order_financial_summary as model
    order={'id':'1','create_time':1793491200,'status':'DELIVERED','payment':{'currency':'MYR'},
        'line_items':[{'id':'11','sku_id':'101'}]}
    row,ctx,pay=inputs();row['adjustment_amount']='0'
    with store.db(write=True) as c:
        order_capture.persist(c,'w','10',order)
        ledger.insert(c,'w','10','30',row,ctx,pay)
        result=model.rebuild(c,'w',{'id':'10','region':'MY','timezone':'Asia/Kuala_Lumpur'},'1',inspect_only=True)
        assert result['net_settlement_amount']=='15.48'
        assert c.execute(select(func.count()).select_from(old.summaries)).scalar_one()==0


def test_native_raw_route_and_old_source_requests_are_explicit():
    from fastapi.testclient import TestClient
    from app.main import app
    insert()
    client=TestClient(app)
    response=client.get('/api/finance-data/records',params={'shop_id':'10'},headers={'X-Shop-ID':'w'})
    assert response.status_code==200
    data=response.json();assert data['total']==1
    assert data['rows'][0]['record']['id']=='100'
    assert data['rows'][0]['payment_id']=='40'
    rejected=client.get('/api/finance-data/records',params={'shop_id':'10','source':'order_financial'},headers={'X-Shop-ID':'w'})
    assert rejected.status_code==400 and '不再混存' in rejected.json()['detail']


def test_real_type_ids_and_nullable_payment_metadata_are_not_sku_keys():
    from app.field_catalog import label
    assert label(ledger.TABLE,'id')=='平台财务流水ID'
    assert label(ledger.TABLE,'payment_id')=='付款单ID'
    assert label(ledger.TABLE,'payment_time')=='付款时间'
    assert 'sku_id' not in ledger.records.c and 'source' not in ledger.records.c


def test_read_only_acceptance_compares_native_values_payment_and_page_count():
    insert()
    result=audit()
    assert result['rows']==1 and result['primary_key']==['workspace','shop_id','id']
    assert result['native_or_payment_mismatches']==[] and result['statement_page_count_mismatches']==[]
    with store.db(write=True) as c:
        c.execute(ledger.records.update().values(payment_time=999))
    result=audit()
    assert result['native_or_payment_mismatches'][0]['fields']==['payment_time']


def test_native_import_page_failure_rolls_back_earlier_rows(tmp_path, monkeypatch):
    importer=Importer('w',tmp_path,100,{})
    first,ctx,pay=inputs()
    second=copy.deepcopy(first);second['id']='101'
    ctx.update(total_count=2,transactions=[first,second],next_page_token='')
    async def request(*args):return {'code':0,'data':ctx}
    importer.request=request
    original=ledger.insert
    def fail_second(conn,workspace,shop,statement,row,*rest):
        if row['id']=='101':raise RuntimeError('injected page write failure')
        return original(conn,workspace,shop,statement,row,*rest)
    monkeypatch.setattr(ledger,'insert',fail_second)
    with pytest.raises(RuntimeError,match='injected page write failure'):
        asyncio.run(importer.flows('10',pay))
    with store.db() as c:
        assert c.execute(select(func.count()).select_from(ledger.records)).scalar_one()==0
        assert c.execute(select(func.count()).select_from(old.summaries)).scalar_one()==0


def test_native_import_duplicate_page_ids_are_rejected_before_writing(tmp_path):
    importer=Importer('w',tmp_path,100,{})
    row,ctx,pay=inputs()
    ctx.update(total_count=2,transactions=[row,copy.deepcopy(row)],next_page_token='')
    async def request(*args):return {'code':0,'data':ctx}
    importer.request=request
    with pytest.raises(raw.LedgerError,match='分页ID重复'):
        asyncio.run(importer.flows('10',pay))
    with store.db() as c:
        assert c.execute(select(func.count()).select_from(ledger.records)).scalar_one()==0


def test_relink_requires_verified_removal_and_exact_zero_exception():
    import time
    tx,ctx,bill=inputs()
    new=copy.deepcopy(tx)
    new['fee_tax_breakdown']['fee']['small_order_fee_amount']='0'
    proof={'30':{'ids':[],'checked_at':time.time()}}
    with store.db(write=True) as c:
        ledger.insert(c,'w','10','30',tx,ctx,bill)
        def apply(row,evidence):
            return ledger.sync_transaction(c,'w','10',dict(bill,id='31',statement_time=200),dict(ctx,id='31'),row,evidence)
        assert apply(new,{})=='review'
        assert apply(dict(new,settlement_amount='1'),proof)=='review'
        assert apply(new,proof)=='relinked'
        assert apply(new,proof)=='unchanged'
        assert c.execute(select(ledger.records.c.statement_id)).scalar_one()=='31'
    assert len(store.list_records('native_statement_history','w'))==1
