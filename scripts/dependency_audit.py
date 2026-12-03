"""Known-vulnerability audit; never imports the app, loads .env or fixes packages.

Exit 0 = all requested scans passed, 1 = findings, 2 = incomplete/error.
Network/tool failures and unaudited Python distributions are never clean results.
"""
import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
TRIVY_IMAGE = 'ghcr.io/aquasecurity/trivy:0.76.2@sha256:8f6bb947dbc528902e11f2f5be52f7b519f6a39d5d148f41166f2040499768fb'
PIN = re.compile(r'([A-Za-z0-9][A-Za-z0-9_.-]*)==([A-Za-z0-9][A-Za-z0-9_.+!-]*)')


def canonical(name):
    return re.sub(r'[-_.]+', '-', name).lower()


def inventory(root):
    pins = {}
    for line in (root / 'requirements.lock').read_text().splitlines():
        line = line.strip()
        if not line or line.startswith('#'):
            continue
        match = PIN.fullmatch(line)
        if not match or canonical(match[1]) in pins:
            raise ValueError('Python lock must contain unique name==version entries only')
        pins[canonical(match[1])] = match[2]
    if not pins:
        raise ValueError('Python lock is empty')
    # Deliberately support the project's simple numeric ranges only. New URL,
    # marker or complex constraints require explicit review, not silent omission.
    def version(value):
        if not re.fullmatch(r'[0-9]+(?:\.[0-9]+)*',value):
            raise ValueError('Python direct version constraint needs manual review')
        return tuple(map(int,value.split('.')))
    for line in (root / 'requirements.txt').read_text().splitlines():
        line=line.strip()
        if not line or line.startswith('#'):continue
        match=re.fullmatch(r'([A-Za-z0-9][A-Za-z0-9_.-]*)(?:\[[A-Za-z0-9_,.-]+\])?(.+)',line)
        if not match or canonical(match[1]) not in pins:
            raise ValueError('Python direct dependency missing from lock or unsupported source')
        actual=version(pins[canonical(match[1])])
        for spec in match[2].split(','):
            constraint=re.fullmatch(r'(>=|<=|==|>|<)([0-9]+(?:\.[0-9]+)*)',spec.strip())
            if not constraint:raise ValueError('Unsupported Python constraint; review before audit')
            expected=version(constraint[2]);size=max(len(actual),len(expected))
            a=actual+(0,)*(size-len(actual));b=expected+(0,)*(size-len(expected))
            if not {'>=':a>=b,'<=':a<=b,'==':a==b,'>':a>b,'<':a<b}[constraint[1]]:
                raise ValueError('Python manifest and lock versions differ; regenerate and review lock')
    package = json.loads((root / 'frontend/package.json').read_text())
    lock = json.loads((root / 'frontend/package-lock.json').read_text())
    if lock.get('lockfileVersion', 0) < 2 or not isinstance(lock.get('packages'), dict):
        raise ValueError('A complete npm package lock v2+ is required')
    for key in ('dependencies', 'devDependencies', 'optionalDependencies'):
        if package.get(key, {}) != lock['packages'].get('', {}).get(key, {}):
            raise ValueError('npm manifest and lock root differ; regenerate and review lock')
    for row in lock['packages'].values():
        if row.get('link'):
            raise ValueError('Linked npm dependencies require separate audit support')
    return pins


def python_result(value, code, expected):
    rows = value.get('dependencies') if isinstance(value, dict) else value
    if not isinstance(rows, list) or not rows:
        raise ValueError('Python audit report is empty or malformed')
    observed, findings = {}, []
    for row in rows:
        if not isinstance(row, dict) or row.get('skip_reason') or not isinstance(row.get('vulns'), list):
            raise ValueError('A Python distribution was skipped or not audited')
        name, version = row.get('name'), row.get('version')
        if not isinstance(name, str) or not isinstance(version, str) or canonical(name) in observed:
            raise ValueError('Invalid Python audit inventory')
        observed[canonical(name)] = version
        for vuln in row['vulns']:
            if not isinstance(vuln, dict) or not isinstance(vuln.get('id'), str):
                raise ValueError('Invalid Python vulnerability record')
            findings.append({'package': canonical(name), 'version': version,
                             'id': vuln['id'], 'fix_versions': vuln.get('fix_versions', [])})
    if observed != expected or code not in (0, 1) or (code == 1 and not findings):
        raise ValueError('Python audit did not cover the exact lock inventory')
    return findings


def npm_result(value, code):
    if not isinstance(value, dict) or value.get('error') or value.get('auditReportVersion', 0) < 2:
        raise ValueError('npm audit failed or returned an unsupported report')
    rows = value.get('vulnerabilities')
    counts = value.get('metadata', {}).get('vulnerabilities', {})
    if not isinstance(rows, dict) or type(counts.get('total')) is not int:
        raise ValueError('npm report is incomplete')
    findings = []
    for name, row in rows.items():
        if not isinstance(row, dict) or row.get('severity') not in ('info', 'low', 'moderate', 'high', 'critical'):
            raise ValueError('Invalid npm vulnerability record')
        findings.append({'package': name, 'severity': row['severity'],
                         'range': row.get('range'), 'fix_available': row.get('fixAvailable'),
                         'via': row.get('via', [])})
    if code not in (0, 1) or counts['total'] != len(findings) or (code == 1 and not findings):
        raise ValueError('npm scan did not finish consistently')
    return findings


def image_result(value, code):
    if not isinstance(value, dict) or value.get('SchemaVersion') != 2 or value.get('ArtifactType') != 'container_image':
        raise ValueError('Image audit is not a complete container report')
    results = value.get('Results')
    if not isinstance(results, list) or not results:
        raise ValueError('Image scanner did not identify any package targets')
    findings = []
    for result in results:
        if not isinstance(result, dict):
            raise ValueError('Invalid image target')
        for vuln in result.get('Vulnerabilities') or []:
            if not isinstance(vuln, dict) or not vuln.get('VulnerabilityID'):
                raise ValueError('Invalid image vulnerability record')
            if vuln.get('Severity') in ('HIGH', 'CRITICAL'):
                findings.append({'package': vuln.get('PkgName'), 'version': vuln.get('InstalledVersion'),
                                 'id': vuln['VulnerabilityID'], 'severity': vuln['Severity'],
                                 'fix_version': vuln.get('FixedVersion')})
    if code not in (0, 1) or (code == 1 and not findings):
        raise ValueError('Image scan failed without a valid findings report')
    return findings


def scanner_env(temp):
    # No APP_TOKEN, platform tokens, model keys or GitHub credentials inherited.
    allowed = ('PATH', 'HOME', 'SYSTEMROOT', 'TMPDIR', 'LANG', 'LC_ALL',
               'DOCKER_HOST', 'DOCKER_CONTEXT', 'DOCKER_CONFIG', 'DOCKER_CERT_PATH', 'DOCKER_TLS_VERIFY')
    env = {k: os.environ[k] for k in allowed if k in os.environ}
    for name in ('user.npmrc', 'global.npmrc'):
        (temp / name).write_text('')
    env.update(PIP_CONFIG_FILE=os.devnull, PYTHONNOUSERSITE='1',
               NPM_CONFIG_USERCONFIG=str(temp / 'user.npmrc'),
               NPM_CONFIG_GLOBALCONFIG=str(temp / 'global.npmrc'),
               NPM_CONFIG_CACHE=str(temp / 'npm-cache'), NPM_CONFIG_IGNORE_SCRIPTS='true')
    return env


def command(args, env, *, cwd=ROOT, timeout=600):
    return subprocess.run(args, cwd=cwd, env=env, capture_output=True, timeout=timeout, check=False)


def audit(targets, output, root=ROOT, run=command):
    output.mkdir(parents=True, exist_ok=True)
    report = {'schema_version': 1, 'created_at': datetime.now(timezone.utc).isoformat(),
              'policy': {'python': 'any known vulnerability', 'npm': 'any known vulnerability including dev dependencies',
                         'image': 'HIGH or CRITICAL, including unfixed'}, 'targets': {}}
    files = (('requirements.txt', 'requirements.lock') if 'python' in targets else ()) + \
            (('frontend/package.json', 'frontend/package-lock.json') if 'npm' in targets else ()) + \
            (('sandbox/Dockerfile', 'sandbox/worker.py') if 'image' in targets else ())
    report['input_sha256'] = {}
    try:
        report['input_sha256'] = {p: hashlib.sha256((root / p).read_bytes()).hexdigest() for p in files}
        pins = {} if set(targets)=={'image'} else inventory(root)
    except (ValueError, KeyError, TypeError, OSError) as exc:
        report['inventory'] = {'status': 'error', 'reason': str(exc)}
        (output / 'summary.json').write_text(json.dumps(report, indent=2)+'\n')
        return report, 2
    report['inventory'] = {'status': 'not_applicable' if set(targets)=={'image'} else 'passed', 'python_packages': len(pins)}
    with tempfile.TemporaryDirectory(prefix='shop-audit-') as folder:
        temp = Path(folder)
        env = scanner_env(temp)
        for target in targets:
            scanner_container = None
            raw_path = output / (target + '.json')
            # A previous successful report must never survive as today's result.
            raw_path.unlink(missing_ok=True)
            try:
                if target == 'python':
                    args = [sys.executable, '-m', 'pip_audit', '-r', str(root / 'requirements.lock'),
                            '--no-deps', '--disable-pip', '--strict', '--vulnerability-service', 'pypi',
                            '--format', 'json', '--progress-spinner', 'off', '--timeout', '10']
                elif target == 'npm':
                    args = ['npm', 'audit', '--package-lock-only', '--include=dev', '--ignore-scripts',
                            '--json', '--registry=https://registry.npmjs.org', '--fetch-retries=0', '--fetch-timeout=15000']
                else:
                    context = temp / 'context'; context.mkdir()
                    for name in ('Dockerfile', 'worker.py'):
                        shutil.copyfile(root / 'sandbox' / name, context / name)
                    built = run(['docker', 'build', '--pull', '--quiet', str(context)], env, cwd=root)
                    image = built.stdout.decode().strip().splitlines()[-1] if built.stdout else ''
                    if built.returncode or not re.fullmatch(r'sha256:[0-9a-f]{64}', image):
                        raise ValueError('Sandbox image build failed; image scan did not run')
                    archive = temp / 'image.tar'
                    saved = run(['docker', 'save', '--output', str(archive), image], env, cwd=root)
                    if saved.returncode or not archive.is_file():
                        raise ValueError('Cannot export the exact built image')
                    archive.chmod(0o644)
                    report['image_id'] = image; report['scanner_image'] = TRIVY_IMAGE
                    scanner_container = 'shop-audit-scanner-'+uuid4().hex
                    args = ['docker', 'run', '--name', scanner_container, '--read-only', '--user', '65532:65532',
                            '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges', '--pids-limit', '64',
                            '--memory', '3g', '--memory-swap', '3g', '--cpus', '2', '--tmpfs', '/tmp:rw,nosuid,nodev,size=2147483648,mode=1777',
                            '--mount', 'type=bind,source='+str(archive)+',target=/scan/image.tar,readonly',
                            TRIVY_IMAGE, 'image', '--input', '/scan/image.tar', '--cache-dir', '/tmp/trivy',
                            '--scanners', 'vuln', '--format', 'json', '--severity', 'HIGH,CRITICAL',
                            '--exit-code', '1', '--timeout', '5m']
                proc = run(args, env, cwd=root / 'frontend' if target == 'npm' else root)
                value = json.loads(proc.stdout)
                findings = (python_result(value, proc.returncode, pins) if target == 'python' else
                            npm_result(value, proc.returncode) if target == 'npm' else image_result(value, proc.returncode))
                raw_path.write_text(json.dumps(value, ensure_ascii=False, indent=2)+'\n')
                report['targets'][target] = {'status': 'vulnerable' if findings else 'passed',
                                             'finding_count': len(findings), 'findings': findings}
            except FileNotFoundError:
                report['targets'][target] = {'status': 'error', 'reason': 'Required scanner or Docker is not installed'}
            except subprocess.TimeoutExpired:
                report['targets'][target] = {'status': 'error', 'reason': 'Audit timed out; not a clean scan'}
            except (ValueError, TypeError, KeyError, OSError):
                report['targets'][target] = {'status': 'error', 'reason': 'Scanner failed, network unavailable, or incomplete report'}
            finally:
                if scanner_container:
                    try:
                        cleaned = run(['docker', 'rm', '--force', scanner_container], env, cwd=root, timeout=30)
                        if cleaned.returncode:raise ValueError('cleanup unconfirmed')
                    except (OSError, ValueError, subprocess.TimeoutExpired):
                        report['targets'][target] = {'status': 'error', 'reason': 'Audit scanner cleanup unconfirmed'}
            (output / 'summary.json').write_text(json.dumps(report, ensure_ascii=False, indent=2)+'\n')
    try:
        changed = any(hashlib.sha256((root / p).read_bytes()).hexdigest()!=checksum for p,checksum in report['input_sha256'].items())
    except OSError:
        changed = True
    if changed:
        report['inventory']={'status':'error','reason':'Inputs changed during audit; rerun against a stable checkout'}
        (output / 'summary.json').write_text(json.dumps(report, ensure_ascii=False, indent=2)+'\n')
        return report,2
    states = [r['status'] for r in report['targets'].values()]
    code = 2 if 'error' in states else 1 if 'vulnerable' in states else 0
    return report, code


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--targets', default='python,npm,image')
    parser.add_argument('--output', type=Path, default=ROOT / 'audit-reports')
    parser.add_argument('--check-locks', action='store_true', help='Offline inventory check only; does NOT scan vulnerabilities')
    args = parser.parse_args()
    targets = args.targets.split(',')
    if not targets or len(set(targets)) != len(targets) or set(targets)-{'python','npm','image'}:
        parser.error('targets must be a unique subset of python,npm,image')
    if args.check_locks:
        try:
            pins = inventory(ROOT)
            print(json.dumps({'inventory': 'passed', 'python_packages': len(pins), 'vulnerability_scan': 'not_run'}))
            return 0
        except (ValueError, OSError, KeyError, TypeError):
            print('Dependency inventory invalid; no vulnerability scan performed')
            return 2
    report, code = audit(targets, args.output.resolve())
    print(json.dumps({'inventory':report['inventory'], 'targets':{
        k:{'status':v['status'],'finding_count':v.get('finding_count')} for k,v in report['targets'].items()}},ensure_ascii=False))
    print('Report: '+str(args.output.resolve() / 'summary.json'))
    return code


if __name__ == '__main__':
    raise SystemExit(main())
