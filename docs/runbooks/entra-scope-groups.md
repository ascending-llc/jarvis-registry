# Configure Entra scope groups

Registry grants OAuth scopes through four internal group names in the bundled `scopes.yml`.
Each deployment binds those names to specific Entra **group Object IDs**. A different group with
the same display name grants nothing. Login and workflow resume use the same bindings.

## Create and protect the groups

In the client's Entra admin center, create these four groups:

- `jarvis-registry-admin`
- `jarvis-registry-power-user`
- `jarvis-registry-user`
- `jarvis-registry-read-only`

Use group type **Security** and membership type **Assigned**. Limit owners to the client's IT
administrators, who control membership and therefore Registry privileges. Names are for people;
Object IDs determine authorization. Reserve these groups for Registry and do not rename or reuse
them for other purposes. Recreating a group produces a new ID and requires updating its binding.

Do not enable hidden membership. Graph can omit groups the caller cannot evaluate. Nested groups
are supported: membership is evaluated transitively.

For defense in depth, set **Users can create security groups in Azure portals, API or PowerShell**
to **No** under Entra admin center → Groups → General. Object-ID binding remains the authorization
boundary regardless of this tenant setting.

## Configure the deployment before updating images

Collect each group's **Object ID** under Groups → group → Overview. Do not use the application ID,
tenant ID, or a group display name.

| Environment variable | Value |
|---|---|
| `JARVIS_REGISTRY_ADMIN_GROUP_OBJECT_ID` | Object ID of `jarvis-registry-admin` |
| `JARVIS_REGISTRY_POWER_USER_GROUP_OBJECT_ID` | Object ID of `jarvis-registry-power-user` |
| `JARVIS_REGISTRY_USER_GROUP_OBJECT_ID` | Object ID of `jarvis-registry-user` |
| `JARVIS_REGISTRY_READ_ONLY_GROUP_OBJECT_ID` | Object ID of `jarvis-registry-read-only` |

Set all four on the **registry**, **auth-server**, and **workflow-worker** pods. `.env.example` leaves them
empty, so an Entra deployment fails startup until real IDs are set. Docker Compose passes the
root `.env` to all three services.

When `AUTH_PROVIDER=entra`, or when any of the four is set, missing, invalid or duplicate bindings
fail startup on every pod. Errors name every bad variable, for example
`JARVIS_REGISTRY_ADMIN_GROUP_OBJECT_ID is not set`. UUIDs are normalized before duplicate detection.
A syntactically valid but incorrect ID passes startup validation and grants no membership for that
binding, so verify IDs and real sign-ins before production rollout.

auth-server also requires the bindings when `ENTRA_ENABLED=true` (the default), even if
`AUTH_PROVIDER=google`. In that dual-provider setup, set them on registry and workflow-worker too:
workflow resume rebuilds Entra users' scopes from them, and a pod without them grants Entra users no
scope groups and logs a warning on each such resume. For Google-only deployments set
`AUTH_PROVIDER=google` and `ENTRA_ENABLED=false`; configure `GOOGLE_ALLOWED_HD` as described in
[Google SSO onboarding](google-sso-onboarding.md).

Login still calls `POST /v1.0/me/checkMemberGroups` with the four IDs using the existing delegated
`User.Read` permission. See
[Microsoft Graph's checkMemberGroups documentation](https://learn.microsoft.com/en-us/graph/api/directoryobject-checkmembergroups?view=graph-rest-1.0).

Token refresh (auth-server, direct-connect, and dashboard) and token-endpoint logins call
`POST /v1.0/users/{id}/getMemberGroups` using app-only client credentials, which requires the Microsoft
Graph **application** permissions `GroupMember.Read.All` and `User.ReadBasic.All` with admin consent.
Without these permissions, every token refresh returns HTTP `503` (`temporarily_unavailable`), so verify
the permissions on DEMO before rolling out to production. Scope recomputation runs on every refresh
regardless of `ENTRA_GROUP_SYNC_ENABLED`, which only controls whether MongoDB group memberships are
written.

For revoking user access and offboarding procedures, see [User offboarding](user-offboarding.md).

No MongoDB migration or historical user cleanup is required for this change. Keep environment-specific
user cleanup separate from this rollout.

## Verify on DEMO, then production

1. Confirm all three services start with the new configuration. A validation error identifies the
   environment variable to correct; fix configuration before retrying the rollout.
2. Start a fresh login as a member of the configured admin group and verify admin features work.
3. Start a fresh browser login as a user outside all four configured groups. Expect the page saying
   no permissions are currently assigned. Membership only in a same-named, unconfigured group must
   not grant admin scopes.
4. Verify nested membership where the deployment uses nested groups.
5. Resume a workflow through the path that rebuilds the triggering user's authorization from current
   database memberships. Only groups with configured IDs may grant scopes; local groups grant none.
6. Verify an ordinary CLI/MCP login and a requested-scope flow. Client protocols and the abstract
   `groups` claim remain unchanged.
7. Remove a test user from a role group in Entra, then trigger a refresh-token exchange and confirm the
   next refresh drops the removed scope (or returns `400 invalid_grant` when no granted scope remains).

A Graph lookup failure produces a `Group resolution failed for provider=entra` log entry and empty
groups, never a fallback to display-name authorization. Fix Graph availability or configuration and
sign in again. The log entry includes the exception message and traceback (for example the Graph HTTP
status) to diagnose the failure.

Existing tokens are not automatically revoked by this deployment. Use fresh sign-ins for verification;
token/session revocation, if required operationally, follows the existing procedures.
