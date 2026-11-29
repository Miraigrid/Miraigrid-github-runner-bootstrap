import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest

spec = importlib.util.spec_from_file_location('migrate', Path(__file__).parents[1] / 'migrate.py')
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)


class MigrationTests(unittest.TestCase):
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
