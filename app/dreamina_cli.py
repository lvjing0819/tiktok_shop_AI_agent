"""Narrow adapter from the content agent to the installed Dreamina Canvas CLI.

Only fixed, reviewed CLI commands are exposed. This is not an agent-controlled
shell: arguments are validated, passed as argv without a shell, and responses
are reduced to a small allowlisted receipt before being stored.
"""
import asyncio
import json
import os
import re
import subprocess
import time
from uuid import UUID, uuid5, NAMESPACE_URL

from app import agent_artifacts, store
from app.tool_registry import ExecutionError

DEFAULT_CLI = '/Users/mac/.local/bin/dreamina-canvas'
MAX_PROMPT = 8000
MAX_CEILING = 10000
MAX_TIMEOUT = 90


def _default_model(kind, account):
    vip = account.get('isVip') if isinstance(account, dict) else None
    if type(vip) is not bool:
        raise ExecutionError('即梦账号未返回会员状态，无法安全选择默认生成模型；请先检查账号信息')
    if kind == 'video':
        return 'seedance_2.5' if vip else 'seedance_1.0_fast'
    return 'seedream_5.5' if vip else 'seedream_5.0_lite'


def config():
    binary = os.getenv('DREAMINA_CANVAS_CLI', DEFAULT_CLI)
    profile = os.getenv('DREAMINA_CANVAS_PROFILE', 'default')
    region = os.getenv('DREAMINA_CANVAS_REGION', 'cn')
    if not os.path.isabs(binary) or not os.path.isfile(binary):
        raise ExecutionError('即梦 CLI 未安装或路径无效；请配置 DREAMINA_CANVAS_CLI')
    if not re.fullmatch(r'[A-Za-z0-9._-]{1,64}', profile) or region != 'cn':
        raise ExecutionError('即梦 CLI profile 或 region 配置无效')
    return binary, profile, region


def run(argv, timeout=30):
    binary, profile, region = config()
    env = {k: v for k, v in os.environ.items()
           if k in ('HOME', 'PATH', 'TMPDIR', 'LANG', 'LC_ALL', 'SSL_CERT_FILE', 'SSL_CERT_DIR')}
    command = [binary, '--format', 'json', '--non-interactive', '--profile', profile,
               '--region', region, *argv]
    try:
        completed = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, timeout=min(timeout, MAX_TIMEOUT),
                                   check=False, shell=False, env=env, text=True,
                                   encoding='utf-8', errors='replace')
    except subprocess.TimeoutExpired:
        raise ExecutionError('即梦 CLI 调用超时；生成可能已提交，请用原提交编号查询状态，不要重提') from None
    except OSError:
        raise ExecutionError('无法启动即梦 CLI；请检查安装目录与后端运行用户') from None
    try:
        body = json.loads(completed.stdout)
    except (ValueError, TypeError):
        # Do not expose CLI stderr/stdout: diagnostics can contain private paths.
        raise ExecutionError('即梦 CLI 未返回可识别的 JSON；请确认 CLI 与授权状态') from None
    return completed.returncode, body


def _error(body):
    error = body.get('error') if isinstance(body, dict) else None
    code = error.get('code') if isinstance(error, dict) else None
    reason = error.get('reason') if isinstance(error, dict) else None
    if reason == 'credential_store_permission_denied':
        return '即梦凭据存储不可访问；请用运行后端的同一 macOS 用户在终端完成 dreamina-canvas auth login，再重启后端'
    return '即梦 CLI 操作失败' + (f'（错误码 {code}）' if code is not None else '')


def require_success(command, timeout=30):
    rc, body = run(command, timeout)
    if rc == 0 and isinstance(body, dict) and body.get('ok') is True:
        return body.get('data') or {}
    raise ExecutionError(_error(body))


def _uuid(value, label):
    try:
        return str(UUID(value))
    except (ValueError, TypeError, AttributeError):
        raise ExecutionError(f'{label} 必须是 UUID') from None


def _project():
    data = require_success(['canvas', 'current'])
    if 'currentCanvas' not in data:
        raise ExecutionError('即梦未返回当前画布字段；为避免写入未知画布，已停止操作')
    current = data.get('currentCanvas')
    if isinstance(current, dict):
        canvas = current.get('canvas') if isinstance(current.get('canvas'), dict) else {}
        project = canvas.get('projectId')
        if isinstance(project, str):
            return _uuid(project, '当前画布 projectId'), canvas.get('webUrl')
    if current is not None:
        raise ExecutionError('即梦返回的当前画布信息格式不完整；请先在即梦 CLI 中选择画布')
    name = 'TikTok Shop 内容素材 ' + time.strftime('%Y%m%d-%H%M')
    data = require_success(['canvas', 'create', name, '--use'])
    project_data = data.get('project') or {}
    project = project_data.get('projectId')
    if not isinstance(project, str):
        raise ExecutionError('即梦未返回新画布编号，未提交生成')
    return _uuid(project, 'projectId'), project_data.get('webUrl')


def _prompt(draft, kind, asset_index):
    if kind == 'video':
        value = draft.get('video_script', '')
    else:
        briefs = draft.get('image_briefs', [])
        if not isinstance(briefs, list) or not briefs or asset_index >= len(briefs):
            raise ExecutionError('图片素材序号超出草稿中已有的图片需求')
        value = briefs[asset_index]
    if not isinstance(value, str) or not value.strip():
        raise ExecutionError('内容草稿缺少对应的视频脚本或图片需求')
    value = value.strip()
    if len(value) > MAX_PROMPT:
        raise ExecutionError('生成提示词超过适配器限制，请先缩短内容草稿')
    return value


def _safe_resources(data):
    if not isinstance(data, dict):
        return []
    node_obj = data.get('node') if isinstance(data.get('node'), dict) else {}
    items = data.get('resources')
    if not isinstance(items, list):
        items = node_obj.get('resources')
    if not isinstance(items, list):
        items = data.get('items')
    if not isinstance(items, list):
        items = []
    result = []
    for item in items[:10]:
        if not isinstance(item, dict):
            continue
        item_node = item.get('nodeId')
        resource = item.get('resource') if isinstance(item.get('resource'), dict) else item
        resource_id = resource.get('resourceId')
        generation_state = item.get('generationState') or item.get('state') or item.get('status')
        entry = {}
        if isinstance(item_node, str):
            entry['nodeId'] = item_node
        if isinstance(resource_id, str):
            entry['resourceId'] = resource_id
        if isinstance(generation_state, str):
            entry['generationState'] = generation_state
        if isinstance(resource.get('webUrl'), str):
            entry['webUrl'] = resource['webUrl']
        if entry:
            result.append(entry)
    node_id = node_obj.get('nodeId')
    if isinstance(node_id, str) and result:
        result[0]['nodeId'] = node_id
    return result


def _node_id(data):
    if not isinstance(data, dict):
        return None
    node = data.get('node')
    if isinstance(node, dict) and isinstance(node.get('nodeId'), str):
        return node['nodeId']
    items = data.get('items')
    if isinstance(items, list) and items and isinstance(items[0], dict):
        value = items[0].get('nodeId')
        if isinstance(value, str):
            return value
    return None


def _save(workspace, item):
    with store.db(write=True) as conn:
        store.put(conn, 'media_generation', item, workspace)
        draft_id = item.get('contentDraftId')
        if draft_id:
            draft = store.get(draft_id, 'content_draft', workspace, conn)
            if draft and draft.get('revision') == item.get('contentDraftRevision'):
                state = item.get('state')
                media_status = ('awaiting_credit_approval' if state == 'awaiting_credit_approval'
                                else 'generating' if state in ('started','accepted','processing','running')
                                else 'generated' if state in ('succeeded','completed')
                                else 'generation_failed' if state in ('failed','cancelled','rejected')
                                else 'unknown')
                draft['media_status'] = media_status
                store.put(conn, 'content_draft', draft, workspace)


def _generate_sync(workspace, ctx, args):
    ceiling = args.get('credit_ceiling')
    if type(ceiling) is not int or not 0 <= ceiling <= MAX_CEILING:
        raise ExecutionError('需要提供已確認的本次最高積分上限（0 至 10000）；不能由 Agent 自行猜測')
    kind = args.get('media_type')
    if kind not in ('image', 'video'):
        raise ExecutionError('media_type 只支持 image 或 video')
    # Verify that this service user can access the CLI credential store before
    # creating or changing any canvas state.
    account = require_success(['auth', 'account'])
    model_id = _default_model(kind, account)
    resuming = bool(args.get('resume_node_id'))
    project = args.get('project_id')
    web_url = None
    if resuming and not project:
        raise ExecutionError('继续待批准任务必须提供返回的原project_id')
    if project:
        project = _uuid(project, 'project_id')
    else:
        project, web_url = _project()

    if resuming:
        node = args['resume_node_id']
        if not re.fullmatch(r'node_[A-Za-z0-9_-]{4,100}', node):
            raise ExecutionError('resume_node_id 格式无效')
        submit = _uuid(args.get('submit_id'), 'submit_id')
        prior = store.get(submit, 'media_generation', workspace)
        if not prior or prior.get('state') not in ('awaiting_credit_approval','awaiting_confirmation') or prior.get('nodeId') != node or prior.get('projectId') != project:
            raise ExecutionError('找不到匹配的待批准生成记录；不能用新身份重提')
        model_id = prior.get('model') or model_id
        web_url = prior.get('projectUrl')
        # The CLI requires a short-lived confirmation token for node run; never
        # persist or return it. The user-approved ceiling is rechecked by the
        # CLI against the latest quote for this exact saved node.
        confirmation = require_success(['node','confirm','--project-id',project,
                                        '--node-id',node,'--credit-ceiling',str(ceiling)])
        token = confirmation.get('creditConfirmationToken')
        if not isinstance(token,str) or not token:
            raise ExecutionError('即梦没有返回积分确认凭证；未运行生成任务')
        command = ['node', 'run', '--project-id', project, '--node-id', node,
                   '--submit-id', submit, '--credit-token', token]
        draft_id = prior.get('contentDraftId')
        draft_revision = prior.get('contentDraftRevision')
    else:
        draft_id = args.get('content_draft_id')
        draft_revision = args.get('content_draft_revision')
        with store.db() as conn:
            draft = agent_artifacts.get_draft(draft_id, 'content_draft', workspace, conn)
        if not draft or draft.get('retired') or draft.get('revision') != draft_revision:
            raise ExecutionError('内容草稿不存在、已归档或版本不匹配')
        asset_index = args.get('asset_index', 0)
        prompt = _prompt(draft, kind, asset_index)
        if not isinstance(project, str):
            raise ExecutionError('缺少目标画布')
        submit = _uuid(args.get('submit_id') or str(uuid5(NAMESPACE_URL, 'dreamina:' + ctx['operation_id'])), 'submit_id')
        prior = store.get(submit, 'media_generation', workspace)
        if prior:
            raise ExecutionError('该 submitId 已有生成记录；请使用 media.status 查询，禁止重复创建')
        title = str(draft.get('title') or 'TikTok Shop 素材').strip()[:100]
        command = ['node', 'create', kind, '--project-id', project,
                   '--mode', 't2i' if kind == 'image' else 't2v', '--model', model_id, '--prompt', prompt,
                   '--title', title, '--count', '1', '--submit-id', submit,
                   '--credit-ceiling', str(ceiling), '--run']
        if kind == 'image':
            command += ['--ratio', '1:1', '--resolution', '2K']
        else:
            command += ['--ratio', '9:16', '--resolution', '720P', '--duration', '5']
        prior = {'id': submit, 'submitId': submit, 'projectId': project, 'projectUrl': web_url,
                 'state': 'started', 'mediaType': kind, 'model': model_id, 'contentDraftId': draft_id,
                 'contentDraftRevision': draft_revision, 'assetIndex': asset_index,
                 'createdAt': time.time(), 'runId': ctx.get('run_id')}
        _save(workspace, prior)

    try:
        rc, body = run(command, timeout=MAX_TIMEOUT)
    except ExecutionError:
        # A timeout/transport failure may happen after submission. Persist an
        # ambiguous state so a follow-up cannot repeat the write blindly.
        prior.update(state='unknown', updatedAt=time.time())
        _save(workspace, prior)
        raise
    error = body.get('error') if isinstance(body, dict) else None
    code = error.get('code') if isinstance(error, dict) else None
    credit = body.get('creditConfirmation') if isinstance(body, dict) else None
    partial = body.get('partialData') if isinstance(body, dict) else None
    if code == 40018 and isinstance(credit, dict):
        items = partial.get('items', []) if isinstance(partial, dict) else []
        entry = items[0] if items and isinstance(items[0], dict) else {}
        if not entry and isinstance(partial, dict) and isinstance(partial.get('node'), dict):
            entry = partial['node']
        data = {'state': 'awaiting_credit_approval', 'projectId': project,
                'projectUrl': web_url, 'nodeId': entry.get('nodeId') or _node_id(partial),
                'submitId': entry.get('submitId', submit),
                'model': model_id,
                'minimumCreditCeiling': credit.get('minimumCreditCeiling'),
                'generationStarted': False, 'resources': []}
        prior.update(data)
        _save(workspace, prior)
        return {'status': 'completed', 'data': data,
                'summary': '即梦已报价但尚未开始生成。请向用户展示建议积分上限，获得批准后使用原画布、节点与 submitId 继续。',
                'data_verified': False, 'evidence': []}
    if rc != 0 or not isinstance(body, dict) or body.get('ok') is not True:
        prior.update(state='unknown', errorCode=code, updatedAt=time.time())
        _save(workspace, prior)
        raise ExecutionError('即梦提交结果尚未确认；已保留原身份，请先用 media.status 查询，禁止自动重提'
                             + (f'（错误码 {code}）' if code is not None else ''))

    data = body.get('data') or {}
    resources = _safe_resources(data)
    node_id = _node_id(data) or next((item.get('nodeId') for item in resources if item.get('nodeId')), None)
    state = 'accepted'
    returned_url = data.get('projectUrl')
    if not isinstance(returned_url, str):
        returned_url = None
    result = {'state': state, 'projectId': project, 'projectUrl': web_url or returned_url,
              'nodeId': node_id, 'submitId': submit, 'model': model_id, 'generationStarted': True,
              'resources': resources}
    prior.update(result)
    prior.update(updatedAt=time.time())
    _save(workspace, prior)
    return {'status': 'completed', 'data': result,
            'summary': '即梦已受理生成请求，素材仍在生成中。可通过 media.status 查询原任务；已受理请求不会自动重提。',
            'data_verified': False, 'evidence': []}


def _status_sync(workspace, args):
    submit = _uuid(args.get('submit_id'), 'submit_id')
    record = store.get(submit, 'media_generation', workspace)
    project = _uuid(args.get('project_id') or (record or {}).get('projectId'), 'project_id')
    data = require_success(['operation', 'status', submit, '--project-id', project])
    resources = _safe_resources(data)
    current = data.get('state') if isinstance(data, dict) else None
    result = {'state': current if isinstance(current, str) else 'unknown', 'projectId': project,
              'projectUrl': (record or {}).get('projectUrl'), 'nodeId': (record or {}).get('nodeId'),
              'submitId': submit, 'model': (record or {}).get('model'),
              'generationStarted': True, 'resources': resources}
    if record:
        record.update(result)
        record['updatedAt'] = time.time()
        _save(workspace, record)
    return {'status': 'completed', 'data': result,
            'summary': '已查询即梦原提交状态；这是只读查询，不会重新生成。',
            'data_verified': False, 'evidence': []}


async def generate(ctx, args):
    return await asyncio.to_thread(_generate_sync, ctx['workspace'], ctx, args)


def _preflight_sync():
    # Verify credentials from the actual API/worker process without mutating a
    # canvas, creating a node, submitting generation, or spending credits.
    account = require_success(['auth', 'account'])
    is_vip = account.get('isVip') if type(account.get('isVip')) is bool else None
    image_model = ('seedream_5.5' if is_vip else 'seedream_5.0_lite') if is_vip is not None else None
    video_model = ('seedance_2.5' if is_vip else 'seedance_1.0_fast') if is_vip is not None else None
    data = {
        'connection': 'connected',
        'profile': os.getenv('DREAMINA_CANVAS_PROFILE', 'default'),
        'region': os.getenv('DREAMINA_CANVAS_REGION', 'cn'),
        'isVip': is_vip,
        'modelSelectionReady': is_vip is not None,
        'imageModel': image_model,
        'videoModel': video_model,
        'generationStarted': False,
        'creditsSpent': False,
    }
    summary = ('Agent后端已读取即梦账号；未创建画布或生成节点，也未消耗积分。'
               if is_vip is not None else
               'Agent后端已读取即梦账号，但未返回会员状态；模型选择未就绪，未创建画布或消耗积分。')
    return {'status': 'completed', 'data': data, 'summary': summary,
            'data_verified': True, 'evidence': []}


async def preflight(ctx, args):
    return await asyncio.to_thread(_preflight_sync)


async def status(ctx, args):
    return await asyncio.to_thread(_status_sync, ctx['workspace'], args)
