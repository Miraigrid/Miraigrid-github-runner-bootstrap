import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('migrate', Path(__file__).parents[1] / 'migrate.py')
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)


class MigrationTests(unittest.TestCase):
    def test_stopped_container_is_rejected_before_cache_inventory_or_mutation(self):
        with patch.object(sys, 'argv', ['migrate.py', '--container', 'stopped', '--apply']), \
             patch.object(m.os, 'geteuid', return_value=0), \
             patch.object(m, 'inspect', return_value={'State': {'Running': False}}), \
             patch.object(m, 'source_root') as root, patch.object(m, 'command') as command:
            with self.assertRaisesRegex(RuntimeError, 'must be running'):
                m.main()
            root.assert_not_called()
            command.assert_not_called()

    def test_failed_cache_probe_is_not_treated_as_absent(self):
        with patch.object(m, 'command', return_value=subprocess.CompletedProcess([], 1, '', 'container stopped')):
            with self.assertRaisesRegex(RuntimeError, 'Cannot inventory cache'):
                m.discover_caches('old', {'/home/runner/.npm': 'npm'})

    def test_only_explicit_missing_cache_can_be_skipped(self):
        sources = {'/missing': 'npm', '/home/runner/.local/share/pnpm/store': 'pnpm-store'}
        with patch.object(m, 'command', side_effect=[subprocess.CompletedProcess([], 44, '', ''),
                                                   subprocess.CompletedProcess([], 0, '1234\t/store\n', '')]):
            result = m.discover_caches('old', sources)
        self.assertEqual(result, {'/home/runner/.local/share/pnpm/store': {'target': 'pnpm-store', 'bytes': 1234 * 1024}})
        self.assertIn('/home/runner/.local/share/pnpm/store', m.CACHE_SOURCES)

    def test_pnpm_stores_merge_without_overwriting_conflicting_data(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / 'default'
            dest = root / 'legacy'
            source.mkdir(); dest.mkdir()
            (source / 'new').write_text('new cache')
            (dest / 'old').write_text('old cache')
            (source / 'same').write_text('same')
            (dest / 'same').write_text('same')
            m.merge_cache(source, dest)
            self.assertFalse(any(source.iterdir()))
            self.assertEqual({p.name for p in dest.iterdir()}, {'new', 'old', 'same'})
            (source / 'same').write_text('conflict')
            with self.assertRaisesRegex(ValueError, 'Conflicting cache'):
                m.merge_cache(source, dest)
            self.assertEqual((source / 'same').read_text(), 'conflict')
            self.assertEqual((dest / 'same').read_text(), 'same')

    def test_mounted_legacy_store_is_quarantined_and_recoverable(self):
        with tempfile.TemporaryDirectory() as temporary:
            state = Path(temporary)
            (state / '.pnpm-store').mkdir()
            (state / '.pnpm-store' / 'cached').write_text('preserve for rollback')
            saved = m.quarantine_legacy_store(state)
            self.assertFalse((state / '.pnpm-store').exists())
            self.assertEqual((saved / 'cached').read_text(), 'preserve for rollback')
            m.restore_legacy_store(state, saved)
            self.assertEqual((state / '.pnpm-store' / 'cached').read_text(), 'preserve for rollback')

    def test_restart_policy_preserves_retry_count_and_handles_empty_name(self):
        self.assertEqual(m.restart_policy({'HostConfig': {'RestartPolicy': {'Name': ''}}}), 'no')
        self.assertEqual(m.restart_policy({'HostConfig': {'RestartPolicy': {'Name': 'on-failure', 'MaximumRetryCount': 3}}}), 'on-failure:3')

    def test_move_and_rollback_preserve_registration_and_active_application(self):
        with tempfile.TemporaryDirectory() as temporary:
            old = Path(temporary) / 'legacy'
            state = Path(temporary) / 'new'
            old.mkdir()
            registration = b'\xef\xbb\xbf' + json.dumps({'agentName': 'same-runner', 'agentId': 42}).encode()
            (old / '.runner').write_bytes(registration)
            (old / 'bin.2.338.2').mkdir()
            (old / 'bin.2.338.2' / 'Runner.Listener').write_text('application')
            (old / 'bin').symlink_to(old / 'bin.2.338.2')
            path = (str(old / 'bin') + ':/usr/bin').encode()
            (old / '.path').write_bytes(path)
            links = {'bin': os.readlink(old / 'bin')}
            old.rename(state)
            m.rewrite_paths(state, old, links, path)
            self.assertEqual((state / 'bin' / 'Runner.Listener').read_text(), 'application')
            self.assertEqual((state / '.runner').read_bytes(), registration)
            self.assertIn(str(state).encode(), (state / '.path').read_bytes())
            m.rewrite_paths(state, old, links, path, restore=True)
            state.rename(old)
            self.assertEqual((old / 'bin' / 'Runner.Listener').read_text(), 'application')
            self.assertEqual((old / '.runner').read_bytes(), registration)
            self.assertEqual((old / '.path').read_bytes(), path)

    def test_external_application_link_is_not_rewritten_on_move(self):
        with tempfile.TemporaryDirectory() as temporary:
            state = Path(temporary) / 'state'
            state.mkdir()
            (state / 'bin').symlink_to('/external/application')
            m.rewrite_paths(state, Path('/legacy'), {'bin': '/external/application'}, None)
            self.assertEqual(os.readlink(state / 'bin'), '/external/application')


if __name__ == '__main__':
    unittest.main()
