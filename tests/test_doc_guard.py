"""Exercise actual Git commits in disposable repositories, never the business DB."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


class DocumentGuard(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
        self.env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM='1')
        for src in ['AGENTS.md', 'scripts/doc_guard.py', 'scripts/install_doc_guard.sh',
                    '.githooks/pre-commit', 'docs/generated/rules.md', *[
                        str(p.relative_to(ROOT)) for d, ext in [('docs/guide', 'md'), ('app', 'json')]
                        for p in (ROOT / d).glob('*.' + ext)]]:
            target = self.dir / src
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(ROOT / src, target)
        self.call('git', 'init', '-q')
        self.call('git', 'config', 'user.email', 'test@example.invalid')
        self.call('git', 'config', 'user.name', 'Test')
        self.call('git', 'add', '.')
        self.call('git', 'commit', '-qm', 'base')

    def call(self, *args, ok=True):
        r = subprocess.run(args, cwd=self.dir, env=self.env, capture_output=True, text=True)
        self.assertEqual(r.returncode == 0, ok, r.stdout + r.stderr)
        return (r.stdout + r.stderr).strip()

    def guard(self, *args, **kwargs):
        return self.call(sys.executable, '-B', 'scripts/doc_guard.py', *args, **kwargs)

    def test_staged_only_and_ci(self):
        self.call('sh', 'scripts/install_doc_guard.sh')
        (self.dir / 'app/analytics.py').write_text('x = 1')
        self.call('git', 'add', 'app')
        self.guard('update', '--note', 'dashboard=验证看板按订单创建日期取数')
        self.assertIn('dashboard.md', self.call('git', 'commit', '-qm', 'fail', ok=False))
        self.call('git', 'add', 'docs')
        self.call('git', 'commit', '-qm', 'pass')
        self.guard('check', '--base', 'HEAD^')

    def test_rules_and_stale_index(self):
        p = self.dir / 'app/order_checks.json'
        obj = json.loads(p.read_text())
        obj['version'] += '-test'
        p.write_text(json.dumps(obj))
        result = self.guard('check', ok=False)
        for term in ['decisions.md', 'database.md', '索引已过期']:
            self.assertIn(term, result)
        self.guard('update', '--note', 'database=调整订单核验配置的版本标识')
        self.assertIn('decisions.md', self.guard('check', ok=False))
        self.guard('update', '--note', 'decisions=版本标识变更用于核验回归')
        self.guard('check')

    def test_baseline_and_archive(self):
        p = self.dir / 'docs/guide/finance.md'
        p.write_text(p.read_text() + '\n先前改动\n')
        base = Path(self.guard('begin'))
        self.addCleanup(base.unlink)
        (self.dir / 'app/finance_capture.py').write_text('x = 1')
        p.write_text(p.read_text() + '\n')
        self.assertIn('finance.md', self.guard('check', '--since', str(base), ok=False))
        notes = [arg for i in range(10) for arg in ('--note', f'finance=验证财务汇总单笔退款调整{i}')]
        self.guard('update', *notes, '--note', 'decisions=保留完整退款调整历史用于核验')
        self.guard('check', '--since', str(base))
        self.assertIn('调整0', (self.dir / 'docs/history/updates/finance.md').read_text())
        self.assertNotIn('调整0', p.read_text())
        self.assertIn('先前改动', p.read_text())
        p.write_text(p.read_text() + 'a' * 6144)
        self.assertIn('精简正文', self.guard('check', ok=False))
