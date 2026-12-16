import json
import sqlite3
from contextlib import contextmanager
from datetime import date
import pytest
from cryptography.fernet import Fernet
from sqlalchemy.exc import OperationalError
from app import store,analytics_cache as cache,analytics_sources as source,finance_capture_sync
from app import failure_policy,database_notice_history as history


@pytest.fixture(autouse=True)
def isolated(tmp_path,monkeypatch):
    monkeypatch.delenv('DATABASE_URL',raising=False)
    monkeypatch.setenv('DATABASE_PATH',str(tmp_path/'contention.sqlite'))
    monkeypatch.setenv('SHOP_TOKEN_ENCRYPTION_KEY',Fernet.generate_key().decode())


def test_database_busy_is_local_and_sql_or_parameters_are_never_exposed(tmp_path):
    path=tmp_path/'busy.sqlite'
    first=sqlite3.connect(path);second=sqlite3.connect(path,timeout=0.01)
    first.execute('create table test (id integer)');first.commit();first.execute('begin immediate')
    try:
        with pytest.raises(sqlite3.OperationalError) as caught:second.execute('insert into test values (1)')
        wrapped=OperationalError('INSERT secret_token VALUE (:secret)',{'secret':'private'},caught.value)
        report=finance_capture_sync.error_info(wrapped)
        assert report['code']=='DATABASE_BUSY' and report['error_origin']=='local_database'
        assert report['database_error_code']==sqlite3.SQLITE_BUSY
        assert 'upstream_code' not in report and 'private' not in json.dumps(report) and 'secret_token' not in json.dumps(report)
        assert failure_policy.exception_data(wrapped)['code']=='DATABASE_BUSY'
    finally:first.rollback();first.close();second.close()


def test_unknown_database_operational_error_is_not_a_tiktok_business_code():
    wrapped=OperationalError('private sql',{'value':'private'},Exception('private details'))
    report=finance_capture_sync.error_info(wrapped)
    assert report=={'code':'DATABASE_ERROR','error_origin':'local_database'}
    assert 'e3q8' not in json.dumps(report)


def test_slow_cached_row_consumer_does_not_hold_sqlite_read_lock(monkeypatch):
    window=source.Window(start_date=date(2026,11,1),end_date=date(2026,11,1))
    lo=source.bounds(window,'Asia/Kuala_Lumpur')['create_time_ge']
    with store.db(write=True) as conn:
        conn.execute(cache.entities.insert(),[{'workspace':'default','shop_id':'10','source':'orders','kind':'order',
            'entity_id':str(i),'event_time':lo+60+i,'payload':json.dumps({'id':str(i)}),'retrieved_at':1} for i in range(2)])
    rows=iter(cache.Rows('default','10','orders','order',window,'Asia/Kuala_Lumpur'))
    assert next(rows)=={'id':'0'}
    # The application has not consumed the second row yet. Another connection
    # must nevertheless be able to commit under the original DELETE journal.
    import os
    with sqlite3.connect(os.environ['DATABASE_PATH'],timeout=0.05) as writer:
        assert writer.execute('pragma journal_mode').fetchone()[0]=='delete'
        writer.execute("insert into records_v2(kind,id,shop,payload) values('test','writer','default','{}')")
    assert list(rows)==[{'id':'1'}]


def test_unchanged_notification_poll_and_existing_archive_never_request_writer_lock(monkeypatch):
    row={'id':'notice','resolution':{'verified':True,'status':'applied','plan_id':'plan','verified_at':1}}
    source_value={'code':'A','started_at':1}
    first=history.observe('default',row,source_value)
    history.archive('default',row)
    # Archive causes one legitimate new event generation on the next source
    # observation; after that, polling is read-only.
    history.observe('default',row,source_value)
    original=store.db
    @contextmanager
    def readonly_poll(write=False):
        assert not write,'unchanged polling must not acquire BEGIN IMMEDIATE'
        with original(write=False) as conn:yield conn
    monkeypatch.setattr(store,'db',readonly_poll)
    history.observe('default',row,source_value)
    history.archive('default',row)


def test_legacy_sqlalchemy_error_and_stale_network_error_have_correct_display():
    from app.capture_progress import failure
    old={'error':'OperationalError','error_info':{'code':'UPSTREAM_UNKNOWN','upstream_code':'e3q8'}}
    report=failure('default',{'shop_id':'10'},old)
    assert report['code']=='DATABASE_ERROR' and 'upstream_code' not in report
    assert report['code']!='DATABASE_BUSY'  # The historical cause was never saved.
    current={'status':'conflict','error_info':{'code':'NETWORK_UNAVAILABLE'}}
    assert failure('default',{'shop_id':'10'},current)['code']=='ORDER_REVIEW_REQUIRED'
