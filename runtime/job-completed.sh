#!/usr/bin/env bash
set -Eeuo pipefail
# Cleanup errors must not turn a successful test into a failed job.
timeout 90s sudo -n --preserve-env=RUNNER_DIR,RUNNER_NAME,CACHE_MAX_MB,MIN_FREE_MB,MIN_FREE_PERCENT,GITHUB_REPOSITORY,GITHUB_WORKSPACE,GITHUB_RUN_ID,GITHUB_JOB,GITHUB_RUN_ATTEMPT \
  python3 /opt/miraigrid/runtime/maintenance.py post || echo '::warning::Runner maintenance incomplete; inspect disk space before the next job.'
