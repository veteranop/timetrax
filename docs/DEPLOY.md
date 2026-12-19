# Deploying TimeTrax on the existing WireGuard VPN

TimeTrax runs on its own small VPS and is reachable **only** through the WireGuard hub you
already use for client sites. Nothing is exposed to the internet except SSH (restricted) and,
if the VPS ever needs it, its own WireGuard client traffic. There is no public website.

```
your PC (admin peer) ──┐                       ┌── client site SMTs (other peers)
                       ├── WireGuard hub ──────┤
TimeTrax VPS (peer) ───┘   forwards admin ↔    └── (no route to TimeTrax)
                           TimeTrax only
```

## 1. Join the VPS to the hub

On the TimeTrax VPS, create a WireGuard client config (`/etc/wireguard/wg0.conf`):

```ini
[Interface]
Address = <TIMETRAX_WG_IP>/32          # e.g. 10.88.0.10, pick a free address on the hub
PrivateKey = <generated on this VPS>   # wg genkey; never leaves the box

[Peer]
PublicKey = <hub public key>
Endpoint = <hub public address>:<port>
AllowedIPs = <admin peer IP>/32         # only your PC needs to reach TimeTrax
PersistentKeepalive = 25
```

On the hub, add the VPS as a peer with `AllowedIPs = <TIMETRAX_WG_IP>/32` (a /32, never a
range). Then the hub's firewall:

- **allow** admin peer → TimeTrax VPS on TCP 443
- **deny** TimeTrax VPS → client peers (TimeTrax never needs to reach client sites)
- **deny** client peers → TimeTrax VPS for now. When site automation (the VulnShield
  approver) starts pulling approvals from TimeTrax, open exactly that peer → TCP 443.

Bring it up and enable it at boot: `systemctl enable --now wg-quick@wg0`. Check from your PC
that you can `ping <TIMETRAX_WG_IP>`.

## 2. Run the deploy script

```bash
sudo WG_ADDRESS=10.88.0.10 API_NETS="10.88.0.2/32" bash deploy/deploy_timetrax.sh
```

| Variable | Meaning |
|---|---|
| `WG_ADDRESS` | The VPS's hub address. Caddy listens only here; the script stops if it isn't up. |
| `API_NETS` | Who may call `/api/` (your PC's hub address as a /32, plus any other admin peer). |
| `WG_IFACE` | WireGuard interface (default `wg0`); Caddy starts after it at boot. |
| `USE_POSTGRES` | `1` (default) installs Postgres; `0` keeps SQLite. |
| `BACKUP_ROOT` | Where backup locations live (default `/var/backups/timetrax`). |
| `BRANCH` | Branch to deploy (default `main`). |

It installs Caddy, Postgres, Python deps and `age`, generates the secrets in
`/opt/timetrax/.env` (mode 640, never in git), migrates, and starts:

- `timetrax.service`: gunicorn on 127.0.0.1:8000
- Caddy on `https://<WG_ADDRESS>` with **HTTPS from Caddy's internal certificate
  authority** (`tls internal`). HTTPS matters: the login cookie is only sent over HTTPS.
- `timetrax-backup.timer`: installed but **not enabled** (step 4).

## 3. Trust the certificate

Caddy's root certificate is at
`/var/lib/caddy/.local/share/caddy/pki/authorities/local/root.crt`. Copy it to your PC and
add it to the trusted roots (Windows: `certmgr.msc` → Trusted Root Certification Authorities).
Point the MCP server at the same file with `TIMETRAX_CA_BUNDLE`.

Then sign in at `https://<WG_ADDRESS>/`. **If you're moving existing data (next section),
don't create an account yet**: your existing account comes across with the data. For a
fresh install, create one with the command printed at the end of the script.

## 3b. Move existing data from the old install (SQLite → Postgres)

Django stays the same; only the database underneath changes. The data moves with Django's
own export/import, which works across database types. TimeTrax stores no uploaded files,
so the database is everything.

**On the old machine (the current TimeTrax):**

1. Stop changes: stop the web server and pause anything that writes through the API
   (Hermes, n8n, scripts).
2. Bring it to the same code version as the server, so both have the same tables:
   `git pull` (same branch), `pip install -r requirements.txt`, `python manage.py migrate`.
3. Record what you have: `python manage.py db_counts > counts-before.txt`
4. Export:

   ```bash
   python manage.py dumpdata --natural-foreign --natural-primary \
     -e contenttypes -e auth.permission -e sessions -e admin.logentry \
     --indent 1 -o timetrax-export.json
   ```

   Use `-o`, not `>`: on Windows, PowerShell's `>` writes UTF-16 and the import will fail.
5. The file contains client data and password hashes. Copy it to the server over the VPN
   only (`scp timetrax-export.json <user>@<WG_ADDRESS>:/tmp/`).

**On the server:**

6. Import into the empty Postgres database the deploy script created. If the site has been
   opened at all (even the login page) it already created its single settings row, and
   `loaddata` will stop on that duplicate key \u2014 delete the row first:

   ```bash
   cd /opt/timetrax
   sudo -u timetrax bash -c 'set -a; . .env; set +a; export DJANGO_SETTINGS_MODULE=config.settings_prod
     .venv/bin/python manage.py shell -c "from tickets.models import SiteSettings; SiteSettings.objects.all().delete()"
     .venv/bin/python manage.py loaddata /tmp/timetrax-export.json
     .venv/bin/python manage.py db_counts' > /tmp/counts-after.txt
   ```

   Importing doesn't trigger the new-ticket webhook or create Stripe customers; those only
   fire for genuinely new records. Postgres id sequences are reset by the import, so new
   tickets continue numbering after the imported ones.
7. Compare `counts-before.txt` with `counts-after.txt`: every line (row count and id
   checksum) should match.
8. Sign in with your existing account and spot-check a few tickets, a client, and the
   billing page (Stripe customer and invoice ids come across unchanged).
9. Delete the export everywhere: `shred -u /tmp/timetrax-export.json` on the server, and
   delete it on the old machine.
10. Point Hermes, n8n and the MCP server at `https://<WG_ADDRESS>` (same API key if you
    copied it into the new `.env`, otherwise the new one).

**Rollback:** nothing on the old machine changed. Point the integrations back at it and
start its web server again. Keep it around (stopped) for a couple of weeks before deleting.

## 4. Backups

1. **Settings → Database backups**: turn on **Back up the database**, set how many to keep,
   save.
2. Add a location: a folder inside `BACKUP_ROOT` (e.g. `nightly`).
3. Press **Back up now** to test. The run shows under **Recent backups**.
4. Enable the nightly job: `sudo systemctl enable --now timetrax-backup.timer`
   (runs `manage.py backup_db` at 02:30; it fails loudly if backups are off or a location fails).
5. Set `BACKUP_AGE_RECIPIENT=age1...` in `.env` and `systemctl restart timetrax` to encrypt
   backups. Keep the matching private key off this server.

Files are named `timetrax-YYYYMMDD-HHMMSS.pgdump` (Postgres, restore with `pg_restore`) or
`.sqlite3`, plus `.age` when encrypted. Getting them off the server (rclone to Drive, etc.)
is up to the operator for now; Google Drive and OneDrive locations will be added to the
Settings page later.

### Restore (Postgres)

```bash
age --decrypt -i key.txt timetrax-….pgdump.age > restore.pgdump   # if encrypted
sudo systemctl stop timetrax
sudo -u postgres dropdb timetrax && sudo -u postgres createdb -O timetrax timetrax
sudo -u postgres pg_restore --no-owner --role=timetrax -d timetrax restore.pgdump
sudo systemctl start timetrax
```

## 5. Password recovery

**Self-service.** The sign-in page has a **Forgot password?** link. The user enters the
email address **or username** on their account and gets an email with a one-time link
(valid 24 hours) to choose a new password. Works for every active account, superusers
included.

Mail goes out over SMTP when `.env` has `EMAIL_HOST` set (plus `EMAIL_PORT`,
`EMAIL_HOST_USER`, `EMAIL_HOST_PASSWORD`, `EMAIL_USE_TLS`, `DEFAULT_FROM_EMAIL`); restart
`timetrax` after editing. **With no `EMAIL_HOST`, the reset email is printed to the
journal instead** (`journalctl -u timetrax -n 50` shows the link), so the flow still works
before an SMTP account exists.

**Admin break-glass (no email needed).** On the server, print a link and open it in a
browser on the VPN:

```bash
sudo -u timetrax bash -c 'set -a; . /opt/timetrax/.env; set +a;
  export DJANGO_SETTINGS_MODULE=config.settings_prod
  .venv/bin/python manage.py password_reset_link <username>'
```

The link opens the same set-password form; single-use, expires after 24 hours.
`manage.py changepassword <username>` also works.

## 6. Updating

Re-run the script with the same variables (it pulls `BRANCH`, installs deps, migrates and
restarts), or by hand: `git pull`, `pip install -r requirements.txt`, `manage.py migrate`,
`collectstatic`, `systemctl restart timetrax`.
