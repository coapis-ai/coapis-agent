<div align="center">

# CoApis

**企业级 AI 智能体编排、治理与进化平台**

[![License](https://img.shields.io/badge/License-Apache%202.0-blue.svg)](LICENSE)
[![Version](https://img.shields.io/github/v/tag/coapis-ai/coapis-agent?label=Version&sort=semver&color=green)](https://github.com/coapis-ai/coapis-agent/releases)
[![Python](https://img.shields.io/badge/Python-3.11%20--%203.13-blue.svg?logo=python&logoColor=white)](https://www.python.org/downloads/)
[![Docker](https://img.shields.io/badge/Docker-Ready-2496ED.svg?logo=docker&logoColor=white)](https://github.com/coapis-ai/coapis-agent/pkgs/container/server)
[![GitHub Stars](https://img.shields.io/github/stars/coapis-ai/coapis-agent?style=social)](https://github.com/coapis-ai/coapis-agent)

**中文** | [English](./README.md)

<img src="brand/logo/logo-icon-v5-512.png" alt="CoApis" width="110">

[官网](https://coapis.cn) · [文档](https://coapis.cn/docs) · [快速开始](#-快速开始) · [CoApis API](./docs/coapis-api-v1.md)

</div>

---

## CoApis 是什么？

CoApis 是一个**可自托管的企业级多用户 AI 智能体平台**。不是给每个人发一个聊天机器人账号，而是给组织提供**一套部署、全团队共享**的智能体中枢——并且越用越聪明：智能体会记住上下文、沉淀受治理的经验、把重复工作流结晶成可复用技能。所有状态都留在你自己的服务器上。

## 为什么选 CoApis？六大主轴

### 🏢 企业级智能

- 计划驱动的任务执行，聊天里出**实时进度卡**，而不是盲答一发
- 工具护栏：内容级风险分级、命令白名单、变更类操作先走**审批流**
- 可选的决策模型层做建议与排序——**永远不是硬依赖**：每条核心路径都有规则保底，决策模型不可用时功能照常
- 全量审计、token 用量核算、管理控制台治理每个智能体能做什么

### 👥 多用户原生

- **按用户隔离的工作空间**：文件、会话、上传、记忆互不越界
- 场景智能体（共享知识、隔离记忆）+ 每个成员的个人智能体
- 角色权限与信任级别；一个控制台管用户、智能体与配额
- 共享经验池按意图过滤、按新鲜度召回——组织在进化，个体保持私密

### 🚀 一套部署，多人共用

- 一套 Docker Compose 栈服务全团队：**Web 控制台、15+ 聊天频道、OpenAI 兼容 API** 共用同一智能体内核
- **共享运行时池**：技能、MCP、工具、依赖安装一次、全员可用
- 模型提供方（OpenAI、Qwen、Claude、Ollama、任意 OpenAI 兼容端点）在管理控制台配一次
- 全部状态在你自己的服务器——不电话回家、不按席位收费

### 🔒 安全隔离

- 工具层**路径作用域白名单**：越出用户自有根目录的绝对路径在工具边界直接拒绝
- **fail-closed 工具沙箱**：沙箱初始化失败时变更类工具直接拒绝执行，绝不静默裸跑
- 代码执行走 AST 沙箱；密钥分离；按工作空间资源限额
- CoApis API 密钥治理：IP/Origin 白名单、配额、限流

### 🧬 多级进化

- 分层记忆：会话上下文 → 工作笔记 → 长期知识
- 会话经验自动蒸馏，带**新鲜度衰减**，过期知识自然淡出
- 重要决策随时间**固化进智能体指令文件**
- 重复工作流结晶成可复用技能——平台价值随使用复利

### 🤝 协作智能

- 多智能体协作与单任务内的**子智能体派发**
- 场景剧本（内置 47 个）按业务场景绑定知识库、MCP 与模型
- 聊天频道里多智能体与多人同线程协作
- 外部系统集成：审批交接、OpenID 绑定、自有技术栈对接手册

## 核心能力一览

- 可扩展工具体系，支持 **MCP（Model Context Protocol）**，带受治理的依赖安装器（在线 + 离线）
- 内置领域技能库：法律、财务、医疗、政务、教育、工程、办公等
- 浏览器自动化、文档处理（Word / Excel / PPT / PDF）、网页搜索、受治理的代码执行

## 多频道接入

在团队工作的地方接入智能体——开箱 **15+ 频道**：

**Web 控制台** · **企业微信** · **钉钉** · **飞书** · **微信** · **QQ** · **Telegram** · **Discord** · **Matrix** · **Mattermost** · **MQTT** · **SIP 语音** · **iMessage** · **OneBot** · 等

所有频道共享同一智能体内核、记忆与治理。

## CoApis API

CoApis 提供 **OpenAI 兼容 API**，让你自己的系统接入同一批智能体：

- `POST /api/coapisapi/v1/chat/completions` —— 流式（SSE）与非流式
- 文件上传、用量查询、场景信息端点
- `X-API-Key` 认证，带白名单、配额、限流

> 随 v2.0.1 源码发布。完整手册：[docs/coapis-api-v1.md](./docs/coapis-api-v1.md)

## 界面截图

| 我的空间 | 技能 | 智能体管理 |
|:---:|:---:|:---:|
| ![我的空间](docs/screenshots/03-myspace.png) | ![技能](docs/screenshots/04-skills.png) | ![智能体管理](docs/screenshots/10-agent-mgmt.png) |

## 架构

- `server/` —— FastAPI 后端（Python 3.11–3.13）：REST API、智能体运行时、频道、CoApis API、进化引擎
- `client/` —— React 单页控制台，构建进服务端镜像由后端托管
- `docker/` —— 开发与生产 compose 文件；根目录 `docker-compose.yml` 单容器跑生产
- 所有状态在你自己的服务器：按用户文件工作空间、会话数据、共享经验池

## 🚀 快速开始

### 一键安装（推荐）

```bash
curl -fsSL https://raw.githubusercontent.com/coapis-ai/coapis-agent/main/install.sh | bash
```

安装器会自动检测并安装 Docker、下载 compose 与 env 文件、拉取镜像并启动服务。

### 手动（Docker Compose）

```bash
# 1. 选择镜像标签。固定发布标签会在发布后出现在 Releases 页；
#    "latest" 跟随最近一次已发布的镜像。
export COAPIS_IMAGE=ghcr.io/coapis-ai/coapis-agent/server:latest

# 2. 下载 compose 与 env 文件
wget https://raw.githubusercontent.com/coapis-ai/coapis-agent/main/docker-compose.yml
wget -O .env https://raw.githubusercontent.com/coapis-ai/coapis-agent/main/.env.example

# 3. 启动
docker compose up -d

# 4. 验证
curl http://localhost:4208/api/health
```

然后打开 **http://localhost:4208**，用 `admin / admin123` 登录。
**首次登录后请立即修改默认密码。**

📖 更多：[QUICKSTART.md](./QUICKSTART.md) · [DEPLOYMENT.md](./DEPLOYMENT.md) · [源码安装](./docs/SOURCE_INSTALL_MANUAL.md)

## 文档

| 我想…… | 读这里 |
|---|---|
| 几分钟跑起来 | [QUICKSTART.md](./QUICKSTART.md) |
| 部署、升级、排障 | [DEPLOYMENT.md](./DEPLOYMENT.md) · [ENTERPRISE_DEPLOYMENT.md](./ENTERPRISE_DEPLOYMENT.md) |
| 源码构建 | [docs/SOURCE_INSTALL_MANUAL.md](./docs/SOURCE_INSTALL_MANUAL.md) |
| 对接 CoApis API | [docs/coapis-api-v1.md](./docs/coapis-api-v1.md) |
| 把聊天嵌入我的网站 | [docs/embedded-chat.md](./docs/embedded-chat.md) |
| 二次开发 | [开发指南](./docs/developer/) |
| 终端用户帮助 | [帮助中心](./docs/help-html/index.html) |
| 了解产品 | [docs/marketing/](./docs/marketing/) · [coapis.cn](https://coapis.cn) |
| 看变更 | [CHANGELOG.md](./CHANGELOG.md) |

## 配置

把仓库根目录的 `.env.example` 拷成 `docker-compose.yml` 旁的 `.env`。关键变量：

| 变量 | 默认 | 说明 |
|---|---|---|
| `COAPIS_IMAGE` | *(必填)* | 服务端镜像，如 `ghcr.io/coapis-ai/coapis-agent/server:latest` |
| `COAPIS_SERVER_PORT` | `4208` | Web 控制台与 API 的宿主端口 |
| `COAPIS_WORKING_DIR` | `/apps/ai/coapis` | 数据目录（工作空间、会话、上传） |

模型提供方（OpenAI、Qwen、Claude、Ollama、任意 OpenAI 兼容端点）在首次登录后于管理控制台配置。

## 🤝 贡献

欢迎贡献——代码、文档、缺陷报告与想法。请阅读 [CONTRIBUTING.md](./CONTRIBUTING.md) 与 [行为准则](./CODE_OF_CONDUCT.md)。安全问题见 [SECURITY.md](./SECURITY.md)。

## 🌟 Star 历史

[![Star History Chart](https://api.star-history.com/svg?repos=coapis-ai/coapis-agent&type=Date)](https://star-history.com/#coapis-ai/coapis-agent&Date)

## 💬 社区

- **官网**：[coapis.cn](https://coapis.cn)
- **GitHub**：[coapis-ai/coapis-agent](https://github.com/coapis-ai/coapis-agent)
- **Gitee**：[ouerlai/coapis-agent](https://gitee.com/ouerlai/coapis-agent)（国内用户推荐）
- **讨论区**：[GitHub Discussions](https://github.com/coapis-ai/coapis-agent/discussions)

## 🙏 致谢

聊天 UI 组件基于开源 [AgentScope](https://github.com/modelscope/agentscope) 生态（`@agentscope-ai/chat`）。感谢阿里巴巴 ModelScope 团队的贡献。

## 📄 许可

[Apache License 2.0](./LICENSE) · Copyright 2026 蜜蜂 & CoApis Contributors

---

<div align="center">

**为什么叫 "CoApis"？** —— **Co**（协作）+ **Apis**（拉丁语*蜜蜂*）：一群蜜蜂共同构建企业级智能体平台。

**如果 CoApis 帮到了你的团队，欢迎在 [GitHub](https://github.com/coapis-ai/coapis-agent) 上点一个 ⭐！**