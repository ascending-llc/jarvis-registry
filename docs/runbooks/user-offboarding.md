# User Offboarding and Access Revocation

This runbook covers how to revoke a user's Jarvis Registry access for both Entra ID and Google Workspace deployments.

## Standard offboarding (IdP-driven)

To revoke Registry access for a user:

- **Entra ID:** remove the user from all four configured Registry role groups (`JARVIS_REGISTRY_*_GROUP_OBJECT_ID`), or delete the user in Entra ID.
- **Google Workspace:** remove the user from all `jarvis-registry-*@<GOOGLE_ALLOWED_HD>` groups, or delete the user in Google Workspace.

Every OAuth `refresh_token` exchange re-resolves the user and recomputes scopes against the live IdP directory:

- Removing the user from a role group drops the corresponding scopes on the next refresh (or returns `400 invalid_grant` if no granted scopes remain) and updates MongoDB `ExtendedGroup.memberIds` when group sync is enabled.
- Deleting the user in the IdP causes the next refresh to clear the user's MongoDB group memberships (when sync is enabled) and return `400 invalid_grant`.
- Existing refresh-token chains therefore fail at their next refresh, within one access-token lifetime (`OAUTH_ACCESS_TOKEN_EXPIRY_SECONDS`, default `3600` seconds).

> [!WARNING]
> **Disabled or suspended IdP accounts are NOT detected automatically.**
> Disabling an Entra account (`accountEnabled=false`) or suspending a Google Workspace account without removing group memberships is **not** detected during token refresh until the account is deleted or removed from the role groups. Entra `accountEnabled` requires `User.Read.All`, and Google suspension status is not visible to the `cloud-identity.groups.readonly` service account. Always remove the user from the role groups (or delete the account) as part of offboarding.

## Immediate Registry-side cut-off

If you need an immediate Registry-side cut-off before IdP group changes propagate (or for an incident response):

1. Delete the user's document from MongoDB `users`:

   ```javascript
   db.users.deleteOne({_id: ObjectId("<user-id>")})
   ```

2. All refresh-token chains bound to that `_id` fail with `400 invalid_grant` on their very next refresh attempt.
3. If the user is still able to sign in through the IdP and logs in again, Registry provisions a new `users` document with a **new `_id`**, carrying none of the old ACL entries, consents, or tokens. Blocking future sign-ins is the IdP's responsibility.

## Related runbooks

- [Entra scope groups](entra-scope-groups.md)
- [Google SSO onboarding](google-sso-onboarding.md)
