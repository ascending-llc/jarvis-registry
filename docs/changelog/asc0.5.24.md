---
title: "🚀 Jarvis Registry asc0.5.24"
description: "The asc0.5.24 release of Jarvis Registry"
date: 2026-12-04
tags:
  - Release
---

[← Back to changelog](index.md)

# 🚀 Jarvis Registry asc0.5.24

_December 04, 2026_ · [asc0.5.24 on GitHub](https://github.com/ascending-llc/jarvis-registry/releases/tag/asc0.5.24)

---

### 🌍 Documentation

- Adds a security reporting policy in SECURITY.md that recommends GitHub private vulnerability reporting first and lists supported versions and advisory handling; the README, CONTRIBUTING and FAQ now link to it instead of a separate support address. (#711)

### ✨ Features

- Restricts federation writes and validates provider endpoints, and federated A2A agents are now called at their provider endpoint for every transport, including agent cards stored earlier. (#722)
- Federation-managed agents and MCP servers now show as read-only in the UI, and the edit pages show a neutral heading while loading and a clear error alert if the detail fetch fails. (#726)

### 🐛 Bug Fixes

- The OTEL gateway Ingress now renders ahead of the Registry `/gateway` rules in its ALB group through the new `registry.monitoring.otelGateway.albGroupOrder` setting (default `-1`), so `/gateway/otel/*` requests no longer return 405. (#723)
