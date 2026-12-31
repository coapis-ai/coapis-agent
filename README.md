<div align="center">

# CoApis

**Enterprise-grade platform for orchestrating, governing, and evolving AI agents**

[![License](https://img.shields.io/badge/License-Apache%202.0-blue.svg)](LICENSE)
[![Version](https://img.shields.io/github/v/tag/coapis-ai/coapis-agent?label=Version&sort=semver&color=green)](https://github.com/coapis-ai/coapis-agent/releases)
[![Python](https://img.shields.io/badge/Python-3.11%20--%203.13-blue.svg?logo=python&logoColor=white)](https://www.python.org/downloads/)
[![Docker](https://img.shields.io/badge/Docker-Ready-2496ED.svg?logo=docker&logoColor=white)](https://github.com/coapis-ai/coapis-agent/pkgs/container/server)
[![GitHub Stars](https://img.shields.io/github/stars/coapis-ai/coapis-agent?style=social)](https://github.com/coapis-ai/coapis-agent)

[中文](./README_zh.md) | **English**

<img src="brand/logo/logo-icon-v5-512.png" alt="CoApis" width="110">

[Website](https://coapis.cn) · [Documentation](https://coapis.cn/docs) · [Quick Start](#-quick-start) · [CoApis API](./docs/coapis-api-v1.md)

</div>

---

## What is CoApis?

CoApis is a **self-hosted, enterprise-grade, multi-user AI agent platform**. Instead of handing everyone a separate chatbot account, CoApis gives your organization **one deployment that your whole team shares** — and that keeps getting smarter the more it is used: agents remember context, accumulate governed experience, and crystallize reusable skills over time. All state lives on your own servers.

## Why CoApis? Six pillars

### 🏢 Enterprise-grade agent intelligence

- Plan-driven task execution with **live progress cards** in chat, not blind one-shot answers
- Tool guard with content-level risk grading, command whitelists, and **approval flows** before anything mutating runs
- An optional decision-model layer for advice and ranking — **never a hard dependency**: every core path has a rule-based fallback and keeps working when it is unavailable
- Full audit trail, token-usage accounting, and an admin console to govern what every agent may do

### 👥 Multi-user by design

- **Per-user isolated workspaces**: files, sessions, uploads, and memory never cross user boundaries
- Scene agents (shared knowledge, isolated memory) plus personal user agents per member
- Role-based access control and trust levels; one console to manage users, agents, and quotas
- Shared experience pool with intent-filtered, freshness-aware recall — the organization learns, individuals stay private

### 🚀 One deployment, many users

- A single Docker Compose stack serves the entire team: **web console, 15+ chat channels, and an OpenAI-compatible API** from the same agent core
- **Shared runtime pool** for extensions: skills, MCP servers, tools, and dependencies install once and serve everyone
- Model providers (OpenAI, Qwen, Claude, Ollama, any OpenAI-compatible endpoint) configured once in the admin console
- All state on your server — nothing phones home, nothing is per-seat

### 🔒 Security isolation

- Tool-layer **path-scope whitelist**: absolute paths outside a user's own roots are refused at the tool boundary
- **Fail-closed tool sandbox**: when the sandbox cannot be initialized, mutating tools are rejected outright instead of silently running unguarded
- AST sandbox for code execution, secret separation, and per-workspace resource limits
- CoApis API key governance: IP/Origin allowlists, quotas, and rate limits

### 🧬 Multi-level evolution

- Layered memory: session context → working notes → long-term knowledge
- Experience distillation from sessions, with **freshness-aware decay** so stale knowledge fades on its own
- Important decisions **solidify into agent instruction files** over time
- Reusable skills crystallize from repeated workflows — the platform compounds in value

### 🤝 Collaborative intelligence

- Multi-agent collaboration and **sub-agent dispatch** inside a single task
- Scene playbooks (47 built-in) bind knowledge bases, MCP servers, and models per business scene
- Chat channels where several agents and humans cooperate in one thread
- External system integration: approval handoffs, OpenID binding, and an integration manual for your own stack

## Core capabilities at a glance

- Extensible tool ecosystem with **MCP (Model Context Protocol)** support and a governed dependency installer (online + offline)
- Built-in domain skill library: legal, finance, medical, government, education, engineering, office work, and more
- Browser automation, document processing (Word / Excel / PPT / PDF), web search, and governed code execution

## Multi-channel access

Meet your agents wherever your team works — **15+ channels** out of the box:

**Web Console** · **WeCom (企业微信)** · **DingTalk (钉钉)** · **Feishu (飞书)** · **WeChat (微信)** · **QQ** · **Telegram** · **Discord** · **Matrix** · **Mattermost** · **MQTT** · **SIP voice** · **iMessage** · **OneBot** · and more

Every channel shares the same agent core, memory, and governance.

## CoApis API

CoApis exposes an **OpenAI-compatible API** so your own systems can plug into the same agents:

- `POST /api/coapisapi/v1/chat/completions` — streaming (SSE) and non-streaming
- File upload, usage query, and scene info endpoints
- `X-API-Key` authentication with allowlists, quotas, and rate limits

> Shipped with the v2.0.0 source release. Full manual: [docs/coapis-api-v1.md](./docs/coapis-api-v1.md)

## Screenshots

| My Space | Skills | Agent Management |
|:---:|:---:|:---:|
| ![My Space](docs/screenshots/03-myspace.png) | ![Skills](docs/screenshots/04-skills.png) | ![Agents](docs/screenshots/10-agent-mgmt.png) |

## Architecture

- `server/` — FastAPI backend (Python 3.11–3.13): REST API, agent runtime, channels, CoApis API, evolution engine
- `client/` — React single-page console, built into the server image and served by the backend
- `docker/` — compose files for dev and production; the root `docker-compose.yml` runs a single production container
- All state lives on your server: per-user file workspaces, session data, and the shared experience pool

## 🚀 Quick Start

### One-line install (recommended)

```bash
curl -fsSL https://raw.githubusercontent.com/coapis-ai/coapis-agent/main/install.sh | bash
```

The installer detects and installs Docker, downloads the compose and env files, pulls the image, and starts the service.

### Manual (Docker Compose)

```bash
# 1. Pick the image tag. Pinned release tags appear on the Releases page
#    once published; "latest" tracks the most recent published image.
export COAPIS_IMAGE=ghcr.io/coapis-ai/coapis-agent/server:latest

# 2. Fetch the compose and env files
wget https://raw.githubusercontent.com/coapis-ai/coapis-agent/main/docker-compose.yml
wget -O .env https://raw.githubusercontent.com/coapis-ai/coapis-agent/main/.env.example

# 3. Start
docker compose up -d

# 4. Verify
curl http://localhost:4208/api/health
```

Then open **http://localhost:4208** and sign in with `admin / admin123`.
**Change the default password immediately after first login.**

📖 More: [QUICKSTART.md](./QUICKSTART.md) · [DEPLOYMENT.md](./DEPLOYMENT.md) · [Source install](./docs/SOURCE_INSTALL_MANUAL.md)

## Documentation

| I want to… | Read |
|---|---|
| Get running in minutes | [QUICKSTART.md](./QUICKSTART.md) |
| Deploy, upgrade, troubleshoot | [DEPLOYMENT.md](./DEPLOYMENT.md) · [ENTERPRISE_DEPLOYMENT.md](./ENTERPRISE_DEPLOYMENT.md) |
| Build from source | [docs/SOURCE_INSTALL_MANUAL.md](./docs/SOURCE_INSTALL_MANUAL.md) |
| Integrate the CoApis API | [docs/coapis-api-v1.md](./docs/coapis-api-v1.md) |
| Embed chat into my site | [docs/embedded-chat.md](./docs/embedded-chat.md) |
| Extend or hack the platform | [Developer guides](./docs/developer/) |
| End-user help | [Help Center](./docs/help-html/index.html) |
| Product overview | [docs/marketing/](./docs/marketing/) · [coapis.cn](https://coapis.cn) |
| What changed | [CHANGELOG.md](./CHANGELOG.md) |

## Configuration

Copy `.env.example` (repo root) to `.env` next to `docker-compose.yml`. Key variables:

| Variable | Default | Description |
|---|---|---|
| `COAPIS_IMAGE` | *(required)* | Server image, e.g. `ghcr.io/coapis-ai/coapis-agent/server:latest` |
| `COAPIS_SERVER_PORT` | `4208` | Host port for the web console and API |
| `COAPIS_WORKING_DIR` | `/apps/ai/coapis` | Data directory (workspaces, sessions, uploads) |

Model providers (OpenAI, Qwen, Claude, Ollama, any OpenAI-compatible endpoint) are configured in the admin console after first login.

## 🤝 Contributing

Contributions are welcome — code, documentation, bug reports, and ideas. Please read [CONTRIBUTING.md](./CONTRIBUTING.md) and the [Code of Conduct](./CODE_OF_CONDUCT.md). For security issues, see [SECURITY.md](./SECURITY.md).

## 🌟 Star History

[![Star History Chart](https://api.star-history.com/svg?repos=coapis-ai/coapis-agent&type=Date)](https://star-history.com/#coapis-ai/coapis-agent&Date)

## 💬 Community

- **Website**: [coapis.cn](https://coapis.cn)
- **GitHub**: [coapis-ai/coapis-agent](https://github.com/coapis-ai/coapis-agent)
- **Gitee**: [ouerlai/coapis-agent](https://gitee.com/ouerlai/coapis-agent) (for users in China)
- **Discussions**: [GitHub Discussions](https://github.com/coapis-ai/coapis-agent/discussions)

## 🙏 Acknowledgments

Chat UI components are based on the open-source [AgentScope](https://github.com/modelscope/agentscope) ecosystem (`@agentscope-ai/chat`). Thanks to the ModelScope team at Alibaba for their contributions.

## 📄 License

[Apache License 2.0](./LICENSE) · Copyright 2026 蜜蜂 & CoApis Contributors

---

<div align="center">

**Why "CoApis"?** — **Co** (collaboration) + **Apis** (Latin for *bee*): a swarm working together to build an enterprise-grade agent platform.

**If CoApis helps your team, give us a ⭐ on [GitHub](https://github.com/coapis-ai/coapis-agent)!**