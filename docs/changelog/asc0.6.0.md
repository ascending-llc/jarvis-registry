---
title: "🚀 Jarvis Registry asc0.6.0"
description: "The asc0.6.0 release of Jarvis Registry"
date: 2026-12-10
tags:
  - Release
---

[← Back to changelog](index.md)

# 🚀 Jarvis Registry asc0.6.0

_December 10, 2026_ · [asc0.6.0 on GitHub](https://github.com/ascending-llc/jarvis-registry/releases/tag/asc0.6.0)

---

### ⚠️ Breaking Changes

- **Configurable outbound network policy for registered endpoints:** Registered MCP servers, A2A agents and OAuth endpoints that resolve to private (non-global) network addresses now stop working by default until those addresses or hostnames are allowlisted via `EGRESS_ALLOWED_CIDRS` / `EGRESS_ALLOWED_HOSTS` (or Helm values `registry.egress.allowedCidrs` / `registry.egress.allowedHosts`). See the [Deployment Guide](../deployment-guide.md#54-outbound-network-policy) for configuration details.
