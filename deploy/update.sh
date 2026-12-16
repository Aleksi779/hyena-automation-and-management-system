#!/bin/bash
set -euo pipefail
umask 022
root=/opt/hyena-bot
domain=hyena-bot.swedencentral.cloudapp.azure.com
stage=$PWD
[[ "$stage" =~ ^/home/hyenaadmin/\.hyena-upload-[a-f0-9]{32}$ ]] || exit 2
exec 9>/run/lock/hyena-bot-deploy.lock
flock -n 9 || { echo "A deployment is already running."; exit 1; }
previous=$(readlink -f "$root/current" || true)
release=$(mktemp -d "$root/releases/$(date -u +%Y%m%dT%H%M%SZ)-XXXXXXXX")
chgrp hyenabot "$release"
chmod 750 "$release"
tar -xzf code.tar.gz --no-same-owner -C "$release"
cd "$release"
sed -i 's/\r$//' requirements.txt deploy/*.sh deploy/*.conf deploy/*.service
if [ -s "$stage/.env" ]; then
    install -m 640 -g hyenabot "$stage/.env" .env
else
    install -m 640 -g hyenabot "$previous/.env" .env
fi
bash deploy/dependencies.sh

# Use the service account for validation. Importing main does not start polling.
runuser -u hyenabot -- env BOT_DATA_DIR=/var/lib/hyena-bot PLAYWRIGHT_BROWSERS_PATH="$root/browsers" venv/bin/python -B - <<'PY'
import main
from playwright.sync_api import sync_playwright
assert main.APP_SECRET and main.PAGE_ACCESS_TOKEN and main.VERIFY_TOKEN
assert main.TELEGRAM_BOT_TOKEN and main.TELEGRAM_CHAT_ID
assert main.health() == {"status": "ok"}
with sync_playwright() as pw:
    browser = pw.chromium.launch(headless=True)
    browser.close()
print("Import and Chromium startup passed.")
PY

nginx_site=/etc/nginx/sites-available/hyena-bot
auth=/etc/nginx/hyena-bot.htpasswd
unit=/etc/systemd/system/hyena-bot.service
cp -p "$nginx_site" "$stage/old-site"
if [ -f "$unit" ]; then cp -p "$unit" "$stage/old-unit"; fi
if [ -f "$auth" ]; then cp -p "$auth" "$stage/old-auth"; fi

switch_to() {
    ln -sfn "$1" "$root/current.next"
    mv -Tf "$root/current.next" "$root/current"
}
rollback() {
    code=$?
    trap - ERR
    set +e
    cp -p "$stage/old-site" "$nginx_site"
    if [ -f "$stage/old-auth" ]; then cp -p "$stage/old-auth" "$auth"; fi
    if [ -f "$stage/old-unit" ] && [ -d "$previous" ]; then
        cp -p "$stage/old-unit" "$unit"
        switch_to "$previous"
        systemctl daemon-reload
        systemctl restart hyena-bot
        echo "Restored previous release."
    else
        systemctl disable --now hyena-bot 2>/dev/null
    fi
    nginx -t && systemctl reload nginx
    exit "$code"
}
trap rollback ERR
install -m 644 deploy/hyena-bot.conf "$nginx_site"
nginx -t
install -m 644 deploy/hyena-bot.service "$unit"
switch_to "$release"
systemctl daemon-reload
systemctl enable hyena-bot
systemctl restart hyena-bot
healthy=false
for attempt in {1..30}; do
    if curl --max-time 3 -fs http://127.0.0.1:8000/ | grep -q '"status":"ok"'; then
        healthy=true
        break
    fi
    sleep 1
done
test "$healthy" = true
systemctl reload nginx
sleep 1
probe() {
    curl -sS --max-time 10 --resolve "$domain:443:127.0.0.1" -o /dev/null -w '%{http_code}' "https://$domain$1"
}
test "$(probe /health)" = 200
test "$(probe /)" = 200
test "$(probe /test/private)" = 200
test "$(probe /dashboard)" = 200
test "$(probe /demo/dashboard)" = 302
test "$(probe /dashboard/private)" = 308
test "$(probe /dashboard/api/orders)" = 200
test "$(probe /webhook)" = 403
test "$(probe /admin/reset)" = 404
rm -f "$auth"
trap - ERR
if [ -d "$previous" ] && [ "$previous" != "$release" ]; then ln -sfn "$previous" "$root/previous"; fi
# Only remove older release directories created here, preserving the previous working copy.
for dir in "$root"/releases/20??????T??????Z-????????; do
    [ -d "$dir" ] && [ ! -L "$dir" ] || continue
    if [ "$dir" != "$release" ] && [ "$dir" != "$previous" ]; then rm -rf -- "$dir"; fi
done
echo "Hyena is healthy. Active release: $(basename "$release")"
