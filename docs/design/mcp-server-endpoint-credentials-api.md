# MCP Server Endpoint & Credential Protection API

Frontend and API consumer reference for endpoint-change authorization, credential re-entry,
reserved OAuth parameter validation, and custom header handling on MCP server endpoints.

All paths below are relative to **`/api/v1`**.

---

## 1. Endpoint Fields

The following MCP server fields determine where outbound credentials or OAuth authorization
requests are sent (shown in camelCase API names):

| API field | Stored (`config`) path |
|---|---|
| `url` | `url` |
| `oauth.authorizationUrl` | `oauth.authorization_url` |
| `oauth.tokenUrl` | `oauth.token_url` |
| `oauth.issuer` | `oauth.issuer` |
| `oauth.resource` | `oauth.resource` |
| `oauth.additionalParams` | `oauth.additional_params` |

### Value-based change detection

Changes are detected by comparing **normalized effective values** after merging the request
into the stored configuration, not by field presence in the request body:

- `null`, omitted, `""`, and `{}` are treated as equal.
- `oauth.additionalParams` is compared as a dictionary, so key order does not matter.
- Resending unchanged endpoint values (for example, an edit form that always submits `url`,
  `oauth.authorizationUrl`, `oauth.tokenUrl`, and `oauth.scope`) is **not** treated as an
  endpoint change and does not require owner permissions or credential re-entry.

---

## 2. `PATCH /servers/{id}`

### Required permissions

- Updating a server requires **`EDIT`**. Editors can change `title`, `description`, `tags`,
  `path`, timeouts, `oauth.scope`, `oauth.clientId`, or replace `apiKey.key`.
- Changing any endpoint field in § 1 or the custom `headers` also requires **`SHARE`**
  (owner permission, exposed as `permissions.SHARE` in `GET /servers/{id}` and `GET /servers`).

### Saving custom headers as a non-owner

Omit `headers` when editing other fields, or send back the complete masked view from § 5
(same names, every value `"********"`). In both cases the server preserves the original
headers, including their stored structure. Sending real values returns `403` even when they
match the stored ones, so the response never confirms a guessed value.

Any other header change returns `403`, including adding, renaming or removing a header.
When headers exist, sending `null` or `{}` requests their removal. Both count as unchanged
when no headers exist.

### `403 Forbidden` — Non-owner endpoint or custom header change

If an editor changes protected fields, `detail.fields` lists all of them, including
`"headers"` for a custom header change. The server skips egress DNS validation and writes nothing.

```http
HTTP/1.1 403 Forbidden
Content-Type: application/json

{
  "detail": {
    "error": "insufficient_permissions",
    "message": "Only owners can change a server's URL, OAuth endpoints or custom headers",
    "fields": ["url", "oauth.tokenUrl", "headers"]
  }
}
```

### `400 Bad Request` — Credential re-entry required

Returned when an owner changes one or more endpoint fields on a server that has a stored
encrypted secret (`apiKey.key` or `oauth.clientSecret`) without explicitly re-supplying that
secret in the request body. Stored secrets are never silently carried over to a new endpoint,
and nothing is written.

```http
HTTP/1.1 400 Bad Request
Content-Type: application/json

{
  "detail": {
    "error": "credential_reentry_required",
    "message": "Re-enter stored credentials when changing a server's URL or OAuth endpoints",
    "fields": ["apiKey.key"]
  }
}
```

Possible values in `detail.fields`:

- `"apiKey.key"` — stored admin API key must be re-entered in `apiKey.key` (or removed by
  switching away from API Key authentication).
- `"oauth.clientSecret"` — stored static OAuth client secret must be re-entered in
  `oauth.clientSecret` (or removed by switching authentication mode / DCR).

### Dynamic client registration state (`registryOAuth` / `oauthMetadata`)

Any change to any endpoint field in § 1 (or switching away from OAuth mode) clears the
server's stored `registryOAuth` registration state, so `oauthMetadata` in subsequent server
responses is cleared until the next discovery/registration against the new endpoint.

---

## 3. Reserved OAuth Authorization Parameters (`422 Unprocessable Entity`)

Both `POST /servers` and `PATCH /servers/{id}` reject `oauth.additionalParams` (or
`oauth.additional_params`) containing any reserved OAuth authorization parameter (matched
case-insensitively, including camelCase equivalents such as `redirectUri`):

- `state`
- `code_challenge`
- `code_challenge_method`
- `redirect_uri`
- `client_id`
- `response_type`

```http
HTTP/1.1 422 Unprocessable Entity
Content-Type: application/json

{
  "detail": [
    {
      "type": "value_error",
      "loc": ["body", "oauth"],
      "msg": "Value error, OAuth additionalParams cannot override reserved parameter 'redirect_uri'",
      "input": {
        "additionalParams": {
          "redirect_uri": "https://attacker.example/callback"
        }
      }
    }
  ]
}
```

---

## 4. Static OAuth Clients Must Pin Their Endpoints

An `oauth` config with a non-empty `clientId` (a static, pre-registered client) must also include
non-empty `oauth.authorizationUrl` and `oauth.tokenUrl`. This applies whether or not `clientSecret`
is set, because a public client still sends authorization codes to the token endpoint. Endpoints may
be discovered in the UI (RFC 9728 / RFC 8414 / OIDC Discovery), but they must be submitted and stored,
so a static client's credentials never go to endpoints discovered at runtime. An `oauth` config
without `clientId` uses dynamic client registration and is not affected.

- `POST /servers` checks the request body and returns `422 Unprocessable Entity`
  (`"msg": "Value error, OAuth configs with a clientId must include authorizationUrl, tokenUrl"`).
- `PATCH /servers/{id}` checks the stored config **after** merging the request's `oauth` into it,
  and returns `400 Bad Request` with
  `{"detail": "OAuth configs with a clientId must include tokenUrl"}` (listing the missing fields).
  A partial `oauth` update therefore cannot clear a stored endpoint, and a body that omits endpoints
  already stored still passes. A `PATCH` without `oauth` does not re-check the stored config.

---

## 5. Custom Headers

Registry stores custom headers in **plaintext** and treats them as configuration.
Keep credentials in the dedicated `apiKey` or `oauth` settings.

Every server response, including `GET /servers`, `GET /servers/{id}` and `PATCH /servers/{id}`,
shows real values only to callers with `permissions.SHARE` on that server. The list checks
each server separately. Other callers see the names with each value replaced by a single
`"********"`, even for a list of values. Servers without headers return `"headers": null`.

An owner sees the original values.

```json
{
  "headers": {"X-Region": "US", "X-Features": ["search", "export"]}
}
```

A viewer or editor sees the same names.

```json
{
  "headers": {"X-Region": "********", "X-Features": "********"}
}
```

Owners can replace or remove headers. Registry stores submitted values verbatim, including
a literal `"********"`. Changing only headers does not require credential re-entry or reset
OAuth registration. Outbound MCP requests continue to use the stored values.
