"""Independent, SQLite-enforced read-only reconciliation of the new read model."""
import argparse
from collections import defaultdict
from decimal import Decimal
import json
import os
from pathlib import Path
import re
import sqlite3
from cryptography.fernet import Fernet
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]


def main():
    p = argparse.ArgumentParser(); p.add_argument('--workspace', default='default'); args = p.parse_args()
    load_dotenv(ROOT / '.env')
    url = os.getenv('DATABASE_URL', '')
    if url and not url.startswith('sqlite:///'): p.error('本次独立只读核验仅支持SQLite')
    filename = Path(url[10:] if url else os.getenv('DATABASE_PATH', 'shop.sqlite'))
    if not filename.is_absolute(): filename = ROOT / filename
    specs = json.loads((ROOT / 'app/order_summary_fields.json').read_text())['fields']
    columns = ['shop_id', 'order_id', 'order_status', 'order_create_time', 'item_quantity', 'sku_count',
        'financial_record_count', 'net_settlement_amount', 'order_settlement_amount', 'order_adjustment_amount',
        'compensation_amount', 'revenue_amount', 'fee_tax_amount', 'shipping_cost_amount', 'platform_adjustment_amount',
        'statement_ids', 'order_currency', 'order_payment_amount'] + [s['column'] for s in specs]
    assert all(re.fullmatch('[a-z0-9_]+', name) for name in columns)
    conn = sqlite3.connect('file:' + str(filename) + '?mode=ro', uri=True)
    conn.row_factory = sqlite3.Row; conn.execute('BEGIN')
    # Copy a single committed snapshot, then release the read lock before crypto/calculation.
    flows = conn.execute("SELECT shop_id,order_id,adjustment_order_id,associated_order_id,statement_id,sealed FROM platform_financial_records_v1 WHERE workspace=?", (args.workspace,)).fetchall()
    headers = conn.execute('SELECT shop_id,order_id,status,create_time,sealed FROM platform_order_headers_v1 WHERE workspace=?', (args.workspace,)).fetchall()
    items = conn.execute('SELECT shop_id,order_id,sku_id,sealed FROM platform_order_line_items_v1 WHERE workspace=?', (args.workspace,)).fetchall()
    rows = conn.execute('SELECT ' + ','.join(columns) + ' FROM platform_order_financial_summaries_v1 WHERE workspace=?', (args.workspace,)).fetchall()
    conn.close()
    cipher = Fernet((os.getenv('SHOP_TOKEN_ENCRYPTION_KEY') or os.getenv('ADS_TOKEN_ENCRYPTION_KEY', '')).encode())
    decode = lambda value: json.loads(cipher.decrypt(value.encode()))
    groups = defaultdict(list); quantities = defaultdict(int); skus = defaultdict(set)
    for row in flows:
        for oid in {row[f] for f in ('order_id','adjustment_order_id','associated_order_id') if row[f]}:
            groups[(row['shop_id'],oid)].append((row['statement_id'],decode(row['sealed'])['record']))
    for row in items:
        value = decode(row['sealed']); physical = value.get('sub_item_info')
        key = row['shop_id'], row['order_id']
        quantities[key] += len(physical) if isinstance(physical, list) and physical else 1
        skus[key].add(row['sku_id'])
    expected_headers = {(r['shop_id'], r['order_id']): r for r in headers}
    actual_rows = {(r['shop_id'], r['order_id']): r for r in rows}
    failures = []; checks = 0
    def compare(key, field, actual, expected, monetary=False):
        nonlocal checks
        checks += 1
        if monetary:
            actual = Decimal(actual) if actual is not None else None
            expected = Decimal(expected) if expected is not None else None
        if actual != expected:
            failures.append({'shop_id': key[0], 'order_id': key[1], 'field': field,
                'stored': str(actual) if actual is not None else None,
                'expected': str(expected) if expected is not None else None})
    def summed(values):
        values = list(values)
        return sum((Decimal(str(v)) for v in values), Decimal(0)) if values and all(v is not None for v in values) else None
    for key in sorted(set(expected_headers) | set(actual_rows)):
        if key not in expected_headers or key not in actual_rows:
            failures.append({'shop_id': key[0], 'order_id': key[1], 'field': 'row_coverage'}); continue
        row = actual_rows[key]; head = expected_headers[key]
        entries = groups.get(key, []); transactions = [v for sid, v in entries]
        ordinary = [v for v in transactions if v.get('type') == 'ORDER']
        adjusted = [v for v in transactions if v.get('type') != 'ORDER']
        paid = decode(head['sealed']).get('payment') or {}
        compare(key, 'order_status', row['order_status'], head['status'])
        compare(key, 'order_create_time', row['order_create_time'], head['create_time'])
        compare(key, 'order_currency', row['order_currency'], paid.get('currency'))
        compare(key, 'order_payment_amount', row['order_payment_amount'], paid.get('total_amount'), True)
        compare(key, 'item_quantity', row['item_quantity'], quantities[key])
        compare(key, 'sku_count', row['sku_count'], len(skus[key]))
        compare(key, 'financial_record_count', row['financial_record_count'], len(transactions))
        compare(key, 'statement_ids', sorted(json.loads(row['statement_ids'])), sorted({sid for sid, v in entries}))
        for name, values in [
            ('net_settlement_amount', [v['settlement_amount'] for v in transactions]),
            ('order_settlement_amount', [v['settlement_amount'] for v in ordinary]),
            ('order_adjustment_amount', [v['settlement_amount'] for v in adjusted]),
            ('compensation_amount', [v['settlement_amount'] for v in adjusted if v.get('type') in ('PLATFORM_REIMBURSEMENT', 'LOGISTICS_REIMBURSEMENT', 'SATISFACTION_SUBSIDY')]),
            ('platform_adjustment_amount', [v.get('adjustment_amount') for v in transactions]),
            *[(name, [v.get(name) for v in transactions]) for name in ('revenue_amount', 'fee_tax_amount', 'shipping_cost_amount')]]:
            compare(key, name, row[name], summed(values), True)
        for spec in specs:
            values = []
            for transaction in transactions:
                value = transaction
                for part in spec['path'].split('.'):
                    value = value.get(part) if isinstance(value, dict) else None
                values.append(value)
            compare(key, spec['column'], row[spec['column']], summed(values), True)
    orphaned = len(set(groups) - set(expected_headers))
    print(json.dumps({'workspace': args.workspace, 'read_only': True, 'orders': len(headers),
        'summary_rows': len(rows), 'detail_columns': len(specs), 'checks': checks,
        'mismatch_count': len(failures), 'mismatch_examples': failures[:10],
        'linked_finance_without_order': orphaned, 'passed': not failures and not orphaned}, ensure_ascii=False))
    return 0 if not failures and not orphaned else 1


if __name__ == '__main__': raise SystemExit(main())
