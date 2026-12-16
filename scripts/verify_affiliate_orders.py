"""Independent read-only verification against encrypted live API page evidence."""
import json
import os
import sqlite3
import sys
import hashlib
from collections import defaultdict
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT))
from dotenv import load_dotenv
from cryptography.fernet import Fernet
load_dotenv(ROOT/'.env')


def run(workspace='default'):
    url=os.getenv('DATABASE_URL','')
    if url and not url.startswith('sqlite:///'):raise RuntimeError('此只读验收脚本仅支持SQLite')
    path=url[10:] if url else os.getenv('DATABASE_PATH','shop.sqlite')
    if not os.path.isabs(path):path=str(ROOT/path)
    conn=sqlite3.connect('file:'+path+'?mode=ro',uri=True);conn.row_factory=sqlite3.Row
    conn.execute('BEGIN')
    rows=[dict(r) for r in conn.execute('SELECT * FROM platform_affiliate_orders_v1 WHERE workspace=?',(workspace,))]
    technical=[(r[0],json.loads(r[1])) for r in conn.execute(
        'SELECT kind,payload FROM records_v2 WHERE shop=? AND kind IN (?,?,?)',
        (workspace,'affiliate_order_capture','affiliate_api_read','affiliate_order_window'))]
    conn.close()  # No long-lived reader lock while decrypting and comparing.
    cipher=Fernet((os.getenv('SHOP_TOKEN_ENCRYPTION_KEY') or os.getenv('ADS_TOKEN_ENCRYPTION_KEY')).encode())
    decode=lambda value:json.loads(cipher.decrypt(value.encode()))
    encoded=lambda value:json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(',',':'),allow_nan=False)
    normalized=lambda value:{**value,'skus':sorted(value['skus'],key=encoded)}
    digest=lambda value:hashlib.sha256(encoded(value).encode()).hexdigest()
    reads={r['id']:r for kind,r in technical if kind=='affiliate_api_read'}
    windows=[r for kind,r in technical if kind=='affiliate_order_window']
    runs=[r for kind,r in technical if kind=='affiliate_order_capture']
    stored={(r['shop_id'],r['order_id']):r for r in rows};errors=[];checks=0;shops=defaultdict(lambda:{'orders':0,'attributions':0,'verified_windows':0})
    if not runs:errors.append({'reason':'no_history_run_evidence'})
    for row in rows:
        value=decode(row['sealed']);checks+=1
        if value['id']!=row['order_id'] or value['create_time']!=row['create_time'] or digest(normalized(value))!=row['content_hash']:
            errors.append({'shop_id':row['shop_id'],'order_id':row['order_id'],'reason':'stored_hash_or_identity'})
        if value['skus']!=json.loads(row['skus']) or len(value['skus'])!=row['attribution_count']:
            errors.append({'shop_id':row['shop_id'],'order_id':row['order_id'],'reason':'attribution_projection'})
        for column,field in [('sku_ids','sku_id'),('product_ids','product_id'),('creator_usernames','creator_username'),('settlement_statuses','settlement_status')]:
            checks+=1
            wanted=sorted({s[field] for s in value['skus'] if isinstance(s.get(field),str) and s[field]})
            if json.loads(row[column])!=wanted:errors.append({'shop_id':row['shop_id'],'order_id':row['order_id'],'reason':column})
        shops[row['shop_id']]['orders']+=1;shops[row['shop_id']]['attributions']+=len(value['skus'])
    for window in windows:
        if not window['complete']:
            errors.append({'shop_id':window['shop_id'],'reason':'incomplete_window'});continue
        pages=decode(reads[window['read_id']]['sealed_pages']);grouped={};count=0
        for page in pages:
            response=page['response'];checks+=1
            if response['code']!=0:errors.append({'reason':'api_not_success'})
            for order in response['data'].get('orders',[]):
                merged=grouped.setdefault(order['id'],{**order,'skus':[]})
                merged['skus'].extend(order['skus']);count+=len(order['skus'])
        if pages[-1]['response']['data'].get('next_page_token') or count!=pages[-1]['response']['data']['total_count']:
            errors.append({'shop_id':window['shop_id'],'reason':'pagination_total'})
        for oid,value in grouped.items():
            checks+=1;saved=stored.get((window['shop_id'],oid))
            if not saved or normalized(value)!=normalized(decode(saved['sealed'])):
                errors.append({'shop_id':window['shop_id'],'order_id':oid,'reason':'source_differs_from_table'})
        if len(grouped)!=window['order_count'] or count!=window['attribution_count']:errors.append({'reason':'window_counts'})
        shops[window['shop_id']]['verified_windows']+=1
    for run in runs:
        segments=sorted((w['from_time'],w['to_time']) for w in windows if w['shop_id']==run['shop_id'])
        cursor=run['from_time']
        for lo,hi in segments:
            if lo>cursor:errors.append({'shop_id':run['shop_id'],'reason':'boundary_gap'})
            cursor=max(cursor,hi)
        checks+=1
        if run['status']!='completed' or cursor<run['to_time']:errors.append({'shop_id':run['shop_id'],'reason':'history_unfinished'})
    return {'workspace':workspace,'read_only':True,'table':'platform_affiliate_orders_v1','rows':len(rows),
        'shops':dict(shops),'checks':checks,'mismatch_count':len(errors),'examples':errors[:10],'passed':not errors}

if __name__=='__main__':
    result=run(sys.argv[1] if len(sys.argv)>1 else 'default');print(json.dumps(result,ensure_ascii=False,indent=2))
    raise SystemExit(0 if result['passed'] else 2)
