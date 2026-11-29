#!/usr/bin/env python3
"""Fail-closed idle check compatible with Docker versions requiring a PID column."""
import subprocess
import sys


def worker_active(container):
    result = subprocess.run(['docker', 'top', container, '-eo', 'pid,comm'], capture_output=True, text=True, timeout=30)
    if result.returncode:
        raise RuntimeError('Cannot inspect runner processes; maintenance was not started')
    lines = result.stdout.splitlines()
    if len(lines) < 2 or 'PID' not in lines[0].split():
        raise RuntimeError('Unexpected runner process listing; maintenance was not started')
    return any(line.split()[-1] == 'Runner.Worker' for line in lines[1:] if line.split())


if __name__ == '__main__':
    try:
        if worker_active(sys.argv[1]):
            raise RuntimeError('Runner has an active job; retry during an idle maintenance window')
    except Exception as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(1)
