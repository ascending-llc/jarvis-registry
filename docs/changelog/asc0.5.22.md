---
title: "🚀 Jarvis Registry asc0.5.22"
description: "The asc0.5.22 release of Jarvis Registry"
date: 2026-12-01
tags:
  - Release
---

[← Back to changelog](index.md)

# 🚀 Jarvis Registry asc0.5.22

_December 01, 2026_ · [asc0.5.22 on GitHub](https://github.com/ascending-llc/jarvis-registry/releases/tag/asc0.5.22)

---

### 🔧 Refactoring & Performance

- Moves Redis access for OAuth flow storage, token refresh locks and consent stores to the async Redis client, and bans the remaining synchronous Redis entry points in lint rules. (#714)
- Moves Registry's Redis access to the async client and caches AgentCore JWTs locally. (#705)
- Moves the consent and OAuth stores to async Redis. (#713)
- Stabilizes two flaky tests: the token refresh lock waiter test and SSE tests affected by a leaked shutdown flag. (#709)
- Enables ruff rules E402 and E722, fixes misplaced imports, and clarifies in the telemetry docs what the mcp_proxy_requests_total metric counts. (#707)

### ✨ Features

- Adds a self-contained Helm chart for deploying the Registry, with chart validation and publishing in CI. (#706)
- Adds Terraform modules (registry-aws, eks-cluster) and example roots (bootstrap-state, quickstart, existing-cluster) for deploying the Registry on AWS EKS, along with the Helm chart changes they depend on. (#708)
- Adds an end-to-end AWS quickstart deployment workflow with smoke tests, a destroy guard on plans, and a rewritten deployment guide. (#712)
- Adds Prometheus metrics for the direct MCP proxy: request counts and durations, tool call counts, and a proxy/gateway mode label on server request counts. (#697)
- Dumps cluster diagnostics (nodes, events, pod descriptions, logs) to the log when the e2e-quickstart apply job fails. (#715)
