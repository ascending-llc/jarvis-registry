# Outbound Network Policy — API Behaviour for Frontend

This document describes the HTTP error responses returned by server, agent and OAuth discovery routes when a URL is rejected by the outbound network policy.

## Affected Routes

| Route | HTTP Status | Response Shape |
|---|---|---|
| `POST /api/v1/servers` | `400 Bad Request` | `{"detail": "<message>"}` |
| `PATCH /api/v1/servers/{server_id}` (when `url` changes) | `400 Bad Request` | `{"detail": "<message>"}` |
| `POST /api/v1/servers/connection` | `400 Bad Request` | `{"detail": "<message>"}` |
| `GET /api/v1/mcp/oauth/discover` | `400 Bad Request` | `{"detail": "<message>"}` |
| `POST /api/v1/agents` | `400 Bad Request` | `{"detail": {"error": "invalid_request", "message": "<message>"}}` |
| `PATCH /api/v1/agents/{agent_id}` (when `url` changes) | `400 Bad Request` | `{"detail": {"error": "invalid_request", "message": "<message>"}}` |
| `GET /api/v1/agents/.well-known/agent-cards` | `400 Bad Request` | `{"detail": {"error": "invalid_request", "message": "<message>"}}` |
| `POST /api/v1/agents/{agent_id}/wellknown` | `400 Bad Request` | `{"detail": {"error": "invalid_request", "message": "<message>"}}` |
| `POST /api/v1/agents/{agent_id}/refresh` | `400 Bad Request` | `{"detail": {"error": "invalid_request", "message": "<message>"}}` |

For agent creation, updates, and the agent card preview (`GET /api/v1/agents/.well-known/agent-cards`), request validation runs before the outbound network policy. A submitted `url` with a non-HTTP(S) scheme, a missing host, or more than 2083 characters returns `422 Unprocessable Entity` with a string `detail`. The outbound policy still rejects otherwise valid URLs containing credentials with `400 Bad Request`.

For A2A agent routes, both the discovery base URL and every invocation URL advertised in the fetched agent card (`url` and `additionalInterfaces[].url`) are validated before the card is stored or returned.

## Fixed 400 Error Messages

Each rejection reason returns one of the following exact messages. Resolved IP addresses are never included in API responses.

| Reason | Message |
|---|---|
| Scheme is not `http` or `https` | `URL is not allowed: the scheme must be http or https` |
| Missing hostname | `URL is not allowed: it has no host` |
| Credentials (`user:pass@`) in URL | `URL is not allowed: credentials in the URL are not supported` |
| Hostname could not be resolved | `URL is not allowed: its host could not be resolved` |
| Hostname resolves to a disallowed address | `URL is not allowed: its host resolves to a blocked network address` |

## Runtime / Existing Endpoints

Endpoints that were already saved before the policy took effect (or whose DNS records later change to a disallowed address) are blocked when a connection is attempted. In those cases:

- Health checks and probes report `could not connect to upstream` in `errorMessage` and probe responses.
- Direct MCP and A2A proxy calls return their existing upstream connection-failure responses.
