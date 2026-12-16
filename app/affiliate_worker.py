"""Dedicated trusted service for only approved Affiliate campaigns."""
import asyncio
import fcntl
import json
import logging
import os
import time
from pathlib import Path
from sqlalchemy import select
from dotenv import load_dotenv
from app import store
from app import affiliate_campaigns as campaigns, affiliate_engine

ROOT=Path(__file__).resolve().parents[1]
logger=logging.getLogger(__name__)


def work_root():return Path(os.getenv('AFFILIATE_WORK_DIR',str(ROOT/'work'/'affiliate')))


def due(now):
    with store.db() as conn:
        rows=[(workspace,json.loads(payload)) for workspace,payload in conn.execute(select(store.records.c.shop,store.records.c.payload).where(store.records.c.kind==campaigns.JOB))]
    return sorted([(workspace,row) for workspace,row in rows if row.get('status') in campaigns.ACTIVE and row.get('next_at',0)<=now],key=lambda x:x[1].get('next_at',0))


def process_one(now=None):
    root=work_root();root.mkdir(parents=True,exist_ok=True,mode=0o700)
    with (root/'worker.lock').open('a+') as lock:
        try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:return False
        rows=due(time.time() if now is None else now)
        if not rows:return False
        workspace,row=rows[0]
        asyncio.run(affiliate_engine.advance(workspace,row['id']))
        return True


def main():
    load_dotenv()
    from app import runtime_health
    runtime_health.start('affiliate')
    logging.basicConfig(level=logging.INFO)
    logging.getLogger('httpx').setLevel(logging.WARNING)
    logging.getLogger('httpcore').setLevel(logging.WARNING)
    while True:
        try:
            if not process_one():time.sleep(1)
        except Exception:
            logger.error('达人邀请任务暂未完成，请检查任务状态；不会自动重发未知写入')
            time.sleep(5)


if __name__=='__main__':main()
