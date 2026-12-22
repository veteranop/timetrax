"""OpenAPI 3.1 description of /api/v1/. Served at /api/v1/openapi.json and exported to
docs/openapi.json by `python manage.py export_openapi` (a test keeps the two in sync)."""

from . import canned
from .api_v1 import API_VERSION

_ERR = {"$ref": "#/components/responses/Error"}


def _list_of(ref):
    return {"type": "object", "properties": {
        "data": {"type": "array", "items": {"$ref": ref}},
        "meta": {"$ref": "#/components/schemas/PageMeta"}}}


def _one(ref):
    return {"type": "object", "properties": {"data": {"$ref": ref}}}


def _json(schema):
    return {"content": {"application/json": {"schema": schema}}}


PAGING = [
    {"name": "limit", "in": "query", "schema": {"type": "integer", "minimum": 1, "maximum": 200, "default": 50}},
    {"name": "offset", "in": "query", "schema": {"type": "integer", "minimum": 0, "default": 0}},
]
STATUSES = ["draft", "pending", "approved", "declined", "expired", "cancelled", "applied", "verified", "failed"]
TICKET_ID = {"name": "id", "in": "path", "required": True, "schema": {"type": "integer"}}


def spec():
    return {
        "openapi": "3.1.0",
        "info": {
            "title": "TimeTrax API",
            "version": API_VERSION,
            "description": (
                "Tickets, comments, work logs, clients, patch batches and canned reports. Authenticate with "
                "`Authorization: Bearer <TIMETRAX_API_KEY>`. The key acts with operator access. "
                "The API is meant to be reachable only from the admin VPN; see docs/API.md."
            ),
        },
        "servers": [{"url": "/api/v1"}],
        "security": [{"bearer": []}],
        "paths": {
            "/tickets/": {
                "get": {
                    "operationId": "listTickets", "summary": "List tickets, most recently updated first",
                    "parameters": [
                        {"name": "status", "in": "query", "schema": {"enum": ["open", "closed"]}},
                        {"name": "priority", "in": "query", "schema": {"enum": ["H", "M", "L"]}},
                        {"name": "client_id", "in": "query", "schema": {"type": "integer"}},
                        {"name": "assignee", "in": "query", "schema": {"type": "string"}, "description": "Username"},
                        {"name": "q", "in": "query", "schema": {"type": "string"},
                         "description": "Search title and description, or match a ticket number exactly"},
                        {"name": "updated_since", "in": "query", "schema": {"type": "string", "format": "date-time"}},
                        *PAGING,
                    ],
                    "responses": {"200": _json(_list_of("#/components/schemas/Ticket")), "400": _ERR, "401": _ERR},
                },
                "post": {
                    "operationId": "createTicket", "summary": "Create a ticket",
                    "requestBody": {"required": True, **_json({"$ref": "#/components/schemas/TicketCreate"})},
                    "responses": {"201": _json(_one("#/components/schemas/Ticket")), "400": _ERR, "401": _ERR},
                },
            },
            "/tickets/{id}/": {
                "parameters": [TICKET_ID],
                "get": {"operationId": "getTicket", "summary": "Get one ticket",
                        "responses": {"200": _json(_one("#/components/schemas/Ticket")), "401": _ERR, "404": _ERR}},
                "patch": {
                    "operationId": "updateTicket",
                    "summary": "Update title, description, priority, assignee, client, or open/close the ticket",
                    "requestBody": {"required": True, **_json({"$ref": "#/components/schemas/TicketUpdate"})},
                    "responses": {"200": _json(_one("#/components/schemas/Ticket")), "400": _ERR, "401": _ERR, "404": _ERR},
                },
            },
            "/tickets/{id}/comments/": {
                "parameters": [TICKET_ID],
                "get": {"operationId": "listComments", "summary": "Comments on a ticket, oldest first", "parameters": PAGING,
                        "responses": {"200": _json(_list_of("#/components/schemas/Comment")), "401": _ERR, "404": _ERR}},
                "post": {"operationId": "addComment", "summary": "Add a comment (no hours)",
                         "requestBody": {"required": True, **_json({"$ref": "#/components/schemas/CommentCreate"})},
                         "responses": {"201": _json(_one("#/components/schemas/Comment")), "400": _ERR, "401": _ERR, "404": _ERR}},
            },
            "/tickets/{id}/worklog/": {
                "parameters": [TICKET_ID],
                "get": {"operationId": "listWorklog", "summary": "Work notes with hours, oldest first", "parameters": PAGING,
                        "responses": {"200": _json(_list_of("#/components/schemas/WorkNote")), "401": _ERR, "404": _ERR}},
                "post": {"operationId": "logWork", "summary": "Log work and hours on a ticket",
                         "requestBody": {"required": True, **_json({"$ref": "#/components/schemas/WorkNoteCreate"})},
                         "responses": {"201": _json(_one("#/components/schemas/WorkNote")), "400": _ERR, "401": _ERR, "404": _ERR}},
            },
            "/clients/": {"get": {"operationId": "listClients", "summary": "List clients", "parameters": PAGING,
                                  "responses": {"200": _json(_list_of("#/components/schemas/Client")), "401": _ERR}}},
            "/clients/{id}/": {"parameters": [TICKET_ID],
                               "get": {"operationId": "getClient", "summary": "Get one client",
                                       "responses": {"200": _json(_one("#/components/schemas/Client")), "401": _ERR, "404": _ERR}}},
            "/patch-batches/": {
                "get": {"operationId": "listPatchBatches", "summary": "List patch batches, most recently updated first",
                        "parameters": [
                            {"name": "status", "in": "query", "schema": {"enum": STATUSES}},
                            {"name": "client_id", "in": "query", "schema": {"type": "integer"}},
                            {"name": "external_ref", "in": "query", "schema": {"type": "string"}},
                            {"name": "updated_since", "in": "query", "schema": {"type": "string", "format": "date-time"}},
                            *PAGING],
                        "responses": {"200": _json(_list_of("#/components/schemas/PatchBatch")), "400": _ERR, "401": _ERR}},
                "post": {"operationId": "createPatchBatch",
                         "summary": "Create a draft batch. It can be sent for approval here (POST /patch-batches/{id}/send/); the API can never approve or decline.",
                         "requestBody": {"required": True, **_json({"$ref": "#/components/schemas/PatchBatchCreate"})},
                         "responses": {"201": _json(_one("#/components/schemas/PatchBatch")), "400": _ERR, "401": _ERR}},
            },
            "/patch-batches/{id}/": {"parameters": [TICKET_ID],
                                     "get": {"operationId": "getPatchBatch", "summary": "Get one batch, including its approval state and hashes",
                                             "responses": {"200": _json(_one("#/components/schemas/PatchBatch")), "401": _ERR, "404": _ERR}}},
            "/patch-batches/{id}/result/": {"parameters": [TICKET_ID],
                "post": {"operationId": "reportPatchResult",
                         "summary": "Report the install result. Only for approved batches, and content_hash must equal approved_hash.",
                         "requestBody": {"required": True, **_json({"$ref": "#/components/schemas/PatchResult"})},
                         "responses": {"200": _json(_one("#/components/schemas/PatchBatch")), "401": _ERR, "404": _ERR, "409": _ERR}}},
            "/patch-batches/{id}/send/": {"parameters": [TICKET_ID],
                "post": {"operationId": "sendPatchBatch",
                         "summary": "Send a draft batch to the client's approvers (autosend the approval email). The approver still approves on the link.",
                         "responses": {"200": _json(_one("#/components/schemas/PatchBatch")), "401": _ERR, "404": _ERR, "409": _ERR}}},
            "/reports/": {"get": {"operationId": "listReports", "summary": "List canned reports and their parameters",
                                  "responses": {"200": _json({"type": "object", "properties": {"data": {"type": "array", "items": {"$ref": "#/components/schemas/ReportInfo"}}}}), "401": _ERR}}},
            "/reports/{slug}/": {
                "parameters": [{"name": "slug", "in": "path", "required": True, "schema": {"enum": list(canned.REGISTRY)}}],
                "get": {"operationId": "runReport",
                        "summary": "Run a canned report (database only, no AI). Report parameters go in the query string.",
                        "responses": {"200": _json(_one("#/components/schemas/ReportResult")), "400": _ERR, "401": _ERR, "404": _ERR}},
            },
        },
        "components": {
            "securitySchemes": {"bearer": {"type": "http", "scheme": "bearer"}},
            "responses": {"Error": {"description": "Error", **_json({"$ref": "#/components/schemas/Error"})}},
            "schemas": {
                "Error": {"type": "object", "required": ["error"], "properties": {"error": {"type": "object", "properties": {
                    "code": {"type": "string", "examples": ["validation_error", "not_found", "unauthorized"]},
                    "message": {"type": "string"},
                    "fields": {"type": "object", "additionalProperties": {"type": "string"}}}}}},
                "PageMeta": {"type": "object", "properties": {"total": {"type": "integer"}, "limit": {"type": "integer"}, "offset": {"type": "integer"}}},
                "Ticket": {"type": "object", "properties": {
                    "id": {"type": "integer"}, "ticket_number": {"type": "string", "examples": ["H2635301"]},
                    "title": {"type": "string"}, "description": {"type": "string"},
                    "status": {"enum": ["open", "closed"]}, "priority": {"enum": ["H", "M", "L"]},
                    "client": {"type": "object", "properties": {"id": {"type": "integer"}, "name": {"type": "string"}}},
                    "assignee": {"type": ["string", "null"]}, "created_by": {"type": ["string", "null"]},
                    "created_at": {"type": "string", "format": "date-time"}, "updated_at": {"type": "string", "format": "date-time"},
                    "closed_at": {"type": ["string", "null"], "format": "date-time"},
                    "total_hours": {"type": "string", "description": "Decimal hours as a string"},
                    "url": {"type": "string", "description": "Path to the ticket in the web UI"}}},
                "TicketCreate": {"type": "object", "required": ["title", "client_id"], "properties": {
                    "title": {"type": "string"}, "client_id": {"type": "integer"}, "description": {"type": "string"},
                    "priority": {"enum": ["H", "M", "L"], "default": "M"},
                    "assignee": {"type": "string", "description": "Username"}, "created_by": {"type": "string", "description": "Username"}}},
                "TicketUpdate": {"type": "object", "additionalProperties": False, "properties": {
                    "title": {"type": "string"}, "description": {"type": "string"}, "priority": {"enum": ["H", "M", "L"]},
                    "status": {"enum": ["open", "closed"]}, "assignee": {"type": ["string", "null"]},
                    "client_id": {"type": "integer", "description": "Move the ticket to another client"}}},
                "Comment": {"type": "object", "properties": {
                    "id": {"type": "integer"}, "ticket_id": {"type": "integer"}, "body": {"type": "string"},
                    "source": {"enum": ["human", "hermes", "system"]}, "author": {"type": ["string", "null"]},
                    "created_at": {"type": "string", "format": "date-time"}}},
                "CommentCreate": {"type": "object", "required": ["body"], "properties": {
                    "body": {"type": "string"}, "source": {"enum": ["human", "hermes", "system"], "default": "hermes"},
                    "author": {"type": "string", "description": "Username"}}},
                "WorkNote": {"type": "object", "properties": {
                    "id": {"type": "integer"}, "ticket_id": {"type": "integer"}, "body": {"type": "string"},
                    "hours": {"type": "string"}, "author": {"type": ["string", "null"]}, "invoiced": {"type": "boolean"},
                    "created_at": {"type": "string", "format": "date-time"}}},
                "WorkNoteCreate": {"type": "object", "required": ["hours"], "properties": {
                    "hours": {"type": "number", "minimum": 0, "maximum": 24, "description": "0.5 = 30 minutes"},
                    "body": {"type": "string"}, "author": {"type": "string", "description": "Username"}}},
                "Client": {"type": "object", "properties": {
                    "id": {"type": "integer"}, "name": {"type": "string"}, "billing_mode": {"enum": ["contract", "hourly"]},
                    "contact_name": {"type": "string"}, "contact_email": {"type": "string"}}},
                "PatchHost": {"type": "object", "required": ["name", "changes"], "properties": {
                    "name": {"type": "string", "description": "Friendly computer name the client recognizes"},
                    "role": {"type": "string", "examples": ["Workstation"]},
                    "reboot": {"type": "boolean", "default": False},
                    "changes": {"type": "array", "items": {"type": "string"}, "minItems": 1,
                                "description": "Plain-language changes, shown to the client exactly as written"}}},
                "PatchBatch": {"type": "object", "properties": {
                    "id": {"type": "integer"}, "reference": {"type": "string", "examples": ["PB-0007"]},
                    "status": {"enum": STATUSES},
                    "client": {"type": "object", "properties": {"id": {"type": "integer"}, "name": {"type": "string"}}},
                    "ticket_number": {"type": ["string", "null"]}, "title": {"type": "string"}, "summary": {"type": "string"},
                    "hosts": {"type": "array", "items": {"$ref": "#/components/schemas/PatchHost"}},
                    "window_start": {"type": ["string", "null"], "format": "date-time"},
                    "window_end": {"type": ["string", "null"], "format": "date-time"},
                    "external_ref": {"type": "string"},
                    "content_hash": {"type": ["string", "null"], "description": "sha256 of the frozen content, set when sent"},
                    "approved_hash": {"type": ["string", "null"], "description": "The hash the approver saw. Install only if it matches."},
                    "created_via": {"enum": ["staff", "api"]},
                    "created_at": {"type": "string", "format": "date-time"}, "updated_at": {"type": "string", "format": "date-time"},
                    "sent_at": {"type": ["string", "null"], "format": "date-time"},
                    "expires_at": {"type": ["string", "null"], "format": "date-time"},
                    "decided_at": {"type": ["string", "null"], "format": "date-time"},
                    "decided_by": {"type": ["string", "null"]}, "decision_note": {"type": "string"},
                    "result_at": {"type": ["string", "null"], "format": "date-time"}, "result_note": {"type": "string"},
                    "url": {"type": "string"}}},
                "PatchBatchCreate": {"type": "object", "required": ["client_id", "title", "hosts"], "properties": {
                    "client_id": {"type": "integer"}, "title": {"type": "string"}, "summary": {"type": "string"},
                    "hosts": {"type": "array", "items": {"$ref": "#/components/schemas/PatchHost"}, "minItems": 1},
                    "window_start": {"type": "string", "format": "date-time"},
                    "window_end": {"type": "string", "format": "date-time"},
                    "ticket_number": {"type": "string"}, "external_ref": {"type": "string"}}},
                "PatchResult": {"type": "object", "required": ["status", "content_hash"], "properties": {
                    "status": {"enum": ["applied", "verified", "failed"]},
                    "content_hash": {"type": "string", "description": "Hash of what was installed; must equal approved_hash"},
                    "note": {"type": "string"}}},
                "ReportInfo": {"type": "object", "properties": {
                    "slug": {"type": "string"}, "title": {"type": "string"}, "description": {"type": "string"},
                    "operator_only": {"type": "boolean"}, "params": {"type": "object"}}},
                "ReportResult": {"type": "object", "properties": {
                    "slug": {"type": "string"}, "title": {"type": "string"}, "params": {"type": "object"},
                    "columns": {"type": "array", "items": {"type": "string"}},
                    "rows": {"type": "array", "items": {"type": "array"}},
                    "generated_at": {"type": "string", "format": "date-time"}}},
            },
        },
    }
