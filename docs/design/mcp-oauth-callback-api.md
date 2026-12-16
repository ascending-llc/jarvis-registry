# MCP OAuth callback API

`GET /api/v1/mcp/{server_path}/oauth/callback` completes an upstream MCP authorization
in the browser. Only the Registry account that initiated the flow may complete it.
A user can sign in to that account in another browser.

## Entry points

| Origin | What happens after a successful callback |
|---|---|
| Registry frontend, `GET /api/v1/mcp/{server_id}/oauth/initiate` | The browser opens the Registry success page. |
| Downstream MCP client, `GET /api/v1/mcp/downstream/oauth/authorize/{user_id}/{server_path}` | Registry returns a new downstream authorization code and the client's state to its registered redirect URI. |
| Device authorization after consent | Registry marks the associated device code approved for the polling client and shows the success page. |
| Gateway request requiring reauthorization | The interactive client opens the authorization URL in a browser. After success the user can return to the client and retry the tool call. |

## Session and permissions

The browser sends the Registry session cookie (default `jarvis_registry_session`).
The endpoint requires `user-read`. A gateway request may have started with a Bearer token,
but a browser session is still required to complete the flow.

All paths below are relative to the configured `registry_client_url` unless a client redirect
URI is specified. Registry preserves any deployment prefix on that base URL.

| Condition | Response |
|---|---|
| No valid session | `302 /login?next=<encoded relative callback path and query>`. After login, Registry resumes the original GET with the original `code`, `state` or `error`. |
| Login required and the relative path plus query exceeds 2048 characters before encoding | `302 /oauth-callback?type=error&serverPath={server_path}&error=login_required`. The original query is discarded. Sign in and start a new connection. |
| Authenticated session without `user-read` | `403` with `{"detail":"Insufficient permissions"}`. No flow is read. |

The length limit applies only when building a login return address. The downstream
authorization endpoint keeps its existing `414` JSON response for an oversized return path.

## Callback processing

The provider returns the original `state` and either an authorization `code` or an `error`.

1. Registry decodes the state and loads the saved flow. If the flow exists, its user ID must
   match the authenticated Registry user **before** handling provider errors, missing codes,
   completed flows or token exchange. A mismatch returns the local `account_mismatch` page.
   It leaves the pending flow available to its owner, skips device approval and never redirects
   to a downstream client.
2. For a provider error or missing code, Registry checks the pending status, expiry and full
   state before recording failure or relaying the error to a client. Missing, expired or
   unverifiable flows cannot supply a client redirect.
3. A retry of a completed flow with a code can finish device approval and show local success
   without another exchange. An expired device code does not undo upstream authorization.
4. For a new exchange the service independently checks the flow ID, exact state, owner,
   expiry and metadata. It exchanges the code using PKCE and stores the tokens for the
   initiating user and server. The route reloads the flow and checks ownership again before
   processing the result.

## Browser destinations

Registry uses `307` for the following destinations after authentication. Query values are URL-encoded.

| Result | Destination |
|---|---|
| Registry, device or gateway success | `/oauth-callback?type=success&serverPath={server_path}`. Gateway flows can append `clientBranding` for a supported client deep link. |
| Completed-flow retry | `/oauth-callback?type=success&serverPath={server_path}` |
| Local failure | `/oauth-callback?type=error&serverPath={server_path}&error={error}` |
| Downstream client success | The client's verified `redirect_uri` with a fresh downstream `code` and its original `state`. The client redeems this code at the downstream token endpoint. |

A verified pending downstream flow can also return a **302** to the client's registered
`redirect_uri` with `error`, `error_description` and the client's state. Registry consumes the
pending flow atomically and revalidates it first. A provider error retains its error code,
a missing code maps to `invalid_request`, and a completion failure maps to `server_error`.
If the flow cannot be consumed or verified, the browser stays on the Registry error page.

## Errors shown on the Registry page

| `error` value | Meaning |
|---|---|
| `account_mismatch` | Sign in as the Registry user who started the connection or start a new one. |
| `login_required` | Sign in to Registry and reconnect because login could not preserve the full callback. |
| `missing_state` | The callback did not include state. |
| `invalid_state_format` | The callback state could not be decoded. |
| `missing_code` | The provider returned neither a code nor an error. |
| Provider error, such as `access_denied` | The upstream provider declined or failed authorization. |
| `Invalid state format`, `Flow ID mismatch`, `Invalid state parameter` | The service could not validate the callback against the flow. |
| `Flow '{flow_id}' not found`, `Flow expired`, `Flow metadata not found` | The service could not use the saved flow. |
| `OAuth flow belongs to a different user` | The independent service check rejected the owner. The route normally catches this earlier as `account_mismatch`. |
| `Failed to exchange code for tokens` or another service error string | Token exchange or completion failed. |
| `unknown_error` | Completion failed without an error message. |
| `callback_failed` | An unexpected error interrupted callback processing. |

The frontend provides recovery instructions for `account_mismatch` and `login_required`.
Other errors use the returned text. GitHub skill imports have a [separate callback and scope](skill-sync-source-api.md#8-oauth-callback).
