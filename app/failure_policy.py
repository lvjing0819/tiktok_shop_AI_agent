"""Deterministic failure categories; only reviewed read requests may retry.

Platform codes are mapped explicitly, never inferred from error prose. This
module grants neither permissions nor authority to repeat an external write.
"""
import math
import random
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

import httpx

MAX_RETRIES = 2
TRANSIENT = {'NETWORK_TIMEOUT', 'NETWORK_UNAVAILABLE', 'RATE_LIMITED', 'UPSTREAM_UNAVAILABLE'}
LOGIC = {'JOB_FAILED', 'SCRIPT_FAILED', 'INVALID_OUTPUT', 'INPUT_LIMIT', 'OUTPUT_LIMIT',
         'INVALID_ARGUMENTS', 'UPSTREAM_SCHEMA', 'GATEWAY_RESPONSE_LIMIT'}
AUTH = {'AUTH_EXPIRED', 'AUTH_REQUIRED', 'PERMISSION_DENIED', 'GATEWAY_AUTH'}
RESOURCE = {'MEMORY_LIMIT', 'DISK_LIMIT', 'PROCESS_LIMIT', 'CAPACITY_LIMIT', 'RESOURCE_POLICY'}
ENVIRONMENT = {'DATABASE_BUSY','DATABASE_ERROR','DATABASE_READ_ONLY','DATABASE_FULL','DATABASE_CORRUPT','DATABASE_CONSTRAINT','RUNTIME_UNAVAILABLE', 'IMAGE_UNAVAILABLE', 'CREATE_FAILED',
               'TOOL_UNAVAILABLE', 'UPSTREAM_NOT_FOUND', 'FILE_KEY_UNAVAILABLE', 'FILE_STORAGE_FAILED'}
SECURITY = {'AUDIT_INTEGRITY', 'CLEANUP_UNCONFIRMED', 'POLICY_MISMATCH', 'STATE_UNKNOWN',
            'STALE_ATTEMPT', 'CANCELLED', 'TASK_SANDBOX_SCOPE', 'TASK_SANDBOX_CLOSED',
            'TASK_SANDBOX_BUSY', 'TASK_SANDBOX_IDLE', 'RESIDUAL_PROCESSES',
            'RESOURCE_MONITOR_UNAVAILABLE', 'CHECKPOINT_UNAVAILABLE', 'COMMAND_DENIED',
            'GATEWAY_DENIED', 'GATEWAY_EXPIRED', 'GATEWAY_ACCOUNT', 'GATEWAY_DATES',
            'GATEWAY_SECRET_OUTPUT', 'GATEWAY_BUDGET', 'EGRESS_DENIED', 'GATEWAY_SCOPE', 'GATEWAY_SCHEMA'}
SHOP_CODES = {105001: 'AUTH_REQUIRED', 105002: 'AUTH_EXPIRED',
              105005: 'PERMISSION_DENIED', 106001: 'PERMISSION_DENIED'}


def retry_after(value):
    """Seconds or HTTP-date. Invalid values never become an unbounded sleep."""
    if not isinstance(value, str) or len(value) > 128:
        return None
    try:
        delay = float(value)
    except ValueError:
        try:
            date = parsedate_to_datetime(value)
            if date.tzinfo is None:
                date = date.replace(tzinfo=timezone.utc)
            delay = (date - datetime.now(timezone.utc)).total_seconds()
        except (ValueError, TypeError, OverflowError):
            return None
    return max(0., delay) if math.isfinite(delay) else None


def http_code(status):
    if status in (401, 403):
        return 'AUTH_REQUIRED' if status == 401 else 'PERMISSION_DENIED'
    if status == 429:
        return 'RATE_LIMITED'
    if status in (408, 502, 503, 504):
        return 'NETWORK_TIMEOUT' if status == 408 else 'UPSTREAM_UNAVAILABLE'
    if status in (400, 422):
        return 'INVALID_ARGUMENTS'
    if status in (404, 410):
        return 'UPSTREAM_NOT_FOUND'
    return 'UPSTREAM_UNKNOWN'


def attach(exc, code, *, status=None, delay=None):
    # Only adapters and the execution layer set these trusted metadata fields.
    exc.failure_code = code
    exc.http_status = status
    exc.retry_after_seconds = delay
    return exc


def exception_data(exc):
    """No URLs, response bodies, headers, tokens or raw transport exception text."""
    if isinstance(exc, BaseExceptionGroup):
        pending=[exc];leaves=[]
        while pending and len(leaves)<16:
            node=pending.pop()
            if isinstance(node,BaseExceptionGroup):pending.extend(node.exceptions)
            else:leaves.append(node)
            if len(pending)>32:break
        reports=[exception_data(node) for node in leaves] if not pending else []
        codes={report['code'] for report in reports}
        if len(codes)==1 and next(iter(codes)) in TRANSIENT | AUTH:
            result=dict(reports[0])
            delays=[r['retry_after_seconds'] for r in reports if 'retry_after_seconds' in r]
            if delays:result['retry_after_seconds']=max(delays)
            return result
        return {'code':'UPSTREAM_UNKNOWN','message':'业务接口执行失败',
                'stopped_confirmed':False,'external_effect':'unknown'}
    value = getattr(exc, 'observation', None)
    if isinstance(value, dict):
        return dict(value)
    from app.database_failures import describe
    database=describe(exc)
    if database:return {**database,'stopped_confirmed':False,'external_effect':'unknown'}
    code = getattr(exc, 'failure_code', None)
    status = getattr(exc, 'http_status', None)
    delay = getattr(exc, 'retry_after_seconds', None)
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        code = http_code(status)
        delay = retry_after(exc.response.headers.get('Retry-After'))
    elif isinstance(exc, (httpx.TimeoutException, TimeoutError)):
        code = 'NETWORK_TIMEOUT'
    elif isinstance(exc, (httpx.ConnectError, httpx.ReadError, httpx.WriteError,
                          httpx.RemoteProtocolError)):
        code = 'NETWORK_UNAVAILABLE'
    if not isinstance(code, str):
        code = SHOP_CODES.get(getattr(exc, 'code', None), 'UPSTREAM_UNKNOWN')
    result = {'code': code, 'message': '业务接口执行失败', 'stopped_confirmed': False,
              'external_effect': 'unknown'}
    if type(status) is int and 100 <= status <= 599:
        result['http_status'] = status
    if type(delay) in (int, float) and math.isfinite(delay) and delay >= 0:
        result['retry_after_seconds'] = delay
    business = getattr(exc, 'code', None)
    if type(business) is int:
        result['business_code'] = business
    return result


def classify(value, *, effect='unknown'):
    code = value.get('code')
    category = next((name for name, codes in (
        ('transient', TRANSIENT | {'TIMEOUT'}), ('input_logic', LOGIC), ('authorization', AUTH),
        ('resource', RESOURCE), ('environment', ENVIRONMENT), ('security_state', SECURITY)
    ) if code in codes), 'unknown')
    external = value.get('external_effect', 'unknown')
    if effect == 'external_write':
        state = 'write_outcome_unknown'
    elif external == 'none':
        state = 'no_external_change'
    elif external == 'read_only_requests_possible' and effect == 'read':
        state = 'read_only_requests_possible'
    else:
        state = 'unknown'
    action = {'transient': 'retry', 'input_logic': 'correct', 'authorization': 'authorize',
              'resource': 'reduce_work', 'environment': 'repair_environment',
              'security_state': 'stop', 'unknown': 'inspect'}.get(category)
    if code == 'CAPACITY_LIMIT':
        action = 'wait_capacity'
    if state in ('write_outcome_unknown', 'unknown') and action in ('retry', 'correct'):
        action = 'verify_outcome'
    return {'category': category, 'execution_state': state, 'recommended_action': action,
            'model_needed': category == 'input_logic' and state in ('no_external_change','read_only_requests_possible')
                            and value.get('stopped_confirmed') is True and effect != 'external_write'}


def upstream_observation(exc, *, effect='read'):
    """A completed adapter exception is not evidence that a write was rolled back."""
    value = exception_data(exc)
    value.update(type='sandbox_failure', stopped_confirmed=True,
                 external_effect='read_only_requests_possible' if effect == 'read' else 'unknown',
                 automatic_retries_used=min(MAX_RETRIES, max(0, getattr(exc, 'recovery_attempts', 0))))
    from app.shop_api import ShopError
    from app.mcp_connection import MCPError
    if isinstance(exc, (ShopError, MCPError)):
        from app.sandbox_failure import safe_text
        value['message'] = safe_text(str(exc),limit=500)
    return value


def automatic_retry(value, *, effect):
    # Only an adapter's explicitly read-only operation qualifies. HTTP POST
    # alone says nothing about semantics; sandbox TIMEOUT is not a network error.
    return effect == 'read' and value.get('code') in TRANSIENT


def backoff(index, value):
    delay = value.get('retry_after_seconds')
    return max(2 ** index + random.uniform(0, .25), delay or 0)


def reserve_retry(scope):
    """Shared by API retries and capacity waiting, never by model decisions.

    Task containers persist consumption across steps and short/long idle reuse.
    Legacy direct scopes without a task share their own bounded allowance.
    """
    from app.task_sandbox import active_task
    from app import store
    root = active_task.get()
    holder = root if root is not None else scope
    used = getattr(holder, 'recovery_retries_used', 0)
    if root is not None and root.created:
        with store.db(write=True) as conn:
            scope.ctx['assert_current'](conn)
            item = store.get(root.key, 'sandbox_run', scope.ctx['workspace'], conn)
            if not item:
                return False
            used = max(used, item.get('recovery_retries_used', 0))
            if used >= MAX_RETRIES:
                return False
            item['recovery_retries_used'] = used + 1
            store.put(conn, 'sandbox_run', item, scope.ctx['workspace'])
    elif used >= MAX_RETRIES:
        return False
    holder.recovery_retries_used = used + 1
    return True
