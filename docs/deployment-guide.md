# CoApis Deployment Guide

> This document records CoApis deployment configuration and operating procedures

---

## 📁 Directory Structure

### Project Directory

```
coapis-agent/
├── client/                    # Frontend React application
├── server/coapis/            # Backend Python application
├── docker/                    # Docker configuration ⚠️
│   ├── docker-compose.yml     # Production configuration ⚠️
│   ├── docker-compose.dev.yaml # Development configuration
│   ├── docker-compose.build.yml # Build images
│   └── .env                   # Environment variables
├── docs/                      # User documentation
├── tech_docs/                 # Technical documentation
└── tests/                     # Test code
```

### Data Directory

```
/apps/ai/coapis/              # Production data directory
├── workspaces/               # User workspaces
│   ├── admin/               # Workspace for user admin
│   ├── test88/              # Workspace for user test88
│   └── ...
├── system/                   # System configuration
├── agents/                   # Agent configuration
├── skill_pool/               # Shared skill pool
└── coapis.log               # Log file
```

---

## 🚀 Deployment Environments

### Development Environment

**Characteristics**: source code is mounted; the service restarts automatically after code changes, convenient for debugging

**Configuration file**: `docker/docker-compose.dev.yaml`

**Start command**:
```bash
cd /apps/ai/tool-dev/dev-coapis/coapis-agent/docker
docker compose -f docker-compose.dev.yaml up -d
```

**Ports**:
- Frontend: 5173 (Vite dev server)
- Backend: 4208
- Browser: 4201

**Container names**:
- `coapis-server-dev`
- `coapis-nginx-dev`
- `coapis-playwright-dev`

### Production Environment

**Characteristics**: uses images, persistent data, stable and reliable

**Configuration file**: `docker/docker-compose.yml` ⚠️ **Important!**

**Start command**:
```bash
cd /apps/ai/tool-dev/dev-coapis/coapis-agent/docker
docker compose up -d
```

**Ports**:
- Frontend: 4200 (Nginx)
- Backend: 4208
- Browser: 4201

**Container names**:
- `coapis-server`
- `coapis-nginx`
- `coapis-playwright`

**⚠️ Important reminders**:
1. **You must cd into the docker directory** before running docker compose commands
2. **Use `docker-compose.yml`**; do not use the pubs directory
3. **Data lives in `/apps/ai/coapis/`**, persisted via bind mount

---

## 🔧 Deployment Procedures

### Development Environment Deployment

**Restart the backend**:
```bash
cd /apps/ai/tool-dev/dev-coapis/coapis-agent/docker
docker compose -f docker-compose.dev.yaml restart server
```

**View logs**:
```bash
docker logs -f coapis-server-dev
```

### Production Environment Deployment

**Full procedure**:
```bash
# 1. Build the image
cd /apps/ai/tool-dev/dev-coapis/coapis-agent/docker
docker compose -f docker-compose.build.yml build server

# 2. Build the frontend
cd /apps/ai/tool-dev/dev-coapis/coapis-agent/client
npm run build

# 3. Stop the old services
cd /apps/ai/tool-dev/dev-coapis/coapis-agent/docker
docker compose down

# 4. Start the new services
docker compose up -d

# 5. Verify service status
docker compose ps

# 6. Health check
curl http://localhost:4208/api/health
curl -I http://localhost:4200/
```

**Quick restart** (without rebuilding):
```bash
cd /apps/ai/tool-dev/dev-coapis/coapis-agent/docker
docker compose restart
```

---

## 📊 Service Management

### Check Service Status

```bash
cd /apps/ai/tool-dev/dev-coapis/coapis-agent/docker
docker compose ps
```

**Expected output**:
```
NAME                IMAGE                       STATUS
coapis-nginx        nginx:alpine                Up (healthy)
coapis-playwright   browserless/chrome:latest   Up (healthy)
coapis-server       coapis-server:latest        Up (healthy)
```

### View Logs

**Real-time logs**:
```bash
# Development environment
docker logs -f coapis-server-dev

# Production environment
docker logs -f coapis-server
```

**Recent logs**:
```bash
docker logs --tail 100 coapis-server
```

### Health Checks

**Backend API**:
```bash
curl http://localhost:4208/api/health
```

**Expected response**:
```json
{
  "status": "ready",
  "phase": "ready",
  "version": "0.9.13",
  "uptime_seconds": 36.4
}
```

**Frontend access**:
```bash
curl -I http://localhost:4200/
```

**Expected response**:
```
HTTP/1.1 200 OK
```

---

## ⚙️ Environment Configuration

### .env File

**Location**: `docker/.env`

**Key configuration**:
```bash
# Version number
COAPIS_VERSION=0.9.13

# Image name
COAPIS_IMAGE=coapis-server:latest

# Ports
COAPIS_WEB_PORT=4200
COAPIS_SERVER_PORT=4208
COAPIS_PLAYWRIGHT_PORT=4201

# Data directory
COAPIS_WORKING_DIR=/apps/ai/coapis
COAPIS_WORKSPACES_DIR=${COAPIS_WORKING_DIR}/workspaces
```

### Environment Comparison Table

| Item | Development | Production |
|------|----------|----------|
| Configuration file | `docker-compose.dev.yaml` | `docker-compose.yml` ⚠️ |
| Container name suffix | `-dev` | none |
| Image | `coapis-server:dev` | `coapis-server:latest` |
| Data directory | `/apps/ai/coapis` | `/apps/ai/coapis` |
| Frontend port | 5173 (Vite) | 4200 (Nginx) |
| Backend port | 4208 | 4208 |
| Browser port | 4201 | 4201 |
| Mount method | bind mount | bind mount |

---

## ⚠️ Important Notes

### Docker Operation Rules

1. **You must cd into the docker directory** before running docker compose commands
   ```bash
   # ✅ Correct
   cd /apps/ai/tool-dev/dev-coapis/coapis-agent/docker
   docker compose up -d
   
   # ❌ Wrong
   cd /apps/ai/tool-dev/dev-coapis/coapis-agent
   docker compose -f docker/docker-compose.yml up -d
   ```

2. **Production uses `docker-compose.yml`**; do not use the pubs directory
   - pubs is an archive directory, not a runtime directory
   - Use the configuration file from the source directory

3. **Data persistence**
   - Data lives in `/apps/ai/coapis/`
   - Uses bind mount, not volume
   - Data is not lost when containers are removed

4. **You must restart nginx after rebuilding the backend**
   ```bash
   cd /apps/ai/tool-dev/dev-coapis/coapis-agent/docker
   docker compose restart nginx
   ```

### Common Errors

**Error 1: Configuration file not found**
```
Cause: the command was not run from the docker directory
Fix: cd into the docker directory, then run it again
```

**Error 2: Data loss**
```
Cause: the wrong configuration file was used
Fix: use docker/docker-compose.yml, do not use pubs
```

**Error 3: 403 Forbidden**
```
Cause: frontend build artifacts were not copied correctly
Fix:
cd /apps/ai/tool-dev/dev-coapis/coapis-agent/client
npm run build
# Frontend files are mounted into the container automatically
```

---

## 📚 Related Documents

- **Architecture Design**: `/apps/ai/tool-dev/dev-coapis/coapis-archive/architecture/架构设计.md`
- **Technical Summary**: `/apps/ai/tool-dev/dev-coapis/coapis-archive/COAPIS_TECHNICAL_SUMMARY.md`
- **Technical documentation**: `tech_docs/`
- **User documentation**: `docs/`

---

## 📝 Update History

- 2026-07-15: Initial version; records deployment procedures and notes
