"""Audit policy and failure handling, without installing or running dependencies."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from scripts import dependency_audit as audit


class AuditTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root/'frontend').mkdir(); (self.root/'sandbox').mkdir()
        (self.root/'requirements.lock').write_text('example==1.0\n')
        (self.root/'requirements.txt').write_text('example>=1,<2\n')
        (self.root/'frontend/package.json').write_text('{"dependencies":{"example":"^1.0"}}')
        (self.root/'frontend/package-lock.json').write_text(json.dumps({'lockfileVersion':3,'packages':{'':{'dependencies':{'example':'^1.0'}},'node_modules/example':{'version':'1.0','integrity':'sha512-test'}}}))
        (self.root/'sandbox/Dockerfile').write_text('FROM python:3.12-slim\nCOPY worker.py /worker.py\n')
        (self.root/'sandbox/worker.py').write_text('print("reviewed fixture")\n')
        self.output = self.root/'reports'

    def proc(self,value,code=0):
        return SimpleNamespace(stdout=json.dumps(value).encode(),stderr=b'',returncode=code)

    def python(self,vulns=None):
        return {'dependencies':[{'name':'example','version':'1.0','vulns':vulns or []}]}

    def npm(self,findings=None):
        rows=findings or {}
        return {'auditReportVersion':2,'vulnerabilities':rows,'metadata':{'vulnerabilities':{'total':len(rows)}}}

    def test_complete_scans_pass_and_do_not_install_or_load_secrets(self):
        seen=[]
        def run(args,env,**kwargs):
            seen.append(args)
            self.assertNotIn('APP_TOKEN',env)
            self.assertNotIn('DASHSCOPE_API_KEY',env)
            self.assertNotIn('NPM_TOKEN',env)
            self.assertNotIn('--fix',args)
            return self.proc(self.python() if 'pip_audit' in args else self.npm())
        with patch.dict(os.environ,{'APP_TOKEN':'private','DASHSCOPE_API_KEY':'private','NPM_TOKEN':'private'}):
            report,code=audit.audit(['python','npm'],self.output,self.root,run)
        self.assertEqual(code,0)
        self.assertEqual(report['targets']['python']['status'],'passed')
        self.assertIn('--disable-pip',seen[0]);self.assertIn('--no-deps',seen[0])
        self.assertIn('--package-lock-only',seen[1]);self.assertIn('--ignore-scripts',seen[1])

    def test_python_findings_fail_and_keep_fix_versions(self):
        result=self.python([{'id':'CVE-fixture','fix_versions':['1.1']}])
        report,code=audit.audit(['python'],self.output,self.root,lambda *a,**kw:self.proc(result,1))
        self.assertEqual(code,1)
        self.assertEqual(report['targets']['python']['findings'][0]['fix_versions'],['1.1'])

    def test_missing_skipped_or_wrong_python_package_never_passes(self):
        for rows in [[],[{'name':'example','version':'1.0','skip_reason':'not on index'}],
                     [{'name':'other','version':'1.0','vulns':[]}],
                     [{'name':'example','version':'2.0','vulns':[]}]]:
            with self.subTest(rows=rows),self.assertRaises(ValueError):
                audit.python_result({'dependencies':rows},0,{'example':'1.0'})

    def test_npm_error_or_unknown_format_is_not_zero_findings(self):
        for value in [{'error':{'code':'ENOTFOUND'}},{}, {'auditReportVersion':1,'advisories':{}},
                      {'auditReportVersion':2,'vulnerabilities':{},'metadata':{}}]:
            with self.subTest(value=value),self.assertRaises(ValueError):audit.npm_result(value,1)

    def test_npm_development_vulnerability_also_blocks(self):
        value=self.npm({'example':{'severity':'high','isDirect':False,'via':['transitive'], 'fixAvailable':True}})
        report,code=audit.audit(['npm'],self.output,self.root,lambda *a,**kw:self.proc(value,1))
        self.assertEqual(code,1);self.assertEqual(report['targets']['npm']['status'],'vulnerable')

    def test_tools_missing_timeout_and_network_failure_remain_incomplete(self):
        for problem in [FileNotFoundError(),subprocess.TimeoutExpired('scanner',10)]:
            def run(*a,**kw):raise problem
            report,code=audit.audit(['python'],self.output,self.root,run)
            self.assertEqual(code,2);self.assertEqual(report['targets']['python']['status'],'error')
        report,code=audit.audit(['npm'],self.output,self.root,lambda *a,**kw:self.proc({'error':{'code':'ENOTFOUND'}},1))
        self.assertEqual(code,2)

    def test_stale_success_file_is_removed_on_new_scan_failure(self):
        self.output.mkdir();(self.output/'npm.json').write_text(json.dumps(self.npm()))
        def missing(*a,**kw):raise FileNotFoundError()
        report,code=audit.audit(['npm'],self.output,self.root,missing)
        self.assertEqual(code,2);self.assertFalse((self.output/'npm.json').exists())

    def test_bad_lock_or_manifest_mismatch_blocks_without_scanner(self):
        for lock in ['example>=1\n','example==1.0\nExample==1.0\n','--index-url https://untrusted.invalid\n']:
            (self.root/'requirements.lock').write_text(lock)
            with self.subTest(lock=lock),self.assertRaises(ValueError):audit.inventory(self.root)
        (self.root/'requirements.lock').write_text('example==1.0\n')
        (self.root/'frontend/package.json').write_text('{"dependencies":{"example":"^2.0"}}')
        report,code=audit.audit(['npm'],self.output,self.root,lambda *a,**kw:self.fail('Scanner must not run'))
        self.assertEqual(code,2);self.assertEqual(report['inventory']['status'],'error')

    def test_changed_inputs_invalidate_clean_result(self):
        def run(*a,**kw):
            (self.root/'requirements.lock').write_text('example==2.0\n')
            return self.proc(self.python())
        report,code=audit.audit(['python'],self.output,self.root,run)
        self.assertEqual(code,2);self.assertEqual(report['inventory']['status'],'error')

    def test_new_python_dependency_and_stale_version_cannot_be_silently_ignored(self):
        for manifest in ['example>=2,<3\n','new-package>=1\n','example @ https://example.invalid/pkg.whl\n']:
            (self.root/'requirements.txt').write_text(manifest)
            with self.subTest(manifest=manifest),self.assertRaises(ValueError):audit.inventory(self.root)

    def test_missing_lock_is_reported_as_incomplete(self):
        (self.root/'requirements.lock').unlink()
        report,code=audit.audit(['python'],self.output,self.root,lambda *a,**kw:self.fail('Must not scan'))
        self.assertEqual(code,2);self.assertEqual(report['inventory']['status'],'error')
        self.assertTrue((self.output/'summary.json').exists())

    def image_run(self,cleanup=0,timeout=False):
        seen=[]
        def run(args,env,**kwargs):
            seen.append(args)
            if args[:2]==['docker','build']:
                context=Path(args[-1]);self.assertEqual({p.name for p in context.iterdir()},{'Dockerfile','worker.py'})
                return SimpleNamespace(returncode=0,stdout=('sha256:'+'a'*64).encode())
            if args[:2]==['docker','save']:
                Path(args[args.index('--output')+1]).write_bytes(b'fixture tar')
                return SimpleNamespace(returncode=0,stdout=b'')
            if args[:2]==['docker','rm']:return SimpleNamespace(returncode=cleanup,stdout=b'')
            if timeout:raise subprocess.TimeoutExpired('docker run',1)
            return self.proc({'SchemaVersion':2,'ArtifactType':'container_image','Results':[{'Target':'debian','Vulnerabilities':[{'VulnerabilityID':'CVE-fixture','PkgName':'lib','Severity':'HIGH'}]}]},1)
        return run,seen

    def test_image_scanner_has_only_tar_mount_fixed_digest_and_always_cleans_up(self):
        (self.root/'sandbox/.env').write_text('must not be in context')
        run,seen=self.image_run()
        report,code=audit.audit(['image'],self.output,self.root,run)
        self.assertEqual(code,1)
        scan=next(args for args in seen if args[:2]==['docker','run'])
        self.assertIn(audit.TRIVY_IMAGE,scan);self.assertIn('@sha256:',audit.TRIVY_IMAGE)
        self.assertEqual(scan.count('--mount'),1);self.assertIn('readonly',scan[scan.index('--mount')+1])
        self.assertNotIn('/var/run/docker.sock',' '.join(scan))
        self.assertEqual(seen[-1][:3],['docker','rm','--force'])
        self.assertTrue(seen[-1][3].startswith('shop-audit-scanner-'))

    def test_image_timeout_or_unconfirmed_cleanup_cannot_pass(self):
        for cleanup,timeout in [(1,False),(0,True)]:
            run,_=self.image_run(cleanup,timeout)
            report,code=audit.audit(['image'],self.output,self.root,run)
            self.assertEqual(code,2);self.assertEqual(report['targets']['image']['status'],'error')

    def test_image_scan_is_independent_of_missing_application_lock(self):
        (self.root/'requirements.lock').unlink()
        run,_=self.image_run()
        report,code=audit.audit(['image'],self.output,self.root,run)
        self.assertEqual(code,1);self.assertEqual(report['inventory']['status'],'not_applicable')


if __name__=='__main__':unittest.main()
