import base64
import copy
import json
import os
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
import pytest
from sqlalchemy import select,delete,text
from sqlalchemy.exc import DatabaseError
from fastapi.testclient import TestClient
from app import store,audit_ledger as audit
from app.main import app
from test_sandbox import engine


@pytest.fixture(autouse=True)
def env(tmp_path,monkeypatch):
    monkeypatch.delenv('DATABASE_URL',raising=False);monkeypatch.delenv('APP_TOKEN',raising=False)
    monkeypatch.setenv('DATABASE_PATH',str(tmp_path/'ledger.sqlite'))
    return TestClient(app)


def event(key='call',status='running',workspace='default',**extra):
    return store.save({'id':key,'run_id':'run','step_id':'one','status':status,**extra},'sandbox_call',workspace)


def corrupt(sql,params=None):
    # Simulate a DB administrator who can remove ordinary DML enforcement.
    with store.db(write=True) as conn:
        for name in audit.SQLITE_GUARDS:conn.exec_driver_sql('DROP TRIGGER '+name)
        conn.execute(text(sql),params or {})
        for ddl in audit.SQLITE_GUARDS.values():conn.exec_driver_sql(ddl)


def checkpoint_path(workspace='default'):
    return Path(os.environ['AUDIT_INTEGRITY_DIR'])/audit.checkpoint_name(workspace)


def test_mutable_status_projections_keep_immutable_history(env):
    event();event(status='completed',output_checksum='a'*64)
    rows=audit.history('default');assert len(rows)==2
    assert rows[0]['payload']['summary']['status']=='running'
    assert rows[1]['payload']['summary']['status']=='completed'
    assert rows[1]['prev_hash']==rows[0]['event_hash']
    assert store.get('call','sandbox_call')['status']=='completed'
    result=audit.verify('default');assert result['valid'] and result['fully_checkpointed'] and result['seq']==2
    assert json.loads(checkpoint_path().read_text())['tip']==rows[-1]['event_hash']
    assert checkpoint_path().stat().st_mode&0o777==0o600
    assert env.put('/api/audit/events/1',json={}).status_code in (404,405)
    assert env.delete('/api/audit/events/1').status_code in (404,405)


@pytest.mark.parametrize('statement',[
    "UPDATE audit_events_v1 SET payload='{}'",
    'DELETE FROM audit_events_v1',
    'INSERT OR REPLACE INTO audit_events_v1 SELECT * FROM audit_events_v1',
    'UPDATE audit_events_v1 SET seq=seq+1',
])
def test_database_rejects_update_delete_replace_and_sequence_changes(statement):
    event()
    with pytest.raises(DatabaseError):
        with store.db(write=True) as conn:conn.exec_driver_sql(statement)
    assert audit.verify('default')['valid'] and len(audit.history('default'))==1


def test_rollback_never_seals_uncommitted_history():
    with pytest.raises(RuntimeError):
        with store.db(write=True) as conn:
            store.put(conn,'sandbox_call',{'id':'bad','status':'running'},'default')
            raise RuntimeError('rollback')
    assert not audit.history('default') and not store.get('bad','sandbox_call')
    result=audit.verify('default');assert result['valid'] and result['seq']==0
    event();assert audit.verify('default')['seq']==1


def test_parallel_writers_form_one_contiguous_workspace_chain():
    # Initialise schema before exercising many concurrent worker connections.
    with store.db():pass
    def write(i):event(str(i))
    with ThreadPoolExecutor(max_workers=6) as pool:list(pool.map(write,range(30)))
    result=audit.verify('default');assert result['valid'] and result['fully_checkpointed'] and result['seq']==30
    rows=audit.history('default',limit=100);assert [r['seq'] for r in rows]==list(range(1,31))


def test_summary_minimizes_secrets_and_deduplicates_resource_samples(monkeypatch):
    monkeypatch.setenv('DASHSCOPE_API_KEY','private-model-secret')
    first={'id':'box','run_id':'run','status':'running','resources':{'pids':2,'sampled_at':1},'question':'PRIVATE_BUYER','access_token':'private-model-secret','stdout':'DO_NOT_COPY','created_at':1}
    store.save(first,'sandbox_run')
    store.save({**first,'resources':{'pids':3,'sampled_at':2},'updated_at':2},'sandbox_run')
    rows=audit.history('default');assert len(rows)==1
    encoded=json.dumps(rows)
    assert all(s not in encoded for s in ('private-model-secret','PRIVATE_BUYER','DO_NOT_COPY'))
    store.save({**first,'status':'failed','resource_trip':True},'sandbox_run')
    assert len(audit.history('default'))==2


@pytest.mark.parametrize('sql,code',[
    ("UPDATE audit_events_v1 SET payload='{}' WHERE seq=1",'AUDIT_EVENT_MISMATCH'),
    ('DELETE FROM audit_events_v1 WHERE seq=2','AUDIT_SEQUENCE_GAP'),
    ('DELETE FROM audit_events_v1 WHERE seq=3','AUDIT_TRUNCATED'),
    ('DELETE FROM audit_events_v1','AUDIT_TRUNCATED'),
    ("UPDATE audit_events_v1 SET event_hash='"+'f'*64+"' WHERE seq=1",'AUDIT_EVENT_MISMATCH'),
])
def test_verifier_detects_admin_modification_gaps_and_tail_deletion(sql,code):
    for i in range(3):event(str(i))
    corrupt(sql)
    result=audit.verify('default');assert not result['valid'] and result['code']==code


def test_rehashing_entire_chain_without_secret_fails_authentication():
    for i in range(3):event(str(i))
    rows=audit.history('default');previous=audit.ZERO
    with store.db(write=True) as conn:
        for name in audit.SQLITE_GUARDS:conn.exec_driver_sql('DROP TRIGGER '+name)
        for row in rows:
            row['payload']['summary']['status']='forged'
            row['prev_hash']=previous;row['event_hash']=audit.event_digest(row,row['payload']);previous=row['event_hash']
            conn.execute(text('UPDATE audit_events_v1 SET payload=:payload,prev_hash=:prev,event_hash=:hash WHERE seq=:seq'),{'payload':audit.canonical(row['payload']),'prev':row['prev_hash'],'hash':row['event_hash'],'seq':row['seq']})
        for ddl in audit.SQLITE_GUARDS.values():conn.exec_driver_sql(ddl)
    assert not audit.verify('default')['valid']


def test_checkpoint_corruption_missing_key_and_schema_are_detected():
    event();original=checkpoint_path().read_bytes()
    checkpoint_path().write_text('{}');assert audit.verify('default')['code']=='AUDIT_CHECKPOINT'
    checkpoint_path().write_bytes(original);checkpoint_path().unlink()
    assert audit.verify('default')['code']=='AUDIT_CHECKPOINT_MISSING'
    checkpoint_path().write_bytes(original);checkpoint_path().chmod(0o600)
    key=Path(os.environ['AUDIT_INTEGRITY_DIR'])/(audit.namespace()+'.key');key.unlink()
    assert audit.verify('default')['code']=='AUDIT_KEY'
    with pytest.raises(audit.AuditError):event('next')
    assert not store.get('next','sandbox_call')


def test_missing_trigger_blocks_writes_and_is_not_silently_repaired():
    event()
    with store.db(write=True) as conn:conn.exec_driver_sql('DROP TRIGGER audit_v1_no_update')
    assert audit.verify('default')['code']=='AUDIT_SCHEMA'
    with pytest.raises(audit.AuditError):event('blocked')
    assert not store.get('blocked','sandbox_call')
    # Unrelated business reads remain usable; audit failures do not invent data.
    store.save({'id':'ordinary','value':1},'business_record')
    assert store.get('ordinary','business_record')['value']==1


def test_external_signed_checkpoint_detects_rollback_even_if_local_anchor_rewound():
    for i in range(3):event(str(i))
    trusted=audit.verify('default')['checkpoint']
    corrupt('DELETE FROM audit_events_v1 WHERE seq=3')
    # A stronger attacker also controls local checkpoint files and the signer.
    # An independently saved client copy still exposes the lost prefix.
    with store.db() as conn:
        with audit.files_lock() as fd:
            secret=audit.key(fd,conn);row=audit.tail(conn,'default')
            audit.write_file(fd,audit.checkpoint_name('default'),audit.canonical(audit.signed_checkpoint('default',row['seq'],row['event_hash'],secret)).encode())
    assert audit.verify('default')['valid']
    assert audit.verify('default',trusted)['code']=='AUDIT_TRUNCATED'
    assert audit.verify('default')['code']=='AUDIT_TRUNCATED'
    with pytest.raises(audit.AuditError):audit.seal('default')


def test_committed_checkpoint_failure_is_explicit_and_recoverable(monkeypatch):
    event();original=audit.write_file
    def fail(fd,name,raw):raise OSError('disk unavailable')
    monkeypatch.setattr(audit,'write_file',fail)
    with pytest.raises(audit.AuditError) as exc:event('second')
    assert exc.value.committed and store.get('second','sandbox_call')
    result=audit.verify('default');assert result['valid'] and not result['fully_checkpointed']
    monkeypatch.setattr(audit,'write_file',original)
    result=audit.seal('default');assert result['valid'] and result['fully_checkpointed']


def test_projection_cleanup_preserves_history_and_records_deletion():
    event();store.remove('call','sandbox_call','default')
    assert not store.get('call','sandbox_call')
    assert len(audit.history('default'))==2 and audit.history('default')[-1]['payload']['action']=='projection_deleted'
    assert audit.verify('default')['valid']


def test_legacy_backfill_is_idempotent_and_never_claims_original_event_integrity():
    # Existing DB rows written by the old release had no authenticated history.
    with store.db(write=True) as conn:
        conn.execute(store.records.insert().values(kind='sandbox_run',id='old',shop='default',payload=json.dumps({'id':'old','status':'completed','created_at':1})))
    assert audit.backfill('default')['imported']==1 and audit.backfill('default')['imported']==0
    row=audit.history('default')[0]
    assert row['source_kind']=='legacy:sandbox_run' and row['payload']['historical_integrity']=='not_proven'
    assert row['recorded_ns']>1_000_000_000


def test_owner_routes_workspace_isolation_and_alerts(env,monkeypatch):
    event();event('foreign',workspace='other')
    rows=env.get('/api/audit/events').json()['events'];assert len(rows)==1 and rows[0]['workspace']=='default'
    assert env.get('/api/audit/events?limit=201').status_code==422
    result=env.post('/api/audit/verify',json={}).json();assert result['valid']
    assert env.get('/api/audit/checkpoint').json()['checkpoint']['seq']==1
    corrupt("UPDATE audit_events_v1 SET payload='{}' WHERE workspace='default'")
    result=env.post('/api/audit/verify',json={}).json();assert not result['valid']
    assert env.get('/api/audit/status').json()['last_verification']['active']
    with pytest.raises(audit.AuditError):event('blocked')
    monkeypatch.setenv('APP_TOKEN','owner-token')
    assert env.get('/api/audit/events').status_code==401
    assert env.post('/api/audit/verify',json={}).status_code==401


def test_periodic_verification_detects_deleted_workspace_history():
    event();corrupt('DELETE FROM audit_events_v1')
    outcomes=audit.monitor_once(force=True)
    assert len(outcomes)==1 and not outcomes[0]['valid']
    assert store.get('default',audit.ALERT_KIND)['active']


def test_signing_key_and_checkpoint_symlinks_are_rejected(tmp_path):
    event();anchor=checkpoint_path();raw=anchor.read_bytes();anchor.unlink()
    outside=tmp_path/'outside';outside.write_bytes(raw);anchor.symlink_to(outside)
    assert not audit.verify('default')['valid']
    assert outside.read_bytes()==raw


def test_file_upload_body_survives_postcommit_checkpoint_failure(monkeypatch,tmp_path):
    from cryptography.fernet import Fernet
    from app import task_files
    monkeypatch.setenv('SANDBOX_ARTIFACT_KEY',Fernet.generate_key().decode());monkeypatch.setenv('SANDBOX_ARTIFACT_DIR',str(tmp_path/'files'))
    event();original=audit.write_file
    monkeypatch.setattr(audit,'write_file',lambda *args:(_ for _ in ()).throw(OSError('disk unavailable')))
    with pytest.raises(audit.AuditError) as exc:task_files.save('default','test.csv',b'a,b\n1,2',True)
    assert exc.value.committed
    records=store.list_records('task_file');assert len(records)==1
    assert task_files.read('default',records[0]['id'])[1]==b'a,b\n1,2'
    monkeypatch.setattr(audit,'write_file',original);audit.seal('default')


def test_no_file_deletion_if_audit_append_fails(monkeypatch,tmp_path):
    from cryptography.fernet import Fernet
    from app import task_files
    monkeypatch.setenv('SANDBOX_ARTIFACT_KEY',Fernet.generate_key().decode());monkeypatch.setenv('SANDBOX_ARTIFACT_DIR',str(tmp_path/'files'))
    record=task_files.save('default','test.csv',b'a,b\n1,2',True)
    original=audit.append
    monkeypatch.setattr(audit,'append',lambda *a,**kw:(_ for _ in ()).throw(audit.AuditError('AUDIT_UNAVAILABLE')))
    with pytest.raises(audit.AuditError):task_files.delete('default',record['id'])
    assert task_files.read('default',record['id'])[1]==b'a,b\n1,2'
    monkeypatch.setattr(audit,'append',original)


def test_fixed_file_orphan_sweep_preserves_registered_general_task_files(monkeypatch,tmp_path):
    import time,hashlib
    from cryptography.fernet import Fernet
    from app import task_files,sandbox_files
    monkeypatch.setenv('SANDBOX_ARTIFACT_KEY',Fernet.generate_key().decode());monkeypatch.setenv('SANDBOX_ARTIFACT_DIR',str(tmp_path/'files'))
    record=task_files.save('default','test.csv',b'a,b\n1,2',True)
    path=tmp_path/'files'/hashlib.sha256(b'default').hexdigest()/(record['id']+'.bin')
    os.utime(path,(time.time()-8*86400,)*2);sandbox_files.sweep_orphans('default')
    assert task_files.read('default',record['id'])[1]==b'a,b\n1,2'


def test_invalid_reference_does_not_block_a_valid_workspace(env):
    event();event('other',workspace='other')
    wrong=audit.verify('other')['checkpoint']
    result=env.post('/api/audit/verify',json={'expected_checkpoint':wrong}).json()
    assert result['code']=='AUDIT_REFERENCE_INVALID'
    assert not store.get('default',audit.ALERT_KIND)
    event('still-allowed');assert audit.verify('default')['valid']


def test_provided_signing_key_is_redacted_and_never_generated_or_exported(monkeypatch):
    secret=base64.urlsafe_b64encode(b'audit-test-secret-value-32-bytes!!'[:32]).decode()
    monkeypatch.setenv('AUDIT_HMAC_KEY',secret)
    event(name='contains '+secret)
    rows=audit.history('default');assert secret not in json.dumps(rows)
    assert secret not in json.dumps(audit.verify('default'))
    assert not list(Path(os.environ['AUDIT_INTEGRITY_DIR']).glob('*.key'))


def test_sandbox_is_physically_stopped_if_final_audit_write_fails(engine,monkeypatch):
    import asyncio,time
    from app import sandbox
    from app.task_sandbox import task_scope
    ctx={'workspace':'default','run_id':'run','step_id':'one','attempt_id':'attempt','assert_current':lambda c:None,'deadline_monotonic':time.monotonic()+120}
    def after_start():monkeypatch.setattr(audit,'append',lambda *a,**kw:(_ for _ in ()).throw(audit.AuditError('AUDIT_STORAGE')))
    engine[0]['after_start']=after_start
    async def work():
        async with task_scope(ctx) as task:
            await task.run(ctx,'pricing_v1',{'unit_cost':'10','logistics':'1','fixed_fees':'1','fee_rate':'0.1','target_margin':'0.2','available':3,'listing_cap':2})
    with pytest.raises(sandbox.SandboxError) as exc:asyncio.run(work())
    assert exc.value.observation['code']=='AUDIT_INTEGRITY' and exc.value.observation['stopped_confirmed']
    assert engine[0]['container'] is None


def test_missing_primary_anchor_cannot_hide_a_saved_external_reference():
    event();trusted=audit.verify('default')['checkpoint']
    assert audit.verify('default',trusted)['valid']
    corrupt('DELETE FROM audit_events_v1');checkpoint_path().unlink()
    assert not audit.verify('default')['valid']


def test_full_scan_detects_illegal_sequence_rows_even_if_admin_bypassed_checks():
    event()
    with store.db(write=True) as conn:
        row=dict(conn.execute(select(audit.events)).mappings().first())
        row.update(seq=-1,event_id='00000000-0000-0000-0000-000000000000')
        conn.exec_driver_sql('PRAGMA ignore_check_constraints=ON')
        try:conn.execute(audit.events.insert().values(**row))
        finally:conn.exec_driver_sql('PRAGMA ignore_check_constraints=OFF')
    assert not audit.verify('default')['valid']
