"""Recoverable verification only; never replays API requests or business writes."""
import json
from sqlalchemy import select
from app import store


def tick(workspace_filter=None):
    from app.database_resolution import verify,archive_state
    with store.db() as conn:
        pending=[(workspace,json.loads(payload)) for workspace,payload in conn.execute(
            select(store.records.c.shop,store.records.c.payload).where(store.records.c.kind=='database_resolution'))]
    for workspace,state in pending:
        if workspace_filter is not None and workspace!=workspace_filter:continue
        if state.get('verified') and not state.get('archive_written'):
            try:archive_state(workspace,state)
            except Exception:
                import logging
                logging.getLogger(__name__).warning('notification_archive_pending')
        if state.get('writes_committed') and not state.get('verified') and not state.get('verification_blocked') and state.get('status') in ('verifying','partial'):
            try:verify(workspace,state['id'])
            except Exception:
                import logging
                logging.getLogger(__name__).warning('notification_verification_pending')
