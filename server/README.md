# CoApis Server

CoApis 后端服务，基于 **FastAPI**（Python 3.11–3.13），负责：

- REST API 与认证（JWT + RBAC）
- 智能体运行时（ReAct 内核、工具执行、计划与进度卡）
- 多渠道接入（控制台、企业微信、钉钉、飞书、Telegram、Discord 等 15+ 渠道）
- 对外 Open API v1（OpenAI 兼容，`X-API-Key` 认证）
- 记忆与进化引擎（经验沉淀、技能固化、新鲜度衰减）
- 托管前端控制台静态资源

> 产品整体介绍见[根 README](../README.md)；部署与开发环境搭建见 [DEPLOYMENT.md](../DEPLOYMENT.md) 与 [docs/SOURCE_INSTALL_MANUAL.md](../docs/SOURCE_INSTALL_MANUAL.md)。

## 目录结构

```
server/coapis/
├── app/                # Web 层
│   ├── routers/        #   REST 端点（auth、chat、files、admin、audit、approvals、…）
│   ├── channels/       #   渠道接入（console、wecom、dingtalk、feishu、telegram、…）
│   ├── open_api/       #   对外 Open API v1（密钥认证、SSE 流式）
│   └── runner/         #   会话运行器
├── agents/             # 智能体内核（react_agent、tools、plan_gate、…）
├── evolution/          # 记忆与经验进化（召回、固化、新鲜度衰减）
├── skill_evolution/    # 技能沉淀
├── governance/         # 治理（工具守卫、审批、审计）
├── security/           # 安全
├── providers/          # 模型提供商接入
├── plan/               # 计划编排
├── user_system/        # 用户与权限
├── token_usage/        # 用量记账
├── cli/                # 命令行工具
├── enterprise/         # 企业版扩展点（社区版未安装时不生效）
└── console/            # 前端构建产物挂载点（构建时生成）
```

## 技术栈

- **Web 框架**：FastAPI + Uvicorn
- **智能体框架**：[AgentScope](https://github.com/modelscope/agentscope)（2.x）
- **存储**：本地文件（工作区、会话数据）+ SQLite（可通过 `COAPIS_DB_BACKEND` 切换 PostgreSQL）
- **部署**：Docker Compose，单容器同时提供 API 与控制台前端

## 开发

开发环境搭建、测试与运行方式见 [docs/SOURCE_INSTALL_MANUAL.md](../docs/SOURCE_INSTALL_MANUAL.md) 与 [CONTRIBUTING.md](../CONTRIBUTING.md)。

## 许可证

[Apache License 2.0](../LICENSE)