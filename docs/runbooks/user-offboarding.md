# User Offboarding and Access Revocation

This runbook covers how to revoke a user's Jarvis Registry access for both Entra ID and Google Workspace deployments.

## Standard offboarding (IdP-driven)

To revoke Registry access for a user:

- **Entra ID:** remove the user from all four configured Registry role groups (`JARVIS_REGISTRY_*_GROUP_OBJECT_ID`), or delete the user in Entra ID.
- **Google Workspace:** remove the user from all `jarvis-registry-*@<GOOGLE_ALLOWED_HD>` groups, or delete the user in Google Workspace.

At the `auth-server` token endpoint, every OAuth `refresh_token` exchange re-resolves the user and recomputes scopes against the live IdP directory:

- Removing the user from a role group drops the corresponding scopes on the next `auth-server` refresh (or returns `400 invalid_grant` if no granted scopes remain) and updates MongoDB `ExtendedGroup.memberIds` when group sync is enabled.
- If the directory reports the user as missing, the next `auth-server` refresh clears the user's MongoDB group memberships (when sync is enabled) and returns `400 invalid_grant`.
- **Google Workspace deleted accounts:** it is unverified what Cloud Identity returns when the member has been deleted. Depending on the response, the next `auth-server` refresh either returns `400 invalid_grant` or keeps returning `503 temporarily_unavailable` (without minting a token) until the refresh token expires. For a definite cut-off, remove the user from the `jarvis-registry-*` groups before deleting the account, or delete the MongoDB `users` document (below).
- These `auth-server` refresh-token chains enforce scope removal at their next refresh. Already-issued access tokens remain valid until expiration (`OAUTH_ACCESS_TOKEN_EXPIRY_SECONDS`, default `3600` seconds).

> [!WARNING]
> **Known coverage limits:**
> - **Uncovered refresh flows:** Dashboard cookie session refresh and direct-connect OAuth refresh do not perform these live authorization checks or check whether the MongoDB user still exists. Neither procedure in this runbook revokes those refresh chains.
> - **Disabled or suspended IdP accounts are NOT detected automatically:** Disabling an Entra account (`accountEnabled=false`) or suspending a Google Workspace account without removing group memberships is **not** detected during token refresh until the account is deleted or removed from the role groups. Entra `accountEnabled` requires `User.Read.All`, and Google suspension status is not visible to the `cloud-identity.groups.readonly` service account. Always remove the user from the role groups (or delete the account) as part of offboarding.
> - **Google email reassignment:** Google group lookups query Cloud Identity by email (`cloud-identity.groups.readonly`). If an offboarded Google Workspace email address is reassigned to another user, delete the old user's MongoDB `users` document (below) so any existing `auth-server` refresh chains bound to the old `_id` cannot reuse the reassigned address's memberships.

## Registry-side cut-off for auth-server refreshes

Deleting the user's MongoDB document blocks the next `auth-server` refresh without waiting for IdP group changes to propagate. This is **not immediate access-token revocation**, and does not block dashboard cookie refresh or direct-connect OAuth refresh.

1. Delete the user's document from MongoDB `users`:

   ```javascript
   db.users.deleteOne({_id: ObjectId("<user-id>")})
   ```

2. `auth-server` refresh-token chains bound to that `_id` fail with `400 invalid_grant` on their very next refresh attempt. Already-issued access tokens remain valid until expiration.
3. If the user is still able to sign in through the IdP and logs in again, Registry provisions a new `users` document with a **new `_id`**, carrying none of the old user-bound ACL entries, consents, or tokens. Group-based ACLs may still apply. Blocking future sign-ins is the IdP's responsibility.

## Related runbooks

- [Entra scope groups](entra-scope-groups.md)
- [Google SSO onboarding](google-sso-onboarding.md)
