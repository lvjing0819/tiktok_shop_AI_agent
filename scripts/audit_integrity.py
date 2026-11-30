"""Verify/export/seal authenticated history, or import labelled legacy snapshots."""
import argparse
import json
import os
from pathlib import Path
from dotenv import load_dotenv
from app import audit_ledger as ledger


def main():
    load_dotenv()
    parser=argparse.ArgumentParser(description='Audit integrity administration; never prints signing keys')
    parser.add_argument('command',choices=['verify','export','seal','backfill'])
    parser.add_argument('--workspace',default='default')
    parser.add_argument('--expected',type=Path,help='Independently saved signed checkpoint JSON')
    parser.add_argument('--output',type=Path,help='New checkpoint export file (must not exist)')
    parser.add_argument('--limit',type=int,default=5000)
    args=parser.parse_args()
    try:
        if not 1<=args.limit<=100000:parser.error('limit must be 1..100000')
        if args.command=='backfill':result=ledger.backfill(args.workspace,args.limit)
        elif args.command=='seal':result=ledger.seal(args.workspace)
        else:
            expected=None
            if args.expected:
                if args.expected.stat().st_size>16384:parser.error('checkpoint too large')
                expected=json.loads(args.expected.read_text())
            result=ledger.record_verification(args.workspace,ledger.verify(args.workspace,expected))
            if args.command=='export':
                if not args.output:parser.error('export needs --output')
                if not result['valid'] or not result['fully_checkpointed'] or not result.get('checkpoint'):raise ledger.AuditError('AUDIT_EXPORT_BLOCKED')
                fd=os.open(args.output,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
                with os.fdopen(fd,'w') as f:json.dump(result['checkpoint'],f,ensure_ascii=False,indent=2);f.flush();os.fsync(f.fileno())
        print(json.dumps(result,ensure_ascii=False,indent=2))
        return 0 if result.get('valid',True) and result.get('fully_checkpointed',True) else 2
    except ledger.AuditError as exc:
        print(json.dumps({'valid':False,'code':exc.code,'database_committed':exc.committed,'automatic_retry':False},ensure_ascii=False))
        return 2


if __name__=='__main__':raise SystemExit(main())
