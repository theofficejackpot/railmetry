#!/usr/bin/env bash
# One-time provisioning for a fresh Ubuntu 24.04 DigitalOcean droplet (~4 GB RAM).
# Run as root:  DOMAIN=example.com EMAIL=you@example.com DEPLOY_PUBKEY="ssh-ed25519 AAAA..." bash setup.sh
# Idempotent where practical. READ IT FIRST: it changes SSH, firewall and users.
set -euo pipefail
: "${DOMAIN:?set DOMAIN}"; : "${EMAIL:?set EMAIL (for the Lets Encrypt account)}"; : "${DEPLOY_PUBKEY:?set DEPLOY_PUBKEY (GitHub Actions deploy key, public half)}"
APP_USER=railmetry; APP_DIR=/srv/railmetry

# This script reconfigures SSH, the firewall and nginx. It is only for a new server dedicated to
# railmetry. To publish to a server that already hosts sites, use deploy/publish.sh instead.
others=""
for f in /etc/nginx/conf.d/*.conf /etc/nginx/sites-enabled/*; do
  [ -e "$f" ] || continue
  case ${f##*/} in default|railmetry|railmetry.conf) ;; *) others="$others $f" ;; esac
done
if [ -n "$others" ] && [ "${ALLOW_SHARED_SERVER:-}" != 1 ]; then
  echo "refusing to run: this server already has other nginx sites:" >&2
  echo "$others" >&2
  exit 1
fi
export DEBIAN_FRONTEND=noninteractive

echo "== base packages"
apt-get update -y && apt-get upgrade -y
apt-get install -y ufw fail2ban unattended-upgrades nginx certbot python3-certbot-nginx \
  postgresql postgresql-contrib postgresql-16-postgis-3 \
  r-base r-base-dev gdebi-core curl git rsync build-essential libpq-dev \
  libcurl4-openssl-dev libssl-dev libxml2-dev libudunits2-dev libgdal-dev

echo "== uv (python)"
curl -LsSf https://astral.sh/uv/install.sh | env UV_INSTALL_DIR=/usr/local/bin sh

echo "== quarto (pinned release, sha256 verified)"
QUARTO_VERSION=1.11.9
if ! command -v quarto >/dev/null; then
  [ "$(dpkg --print-architecture)" = amd64 ] || { echo "install quarto for $(dpkg --print-architecture) manually"; exit 1; }
  curl -fsSL -o /tmp/quarto.deb "https://github.com/quarto-dev/quarto-cli/releases/download/v${QUARTO_VERSION}/quarto-${QUARTO_VERSION}-linux-amd64.deb"
  # sha256 from the official release checksums file (quarto-1.11.9-checksums.txt); update with the version
  echo "64078d1623d9ab89da766591f3410a0756f3737a37efb0897c7e84b863bf092a  /tmp/quarto.deb" | sha256sum -c -
  dpkg -i /tmp/quarto.deb && rm -f /tmp/quarto.deb
fi

echo "== R packages used by site/ and the railmetry R package (system library)"
Rscript -e 'install.packages(c("DBI","RPostgres","dplyr","dbplyr","tidyr","ggplot2","scales","maps","knitr","rmarkdown","forecast","MASS","xgboost","testthat","jsonlite","sandwich"), repos="https://cloud.r-project.org", Ncpus=2)'

Rscript -e 'need <- c("DBI","RPostgres","dplyr","dbplyr","tidyr","ggplot2","scales","maps","knitr","rmarkdown","forecast","MASS","xgboost","testthat","jsonlite","sandwich"); miss <- setdiff(need, rownames(installed.packages())); if (length(miss)) { message("R packages failed to install: ", paste(miss, collapse=", ")); quit(status = 1) }'

echo "== app user + dirs"
id -u $APP_USER >/dev/null 2>&1 || adduser --disabled-password --gecos "" $APP_USER
install -d -o $APP_USER -g $APP_USER $APP_DIR $APP_DIR/site $APP_DIR/repo $APP_DIR/Rlib /var/backups/railmetry
# The repo is usually cloned as root (docs/DEPLOY.md); the deploy hook runs as $APP_USER.
chown -R $APP_USER:$APP_USER $APP_DIR/repo
install -d -m 700 -o $APP_USER -g $APP_USER /home/$APP_USER/.ssh
grep -qF "$DEPLOY_PUBKEY" /home/$APP_USER/.ssh/authorized_keys 2>/dev/null || \
  echo "restrict,command=\"/srv/railmetry/repo/deploy/deploy-hook.sh\" $DEPLOY_PUBKEY" >> /home/$APP_USER/.ssh/authorized_keys
chown $APP_USER:$APP_USER /home/$APP_USER/.ssh/authorized_keys; chmod 600 /home/$APP_USER/.ssh/authorized_keys

echo "== postgres: db + role (peer auth via the railmetry unix user; no network listener)"
[ "$(sudo -u postgres psql -tAc "SELECT 1 FROM pg_roles WHERE rolname='$APP_USER'")" = 1 ] || sudo -u postgres createuser "$APP_USER"
[ "$(sudo -u postgres psql -tAc "SELECT 1 FROM pg_database WHERE datname='railmetry'")" = 1 ] || sudo -u postgres createdb -O "$APP_USER" railmetry
sudo -u postgres psql -d railmetry -c "CREATE EXTENSION IF NOT EXISTS postgis;"
sed -i "s/^#\?listen_addresses.*/listen_addresses = ''/" /etc/postgresql/16/main/postgresql.conf   # unix socket only
systemctl restart postgresql

echo "== shiny server (open source)"
if ! command -v shiny-server >/dev/null; then
  Rscript -e 'install.packages(c("shiny","rmarkdown"), repos="https://cloud.r-project.org")'
  echo "!! Install the current shiny-server .deb from posit.co/download/shiny-server, then: systemctl enable --now shiny-server"
fi

echo "== firewall + ssh hardening"
ufw default deny incoming; ufw default allow outgoing
ufw allow 22/tcp; ufw allow 80/tcp; ufw allow 443/tcp
ufw --force enable
# Named 00-* on purpose: sshd keeps the FIRST value it reads, and Ubuntu cloud images ship
# 50-cloud-init.conf with PasswordAuthentication yes, so a 99-* file would lose.
cat >/etc/ssh/sshd_config.d/00-railmetry.conf <<'SSH'
PasswordAuthentication no
PermitRootLogin prohibit-password
KbdInteractiveAuthentication no
SSH
systemctl reload ssh
[ "$(sshd -T | awk '$1=="passwordauthentication"{print $2}')" = no ] || { echo "!! sshd still allows password login; fix before continuing"; exit 1; }
systemctl enable --now fail2ban unattended-upgrades

echo "== nginx + TLS"
install -m 644 "$(dirname "$0")/nginx/railmetry.conf" /etc/nginx/sites-available/railmetry.conf
sed -i "s/__DOMAIN__/$DOMAIN/g" /etc/nginx/sites-available/railmetry.conf
ln -sf /etc/nginx/sites-available/railmetry.conf /etc/nginx/sites-enabled/railmetry.conf
rm -f /etc/nginx/sites-enabled/default
nginx -t && systemctl reload nginx
certbot --nginx -d "$DOMAIN" -m "$EMAIL" --agree-tos --non-interactive --redirect

echo "== systemd units"
for u in railmetry-refresh.service railmetry-refresh.timer railmetry-backup.service railmetry-backup.timer railmetry-weather.service railmetry-weather.timer railmetry-notify@.service; do
  install -m 644 "$(dirname "$0")/systemd/$u" /etc/systemd/system/$u
done
systemctl daemon-reload
systemctl enable --now railmetry-refresh.timer railmetry-backup.timer railmetry-weather.timer

echo "== done. Next: add uptime monitor for https://$DOMAIN, then push to main to trigger the first deploy."
