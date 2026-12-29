# Version Management Strategy

## 📌 Core Principle

**Do not use the `latest` tag; every version must be specified explicitly**

---

## 🏷️ Version Tag Format

### Release Versions (Recommended for Production Use)

```
v<major>.<minor>.<patch>
```

**Examples**:
- `v0.9.11` - Official release version
- `v1.0.0` - Major version update
- `v0.9.12` - Bug fix version

**Characteristics**:
- ✅ Fully synchronized with GitHub tags
- ✅ Tested stable versions
- ✅ Permanently available and never changing
- ✅ Recommended for production environments

---

### Development Versions (For Testing Only)

```
dev-YYYYMMDD-{commit_sha}
```

**Examples**:
- `dev-20260713-abc1234` - Built on July 13, 2026
- `dev-20260714-def5678` - Built on July 14, 2026

**Characteristics**:
- ✅ Automatically built on every push to `main`
- ✅ Contains the latest features and fixes
- ⚠️ May be unstable; for testing only
- ⚠️ Long-term availability is not guaranteed

---

## 🚀 Automatic Build Rules

### Pushing to the main Branch

**Trigger**: `git push origin main`

**Build result**:
```
ghcr.io/coapis-ai/coapis-agent/server:dev-20260713-abc1234
```

**Notes**:
- A tag based on date and commit SHA is generated automatically
- Makes it easy to trace which commit a build came from
- Suitable for testing the latest features

---

### Tagging (Official Release)

**Trigger**: `git tag v0.9.11 && git push --tags`

**Build result**:
```
ghcr.io/coapis-ai/coapis-agent/server:v0.9.11
ghcr.io/coapis-ai/coapis-agent/server:v0.9
```

**Notes**:
- Uses semantic version numbers
- Generates both the `v0.9.11` and `v0.9` tags
- Synchronized with GitHub Release

---

## 📦 Usage

### View Available Versions

Visit GitHub Packages:
```
https://github.com/coapis-ai/coapis-agent/pkgs/container/server
```

---

### Deploy a Specific Version

**Option 1: Use an environment variable**

```bash
export COAPIS_IMAGE=ghcr.io/coapis-ai/coapis-agent/server:v0.9.11
docker compose up -d
```

**Option 2: Use a .env file**

```bash
# .env
COAPIS_IMAGE=ghcr.io/coapis-ai/coapis-agent/server:v0.9.11
```

**Option 3: Use the install script**

```bash
# Default version (v0.9.11)
curl -fsSL https://raw.githubusercontent.com/coapis-ai/coapis-agent/main/install.sh | bash

# Specify a version
COAPIS_VERSION=v1.0.0 curl -fsSL https://raw.githubusercontent.com/coapis-ai/coapis-agent/main/install.sh | bash
```

---

## ⚠️ Notes

### 1. A Version Must Be Specified

**Wrong example**:
```bash
# COAPIS_IMAGE not set
docker compose up -d

# Error message
ERROR: required variable COAPIS_IMAGE is missing a value
```

**Correct approach**:
```bash
export COAPIS_IMAGE=ghcr.io/coapis-ai/coapis-agent/server:v0.9.11
docker compose up -d
```

---

### 2. There Is No latest Tag

**Old way (deprecated)**:
```bash
# ❌ No longer supported
COAPIS_IMAGE=ghcr.io/coapis-ai/coapis-agent/server:latest
```

**New way**:
```bash
# ✅ Use a concrete version number
COAPIS_IMAGE=ghcr.io/coapis-ai/coapis-agent/server:v0.9.11
```

---

### 3. Version Upgrades

**Before upgrading**:
```bash
# Currently running v0.9.11
export COAPIS_IMAGE=ghcr.io/coapis-ai/coapis-agent/server:v0.9.11
```

**Upgrading to a new version**:
```bash
# 1. Set the new version
export COAPIS_IMAGE=ghcr.io/coapis-ai/coapis-agent/server:v0.9.12

# 2. Pull and restart
docker compose pull
docker compose up -d
```

---

## 🔄 Release Process

### Development Phase

```bash
# 1. Develop a new feature
git add .
git commit -m "feat: add new feature"
git push origin main

# 2. A development version is built automatically
# ghcr.io/coapis-ai/coapis-agent/server:dev-20260713-abc1234
```

---

### Release Phase

```bash
# 1. Update version numbers
# CHANGELOG.md, package.json, etc.

# 2. Tag the release
git tag v0.9.12
git push origin v0.9.12

# 3. The release version is built automatically
# ghcr.io/coapis-ai/coapis-agent/server:v0.9.12
# ghcr.io/coapis-ai/coapis-agent/server:v0.9

# 4. GitHub automatically creates a Release
```

---

## 📊 Version Mapping

| Code branch | GitHub tag | Docker image tag | Purpose |
|---------|-----------|----------------|------|
| main | None | `dev-YYYYMMDD-{sha}` | Development testing |
| main | `v0.9.11` | `v0.9.11`, `v0.9` | Official release |
| main | `v1.0.0` | `v1.0.0`, `v1.0`, `v1` | Major version |

---

## 🎯 Best Practices

### Production

```bash
# ✅ Use a stable release version
export COAPIS_IMAGE=ghcr.io/coapis-ai/coapis-agent/server:v0.9.11
```

### Testing

```bash
# ✅ Use the latest development version
# View the latest development version: https://github.com/coapis-ai/coapis-agent/pkgs/container/server
export COAPIS_IMAGE=ghcr.io/coapis-ai/coapis-agent/server:dev-20260713-abc1234
```

### Version Pinning

```bash
# ✅ Pin the version in the .env file
echo "COAPIS_IMAGE=ghcr.io/coapis-ai/coapis-agent/server:v0.9.11" >> .env
```

---

## 🔗 Related Documents

- [README.md](./README.md) - Quick start
- [QUICKSTART.md](./QUICKSTART.md) - Quick deployment guide
- [DEPLOYMENT.md](./DEPLOYMENT.md) - Complete deployment documentation
- [GitHub Packages](https://github.com/coapis-ai/coapis-agent/pkgs/container/server) - View all image versions
