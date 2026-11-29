#!/usr/bin/env python3
"""Inspect or maintain one named runner; registration secrets stay host-local."""
import argparse
import getpass
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import urllib.request

ROOT = Path(__file__).resolve().parent


def run(args, timeout=120, check=True, env=None):
    p = subprocess.run(args, capture_output=True, text=True, timeout=timeout, env=env)
    if check and p.returncode:
        raise RuntimeError('Command failed: ' + ' '.join(args[:2]))
    return p


def metadata(state):
    values = {}
    for line in (state / '.miraigrid-bootstrap').read_text().splitlines():
        key, sep, value = line.partition('=')
        if sep:
            values[key] = value
    if values.get('RUNNER_DIR') != str(state):
        raise ValueError('Metadata does not match runner state path')
    return values


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('status', 'maintain', 'remove'))
    identity = parser.add_mutually_exclusive_group(required=True)
    identity.add_argument('--name')
    identity.add_argument('--legacy', action='store_true')
    parser.add_argument('--apply', action='store_true', help='Apply idle maintenance instead of showing its plan')
    parser.add_argument('--purge-cache', action='store_true', help='Also remove this runner cache when unregistering')
    args = parser.parse_args()
    if os.geteuid() != 0:
        raise ValueError('Run with sudo')
    if args.name and not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]*', args.name):
        raise ValueError('Invalid runner name')
    slug = re.sub(r'[^a-z0-9_-]+', '-', (args.name or '').lower()).rstrip('-')
    state = Path('/opt/miraigrid-runner') if args.legacy else Path('/opt/miraigrid-runners') / slug
    if state.is_symlink() or state.resolve() != state:
        raise ValueError('Runner state must not be a symlink')
    registration = json.loads((state / '.runner').read_text(encoding='utf-8-sig'))
    name = registration['agentName']
    if args.name and name != args.name:
        raise ValueError('Runner name does not match registration')
    ids = run(['docker', 'ps', '-aq']).stdout.split()
    containers = json.loads(run(['docker', 'inspect', *ids]).stdout) if ids else []
    matches = [d for d in containers if any(m['Type'] == 'bind' and m['Source'] == str(state) and m['Destination'] == str(state) for m in d['Mounts'])]
    if len(matches) != 1:
        raise ValueError('Expected exactly one container for this runner state')
    container = matches[0]
    ident = container['Id']
    mounted_cache = next((Path(m['Source']) for m in container['Mounts'] if m['Destination'] == '/cache' and m['Type'] == 'bind'), None)
    if args.action == 'status':
        result = {'name': name, 'running': container['State']['Running'], 'image': container['Config']['Image'],
                  'logging': container['HostConfig']['LogConfig'], 'cache': str(mounted_cache) if mounted_cache else None}
        environment = dict(value.split('=', 1) for value in container['Config'].get('Env', []) if '=' in value)
        result['buildkitMode'] = environment.get('BUILDKIT_MODE', 'legacy')
        if mounted_cache and container['State']['Running']:
            p = run(['docker', 'exec', ident, 'sudo', '-n', '--preserve-env=RUNNER_DIR,RUNNER_NAME,CACHE_MAX_MB,MIN_FREE_MB,MIN_FREE_PERCENT',
                     'python3', '/opt/miraigrid/runtime/maintenance.py', 'status'], check=False)
            if p.returncode == 0:
                result['storage'] = json.loads(p.stdout)
        print(json.dumps(result, indent=2))
        return
    if args.action == 'maintain':
        if not mounted_cache:
            raise ValueError('Legacy runner needs cache migration first; no files changed')
        p = run(['docker', 'exec', ident, 'sudo', '-n', '--preserve-env=RUNNER_DIR,RUNNER_NAME,CACHE_MAX_MB,MIN_FREE_MB,MIN_FREE_PERCENT',
                 'python3', '/opt/miraigrid/runtime/maintenance.py', 'idle' if args.apply else 'plan'])
        print(p.stdout, end='')
        return
    if container['State']['Running'] and 'Runner.Worker' in run(['docker', 'top', ident, '-eo', 'comm']).stdout.splitlines():
        raise RuntimeError('Runner has an active job; removal was not started')
    token = os.environ.get('GITHUB_ADMIN_TOKEN') or getpass.getpass('GitHub PAT (organization self-hosted runners: Read and write): ')
    request = urllib.request.Request('https://api.github.com/orgs/Miraigrid/actions/runners/remove-token', data=b'', method='POST',
        headers={'Accept': 'application/vnd.github+json', 'Authorization': 'Bearer ' + token, 'X-GitHub-Api-Version': '2026-03-10'})
    with urllib.request.urlopen(request, timeout=30) as response:
        removal_token = json.load(response)['token']
    del token
    was_running = container['State']['Running']
    run(['docker', 'stop', '--time', '120', ident], timeout=150)
    env = os.environ.copy()
    env.pop('GITHUB_ADMIN_TOKEN', None)
    env['RUNNER_REMOVE_TOKEN'] = removal_token
    try:
        run(['docker', 'run', '--rm', '--user', '1001:1001', '--entrypoint', 'bash', '--workdir', str(state),
             '-v', str(state) + ':' + str(state), '-e', 'RUNNER_REMOVE_TOKEN', container['Image'],
             '-c', './config.sh remove --token "$RUNNER_REMOVE_TOKEN"'], env=env)
    except BaseException:
        if was_running:
            run(['docker', 'start', ident], check=False)
        raise
    if mounted_cache:
        values = metadata(state)
        # Buildx config is private to this cache; remove only its named builder.
        run(['docker', 'run', '--rm', '--entrypoint', 'docker', '--group-add', str(Path('/var/run/docker.sock').stat().st_gid),
             '-e', 'DOCKER_CONFIG=/cache/docker', '-v', str(mounted_cache) + ':/cache', '-v', '/var/run/docker.sock:/var/run/docker.sock',
             container['Image'], 'buildx', 'rm', '--force', values['COMPOSE_PROJECT']], check=False)
        # Compose removes only this project's runner, BuildKit and BuildKit volumes.
        # The dependency cache is a bind mount and remains unless explicitly purged.
        run(['docker', 'compose', '--env-file', str(state / '.miraigrid-bootstrap'), '-p', values['COMPOSE_PROJECT'],
             '-f', str(ROOT / 'compose.yml'), '-f', str(ROOT / 'compose.buildkit.yml'), 'down', '--volumes', '--remove-orphans'])
    else:
        run(['docker', 'rm', ident])
    shutil.rmtree(state)
    if args.purge_cache and mounted_cache:
        expected = Path('/opt/miraigrid-runner-cache') / slug
        if mounted_cache != expected or expected.is_symlink() or expected.resolve() != expected:
            raise ValueError('Cache path needs manual review; it was preserved')
        if json.loads((expected / '.miraigrid-cache.json').read_text()).get('runner') != name:
            raise ValueError('Cache owner does not match; cache preserved')
        shutil.rmtree(expected)
    print('Runner unregistered. ' + ('Cache removed.' if args.purge_cache and mounted_cache else 'Cache preserved.'))


if __name__ == '__main__':
    try:
        main()
    except Exception as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(1)
