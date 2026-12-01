#!/usr/bin/env bash
# Install Chromium for Playwright on a GitHub runner with bounded apt downloads.
set -euo pipefail

# The suites run headless. Hosted runners often already have every library
# Chromium needs; verify by launching the pinned browser before using apt.
timeout --signal=TERM --kill-after=10s 4m pnpm --dir frontend exec playwright install --only-shell chromium
if timeout --signal=TERM --kill-after=10s 30s pnpm --dir frontend exec node -e 'require("@playwright/test").chromium.launch().then(browser => browser.close()).catch(err => { console.error(err.message); process.exit(1); })'; then
    exit 0
fi

sudo python3 - <<'PY'
from pathlib import Path
mirrors = Path("/etc/apt/apt-mirrors.txt")
if mirrors.is_file():
    mirrors.write_text(
        "http://azure.archive.ubuntu.com/ubuntu/\tpriority:1\n"
        "http://archive.ubuntu.com/ubuntu/\tpriority:2\n"
        "http://security.ubuntu.com/ubuntu/\tpriority:3\n"
    )
Path("/etc/apt/apt.conf.d/99seekbell-ci-network").write_text(
    'Acquire::Retries "2";\n'
    'Acquire::http::Timeout "30";\n'
    'Acquire::https::Timeout "30";\n'
)
PY
timeout --signal=TERM --kill-after=10s 4m pnpm --dir frontend exec playwright install-deps chromium-headless-shell
