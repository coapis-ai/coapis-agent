# CoApis Deployment Guide

## 🚀 One-Click Installation (Recommended)

### Using the Installation Script

**The simplest way to deploy**:

```bash
# Default version (v1.3.13)
curl -fsSL https://raw.githubusercontent.com/coapis-ai/coapis-agent/main/install.sh | bash

# Specify a version
COAPIS_VERSION=v1.3.13 curl -fsSL https://raw.githubusercontent.com/coapis-ai/coapis-agent/main/install.sh | bash

# Access the service
# URL: http://localhost:4208
# Username: admin / admin123
```

### Installation Script Features

- ✅ Automatically detects and installs Docker
- ✅ Automatically downloads configuration files (docker-compose.yml, .env)
- ✅ Automatically pulls images and starts the services
- ✅ Supports multiple installation modes:
  - `bash -s -- --source` - Build from source
  - `bash -s -- --with-playwright` - Include the browser service
  - `bash -s -- --update` - Update to a new version
  - `bash -s -- --uninstall` - Uninstall

### Installation Script Options

```bash
bash install.sh [options]

Options:
  (no arguments)      Standard installation (default version: v1.3.13)
  COAPIS_VERSION=v1.0.0 bash install.sh  Specify a version
  --source            Source build mode
  --with-playwright   Include the browser automation service
  --update            Update to a new version
  --uninstall         Uninstall
```

---

## 📦 Manual Deployment

### View Available Versions

Visit: https://github.com/coapis-ai/coapis-agent/pkgs/container/server

### Deployment Steps

```bash
# 1. Set the image version (required, synced with GitHub tags)
export COAPIS_IMAGE=ghcr.io/coapis-ai/coapis-agent/server:v1.3.13

# 2. Download docker-compose.yml and .env
wget https://raw.githubusercontent.com/coapis-ai/coapis-agent/main/docker-compose.yml
wget -O .env https://raw.githubusercontent.com/coapis-ai/coapis-agent/main/.env.example

# 3. Start the services
docker compose up -d

# 4. Access the service
# URL: http://localhost:4208
# Username: admin / admin123
```

---

## 📦 Deployment Method Comparison

### Method 1: One-Click Installation (Simplest ⭐)

```bash
curl -fsSL https://raw.githubusercontent.com/coapis-ai/coapis-agent/main/install.sh | bash
```

**Advantages**:
- ✅ Fully automatic installation, no manual configuration needed
- ✅ Automatically detects and installs Docker
- ✅ Supports specifying a version
- ✅ Supports multiple installation modes

**Best for**: quick trials, test environments, production environments

---

### Method 2: Manual Deployment (Recommended for Production ⭐)

```bash
# 1. Download the configuration files
wget https://raw.githubusercontent.com/coapis-ai/coapis-agent/main/docker-compose.yml
wget https://raw.githubusercontent.com/coapis-ai/coapis-agent/main/.env.example -O .env

# 2. Specify the version (required)
export COAPIS_IMAGE=ghcr.io/coapis-ai/coapis-agent/server:v1.3.13

# 3. Edit the configuration (optional)
nano .env

# 4. Start
docker compose up -d
```

**Advantages**:
- ✅ Version under your control (synced with GitHub tags)
- ✅ Supports custom configuration
- ✅ Recommended for production

**Best for**: production environments, enterprise deployments

---

### Method 3: Source Build (For Developers)

```bash
git clone https://github.com/coapis-ai/coapis-agent.git
cd coapis-agent/docker/prod
cp ../../.env.example .env
nano .env  # Fill in your API key
docker compose -f docker-compose.build.yml up -d --build
```

**Best for**: development and testing, custom modifications

---

## Environment Variable Configuration

### Core Configuration

| Variable | Description | Default |
|--------|------|--------|
| `COAPIS_IMAGE` | Docker image version | **Required** |
| `COAPIS_SERVER_PORT` | API service port | `4208` |
| `COAPIS_WORKING_DIR` | Data directory | `/apps/ai/coapis` |

### Full Configuration

See the `.env.example` file:

```bash
# Image configuration (required)
# View available versions: https://github.com/coapis-ai/coapis-agent/pkgs/container/server
COAPIS_IMAGE=ghcr.io/coapis-ai/coapis-agent/server:v1.3.13

# Port configuration
COAPIS_SERVER_PORT=4208

# Data directory
COAPIS_WORKING_DIR=/apps/ai/coapis
COAPIS_WORKSPACES_DIR=${COAPIS_WORKING_DIR}/workspaces

# Other settings
LOG_LEVEL=INFO
TZ=Asia/Shanghai
```

---

## Access the Service

- **URL**: `http://<server-ip>:4208`
- **Default administrator**: `admin` / `admin123`
- ⚠️ **Please change the default password immediately after your first login**

---

## Upgrading

### Upgrade to a New Version

```bash
# 1. Set the new version
export COAPIS_IMAGE=ghcr.io/coapis-ai/coapis-agent/server:v1.3.13

# 2. Pull and restart
docker compose pull
docker compose up -d
```

---

## Data Backup

All data is stored in the `COAPIS_WORKING_DIR` directory.

```bash
# Backup
tar czf coapis-backup-$(date +%Y%m%d).tar.gz ${COAPIS_WORKING_DIR:-/apps/ai/coapis}

# Restore
tar xzf coapis-backup-YYYYMMDD.tar.gz -C /
```

---

## FAQ

### 1. Image Version Not Set

**Error message**:
```
ERROR: required variable COAPIS_IMAGE is missing a value
```

**Solution**:
```bash
export COAPIS_IMAGE=ghcr.io/coapis-ai/coapis-agent/server:v1.3.13
docker compose up -d
```

### 2. Port Already in Use

Change `COAPIS_SERVER_PORT`:

```bash
export COAPIS_SERVER_PORT=8080
docker compose up -d
```

### 3. Container Fails to Start

Check the logs:

```bash
docker compose logs -f server
```

### 4. Image Pull Fails

Check your network connection. If `ghcr.io` is slow to reach (e.g. from mainland China), retry off-peak, or build from source instead (see [docs/SOURCE_INSTALL_MANUAL.md](./docs/SOURCE_INSTALL_MANUAL.md)).

### 5. Permission Issues

Make sure the data directory has the correct permissions:

```bash
mkdir -p ${COAPIS_WORKING_DIR:-/apps/ai/coapis}
chmod 755 ${COAPIS_WORKING_DIR:-/apps/ai/coapis}
```

---

## Version Release Notes

### Automatic Build Rules

**Development versions** (on every push to main):
- ✅ Format: `dev-YYYYMMDD-{commit_sha}`
- ✅ Example: `dev-20260713-abc1234`
- ✅ Contains the latest features
- ⚠️ May be unstable; for testing only

**Release versions** (on tagging):
- ✅ Format: `vMAJOR.MINOR.PATCH`
- ✅ Examples: `v1.3.13`, `v1.0.0`
- ✅ Fully synced with GitHub tags
- ✅ Recommended for production use

### Version Numbering Convention

- Use semantic versioning: `MAJOR.MINOR.PATCH`
- Examples: `v1.3.13`, `v1.0.0`
- Fully synced with GitHub tags

### View Available Versions

Visit: https://github.com/coapis-ai/coapis-agent/pkgs/container/server
