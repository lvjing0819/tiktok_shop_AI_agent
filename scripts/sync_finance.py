"""Fetch all supported historical finance; resume without rewriting accepted raw data."""
import argparse
import asyncio
import fcntl
import json
import logging
import os
import sys
import time
import httpx
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from dotenv import load_dotenv
load_dotenv(ROOT / '.env')
from app import analytics_sources, native_finance_sync, finance_capture_sync, store, shop_api


async def run(args):
    shops = analytics_sources.shops(args.workspace)
    if args.shop:
        shops = [s for s in shops if s['id'] == args.shop]
    if not shops:
        raise SystemExit('没有符合条件的已授权店铺')
    async def capture(shop):
        emitted = 0
        last_phase = None
        def progress(state):
            nonlocal emitted, last_phase
            now = time.monotonic()
            if now - emitted < 15 and last_phase == state['phase'] and state['status'] == 'running':
                return
            emitted, last_phase = now, state['phase']
            print(json.dumps({'shop_id': shop['id'], 'region': shop['region'], **{k: state.get(k) for k in
                ('status', 'phase', 'raw_only', 'cursor', 'statements_seen', 'order_count', 'processed_in_phase', 'decision_count', 'error', 'error_detail')}}, ensure_ascii=False), flush=True)
        async with httpx.AsyncClient(timeout=30, follow_redirects=False,
                limits=httpx.Limits(max_connections=args.concurrency, max_keepalive_connections=args.concurrency)) as client:
            client_token = shop_api.request_client.set(client)
            try:
                state = await native_finance_sync.sync_shop(args.workspace, shop['id'], progress=progress, concurrency=args.concurrency, refresh=args.refresh, raw_only=args.raw_only)
            finally:
                shop_api.request_client.reset(client_token)
        return state['status']
    token = finance_capture_sync.request_gate.set(asyncio.Semaphore(args.concurrency))
    try:
        statuses = await asyncio.gather(*(capture(shop) for shop in shops))
    finally:
        finance_capture_sync.request_gate.reset(token)
    return 0 if all(s in ('completed', 'completed_with_reviews') for s in statuses) else 2


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--workspace', default='default')
    parser.add_argument('--shop')
    parser.add_argument('--concurrency', type=int, choices=range(1, 5), default=4)
    parser.add_argument('--raw-only', action='store_true', help='仅捕获财务原始记录，不生成或重算SKU汇总金额')
    parser.add_argument('--refresh', action='store_true', help='显式重新从API全量读取；默认恢复本轮断点')
    args = parser.parse_args()
    os.chdir(ROOT)
    logging.getLogger('httpx').setLevel(logging.WARNING)
    folder = ROOT / 'work' / 'finance-capture'; folder.mkdir(parents=True, exist_ok=True)
    with (folder / 'sync.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit('已有财务同步进程，不重复启动')
        raise SystemExit(asyncio.run(run(args)))


if __name__ == '__main__':
    main()
