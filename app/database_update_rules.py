"""Versioned shared defaults. Database copy is a receipt, not an editable override."""
import json
from pathlib import Path
from app import store

RULES = json.loads(Path(__file__).with_suffix('.json').read_text(encoding='utf-8'))
KIND = 'database_update_rules'


def receipt(workspace):
    return dict(id=RULES['version'],workspace=workspace,rules=RULES)


def register(conn, workspace):
    record = receipt(workspace)
    existing = store.get(record['id'], KIND, workspace, conn)
    if existing is None:
        store.put(conn, KIND, record, workspace)
    if store.get(record['id'], KIND, workspace, conn) != record:
        raise ValueError('同版数据库更新规则与项目不一致，已停止登记')


def listing(workspace):
    from app.runtime_health import status
    return {**RULES, 'registered':store.get(RULES['version'], KIND, workspace)==receipt(workspace),
            'loaded':status(workspace)['ready']}
