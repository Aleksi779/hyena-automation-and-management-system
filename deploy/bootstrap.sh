#!/bin/bash
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive
domain=hyena-bot.swedencentral.cloudapp.azure.com
cloud-init status --wait >/dev/null || test "$?" = 2
apt-get -qq -o Acquire::Retries=3 update
apt-get -qq -o Acquire::Retries=3 install -y python3-venv nginx certbot apache2-utils curl ca-certificates fonts-dejavu-core fonts-noto-core >/dev/null

id hyenabot >/dev/null 2>&1 || useradd --system --home /var/lib/hyena-bot --shell /usr/sbin/nologin hyenabot
install -d -m 0750 -g hyenabot /opt/hyena-bot /opt/hyena-bot/releases /etc/hyena-bot
install -d -m 0700 -o hyenabot -g hyenabot /var/lib/hyena-bot
install -d -m 0755 /var/www/acme
if [ ! -e /etc/nginx/sites-available/hyena-bot ]; then
    cat >/etc/nginx/sites-available/hyena-bot <<EOF
server {
    listen 80;
    server_name $domain;
    location ^~ /.well-known/acme-challenge/ { root /var/www/acme; }
    location / { return 404; }
}
EOF
fi
ln -sfn /etc/nginx/sites-available/hyena-bot /etc/nginx/sites-enabled/hyena-bot
if [ -L /etc/nginx/sites-enabled/default ]; then unlink /etc/nginx/sites-enabled/default; fi
nginx -t
systemctl enable --now nginx
systemctl reload nginx
certbot certonly --non-interactive --webroot -w /var/www/acme -d "$domain" --agree-tos --register-unsafely-without-email --keep-until-expiring
printf '%s\n' '#!/bin/sh' 'nginx -t && systemctl reload nginx' >/etc/letsencrypt/renewal-hooks/deploy/hyena-nginx
chmod 0755 /etc/letsencrypt/renewal-hooks/deploy/hyena-nginx
systemctl enable --now certbot.timer
cat /etc/ssh/ssh_host_ed25519_key.pub
