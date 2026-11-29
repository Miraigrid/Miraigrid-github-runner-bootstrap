import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('maintenance', Path(__file__).parents[1] / 'runtime/maintenance.py')
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)


class FakeDocker:
    def __init__(self):
        self.removed = []
        self.containers = []
        self.networks = []
        self.volumes = []
        self.images = []

    def __call__(self, method, endpoint, filters=None):
        if method == 'DELETE':
            self.removed.append(endpoint)
            if 'protected-volume' in endpoint:
                raise RuntimeError('Docker API HTTP 409')
            return
        if endpoint.startswith('/containers/'):
            return self.containers
        if endpoint == '/networks':
            return self.networks
        if endpoint == '/volumes':
            return {'Volumes': self.volumes}
        if endpoint == '/images/json':
            return self.images
        raise AssertionError(endpoint)


class MaintenanceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.runner = self.root / 'state'
        self.cache = self.root / 'cache'
        self.runner.mkdir()
        if os.geteuid() == 0:
            self.root.chmod(0o755)
        (self.runner / '.runner').write_text(json.dumps({'agentName': 'test-runner'}))
        self.env = patch.dict(os.environ, {'MIN_FREE_MB': '0', 'MIN_FREE_PERCENT': '0', 'CACHE_MAX_MB': '64'}, clear=False)
        self.env.start()
        self.api = FakeDocker()
        self.policy = m.Maintenance(self.runner, self.cache, 'test-runner', api=self.api)
        # These fixtures model a runner container with its own PID namespace.
        # A hosted test job's outer Runner.Worker is not part of the fixture.
        self.worker = patch.object(self.policy, 'worker_active', return_value=False)
        self.worker.start()
        self.policy.execute('initialize')

    def tearDown(self):
        self.worker.stop()
        self.env.stop()
        self.temp.cleanup()

    def workspace(self, repo='miraigrid-frontend'):
        ws = self.runner / '_work' / repo / repo
        ws.mkdir(parents=True)
        if os.geteuid() == 0:
            os.chown(ws, 1001, 1001)
        self.assertEqual(m.git_query(ws, 'init', '-q').returncode, 0)
        (ws / '.gitignore').write_text('/node_modules\ndist/\nbuild/\n/public/build/\n' + ('/out/\n' if repo != 'miraigrid-tax' else ''))
        (ws / 'build').mkdir()
        (ws / 'build' / 'source.js').write_text('tracked source')
        self.assertEqual(m.git_query(ws, 'add', '.gitignore').returncode, 0)
        self.assertEqual(m.git_query(ws, 'add', '-f', 'build/source.js').returncode, 0)
        os.environ['GITHUB_REPOSITORY'] = 'Miraigrid/' + repo
        os.environ['GITHUB_WORKSPACE'] = str(ws)
        return ws

    def test_warm_cache_survives_normal_job_and_tracked_source_is_preserved(self):
        ws = self.workspace()
        (ws / 'node_modules').mkdir()
        (ws / 'node_modules' / 'generated').write_text('dependency tree')
        archive = self.cache / 'pnpm-store' / 'package.tgz'
        archive.write_bytes(b'cached dependency' * 1000)
        self.policy.execute('post')
        self.assertFalse((ws / 'node_modules').exists())
        self.assertEqual((ws / 'build/source.js').read_text(), 'tracked source')
        self.assertTrue(archive.exists())

    def test_workspace_symlink_does_not_delete_external_data(self):
        ws = self.workspace()
        outside = self.root / 'outside'
        outside.mkdir()
        (outside / 'important').write_text('keep')
        (ws / 'node_modules').symlink_to(outside, target_is_directory=True)
        self.policy.execute('post')
        self.assertTrue((outside / 'important').exists())
        self.assertFalse((ws / 'node_modules').is_symlink())

    def test_actual_project_outputs_are_removed_but_tracked_tax_outputs_are_kept(self):
        for repo, outputs in [('miraigrid-frontend', ('out',)), ('paymenter-private', ('public/build',)),
                              ('miraigrid-tax', ('out', 'miraigrid-tax-amd64.tar'))]:
            with self.subTest(repo=repo):
                ws = self.workspace(repo)
                for output in outputs:
                    path = ws / output
                    if output.endswith('.tar'):
                        path.write_text('image archive')
                    else:
                        path.mkdir(parents=True)
                        (path / 'generated').write_text('compiled output')
                self.policy.clean_workspace()
                for output in outputs:
                    self.assertFalse((ws / output).exists())
                if repo == 'miraigrid-tax':
                    tracked = ws / 'miraigrid-tax-amd64.tar'
                    tracked.write_text('tracked fixture')
                    self.assertEqual(m.git_query(ws, 'add', tracked.name).returncode, 0)
                    self.policy.clean_workspace()
                    self.assertTrue(tracked.exists())

    def test_nested_output_cannot_follow_a_symlink_parent(self):
        ws = self.workspace('paymenter-private')
        outside = self.root / 'outside'
        (outside / 'build').mkdir(parents=True)
        (outside / 'build' / 'keep').write_text('production')
        (ws / 'public').symlink_to(outside, target_is_directory=True)
        self.policy.clean_workspace()
        self.assertTrue((outside / 'build' / 'keep').exists())

    def test_git_failure_is_reported_instead_of_silently_skipping_cleanup(self):
        ws = self.workspace()
        (ws / 'node_modules').mkdir()
        with patch.object(m, 'git_query', return_value=subprocess.CompletedProcess([], 128, b'', b'dubious ownership')):
            with self.assertRaisesRegex(RuntimeError, 'inspect workspace index'):
                self.policy.clean_workspace()

    def test_scratch_and_docker_metadata_do_not_evict_dependency_cache(self):
        keep = self.cache / 'pnpm-store' / 'keep'
        keep.write_bytes(b'x' * m.MIB)
        (self.cache / 'tmp' / 'large').write_bytes(b't' * (3 * m.MIB))
        (self.cache / 'docker' / 'client').write_bytes(b'd' * m.MIB)
        self.policy.max_bytes = 2 * m.MIB
        with patch.object(self.policy, 'disk_ok', return_value=False):
            self.policy.execute('post')
        self.assertTrue(keep.exists())
        self.assertFalse(self.policy.report['evictedCacheBuckets'])
        self.assertLess(self.policy.dependency_bytes(), 2 * m.MIB)

    def test_browser_retention_uses_recorded_use_instead_of_directory_mtime(self):
        browser = self.cache / 'playwright' / 'chromium-9999'
        browser.mkdir()
        (browser / 'binary').write_bytes(b'x' * m.MIB)
        previous = time.time() - 30 * 86400
        os.utime(browser, (previous, previous))
        self.policy.max_bytes = 1
        m.write_json(self.cache / '.browser-usage.json', {'chromium-9999': {'firstSeen': previous, 'lastUsed': time.time()}})
        self.policy.trim_cache()
        self.assertTrue(browser.exists())
        os.utime(browser, None)
        m.write_json(self.cache / '.browser-usage.json', {'chromium-9999': {'firstSeen': previous, 'lastUsed': previous}})
        self.policy.trim_cache()
        self.assertFalse(browser.exists())

    def test_frontend_manifest_records_browser_use_before_node_modules_cleanup(self):
        ws = self.workspace()
        browser = self.cache / 'playwright' / 'chromium-9999'
        browser.mkdir()
        package = ws / 'node_modules' / '.pnpm' / 'playwright-core@1.2.3' / 'node_modules' / 'playwright-core'
        package.mkdir(parents=True)
        (package / 'browsers.json').write_text(json.dumps({'browsers': [{'name': 'chromium', 'revision': '9999'}]}))
        self.policy.execute('post')
        self.assertFalse((ws / 'node_modules').exists())
        self.assertGreater(m.read_json(self.cache / '.browser-usage.json', {})['chromium-9999']['lastUsed'], 0)

    def test_workspace_outside_own_runner_is_rejected(self):
        os.environ['GITHUB_REPOSITORY'] = 'Miraigrid/miraigrid-frontend'
        os.environ['GITHUB_WORKSPACE'] = str(self.root)
        with self.assertRaises(ValueError):
            self.policy.clean_workspace()

    def test_cache_owner_mismatch_is_rejected(self):
        (self.cache / '.miraigrid-cache.json').write_text('{"runner":"another-runner"}')
        with self.assertRaises(ValueError):
            self.policy.execute('idle')

    def test_cache_symlink_cannot_escape_scope(self):
        m.remove_tree(self.cache / 'npm')
        (self.cache / 'npm').symlink_to(self.root / 'outside', target_is_directory=True)
        with self.assertRaises(ValueError):
            self.policy.execute('idle')

    def test_pressure_evicts_old_cache_only_when_needed(self):
        old = self.cache / 'go-build' / 'old'
        recent = self.cache / 'npm' / 'recent'
        old.write_bytes(b'x' * (2 * m.MIB))
        recent.write_bytes(b'y' * (2 * m.MIB))
        m.write_json(self.cache / '.usage.json', {'go-build': 1, 'npm': time.time()})
        self.policy.max_bytes = 3 * m.MIB
        self.policy.execute('idle')
        self.assertFalse(old.exists())
        self.assertTrue(recent.exists())

    def test_diagnostic_cleanup_preserves_open_files(self):
        diag = self.runner / '_diag'
        diag.mkdir()
        old = diag / 'Worker_old.log'
        opened = diag / 'Runner_current.log'
        old.write_text('old')
        opened.write_text('in use')
        previous = time.time() - 2 * 86400
        os.utime(old, (previous, previous))
        os.utime(opened, (previous, previous))
        with opened.open() as handle:
            self.policy.execute('idle')
            self.assertTrue(opened.exists())
        self.assertFalse(old.exists())

    def test_idle_maintenance_skips_an_active_job(self):
        keep = self.cache / 'go-build' / 'keep'
        keep.write_bytes(b'x' * 8192)
        self.policy.max_bytes = 1
        with patch.object(self.policy, 'worker_active', return_value=True):
            self.assertIn('skipped', self.policy.execute('idle'))
        self.assertTrue(keep.exists())
        self.assertFalse(self.api.removed)

    def test_low_disk_blocks_new_job_steps(self):
        with patch.object(self.policy, 'disk_ok', return_value=False):
            with self.assertRaisesRegex(RuntimeError, 'no job steps were started'):
                self.policy.execute('pre')

    def test_dry_run_never_deletes_data(self):
        artifact = self.cache / 'go-build' / 'keep'
        artifact.write_bytes(b'x' * 8192)
        self.policy.max_bytes = 1
        self.policy.apply = False
        report = self.policy.execute('plan')
        self.assertTrue(artifact.exists())
        self.assertIn('go-build', report['evictedCacheBuckets'])
        self.assertFalse(self.api.removed)

    def test_cancelled_job_cleanup_does_not_touch_siblings_or_production(self):
        own = {'miraigrid.ci': 'true', 'miraigrid.runner': 'test-runner'}
        sibling = {'miraigrid.ci': 'true', 'miraigrid.runner': 'sibling'}
        # Fake API intentionally returns foreign objects even when filters were sent.
        self.api.containers = [
            {'Id': 'orphan', 'State': 'running', 'ImageID': 'used', 'Labels': own},
            {'Id': 'production', 'State': 'running', 'ImageID': 'prod-image', 'Labels': {}},
            {'Id': 'sibling', 'State': 'running', 'ImageID': 'sibling-image', 'Labels': sibling}]
        self.api.volumes = [{'Name': 'ci-volume', 'Labels': own}, {'Name': 'production-db', 'Labels': {}},
                            {'Name': 'protected-volume', 'Labels': own}]
        self.api.images = [{'Id': str(i), 'Created': i, 'Labels': own} for i in range(4)]
        self.api.images += [{'Id': 'used', 'Created': 0, 'Labels': own}, {'Id': 'prod-image', 'Created': 0, 'Labels': {}}]
        self.policy.execute('idle')
        self.assertIn('/containers/orphan?force=true', self.api.removed)
        self.assertNotIn('/containers/production?force=true', self.api.removed)
        self.assertNotIn('/containers/sibling?force=true', self.api.removed)
        self.assertIn('/volumes/ci-volume', self.api.removed)
        self.assertNotIn('/volumes/production-db', self.api.removed)
        self.assertIn('/images/0', self.api.removed)
        self.assertIn('/images/1', self.api.removed)
        self.assertNotIn('/images/2', self.api.removed)
        self.assertNotIn('/images/3', self.api.removed)
        self.assertNotIn('/images/used', self.api.removed)

    def test_post_job_does_not_remove_running_services(self):
        os.environ['GITHUB_RUN_ID'] = '12'
        os.environ['GITHUB_JOB'] = 'tests'
        own = {'miraigrid.ci': 'true', 'miraigrid.runner': 'test-runner', 'miraigrid.run': '12', 'miraigrid.job': 'tests'}
        self.api.containers = [{'Id': 'service', 'State': 'running', 'ImageID': 'mariadb', 'Labels': own}]
        self.policy.execute('post')
        self.assertFalse(self.api.removed)


if __name__ == '__main__':
    unittest.main()
