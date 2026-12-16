"""Persist approved migration, then probe the actual API; never bypass source checks."""
import argparse
import json
import os
import sys
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT))
from dotenv import load_dotenv
load_dotenv(ROOT/'.env');os.chdir(ROOT)
from app import analytics_sources as source,data_source_migration as migration


def main():
    parser=argparse.ArgumentParser();parser.add_argument('--workspace',default='default');parser.add_argument('--shop')
    args=parser.parse_args()
    shops=[s for s in source.shops(args.workspace) if not args.shop or s['id']==args.shop]
    if not shops:parser.error('没有匹配的已授权店铺')
    for shop in shops:migration.request(args.workspace,shop['id'])
    import httpx
    headers={'x-shop-id':args.workspace}
    if os.getenv('APP_TOKEN'):headers['authorization']='Bearer '+os.environ['APP_TOKEN']
    try:
        r=httpx.get('http://127.0.0.1:8000/api/analytics/data-source-runtime',headers=headers,timeout=30,follow_redirects=False)
        print(json.dumps({'api_runtime_http_status':r.status_code,'api_runtime_loaded':r.status_code==200}),flush=True)
    except httpx.HTTPError as exc:print(json.dumps({'api_runtime_loaded':False,'error_type':type(exc).__name__}),flush=True)
    for result in migration.reconcile(args.workspace,force=True):print(json.dumps(result,ensure_ascii=False),flush=True)

if __name__=='__main__':main()
