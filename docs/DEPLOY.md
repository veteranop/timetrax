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

Then create your account (the command is printed at the end of the script) and sign in at
`https://<WG_ADDRESS>/`.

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

## 5. Updating

Re-run the script with the same variables (it pulls `BRANCH`, installs deps, migrates and
restarts), or by hand: `git pull`, `pip install -r requirements.txt`, `manage.py migrate`,
`collectstatic`, `systemctl restart timetrax`.
