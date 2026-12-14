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

- Updating non-endpoint fields (`title`, `description`, `tags`, `path`, `headers`, timeouts,
  `oauth.scope`, `oauth.clientId`, or replacing `apiKey.key`) requires **`EDIT`**.
- Changing any endpoint field listed in § 1 requires **`SHARE`** (owner permission, exposed
  as `permissions.SHARE` in `GET /servers/{id}` and `GET /servers`).

### `403 Forbidden` — Non-owner endpoint change

Returned when a caller without `permissions.SHARE` changes one or more endpoint fields.
Nothing is written to the database and egress DNS validation is not performed.

```http
HTTP/1.1 403 Forbidden
Content-Type: application/json

{
  "detail": {
    "error": "insufficient_permissions",
    "message": "Only owners can change a server's URL or OAuth endpoints",
    "fields": ["url", "oauth.tokenUrl"]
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

## 5. Custom Headers Security Note

Custom headers (`headers`) are **not** treated as secrets. They are stored in plaintext and
returned unmasked in both `GET /servers` and `GET /servers/{id}` to every user with `VIEW`
permission. Never store API keys, bearer tokens, or other credentials in custom headers; use
the dedicated `apiKey` or `oauth` authentication configuration instead.
