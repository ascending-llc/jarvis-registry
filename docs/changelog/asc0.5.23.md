---
title: "🚀 Jarvis Registry asc0.5.23"
description: "The asc0.5.23 release of Jarvis Registry"
date: 2026-12-02
tags:
  - Release
---

[← Back to changelog](index.md)

# 🚀 Jarvis Registry asc0.5.23

_December 02, 2026_ · [asc0.5.23 on GitHub](https://github.com/ascending-llc/jarvis-registry/releases/tag/asc0.5.23)

---

### 🐛 Bug Fixes

- Sets the HTTPS:443 listener on the Registry Ingress when joining an existing shared ALB group, so the Registry's routes are served on the HTTPS listener again. (#720)

### 🔧 Refactoring & Performance

- Makes `app_secrets` optional after the first install: validation now accepts an empty map, quickstart defaults it to `{}`, and the deployment docs say it is needed only on the first apply. (#718)
