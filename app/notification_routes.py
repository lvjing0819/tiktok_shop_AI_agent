"""Workspace-scoped completion alerts. Reading does not resolve a failed task."""
import time
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict
from app import store


class Read(BaseModel):
    model_config = ConfigDict(extra='forbid')
    read: bool = True


def router(scope):
    routes = APIRouter(tags=['Agent review notifications'])

    @routes.get('/api/agent-notifications')
    def notifications(workspace=Depends(scope)):
        rows = sorted(store.list_records('agent_notification', workspace), key=lambda n: n['created_at'], reverse=True)
        return {'items': rows[:200], 'unread_count': sum(n.get('read_at') is None for n in rows)}

    @routes.post('/api/agent-notifications/{key}/read')
    def mark_read(key: str, body: Read, workspace=Depends(scope)):
        with store.db(write=True) as conn:
            item = store.get(key, 'agent_notification', workspace, conn)
            if not item:
                raise HTTPException(404, '通知不存在')
            item['read_at'] = time.time() if body.read else None
            return store.put(conn, 'agent_notification', item, workspace)

    @routes.get('/api/completion-reviews/{key}')
    def review(key: str, workspace=Depends(scope)):
        item = store.get(key, 'completion_review', workspace)
        if not item:
            raise HTTPException(404, '审核记录不存在')
        return item

    return routes
