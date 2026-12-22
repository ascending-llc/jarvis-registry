---
description: "Create or import private AI skills in Jarvis Registry. Review scan results for each version and grant developers access before they sync with the AI Skills CLI."
schema_type: TechArticle
image: img/skill-access-check.webp
image_alt: Only the account with VIEW can fetch the private skill in this two-account test.
---

# Skill Gateway

The **Skill Gateway** is a private catalog for your team’s AI skills. Write a skill in Jarvis Registry or import it from Git. Each skill starts out private. Once you approve it, choose who can use it. Developers use the [AI Skills CLI](ai-skills-cli.md) to sync the skills they can access without posting them to a public marketplace.

[Request a Skill Gateway demo](https://ascendingdc.com/about/contact-us/?p=https%3A%2F%2Fjarvisregistry.com%2Ffeatures%2Fskill-gateway%2F){ .md-button .md-button--primary }

[See the private skill walkthrough](../walkthroughs/private-skill-lifecycle.md)

## Manage Skills in the Registry

Create a skill in the Registry UI or through the API. You can also import it from Git. Give the skill a version, add tags and choose a category. You can edit, enable or disable it as needs change. Each skill can include its `SKILL.md` file and supporting text or binary files.

The Registry checks each file before it saves it. Use a normalized, relative POSIX path. Each file can be up to 5 MiB. A skill can have up to 200 supporting files, with a combined limit of 10 MiB.

## Govern Access with ACLs

Skills are private by default. An **access control list** is the set of grants for one skill. Each grant defines what a user or group can do with that skill.

| Permission | What it allows |
| --- | --- |
| **VIEW** | List, inspect, and download an accessible skill and its files |
| **EDIT** | Change skill metadata, content, and supporting files |
| **DELETE** | Remove the skill or its supporting files |
| **SHARE** | Manage access for other users or groups |

The creator has all four rights. Other users get only the rights you grant them, directly or through a group. The Registry checks these grants when a user lists or reads skills. A skill the user cannot access will not appear as a sync target.

<span id="import-from-github"></span>

## Import from Git Providers

You can import from any Git provider, including GitHub and GitLab. Skills move from the source repo to the Registry. The Registry never pushes changes back to Git.

The [private skill walkthrough](../walkthroughs/private-skill-lifecycle.md) uses GitHub. See the [GitHub source sync API](../design/skill-sync-source-api.md) for the GitHub App setup and the fields you need.

The Registry finds the commit for your GitHub branch or tag. It fetches a fixed copy and looks for `SKILL.md` in the paths you set. As it unpacks the files, it checks paths, links, file sizes and the size of the expanded data. It checks each skill before it applies the batch in one step. Read the job report to see what failed or was skipped.

### How do I review a GitHub import before sharing it?

With the optional scan worker enabled, a supported GitHub import queues an advisory scan. The worker runs [Cisco Skill Scanner](https://github.com/cisco-ai-defense/skill-scanner) and [NVIDIA SkillSpector](https://github.com/NVIDIA/SkillSpector). Check the [scanner versions for your release](https://github.com/ascending-llc/jarvis-registry/blob/asc0.6.0/docker/skill-scanners/README.md). A **finding** is a reason to inspect the files. Your team decides who may use the skill.

1. Open the skill in the Skills UI. Match the findings to the package version you plan to share.
2. Check [the status of each scan](../design/skill-scan-api.md#6-semantics-the-ui-must-respect). For example, a job can finish even if one tool only ran part of its checks. Read the findings and check the files yourself.
3. Record the version, who reviewed it, the findings and the decision. If you approve that version, grant access to the intended users or groups. Repeat the review when the skill changes.

**Scan results at a glance.** Check the version even if the screen still shows a result. Use these [scan fields](../design/skill-scan-api.md#1-overview) to decide what to do next.

| What you see | What to check |
| --- | --- |
| Pending or scanning | The summary can still show the last run. Wait for the new one. |
| Partial result | Keep the findings. Check which part did not run and why. |
| Stale result | The skill changed since the scan. Ask a team member with EDIT to run it again. |
| Outdated tool | The tool or model has changed. Check which one produced the report. |

For example, suppose a skill that writes release notes now asks to send a file to a new site. Check the change in Git. Does the task need that step? Which file would it send, and who owns the site? If you cannot explain the change, hold the grant and ask the author. Keep the commit ID with the review so the next person can see what you checked. See [NIST’s guidance on reviewing code](https://csrc.nist.gov/pubs/sp/800/218/final) for the broader review process.

## Private Hosting and Governance

Use [least privilege](https://csrc.nist.gov/glossary/term/least_privilege) when you share a skill. Give VIEW to a developer who needs to read and download it. Keep EDIT and SHARE for the people who own those tasks.

- Keep organization-approved skills in a private Registry deployment.
- Scope access per user, group, and skill resource through ACLs.
- Protect source-provider and Registry credentials behind the configured authentication flow.
- Share approved content with developers without publishing private skills to a public marketplace.

**Test setup for a new grant.** Use a test skill and two accounts with the same read scope. Give one account VIEW. Check that the other has no grant, even through a group. Sign in as each user in a clean project. Only the first should be able to fetch the skill. Check a fresh download each time. An old file on disk tells you nothing about the current grant.

![Two users try to fetch the same private skill. Only the user with VIEW should receive a fresh copy.](../img/skill-access-check.webp){ width="720" height="424" loading="lazy" }

## Deliver Skills to Developer Tools

Skill Gateway supports Claude Code, Codex, GitHub Copilot and Cursor. Use the [AI Skills CLI](ai-skills-cli.md) to sync the skills you can access to a personal or project folder. The [CLI repository](https://github.com/ascending-llc/jarvis-registry-cli) covers installation and commands. Follow the setup for your client to check which files it loads. Connecting to an MCP server is a separate step.

## Common Questions

### What is a private skill marketplace?

A **private skill marketplace** is a catalog where your team controls who can get each skill. In Jarvis Skill Gateway, you can write a skill, import it from Git or do both. You control the version, metadata and access without publishing it to a public site.

### Which developer tools can receive Registry skills?

Supported consumers include Claude Code, Codex, GitHub Copilot, and Cursor. See [AI Skills CLI](ai-skills-cli.md) for the documented CLI modes and delivery workflow, and verify loading in the selected client. Skill delivery is distinct from connecting an MCP-compatible client to the gateway.

## Next Steps

- [AI Skills CLI](ai-skills-cli.md) - distribute Registry skills to local developer tools
- [RBAC & Scopes](../design/scopes.md) - understand identity scopes and access control
- [Security Control Design](../design/security-design.md) - see how authentication and ACLs compose
- [GitHub source sync API](../design/skill-sync-source-api.md) - configure repository import and inspect sync jobs
- [Private skill lifecycle walkthrough](../walkthroughs/private-skill-lifecycle.md) - verify import, updates, and access removal
