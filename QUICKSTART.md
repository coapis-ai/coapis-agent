# CoApis Quick Start Guide

> Last updated: 2026-12-18 · Applicable version: v1.3.13+

## 🚀 One-Click Installation (Recommended)

### Using the Installation Script

```bash
# Default version (v1.3.13)
curl -fsSL https://raw.githubusercontent.com/coapis-ai/coapis-agent/main/install.sh | bash

# Specify a version
COAPIS_VERSION=v1.3.13 curl -fsSL https://raw.githubusercontent.com/coapis-ai/coapis-agent/main/install.sh | bash

# Build from source
curl -fsSL https://raw.githubusercontent.com/coapis-ai/coapis-agent/main/install.sh | bash -s -- --source

# Include the browser service
curl -fsSL https://raw.githubusercontent.com/coapis-ai/coapis-agent/main/install.sh | bash -s -- --with-playwright
```

### Installation Script Features

- ✅ Automatically detects and installs Docker
- ✅ Automatically downloads configuration files (docker-compose.yml, .env)
- ✅ Automatically pulls images and starts the services
- ✅ Supports multiple modes: standard install / source build / update only / uninstall

### Access the Service

```text
URL: http://localhost:4208
Username: admin
Password: admin123

⚠️ Please change the password immediately after your first login
```

Health check: `curl http://localhost:4208/api/health`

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

## 📌 Version Notes

### Release Versions (Recommended for Production)

```bash
# Format: vMAJOR.MINOR.PATCH, fully synced with GitHub tags
export COAPIS_IMAGE=ghcr.io/coapis-ai/coapis-agent/server:v1.3.13
```

### Development Versions (For Testing Only)

```bash
# Format: dev-YYYYMMDD-{commit_sha}, built automatically on push to main
export COAPIS_IMAGE=ghcr.io/coapis-ai/coapis-agent/server:dev-20261218-abc1234
```

---

## 🔄 Upgrade

```bash
# 1. Set the new version
export COAPIS_IMAGE=ghcr.io/coapis-ai/coapis-agent/server:v1.3.13

# 2. Pull and restart
docker compose pull
docker compose up -d
```

---

## 📌 Automatic Build Rules

**Trigger conditions** (see `.github/workflows/`):

- ✅ Push code to the `main` branch → automatically builds a `dev-YYYYMMDD-{sha}` image
- ✅ Create a tag (e.g. `v1.3.13`) → automatically builds both the `v1.3.13` and `v1.3` images

**Image registry**: `ghcr.io/coapis-ai/coapis-agent/server`

---

## ⚙️ Full Configuration (Optional)

```bash
# Download the configuration files
wget -O .env https://raw.githubusercontent.com/coapis-ai/coapis-agent/main/.env.example

# Edit the configuration
nano .env

# Start
docker compose up -d
```

See [DEPLOYMENT.md](./DEPLOYMENT.md) for descriptions of the key variables.

---

## 🆘 FAQ

### Image Version Not Set

```bash
# Error message: ERROR: required variable COAPIS_IMAGE is missing a value
# Solution:
export COAPIS_IMAGE=ghcr.io/coapis-ai/coapis-agent/server:v1.3.13
docker compose up -d
```

### Port Already in Use

```bash
export COAPIS_SERVER_PORT=8080
docker compose up -d
```

### View Logs

```bash
docker compose logs -f server
```

### Stop the Services

```bash
docker compose down
```

---

**Full documentation**: [DEPLOYMENT.md](./DEPLOYMENT.md) · [README](./README_zh.md)