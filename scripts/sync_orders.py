"""Capture all authorized shops; resumable, single-instance, every four hours."""
import argparse
import asyncio
import fcntl
import json
import logging
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from dotenv import load_dotenv
load_dotenv(ROOT / '.env')
from app import analytics_sources, order_capture, store


async def run(workspace, shop_id=None):
    results = []
    shops = analytics_sources.shops(workspace)
    if shop_id is not None:
        shops = [s for s in shops if s['id'] == shop_id]
    if not shops:
        raise RuntimeError('没有已授权店铺')
    for shop in shops:
        def progress(state):
            print(json.dumps({'shop_id': shop['id'], 'region': shop['region'], **{k: state.get(k) for k in
                ('status', 'mode', 'cursor', 'to_time', 'orders_seen', 'orders_inserted', 'error', 'changed_fields')}}, ensure_ascii=False), flush=True)
        try:
            result = await order_capture.sync(workspace, shop['id'], progress=progress)
            progress(result); results.append(result['status'])
        except Exception as exc:
            print(json.dumps({'shop_id': shop['id'], 'status': 'retry', 'error_type': type(exc).__name__}), flush=True)
            results.append('retry')
    return all(r == 'completed' for r in results)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--workspace', default='default')
    parser.add_argument('--shop', help='只同步此已授权店铺；不传则同步全部')
    parser.add_argument('--daemon', action='store_true')
    args = parser.parse_args()
    import os
    os.chdir(ROOT)
    logging.getLogger('httpx').setLevel(logging.WARNING)
    lockdir = ROOT / 'work' / 'order-capture'; lockdir.mkdir(parents=True, exist_ok=True)
    # All scheduled/manual invocations use the same OS lock; released after a crash.
    with (lockdir / 'sync.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print('已有订单同步进程，本次不重复启动。'); return
        while True:
            ok = asyncio.run(run(args.workspace, args.shop))
            if not args.daemon:
                raise SystemExit(0 if ok else 2)
            time.sleep(60)


if __name__ == '__main__':
    main()
