<div align="center">
<img src="docs/img/jarvis_vertical_logo_w_text_light_bkg.svg" alt="Jarvis Registry Logo" width="100%">

**Connect any AI copilot or autonomous agent to your enterprise tools — through a single, secure MCP gateway with built-in identity, access control, and full observability.**

[![License](https://img.shields.io/github/license/ascending-llc/jarvis-registry?style=flat)](https://github.com/ascending-llc/jarvis-registry/blob/main/LICENSE)
[![GitHub release](https://img.shields.io/github/v/release/ascending-llc/jarvis-registry?style=flat&logo=github)](https://github.com/ascending-llc/jarvis-registry/releases)

[🚀 Quick Start](#quick-start) | [📖 Documentation](https://jarvisregistry.com/) | [🎬 Demo](https://youtu.be/EUqWc_mAaXs) | [🌐 Website](https://ascendingdc.com/jarvis-ai/jarvis-registry/) | [Request a live demo](https://ascendingdc.com/about/contact-us/?p=https%3A%2F%2Fgithub.com%2Fascending-llc%2Fjarvis-registry)

</div>

---

## What is Jarvis Registry?

**Jarvis Registry** is an open-source, enterprise-grade **MCP (Model Context Protocol) and A2A Agent Gateway and Workflow Orchestration platform** built by [ASCENDING Inc](https://ascendingdc.com/jarvis-ai/).

It solves one of the hardest problems in enterprise AI: giving AI copilots and autonomous agents **secure, governed access** to internal tools and data — without fragmented integrations or security blind spots.

| Capability | Description |
|---|---|
| **MCP Gateway & Reverse Proxy** | Single authenticated entry point for all AI clients and agents using MCP over SSE or Streamable HTTP |
| **AI Copilot Integration** | Connect Cursor, Claude Desktop, GitHub Copilot, VS Code, and any MCP-compatible copilot to enterprise tools |
| **A2A Agent Orchestration** | Register and manage autonomous agents; orchestrator agents coordinate worker agents through the same secure gateway |
| **Identity & Access Management** | OAuth 2.0/OIDC with Keycloak, Amazon Cognito, and Microsoft Entra ID — no custom auth code needed |
| **Access Control** | Role scopes and resource ACLs control registered-server access; server-wide tool disabling is a separate gateway setting |
| **Skill & Context-Based Discovery** | Semantic search over skills, descriptions, and tags so agents and copilots find the right MCP server or A2A agent at runtime |
| **Audit & Observability** | Full request logging, OpenTelemetry tracing, and Prometheus metrics |

---

<div align="center">
  <a href="https://youtu.be/EUqWc_mAaXs">
    <img src="https://img.youtube.com/vi/EUqWc_mAaXs/maxresdefault.jpg" alt="Watch Jarvis Registry Demo on YouTube" width="640" />
  </a>
  <p><em>▶ Watch the demo — click to open on YouTube</em></p>
</div>

---

## Private agent skills and access checks

Jarvis Skill Gateway is the private agent skill registry within Jarvis Registry for coding teams that want a customer-operated catalog alongside MCP and agent governance. It manages complete `SKILL.md` packages and individual skill permissions for users and groups. Developers authenticate with the [AI Skills CLI](docs/features/ai-skills-cli.md) to sync accessible packages to Claude Code, Codex, Cursor and GitHub Copilot.

For production deployment on AWS, start with the [AWS Quickstart (Terraform & EKS)](docs/deploy-aws-quickstart.md) and see the [Deployment Component Reference](docs/deployment-guide.md) (including Azure AKS notes); Docker Compose is the local starting point. Keep content review in Git, import the reviewed revision into Registry, and verify the installed package in the coding client.

| Engineering question | Guide |
|---|---|
| Is Git enough, or do we need per-skill sharing and central distribution? | [Git repository or private agent skill registry?](docs/walkthroughs/git-vs-private-skill-registry.md) |
| Does MCP server access stop a caller who already knows the server ID and tool name? | [MCP access control: test user permissions](docs/walkthroughs/mcp-access-control.md) |
| How do approved private skills reach developers, receive updates and lose access? | [Private skill import, updates and access removal](docs/walkthroughs/private-skill-lifecycle.md) |

These guides include concrete checks and sample files. Skill delivery is separate from MCP tool authorization; removing Registry access does not erase independent downloaded copies.

## Quick Start

```bash
# Clone the repository
git clone https://github.com/ascending-llc/jarvis-registry.git
cd jarvis-registry

# Copy and configure environment
cp .env.example .env
# Edit .env with your identity provider credentials

# Setup Python Virtual Environment
uv sync --all-packages
source .venv/bin/activate

# Start all services
docker compose --profile full up -d

# Open the registry UI
open http://localhost:80
```

See the full [Get Started guide](docs/quick-start.md) for detailed instructions.

## Documentation

Full documentation is available at **[jarvisregistry.com](https://jarvisregistry.com)**:

| Section | Description |
|---|---|
| [Why Use Registry](https://jarvisregistry.com/FEATURES/) | Benefits, use cases, and competitive advantages |
| [Get Started](https://jarvisregistry.com/quick-start/) | Installation, configuration, and first run |
| [Core Features](https://jarvisregistry.com/features/auth-server/) | IDP integration, MCP/A2A registry, federation |
| [Architecture & Design](https://jarvisregistry.com/design/security-design/) | Security, RBAC, ACL, agent workflow, federation |
| [Project](https://jarvisregistry.com/CONTRIBUTING/) | Contributing, license, and code of conduct |

---

## Deployment

Cloud-native deployment guides are available for:

- **AWS** — [EKS Quickstart (Terraform)](docs/deploy-aws-quickstart.md) & [Bring Your Own Databases](docs/deploy-databases.md)
- **Azure** — [AKS Component Reference](docs/deployment-guide.md)
- **GCP** — GKE
- **Docker Compose** — Full local stack in under 5 minutes

---

## Contributing

We welcome contributions! Please read our [Contributing Guide](CONTRIBUTING.md) and [Code of Conduct](CODE_OF_CONDUCT.md) before submitting pull requests.

For security vulnerabilities, see [SECURITY.md](SECURITY.md) — do **not** open a public issue.

---

## Acknowledgments

Jarvis Registry builds upon the excellent foundational work of the [agentic-community/mcp-gateway-registry](https://github.com/agentic-community/mcp-gateway-registry) project. We are grateful to those contributors for establishing the core MCP gateway patterns that made this enterprise evolution possible.

---

## License

Licensed under the Apache 2.0 License — see the [LICENSE](LICENSE) file for details.

---

## Star History

<div align="center">

[![Star History Chart](https://api.star-history.com/chart?repos=ascending-llc/jarvis-registry&type=date&legend=top-left&sealed_token=LAdDtlKrSN-LqVGsdUYveTcE0gB-kYxMH7fj2pUfa1UClilq9YPD_HYKgtGokeeqGefFmO-NQGrkrW603D2X0n2siW4C6Q6yl4EvG9r1OIZnvGhJwDE3rxzXNypJjbxpwKpInTiFZCREdN7qMMlOkHeLadg-Y7Lvrk8dRs8X_fWAiXPROIMScqOslRcd)](https://www.star-history.com/?repos=ascending-llc%2Fjarvis-registry&type=date&legend=top-left)

</div>

---

<div align="center">

**⭐ Star this repository if it helps your organization!**

[Get Started](docs/quick-start.md) | [Documentation](https://jarvisregistry.com/) | [Website](https://ascendingdc.com/jarvis-ai/) | [YouTube](https://www.youtube.com/channel/UCi5_sn38igXkk-4hsR0JGtw) | [LinkedIn](https://www.linkedin.com/company/ascendingllc/mycompany/)

</div>
