---
title: "🚀 Jarvis Registry asc0.6.0"
description: "The asc0.6.0 release of Jarvis Registry"
date: 2026-12-14
tags:
  - Release
---

[← Back to changelog](index.md)

# 🚀 Jarvis Registry asc0.6.0

_December 14, 2026_ · [asc0.6.0 on GitHub](https://github.com/ascending-llc/jarvis-registry/releases/tag/asc0.6.0)

---

### 🌍 Documentation

- Adds a demo request button and a link to the private-skill walkthrough to the Skill Gateway documentation. (#725)
- Adds demo request buttons to 15 Jarvis Registry landing pages and a live-demo link to the README. (#735)

### ✨ Features

- Adds the shared foundation for concurrent-safe document writes, so edits no longer overwrite changes made by other writers or re-create deleted documents, and adds a 409 response for conflicting edits. (#730)
- Adds inline PDF previews for skill attachments. (#731)
- Adds native MCP resource reads through the gateway so tool-returned resource links can be fetched directly. (#744)
- Adds native MCP prompt discovery and retrieval (prompts/list and prompts/get) through the gateway, alongside native resource handling. (#746)
- Adds an outbound network (egress) policy for registered endpoints with configurable allowlists, and shows clearer errors for upstream OAuth and discovery failures and for failed workflow MCP steps. (#743)

### 🐛 Bug Fixes

- Prevents conflicting concurrent edits to MCP servers by returning a 409 conflict instead of overwriting other changes. (#734)
- Prevents conflicting concurrent edits to A2A agents by returning a 409 conflict, including on the well-known sync endpoint. (#736)
- Prevents federation sync updates from overwriting concurrent changes to synced servers and agents. (#738)
- Prevents concurrent skill and skill-sync source writes from overwriting each other or re-creating deleted skills, and tracks skipped deleted skills in sync results. (#732)
- Prevents workflow toggle and model source writes from overwriting concurrent changes, returning 409 on conflicts. (#733)
- Workflow schedule polling now retries after MongoDB errors instead of stopping. (#737)
- Validates A2A HTTP+JSON proxy paths before forwarding requests. (#739)
- Proxy routes now forward only protocol headers to upstream servers. (#740)
- The frontend now reloads server, agent, and workflow data after a conflicting concurrent edit and shows a reload alert. (#745)
- Enforces server permission checks on OAuth and connection routes. (#748)
- Simplifies upstream error messages in OAuth discovery, registration, and token refresh, and reports the token endpoint HTTP status on refresh failures. (#741)
