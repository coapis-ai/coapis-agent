<div align="center">

# CoApis

**企业级智能体编排、治理与持续进化平台**

[![License](https://img.shields.io/badge/License-Apache%202.0-blue.svg)](LICENSE)
[![Version](https://img.shields.io/badge/Version-v1.3.13-green.svg)](https://gitee.com/ouerlai/coapis-agent/releases)
[![Python](https://img.shields.io/badge/Python-3.11%20--%203.13-blue.svg?logo=python&logoColor=white)](https://www.python.org/downloads/)
[![Docker](https://img.shields.io/badge/Docker-Ready-2496ED.svg?logo=docker&logoColor=white)](https://github.com/coapis-ai/coapis-agent/pkgs/container/server)
[![GitHub Stars](https://img.shields.io/github/stars/coapis-ai/coapis-agent?style=social)](https://github.com/coapis-ai/coapis-agent)

**中文** | [English](./README.md)

<img src="brand/logo/logo-icon-v5-512.png" alt="CoApis" width="110">

[官网](https://coapis.cn) · [文档](https://coapis.cn/docs) · [快速开始](#-快速开始) · [CoApis API](./docs/coapis-api-v1.md)

</div>

---

## CoApis 是什么？

CoApis 是一个**私有化部署、多用户的企业级智能体平台**。不是给每个人开一个聊天机器人账号，而是给组织一个自己拥有、自己运维的 AI 能力中枢：

- **一个平台，多个智能体** —— 统一管理、编排、治理多个智能体，经验共享、空间隔离。
- **默认私有** —— 对话、文件、记忆全部留在自己的服务器上。
- **越用越聪明** —— 智能体记住上下文、沉淀经验，把重复工作自动固化为可复用技能。

## 核心能力

### 🎭 智能编排

- 场景智能体 + 用户个人智能体；每个场景可绑定自己的知识库、MCP 与模型
- 计划驱动的任务执行，聊天里实时显示进度卡
- 内置 47 份场景剧本，覆盖常见业务流程
- 多智能体协作与子智能体调度

### 🧰 工具与技能

- 可扩展工具生态，支持 **MCP（Model Context Protocol）**
- 内置领域技能库：法律、财务、医疗、政务、教育、工程、办公等
- 浏览器自动化、文档处理（Word / Excel / PPT / PDF）、网络搜索、受治理的代码执行

### 🧠 进化与记忆

- 多层记忆体系，带新鲜度感知与意图过滤的召回
- 会话经验自动蒸馏为可复用知识
- 智能体工作规范随使用自动固化——团队用得越多，平台越聪明

### 🛡️ 安全治理

- 基于角色的权限控制，每个用户独立工作区
- 工具守卫：内容级风险判级 + 命令白名单
- 审批流、全程审计、Token 用量记账
- CoApis API 密钥治理：IP/来源白名单、配额、限流

## 多渠道接入

在团队每天都在用的地方接入智能体——开箱支持 **15+ 渠道**：

**Web 控制台** · **企业微信** · **钉钉** · **飞书** · **微信** · **QQ** · **Telegram** · **Discord** · **Matrix** · **Mattermost** · **MQTT** · **SIP 语音** · **iMessage** · **OneBot** 等

所有渠道共享同一套智能体内核、记忆与治理体系。

## CoApis API

CoApis 提供 **OpenAI 兼容 API**，让业务系统直接接入同一套智能体：

- `POST /api/coapisapi/v1/chat/completions` —— 流式（SSE）与非流式
- 文件上传、用量查询、场景信息端点
- `X-API-Key` 认证，带白名单、配额与限流

> 已合入 `main` 分支，随 v1.3.13 之后的版本发布。完整手册：[docs/coapis-api-v1.md](./docs/coapis-api-v1.md)

## 界面截图

| 我的空间 | 技能中心 | 智能体管理 |
|:---:|:---:|:---:|
| ![我的空间](docs/screenshots/03-myspace.png) | ![技能中心](docs/screenshots/04-skills.png) | ![智能体管理](docs/screenshots/10-agent-mgmt.png) |

## 系统架构

- `server/` —— FastAPI 后端（Python 3.11–3.13）：REST API、智能体运行时、渠道接入、CoApis API、进化引擎
- `client/` —— React 单页控制台，构建进服务端镜像并由后端托管
- `docker/` —— 开发与生产 compose 文件；根目录 `docker-compose.yml` 为单容器生产部署
- 所有状态都在自己的服务器上：每用户文件工作区、会话数据、共享经验池

## 🚀 快速开始

### 一键安装（推荐）

```bash
curl -fsSL https://raw.githubusercontent.com/coapis-ai/coapis-agent/main/install.sh | bash
```

安装脚本会自动检测并安装 Docker、下载 compose 与配置文件、拉取镜像并启动服务。

### 手动部署（Docker Compose）

```bash
# 1. 选择版本（全部版本：https://github.com/coapis-ai/coapis-agent/pkgs/container/server）
export COAPIS_IMAGE=ghcr.io/coapis-ai/coapis-agent/server:v1.3.13

# 2. 下载 compose 与配置文件
wget https://raw.githubusercontent.com/coapis-ai/coapis-agent/main/docker-compose.yml
wget -O .env https://raw.githubusercontent.com/coapis-ai/coapis-agent/main/.env.example

# 3. 启动
docker compose up -d

# 4. 验证
curl http://localhost:4208/api/health
```

然后打开 **http://localhost:4208**，使用 `admin / admin123` 登录。
**首次登录后请立即修改默认密码。**

📖 更多：[QUICKSTART.md](./QUICKSTART.md) · [DEPLOYMENT.md](./DEPLOYMENT.md) · [源码构建](./docs/SOURCE_INSTALL_MANUAL.md)

## 文档导航

| 我想…… | 看这里 |
|---|---|
| 几分钟跑起来 | [QUICKSTART.md](./QUICKSTART.md) |
| 部署、升级、排查 | [DEPLOYMENT.md](./DEPLOYMENT.md) · [ENTERPRISE_DEPLOYMENT.md](./ENTERPRISE_DEPLOYMENT.md) |
| 源码构建 | [docs/SOURCE_INSTALL_MANUAL.md](./docs/SOURCE_INSTALL_MANUAL.md) |
| 对接 CoApis API | [docs/coapis-api-v1.md](./docs/coapis-api-v1.md) |
| 把聊天嵌进自己的网站 | [docs/embedded-chat.md](./docs/embedded-chat.md) |
| 二次开发 | [二次开发指南](./docs/developer/二次开发指南.md) · [API 参考](./docs/developer/API参考.md) |
| 使用说明 | [帮助中心](./docs/help-html/index.html) |
| 了解产品 | [docs/marketing/](./docs/marketing/) · [官网](https://coapis.cn) |
| 查看更新 | [CHANGELOG.md](./CHANGELOG.md) |

## 配置

将仓库根目录的 `.env.example` 复制为 `docker-compose.yml` 同目录下的 `.env`。关键变量：

| 变量 | 默认值 | 说明 |
|---|---|---|
| `COAPIS_IMAGE` | *（必填）* | 服务端镜像，如 `ghcr.io/coapis-ai/coapis-agent/server:v1.3.13` |
| `COAPIS_SERVER_PORT` | `4208` | Web 控制台与 API 的宿主端口 |
| `COAPIS_WORKING_DIR` | `/apps/ai/coapis` | 数据目录（工作区、会话、上传文件） |

模型提供商（OpenAI、通义千问、Claude、Ollama 及任意 OpenAI 兼容端点）在首次登录后的管理控制台里配置。

## 🤝 参与贡献

欢迎贡献代码、文档、Bug 报告与想法。请先阅读 [CONTRIBUTING.md](./CONTRIBUTING.md) 与 [行为准则](./CODE_OF_CONDUCT.md)。安全问题见 [SECURITY.md](./SECURITY.md)。

## 🌟 Star History

[![Star History Chart](https://api.star-history.com/svg?repos=coapis-ai/coapis-agent&type=Date)](https://star-history.com/#coapis-ai/coapis-agent&Date)

## 💬 社区

- **官网**：[coapis.cn](https://coapis.cn)
- **GitHub**：[coapis-ai/coapis-agent](https://github.com/coapis-ai/coapis-agent)
- **Gitee**：[ouerlai/coapis-agent](https://gitee.com/ouerlai/coapis-agent)（国内用户推荐）
- **Discussions**：[GitHub Discussions](https://github.com/coapis-ai/coapis-agent/discussions)

## 🙏 特别鸣谢

前端聊天组件基于开源 [AgentScope](https://github.com/modelscope/agentscope) 生态（`@agentscope-ai/chat`）构建，感谢阿里巴巴 ModelScope 团队的开源贡献。

## 📄 许可证

[Apache License 2.0](./LICENSE) · Copyright 2026 蜜蜂 & CoApis Contributors

---

<div align="center">

**为什么叫 CoApis？** —— **Co**（协作）+ **Apis**（拉丁语"蜜蜂"）：蜂群式协作，构建企业级智能体平台。

**如果 CoApis 对团队有帮助，欢迎在 [GitHub](https://github.com/coapis-ai/coapis-agent) 上点一个 ⭐ Star！**

</div>