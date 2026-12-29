<div align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="img/banner-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="img/banner-light.svg">
    <img src="img/banner-light.svg" alt="The AI-native security automation platform." width="85%">
  </picture>
  <h1 align="center">The agentic security automation platform.</h1>

  <br>
</div>

<div align="center">

[![Docs](https://img.shields.io/badge/Docs-docs.tracecat.com-6E7ED8?style=for-the-badge&logo=readthedocs&logoColor=white)](https://docs.tracecat.com)
![Commits](https://img.shields.io/github/commit-activity/m/TracecatHQ/tracecat?style=for-the-badge&logo=github&color=6E7ED8)
![License](https://img.shields.io/badge/License-AGPL%203.0-6E7ED8?style=for-the-badge&logo=agpl)
[![Discord](https://img.shields.io/badge/Discord-Join-5865F2?style=for-the-badge&logo=discord&logoColor=white)](https://discord.gg/H4XZwsYzY4)

</div>

## Introduction

[Tracecat](https://tracecat.com) is the open source security automation platform for teams and AI agents. A unified agentic SOAR, agent builder, and case management platform for AI-native security teams to automate cyber defense. Comes with 100+ out-of-the-box incident response agents and workflows mapped to MITRE D3FEND.

## Core Features

<p align="center">Unlimited agents, cases, lookup tables, and workflows.</p>

<table>
  <tr>
    <td width="50%" valign="top">
      <img src="img/readme/agents.gif" alt="Building an agent preset in Tracecat: adding VirusTotal tools with an approval gate, reviewing subagents, attaching a skill, and publishing a new version" width="100%"/>
      <p align="center"><b>Agents and skills</b> — build custom agents with prompts, tools, MCP, subagents, and skills</p>
    </td>
    <td width="50%" valign="top">
      <img src="img/readme/cases.gif" alt="The Tracecat case list, then a case with an agent-written verdict, timeline, IoCs, and evidence" width="100%"/>
      <p align="center"><b>Case management</b> — track, automate, and resolve incidents with agents</p>
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <img src="img/readme/workflows.gif" alt="A workflow DAG in the Tracecat builder, zoomed out to show every step, then an agent step opened for editing" width="100%"/>
      <p align="center"><b>Workflows</b> — execute deterministic logic with resilience and scale on Temporal</p>
    </td>
    <td width="50%" valign="top">
      <img src="img/readme/tables.gif" alt="Tracecat workspace tables, opening an entities table and an entity observations table" width="100%"/>
      <p align="center"><b>Tables</b> — store and query structured data</p>
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <img src="img/readme/mcp.gif" alt="A Claude Code session that calls Tracecat MCP tools to list and summarize the open critical cases" width="100%"/>
      <p align="center"><b>Tracecat MCP</b> — turn prompts into automations from Claude Code, Codex, Copilot, and more</p>
    </td>
    <td width="50%" valign="top">
      <img src="img/readme/integrations.gif" alt="Tracecat credentials, OAuth integrations, and the hosted MCP server catalog" width="100%"/>
      <p align="center"><b>Integrations</b> — 190+ pre-built connectors (CrowdStrike, Microsoft Sentinel, Splunk, Okta, VirusTotal, Jira, Slack, AWS, and more) and 50+ hosted MCP servers for security tools</p>
    </td>
  </tr>
</table>

## Quick start

### Tracecat Cloud

Sign up at [platform.tracecat.com](https://platform.tracecat.com) or connect your coding agent directly via [Tracecat MCP](https://docs.tracecat.com/automations/tracecat-mcp):

```bash
# Claude Code (then run /mcp to sign in)
claude mcp add -t http tracecat https://platform.tracecat.com/mcp

# OpenAI Codex
codex mcp add tracecat --url https://platform.tracecat.com/mcp
codex mcp login tracecat
```

### Self-hosted (Docker Compose)

Run Tracecat locally with [Docker](https://docs.docker.com/engine/install/) (26.0.0+) and Docker Compose (2.29.0+):

```bash
# Generate .env and secrets
curl -fL -o env.sh https://github.com/TracecatHQ/tracecat/releases/latest/download/env.sh
curl -fL -o .env.example https://github.com/TracecatHQ/tracecat/releases/latest/download/env.example
chmod +x env.sh && ./env.sh

# Download Caddyfile and Docker Compose file
curl -fL -o Caddyfile https://github.com/TracecatHQ/tracecat/releases/latest/download/Caddyfile
curl -fL -o docker-compose.yml https://github.com/TracecatHQ/tracecat/releases/latest/download/docker-compose.yml

# Start Tracecat
docker compose up -d
```

Access Tracecat at `http://localhost` (or your configured `PUBLIC_APP_URL`). See the [Getting Started guide](https://docs.tracecat.com/overview/getting-started) for first-login details and production setup.

## Other Highlights

- **Pre-built MCP servers**: 50+ Tracecat-hosted MCP servers for security operations
- **MCP client**: connect custom agents to any MCP server (remote HTTP / OAuth or local via `npx` / `uvx` commands)
- **[Custom registry](https://docs.tracecat.com/custom-actions/custom-registry)**: sync custom Python and YAML actions from your Git repo into Tracecat
- **Sandboxed**: run untrusted code and agents within `nsjail` sandboxes or `pid` runtimes
- **Durable execution**: built on [Temporal](https://temporal.io) for resilience and scale
- **Variables**: reuse values across workflows and agents
- **No SSO tax**: SAML / OIDC support
- **Free audit logs**: exportable into your SIEM
- **Deploy anywhere**: sign up for [Tracecat Cloud](https://platform.tracecat.com), or [self-host](#deploy-self-hosted) with Docker, AWS Fargate, or Kubernetes. Runs fully [air-gapped](https://docs.tracecat.com/self-hosting/air-gapped).

## Deploy self-hosted

Choose a self-hosted deployment option:

- **[Docker Compose](https://docs.tracecat.com/self-hosting/docker-compose)** — run the full stack on a single host, or scale across nodes with [Docker Swarm](https://docs.tracecat.com/self-hosting/docker-compose#convert-to-docker-swarm)
- **[AWS ECS Fargate](https://docs.tracecat.com/self-hosting/aws-fargate)** — deploy to your AWS account with Terraform (see [AWS deployment tiers](https://docs.tracecat.com/self-hosting/aws-deployment-tiers) for sizing)
- **[Kubernetes (Helm)](https://docs.tracecat.com/self-hosting/kubernetes)** — install the Helm chart on EKS, GKE, or any conformant cluster
- **[Air-gapped](https://docs.tracecat.com/self-hosting/air-gapped)** — deploy on Kubernetes with no runtime internet access

See [Architecture](https://docs.tracecat.com/self-hosting/architecture), [TLS and certificates](https://docs.tracecat.com/self-hosting/tls), and [Security](https://docs.tracecat.com/self-hosting/security) for production setup.

## Resources

- **[Documentation](https://docs.tracecat.com)** — platform guides, core concepts, and administration
- **[Integrations](https://docs.tracecat.com/integrations/overview)** — 190+ pre-built security and IT connectors
- **[Built-in content](content/builtin)** — 200+ pre-built workflows, 130+ response actions, and agent skills in this repository
- **[Tracecat MCP](https://docs.tracecat.com/automations/tracecat-mcp)** — connect Claude Code, OpenAI Codex, GitHub Copilot, or Cursor
- **[API Reference](https://docs.tracecat.com/api-reference/authentication)** — REST API and OpenAPI schema
- **[Community Discord](https://discord.gg/H4XZwsYzY4)** — questions, feedback, and community support

## Enterprise Edition

- **Multi-tenant**: isolate different teams and dev / prod environments into workspaces
- **Fine-grained access control**: RBAC, ABAC, OAuth2.0 scopes for humans and agents
- **Human-in-the-loop**: review and approve sensitive tool calls from a unified inbox, Slack, or email
- **Workspace version control**: sync workflows, agents, and table schemas to GitHub, GitLab, Bitbucket, etc.
- **Metrics and monitoring**: for workflows, agents, and cases

## Open Source vs Enterprise

This repo is available under the [AGPL-3.0 license](https://github.com/TracecatHQ/tracecat/blob/main/LICENSE) except for:

- Code under the `packages/tracecat-ee` directory
- Code that gates `ee` features

These exceptions fall under Tracecat's paid EE (Enterprise Edition) license. Code that falls under the above exceptions must not be redistributed, sold, used in production, or otherwise commercialized without permission.

> [!NOTE]
> Tracecat Enterprise is available as managed Cloud with US or EU hosting, or as a self-hosted deployment with dedicated support.
> [Book a demo today](https://www.tracecat.com/contact).

## Community

Have questions? Feedback? Come hang out with us in the [Tracecat Community Discord](https://discord.gg/H4XZwsYzY4).

## Tech Stack

- Backend: Python with FastAPI, SQLAlchemy, Pydantic, uv
- Frontend: Next.js with TypeScript, React Query, Shadcn UI
- Durable workflows and jobs: Temporal
- Sandbox: nsjail
- Database: PostgreSQL
- Object store: S3-compatible

## Contributors

Thank you all our amazing contributors for contributing code, integrations, docs, and support. Open source is only possible because of you.
Check out our [Contribution Guide](CONTRIBUTING.md) for more information.

<a href="https://github.com/TracecatHQ/tracecat/graphs/contributors">
  <img src="https://contrib.rocks/image?repo=TracecatHQ/tracecat" />
</a>

<br>
<br>

<div align="center">

  <sub>**`Tracecat`** is distributed under [**AGPL-3.0**](https://github.com/TracecatHQ/tracecat/blob/main/LICENSE)</sub>

</div>
