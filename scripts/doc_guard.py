"""A-Brain documentation checks. No app imports, database access or network."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile

GUIDE = 'docs/guide/'
MODULES = ('architecture', 'database', 'finance', 'dashboard', 'review', 'agents', 'development', 'decisions')
SOURCES = ('app/order_checks.json', 'app/database_update_rules.json',
           'app/order_summary_fields.json', 'app/metric_definitions.json')
INDEX = 'docs/generated/rules.md'
NOTES = '\n## 近期变更\n'
LIMIT = 6144


def git(*args):
    return subprocess.check_output(['git', *args])


def module(path):
    if path.startswith(('tests/', 'frontend/tests/', '.github/', '.githooks/')) or path in ('scripts/doc_guard.py', 'scripts/install_doc_guard.sh'):
        return 'development'
    if not path.startswith(('app/', 'frontend/', 'scripts/', 'sandbox/')):
        return 'architecture' if path.endswith(('.command', '.sh', '.yaml', '.py', '.sql', '.txt', '.lock')) else None
    name = Path(path).stem.lower()
    if name in ('main', 'reload_agent_tools', 'start_abrain', 'runtime_health'):
        return 'architecture'
    if re.search('financial|finance|statement|sku_link|order_summary|zero_field|summary_service|summary_supervisor', name):
        return 'finance'
    if re.search('notification|conflict|review|database_(change|requests|resolution|notice|routes)|audittrail', name):
        return 'review'
    if re.search('analytics|dashboard|metric|business|chart|data_source_migration', name):
        return 'dashboard'
    if re.search('order|database|field_|capture|sync|store|migrate', name):
        return 'database'
    if path.startswith('sandbox/') or re.search('agent|affiliate|ads|tool|sandbox|task|workflow|conversation|operation|model|worker|authorization|video|leader|memory|prompt', name):
        return 'agents'
    return 'architecture'


def is_rule(path):
    return path in SOURCES or bool(re.search(
        r'^app/(?:.*(?:rules?|policy|evidence|reconciliation|schema).*|order_capture|finance_capture|'
        r'affiliate_orders|raw_financial_records|order_financial_summary|store)\.(?:py|json|sql)$', path))


def paths(raw):
    return {x.decode() for x in raw.split(b'\0') if x}


def digest(data):
    return hashlib.sha256(data).hexdigest()


def read(path, staged=False):
    if staged:
        return git('show', ':' + path)
    p = Path(path)
    if p.is_symlink():
        raise ValueError('请检查符号链接 ' + path)
    return p.read_bytes()


def fingerprint(path, data):
    if path.startswith(GUIDE):
        data = re.sub(rb'\s+', b'', data)
    return digest(data)


def snapshot():
    names = paths(git('ls-files', '-z', '--cached', '--others', '--exclude-standard'))
    return {p: fingerprint(p, read(p)) for p in names
            if (module(p) or p.startswith(GUIDE)) and Path(p).is_file()}


def rule_index(staged=False):
    rows = ['# 配置索引（自动生成，按需查阅）', '', '用 scripts/doc_guard.py update 刷新。字段内容以对应版本的配置为准。']
    for path in SOURCES:
        obj = json.loads(read(path, staged))
        canonical = json.dumps(obj, sort_keys=True, ensure_ascii=False).encode()
        rows.extend(['', f"## {path} · {obj['version']}", '', '配置摘要 ' + digest(canonical), ''])
        if path == SOURCES[0]:
            rows.extend(f"- {key} · {v['name']} · {v['evidence_description']} · "
                        + json.dumps(v.get('requires', v.get('fields', v.get('source'))), ensure_ascii=False, sort_keys=True) for key, v in obj['checks'].items())
            rows.extend(f"- {key} · {json.dumps(value, ensure_ascii=False, sort_keys=True)}" for key, value in obj['common'].items())
        elif path == SOURCES[1]:
            rows.extend(f"- {r['name']} · {r['field']} · {r['condition']}" for r in obj['items'])
        elif path == SOURCES[2]:
            rows.extend(f"- {r['name']} · {r['column']} ← {r['path']}" for r in obj['fields'])
        else:
            rows.extend(f"- {key} · {v['label']} · {v.get('formula', '')}" for key, v in obj['metrics'].items())
    return ('\n'.join(rows) + '\n').encode()


def write_if_changed(path, data):
    p = Path(path)
    if p.is_symlink():
        raise ValueError(path)
    if not p.exists() or p.read_bytes() != data:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        print('已更新', path)


def record(key, note):
    if key not in MODULES or len(note.strip()) < 8 or len(note) > 240 or '\n' in note:
        raise ValueError('请使用 模块=8 至 240 字的单行事实说明')
    path = GUIDE + key + '.md'
    body, _, history = read(path).decode().partition(NOTES)
    lines = history.strip().splitlines()
    item = '- ' + note.strip()
    if item in lines:
        return
    lines.append(item)
    def render():
        return (body.rstrip() + '\n' + NOTES + '\n' + '\n'.join(lines) + '\n').encode()
    removed = []
    while len(lines) > 8 or (len(lines) > 1 and len(render()) > LIMIT):
        removed.append(lines.pop(0))
    if len(render()) > LIMIT:
        raise ValueError('请先精简正文 ' + path)
    if removed:
        archive = 'docs/history/updates/' + key + '.md'
        previous = read(archive).decode() if Path(archive).exists() else '# ' + key + ' 历史变更\n'
        write_if_changed(archive, (previous.rstrip() + '\n' + '\n'.join(removed) + '\n').encode())
    write_if_changed(path, render())


def check(args):
    staged = args.staged
    if args.since:
        old = json.loads(Path(args.since).read_text())
        now = snapshot()
        changed = {p for p in old.keys() | now.keys() if old.get(p) != now.get(p)}
    else:
        flags = ['--cached'] if staged else []
        changed = paths(git('diff', '--no-renames', '--name-only', '-z', *flags, args.base, '--'))
        if not staged:
            changed |= paths(git('ls-files', '--others', '--exclude-standard', '-z'))
    required = {module(p) for p in changed if module(p)}
    if any(is_rule(p) for p in changed):
        required.add('decisions')
    errors = []
    for key in MODULES:
        path = GUIDE + key + '.md'
        data = read(path, staged)
        if len(data) > LIMIT or not data.startswith(b'# '):
            errors.append('检查标题或精简正文 ' + path)
        if key in required:
            updated = path in changed
            if updated and not args.since and git('ls-tree', '--name-only', args.base, '--', path):
                before = git('show', args.base + ':' + path)
                updated = fingerprint(path, before) != fingerprint(path, data)
            if not updated:
                errors.append('缺少对应说明 ' + path)
    if len(read('AGENTS.md', staged)) > 4096:
        errors.append('入口超过 4096 字节，请拆到模块页')
    if not args.since and staged and not git('ls-files', '--', INDEX):
        errors.append('请暂存配置索引 ' + INDEX)
    elif read(INDEX, staged) != rule_index(staged):
        errors.append('配置索引已过期，请执行 scripts/doc_guard.py update')
    print('需核对的模块', ', '.join(sorted(required)) or '无代码变更')
    if errors:
        raise ValueError('\n'.join(errors))
    print('文档检查通过（范围、长度、配置一致性）')


def main():
    parser = argparse.ArgumentParser()
    cmds = parser.add_subparsers(dest='command', required=True)
    cmds.add_parser('begin')
    update = cmds.add_parser('update')
    update.add_argument('--note', action='append', default=[])
    verify = cmds.add_parser('check')
    group = verify.add_mutually_exclusive_group()
    group.add_argument('--since')
    group.add_argument('--staged', action='store_true')
    group.add_argument('--base', default='HEAD')
    args = parser.parse_args()
    if git('rev-parse', '--show-prefix').strip():
        raise ValueError('请从项目根目录执行')
    if args.command == 'begin':
        with tempfile.NamedTemporaryFile('w', prefix='abrain-doc-', delete=False) as f:
            json.dump(snapshot(), f)
            print(f.name)
    elif args.command == 'update':
        data = rule_index()
        for spec in args.note:
            key, _, note = spec.partition('=')
            record(key, note)
        write_if_changed(INDEX, data)
    else:
        check(args)


if __name__ == '__main__':
    try:
        main()
    except (ValueError, KeyError, OSError, subprocess.CalledProcessError) as exc:
        sys.exit('文档检查未通过 ' + str(exc))
