#!/bin/bash
set -euo pipefail
root=/opt/hyena-bot
export PLAYWRIGHT_BROWSERS_PATH="$root/browsers"
envdir="$root/env-$(sha256sum requirements.txt | cut -c1-16)"
if [ ! -f "$envdir/.ready" ]; then
    python3 -m venv "$envdir"
    "$envdir/bin/pip" --disable-pip-version-check install --no-cache-dir -q -r requirements.txt
    "$envdir/bin/pip" check
    export DEBIAN_FRONTEND=noninteractive
    apt-get -qq -o Acquire::Retries=3 install -y libatomic1 >/dev/null
    "$envdir/bin/python" -m playwright install-deps chromium >/dev/null
    "$envdir/bin/python" -m playwright install --only-shell chromium
    touch "$envdir/.ready"
fi
ln -sfn "$envdir" venv
