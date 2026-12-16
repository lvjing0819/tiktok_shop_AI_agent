"""Ignore only the exact declined field values, never an entire future order."""
import time
from app import store, completion_review as cr, order_ledger as raw


def key(shop_id,oid):return cr.checksum(['ignored_order_change',shop_id,oid])


def save_ignored(conn,workspace,shop_id,oid,effects,decision):
    identity=key(shop_id,oid)
    previous=store.get(identity,'order_ignored_change',workspace,conn) or {}
    old=raw.unseal(previous['sealed']) if previous.get('sealed') else []
    merged={(r['table'],r['line_item_id']):r for r in old}
    for effect in effects:
        ident=(effect['table'],effect['line_item_id']);row=merged.get(ident,{'table':effect['table'],'line_item_id':effect['line_item_id'],'before':{},'after':{}})
        row['before'].update(effect['before']);row['after'].update(effect['after']);merged[ident]=row
    value={'id':identity,'shop_id':shop_id,'order_id':oid,'sealed':raw.seal(list(merged.values())),'decision_id':decision,'updated_at':time.time()}
    store.put(conn,'order_ignored_change',value,workspace)
    saved=store.get(identity,'order_ignored_change',workspace,conn)
    if raw.unseal(saved['sealed'])!=list(merged.values()):raise ValueError('忽略记录回读失败')


def filter_value(conn,workspace,shop_id,oid,table,line_id,before,incoming):
    saved=store.get(key(shop_id,oid),'order_ignored_change',workspace,conn)
    if not saved:return incoming
    value=dict(incoming)
    for row in raw.unseal(saved['sealed']):
        if row['table']!=table or row['line_item_id']!=line_id:continue
        for field,target in row['after'].items():
            if before.get(field)==row['before'].get(field) and incoming.get(field)==target:
                if field in before:value[field]=before[field]
                else:value.pop(field,None)
    return value
