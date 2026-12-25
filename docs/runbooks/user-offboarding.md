# User Offboarding and Access Revocation

This runbook covers how to revoke a user's Jarvis Registry access for both Entra ID and Google Workspace deployments.

## Standard offboarding (IdP-driven)

To revoke Registry access for a user:

- **Entra ID:** remove the user from all four configured Registry role groups (`JARVIS_REGISTRY_*_GROUP_OBJECT_ID`), or delete the user in Entra ID.
- **Google Workspace:** remove the user from all `jarvis-registry-*@<GOOGLE_ALLOWED_HD>` groups, or delete the user in Google Workspace.

At the `auth-server` token endpoint, every OAuth `refresh_token` exchange re-resolves the user and recomputes scopes against the live IdP directory:

- Removing the user from a role group drops the corresponding scopes on the next `auth-server` refresh (or returns `400 invalid_grant` if no granted scopes remain) and updates MongoDB `ExtendedGroup.memberIds` when group sync is enabled.
- If the directory reports the user as missing, the next `auth-server` refresh clears the user's MongoDB group memberships (when sync is enabled) and returns `400 invalid_grant`.
- **Google Workspace deleted accounts:** it is unverified what Cloud Identity returns when the member has been deleted. Depending on the response, the next `auth-server` refresh either returns `400 invalid_grant` or keeps returning `503 temporarily_unavailable` (without minting a token) until the refresh token expires. For a definite cut-off, remove the user from the `jarvis-registry-*` groups before deleting the account, or call the [User Offboarding API](#registry-side-offboarding-api) below.
- These `auth-server` refresh-token chains enforce scope removal at their next refresh. Already-issued access tokens remain valid until expiration (`OAUTH_ACCESS_TOKEN_EXPIRY_SECONDS`, default `3600` seconds).

> [!WARNING]
> **Known coverage limits:**
> - **Already-issued access tokens are not revoked:** Neither IdP group removal nor the offboarding API revokes a JWT access token before it expires. OAuth access tokens from `auth-server` last `OAUTH_ACCESS_TOKEN_EXPIRY_SECONDS` (default 1 hour), dashboard session access tokens last 24 hours, and tokens a user generated for themselves last up to 24 hours. Every refresh flow, including dashboard session and direct-connect refresh, rejects a user whose MongoDB document no longer exists.
> - **Disabled or suspended IdP accounts are NOT detected automatically:** Disabling an Entra account (`accountEnabled=false`) or suspending a Google Workspace account without removing group memberships is **not** detected during token refresh until the account is deleted or removed from the role groups. Entra `accountEnabled` requires `User.Read.All`, and Google suspension status is not visible to the `cloud-identity.groups.readonly` service account. Always remove the user from the role groups (or delete the account) as part of offboarding.
> - **Google email reassignment:** Google group lookups query Cloud Identity by email (`cloud-identity.groups.readonly`). If an offboarded Google Workspace email address is reassigned to another user, offboard the old user via the [User Offboarding API](#registry-side-offboarding-api) below so any existing `auth-server` refresh chains bound to the old `_id` cannot reuse the reassigned address's memberships.

## Registry-side offboarding API

For an immediate and complete Registry-side cut-off, call the admin-only offboarding endpoint (`users-admin` scope, granted only to `jarvis-registry-admin`). See [User Offboarding API Design](../design/user-offboarding-api.md) for the full contract.

1. Call `DELETE /api/v1/users/{user_id}` with an admin CRUD-session cookie (`jarvis_registry_session`) and matching `X-CSRF-Token` header (CRUD routes do not accept `Authorization: Bearer` tokens):

   ```bash
   curl -X DELETE \
     -H "Cookie: jarvis_registry_session=<admin-session-cookie>" \
     -H "X-CSRF-Token: <csrf-token>" \
     "https://<registry-host>/api/v1/users/<user-id>"
   ```

2. **If the user is the sole non-PUBLIC `OWNER` of any Registry resources**, the API returns `409 Conflict` with `detail.soleOwnedResources`, normally before writing anything. In rare cases a co-owner is removed while the call is running and the same `409` arrives after runs, schedules, and credentials were already handled; the user is then only partly offboarded. In both cases, re-run with `transfer_to=<new-owner-user-id>` to transfer ownership of those resources before deleting the user's ACLs:

   ```bash
   curl -X DELETE \
     -H "Cookie: jarvis_registry_session=<admin-session-cookie>" \
     -H "X-CSRF-Token: <csrf-token>" \
     "https://<registry-host>/api/v1/users/<user-id>?transfer_to=<new-owner-user-id>"
   ```

3. **What the cascade removes (in order):**
   - Disables all enabled schedules with `run_as_user_id == <user-id>` (`disabled_reason = USER_OFFBOARDED`, clearing any active worker lease), then arms `CANCEL` on the user's active workflow runs (`RUNNING`, `PAUSED`, `AWAITING_APPROVAL`). Transferred schedules stay disabled until the new owner re-enables them.
   - Deletes all MongoDB `tokens` (MCP OAuth, skill-sync, and Chat tokens) and `keys` for the user, and purges all Redis OAuth consents and MCP client-info cache entries across every client category.
   - Transfers sole-owned Registry resources to `transfer_to` (if applicable) and deletes all `USER`-principal ACL entries for the user across all resource types.
   - Deletes the MongoDB `users` document last.

4. **Idempotency and retries:** Every step is idempotent. If a request fails partway through (e.g. a transient Redis or MongoDB error, or a `409` whose `detail.error` is `concurrent_modification`), re-run the exact same request to finish the remaining steps. Calling the endpoint again after completion returns `200` with zero counts and `userDeleted: false`.

5. **Repeat the call 24 hours later.** The user's dashboard session token can stay valid for up to 24 hours after offboarding, and with it they can still create state such as a workflow owned by the deleted user ID. Once 24 hours have passed, call the endpoint again for the same `<user-id>` to clean up. If it returns `409` with `detail.soleOwnedResources`, those resources were created in that window; re-run with `transfer_to`.

6. **Important notes:**
   - **Refresh tokens:** `auth-server` refresh-token chains bound to `<user-id>` fail with `400 invalid_grant` on their next refresh.
   - **Jarvis Chat account deletion:** The `users` collection is shared with Jarvis Chat. Calling this endpoint also removes the user's Jarvis Chat account.
   - **IdP still controls future sign-ins:** If the user can still authenticate with the IdP and signs in again, Registry provisions a new `users` document with a **new `_id`** (carrying none of the old user-bound ACL entries, consents, or tokens, though group-based ACLs may still apply). Always complete the IdP-driven offboarding steps above.

## Related runbooks

- [Entra scope groups](entra-scope-groups.md)
- [Google SSO onboarding](google-sso-onboarding.md)
