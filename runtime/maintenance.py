#!/usr/bin/env python3
"""Bound this runner's storage; never globally prune a shared Docker daemon."""
import argparse
import contextlib
import fcntl
import http.client
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import time
from urllib.parse import quote, urlencode

MIB = 1024 * 1024
BUCKETS = ('npm', 'pnpm-store', 'composer', 'go-build', 'go-mod', 'xdg', 'tools')
OUTPUTS = ('node_modules', 'vendor', '.next', 'dist', 'build', 'out', 'coverage', 'test-results', 'playwright-report', '.phpunit.cache')
EXTRA_OUTPUTS = {'paymenter-private': ('public/build',), 'miraigrid-tax': ('miraigrid-tax-amd64.tar',)}
# These exact Tax workflow outputs are not currently in its .gitignore.
UNIGNORED_OUTPUTS = {'miraigrid-tax': {'out', 'miraigrid-tax-amd64.tar'}}
REPOS = {'miraigrid-frontend', 'paymenter-private', 'miraigrid-tax'}


def read_json(path, default):
    try:
        return json.loads(path.read_text(encoding='utf-8-sig'))
    except FileNotFoundError:
        return default


def write_json(path, value):
    temporary = path.with_suffix('.new')
    temporary.write_text(json.dumps(value), encoding='utf-8')
    temporary.replace(path)


def allocated(path):
    """Count allocated bytes once per inode and never follow cache symlinks."""
    seen = set()
    total = 0
    for base, dirs, files in os.walk(path, followlinks=False):
        for name in files:
            p = Path(base) / name
            try:
                st = p.lstat()
            except FileNotFoundError:
                continue
            identity = (st.st_dev, st.st_ino)
            if not p.is_symlink() and identity not in seen:
                seen.add(identity)
                total += st.st_blocks * 512
    return total


def git_query(workspace, *arguments):
    # Hooks run under sudo; Git must read the repository as its runner owner.
    # Do not trust root's Git configuration or inherited Git path overrides.
    env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
    env.update(GIT_CONFIG_GLOBAL='/dev/null', GIT_CONFIG_NOSYSTEM='1')
    identity = {}
    if os.geteuid() == 0:
        identity = {'user': 1001, 'group': 1001, 'extra_groups': []}
        env['HOME'] = '/home/runner'
    return subprocess.run(['git', '-c', 'core.fsmonitor=false', '-c', 'core.hooksPath=/dev/null',
                           '-C', str(workspace), *arguments], capture_output=True, timeout=10, env=env, **identity)


def remove_tree(path):
    if path.is_symlink():
        path.unlink()
        return

    def writable(function, filename, exception):
        target = Path(filename)
        if target.is_symlink():
            target.unlink()
            return
        target.chmod(0o700)
        function(filename)

    shutil.rmtree(path, onerror=writable)


class DockerConnection(http.client.HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect('/var/run/docker.sock')


def docker(method, endpoint, filters=None):
    if filters is not None:
        endpoint += ('&' if '?' in endpoint else '?') + urlencode({'filters': json.dumps(filters)})
    conn = DockerConnection('localhost', timeout=5)
    try:
        conn.request(method, endpoint)
        response = conn.getresponse()
        body = response.read()
        if response.status >= 300:
            raise RuntimeError('Docker API HTTP %s' % response.status)
        return json.loads(body) if body else None
    finally:
        conn.close()


class Maintenance:
    def __init__(self, runner, cache=Path('/cache'), name=None, apply=True, api=docker):
        self.runner = Path(runner)
        self.cache = Path(cache)
        self.name = name or os.environ.get('RUNNER_NAME', '')
        self.apply = apply
        self.api = api
        self.max_bytes = int(os.environ.get('CACHE_MAX_MB', '6144')) * MIB
        self.min_free = int(os.environ.get('MIN_FREE_MB', '5120')) * MIB
        self.min_percent = int(os.environ.get('MIN_FREE_PERCENT', '20'))
        self.report = {'removedWorkspaceEntries': 0, 'removedDiagnostics': 0, 'evictedCacheBuckets': [], 'removedDockerResources': 0}
        if not self.name or not re.fullmatch(r'[A-Za-z0-9._-]+', self.name):
            raise ValueError('Invalid runner identity')
        for path in (self.runner, self.cache):
            if not path.is_absolute() or len(path.parts) < 2 or path == Path('/') or path.is_symlink():
                raise ValueError('Unsafe maintenance path')
            if path.resolve() != path:
                raise ValueError('Maintenance roots must not contain symlinks')
        if self.runner == self.cache or self.runner in self.cache.parents or self.cache in self.runner.parents:
            raise ValueError('Runner state and cache must be separate directories')
        if self.max_bytes <= 0 or self.min_free < 0 or not 0 <= self.min_percent < 100:
            raise ValueError('Invalid disk/cache budget')

    def validate(self, initialize=False):
        registration = read_json(self.runner / '.runner', {})
        if registration.get('agentName') != self.name:
            raise ValueError('Runner registration does not match maintenance identity')
        marker = self.cache / '.miraigrid-cache.json'
        if marker.exists():
            if read_json(marker, {}).get('runner') != self.name:
                raise ValueError('Cache belongs to another runner')
        elif initialize and self.apply:
            self.cache.mkdir(parents=True, exist_ok=True)
            if any(self.cache.iterdir()):
                raise ValueError('Refusing to adopt an unmarked nonempty cache')
            write_json(marker, {'schema': 1, 'runner': self.name})
        else:
            raise ValueError('Managed cache marker is missing')

    @contextlib.contextmanager
    def lock(self):
        with (self.cache / '.maintenance.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield

    def seed(self):
        if not self.apply:
            return
        temporary = self.runner / '_work' / '_temp'
        if temporary.resolve() != temporary:
            raise ValueError('Runner temporary directory must not contain symlinks')
        temporary.mkdir(parents=True, exist_ok=True)
        if os.geteuid() == 0:
            os.chown(temporary.parent, 1001, 1001)
            os.chown(temporary, 1001, 1001)
        for bucket in (*BUCKETS, 'playwright', 'docker', 'tmp'):
            path = self.cache / bucket
            if path.is_symlink():
                raise ValueError('Cache bucket must not be a symlink: ' + bucket)
            path.mkdir(exist_ok=True)
            if os.geteuid() == 0:
                os.chown(path, 1001, 1001)
        # Browser binaries/toolchains stay in the image. Cache links avoid a second
        # 900 MB browser copy, while Playwright can write its own .links metadata.
        source = Path('/opt/miraigrid/browser-seed')
        if source.is_dir():
            for browser in source.iterdir():
                if browser.name.startswith('.') or not browser.is_dir():
                    continue
                target = self.cache / 'playwright' / browser.name
                if not target.exists() and not target.is_symlink():
                    target.symlink_to(browser, target_is_directory=True)
        source = Path('/opt/hostedtoolcache')
        if source.is_dir():
            for tool in source.iterdir():
                if not tool.is_dir():
                    continue
                target = self.cache / 'tools' / tool.name
                target.mkdir(exist_ok=True)
                if os.geteuid() == 0:
                    os.chown(target, 1001, 1001)
                for version in tool.iterdir():
                    link = target / version.name
                    if not link.exists() and not link.is_symlink():
                        link.symlink_to(version, target_is_directory=version.is_dir())

    @staticmethod
    def worker_active():
        for path in Path('/proc').glob('[0-9]*/comm'):
            try:
                if path.read_text().strip() == 'Runner.Worker':
                    return True
            except OSError:
                pass
        return False

    def disk_ok(self):
        disk = shutil.disk_usage(self.cache)
        return disk.free >= self.min_free and disk.free * 100 >= disk.total * self.min_percent

    def mark_usage(self):
        repo = os.environ.get('GITHUB_REPOSITORY', '').split('/')[-1]
        groups = {'paymenter-private': ('npm', 'composer', 'tools'),
                  'miraigrid-frontend': ('pnpm-store', 'npm', 'xdg', 'tools'),
                  'miraigrid-tax': ('go-build', 'go-mod', 'tools')}
        usage = read_json(self.cache / '.usage.json', {})
        for bucket in groups.get(repo, BUCKETS):
            usage[bucket] = time.time()
        if self.apply:
            write_json(self.cache / '.usage.json', usage)

    def workspace(self):
        repo = os.environ.get('GITHUB_REPOSITORY', '')
        parts = repo.split('/')
        if len(parts) != 2 or parts[0].lower() != 'miraigrid' or parts[1] not in REPOS:
            return
        raw = os.environ.get('GITHUB_WORKSPACE')
        if not raw:
            return
        workspace = Path(raw)
        if workspace.is_symlink() or not workspace.is_dir():
            return
        root = (self.runner / '_work').resolve()
        try:
            relative = workspace.resolve().relative_to(root)
        except ValueError:
            raise ValueError('Workspace is outside this runner')
        if len(relative.parts) != 2 or relative.parts != (parts[1], parts[1]):
            raise ValueError('Unexpected workspace layout')
        return workspace

    def clean_workspace(self):
        workspace = self.workspace()
        if workspace is None:
            return
        repo = os.environ['GITHUB_REPOSITORY'].split('/')[-1]
        for name in (*OUTPUTS, *EXTRA_OUTPUTS.get(repo, ())):
            target = workspace / name
            if not target.exists() and not target.is_symlink():
                continue
            # Nested outputs must never traverse a symlink parent, even if its
            # destination is another directory inside the same checkout.
            if any(p.is_symlink() for p in target.parents if p != workspace and workspace in p.parents):
                continue
            tracked = git_query(workspace, 'ls-files', '--', name)
            if tracked.returncode:
                raise RuntimeError('Cannot inspect workspace index as runner; no cleanup is safe')
            if tracked.stdout:
                continue
            ignored = git_query(workspace, 'check-ignore', '-q', '--', name)
            if ignored.returncode not in (0, 1):
                raise RuntimeError('Cannot inspect workspace ignore rules as runner')
            if ignored.returncode and name not in UNIGNORED_OUTPUTS.get(repo, set()):
                continue
            if self.apply:
                if target.is_dir() and not target.is_symlink():
                    remove_tree(target)
                else:
                    target.unlink()
            self.report['removedWorkspaceEntries'] += 1

    def clean_diagnostics(self):
        opened = set()
        for fd in Path('/proc').glob('[0-9]*/fd/*'):
            try:
                st = fd.stat()
                opened.add((st.st_dev, st.st_ino))
            except OSError:
                pass
        files = []
        directory = self.runner / '_diag'
        if directory.is_symlink():
            raise ValueError('Diagnostic directory must not be a symlink')
        for path in directory.glob('*.log'):
            if path.is_symlink() or not path.name.startswith(('Runner_', 'Worker_')):
                continue
            st = path.stat()
            if (st.st_dev, st.st_ino) not in opened:
                files.append((st.st_mtime, st.st_size, path))
        total = sum(size for _, size, _ in files)
        for mtime, size, path in sorted(files):
            if mtime < time.time() - 86400 or total > 32 * MIB:
                if self.apply:
                    path.unlink()
                total -= size
                self.report['removedDiagnostics'] += 1

    def clean_temporary(self):
        if self.worker_active():
            return
        directory = self.cache / 'tmp'
        if directory.is_symlink():
            raise ValueError('Temporary directory cannot be a symlink')
        removed = 0
        for path in directory.iterdir():
            if self.apply:
                if path.is_dir() and not path.is_symlink():
                    remove_tree(path)
                else:
                    path.unlink()
            removed += 1
        self.report['removedTemporaryEntries'] = removed

    def dependency_bytes(self):
        # Scratch space and Docker client configuration are not dependency cache.
        return sum(allocated(self.cache / bucket) for bucket in (*BUCKETS, 'playwright'))

    def browser_usage(self, record_job=False):
        path = self.cache / '.browser-usage.json'
        usage = read_json(path, {})
        now = time.time()
        for browser in (self.cache / 'playwright').iterdir():
            if browser.is_dir() and not browser.is_symlink():
                usage.setdefault(browser.name, {'firstSeen': now, 'lastUsed': 0})
        if record_job and os.environ.get('GITHUB_REPOSITORY', '').lower() == 'miraigrid/miraigrid-frontend':
            workspace = self.workspace()
            if workspace:
                modules = workspace / 'node_modules'
                manifests = [modules / 'playwright-core/browsers.json']
                manifests += list((modules / '.pnpm').glob('playwright-core@*/node_modules/playwright-core/browsers.json'))
                for manifest in manifests:
                    if not manifest.resolve().is_relative_to(workspace.resolve()) or not manifest.is_file():
                        continue
                    for browser in read_json(manifest, {}).get('browsers', []):
                        key = str(browser.get('name', '')).replace('-', '_') + '-' + str(browser.get('revision', ''))
                        if key in usage:
                            usage[key]['lastUsed'] = now
        if self.apply:
            write_json(path, usage)
        return usage

    def trim_cache(self, reclaim_for_disk=True):
        usage = read_json(self.cache / '.usage.json', {})
        candidates = sorted(BUCKETS, key=lambda bucket: usage.get(bucket, 0))
        projected = self.dependency_bytes()
        disk = shutil.disk_usage(self.cache)
        reclaimed = 0
        def enough():
            if self.apply:
                return self.dependency_bytes() <= self.max_bytes and (not reclaim_for_disk or self.disk_ok())
            free = disk.free + reclaimed
            return projected <= self.max_bytes and (not reclaim_for_disk or (free >= self.min_free and free * 100 >= disk.total * self.min_percent))
        for bucket in candidates:
            if enough():
                break
            path = self.cache / bucket
            if path.is_symlink():
                raise ValueError('Refusing to traverse a symlink cache bucket')
            size = allocated(path)
            if path.exists() and size:
                if self.apply:
                    remove_tree(path)
                    path.mkdir()
                    if os.geteuid() == 0:
                        os.chown(path, 1001, 1001)
                self.report['evictedCacheBuckets'].append(bucket)
                projected -= size
                reclaimed += size
        # Browser downloads not supplied by the current image are whole version
        # directories. Only retire a version unused for seven days, never seed links.
        browsers = self.browser_usage()
        for path in (self.cache / 'playwright').iterdir():
            if enough():
                break
            usage = browsers.get(path.name, {})
            last_used = usage.get('lastUsed') or usage.get('firstSeen', time.time())
            if path.is_dir() and not path.is_symlink() and last_used < time.time() - 7 * 86400:
                size = allocated(path)
                if self.apply:
                    remove_tree(path)
                self.report['evictedCacheBuckets'].append('playwright/' + path.name)
                projected -= size
                reclaimed += size
        self.seed()
        self.report['cacheMiB'] = round(self.dependency_bytes() / MIB, 1)
        self.report['diskFreeMiB'] = round(shutil.disk_usage(self.cache).free / MIB, 1)

    def clean_docker(self, idle=False):
        labels = ['miraigrid.ci=true', 'miraigrid.runner=' + self.name]
        if not idle:
            run_id = os.environ.get('GITHUB_RUN_ID')
            job = os.environ.get('GITHUB_JOB')
            if not run_id or not job:
                return
            labels += ['miraigrid.run=' + run_id, 'miraigrid.job=' + job]
        filters = {'label': labels}
        def owned(resource):
            actual = resource.get('Labels') or {}
            return all(actual.get(k) == v for k, v in (label.split('=', 1) for label in labels))
        containers = self.api('GET', '/containers/json?all=true', filters) or []
        for container in containers:
            if not owned(container):
                continue
            if container.get('State') == 'running' and not idle:
                continue
            if idle and self.worker_active():
                return
            if self.apply:
                self.api('DELETE', '/containers/' + quote(container['Id'], safe='') + ('?force=true' if idle else ''))
            self.report['removedDockerResources'] += 1
        for network in self.api('GET', '/networks', filters) or []:
            if not owned(network) or network.get('Containers'):
                continue
            if idle and self.worker_active():
                return
            try:
                if self.apply:
                    self.api('DELETE', '/networks/' + quote(network['Id'], safe=''))
                self.report['removedDockerResources'] += 1
            except RuntimeError:
                continue
        # DELETE without force fails if ANY container, including stopped ones,
        # still references a volume. No age-only deletion and no anonymous sweep.
        for volume in (self.api('GET', '/volumes', filters) or {}).get('Volumes') or []:
            if not owned(volume):
                continue
            if idle and self.worker_active():
                return
            try:
                if self.apply:
                    self.api('DELETE', '/volumes/' + quote(volume['Name'], safe=''))
                self.report['removedDockerResources'] += 1
            except RuntimeError:
                continue
        if not idle:
            return
        referenced = {c['ImageID'] for c in self.api('GET', '/containers/json?all=true') or []}
        images = self.api('GET', '/images/json', {'label': ['miraigrid.ci=true', 'miraigrid.runner=' + self.name]}) or []
        unused = sorted((im for im in images if owned(im) and im['Id'] not in referenced), key=lambda im: im['Created'], reverse=True)
        for image in unused[2:]:
            if self.worker_active():
                return
            try:
                if self.apply:
                    self.api('DELETE', '/images/' + quote(image['Id'], safe=''))
                self.report['removedDockerResources'] += 1
            except RuntimeError:
                continue

    def execute(self, action):
        self.validate(initialize=action == 'initialize')
        with self.lock():
            if action in ('idle', 'plan') and self.worker_active():
                return {'skipped': 'runner job is active'}
            self.seed()
            if action == 'pre':
                self.mark_usage()
            if action == 'post':
                self.browser_usage(record_job=True)
            if action in ('post', 'plan'):
                self.clean_workspace()
            self.clean_diagnostics()
            if action in ('initialize', 'idle', 'plan'):
                self.clean_temporary()
            # Runner cleans its _work/_temp after this hook and before the next
            # job. Do not evict healthy caches for a finishing job's scratch data.
            self.trim_cache(reclaim_for_disk=action != 'post')
            try:
                if action in ('post', 'idle', 'plan'):
                    self.clean_docker(idle=action in ('idle', 'plan'))
            except (OSError, RuntimeError) as exc:
                self.report['dockerCleanupDeferred'] = type(exc).__name__
            if action == 'pre' and not self.disk_ok():
                raise RuntimeError('Insufficient free disk: need %s MiB and %s%% free; no job steps were started.' % (self.min_free // MIB, self.min_percent))
            return self.report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('initialize', 'pre', 'post', 'idle', 'plan', 'status'))
    args = parser.parse_args()
    policy = Maintenance(os.environ['RUNNER_DIR'], apply=args.action not in ('plan', 'status'))
    if args.action == 'status':
        policy.validate()
        print(json.dumps({'cacheMiB': round(policy.dependency_bytes() / MIB, 1), 'diskOK': policy.disk_ok(), 'workerActive': policy.worker_active()}))
    else:
        print(json.dumps(policy.execute(args.action)))


if __name__ == '__main__':
    try:
        main()
    except Exception as exc:
        print('Runner maintenance: ' + str(exc), file=sys.stderr)
        sys.exit(1)
