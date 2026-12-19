# TimeTrax REST API (v1)

The machine-readable description is [`docs/openapi.json`](openapi.json) (OpenAPI 3.1). The
running server also serves it at `GET /api/v1/openapi.json`. A test fails if the committed
file drifts from the code; regenerate it with `python manage.py export_openapi`.

## Basics

| | |
|---|---|
| Base path | `/api/v1/` |
| Auth | `Authorization: Bearer <TIMETRAX_API_KEY>` on every endpoint except `/api/v1/` and `/api/v1/openapi.json` |
| Access level | The key is an integration credential with **operator** access (all clients). Give it only to trusted automation. |
| Network | Only reachable from the networks in `API_ALLOWED_NETWORKS` (see [Network restriction](#network-restriction)) |
| Format | JSON request and response bodies; `Content-Type: application/json` |
| Times | ISO 8601 with offset, e.g. `2026-12-19T09:04:00-07:00` |
| Priorities | `H`, `M`, `L` |
| Hours | Decimal strings in responses (`"0.75"`); numbers in requests (`0.75`) |

### Response shapes

Lists:

```json
{ "data": [ ... ], "meta": { "total": 42, "limit": 50, "offset": 0 } }
```

Paging: `?limit=` (1–200, default 50) and `?offset=`.

Single objects: `{ "data": { ... } }`

Errors (always this shape, with a matching status code):

```json
{ "error": { "code": "validation_error", "message": "Fix the listed fields.",
             "fields": { "title": "Required." } } }
```

| Status | `code` | When |
|---|---|---|
| 400 | `invalid_json`, `invalid_parameter`, `validation_error` | Bad body, query parameter or field |
| 401 | `unauthorized` | Missing or wrong key |
| 404 | `not_found` | No such object (also returned for requests from outside the allowed networks) |
| 405 | `method_not_allowed` | Wrong HTTP method; see the `Allow` header |

## Endpoints

| Method | Path | What it does |
|---|---|---|
| GET | `/tickets/` | List tickets, most recently updated first. Filters: `status`, `priority`, `client_id`, `assignee` (username), `q` (searches title/description, or matches a ticket number exactly), `updated_since` |
| POST | `/tickets/` | Create a ticket. Required: `title`, `client_id`. Optional: `description`, `priority` (default `M`), `assignee`, `created_by` |
| GET | `/tickets/{id}/` | One ticket |
| PATCH | `/tickets/{id}/` | Change `title`, `description`, `priority`, `assignee`, or `status` (`closed` closes, `open` reopens). Other fields are rejected |
| GET | `/tickets/{id}/comments/` | Comments, oldest first |
| POST | `/tickets/{id}/comments/` | Add a comment. Required: `body`. Optional: `source` (`hermes` default, `human`, `system`), `author` |
| GET | `/tickets/{id}/worklog/` | Work notes with hours, oldest first |
| POST | `/tickets/{id}/worklog/` | Log work. Required: `hours` (0–24). Optional: `body`, `author` |
| GET | `/clients/` | Clients |
| GET | `/clients/{id}/` | One client |
| GET | `/reports/` | Canned reports and their parameters |
| GET | `/reports/{slug}/` | Run a canned report; parameters go in the query string |

`{id}` is the numeric id, not the `H2635301`-style ticket number. To find a ticket by
number: `GET /api/v1/tickets/?q=H2635301`.

### Examples

```bash
TT=https://10.88.0.10; KEY=...   # TimeTrax's address on the WireGuard hub

# open high-priority tickets
curl -s -H "Authorization: Bearer $KEY" "$TT/api/v1/tickets/?status=open&priority=H"

# create a ticket
curl -s -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"client_id": 3, "title": "Replace UPS battery", "priority": "M"}' "$TT/api/v1/tickets/"

# log 45 minutes
curl -s -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"hours": 0.75, "body": "Swapped battery, ran self-test", "author": "mark"}' \
  "$TT/api/v1/tickets/12/worklog/"

# close it
curl -s -X PATCH -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"status": "closed"}' "$TT/api/v1/tickets/12/"

# stale tickets, no update in 30 days
curl -s -H "Authorization: Bearer $KEY" "$TT/api/v1/reports/stale/?days=30"
```

## Canned reports

Database-only, no AI involved. The same definitions back the web pages
(`/reports/canned/<slug>/`), their CSV downloads and this API, so they always agree.

| Slug | Report | Parameters |
|---|---|---|
| `open-aging` | Every open ticket with days open and an age band | none |
| `stale` | Open tickets with no update for N days | `days` (default 14) |
| `high-priority` | High-priority tickets opened in the last N days, with hours to close | `days` (default 90) |
| `hours-by-client` | Hours per customer per month, with billable amounts | `months` (default 6, max 24) |
| `unbilled` | Hourly work not yet on an invoice, with amounts | none |
| `hours-by-person` | Hours per person per month | `months` (default 3, max 24) |

Result: `{"data": {"slug", "title", "params", "columns": [...], "rows": [[...], ...], "generated_at"}}`.

In the web UI, client users only see `open-aging`, `stale` and `high-priority`, limited to
their own tickets. Through the API (operator key) all reports cover all clients.

## Network restriction

The API should only be reachable from the staff WireGuard VPN. Two layers enforce that:

1. **Reverse proxy.** `deploy/deploy_timetrax.sh` binds Caddy to the server's WireGuard
   address only, and returns 404 for `/api/*` unless the caller is in `API_NETS` (the admin
   peer address(es) you pass in, e.g. `10.88.0.2/32`).
2. **Django.** `tickets.middleware.ApiNetworkGuard` returns 404 for `/api/` requests from
   outside `API_ALLOWED_NETWORKS`, even if the proxy rule is missing. In production
   (`config.settings_prod`) it fails closed to loopback unless the env file names the
   allowed peers (the deploy script does); in development it's off unless you set it. It only believes `X-Forwarded-For` from `TRUSTED_PROXIES`
   (default loopback), so a remote caller can't spoof its address with the header.

On top of that, the whole site is only served on the WireGuard address (see
[DEPLOY.md](DEPLOY.md)). If the client portal is ever made public, these two layers keep the
API on the VPN anyway.

## Legacy endpoints (`/api/tickets/` etc.)

The original unversioned endpoints still work so existing n8n and Hermes integrations
don't break. Responses carry `Deprecation: true` and
`Link: </api/v1/>; rel="successor-version"`. Move integrations to `/api/v1/`; the legacy
routes will be removed in a later release. They're under the same network restriction.

## MCP server

Agents can use the API through the MCP server in [`mcp_server/`](../mcp_server/README.md),
which wraps these endpoints as documented tools.
