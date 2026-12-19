# TimeTrax roadmap — VPS hosting, client portal, and patch approvals

Status: **plan**. Nothing here is built yet. This document is the single source for the
work agreed on 2026-12-19, so it can be handed to a person or an agent one job at a time.

> This repo is public. Keep this file generic: no client names, IP addresses, hostnames,
> tunnel layouts or keys. Site-specific values live in private config, never here.

---

## 1. Where TimeTrax is going

Today TimeTrax runs on a workstation. Clients can't reach it, and it only works while
that machine is on. The target:

```
                  ┌────────────── TimeTrax VPS (TimeTrax only) ──────────────┐
 client browser ──┤ Caddy/nginx ─ gunicorn ─ Django ─ Postgres (localhost)  │
 (phase 3+)       │        ▲                                                │
                  │        │ WireGuard (staff only, phase 1-2)              │
 operator PC ─────┘        │                                                │
                  │  nightly: pg_dump ─ age(public key) ─ rclone ─ Drive    │
                  └──────────────────────────────────────────────────────────┘
        ▲ outbound only (pull approved work, push findings / tickets)
        │
 site automation (patch approver, scanners) — holds all client-network credentials,
 never runs on the TimeTrax VPS
```

Ground rules:

1. **The VPS runs TimeTrax and nothing else.** No VPN hub, no network controller, no SIEM
   manager, no AI models.
2. **The VPS holds no client-network credentials.** Automation that can touch client
   machines pulls work from TimeTrax over the API. A breached portal leaks tickets, not
   a route into client networks.
3. **Reports are never stored on the VPS.** Generated on demand, streamed, deleted.
4. **Staff-only first.** Nothing faces clients until tenant isolation is tested (§4).

---

## 2. Phase 1 — move to the VPS (staff-only)

### Host

- Ubuntu **26.04 LTS** (supported to April 2031). Check `requirements.txt` against the
  system Python first (Django 6 needs Python ≥ 3.12); if anything breaks, install the
  needed Python next to the system one rather than forcing old packages.
- Size: 2 vCPU / 4 GB RAM / 40 GB NVMe is plenty for a small MSP. Disk fills first:
  rotate logs (14 days), alert at 75 % disk.
- Baseline: fully patched, `unattended-upgrades`, SSH key-only, `PermitRootLogin no`,
  `fail2ban`, firewall default-deny inbound.
- **Wazuh agent pinned to the manager's version** (`apt-mark hold wazuh-agent`). A fresh
  box pointed at the Wazuh repo can pull a newer major agent than the manager supports.
  After enrolment, confirm the agent's vulnerability inventory populates within a day
  (vulnerability feeds for a brand-new OS release can lag).
- FIM on `/etc`, the app directory and the env file.

### Network

- Phase 1–2: the web server binds **only** to a WireGuard address on the VPS. One peer:
  the operator's PC. This tunnel is independent of any client VPN hub.
- Public inbound: SSH (operator IPs only) and the WireGuard UDP port. Nothing else.

### App

- **Postgres** (listening on localhost) replaces SQLite. Dedicated DB user; credentials in
  the env file.
- gunicorn under systemd (see `deploy/deploy_timetrax.sh` — keep its hardening flags).
- Secrets only in a root-owned, mode-600 env file (`DJANGO_SECRET_KEY`, DB password, API
  keys, Stripe key). Never in the repo, logs, tickets or chat.
- `config/settings_prod.py`: add `DATABASES` from env, `SECURE_HSTS_SECONDS`,
  `SESSION_COOKIE_HTTPONLY`, `CSRF_COOKIE_HTTPONLY`, `X_FRAME_OPTIONS = "DENY"`.

### Cutover

1. Inventory: DB engine and size, media/attachments, env vars, crons, and **every API
   caller** (agents, scripts, n8n, other repos) and how each finds the URL + key.
2. Freeze writes on the old instance.
3. Migrate: `dumpdata` → `loaddata` (SQLite → Postgres); copy media.
4. Verify row counts per table and spot-check recent tickets.
5. Repoint every API caller. Rotate the API key if it was ever stored in plaintext.
6. End-to-end test via the API: create, comment, close, delete a test ticket.
7. Keep the old instance **read-only for 14 days** as a fallback.

Rollback: repoint callers to the old instance and unfreeze it.

---

## 3. Backups (Google Drive, BAA-covered Workspace)

| Piece | Where it runs | Notes |
|---|---|---|
| Nightly backup | systemd timer **on the VPS** | Runs even if the operator PC is off |
| Encryption | age, **public key only on the VPS** | A breached VPS can write backups, never read them |
| Upload | rclone → one shared-drive folder | Dedicated service account, **Contributor** (add, no delete). Verify a delete attempt fails |
| Freshness check | operator-side agent, daily | Last night's file exists and is > 0 bytes, else alert |
| Retention | operator-side agent | e.g. 30 nightly + 12 monthly, using a separate credential that may delete |
| Restore test | operator-side agent, monthly | Decrypt, restore into a scratch Postgres, row-count sanity check, destroy |

```bash
# nightly, on the VPS (sketch)
pg_dump -Fc timetrax | zstd | age -r "$AGE_RECIPIENT" > /tmp/tt-$(date +%F).dump.zst.age
rclone copy /tmp/tt-$(date +%F).dump.zst.age backups:TimeTrax-Backups/ && rm -f /tmp/tt-*.age
```

The VPS must **not** reuse the operator's broad Drive credential. One folder, one role.

### Reports

- Rendered into `/tmp` (tmpfs), delivered, deleted in a `finally`.
- The portal's "download report" **regenerates** from the database on click and streams
  it. Nothing accumulates on disk.
- If a client-facing archive is wanted, the operator-side agent copies each report into
  that client's Drive folder (separate from backups).

---

## 4. Phase 2 — client portal

### Gaps in the current code (must close before any client logs in)

- **No tenant scoping.** `ticket_list`, `ticket_detail` and friends return every client's
  data to any logged-in user. `User.Role.CLIENT` exists but nothing enforces it.
- **No user → client link.** Add `User.client = ForeignKey(Client, null=True)` (required
  when `role == client`).
- **One shared API key** for every caller, compared with `==`. Move to per-integration
  keys (hashed at rest, scoped, revocable) and compare with `hmac.compare_digest`.
- Billing, client sync and invoice views must be operator-only.

### Tenant isolation — the design

- Scope at the **model-manager level**, not view by view: a `for_user(user)` queryset on
  `Item`, `Comment`, `WorkNote`, `Invoice` and every new model, used by every view and
  API endpoint. Operators see all; clients see only `client == user.client`.
- Return **404, not 403**, for another tenant's object (don't confirm it exists).
- **Isolation test suite** (CI-blocking): log in as client A and try to read, comment on,
  approve or download every client-B object by ID, through both the UI and the API.
  Every attempt must fail.

### Login

- **OIDC via `django-allauth`**: clients sign in with their existing Microsoft 365 or
  Google account; magic-link email as the fallback.
- **MFA required for operators.** The Django admin is reachable only over the staff
  WireGuard tunnel.
- `django-axes` (or equivalent) against brute force.

### Roles

| Role | Can |
|---|---|
| Operator | everything |
| Contractor | assigned tickets only |
| Client user | view own tickets, create tickets, comment, download own reports |
| **Client approver** | the above, plus approve/decline patch batches for their client |

### Audit trail

Append-only `AuditEvent` table: who, when, IP, user agent, action (`view`, `download`,
`approve`, `decline`, `login`, `api_call`), object. Never updated or deleted by the app.
Shown on each ticket's timeline and exportable per client.

### HIPAA hygiene

- Vulnerability and patch data are not PHI, but clinic staff will eventually paste
  patient details into a ticket. Before go-live: confirm the VPS provider will sign a BAA,
  or add a visible "no patient information" notice plus a server-side filter for obvious
  identifiers, or host somewhere that signs a BAA.
- Backups go only to the BAA-covered Workspace, encrypted.

### Public exposure (end of phase 2)

Only after the isolation suite passes: Caddy with auto-TLS on a real hostname, a WAF or
Cloudflare in front, the security headers already in `deploy/deploy_timetrax.sh`.

---

## 5. Phase 3 — patch approvals (the button)

TimeTrax becomes the record of every patch authorization. The patch automation
(VulnShield's approver, which holds the site credentials) **pulls** approved work; nothing
is pushed to it.

### Flow

```
scan + vuln inventory ─▶ auto dry-run (read-only) ─▶ operator triage
   ─▶ TimeTrax PatchBatch + email with signed link ─▶ client approver: approve / decline
   ─▶ approver pulls signed decision ─▶ apply in window ─▶ re-scan + recount ─▶ close / reopen
```

### New models (sketch)

- `PatchBatch`: client, ticket, created_by, window_start/end, reboot_allowed, state
  (`pending`, `approved`, `declined`, `expired`, `applied`, `verified`, `failed`),
  `dry_run_sha256`, `expires_at`.
- `PatchItem`: batch, host label, role, package list (from the dry-run), reboot_required.
- `ApprovalDecision`: batch, decision, user, IP, user agent, timestamp, typed name,
  `signature` (Ed25519 over the canonical JSON of the decision), never edited.

### The link and the page

- Token: random, single-use, stored hashed, bound to one `PatchBatch`, expires (e.g. 7
  days). Clicking still requires login (OIDC or magic link) as a **client approver** for
  that client — the link alone is not authority.
- The page shows: hosts, exact package changes, window, reboot yes/no, what happens if
  declined. Approve requires typing the approver's name.
- On submit: write `ApprovalDecision`, sign it with TimeTrax's Ed25519 key, comment on the
  ticket in plain English, write an `AuditEvent`.

### Rules

- **Silence is never a yes.** Reminders at 48 h and 96 h; then the batch expires and stays
  open on the ticket.
- **Declined** → recorded as risk accepted, with who and when.
- **Bound to the dry-run.** The decision includes `dry_run_sha256`. The approver refuses to
  apply if a fresh dry-run no longer matches — the client approves exactly what they saw.
- **Window enforced on both sides.** TimeTrax won't release a decision outside its window;
  the approver re-checks.
- **Expedited path** for a known-exploited vulnerability on an internet-facing host: phone
  call, then the operator records the verbal approval on the batch (marked as such).
- **Pre-approved tiers** (optional, per SOW): routine workstation OS security updates in
  the maintenance window can be pre-authorized by the client; servers, clinical machines,
  reboots and line-of-business software always need a click.

### API for the approver (pull, outbound from the site)

| Method | Path | Purpose |
|---|---|---|
| `POST` | `/api/patch-batches/` | Automation submits a batch (hosts, packages, dry-run hash, window) |
| `GET` | `/api/patch-batches/?state=approved` | Approver polls for approved, in-window batches |
| `GET` | `/api/patch-batches/<id>/decision/` | Signed decision; approver verifies with TimeTrax's public key |
| `POST` | `/api/patch-batches/<id>/result/` | Apply / verify evidence posted back to the ticket |

Each integration gets its own scoped API key (§4). No API key can approve.

---

## 6. Phase 4 — client self-service

- Clients create tickets and comment from the portal.
- Report download (regenerated on demand, §3).
- Monthly posture summary per client (trend of open findings, patches applied, time to
  patch).

---

## 7. Order of work

| # | Job | Done when |
|---|---|---|
| 1 | VPS build + Postgres + WireGuard-only access | App reachable over the staff tunnel only |
| 2 | Backups + restore test | First nightly lands; restore test passes |
| 3 | Cutover from the workstation | All callers repointed; old instance read-only |
| 4 | Tenant scoping + isolation test suite | Suite passes in CI |
| 5 | OIDC login, roles, MFA, audit log | Client test user sees only their data |
| 6 | Public exposure (TLS, WAF) | External scan shows only 80/443 + WG + SSH (restricted) |
| 7 | PatchBatch + approval page + approver API | End-to-end dry-run → approve → apply on a lab host |
| 8 | Self-service tickets + reports | Client can open a ticket and pull a report |
| 9 | UI redesign | See below |

### UI redesign (separate track)

A professional, consistent interface across staff and client views: a design system
(type, colour, spacing, components), responsive layouts, a client dashboard, and an
approval page that is clear enough for a non-technical office manager to approve
confidently on a phone. Tracked separately; it should land before public exposure
(job 6) so clients' first impression is the new UI.
