# CoApis-agent Source Installation Help Manual

> **Version**: Based on current code analysis (`master` branch, commit `57ac222`)
> **Generated**: 2026-07-02
> **Author**: Paw
> **Status**: 📋 Required reading before installation — analysis only; no code was modified

---

## 1. Environment Requirements

### 1.1 System Requirements

| Component | Minimum | Recommended | Notes |
|------|---------|---------|------|
| Python | 3.10 | **3.11** | The Dockerfile uses `python:3.11-slim`; 3.12 is not verified |
| Node.js | 16.x | **18.x+** | Required for the frontend build |
| npm | 8.x | **10.x+** | Frontend dependency installation |
| Git | 2.x | latest | Code cloning |
| Docker | 20.10+ | latest | Container deployment (optional) |
| Docker Compose | v2 | latest | Container orchestration (optional) |
| Disk space | 10GB | 20GB+ | Includes dependencies, frontend build, and runtime data |
| Memory | 4GB | 8GB+ | Compilation + runtime |

### 1.2 OS Compatibility

| OS | Status | Notes |
|------|------|------|
| Linux (Ubuntu/Debian) | ✅ Fully supported | Preferred platform |
| Linux (CentOS/RHEL) | ✅ Fully supported | Requires the EPEL repository |
| macOS | ✅ Fully supported | Requires Xcode CLI Tools |
| Windows | ⚠️ Partially supported | Requires WSL2; native Windows is not verified |

### 1.3 System Dependencies (Linux)

System packages preinstalled in the Dockerfile:

```bash
# Basic build tools
build-essential
libssl-dev
libffi-dev

# Multimedia processing
ffmpeg

# System tools
curl
git
xclip

# Playwright browser dependencies (optional, only needed for browser automation)
libnss3
libnspr4
libatk1.0-0
libatk-bridge2.0-0
libcups2
libdrm2
libdbus-1-3
libxkbcommon0
libxcomposite1
libxdamage1
libxfixes3
libxrandr2
libgbm1
libpango-1.0-0
libcairo2
libasound2
libatspi2.0-0
libwayland-client0
```

**Install command** (Ubuntu/Debian):
```bash
sudo apt-get update && sudo apt-get install -y \
    build-essential libssl-dev libffi-dev \
    curl git ffmpeg xclip
```

---

## 2. Installation Methods Overview

CoApis offers three installation methods:

### 2.1 Method 1: Source Installation (pip install -e .)

**Use cases**: local development, debugging, custom deployments

```bash
cd /path/to/coapis-agent/server
pip install -e .
```

**Pros**: editable mode; code changes take effect immediately
**Cons**: dependency conflicts must be handled manually

### 2.2 Method 2: Docker Source Build

**Use cases**: production deployments, standardized environments

```bash
cd /path/to/coapis-agent/docker
docker compose -f docker-compose.build.yml up -d --build
```

**Pros**: environment isolation, reproducible
**Cons**: long build time (~10-20 minutes)

### 2.3 Method 3: One-Click Install Script

**Use cases**: quick trials, standard deployments

```bash
curl -fsSL https://raw.githubusercontent.com/coapis-ai/coapis-agent/main/install.sh | bash
# or
bash install.sh --source
```

**Pros**: highly automated
**Cons**: limited customization

---

## 3. Detailed Source Installation Steps

### 3.1 Get the Code

```bash
# Method 1: clone from GitHub
git clone https://github.com/coapis/coapis.git
cd coapis

# Method 2: clone from Gitee (recommended in China)
git clone https://gitee.com/ouerlai/coapis-agent.git
cd coapis-agent
```

### 3.2 Directory Structure

```
coapis-agent/
├── server/                    ← Backend Python project (core)
│   ├── coapis/               ← Main Python package
│   │   ├── cli/              ← CLI commands (coapis init, coapis app, etc.)
│   │   ├── agents/           ← Agent management
│   │   ├── app/              ← Application layer (channels, routing, message handling)
│   │   ├── config/           ← Configuration management
│   │   ├── providers/        ← AI providers (OpenAI, DashScope, etc.)
│   │   ├── skills/           ← Built-in skills
│   │   ├── tools/            ← Tool suite
│   │   ├── security/         ← Security module
│   │   ├── constant.py       ← Global constants (WORKING_DIR, etc.)
│   │   └── __init__.py       ← Entry point (loads environment variables)
│   ├── pyproject.toml        ← Package definition (43 direct dependencies + 12 extras groups; authoritative source)
│   ├── requirements.txt      ← Core dependency mirror (43 items, item-by-item identical to pyproject) + commented optional block
│   ├── constraints.txt       ← CVE security constraints (used with pip -c)
│   ├── setup.py              ← setuptools entry
│   └── deploy/               ← Deployment scripts
│       ├── Dockerfile        ← Dockerfile for source builds
│       ├── entrypoint.sh     ← Container entrypoint script
│       └── init_workspace.sh ← Workspace initialization
├── client/                    ← Frontend React project
│   ├── src/                  ← Source code
│   ├── dist/                 ← Build artifacts (copied into the backend by the Dockerfile)
│   └── package.json          ← Frontend dependencies
├── docker/                    ← Docker configuration
│   ├── docker-compose.build.yml  ← Source build orchestration
│   ├── docker-compose.yml        ← Standard deployment orchestration
│   └── .env.example            ← Environment variable template
└── install.sh                 ← One-click install script
```

### 3.3 Install Python Dependencies

#### 3.3.1 Standard Installation (Recommended)

```bash
cd server
pip install -c constraints.txt -e .
```

This installs the **43 direct dependencies** declared in `pyproject.toml` and applies the CVE security constraints from `constraints.txt`.

#### 3.3.2 Full Installation (With Optional Features)

```bash
cd server
pip install -c constraints.txt -e ".[channels,wecom,browser,documents,search,matrix]"
```

The core dependencies in `requirements.txt` are **item-by-item identical** to `pyproject.toml` (43 items); the two are equivalent, so either one alone is sufficient. The commented block at the end of the file corresponds to the various extras, and `pip install -r` will not install commented items.
See [Section 5: Dependency Manifest](#5-dependency-manifest).

#### 3.3.3 Install Channel Dependencies As Needed

If you only need specific channels, you can install only the corresponding dependencies:

```bash
# DingTalk only
pip install dingtalk-stream alibabacloud-dingtalk alibabacloud-tea-openapi

# Feishu (Lark) only
pip install lark-oapi

# Discord only
pip install discord-py

# WeCom (Enterprise WeChat) only
pip install wecom-aibot-python-sdk==1.0.2

# Telegram only
pip install python-telegram-bot

# Matrix only
pip install matrix-nio

# Browser automation
pip install playwright browser-use
```

### 3.4 Build the Frontend (Optional)

Frontend build artifacts are copied into the `coapis/console/` directory so the backend can serve the Web UI.

```bash
cd client
npm install          # Install frontend dependencies
npm run build        # Build the production version
```

⚠️ **Note**: If you do not need the Web UI, you can skip this step. CLI mode does not depend on the frontend.

### 3.5 Initialize the System

After installation, run the initialization command:

```bash
# Method 1: interactive initialization (recommended for first use)
coapis init

# Method 2: quick initialization (uses default values)
coapis init --defaults --accept-security
```

Initialization steps:
1. Creates the directory structure (`WORKING_DIR/system/`, `workspaces/`, `agents/`, `skills/`, etc.)
2. Creates the `config.json` configuration file
3. Creates the `HEARTBEAT.md` heartbeat configuration
4. Creates the default agent (`global_default`)
5. Creates the QA agent (`global_qa_agent`)
6. Initializes the skill pool
7. Configures AI providers (interactive)
8. Configures channels (interactive)

### 3.6 Configure Environment Variables

Create a `.env` file in the project root (`coapis-agent/.env`):

```bash
# ── Basic configuration ──
COAPIS_WORKING_DIR=/data/coapis
COAPIS_LOG_LEVEL=info
COAPIS_VERSION=1.3.13

# ── AI providers ──
OPENAI_API_KEY=sk-xxxxxxxx
OPENAI_API_BASE=https://api.openai.com/v1

# ── Channel configuration (as needed) ──
# DINGTALK_APP_KEY=xxx
# DINGTALK_APP_SECRET=xxx
```

### 3.7 Start the Services

```bash
# Method 1: start via CLI
coapis app start

# Method 2: start directly with Python
cd server
python -m coapis app start

# Method 3: start directly with uvicorn
cd server
uvicorn coapis.app.main:app --host 0.0.0.0 --port 8000
```

---

## 4. Environment Variable Reference

### 4.1 Core Environment Variables

| Variable | Required | Default | Description |
|------|------|--------|------|
| `COAPIS_WORKING_DIR` | Recommended | `~/.coapis` | Working directory (runtime data storage) |
| `COAPIS_LOG_LEVEL` | No | `info` | Log level |
| `COAPIS_VERSION` | No | `0.0.0-dev` | Version number |
| `COAPIS_SERVER_PORT` | No | `4208` | Service port (Docker mapping) |

### 4.2 AI Provider Environment Variables

| Variable | Required | Description |
|------|------|------|
| `OPENAI_API_KEY` | Yes* | OpenAI-compatible API key |
| `OPENAI_API_BASE` | No | API address (supports vLLM, Ollama, etc.) |
| `DASHSCOPE_BASE_URL` | No | Alibaba Cloud DashScope API address |
| `COAPIS_LLM_MAX_CONCURRENT` | No | Maximum concurrency (default 10) |
| `COAPIS_LLM_MAX_RETRIES` | No | Maximum retries (default 3) |

*At least one AI provider configuration is required

### 4.3 Channel Environment Variables

| Channel | Variable | Description |
|------|------|------|
| DingTalk | `DINGTALK_APP_KEY` / `DINGTALK_APP_SECRET` | DingTalk bot credentials |
| Feishu (Lark) | `LARK_APP_ID` / `LARK_APP_SECRET` | Feishu app credentials |
| Discord | `DISCORD_BOT_TOKEN` | Discord bot token |
| WeCom (Enterprise WeChat) | Configured in `envs.json` | WeCom credentials |
| Telegram | `TELEGRAM_BOT_TOKEN` | Telegram bot token |

---

## 5. Dependency Manifest

### 5.1 Relationship Between pyproject.toml and requirements.txt

The two **mirror the core dependencies item by item** (43 items each); either one alone is sufficient for a complete installation, so there is no question of "which file is missing dependencies".

| File | Role | Description |
|------|------|------|
| `pyproject.toml` | Authoritative source (read by `pip install -e .`) | 43 core dependencies + 12 extras groups |
| `requirements.txt` | Mirror + optional block | Core 43 items identical to pyproject; the commented block at the end corresponds to extras, and `pip install -r` will not install commented items |

Extras overview (`pip install -e ".[name]"`):

| extras | Contents | Consequence if missing |
|--------|------|---------|
| `channels` | Discord/DingTalk/Feishu/Telegram/Twilio/Matrix SDK | Corresponding channels unavailable |
| `wecom` | WeCom SDK (public PyPI, verified 1.0.2) | WeCom channel unavailable |
| `browser` | playwright + browser-use | Browser tools unavailable (run `playwright install chromium` after installation) |
| `documents` | pymupdf4llm / python-pptx / openpyxl / python-docx | PDF/PPTX/XLSX/DOCX reading unavailable (lazy-loaded; does not affect startup) |
| `search` | duckduckgo_search | Corresponding search backend unavailable |
| `matrix` | markdown-it-py / linkify-it-py | Matrix rich text degrades to plain text |
| `local` / `whisper` / `sip` / `sip-livekit` | Local models / voice / VoIP | Corresponding features unavailable |
| `dev` | pytest / pytest-asyncio / pytest-cov / hypothesis / pre-commit | Testing and pre-commit |

For the consistency verification method, see `tech_docs/dependency-env-audit-2026-10-09.md`.

### 5.2 Implicitly Required Packages (Now Explicitly Declared; No Manual Installation Needed)

These packages are **module-level imports** in the source code but were previously not listed in the dependency manifests — a clean environment would crash right after installation. They are now all declared:

| Dependency | Declared via | Why required | Symptom if missing |
|------|---------|-----------|---------|
| `greenlet` | `sqlalchemy[asyncio]>=2.0` | Required by the SQLAlchemy asyncio layer (the `agentscope.memory` import chain) | `import agentscope` raises `ImportError` directly; the app cannot start |
| `tqdm` | `tqdm>=4.0` | Module-level import in `agentscope.evaluate` | `import agentscope` raises `ModuleNotFoundError` directly |
| `typing_extensions` | `typing_extensions>=4.6` | Direct module-level import in `agents/schema.py` | `ModuleNotFoundError` |
| `tzdata` | `tzdata>=2024.1` | Time zone data (slim images/Windows) | `ZoneInfoNotFoundError` |
| `python-socks` | `python-socks>=2.5.3` | Proxy support | Proxy channel connection failures |

> Note: the `try/except` in `agents/memory` swallows `ImportError` — such missing packages manifest at runtime as **silently disabled features** (no errors, missing functionality), which is harder to discover than a startup crash.

### 5.3 Recommended Installation Method

```bash
cd server

# Core installation + CVE security constraints (constraints.txt pins the versions from the 2026-05-08 pip-audit)
pip install -c constraints.txt -e .

# Add extras as needed (example: all channels + browser + document parsing)
pip install -e ".[channels,wecom,browser,documents,search,matrix]"

# Browser automation requires downloading the browser kernel separately
playwright install chromium
```

---

## 6. Known Issues and Solutions

### 6.1 ✅ Fixed: pyproject.toml Was Missing Key Dependencies (2026-10-09)

**Original issue**: the `dependencies` list in `pyproject.toml` was incomplete, missing `sqlalchemy`, `alembic`, `typing_extensions`, etc.

**Root cause**: these dependencies were covered by `agentscope` transitive dependencies with uncontrolled versions; `sqlalchemy`/`alembic` were not even covered transitively at all.

**Original symptoms**: after `pip install -e .` in a clean environment, startup crashed immediately — at startup `_app.py` called `RepositoryFactory.initialize()` → `db/migrate.py` → `alembic` raised `ImportError` directly; moreover, the `try/except` in `agents/memory` swallows `ImportError`, causing the memory system to **fail silently** (no errors, missing functionality).

**Fix**: `sqlalchemy>=2.0`, `alembic>=1.13`, and `typing_extensions>=4.6` have been written into the `pyproject.toml` core dependencies, with `requirements.txt` mirrored in sync; `constraints.txt` takes effect via `pip -c` (both the Dockerfile builder and install.sh are wired up).

**Current status**: no manual installation is needed. For the implicit gaps `greenlet` / `tqdm`, see §5.2.

### 6.2 🔴 P0: wecom-aibot-python-sdk May Be Unavailable

**Issue**: `wecom-aibot-python-sdk==1.0.2` pins an exact version, and it may be a private package.

**Root cause**: the WeCom SDK may not be on public PyPI.

**Symptom**: `pip install` reports `ERROR: Could not find a version that satisfies the requirement wecom-aibot-python-sdk==1.0.2`.

**Solutions**:
```bash
# Option 1: if you do not need the WeCom channel, skip this dependency
# Remove the dependency from pyproject.toml (requires modifying code)

# Option 2: if you have a private PyPI source
pip install --extra-index-url https://your-private-pypi/simple wecom-aibot-python-sdk==1.0.2

# Option 3: install from a local file
pip install /path/to/wecom-aibot-python-sdk-1.0.2.tar.gz
```

### 6.3 🟡 P1: anyio Version Constraint Too Strict

**Issue**: `anyio>=4.0.0,<4.13.0` excludes versions 4.13.0 and above.

**Root cause**: `anyio 4.13.0` has a `_deliver_cancellation` busy-loop bug (CoApis#2632).

**Symptom**: if other dependencies (such as `httpx`, `httpcore`) upgrade and require `anyio>=4.13.0`, the installation will fail.

**Solutions**:
```bash
# Option 1: wait for anyio to fix the bug, then update the constraint
# Option 2: manually install a specific version
pip install "anyio>=4.0.0,<4.13.0"

# Option 3: if other dependencies force anyio>=4.13.0
# Test whether 4.13.0+ really has the problem; it may already be fixed
pip install anyio --upgrade
```

### 6.4 🟡 P1: agentscope Exact Version Pins

**Issue**: `agentscope==1.0.19.post1` and `agentscope-runtime==1.1.4` pin exact versions.

**Symptom**: if other dependencies are incompatible with these exact versions, the installation will fail.

**Solution**:
```bash
# If you hit a version conflict, try relaxing the versions
pip install "agentscope>=1.0.0,<2.0.0" "agentscope-runtime>=1.1.0,<2.0.0"
```

### 6.5 🟡 P1: Python 3.12 Compatibility

**Issue**: `pyproject.toml` declares `requires-python = ">=3.10,<3.14"`, but the Dockerfile uses `python:3.11-slim`.

**Symptom**: under Python 3.12, some dependencies (such as `mss`, `keyring`) may have compatibility issues.

**Solution**:
```bash
# Recommended: use Python 3.11
# If you must use Python 3.12, test dependency installation first
python3.11 -m venv venv
source venv/bin/activate
pip install -e .
```

### 6.6 🟢 P2: Frontend Build Artifact Dependency

**Issue**: the Dockerfile's `COPY client/dist ./coapis/console` depends on pre-built frontend artifacts.

**Symptom**: if `client/dist/` does not exist or is empty, the Web UI is inaccessible.

**Solution**:
```bash
cd client
npm install
npm run build
# Then run the Docker build or pip install
```

### 6.7 🟢 P2: WORKING_DIR Permission Issues

**Issue**: the `COAPIS_WORKING_DIR` directory needs read/write permissions, and subdirectories (`.secret/`) need strict permissions.

**Symptom**: `PermissionError` or `FileNotFoundError` at runtime.

**Solution**:
```bash
# Create the working directory
mkdir -p /data/coapis
chmod 755 /data/coapis

# If running as a non-root user
chown -R $(whoami):$(whoami) /data/coapis
```

---

## 7. Detailed Docker Source Build Steps

### 7.1 Prerequisites

```bash
# Confirm Docker and Docker Compose are installed
docker --version
docker compose version
```

### 7.2 Build Commands

```bash
cd docker/prod

# Build and start
docker compose -f docker-compose.build.yml up -d --build

# View logs
docker compose -f docker-compose.build.yml logs -f server

# Stop the services
docker compose -f docker-compose.build.yml down
```

### 7.3 Docker Environment Variables

Create the `docker/prod/.env` file:

```bash
# Working directory (host path → container path)
COAPIS_WORKING_DIR=/data/coapis
COAPIS_SERVER_PORT=4208

# Version
COAPIS_VERSION=1.3.13

# AI provider
OPENAI_API_KEY=sk-xxxxxxxx
OPENAI_API_BASE=https://api.openai.com/v1

# Optional: install browser automation
# COAPIS_INSTALL_BROWSER=1
```

### 7.4 Docker Build Notes

1. **Build context**: the Dockerfile's build context is the project root (`..`), not `server/`
2. **Frontend artifacts**: the Dockerfile copies `client/dist/` into the container; make sure to build the frontend first
3. **Data persistence**: `COAPIS_WORKING_DIR` is mapped to the host, so data is not lost when containers are removed
4. **Build time**: the first build takes about 10-20 minutes (system packages + Python dependencies + frontend)

---

## 8. Post-Installation Verification

### 8.1 Verify the CLI Installation

```bash
# Check whether the coapis command is available
coapis --version

# Check subcommands
coapis --help
```

### 8.2 Verify Initialization

```bash
# View the working directory structure
ls -la $COAPIS_WORKING_DIR/
ls -la $COAPIS_WORKING_DIR/system/
ls -la $COAPIS_WORKING_DIR/system/templates/

# Check the configuration file
cat $COAPIS_WORKING_DIR/system/config.json

# Check agents
ls -la $COAPIS_WORKING_DIR/agents/
```

### 8.3 Verify Service Startup

```bash
# Start the service
coapis app start

# Test the health check from another terminal
curl http://localhost:8000/api/health

# Expected response
# {"status": "healthy"}
```

### 8.4 Verify AI Connectivity

```bash
# Test AI provider connectivity
coapis doctor

# View the diagnostic report
# - Python version
# - Dependency integrity
# - AI provider connectivity
# - Channel configuration
# - Disk space
```

---

## 9. Common Problem Troubleshooting

### 9.1 pip Install Failures

**Symptom**: `ERROR: Cannot install ... because these package versions have conflicting dependencies`

**Troubleshooting steps**:
1. Check the Python version: `python --version` (3.11 recommended)
2. Check the pip version: `pip --version` (23.x+ recommended)
3. View conflict details: `pip install -e . --dry-run`
4. Try installing the conflicting package individually: `pip install <conflicting-package-name>`

**Common conflicts**:
- `anyio` version conflict → manually specify `pip install "anyio>=4.0.0,<4.13.0"`
- `wecom-aibot-python-sdk` not found → skip it or use a private source
- `frontmatter` vs `pyyaml` → use `python-frontmatter` (already fixed in requirements.txt)

### 9.2 coapis Command Not Found

**Symptom**: `command not found: coapis`

**Troubleshooting steps**:
1. Confirm the installation succeeded: `pip show coapis-agent`
2. Check PATH: `which coapis`
3. Virtual environment: make sure you have run `source venv/bin/activate`
4. Run manually: `python -m coapis --help`

### 9.3 Frontend Build Failures

**Symptom**: `npm run build` reports errors

**Troubleshooting steps**:
1. Check the Node.js version: `node --version` (18.x+ recommended)
2. Clear caches: `rm -rf node_modules package-lock.json`
3. Reinstall: `npm install`
4. Check the TypeScript version: `npx tsc --version`

### 9.4 Docker Build Failures

**Symptom**: `docker compose -f docker-compose.build.yml up -d --build` reports errors

**Troubleshooting steps**:
1. Check the Docker version: `docker --version`
2. Check disk space: `df -h`
3. Check frontend artifacts: `ls client/dist/`
4. View build logs: `docker compose -f docker-compose.build.yml build`

### 9.5 Runtime Import Errors

**Symptom**: `ModuleNotFoundError: No module named 'xxx'`

**Troubleshooting steps**:
1. Confirm dependencies are installed: `pip show xxx`
2. Check PYTHONPATH: `echo $PYTHONPATH` (set to `/app` in Docker)
3. Check the virtual environment: `which python` (confirm it is the expected environment)
4. Reinstall: `pip install -e .`

---

## 10. Installation Checklist

### 10.1 Before Installation

- [ ] Python 3.10-3.13 (3.11 recommended)
- [ ] Node.js 18+ (if you need the frontend)
- [ ] Git
- [ ] System dependencies (build-essential, etc.)
- [ ] Disk space ≥ 10GB
- [ ] Memory ≥ 4GB

### 10.2 During Installation

- [ ] Code cloned successfully
- [ ] `pip install -e .` succeeded
- [ ] Supplementary dependencies installed successfully (fastapi, pydantic, etc.)
- [ ] Frontend built successfully (if applicable)
- [ ] `coapis` command available

### 10.3 After Installation

- [ ] `coapis init` succeeded
- [ ] `COAPIS_WORKING_DIR` directory created successfully
- [ ] `config.json` generated successfully
- [ ] Environment variables configured correctly
- [ ] `coapis app start` succeeded
- [ ] Health check passed
- [ ] AI provider connectivity normal

---

## 11. Appendix

### 11.1 Dependency Graph (Simplified)

```
coapis-agent
├── agentscope==1.0.19.post1          ← Core framework
│   ├── python-frontmatter             ← Transitive dependency
│   ├── pydantic                       ← Transitive dependency
│   └── ...
├── agentscope-runtime==1.1.4         ← Runtime
├── fastapi                           ← Web framework (install manually)
├── uvicorn                           ← ASGI server
├── click                             ← CLI framework (install manually)
├── httpx                             ← HTTP client
├── apscheduler                       ← Scheduled tasks
├── questionary                       ← Interactive CLI
├── mss                               ← Screenshots
├── pillow                            ← Image processing
├── cryptography                      ← Encryption
├── bcrypt                            ← Password hashing
├── pyyaml                            ← YAML processing
└── [channel dependencies]            ← Install as needed
    ├── dingtalk-stream               ← DingTalk
    ├── lark-oapi                     ← Feishu (Lark)
    ├── discord-py                    ← Discord
    ├── wecom-aibot-python-sdk        ← WeCom (Enterprise WeChat)
    ├── python-telegram-bot           ← Telegram
    └── matrix-nio                    ← Matrix
```

### 11.2 Port Reference

| Service | Default port | Environment variable |
|------|---------|---------|
| CoApis Server | 8000 | `COAPIS_SERVER_PORT` (Docker mapping) |
| Health check | 8000 | `/api/health` |
| Web UI | 8000 | `/console` |

### 11.3 Directory Permission Reference

| Directory | Permission | Description |
|------|------|------|
| `WORKING_DIR/` | 755 | Working directory |
| `WORKING_DIR/.secret/` | 700 | Secret storage |
| `WORKING_DIR/.secret/envs.json` | 600 | Environment variable persistence |
| `WORKING_DIR/logs/` | 755 | Log directory |
| `WORKING_DIR/media/` | 755 | Media files |

---

*Compiled from CoApis-agent source code analysis; no code was modified*
