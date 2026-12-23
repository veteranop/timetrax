#!/usr/bin/env bash
# TimeTrax on Ubuntu (24.04 / 26.04): gunicorn + Caddy + Postgres + systemd, reachable only
# over the existing WireGuard VPN.
#
# Before running: join this server to the WireGuard hub as a peer (docs/DEPLOY.md) so it
# has its VPN address up. This script refuses to continue if that address isn't present.
#
# Run as:
#   sudo WG_ADDRESS=10.88.0.10 API_NETS="10.88.0.2/32" bash deploy/deploy_timetrax.sh
#
#   WG_ADDRESS   this server's address on the WireGuard hub (required). Caddy listens ONLY
#                here, with HTTPS from Caddy's own internal certificate authority.
#   API_NETS     space-separated CIDRs allowed to use /api/ (required): the admin peer(s),
#                e.g. your PC's WireGuard address as a /32. Not the whole hub subnet.
#   WG_IFACE     the WireGuard interface name (default wg0); Caddy waits for it at boot.
#   USE_POSTGRES 1 (default) installs Postgres and points TimeTrax at it; 0 keeps SQLite.
#   BACKUP_ROOT  where backup locations live (default /var/backups/timetrax).
#   REPO / BRANCH  what to deploy (default: github main).
#   PORTAL_HOST  optional public hostname for the client portal, e.g. portal.example.com.
#                Adds a second Caddy site on the server's PUBLIC address that serves only
#                /portal/ and /static/ (everything else 404s at Caddy), with a Let's Encrypt
#                certificate. Point the DNS A record at this server BEFORE running (docs/PORTAL.md).
#                If unset, a hostname already recorded in .env is carried forward; DISABLE_PORTAL=1
#                removes the public site.
#   PUBLIC_IP    the public address for PORTAL_HOST (default: source address of the default route).
set -euo pipefail

WG_ADDRESS="${WG_ADDRESS:?Set WG_ADDRESS to the WireGuard address of this server}"
API_NETS="${API_NETS:?Set API_NETS to the admin peer CIDR(s) allowed to use the API, e.g. 10.88.0.2/32}"
WG_IFACE="${WG_IFACE:-wg0}"
USE_POSTGRES="${USE_POSTGRES:-1}"
BACKUP_ROOT="${BACKUP_ROOT:-/var/backups/timetrax}"
REPO="${REPO:-https://github.com/veteranop/timetrax.git}"
BRANCH="${BRANCH:-main}"
PORTAL_HOST="${PORTAL_HOST:-}"
PUBLIC_IP="${PUBLIC_IP:-}"
APP_DIR=/opt/timetrax
APP_USER=timetrax

# A routine re-deploy must never silently take a live client portal offline. When PORTAL_HOST
# is not passed, carry the hostname already recorded in .env; removing the portal now needs
# DISABLE_PORTAL=1 (a deploy that shipped a normal code change used to strip the public site
# and PORTAL_HOSTS, so every client approval link stopped resolving).
DISABLE_PORTAL="${DISABLE_PORTAL:-0}"
if [ -z "$PORTAL_HOST" ] && [ "$DISABLE_PORTAL" != "1" ] && [ -f "$APP_DIR/.env" ]; then
  PORTAL_HOST=$(grep '^PORTAL_HOSTS=' "$APP_DIR/.env" 2>/dev/null | head -1 | cut -d= -f2- | tr -d '"' | cut -d, -f1 | tr -d ' ')
fi

# set_env KEY VALUE: add or replace one line in the .env (the file is only created once).
set_env() {
  if grep -q "^$1=" "$ENV_FILE"; then
    sed -i "s|^$1=.*|$1=$2|" "$ENV_FILE"
  else
    echo "$1=$2" >> "$ENV_FILE"
  fi
}

echo "==> Preflight"
if ! grep -qx "$WG_ADDRESS" < <(ip -o addr show | awk '{print $4}' | cut -d/ -f1); then
  echo "ERROR: $WG_ADDRESS isn't on any interface. Join this server to the WireGuard hub first (docs/DEPLOY.md)." >&2
  exit 1
fi
if [ -n "$PORTAL_HOST" ]; then
  [ -n "$PUBLIC_IP" ] || PUBLIC_IP=$(ip -4 route get 1.1.1.1 | awk '{for(i=1;i<NF;i++) if($i=="src") print $(i+1)}')
  if [ -z "$PUBLIC_IP" ] || [ "$PUBLIC_IP" = "$WG_ADDRESS" ]; then
    echo "ERROR: couldn't work out the public address for $PORTAL_HOST; set PUBLIC_IP." >&2
    exit 1
  fi
  RESOLVED=$(getent ahostsv4 "$PORTAL_HOST" | awk 'NR==1{print $1}')
  if [ "$RESOLVED" != "$PUBLIC_IP" ]; then
    echo "ERROR: $PORTAL_HOST resolves to '${RESOLVED:-nothing}', not $PUBLIC_IP. Add the DNS A record first (docs/PORTAL.md)." >&2
    exit 1
  fi
fi

echo "==> System packages"
apt-get update -qq
apt-get install -y -qq git python3-venv python3-pip curl age debian-keyring debian-archive-keyring apt-transport-https
[ "$USE_POSTGRES" = "1" ] && apt-get install -y -qq postgresql postgresql-client

echo "==> Caddy (official repo)"
if ! command -v caddy >/dev/null; then
  curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' | gpg --dearmor -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
  curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt' > /etc/apt/sources.list.d/caddy-stable.list
  apt-get update -qq && apt-get install -y -qq caddy
fi

echo "==> App user + checkout ($BRANCH)"
id -u $APP_USER >/dev/null 2>&1 || useradd --system --home $APP_DIR --shell /usr/sbin/nologin $APP_USER
if [ ! -d $APP_DIR/.git ]; then
  git clone -q --branch "$BRANCH" "$REPO" $APP_DIR
else
  # root owns this shell but $APP_DIR belongs to $APP_USER (git "dubious ownership"); and a
  # failed fetch must stop the deploy rather than silently ship the old checkout.
  git config --global --add safe.directory "$APP_DIR"
  git -C $APP_DIR fetch -q origin "$BRANCH"
  git -C $APP_DIR checkout -q "$BRANCH"
  git -C $APP_DIR reset -q --hard "origin/$BRANCH"
fi

echo "==> Python env"
python3 -m venv $APP_DIR/.venv
$APP_DIR/.venv/bin/pip install -q --upgrade pip
$APP_DIR/.venv/bin/pip install -q -r $APP_DIR/requirements.txt gunicorn

echo "==> Backup root"
install -d -m 700 -o $APP_USER -g $APP_USER "$BACKUP_ROOT"

ENV_FILE=$APP_DIR/.env
if [ ! -f $ENV_FILE ]; then
  echo "==> .env (secrets generated here; fill in Stripe/age keys afterwards)"
  # shell-safe: the Django get_random_secret_key charset (!@#$%^&*()...) breaks sourcing of this .env
  SECRET=$($APP_DIR/.venv/bin/python -c "import secrets; print(secrets.token_urlsafe(64))")
  APIKEY=$(openssl rand -hex 32)
  DBPASS=$(openssl rand -hex 24)
  cat > $ENV_FILE <<ENV
DJANGO_SECRET_KEY=$SECRET
DJANGO_DEBUG=0
ALLOWED_HOSTS=$WG_ADDRESS
API_ALLOWED_NETWORKS=$(echo "$API_NETS 127.0.0.1/32" | tr ' ' ',')
TIMETRAX_API_KEY=$APIKEY
STRIPE_SECRET_KEY=sk_test_REPLACE_ME
INVOICE_DAYS_UNTIL_DUE=14
# Triage runs in n8n by POLLING /api/v1/tickets/?updated_since=... — leave empty
# to disable the post_save push webhook (empty = no-op).
N8N_TICKET_WEBHOOK=
BACKUP_ROOT=$BACKUP_ROOT
# age public key (age1...) to encrypt backups; the private key never goes on this server.
BACKUP_AGE_RECIPIENT=
# Password-recovery email. Leave EMAIL_HOST empty to print reset links to the journal;
# for real delivery use SMTP (e.g. Workspace smtp.gmail.com:587 + an app password).
EMAIL_HOST=
EMAIL_PORT=587
EMAIL_HOST_USER=
EMAIL_HOST_PASSWORD=
EMAIL_USE_TLS=1
DEFAULT_FROM_EMAIL=timetrax@veteranop.com
# Self-service reset email for superusers (1=allowed). Set 0 once MFA exists;
# password_reset_link remains the break-glass path.
ALLOW_SUPERUSER_EMAIL_RESET=1
ENV
  if [ "$USE_POSTGRES" = "1" ]; then
    cat >> $ENV_FILE <<ENV
POSTGRES_DB=timetrax
POSTGRES_USER=timetrax
POSTGRES_PASSWORD=$DBPASS
POSTGRES_HOST=127.0.0.1
ENV
  fi
fi
if [ -n "$PORTAL_HOST" ]; then
  echo "==> Client portal settings ($PORTAL_HOST)"
  set_env ALLOWED_HOSTS "$WG_ADDRESS,$PORTAL_HOST"
  set_env PORTAL_HOSTS "$PORTAL_HOST"
else
  set_env ALLOWED_HOSTS "$WG_ADDRESS"
  set_env PORTAL_HOSTS ""
fi
chown root:$APP_USER $ENV_FILE
chmod 640 $ENV_FILE

if [ "$USE_POSTGRES" = "1" ]; then
  echo "==> Postgres database"
  DBPASS=$(grep '^POSTGRES_PASSWORD=' $ENV_FILE | cut -d= -f2-)
  if [ "$(sudo -u postgres psql -qtAc "SELECT 1 FROM pg_roles WHERE rolname='timetrax'")" != "1" ]; then
    sudo -u postgres psql -qc "CREATE ROLE timetrax LOGIN PASSWORD '$DBPASS'"
  fi
  if [ "$(sudo -u postgres psql -qtAc "SELECT 1 FROM pg_database WHERE datname='timetrax'")" != "1" ]; then
    sudo -u postgres createdb -O timetrax timetrax
  fi
fi

echo "==> Migrate + static"
cd $APP_DIR
set -a
# shellcheck disable=SC1090
. "$ENV_FILE"
set +a
export DJANGO_SETTINGS_MODULE=config.settings_prod
.venv/bin/python manage.py migrate --noinput
.venv/bin/python manage.py collectstatic --noinput
chown -R $APP_USER:$APP_USER $APP_DIR
chown root:$APP_USER $ENV_FILE

echo "==> systemd: gunicorn"
cat > /etc/systemd/system/timetrax.service <<UNIT
[Unit]
Description=TimeTrax (gunicorn)
After=network.target postgresql.service

[Service]
User=$APP_USER
Group=$APP_USER
WorkingDirectory=$APP_DIR
EnvironmentFile=$ENV_FILE
Environment=DJANGO_SETTINGS_MODULE=config.settings_prod
ExecStart=$APP_DIR/.venv/bin/gunicorn config.wsgi:application --bind 127.0.0.1:8000 --workers 2 --timeout 120
Restart=always
RestartSec=3
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ReadWritePaths=$APP_DIR $BACKUP_ROOT
ProtectHome=true

[Install]
WantedBy=multi-user.target
UNIT

echo "==> systemd: nightly backup timer (installed, NOT enabled)"
cat > /etc/systemd/system/timetrax-backup.service <<UNIT
[Unit]
Description=TimeTrax database backup
After=postgresql.service

[Service]
Type=oneshot
User=$APP_USER
Group=$APP_USER
WorkingDirectory=$APP_DIR
EnvironmentFile=$ENV_FILE
Environment=DJANGO_SETTINGS_MODULE=config.settings_prod
ExecStart=$APP_DIR/.venv/bin/python manage.py backup_db
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ReadWritePaths=$BACKUP_ROOT
ProtectHome=true
UNIT
cat > /etc/systemd/system/timetrax-backup.timer <<UNIT
[Unit]
Description=Nightly TimeTrax database backup

[Timer]
OnCalendar=*-*-* 02:30:00
Persistent=true

[Install]
WantedBy=timers.target
UNIT
systemctl daemon-reload
systemctl enable timetrax
# RESTART, not `enable --now`: on a re-deploy the unit is already active, so `--now`
# starts nothing and gunicorn keeps serving the previous commit (code + cached templates).
systemctl restart timetrax

echo "==> Caddy: HTTPS on the WireGuard address only"
cat > /etc/caddy/Caddyfile <<CADDY
{
    auto_https disable_redirects
}

https://$WG_ADDRESS {
    bind $WG_ADDRESS
    tls internal
    encode gzip

    # REST API only from the admin peer(s); everyone else gets a 404 (Django enforces it too).
    @api_outside {
        path /api/*
        not remote_ip $API_NETS 127.0.0.1/32
    }
    respond @api_outside 404

    handle_path /static/* {
        root * $APP_DIR/staticfiles
        file_server
    }
    reverse_proxy 127.0.0.1:8000
    header {
        Strict-Transport-Security "max-age=31536000"
        X-Content-Type-Options nosniff
        X-Frame-Options DENY
        Referrer-Policy strict-origin-when-cross-origin
    }
}
CADDY

if [ -n "$PORTAL_HOST" ]; then
  echo "==> Caddy: public client portal at https://$PORTAL_HOST (portal pages only)"
  cat >> /etc/caddy/Caddyfile <<CADDY

# Plain HTTP on the public address: ACME challenges, then a redirect to HTTPS.
http://$PORTAL_HOST {
    bind $PUBLIC_IP
    redir https://{host}{uri} permanent
}

https://$PORTAL_HOST {
    bind $PUBLIC_IP
    encode gzip

    # Only the portal and its static files exist on the public side. Staff pages, admin,
    # the REST API, billing and settings stay VPN-only; Django's PortalHostGuard enforces
    # the same rule a second time.
    @blocked not path /portal /portal/* /static/* /
    respond @blocked 404

    redir / /portal/ 302

    handle_path /static/* {
        root * $APP_DIR/staticfiles
        file_server
    }
    reverse_proxy 127.0.0.1:8000 {
        # Never pass a client-supplied host through: the portal guard keys off this value.
        header_up Host {host}
        header_up X-Forwarded-Host {host}
    }
    header {
        Strict-Transport-Security "max-age=31536000"
        X-Content-Type-Options nosniff
        X-Frame-Options DENY
        Referrer-Policy strict-origin-when-cross-origin
        Content-Security-Policy "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; frame-ancestors 'none'; form-action 'self'"
        -Server
    }
}
CADDY
  if command -v ufw >/dev/null && grep -q "Status: active" < <(ufw status); then
    ufw allow 80/tcp comment "TimeTrax portal (ACME + redirect)"
    ufw allow 443/tcp comment "TimeTrax portal"
  fi
fi
caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile
# Caddy binds to the VPN address, so it must start after the tunnel is up.
install -d /etc/systemd/system/caddy.service.d
cat > /etc/systemd/system/caddy.service.d/wireguard.conf <<UNIT
[Unit]
Wants=wg-quick@$WG_IFACE.service
After=wg-quick@$WG_IFACE.service
UNIT
systemctl daemon-reload
usermod -aG $APP_USER caddy || true
chmod 750 $APP_DIR; chmod -R g+rX $APP_DIR/staticfiles
# RESTART, not reload: `usermod -aG` above only grants the new group to a fresh process, so a
# reload keeps Caddy's old groups and every /static/ request 403s (blank, unstyled login page).
systemctl restart caddy

ROOT_CRT=/var/lib/caddy/.local/share/caddy/pki/authorities/local/root.crt
echo
echo "Done. TimeTrax is at https://$WG_ADDRESS/ (VPN only)."
if [ -n "$PORTAL_HOST" ]; then
  echo "      Client portal: https://$PORTAL_HOST/portal/ (public; client accounts only)."
fi
echo "  1. Trust Caddy's root certificate on your PC (and give it to the MCP server):"
echo "       $ROOT_CRT"
echo "  2. sudo -u $APP_USER bash -c 'set -a; . $ENV_FILE; set +a; DJANGO_SETTINGS_MODULE=config.settings_prod $APP_DIR/.venv/bin/python $APP_DIR/manage.py createsuperuser'"
echo "  3. Settings > Database backups: turn on, add a location, then: systemctl enable --now timetrax-backup.timer"
echo "  4. Optional: set STRIPE_SECRET_KEY and BACKUP_AGE_RECIPIENT in $ENV_FILE, then systemctl restart timetrax"
echo "  Logs: journalctl -u timetrax -f   |   journalctl -u caddy -f"
