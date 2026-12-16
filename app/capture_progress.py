"""Safe, workspace-scoped sync progress and durable manual-retry receipts."""
import time
from collections import Counter
from app import store

PROTOCOL = 'retry-progress-v1'
PENDING = ('queued', 'running')


def service_running(now, kind=None):
    from app.capture_scheduler import SYSTEM
    return any(s.get('enabled') and (kind is None or kind in s.get('capture_kinds',('orders','finance'))) and 0 <= now-s.get('heartbeat_at', 0) < 60
               for s in store.list_records('capture_service', SYSTEM))


def retry_supported(now, kind=None):
    from app.capture_scheduler import SYSTEM
    services = [s for s in store.list_records('capture_service', SYSTEM)
                if s.get('enabled') and (kind is None or kind in s.get('capture_kinds',('orders','finance'))) and 0 <= now-s.get('heartbeat_at', 0) < 60]
    return bool(services) and all(s.get('progress_protocol') == PROTOCOL for s in services)


def progress(workspace, cfg, capture):
    if cfg.get('kind') == 'orders':
        return {'phase': 'orders', 'label': '读取订单及商品明细',
                'completed': capture.get('orders_seen', 0), 'total': None, 'unit': '单',
                'cursor': capture.get('cursor'), 'from_time': capture.get('from_time'),
                'to_time': capture.get('to_time')}
    if cfg.get('kind') == 'affiliate':
        return {'phase':'affiliate','label':'读取联盟订单及佣金归因','completed':capture.get('inserted',0)+capture.get('unchanged',0),
            'total':None,'unit':'单','windows':capture.get('windows',0),'needs_review':capture.get('review_windows',0),
            'cursor':capture.get('cursor'),'from_time':capture.get('from_time'),'to_time':capture.get('to_time')}
    phase = capture.get('phase')
    labels = {'discover': '查找结算单', 'flows': '读取结算流水',
              'order_discovery': '查找关联订单', 'orders': '读取订单财务并生成 SKU 汇总', 'done': '读取结束'}
    result = {'phase': phase, 'label': labels.get(phase, '等待同步程序上报进度'),
              'statements_seen': capture.get('statements_seen'),
              'cursor': capture.get('cursor'), 'to_time': capture.get('to_time')}
    if phase in ('flows', 'orders', 'done') and capture.get('run_id'):
        kind = 'finance_statement_job' if phase == 'flows' else 'finance_order_job'
        # Read committed job checkpoints, not the CLI's in-memory counter.
        jobs = [j for j in store.list_records(kind, workspace)
                if j.get('run_id') == capture['run_id'] and j.get('shop_id') == cfg['shop_id']]
        counts = Counter(j.get('status') for j in jobs)
        result.update(completed=sum(counts[s] for s in ('completed', 'review', 'deferred')),
                      total=len(jobs), failed=counts['retry'], needs_review=counts['review'],
                      deferred=counts['deferred'], unit='份结算单' if phase == 'flows' else '单')
    return result


def failure(workspace, cfg, capture):
    from app.database_notifications import ERROR_LABELS
    info = capture.get('error_info') or {}
    if capture.get('status')=='conflict':info={'code':'ORDER_REVIEW_REQUIRED'}
    elif capture.get('error')=='OperationalError' and info.get('upstream_code')=='e3q8':
        # Known legacy SQLAlchemy metadata, not a TikTok response. The original
        # SQLite cause was not saved, so do not invent SQLITE_BUSY here.
        info={'code':'DATABASE_ERROR','error_origin':'local_database'}
    code = info.get('code')
    if not code and capture.get('run_id') and capture.get('status') == 'retry':
        # Finance failures can be on a child job while the root has no error_info.
        for kind in ('finance_order_job', 'finance_statement_job'):
            bad = next((j for j in store.list_records(kind, workspace)
                        if j.get('run_id') == capture['run_id'] and j.get('shop_id') == cfg['shop_id']
                        and j.get('status') == 'retry' and j.get('error_info')), None)
            if bad:
                info = bad['error_info']
                code = info.get('code')
                break
    code = code or (cfg.get('last_error') if cfg.get('last_error') != 'BUSY' else None)
    return {'code': code, 'message': ERROR_LABELS.get(code, '同步失败，未保存更具体的原因。') if code else None,
            **{k: v for k in ('http_status', 'upstream_code') if isinstance(v := info.get(k), (int, float)) or isinstance(v, str) and v.isalnum() and len(v) <= 80}}


def snapshot(workspace, cfg, now=None):
    from app.capture_scheduler import capture_state
    now = time.time() if now is None else now
    capture = capture_state(workspace, cfg['shop_id'], cfg['kind']) or {}
    live = service_running(now, cfg.get('kind'))
    status = cfg.get('status')
    syncing = status == 'running' and cfg.get('lease_until', 0) > now and live
    if not cfg.get('enabled'):
        state, label = 'disabled', '未在同步：定时同步已停用'
    elif status == 'running' and not syncing:
        state, label = 'unknown', '运行情况待确认：同步服务心跳或任务租约已过期'
    elif syncing:
        state, label = 'running', '正在同步'
    elif status == 'blocked':
        state, label = 'blocked', '未在同步：等待处理数据冲突'
    elif not live:
        state, label = 'offline', '未在同步：后台同步服务未运行（未收到近期心跳）'
    elif isinstance(cfg.get('next_at'), (int, float)) and cfg['next_at'] <= now:
        state, label = 'queued', '尚未开始：已排队，等待同步执行名额'
    elif status == 'failed':
        state, label = 'waiting', '未在同步：上次失败，等待下次定时同步'
    elif status == 'retry':
        state, label = 'waiting', '未在同步：等待自动重试'
    else:
        state, label = 'waiting', '未在同步：等待下次定时同步'
    error = failure(workspace, cfg, capture)
    reason = ('此任务未启用' if not cfg.get('enabled') else
              '先处理数据冲突，再恢复同步' if status == 'blocked' else
              '先确认已有同步进程是否仍在运行，不能重复启动' if state == 'unknown' else
              '同步服务未运行，无法执行重试' if not live else
              '需重新加载同步调度服务，才能跟踪本次重试的进度和结果' if not retry_supported(now, cfg.get('kind')) else
              '请先检查店铺授权或权限' if error['code'] in ('AUTH_REQUIRED', 'AUTH_EXPIRED', 'PERMISSION_DENIED') else None)
    request = store.get(cfg.get('retry_request_id', ''), 'capture_retry_request', workspace) if cfg.get('retry_request_id') else None
    # A stale heartbeat or lease cannot be shown as a still-running verified request.
    if request and request.get('status') in PENDING and request.get('status') == 'running' and not syncing:
        request = {**request, 'tracking_warning': '运行回执已过期，无法确认本次结果；请恢复同步服务后查看。'}
    return {'schedule_id': cfg['id'], 'shop_id': cfg['shop_id'], 'kind': cfg['kind'],
            'kind_label': {'orders':'订单及商品明细','finance':'财务原始记录及 SKU 汇总','affiliate':'联盟达人订单及佣金归因'}.get(cfg['kind'],cfg['kind']),
            'state': state, 'state_label': label, 'is_syncing': True if syncing else None if state == 'unknown' else False,
            'service_running': live, 'checked_at': now, 'timezone': 'Asia/Shanghai',
            'last_success_at': cfg.get('last_clean_at'), 'last_completed_at': cfg.get('last_completed_at'),
            'failure': error, 'next_at': cfg.get('next_at'), 'started_at': cfg.get('attempt_started_at'),
            'progress': progress(workspace, cfg, capture) if capture else None,
            'retry_available': reason is None and not syncing, 'retry_unavailable_reason': reason,
            'request': public_request(request)}


def public_request(record):
    if not record:
        return None
    return {k: record.get(k) for k in ('id', 'status', 'requested_at', 'started_at', 'finished_at',
                                      'message', 'progress', 'failure', 'tracking_warning')}


def started(conn, workspace, cfg, now):
    record = store.get(cfg.get('retry_request_id', ''), 'capture_retry_request', workspace, conn)
    if not record or record.get('status') not in PENDING or record.get('schedule_id') != cfg['id']:
        return
    record.update(status='running', started_at=now, attempt_started_at=cfg['attempt_started_at'], message='重试已开始，正在读取平台数据。')
    store.put(conn, 'capture_retry_request', record, workspace)


def finished(conn, workspace, cfg, current, capture, good, reason, now):
    record = store.get(cfg.get('retry_request_id', ''), 'capture_retry_request', workspace, conn)
    if not record or record.get('status') not in PENDING or record.get('schedule_id') != cfg['id']:
        return
    if record.get('attempt_started_at') != cfg['attempt_started_at']:
        return  # A late owner must never finish another attempt's receipt.
    if reason == 'BUSY':
        record.update(status='queued', message='等待现有同步进程释放执行名额。')
    else:
        status = 'succeeded' if good and current.get('status') == 'completed' else 'needs_decision' if current.get('status') in ('attention', 'blocked') else 'failed'
        message = {'succeeded': '本次重试同步成功，后台已确认本轮完整读取结束。',
                   'needs_decision': '本次读取遇到待确认事项，尚未全部同步成功；请处理相关通知。',
                   'failed': '本次重试失败，保留已提交的数据和断点。'}[status]
        record.update(status=status, finished_at=now, message=message,
                      progress=progress(workspace, cfg, capture or {}), failure=failure(workspace, current, capture or {}))
    store.put(conn, 'capture_retry_request', record, workspace)
