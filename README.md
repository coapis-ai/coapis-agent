<div align="center">

# CoApis

**Enterprise-grade platform for orchestrating, governing, and evolving AI agents**

[![License](https://img.shields.io/badge/License-Apache%202.0-blue.svg)](LICENSE)
[![Version](https://img.shields.io/badge/Version-v1.3.13-green.svg)](https://github.com/coapis-ai/coapis-agent/releases)
[![Python](https://img.shields.io/badge/Python-3.11%20--%203.13-blue.svg?logo=python&logoColor=white)](https://www.python.org/downloads/)
[![Docker](https://img.shields.io/badge/Docker-Ready-2496ED.svg?logo=docker&logoColor=white)](https://github.com/coapis-ai/coapis-agent/pkgs/container/server)
[![GitHub Stars](https://img.shields.io/github/stars/coapis-ai/coapis-agent?style=social)](https://github.com/coapis-ai/coapis-agent)

中文 | **English**

<img src="brand/logo/logo-icon-v5-512.png" alt="CoApis" width="110">

[Website](https://coapis.cn) · [Documentation](https://coapis.cn/docs) · [Quick Start](#-quick-start) · [CoApis API](./docs/coapis-api-v1.md)

</div>

---

## What is CoApis?

CoApis is a **self-hosted, multi-user AI agent platform** for enterprises and teams. Instead of handing everyone a separate chatbot account, CoApis gives your organization one AI capability hub that you own and operate:

- **One platform, many agents** — manage, orchestrate, and govern multiple agents, with shared experience and isolated private workspaces.
- **Private by default** — conversations, files, and memory stay on your own servers.
- **It grows with your team** — agents remember context, accumulate experience, and crystallize reusable skills over time.

## Core capabilities

### 🎭 Orchestration

- Scene agents and personal user agents; each scene can bind its own knowledge base, MCP servers, and models
- Plan-driven task execution with live progress cards in chat
- 47 built-in scene playbooks covering common business workflows
- Multi-agent collaboration and sub-agent dispatch

### 🧰 Tools & skills

- Extensible tool ecosystem with **MCP (Model Context Protocol)** support
- Built-in domain skill library: legal, finance, medical, government, education, engineering, office work, and more
- Browser automation, document processing (Word / Excel / PPT / PDF), web search, and governed code execution

### 🧠 Evolution & memory

- Multi-layer memory with freshness-aware recall and intent filtering
- Session experiences are automatically distilled into reusable knowledge
- Agent instructions solidify over time — the platform gets smarter the more your team uses it

### 🛡️ Governance & security

- Role-based access control with per-user isolated workspaces
- Tool guard with content-level risk grading and command whitelists
- Approval flows, full audit trail, and token-usage accounting
- CoApis API key governance: IP/Origin allowlists, quotas, and rate limits

## Multi-channel access

Meet your agents wherever your team works — **15+ channels** out of the box:

**Web Console** · **WeCom (企业微信)** · **DingTalk (钉钉)** · **Feishu (飞书)** · **WeChat (微信)** · **QQ** · **Telegram** · **Discord** · **Matrix** · **Mattermost** · **MQTT** · **SIP voice** · **iMessage** · **OneBot** · and more

Every channel shares the same agent core, memory, and governance.

## CoApis API

CoApis exposes an **OpenAI-compatible API** so your own systems can plug into the same agents:

- `POST /api/coapisapi/v1/chat/completions` — streaming (SSE) and non-streaming
- File upload, usage query, and scene info endpoints
- `X-API-Key` authentication with allowlists, quotas, and rate limits

> Landed on `main`; ships with the release after v1.3.13. Full manual: [docs/coapis-api-v1.md](./docs/coapis-api-v1.md)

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
# 1. Pick a release (all versions: https://github.com/coapis-ai/coapis-agent/pkgs/container/server)
export COAPIS_IMAGE=ghcr.io/coapis-ai/coapis-agent/server:v1.3.13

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
| Extend or hack the platform | [二次开发指南](./docs/developer/二次开发指南.md) · [API reference](./docs/developer/API参考.md) |
| End-user help | [Help Center](./docs/help-html/index.html) |
| Product overview | [docs/marketing/](./docs/marketing/) · [coapis.cn](https://coapis.cn) |
| What changed | [CHANGELOG.md](./CHANGELOG.md) |

## Configuration

Copy `.env.example` (repo root) to `.env` next to `docker-compose.yml`. Key variables:

| Variable | Default | Description |
|---|---|---|
| `COAPIS_IMAGE` | *(required)* | Server image, e.g. `ghcr.io/coapis-ai/coapis-agent/server:v1.3.13` |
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

</div>