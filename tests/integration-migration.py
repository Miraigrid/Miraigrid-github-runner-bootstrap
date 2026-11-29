#!/usr/bin/env python3
"""Exercise real Docker cache migration/rollback with fake, offline registration."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import uuid

ROOT = Path(__file__).resolve().parents[1]
IMAGE = os.environ.get('RUNNER_IMAGE', 'miraigrid-runner:test')


def run(args, check=True, timeout=180):
    result = subprocess.run(list(map(str, args)), capture_output=True, text=True, timeout=timeout)
    if check and result.returncode:
        raise RuntimeError('Fixture command failed: ' + ' '.join(map(str, args[:3])) + '\n' + result.stdout + result.stderr)
    return result


def main():
    assert os.geteuid() == 0, 'Run this isolated fixture with sudo'
    name = 'migration-test-' + uuid.uuid4().hex[:10]
    state = Path('/opt/miraigrid-runners') / name
    cache = Path('/opt/miraigrid-runner-cache') / name
    old = 'miraigrid-old-' + name
    backups = set()
    assert not state.exists() and not cache.exists()
    registration = b'\xef\xbb\xbf' + json.dumps({'agentName': name, 'agentId': 42, 'workFolder': '_work'}).encode()

    def migrate(*extra, check=True):
        result = run(['python3', ROOT / 'migrate.py', '--container', old, '--image', IMAGE, '--buildkit', 'host',
                      '--min-free-mb', '0', '--min-free-percent', '0', *extra], check=False)
        events = [json.loads(line) for line in result.stdout.splitlines() if line.startswith('{')]
        backups.update(Path(event['backup']) for event in events if event.get('backup'))
        if check and result.returncode:
            raise RuntimeError('Migration fixture failed: ' + result.stdout + result.stderr)
        return result, events

    def remove_fixture_cache():
        assert cache.resolve() == cache and cache.parent == Path('/opt/miraigrid-runner-cache') and cache.name == name
        if cache.exists():
            shutil.rmtree(cache)

    try:
        state.mkdir(parents=True)
        (state / '.runner').write_bytes(registration)
        (state / '.credentials').write_bytes(b'offline-fixture-credentials')
        (state / 'run.sh').write_text('#!/usr/bin/env bash\nset -e\nmkdir -p _diag\necho "Listening for Jobs" >> _diag/Runner_fixture.log\nexec sleep 600\n')
        (state / 'run.sh').chmod(0o755)
        os.chown(state, 1001, 1001)
        for file in state.iterdir():
            os.chown(file, 1001, 1001)
        run(['docker', 'run', '-d', '--init', '--name', old, '--restart=no', '--user', '1001:1001', '--entrypoint', 'bash',
             '-v', str(state) + ':' + str(state), '-w', state, IMAGE, './run.sh'])
        script = '''set -e
mkdir -p /home/runner/.local/share/pnpm/store /home/runner/.npm .pnpm-store
echo default-only > /home/runner/.local/share/pnpm/store/default-only
echo conflicting > /home/runner/.local/share/pnpm/store/same
echo legacy-only > .pnpm-store/legacy-only
echo identical > .pnpm-store/same
echo warm > /home/runner/.npm/preserve
'''
        run(['docker', 'exec', old, 'bash', '-c', script])
        run(['docker', 'stop', old])
        result, _ = migrate('--apply', check=False)
        assert result.returncode and 'must be running' in result.stderr
        assert not cache.exists(), 'Stopped runner must not be treated as an empty cache'
        run(['docker', 'start', old])

        # Conflicting stores must fail closed, restore the old listener and keep
        # both original stores; no source data is overwritten during the merge.
        result, events = migrate('--apply', check=False)
        assert result.returncode and events[-1]['stage'] == 'rolled-back'
        assert json.loads(run(['docker', 'inspect', old]).stdout)[0]['State']['Running']
        assert (state / '.runner').read_bytes() == registration
        assert (state / '.pnpm-store' / 'same').read_text().strip() == 'identical'
        remove_fixture_cache()  # Only this disposable fixture's retained copy.
        run(['docker', 'exec', old, 'bash', '-c', 'echo identical > /home/runner/.local/share/pnpm/store/same'])

        _, events = migrate('--apply')
        result = events[-1]
        assert result['stage'] == 'complete' and result['previousContainerRemoved'] and result['legacyPnpmDuplicateRemoved']
        assert run(['docker', 'inspect', old], check=False).returncode
        assert (cache / 'pnpm-store' / 'default-only').read_text().strip() == 'default-only'
        assert (cache / 'pnpm-store' / 'legacy-only').read_text().strip() == 'legacy-only'
        assert (cache / 'pnpm-store' / 'same').read_text().strip() == 'identical'
        assert (cache / 'npm' / 'preserve').read_text().strip() == 'warm'
        assert not (state / '.pnpm-store').exists() and not (state / '.pnpm-store.migration-backup').exists()
        assert (state / '.runner').read_bytes() == registration
        assert (state / '.credentials').read_bytes() == b'offline-fixture-credentials'
        print('Migration integration passed: stopped refusal, conflicting-store rollback, both pnpm stores, no duplicate, preserved identity.')
    finally:
        metadata = state / '.miraigrid-bootstrap'
        if metadata.exists():
            run(['docker', 'compose', '--env-file', metadata, '-p', 'miraigrid-' + name, '-f', ROOT / 'compose.yml',
                 'down', '--volumes', '--remove-orphans'], check=False)
        run(['docker', 'rm', '-f', old], check=False)
        assert state.resolve() == state and state.parent == Path('/opt/miraigrid-runners') and state.name == name
        if state.exists():
            shutil.rmtree(state)
        remove_fixture_cache()
        for backup in backups:
            assert backup.resolve().parent == Path('/root') and backup.name.startswith('miraigrid-runner-migration-')
            assert json.loads((backup / 'container.json').read_text())['Name'] == '/' + old
            shutil.rmtree(backup)


if __name__ == '__main__':
    main()
