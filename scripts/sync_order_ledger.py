"""Populate the approved three business tables; stop on every unresolved change."""
import argparse
import asyncio
import os
import sqlite3
import time
from pathlib import Path
from dotenv import load_dotenv
load_dotenv()


def backup_sqlite():
    url=os.getenv('DATABASE_URL','')
    if url and not url.startswith('sqlite:///'):
        raise SystemExit('请先完成数据库备份；本机启动器不自动备份远程数据库。')
    path=Path(url.removeprefix('sqlite:///') if url else os.getenv('DATABASE_PATH','shop.sqlite')).resolve()
    if not path.exists():raise SystemExit('找不到现有数据库，未创建新库。')
    destination=Path('../../work/order-ledger-backups').resolve();destination.mkdir(parents=True,exist_ok=True)
    target=destination/f'before-three-tables-{time.time_ns()}.sqlite'
    with sqlite3.connect(path) as source,sqlite3.connect(target) as copy:source.backup(copy)
    target.chmod(0o600)
    print('现有数据库已完成本机备份。',flush=True)


async def capture(workspace,selected):
    from app import analytics_sources,order_ledger_sync
    shops=analytics_sources.shops(workspace)
    if selected:shops=[s for s in shops if s['id']==selected]
    if not shops:raise SystemExit('没有符合条件的已授权店铺。')
    for shop in shops:
        emitted=0
        def progress(**state):
            nonlocal emitted
            count=state['orders_seen']+state['flows_seen']
            if count-emitted>=100 or state['status']!='running':
                print(f"{shop['region']}: {state['status']}，订单 {state['orders_seen']}，平台流水 {state['flows_seen']}",flush=True)
                emitted=count
        try:
            await order_ledger_sync.sync_shop(workspace,shop['id'],progress=progress)
        except Exception as exc:
            from app.order_ledger import IdentityConflict
            if isinstance(exc,IdentityConflict):
                print({'error':'BUSINESS_KEY_CONFLICT','table':exc.table,'key':exc.key,'changed_fields':exc.fields},flush=True)
            else:print({'error_type':type(exc).__name__,'message':'同步已停止，未覆盖既有记录。请核对本机 canonical_sync 状态。'},flush=True)
            raise SystemExit(2) from None


def main():
    parser=argparse.ArgumentParser();parser.add_argument('--workspace',default='default');parser.add_argument('--shop')
    args=parser.parse_args();backup_sqlite();asyncio.run(capture(args.workspace,args.shop))

if __name__=='__main__':main()
