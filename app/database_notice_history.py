"""Immutable notification outcomes, observations and per-attempt execution trail."""
import time
from uuid import uuid4
from app import store, completion_review as cr

TERMINAL={'applied','ignored','source_closed'}


def write_state(conn,workspace,state):
    store.put(conn,'database_resolution',state,workspace)
    if state.get('attempt_id'):
        attempt=store.get(state['attempt_id'],'database_notice_attempt',workspace,conn) or {
            'id':state['attempt_id'],'notification_id':state['id'],'action':state.get('action'),
            'created_at':time.time(),'event_generation':state.get('event_generation'),'steps':[]}
        step={'status':state['status'],'message':state.get('message',''),'at':time.time()}
        if not attempt['steps'] or attempt['steps'][-1]['status']!=step['status'] or attempt['steps'][-1]['message']!=step['message']:
            attempt['steps'].append(step)
        attempt.update(status=state['status'],message=state.get('message'),updated_at=time.time(),plan_id=state.get('plan_id'),
            checks=state.get('checks'),adopted_rule_ids=state.get('adopted_rule_ids',[]))
        store.put(conn,'database_notice_attempt',attempt,workspace)


def attempts(workspace,key,generation=None):
    return sorted([r for r in store.list_records('database_notice_attempt',workspace) if r.get('notification_id')==key and (generation is None or r.get('event_generation')==generation)],key=lambda r:r.get('created_at',0))


def observe(workspace,row,source):
    """Polling does not increase counts; a new source attempt/evidence stamp does."""
    signature=cr.checksum([source.get('business_key'),source.get('table'),source.get('code')])
    stamp=cr.checksum([source.get('started_at'),source.get('updated_at'),source.get('sealed_conflict')])
    old=store.get(row['id'],'database_notice_observation',workspace)
    archived=[r for r in store.list_records('database_notice_archive',workspace) if r.get('origin_id')==row['id']]
    if old and old.get('signature')==signature and old.get('stamp')==stamp and not (archived and old.get('last_seen_at',0)<=max(r['archived_at'] for r in archived)):return old
    # The fast path above is read-only; actual changes are still rechecked under
    # the write transaction so concurrent observers cannot fork a generation.
    with store.db(write=True) as conn:
        old=store.get(row['id'],'database_notice_observation',workspace,conn)
        archived=[r for r in store.list_records('database_notice_archive',workspace) if r.get('origin_id')==row['id']]
        if old and old.get('signature')==signature and old.get('stamp')==stamp and not (archived and old.get('last_seen_at',0)<=max(r['archived_at'] for r in archived)):return old
        old_same=old and old.get('signature')==signature and not (archived and old.get('last_seen_at',0)<=max(r['archived_at'] for r in archived))
        value={'id':row['id'],'generation':old.get('generation') if old_same else str(uuid4()),'signature':signature,'stamp':stamp,'count':old.get('count',0)+1 if old_same else 1,
            'first_seen_at':old['first_seen_at'] if old_same else time.time(),'last_seen_at':time.time(),
            'previous_event_id':max(archived,key=lambda r:r['archived_at'])['id'] if archived else None}
        store.put(conn,'database_notice_observation',value,workspace)
        return value


def archive(workspace,row):
    state=row.get('resolution') or {}
    if not state.get('verified') or state.get('status') not in TERMINAL:return
    identity=cr.checksum([row['id'],state.get('plan_id'),state['status']])
    if store.get(identity,'database_notice_archive',workspace):return
    with store.db(write=True) as conn:
        if store.get(identity,'database_notice_archive',workspace,conn):return
        snapshot={**row,'id':identity,'origin_id':row['id'],'active':False,'terminal':True,
                  'archived_at':state.get('verified_at') or time.time(),'can_act':False}
        snapshot['attempts']=attempts(workspace,row['id'],state.get('event_generation'))
        store.put(conn,'database_notice_archive',snapshot,workspace)


def archives(workspace):
    rows=store.list_records('database_notice_archive',workspace)
    first=store.list_records('order_rule_first_hit',workspace)
    for row in rows:
        version=((row.get('resolution') or {}).get('checks') or {}).get('rule_version')
        row['rule_first_hit']=next((r for r in first if r.get('shop_id')==row.get('shop_id') and r.get('version')==version),None)
    return rows
