"""Read-only native-value, payment-link and untouched-SKU acceptance audit."""
import argparse,json,os,sqlite3,sys
from collections import Counter,defaultdict
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo
ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT))
from dotenv import load_dotenv
load_dotenv(ROOT/'.env')
from app import store,order_ledger as raw,raw_financial_records as ledger
from scripts.rebuild_raw_finance import sku_fingerprint,save


def audit():
    url=store.database_url()
    if not url.startswith('sqlite:///'):raise ValueError('仅支持已核验SQLite项目')
    c=sqlite3.connect('file:'+url[10:]+'?mode=ro',uri=True);c.row_factory=sqlite3.Row
    c.execute('PRAGMA query_only=ON');c.execute('BEGIN')
    columns=c.execute('PRAGMA table_info('+ledger.TABLE+')').fetchall()
    pk=[r['name'] for r in sorted(columns,key=lambda r:r['pk']) if r['pk']]
    counts=Counter();types=Counter();payment=defaultdict(Counter);problems=[];groups=defaultdict(set);declared=defaultdict(set)
    for row in c.execute('select * from '+ledger.TABLE):
        key=(row['workspace'],row['shop_id']);counts[key]+=1;types[(row['shop_id'],row['type'])]+=1
        payment[key]['payment_id_present']+=row['payment_id'] is not None
        payment[key]['payment_time_present']+=row['payment_time'] is not None
        try:
            doc=raw.unseal(row['sealed']);record=doc['record'];context=doc['context'];enrichment=doc['statement_payment']
            expected=ledger.prepare(row['workspace'],row['shop_id'],row['statement_id'],record,context,enrichment)
            mismatches=[]
            for field,value in expected.items():
                if field in ('sealed','observed_at'):continue
                actual=row[field]
                if field in ledger.JSON_FIELDS and actual is not None:actual=json.loads(actual)
                if actual!=value:mismatches.append(field)
            if doc.get('provenance',{}).get('join')!=['workspace','shop_id','statement_id']:mismatches.append('payment_join_provenance')
            if mismatches:problems.append({'shop_id':row['shop_id'],'id':row['id'],'fields':mismatches})
            group=(*key,row['statement_id']);groups[group].add(row['id']);declared[group].add(context.get('total_count'))
        except Exception as e:problems.append({'shop_id':row['shop_id'],'id':row['id'],'error_class':type(e).__name__})
    page_problems=[]
    for key,ids in groups.items():
        if declared[key]!={len(ids)}:page_problems.append({'workspace':key[0],'shop_id':key[1],'statement_id':key[2],
            'stored_rows':len(ids),'api_declared_totals':sorted(declared[key],key=str)})
    c.rollback();c.close()
    return {'checked_at':datetime.now(ZoneInfo('Asia/Shanghai')).isoformat(),'table':ledger.TABLE,'primary_key':pk,
        'no_source_columns':not {'source','source_id'}&{r['name'] for r in columns},'rows':sum(counts.values()),
        'shops':[{'workspace':w,'shop_id':s,'rows':n,**payment[(w,s)]} for (w,s),n in sorted(counts.items())],
        'types':[{'shop_id':s,'type':t,'rows':n} for (s,t),n in sorted(types.items())],
        'native_or_payment_mismatches':problems,'statement_page_count_mismatches':page_problems,
        'sku_fingerprint':sku_fingerprint(),'read_only_database_audit':True}


def main():
    p=argparse.ArgumentParser();p.add_argument('--output',type=Path,required=True);args=p.parse_args();os.chdir(ROOT)
    result=audit();save(args.output,result);print(json.dumps(result,ensure_ascii=False))
    if result['primary_key']!=['workspace','shop_id','id'] or not result['no_source_columns'] or result['native_or_payment_mismatches'] or result['statement_page_count_mismatches']:raise SystemExit(2)


if __name__=='__main__':main()
