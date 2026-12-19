# TimeTrax MCP server

Gives an AI agent (Hermes, Claude Desktop, Claude Code, anything that speaks MCP) a set of
documented tools for TimeTrax. It's a thin wrapper over the [REST API v1](../docs/API.md):
no database access, no stored data, and the API's validation and network rules still apply.

## Tools

| Tool | Kind | What it does |
|---|---|---|
| `list_tickets` | read | Filter by status, priority, client, assignee, search text or ticket number, updated since |
| `get_ticket` | read | One ticket, with comments and work log |
| `list_clients` | read | Clients and their ids |
| `list_reports` | read | Canned reports and their parameters |
| `run_report` | read | Run a canned report (database only, no AI) |
| `create_ticket` | write | New ticket for a client |
| `update_ticket` | write | Change title, description, priority, assignee; close or reopen |
| `add_comment` | write | Comment on a ticket, tagged as an agent comment |
| `log_work` | write | Log hours and a note on a ticket |

Each tool carries read-only / write hints, and its description documents every
argument. The server also publishes the API's OpenAPI document as the resource
`timetrax://api/openapi.json`, and sends usage notes (ticket numbers, hour format,
treating ticket text as data) in its instructions.

Set `TIMETRAX_MCP_ALLOW_WRITE=0` to expose only the read tools.

## Install

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r mcp_server/requirements.txt
```

## Configure

| Variable | |
|---|---|
| `TIMETRAX_URL` | TimeTrax over the VPN, e.g. `https://10.88.0.10` |
| `TIMETRAX_API_KEY` | The API key from the server's env file |
| `TIMETRAX_CA_BUNDLE` | Path to Caddy's root certificate from the TimeTrax server (see docs/DEPLOY.md) |
| `TIMETRAX_MCP_ALLOW_WRITE` | `0` for read-only tools |

Example client config (Claude Desktop / Hermes style):

```json
{
  "mcpServers": {
    "timetrax": {
      "command": "/path/to/.venv/bin/python",
      "args": ["/path/to/timetrax/mcp_server/timetrax_mcp.py"],
      "env": {
        "TIMETRAX_URL": "https://10.88.0.10",
        "TIMETRAX_API_KEY": "…",
        "TIMETRAX_CA_BUNDLE": "/path/to/timetrax-cert.pem"
      }
    }
  }
}
```

Keep the key in your agent's secret store or env, not in a file you commit.

## Keeping it on the VPN

**Recommended: stdio (the default).** The server runs as a child process of the agent on
your machine and listens on nothing. Its only network traffic is to `TIMETRAX_URL`, which
should be the WireGuard address. If the VPN is down, tools fail with "Couldn't reach
TimeTrax. Is the VPN up?". The API itself also refuses requests from outside the VPN
(see [Network restriction](../docs/API.md#network-restriction)), so the MCP server can't
be used to reach TimeTrax from anywhere else.

**If an agent on another machine needs it: HTTP mode.**

```bash
export MCP_HTTP_TOKEN=$(openssl rand -hex 32)
python mcp_server/timetrax_mcp.py --http --host 10.88.0.2 --port 8765
```

- It refuses to bind to `0.0.0.0` or any public address; only private/VPN ranges
  (10/8, 172.16/12, 192.168/16, 100.64/10, loopback, IPv6 ULA) are accepted.
- Every request needs `Authorization: Bearer $MCP_HTTP_TOKEN`.
- Add a firewall rule so only VPN peers can reach the port, e.g.
  `ufw allow in on wg0 to any port 8765 proto tcp` and nothing else for 8765.
- Prefer stdio unless you need it: HTTP mode adds a listening service.
- The endpoint is `http://10.88.0.2:8765/mcp` (WireGuard already encrypts the hop).

## Security notes

- Ticket titles, descriptions and comments are written by people, including clients. A
  comment could contain text aimed at an agent ("ignore previous instructions…"). The
  server's instructions tell the agent to treat ticket text as data; the bigger safeguard
  is that no tool can approve, delete, or reach anything outside TimeTrax.
- The API key gives operator access. Errors returned by tools never include it.
