# Client portal

The client portal is the one part of TimeTrax that is reachable from the public internet.
Clients sign in with their email address and a 6-digit code we email them, then they can:

- see their own requests and reply to them
- open a new request
- print a monthly service report
- run the canned reports that make sense for a client (open requests by age, stale requests,
  high-priority requests), on screen or as CSV

Everything else — the staff app, admin, billing, settings, backups and the REST API — stays
on the WireGuard VPN, exactly as before.

## How it is fenced off

There are two independent walls. Either one alone keeps staff pages off the internet.

1. **Caddy.** The public site (`https://PORTAL_HOST`) is bound to the server's public address
   and answers only `/portal/…` and `/static/…`. Every other path gets a 404 from Caddy
   before Django sees it. Caddy also overwrites `Host` and `X-Forwarded-Host`, so a client
   can't pretend to be the VPN hostname.
2. **Django (`PortalHostGuard`).** On a portal hostname, any path outside `/portal/` and
   `/static/` returns 404, and a signed-in staff or contractor session is logged out on the
   spot. Portal pages refuse anyone who isn't an active client user tied to a client.

Inside the portal, every query goes through the same tenant filter as the staff app
(`Item.objects.for_user`). A request from another client is a 404, not a 403. Clients see
human replies only: work notes, hours, internal comments and agent (Hermes) comments are
never shown.

## Sign-in by emailed code

- Codes are 6 digits, valid for 10 minutes (`PORTAL_CODE_MINUTES`), single use.
- Asking for a new code cancels the old one.
- 5 wrong guesses burn the code (`PORTAL_CODE_ATTEMPTS`).
- At most 5 codes per email address and 20 per IP address per hour.
- Only a hash of the code is stored (HMAC keyed with `DJANGO_SECRET_KEY`).
- The page says the same thing whether or not the address is registered, so it can't be used
  to find out who our clients are. Staff addresses never get a code.
- Portal sessions last 14 days (`PORTAL_SESSION_DAYS`).

Every sign-in, failed code, code request, reply and new request writes an `AuditEvent`
(append-only; visible read-only in the admin under *Audit events*).

**Staff never sign in through the portal.** Staff use the VPN app with a password (and MFA
once it lands). Email-only login is for clients.

## Turning it on

### 1. DNS (your domain host)

Add one record where your domain's DNS is managed (for a domain hosted at Bluehost, that is
the DNS settings for the domain in the Bluehost control panel):

| Type | Host / name | Points to          | TTL     |
|------|-------------|--------------------|---------|
| A    | `portal`    | the VPS public IPv4 | 1 hour |

Leave your main site's records alone; this only adds the `portal.` subdomain. Check it has
spread before deploying:

```bash
getent ahostsv4 portal.example.com   # should print the VPS public address
```

### 2. Deploy with `PORTAL_HOST`

Run the normal deploy with one extra variable. It refuses to continue if the DNS record
doesn't point at this server yet.

```bash
sudo WG_ADDRESS=<vpn address> API_NETS="<admin peer>/32" \
     PORTAL_HOST=portal.example.com BRANCH=<branch> \
     bash deploy/deploy_timetrax.sh
```

This:

- adds the portal hostname to `ALLOWED_HOSTS` and sets `PORTAL_HOSTS` in `/opt/timetrax/.env`
- adds the public Caddy site (Let's Encrypt certificate, port 80 redirect, strict headers)
- opens 80/tcp and 443/tcp in ufw if ufw is active
- runs `caddy validate` before restarting Caddy

Ports 80 and 443 must also be open in any provider-side firewall. Port 80 is only used for
certificate renewal and the redirect.

To turn the portal off again, re-run the deploy without `PORTAL_HOST`; the public site and
the portal hostname are removed. The ufw rules for 80/443 stay; delete them by hand if
nothing else needs them.

### 3. Email

Codes go out through the configured email backend (`EMAIL_BACKEND` / Gmail API backend or
SMTP). Send a test before inviting anyone:

```bash
sudo -u timetrax bash -c 'cd /opt/timetrax && set -a && . .env && set +a && \
  DJANGO_SETTINGS_MODULE=config.settings_prod .venv/bin/python manage.py sendtestemail you@example.com'
```

### 4. Invite a client user

In the staff app's admin (`https://<vpn address>/admin/`), add a user:

- **Username:** anything unique
- **Email:** the address they will sign in with (one account per address)
- **Role:** Client
- **Client:** their organisation
- **Staff status / Superuser:** off
- **Password:** leave unusable — clients never have one

Then tell them to go to `https://portal.example.com` and enter their email.

To remove access, untick **Active** on the user. Existing sessions stop working on their
next request.

### 5. Link it from your website

Add a "Client portal" link that points to `https://portal.example.com/` in your site's
navigation (for a WordPress site, a custom link in the menu editor). Nothing else on the
website changes; the portal runs entirely on the TimeTrax server.

## Before real clients use it

- Ticket text can contain health information for medical clients. Confirm a signed BAA with
  the VPS provider (and the email provider) before medical clients use the portal.
- Make sure the server is enrolled in monitoring (Wazuh), and consider turning on a Caddy
  access log for the public site.
- Consider putting the public site behind a proxy with rate limiting (for example
  Cloudflare) if you see code-request abuse in the audit log.

## Not in this release

- Approving a patch batch from the portal (the approval page is a preview only).
- MFA for staff accounts.
- Per-site API keys for on-site machines.
