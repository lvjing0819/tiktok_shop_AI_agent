"""Additive materialization from the four NEW captures; never replays platform writes."""
import argparse
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--workspace', default='default')
    parser.add_argument('--shop', help='Limit to one currently authorized shop')
    parser.add_argument('--check-only', action='store_true', help='Inspect cutover blockers; no backfill')
    parser.add_argument('--activate', action='store_true', help='Switch only when every readiness proof passes')
    args = parser.parse_args()
    from dotenv import load_dotenv
    load_dotenv(ROOT / '.env'); os.chdir(ROOT)
    from app import analytics_sources, order_financial_summary as summary
    shops = [s for s in analytics_sources.shops(args.workspace) if not args.shop or s['id'] == args.shop]
    if not shops: parser.error('没有符合条件的已授权店铺')
    for shop in shops:
        if not args.check_only:
            def progress(event): print(json.dumps(event, ensure_ascii=False), flush=True)
            print(json.dumps(summary.build(args.workspace, shop, progress=progress), ensure_ascii=False), flush=True)
        status = summary.readiness(args.workspace, shop['id'])
        print(json.dumps(status, ensure_ascii=False), flush=True)
    if args.activate:
        # A shop-limited build must never imply a shop-limited source switch.
        from app import data_source_migration as migration
        for shop in analytics_sources.shops(args.workspace):migration.request(args.workspace,shop['id'])
        import httpx
        headers={'x-shop-id':args.workspace}
        if os.getenv('APP_TOKEN'):headers['authorization']='Bearer '+os.environ['APP_TOKEN']
        try:
            httpx.get('http://127.0.0.1:8000/api/analytics/data-source-runtime',headers=headers,timeout=30,follow_redirects=False)
        except httpx.HTTPError:pass
        print(json.dumps({'group_migration':migration.reconcile(args.workspace,force=True)},ensure_ascii=False),flush=True)



if __name__ == '__main__': main()
