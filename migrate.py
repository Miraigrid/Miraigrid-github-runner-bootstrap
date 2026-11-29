#!/usr/bin/env python3
"""Plan, or explicitly apply, a cache-preserving migration of an idle runner."""
import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parent
DEFAULT_IMAGE = 'ghcr.io/miraigrid/miraigrid-runner-runtime:2026.11-r1'
CACHE_SOURCES = {
    '/home/runner/.npm': 'npm',
    '/home/runner/.cache/composer': 'composer',
    '/home/runner/.cache/go-build': 'go-build',
    '/home/runner/go/pkg/mod': 'go-mod',
    '/home/runner/.cache/ms-playwright': 'playwright',
    '/home/runner/.cache/pnpm': 'xdg/pnpm',
    '/home/runner/.cache/node': 'xdg/node',
}


def command(args, timeout=120, check=True):
    p = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    if check and p.returncode:
        # Docker/Compose errors may echo config values. Do not repeat their output.
        raise RuntimeError('Command failed: ' + ' '.join(args[:2]))
    return p


def inspect(name):
    return json.loads(command(['docker', 'inspect', name]).stdout)[0]


def active(name):
    p = command(['docker', 'top', name, '-eo', 'comm'], check=False)
    return p.returncode == 0 and 'Runner.Worker' in p.stdout.splitlines()


def source_root(container):
    candidates = [Path(m['Source']) for m in container['Mounts'] if m['Type'] == 'bind'
                  and m['Destination'] == m['Source'] and (Path(m['Source']) / '.runner').is_file()]
    if len(candidates) != 1:
        raise ValueError('Expected one persistent runner registration directory')
    path = candidates[0]
    if path.is_symlink() or path.resolve() != path or not (path == Path('/opt/miraigrid-runner') or path.parent == Path('/opt/miraigrid-runners')):
        raise ValueError('Unexpected runner-state location')
    return path


def rewrite_paths(state, old_root, links, original_path, restore=False):
    """Only rewrite known bootstrap symlinks and the runner's saved PATH."""
    for key, target in links.items():
        link = state / key
        if restore or target.startswith(str(old_root) + '/'):
            link.unlink(missing_ok=True)
            link.symlink_to(target if restore else target[len(str(old_root)) + 1:])
    if original_path is not None:
        content = original_path if restore else original_path.replace(str(old_root).encode(), str(state).encode())
        (state / '.path').write_bytes(content)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--container', required=True)
    parser.add_argument('--image', default=DEFAULT_IMAGE)
    parser.add_argument('--cache-max-mb', type=int)
    parser.add_argument('--min-free-mb', type=int, default=5120)
    parser.add_argument('--apply', action='store_true', help='Stop an idle runner and apply the reviewed migration')
    args = parser.parse_args()
    if os.geteuid() != 0:
        raise ValueError('Run with sudo')
    old = inspect(args.container)
    old_root = source_root(old)
    registration = json.loads((old_root / '.runner').read_text(encoding='utf-8-sig'))
    if registration.get('workFolder', '_work') != '_work':
        raise ValueError('Nonstandard work directory needs manual migration review')
    name = registration['agentName']
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]*', name):
        raise ValueError('Unexpected runner name')
    if 'runner' not in old['Config']['Image'].lower():
        raise ValueError('Container is not a runner image')
    if active(args.container):
        raise RuntimeError('Runner has an active job; retry during an idle maintenance window')
    slug = re.sub(r'[^a-z0-9_-]+', '-', name.lower()).rstrip('-')
    state = Path('/opt/miraigrid-runners') / slug
    cache = Path('/opt/miraigrid-runner-cache') / slug
    if state.resolve() != state or cache.resolve() != cache:
        raise ValueError('Destination state/cache path contains a symlink')
    if state != old_root and state.exists():
        raise ValueError('Destination state directory already exists')
    if cache.exists() and any(cache.iterdir()):
        raise ValueError('Destination cache already contains data; review it before retrying')
    sources = dict(CACHE_SOURCES)
    sources[str(old_root / '.pnpm-store')] = 'pnpm-store'
    sizes = {}
    for source, dest in sources.items():
        p = command(['docker', 'exec', args.container, 'du', '-sk', source], check=False)
        if p.returncode == 0:
            sizes[source] = {'target': dest, 'bytes': int(p.stdout.split()[0]) * 1024}
    disk = shutil.disk_usage(old_root)
    budget = args.cache_max_mb or (3072 if disk.total < 32 * 1024 ** 3 else 6144)
    if budget <= 0 or args.min_free_mb < 0:
        raise ValueError('Invalid storage budget')
    required = sum(v['bytes'] for v in sizes.values()) + args.min_free_mb * 1024 ** 2
    plan = {'runner': name, 'oldContainer': args.container, 'stateFrom': str(old_root), 'stateTo': str(state),
            'cacheTo': str(cache), 'cacheBytesToCopy': sum(v['bytes'] for v in sizes.values()),
            'availableBytes': disk.free, 'requiredStagingBytes': required, 'enoughStagingSpace': disk.free >= required,
            'imageMustAlreadyBeAvailable': args.image, 'mode': 'apply' if args.apply else 'plan'}
    print(json.dumps(plan), flush=True)
    if not args.apply:
        return
    if disk.free < required:
        raise RuntimeError('Insufficient migration staging space; free reviewed CI leftovers or stage on a larger disk first. Existing runner is unchanged.')
    command(['docker', 'image', 'inspect', args.image])
    command(['docker', 'run', '--rm', '--entrypoint', 'python3', args.image, '-c',
             'import pathlib; assert pathlib.Path("/opt/miraigrid/runtime/maintenance.py").is_file()'])
    timestamp = time.strftime('%Y%m%d-%H%M%S', time.gmtime())
    backup = Path('/root') / ('miraigrid-runner-migration-' + timestamp)
    backup.mkdir(mode=0o700)
    fd = os.open(backup / 'container.json', os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, 'w') as file:
        json.dump(old, file)
    original_registration = (old_root / '.runner').read_bytes()
    original_path = (old_root / '.path').read_bytes() if (old_root / '.path').exists() else None
    original_metadata = (old_root / '.miraigrid-bootstrap').read_bytes() if (old_root / '.miraigrid-bootstrap').exists() else None
    links = {p.name: os.readlink(p) for p in [old_root / 'bin', old_root / 'externals'] if p.is_symlink()}
    project = 'miraigrid-' + slug
    if (old['Config'].get('Labels') or {}).get('com.docker.compose.project') == project:
        project += '-storage-v1'
    envfile = state / '.miraigrid-bootstrap'
    def compose(*arguments, check=True):
        return command(['docker', 'compose', '--env-file', str(envfile), '-p', project, '-f', str(ROOT / 'compose.yml'), *arguments], check=check)
    stopped = False
    moved = False
    started = False
    try:
        if active(args.container):
            raise RuntimeError('Runner became busy; migration cancelled')
        command(['docker', 'stop', '--time', '120', args.container], timeout=150)
        stopped = True
        cache.mkdir(parents=True, mode=0o755, exist_ok=True)
        (cache / '.miraigrid-cache.json').write_text(json.dumps({'schema': 1, 'runner': name}))
        for source, entry in sizes.items():
            dest = cache / entry['target']
            dest.mkdir(parents=True, exist_ok=True)
            command(['docker', 'cp', args.container + ':' + source + '/.', str(dest)], timeout=300)
        # Container writable-layer caches remain in the stopped previous container
        # until the new listener is connected; rollback never requires redownloading.
        command(['chown', '-R', '1001:1001', str(cache)])
        if state != old_root:
            state.parent.mkdir(parents=True, exist_ok=True)
            old_root.rename(state)
            moved = True
            rewrite_paths(state, old_root, links, original_path)
        if (state / '.runner').read_bytes() != original_registration:
            raise RuntimeError('Runner registration unexpectedly changed')
        values = {'RUNNER_NAME': name, 'RUNNER_SLUG': slug, 'RUNNER_DIR': str(state), 'RUNNER_CACHE_DIR': str(cache),
                  'BOOTSTRAP_DIR': str(ROOT),
                  'COMPOSE_PROJECT': project, 'RUNNER_IMAGE': args.image, 'DOCKER_GID': str(Path('/var/run/docker.sock').stat().st_gid),
                  'CACHE_MAX_MB': str(budget), 'MIN_FREE_MB': str(args.min_free_mb), 'MIN_FREE_PERCENT': '20'}
        envfile.write_text(''.join(k + '=' + v + '\n' for k, v in values.items()))
        envfile.chmod(0o600)
        compose('config', '--quiet')
        command(['docker', 'update', '--restart=no', args.container])
        started = True
        previous_logs = {p.name: p.stat().st_size for p in (state / '_diag').glob('Runner_*.log')}
        compose('up', '-d', 'runner')
        for _ in range(45):
            p = compose('ps', '-q', 'runner')
            if p.stdout.strip():
                current = inspect(p.stdout.strip())
                if current['State']['Running']:
                    if active(p.stdout.strip()):
                        break
                    connected = False
                    for log in (state / '_diag').glob('Runner_*.log'):
                        with log.open('rb') as file:
                            file.seek(previous_logs.get(log.name, 0))
                            connected |= b'Listening for Jobs' in file.read()
                    if connected:
                        break
            time.sleep(2)
        else:
            raise RuntimeError('New runner listener did not connect; restoring previous container')
    except BaseException:
        if started:
            compose('down', check=False)
        if moved:
            rewrite_paths(state, old_root, links, original_path, restore=True)
            state.rename(old_root)
        metadata = old_root / '.miraigrid-bootstrap'
        if original_metadata is None:
            metadata.unlink(missing_ok=True)
        else:
            metadata.write_bytes(original_metadata)
        if stopped:
            restart = old['HostConfig']['RestartPolicy']['Name']
            command(['docker', 'update', '--restart=' + restart, args.container], check=False)
            command(['docker', 'start', args.container], check=False)
        print(json.dumps({'stage': 'rolled-back', 'cacheCopyRetainedForReview': str(cache)}), flush=True)
        raise
    # The listener can now receive jobs. A failure removing the stopped old
    # container must never tear down the newly connected runner.
    removed = command(['docker', 'rm', args.container], check=False).returncode == 0
    print(json.dumps({'stage': 'complete', 'runner': name, 'registrationPreserved': True, 'previousContainerRemoved': removed,
                      'cache': str(cache), 'state': str(state), 'backup': str(backup)}), flush=True)


if __name__ == '__main__':
    try:
        main()
    except Exception as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(1)
