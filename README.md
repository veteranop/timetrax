# TimeTrax

[![tests](https://github.com/veteranop/timetrax/actions/workflows/tests.yml/badge.svg)](https://github.com/veteranop/timetrax/actions/workflows/tests.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

A self-hosted ticket + time-tracking web app, built on Django. Create a ticket,
log work notes with hours as you go, close it out, and hours auto-sum into
billable time per client. Includes Stripe integration for turning logged hours
into draft invoices, plus an n8n hook for AI-assisted ticket triage.

> Screenshots below use seeded demo data — no real client info.

| | |
|---|---|
| ![Ticket list](docs/screenshots/dashboard.png) | ![Ticket detail](docs/screenshots/ticket-detail.png) |
| ![Login](docs/screenshots/login.png) | ![Billing](docs/screenshots/billing.png) |
| ![Client portal preview](docs/screenshots/portal-home.png) | ![Patch approval preview (phone)](docs/screenshots/portal-approval.png) |

## Features

- Tickets (`Item`) with priority, status, assignee, and a merged activity
  timeline of comments + work notes
- `WorkNote` hour logging that sums to total billable time on close
- Per-client billing mode (`contract`/`retainer` vs `hourly`)
- Stripe billing: draft invoices generated from unbilled hourly work, reviewed
  before sending — never auto-sent
- REST API (Bearer token auth) for external tools/automation to read/create
  tickets and post comments
- n8n integration: new tickets fire a webhook for AI triage (classification,
  priority, suggested action) — see [n8n integration](#n8n-integration) below
- Password recovery: "Forgot password?" emails a one-time reset link (by email or
  username, 1h, single use) plus `manage.py password_reset_link <username>` as the
  admin break-glass
- `scripts/tt` — CLI for querying/managing tickets without the web server
- Django admin with a full activity timeline

## Built for agentic work

TimeTrax is designed to be driven by an agent as easily as by a human at the
keyboard — it isn't tied to any one automation stack.

- **REST API** (`/api/tickets/`, Bearer token auth) — list/create/update
  tickets, close/reopen, reassign, and post comments. Anything a human can
  do from the ticket detail page, an agent can do over plain HTTP/JSON.
- **`Comment.source`** — every comment is tagged `human`, `system`, or
  `hermes` (API-posted comments default to `hermes`), so the activity
  timeline always shows whether an entry came from a person or an agent.
- **`tt` CLI** — the same operations from a terminal (`tt work <id> <hours>
  "..."`, `tt comment <id> "..."`) for agents that would rather shell out
  than make HTTP calls.
- **n8n triage webhook** (below) — new tickets are pushed out for AI
  classification automatically, no polling required.

None of this is coupled to a specific agent runner — it's been driven by a
home-lab ops agent (referred to as "Hermes" in the code/docs), and the same
Bearer-token REST API works just as well from an n8n workflow, an
OpenClaw-style agent loop, or any other automation that can send an HTTP
request.

## Access and tenants

Every page goes through one tenant boundary, `Item.objects.for_user(user)`:

| Role | Sees | Can |
|---|---|---|
| Operator (also staff/superuser) | everything | everything, including billing and the admin |
| Contractor | tickets assigned to them | log work, comment, close/reopen those tickets |
| Client | their own client's tickets only | open requests, reply, edit their own replies |

- Set a client user's **client** in the admin (Users → VeteranOp section). A client user
  with no client sees nothing.
- Clients don't see work notes, hours, billing mode, or agent/system comments.
- Anything outside a user's scope returns **404**, so ticket ids from other clients can't
  be confirmed to exist. `TenantIsolationTests` in `tickets/tests.py` enforces this.
- **Reports** (`/reports/`) follow the same scope: clients get their own ticket
  numbers without hours; the CSV download is generated on request and never stored.
- **Client service reports** (`/reports/service/`): a one-page monthly summary written
  for the client (requests received and resolved, typical time to resolve, what's still
  open). Client users get their own; operators pick a customer. "Save as PDF" uses the
  browser's print dialog, so nothing is generated or stored server-side. Hours appear
  only if enabled in Settings.
- **Settings** (`/settings/`) is superuser-only: organization name, support contact shown
  to clients, invoice net terms, default ticket priority. Secrets stay in the env file.
- The REST API key is an integration credential with full access; keep it to trusted
  automation.

## Deploying

Production runs on a small VPS reachable only over the existing WireGuard VPN, with
HTTPS from Caddy's internal CA, Postgres, and database backups managed from Settings.
See [docs/DEPLOY.md](docs/DEPLOY.md).

## Setup

```bash
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt

cp .env.example .env
# then edit .env: set DJANGO_SECRET_KEY, STRIPE_SECRET_KEY (test key), TIMETRAX_API_KEY

python manage.py migrate
python manage.py createsuperuser
python manage.py runserver 127.0.0.1:8000
```

Then visit `http://127.0.0.1:8000/`.

## Project layout

- `config/` — Django project settings, URL routing
- `tickets/` — the app: models, views, admin, billing, REST API, templates
- `scripts/tt` — standalone CLI (`tt list`, `tt show <id>`, `tt work <id> <hours> "..."`, etc.)
- `scripts/setup_n8n_triage.sh` — optional n8n workflow for AI-assisted ticket triage over the REST API

## Stripe billing

Requires a `STRIPE_SECRET_KEY` in `.env` (start with a `sk_test_...` key). The
`Billing` page gathers an hourly client's unbilled work notes for a month into
one **draft** Stripe invoice — nothing sends to a client without you reviewing
it in the Stripe dashboard first.

## REST API

Versioned JSON API at `/api/v1/` with Bearer-key auth, consistent list/error envelopes,
paging and filters. Full reference: [docs/API.md](docs/API.md); machine-readable:
[docs/openapi.json](docs/openapi.json) (also served at `/api/v1/openapi.json`). The API is
restricted to the staff VPN by both the reverse proxy and Django (`API_ALLOWED_NETWORKS`).
The original `/api/tickets/` endpoints still work but are deprecated.

## MCP server

[`mcp_server/`](mcp_server/README.md) exposes TimeTrax to AI agents as documented MCP tools
(list/get/create/update tickets, comments, work logs, clients, canned reports). It wraps the
REST API, runs over stdio next to the agent by default, and reaches TimeTrax only over the VPN.

## Canned reports

Six database-only reports (no AI): open ticket aging, stale tickets, high-priority tickets,
hours by customer, unbilled hourly work, hours by person. Each has a page under
`/reports/canned/<slug>/`, a CSV download, and an API endpoint.

## n8n integration

AI-powered ticket triage (classification, priority assessment, suggested first
action) runs in n8n and posts the result back as a ticket comment via the REST
API. Two wiring options:

- **Polling (default, and what the hosted instance uses).** The n8n workflow
  triggers on a schedule (every 3 min), calls
  `GET /api/v1/tickets/?updated_since=<cursor>` with the Bearer key, and triages
  tickets it has not seen yet. No inbound path to n8n is needed — traffic is
  outbound from n8n only.
- **Push webhook (legacy).** New tickets fire a webhook from `tickets/signals.py`
  (`post_save` on `Item`) to `N8N_TICKET_WEBHOOK`. **Empty/unset = disabled** (the
  default) — the hook is a no-op. Set it to a URL to re-enable the push path.

```bash
export TIMETRAX_API_KEY=your-key-here
./scripts/setup_n8n_triage.sh
cd scripts/n8n && docker compose up -d
```

Then set your model key in n8n's environment variables and activate the
"TimeTrax AI Ticket Triage" workflow; point the HTTP nodes at your TimeTrax URL
and the `TimeTrax API` header credential at `Authorization: Bearer <key>`.
