---
title: "🚀 Jarvis Registry asc0.6.1"
description: "The asc0.6.1 release of Jarvis Registry"
date: 2026-12-25
tags:
  - Release
---

[← Back to changelog](index.md)

# 🚀 Jarvis Registry asc0.6.1

_December 25, 2026_ · [asc0.6.1 on GitHub](https://github.com/ascending-llc/jarvis-registry/releases/tag/asc0.6.1)

---

### ⚠️ Breaking Changes & Upgrade Notes

- Removes the downstream device-authorization flow and restricts the device grant to CLI clients, so any integration relying on device flow for non-CLI clients must change. (#758)

### ✨ Features

- Adds protection for MCP server endpoints and credentials: only owners can change endpoints, credentials must be re-entered after an endpoint change, and OAuth tokens are bound to the endpoint they were issued for. (#747)
- Extends endpoint and credential protection to MCP OAuth flows, rejecting tokens whose endpoint no longer matches, requiring pinned endpoints for static OAuth clients, and backfilling existing tokens with a migration. (#749)
- Re-resolves a user's group memberships and scopes on token refresh, so access changes and offboarding take effect without a new login, and documents the Entra permissions and offboarding runbook. (#751)
- Requires the mcp-proxy-ops scope for direct-connect OAuth grants and confines direct-connect tokens to their bound proxy path. (#752)
- Binds OAuth callbacks to the initiating user, limits skill sync writes to admins, and requires the skill-sync-write scope to share skill sync sources. (#754)
- Prevents consent pages from being framed and hardens OAuth cookies, including cleanup of temporary cookies on login failures. (#759)
- Checks the executor's permissions before creating workflow runs and again when a paused run resumes, failing the run if access has been lost. (#760)
- Restricts workflow run approval and control actions to the triggering user and shows triggering-user details in run status and the approval UI. (#770)
- Hardens registry cookies and security headers. (#771)
- Pins workflow schedules to a specific workflow version, adds a version selector and read-only preview in the UI, and runs schedules under the user who last confirmed them. (#772)
- Shows a disabled-reason banner on workflow schedules and validates run-as access before each scheduled execution. (#774)
- Restricts viewing and editing of custom MCP server header values to server owners, rejecting real header values submitted by non-owners. (#775)
- Adds an admin user offboarding endpoint and users-admin scope that disables the user's schedules and cancels their runs, and lets cancelled runs parked at an approval gate finish. (#776)
- Validates A2A agent URLs and hardens agent card discovery, with clearer error messages when a card fetch fails. (#778)

### 🐛 Bug Fixes

- Recomputes dashboard session scopes on refresh, so scope changes take effect without a new login. (#753)
- Refuses gateway calls to disabled MCP servers and applies a strict enabled check across the proxy and connection status. (#755)
- Resolves an issue where every user received a 403 on direct-connect authorize and per-server consent approval; mcp-proxy-ops is now checked against the user's current scopes, returning 503 when the identity provider is unavailable. (#757)

### 🌍 Documentation

- Updates the MCP gateway glossary to reflect the MintMCP rebrand to Mintive. (#728)
- Documents how to review a version-specific skill scan and verify a private grant with a two-account check, and adds shared social metadata to the docs site. (#777)
