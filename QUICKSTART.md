# CoApis 快速部署指南

> 最后更新：2026-12-18 · 适用版本：v1.3.13+

## 🚀 一键安装（推荐）

### 使用安装脚本

```bash
# 默认版本（v1.3.13）
curl -fsSL https://raw.githubusercontent.com/coapis-ai/coapis-agent/main/install.sh | bash

# 指定版本
COAPIS_VERSION=v1.3.13 curl -fsSL https://raw.githubusercontent.com/coapis-ai/coapis-agent/main/install.sh | bash

# 源码构建
curl -fsSL https://raw.githubusercontent.com/coapis-ai/coapis-agent/main/install.sh | bash -s -- --source

# 包含浏览器服务
curl -fsSL https://raw.githubusercontent.com/coapis-ai/coapis-agent/main/install.sh | bash -s -- --with-playwright
```

### 安装脚本功能

- ✅ 自动检测并安装 Docker
- ✅ 自动下载配置文件（docker-compose.yml、.env）
- ✅ 自动拉取镜像并启动服务
- ✅ 支持多种模式：标准安装 / 源码构建 / 仅升级 / 卸载

### 访问服务

```text
地址：http://localhost:4208
账号：admin
密码：admin123

⚠️ 首次登录后请立即修改密码
```

健康检查：`curl http://localhost:4208/api/health`

---

## 📦 手动部署

### 查看可用版本

访问：https://github.com/coapis-ai/coapis-agent/pkgs/container/server

### 部署步骤

```bash
# 1. 设置镜像版本（必填，与 GitHub tag 同步）
export COAPIS_IMAGE=ghcr.io/coapis-ai/coapis-agent/server:v1.3.13

# 2. 下载 docker-compose.yml 与 .env
wget https://raw.githubusercontent.com/coapis-ai/coapis-agent/main/docker-compose.yml
wget -O .env https://raw.githubusercontent.com/coapis-ai/coapis-agent/main/.env.example

# 3. 启动服务
docker compose up -d

# 4. 访问服务
# 地址：http://localhost:4208
# 账号：admin / admin123
```

---

## 📌 版本说明

### 正式版本（推荐生产）

```bash
# 格式：v主版本.次版本.补丁版本，与 GitHub tag 完全同步
export COAPIS_IMAGE=ghcr.io/coapis-ai/coapis-agent/server:v1.3.13
```

### 开发版本（仅供测试）

```bash
# 格式：dev-YYYYMMDD-{commit_sha}，推送 main 自动构建
export COAPIS_IMAGE=ghcr.io/coapis-ai/coapis-agent/server:dev-20261218-abc1234
```

---

## 🔄 升级版本

```bash
# 1. 设置新版本
export COAPIS_IMAGE=ghcr.io/coapis-ai/coapis-agent/server:v1.3.13

# 2. 拉取并重启
docker compose pull
docker compose up -d
```

---

## 📌 自动构建规则

**触发条件**（见 `.github/workflows/`）：

- ✅ 推送代码到 `main` 分支 → 自动构建 `dev-YYYYMMDD-{sha}` 镜像
- ✅ 打 tag（如 `v1.3.13`）→ 自动构建 `v1.3.13` 与 `v1.3` 两个版本镜像

**镜像地址**：`ghcr.io/coapis-ai/coapis-agent/server`

---

## ⚙️ 完整配置（可选）

```bash
# 下载配置文件
wget -O .env https://raw.githubusercontent.com/coapis-ai/coapis-agent/main/.env.example

# 编辑配置
nano .env

# 启动
docker compose up -d
```

关键变量说明见 [DEPLOYMENT.md](./DEPLOYMENT.md)。

---

## 🆘 常见问题

### 未设置镜像版本

```bash
# 错误信息：ERROR: required variable COAPIS_IMAGE is missing a value
# 解决方法：
export COAPIS_IMAGE=ghcr.io/coapis-ai/coapis-agent/server:v1.3.13
docker compose up -d
```

### 端口被占用

```bash
export COAPIS_SERVER_PORT=8080
docker compose up -d
```

### 查看日志

```bash
docker compose logs -f server
```

### 停止服务

```bash
docker compose down
```

---

**完整文档**：[DEPLOYMENT.md](./DEPLOYMENT.md) · [README](./README_zh.md)