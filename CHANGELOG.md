# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/),
and this project adheres to [Semantic Versioning](https://semver.org/).

## [Unreleased]

> 开发中，将随 v1.3.13 之后的下一个版本发布。主线：**对外 CoApis API v1、进度卡契约、上传交互契约锁**。

### 新增

- **CoApis API v1（W1–W3）** —— OpenAI 兼容的 `POST /api/open/v1/chat/completions`（流式 SSE / 非流式）、任务中断 `chat/stop`、用量查询、文件上传；`X-API-Key` 认证 + 双身份模式（模式 A 密钥自有 / 模式 B 外部用户绑定）；白名单、配额、限流、缓存计量；管理端密钥管理页（`/api/admin/open-keys`）。深查修复五处实锤缺陷。
- 场景手工排序（`sort_order`）与场景 ID 改名 + 引用级联（批 2）。
- 正文引用交付文件自动入账资源台账（`finalize_file_citations`）。
- 经验治理批次 1+2、意图锚点批次 1、触发可调试性。

### 变更

- agentscope 2.x 原生路径（B5b，additive）：新增 `CoApisAgentNative` 骨架、原生 Msg 块可逆卸载、思考开支抽为原生 `ThinkingBudgetMiddleware`、业务装配抽取 `CoApisBusinessMixin`（react_agent 瘦身）。
- 侧栏折叠开关抽组件，契约测试补齐。

### 修复

- **进度卡 P0 契约** —— 交付新鲜度、目标背离归档、引用闸、保底 outcome 留空；轮末计划退役（写入历史、不再冒充当前计划）；进度卡去流水账（交付粗线条提示词 + 回填语义命名 + 僵尸计划清除）；stalled 收口转审批不死路 + done 步骤空话证据门槛。
- **图片上传首拾契约锁** —— 第一次选图即成功、不重弹（契约测试锁死）；删除上传菜单行多余程序化点击。
- 媒体与附件 —— 历史图片直链 404（`toDisplayUrl` /api/ 分支 off-by-one）；入站媒体部件归一消毒；guard hint 历史序列化单点过滤。
- 会话与记忆 —— 后台压缩仅在真正改动记忆时回写会话（修复历史被覆盖丢失）；reasoning 收尾守卫补发 completed 事件（修复思考卡永不折叠）；台账检索带日期标签、HINT 临时消息不落盘、附件问答实时写台账；资源台账词汇归一（ref→path）修双显坏链 + 上传附件盖轮号 + 中断标记接线。
- 安全 —— tool_guard 运行时配置陈旧自愈；链式命令分段判级、导航命令透明、L0 白名单扩充、基座输出卫生 v2。
- 循环强停改「重复 ∧ 无进展」双条件（指纹补 ThinkingBlock）。
- 迁移 0034 —— 分叉表缺列补齐、子查询派生表别名兼容企业版 PG；coapis-api PG 类型雷修复（SQLite 浮点写法撞 timestamptz/uuid 列）。
- nginx —— SPA 回退 HTML 补 no-cache 头，断旧 bundle 复发根。
- 会话列表当前会话补位定位与心跳会话过滤。

## [v1.3.0] - 2026-11-25 → [v1.3.13] - 2026-12-11

> 覆盖 v1.2.56 → v1.3.13 共 76 次提交。主线：**agentscope 2.x 兼容层、场景剧本化、媒体链路、依赖治理**。

### 新增

- **agentscope 2.x 兼容层（as2 系列）** —— 内迁 v1 ReAct 内核并在 2.0.12 上打通导入；B3 兼容层收口（1.x/2.x 双尺子全绿）；pipeline 流式接面、`ToolUseBlock` 字段映射适配、MCP 垫片与事件流导入链打通；2.0.12 工具执行链与脏历史块读取收口。
- **47 份六段式场景剧本**内置，启动时按版本戳覆盖系统提示词；场景可绑定知识库 / MCP / 模型；只读健康度看板并入「设置 → 场景管理」。
- 平台基座规则运行时注入（引用不复制）。
- `resource_search(kb)` 预留语义检索注入点。

### 修复

- **媒体链路** —— `file://` 图片转 data: URI（修复带图消息必崩 ValidationError）；base64 落盘按魔数补后缀（修复图片工具拒收）；入站附件裸路径单点消毒（修复无 `file://` 头附件炸整会话）；中文文件名预览 500（Content-Disposition 按 RFC 5987 编码）；转换防呆（二进制源文件前置拦截）。
- **web_search** —— 免费后端恢复可用（直连 Bing + 镜像回退），二轮加固。
- **安全** —— shell 副作用识别下沉到内容级（越界写入不再整批放行）；技能扫描器补齐文件类型归属；PyPDF2 替换为 pypdf（CVE-2023-36464）+ CI 依赖审计闸。
- **进度卡** —— 收尾走 notebook 正规通道（修复步骤勾不掉 / 进度条停旧态）；保底步骤名挂用户问题短语；自动回填步骤名改 LLM 语义化生成，失败退回模板保底。
- **依赖治理** —— 修复失效依赖声明并落版本基线清单；补齐隐式依赖并把「承诺即可安装」锁成守卫测试；剥离 requirements.txt 复发的 BOM。
- 迁移 0031 加列前按方言取已有列（PG 不再因 PRAGMA 启动失败）。
- 用量记账补齐用户身份与流式收尾；console/chat 非法 input 由 HTTP 500 收敛为 400。

## [v1.2.1] - 2026-10-22 → [v1.2.56] - 2026-11-23

> 覆盖 145 次提交。主线：**执行计划看板、资源与知识沉淀、决策模型槽位化、治理与审计收口**。

### 新增

- **执行计划看板** —— 多份计划留存、步骤结果可见、会话之间不串；计划完成态不再跨重启丢失；多步任务真正长出计划。
- **资源管理（v20/v25）** —— 类别注册表 + 台账 category 列 + 补扫接线；本轮资源合流（台账 ∪ 采集器一把尺子）；资源条开关收敛到 chip。
- **社区版知识沉淀 v3** —— 真源 SQLite 台账 + 文件投影 + 共享晋升。
- **决策模型槽位化（v15/v16）** —— 决策模型成为第六个槽位，模型列表归用户管；计划审查岗 `plan_review` 落地并接线主链；判断中枢 v15 收尾。

### 修复

- 治理与审计 —— 工具拦截在历史回放里不再谎报成功；审计日志端点从裸 SQL 改走仓储缝（两版 500 全修）；审批属主自批按裁决分档；场景偏好接口自行校验令牌。
- 上下文与记忆 —— 窗口按实测证据收口（声明值不再决定发不发请求）；agent 与 dream 共用同一记忆后端（接通长期记忆断链）；夜间清扫覆盖子智能体 tool_results 缓存目录。
- 社区版 / 企业版边界 —— 社区版屏蔽企业消息统计轮询；版本端点回带 edition；选仓判据改「版本 + 仓储能力」（治把 SQLite 仓当 PG 仓）。
- 左栏历史会话不再整块消失（可打开性判定前置到分页之前）；会话用量视图不再查库中不存在的列。

## [v1.2.0] - 2026-10-22

> 覆盖 v1.1.0 → v1.2.0 共 55 次提交。主线：**让智能体在真实工作区里跑得稳、找得到自己的产出、不再被自己的开销憋死**。

### 新增 · 会话资源与"我的空间"

- **会话引用与产出直链（B0–B5）** —— 聊天里智能体读写过的文件在会话资源条直接可点、可预览；采集走 post_acting 单点，呈现三层（产出卡 / 折叠资源条 / 会话抽屉）。
- **预览越权 P0 收口** —— 此前预览端点可读任意文件（实测 200 读到 `etc/passwd`），现按工作区边界拒绝（403）。
- **我的空间目录由系统规划** —— `files/{YYYY-MM}/{日期}_{任务名}/`，写入路径唯一插入点收口，目录不再由模型随手编，跨月不回填。
- **台账跟着文件走** —— 标题兜底（空标题 94 → 0）、文件换目录台账跟随迁移（含会话引用一起搬）、缺失超两个巡检周期软删（不再挂死链）；铁律不变：任何路径都不删文件系统文件。
- 聊天输入区资源级联与媒体类型识别；级联选择里导航容器不再被当成"文件"。
- 移除 Seafile 后端，我的空间统一走本地文件服务 + 搜索。
- 图片缩略图重复与 404 修复（统一 `toDisplayUrl` 口径 + 按文件名去重）；用户消息媒体块落库保留。

### 新增 · 上下文预算与压缩（健壮性主战场）

- **窗口真源被消费** —— 上下文窗口取模型自报值，每个模型请求都有超时；`max_input_length` 降级为显式覆盖/兜底。
- **压缩改分片 map-reduce 并禁止整块丢弃**；分块摘要真正产出摘要（去工具、提示词内写死 JSON 契约、按真实 tokenizer 标定）；硬修剪归档的行排队补摘要，摘要不再被覆盖。
- **消灭 422 死锁** —— 预算闸门三处真缺陷修复（此前对大会话必然 422）；溢出轮也排后台压缩，会话不再被永久卡死。
- 上下文优化 P1–P3：摘要预算、`doc_digest` 异步化、工具输出智能压缩。
- **长文档分页基座强制生效** —— 大文件不再整读爆上下文；`write_file` 去重复前缀并自动建父目录。
- 固定开销降到窗口 12%：技能索引压缩、`browser_use` schema 精简、记忆侧修链。

### 新增 · 技能触发链治本

- 技能索引恒空的根因修复（接上 `discover`、与可加载技能集对齐、中文匹配、正则通道）。
- 索引行从"描述"改成可匹配的"触发句"；frontmatter 支持 YAML 块标量（`description: >` / `|`）。
- 给无自声明触发词的技能补 `trigger_keywords` 通道，dev 池 19/19 全覆盖，索引关键字 176 → 215。

### 新增 · 工具、护栏与沙箱

- **工具护栏统一引擎收口** —— 规则真源归一到单份 YAML；scope 看得见引号里的路径，内联解释器不再放行 `/root`（跨目录 L2 漏洞）。
- 护栏不再把"聊天里生成 PDF"封死；`doc_reader` 装饰器错挂内部函数导致工具注册成无参空壳——注册名单一权威化。
- `browser_use` 补齐签名与模块级 executor，消灭三条必崩路径；MCP 断连保留工具缓存、重连后主动刷新。
- 沙箱 `RLIMIT_AS` 不再杀死 node，附工具链自检。

### 新增 · 交互与运行时

- 审批不再发死卡片——超时落库、服务端倒计时、死审批可见。
- 切回运行中会话可完整恢复状态；空心项落地（首页/消息中心挂载、调度器单点选举、审计镜像钩子）。
- 顶栏低频项迁入用户下拉，显示设置并入个人设置抽屉。
- 外部系统登录收敛为单一真源；智能体命名双轨制治本（单一权威 ID，杜绝二义性）。
- 拦住"知识库引用材料"整块被复述到回答里；经验抽取移出流关键路径、体量上限与失败退避。

### 变更 · 模型管理

- 点击"添加模型"不再自动拉取提供商全量模型列表（大提供商上必卡），保留手动"自动获取模型"按钮由用户主动触发。

### 配置与升级注意

- 版本号来源不变：`COAPIS_VERSION` 环境变量（dev 1.2.0）。
- 我的空间新目录仅对**新写入**生效，存量文件不搬迁。

### 测试

- 全量 1,079 项通过；dev 环境 E2E 实测：目录规划写入、直链预览、台账跟随与软删、技能触发全覆盖均通过。

---

## [v1.1.0] - 2026-10-16

> 覆盖 v1.0.6 → v1.1.0 共 65 次提交（v1.0.7 ~ v1.0.9 为生产线上小步版本，未单独记录条目，一并并入本版本）。

### 新增 · 记忆体系

- **记忆整合四阶段 dream 流水线** —— 信号提取 → 两级 dream → 长期台账 → 时间线，配套成果台账 API。
- **成果台账升级** —— `file_records` 扩列 `title/status/updated_at/description`，巡检补登记台账上线前的存量文件，来源可审计。
- **记忆台账桥接** —— 时间线摘要注入系统提示词；`memory_search` 双轨（文件 ∪ 台账）。
- **workspace 作用域接口补全 + 哈希弱语义相似度** —— 记忆按 workspace 隔离，检索容忍表述差异。
- **场景共享记忆读写与跨用户共同进化**。
- 记忆/时间线 API 改按 username 维度过滤，与记忆子系统口径对齐。

### 新增 · 上下文与工具预算

- **ToolManager：工具分组 + 元工具按需装备** —— 工具不再全量常驻，模型自助装备；实测首轮工具 schema **44,677 → 14,336 字符（-67.9%）**。
- **上下文预算单一来源** —— 窗口大小取模型自报值（Ollama 实测 102,400，此前配置虚构 131,072），按实测 1.1 字符/token 换算；全部 LLM 调用点接入预算闸门；**删除第二台压缩器（839 行）**，上游成为唯一压缩器。
- **治理地基** —— 模型限制单一来源台账 + 六档降级阶梯 + 六项模型兼容清洗函数 + 影子观测开关。

### 新增 · 权限与安全

- **权限门 fail-closed 迁移 + 快速通道收紧 + 死模块清理** —— 修复 52 条门失效与 175 条快速通道越权。
- **MCP 出站身份按请求隔离** —— 令牌不再跨用户串号（并发 12 次实测零串号）；`gateway/call` 权限键由 `mcp:write` 修正为 `mcp:read`，普通用户可调用工具。
- **账号分裂根治** + 全链路访问日志 + 401 竞态防护（无 token 请求不再清除刚设置的令牌）。
- 删除休眠的 SEM 会话执行分级干预（-1,578 行）。

### 新增 · 会话与资源

- **资源契约 R1/R2** —— 清单面 + 巡检 + 会话删除流转；资源契约消费面（文件/台账统一适配）。
- **通用级联资源菜单** + 目录引用语义治本 + 引用条收口 + 级联子菜单独立层。
- **我的空间筛选拆成来源 / 分组 / 视图三个正交控件**（五维文案）。
- **会话文件归属/共享** + 模型解析自愈。
- 聊天标题显示会话名（不再恒为"新聊天"）；修复聊天页 `/api/chats` 每秒 30 次轮询死循环。

### 新增 · 模型管理

- 用户全局模型偏好接线 + 模型芯片按类型分流 + **模型切换热重载修复**（切换即时生效）。
- 场景技能触发权威化；移除僵尸 ModelPickerModal 与 useModelChoice 兼容层。

### 新增 · 评测与治理

- **M0 智能体能力评测体系** —— 40 题基线（首测通过率 27.5% / 均分 0.531）。
- **ComplexityClassifier 计划授权判级** —— 规则判级 + lite judge，20 题校准 80%。

### 变更 · 配置语义（升级需注意）

- `max_input_length` 由"窗口真值"降级为**显式覆盖/兜底**；`max_sequence_length` 降级为兜底。
- `formatted_chars_per_token` 4.7 → **1.1**（实测标定）；工具结果裁剪阈值 50,000 → **12,000** 字符。
- 新增开关 `tool_groups_enabled`（默认开，关闭即回到全量注入）；`shadow_mode_enabled` 默认关闭。
- 版本号来源：`COAPIS_VERSION` 环境变量（dev 1.1.0）。

### 修复 · 数据库与部署

- 企业版启动自动执行 `alembic upgrade head` + 修复全新库迁移漂移 + 迁移 0007 PG 兼容。
- `foundation.db` 缺 `__init__` 致 DB 通道恒失效；停用 `token_usage_details.json` 迁移。
- 统一 bcrypt 哈希；`jwt_secret` 支持 `COAPIS_JWT_SECRET` 环境变量（env 优先于 auth.json）。
- 定时任务三重执行与投递断裂根治；主动推送支持 `console:{username}` 兜底投递。

### 工程

- **依赖体检** —— `requirements.txt` 镜像 `pyproject` 声明（补 sqlalchemy/alembic 等启动级依赖）+ CI 真化。
- **测试树合并** —— 两份测试树合并为 `server/tests` 一份；修 pytest 失效配置键与裸跑崩溃。
- 剥离 C2A 代码至独立项目 `coapis-c2a`，本仓只留集成接缝。

---

## [v0.13.0] - 2026-08-06

### Fixed

- **Onboarding API** — Fixed `complete_onboarding` endpoint using module-level `WORKSPACES_DIR` import (`from ...constant`) to resolve `No module named 'coapis.app.constant'` error caused by stale `.pyc` cache. Profile identity now correctly writes to `PROFILE.md`.
- **Bootstrap identity extraction** — Added `_save_identity_from_conversation` to `BootstrapHook` so user identity (name, style, role) from bootstrap conversation is automatically saved to `PROFILE.md` when onboarding completes.
- **Scene management API** — Verified all `@require_permission` decorated endpoints (`create_scene`, `update_scene`, `delete_scene`) have `request: Request` as first parameter, preventing `AttributeError` on Pydantic model.

### Infrastructure

- **Mycom deployment** — Switched to `docker compose build` + `--force-recreate` workflow for reliable image replacement. Dockerfile.patch now includes auth.py and bootstrap.py fixes.
- **Node.js 20.x LTS** — Container image includes Node.js for stdio-class MCP servers (e.g., Gitee MCP via npx).

## [v0.12.2] - 2026-08-04

### Fixed

- **Skill upload context reload** — Skill uploads now synchronously reload the agent's skills context instead of using a background async task, ensuring newly uploaded skills are immediately available in LLM conversations without silent failures or cache issues.

## [v0.12.0] - 2026-07-31

### Fixed

- **Tool-call crash** — Corrected `PolicyContext` import path in `react_agent._acting` (`from .policy_engine` → `from .tools.policy_engine`). The broken import caused `ModuleNotFoundError` on every tool call, which was surfaced as `MODEL_EXECUTION_FAILED` and aborted the chat stream.
- **Skills default enabled** — Newly created/imported skills now default to `enabled=True` across all entry points (upload, import, frontend save, skills manager), so agents can discover them immediately without manual activation.

### Infrastructure

- **Full image release** — `coapis-agent:0.12.0` is now built from the full Dockerfile instead of a patch layer. The `Dockerfile.patch` workflow is retired; future releases use clean tagged images.

## [v0.11.3] - 2026-07-30

### Features

- **QwenPaw Runtime Hook System** — 8-phase topological hook framework (CONTINUE/SHORT_CIRCUIT/SKIP_AGENT) for dispatch/build/execute/post-process stages; enables audit logging, governance, and custom injects without modifying core agent logic.
- **AgentMode Declarative Profiles** — Packs commands, tools, hooks, and prompt contributors into scene-specific modes activated by `is_active(ctx)`; supports per-user personalization.
- **ToolDescriptor Governance** — Adds `requires_modes/requires_skills/requires_features/requires_sandbox/governance` metadata plus two-layer policy engine (builtin_rules + user_rules).
- **Audit Logging (SQLite)** — Structured 5W audit trail (who/what/when/outcome/why) with auto-cleanup and indexed queries.

### Refactor

- **Permission module alignment** — Backend `require_permission` keys now match 27 runtime modules exactly.
- **scene_filter dead code removal** — 26 files, -238/+28 lines.

### Infrastructure

- **Node.js 20.x LTS in Docker** — Enables `npx`/`node`-based stdio MCP servers (e.g. Gitee MCP).

### Bug Fixes

- **MCP persistence** — Removed `mcp` from `_AGENT_GLOBAL_INHERITED_FIELDS` so configs save correctly.
- **MCP tools list API** — Fixed wrong import path, missing `username` in `get_workspace`, wrong attribute name (`mcp_manager` → `_mcp_manager`).
- **Sidebar submenu collapse** — Removed CSS `!important` rule that blocked Ant Design's `display: none`.
- **Scene creation 500** — Fixed `@require_permission` receiving Pydantic model instead of `Request`; corrected `create_scene` signature.
- **Tag selector API** — Consolidated parallel API calls into single `/api/admin/tags?enabled=true` query with `useMemo` tree computation.
- **cron_scheduler import path** — Fixed 2-dot relative import on line 159 that caused `ModuleNotFoundError` on `action=add`.
- **daily_memory syntax error** — Replaced invalid Chinese curly quotes `""` with `「」` to fix `SyntaxError` that broke all 30 builtin tools registration.
- **SSO default password** — Set to `123456`, changeable by users.

### Features

- **PlanNotebook enabled by default** — LLM decides autonomously whether to plan.
- **Security policy relaxation** — Workspace-level demotion for `python/python3`, fixed inline interpreter regex; package managers and git/wget/curl relaxed to audit mode.

## [v0.11.2] - 2026-07-30

### Infrastructure

- **Shared Runtime Pool** — All runtime-installed Python/Node packages share a single directory (`shared_runtime/`), persisted in `WORKING_DIR` and shared across all users and containers. Packages installed via `pip install --user` or `npm install -g` now go to the shared pool and survive container restarts and rebuilds.
- **MCP client environment merge** — `StdIOStatefulClient` and `StatefulMCPClient` configurations now merge the container's base environment with the MCP-specific env, so PATH, NODE_PATH, and other variables are inherited correctly.

### Features

- **install_dependency tool** — A new builtin tool that lets LLM agents install Python (`pip`) or Node (`npm`) packages into the shared runtime pool. Supports optional version pinning and global npm installs. Full audit logging.

### Version

- **Version bump** — `__version__` bumped to `0.11.2`

### Bug Fixes

- **cron_scheduler import path** — Line 159 still used 2 dots (`..app`), causing `ModuleNotFoundError` on `action=add`
- **MCP not persisted** — `mcp` was mistakenly in `_AGENT_GLOBAL_INHERITED_FIELDS`, removed so configs save correctly
- **MCP tools list API** — Fixed wrong import path, missing `username` in `get_workspace`, and wrong attribute name (`mcp_manager` → `_mcp_manager`)
- **Sidebar submenu won't collapse** — Removed CSS `!important` rule that overrode Ant Design's `display: none`
- **Scene creation 500 error** — Fixed `@require_permission` decorator receiving Pydantic model instead of `Request` object; corrected `create_scene` signature to `request: Request` + `Body(...)` for scene body parameter
- **Tag selector optimization** — Consolidated two parallel API calls into single `/api/admin/tags?enabled=true` query; added `useMemo` for tree data computation; reorganized dimension tags as tree parents with category children

### Infrastructure

- **Node.js 20.x LTS in Docker** — Enables `npx`/`node`-based stdio MCP servers (e.g. Gitee MCP)

### Refactor

- **Removed scene_filter dead code** — 26 files, -238/+28 lines
- **Aligned 27 permission modules** — Backend keys matched with runtime config

### Features

- **PlanNotebook enabled by default** — LLM decides autonomously whether to plan
- **SSO default password** — `123456`, changeable by users
- **UserRepository abstraction** — Interface for enterprise PostgreSQL implementation

## [v0.11.0] - 2026-07-24

### 工具系统统一
- **删除冗余工具** — 移除 8 个低价值工具（agent_optimizer, ast_search, delegate_external_agent, knowledge_rag, materialize_skill, security_scan, structured_logger, workflow_engine）
- **删除旧版 builtin.py** — 统一使用 tools/*.py 注册表
- **工具分组分类** — 新增 basic/web/media/agent/data/other 六大分组，替换原有 scene 分类
- **工具管理重构** — 从用户级 tool_state.json 改为全局 config.json 控制

### 命令分级优化
- **新增降级规则** — 为 17 个命令添加 `scope: workspace` 降级规则（jq, yq, bash, curl, wget, git, python, pip, npm, rsync 等）
- **修复复合命令解析** — 支持 `&&`, `||`, `|`, `;` 分隔符的正确拆分
- **修复降级规则匹配** — 修复 `_context` 属性未初始化和 `_request_context` 字段名问题
- **例外规则优化** — 修复 curl/wget POST 请求检测 pattern，新增系统目录输出拦截

### 核心修复
- **进度摘要消息** — 修复 role=system 导致 OpenAI API 报错（改为 role=user）
- **AttributeError 修复** — 修复 `get_text_content()` 返回 None 导致的字符串操作错误
- **审批 session 对齐** — 修复 console 审批 ApprovalCard 不显示问题
- **react-syntax-highlighter** — 统一版本为 15.6.6，解决 CodeHighlighter 加载失败

### 清理优化
- **删除备份目录** — 移除 `_archive/` 和 `_backup/` 目录（46 个文件）
- **删除临时脚本** — 移除 analyze_homogeneity.py, assign_scenes.py, fix_*.py 等临时修复脚本
- **删除临时文档** — 移除 PATH_ANALYSIS_REPORT.md 等临时分析文档

## [v0.9.3] - 2026-07-05

### 开源准备
- **全面安全审计** — 扫描敏感信息、硬编码路径、内网 IP，修复 18 个文件中的敏感信息泄露
- **清理历史遗留** — 删除所有 `_bak`/`.bak` 备份文件（10 个）、`security/security/` 嵌套目录（23 个）、`_backup_20260627/` 目录
- **路径标准化** — 将 16+ 个文件中的硬编码内部路径 `/apps/ai/coapis` 替换为环境变量链式读取，默认 `~/.coapis`
- **品牌统一** — 清理所有 `EaterClaw`/`eater-claw` 旧品牌残留（supervisord、Dockerfile、permissions.json、vectors.jsonl 等）
- **工具配置架构优化** — 恢复 `_merge_default_tools` validator，确保代码新增工具自动注入已保存配置；序列化时排除 `builtin_tools`
- **配置模板审计** — 清理 14 个 agent.json 中的冗余字段（`tools`、空 `owner`、`None` priority、重复 `running`、过时 `plan`）
- **更新 .gitignore** — 移除旧品牌引用，增加临时文件、备份文件和本地配置排除项
- **更新文档** — README.md 版本号同步至 0.9.3，SECURITY.md 更新版本支持表

### 修复
- `core.py` — 将 `eaterclaw` 路径引用替换为 `AGENTS_DIR`/`WORKSPACES_DIR` 常量
- `builtin.py` — 3 处 `eaterclaw` 品牌引用替换为 `coapis`
- `constant.py` — 默认 `WORKING_DIR` 从 `/apps/ai/coapis` 改为 `~/.coapis`，支持 `COAPIS_WORKING_DIR` 环境变量覆盖
- `system/defaults.py` — 移除 `DEFAULT_ENV_VARS` 中的硬编码路径默认值
- `migrate_cmd.py`、`migrate_memory.py`、`system/migrate.py` — 迁移工具默认路径改用环境变量

## [v0.8.60] - 2026-07-01

### 新增
- **品牌升级** — 项目从 EaterClaw 正式更名为 CoApis（蜂巢）
- **配置管理** — 新增 `ToolsConfig` 全局工具配置，统一管理内置工具启用状态
- **多智能体协作** — 新增 `multi_agent_manager.py`，支持智能体间通信与协作
- **记忆系统升级** — 新增 `reme_light_memory_manager.py`，支持轻量级记忆管理与压缩

## [v0.8.0] - 2026-06-20

### 新增
- **企业级特性** — 新增 license 管理、权限矩阵、审计日志等企业级功能
- **安全框架** — 新增 `security/` 模块，包含沙箱执行器、审计链、技能扫描器
- **数据迁移** — 新增版本化数据迁移系统，支持按版本递增、幂等、可重入
- **CLI 工具** — 新增 `coapis` CLI，支持 serve、migrate、doctor 等命令

## [v0.7.18] - 2026-06-12

### 新增工具
- **结构化日志** — structured_logger，JSON 格式 + 级别过滤 + 字段搜索 + 自动轮转压缩
- **分布式追踪** — trace_ops，创建/结束追踪 + span 耗时 + 瀑布图 + 性能分析
- **健康检查** — health_check，HTTP/TCP/自定义脚本探活 + 历史记录 + 自动触发 auto_heal

## [v0.7.17] - 2026-06-12

### 新增工具
- **SQLite 数据库操作** — db_ops，CRUD + 索引 + 迁移 + 统计，支持多数据库
- **缓存管理** — cache_ops，TTL 过期 + LRU 淘汰 + 批量操作 + 命名空间
- **消息队列** — queue_ops，生产/消费/延迟队列/死信队列 + 优先级 + 重试机制

## [v0.7.16] - 2026-06-12

### 新增工具
- **多渠道通知推送** — notify_ops，console/webhook/email 通知 + 模板变量注入 + 历史记录 + audit_log 联动
- **跨用户状态共享** — shared_state，键值存储 + 乐观锁/悲观锁 + TTL 过期 + 变更追踪
- **任务分发** — task_delegation，任务 CRUD + 分配 + 优先级 + 依赖关系图 + 状态流转

## [v0.7.15] - 2026-06-11

### 新增工具
- **快速 Mock API** — api_mock，基于 JSON 定义生成 Mock 端点，支持动态响应 + 延迟模拟 + FastAPI 脚本生成
- **Schema 校验** — schema_validate，JSON Schema 数据校验 + OpenAPI 定义检查 + 路由完整性检测
- **CHANGELOG 生成** — changelog_gen，基于 git log 自动分类整理（Features/Bug Fixes/Performance...）+ 标签对比

## [v0.7.14] - 2026-06-11

### 新增工具
- **知识库** — knowledge_base，文档入库（分块、向量化、索引），支持文件/URL/直接输入，与 embedding_ops 联动存储
- **RAG 语义检索** — rag_search，从知识库语义检索相关片段并注入上下文，与 knowledge_base + context_manager 联动
- **多格式文档解析** — doc_reader，PDF/DOCX/PPTX/XLSX/图片OCR → 结构化文本，支持自动格式检测 + 直接入库

## [v0.7.13] - 2026-06-11

### 新增工具
- **LLM 调用封装** — llm_ops，summarize/translate/classify/extract/rewrite/analyze + token 成本追踪，与 resource_guard 联动预算控制
- **Prompt 模板管理** — prompt_builder，模板 CRUD + 变量渲染 + 版本管理 + A/B 测试
- **向量化存储** — embedding_ops，文本嵌入 + 存储 + 语义搜索 + 命名空间管理，为 knowledge_base/rag_search 提供底层支撑

## [v0.7.12] - 2026-06-11

### 新增工具
- **密钥泄露检测** — secret_scan，40+ 正则模式 + entropy 检测 + 20+ 种密钥格式（AWS/GitHub/Slack/OpenAI/Stripe 等）
- **依赖漏洞扫描** — dependency_audit，npm/pip/go 依赖扫描 + error_recovery 修复建议 + memory_manager 历史记录
- **操作审计日志** — audit_log，SHA-256 链式哈希不可篡改 + tool_stats 联动统计

## [v0.7.11] - 2026-06-11

### 新增工具
- **性能监控** — perf_monitor，CPU/内存/磁盘/进程监控 + 阈值告警，与 tool_stats 联动检测工具延迟飙升和错误率异常
- **自动修复** — auto_heal，检测磁盘满/内存不足/僵尸进程等问题，结合 error_recovery + checkpoint_tool + memory_manager 实现修复前快照和经验记录
- **资源守卫** — resource_guard，Agent 自身资源预算管理（token 限额/调用频率/内存上限），结合 context_manager 持久化 + tool_stats 统计，超限自动拦截

## [v0.7.10] - 2026-06-11

### 新增工具
- **压缩解压** — archive_ops，zip/tar/tar.gz/tar.bz2/tar.xz 压缩解压，支持 list 查看归档内容、flatten 扁平化解压
- **加密工具** — crypto_ops，MD5/SHA 哈希计算、文件多算法哈希、HMAC 签名/验证、base64 编解码
- **环境变量管理** — env_manager，读取/设置/列出环境变量 + .env 文件读写管理，敏感变量自动检测隐藏
- **剪贴板** — clipboard_ops，读取/写入系统剪贴板（Linux xclip/xsel + Mac pbcopy/pbpaste）

## [v0.7.9] - 2026-06-11

### 新增工具
- **Git 操作** — git_ops，封装 status/diff/log/commit/branch/merge/stash/add/push/pull/fetch 十一种操作，替代手动执行 git shell 命令
- **定时任务** — cron_scheduler，基于系统 crontab 管理定时任务，支持 list/add/remove/enable/disable/show
- **文本处理** — text_processor，编码解码（base64/url/html/hex）+ 文本统计 + 正则替换/提取 + 大小写转换

## [v0.7.8] - 2026-06-11

### 新增工具
- **代码执行器** — code_runner，安全执行 Python/Node 代码片段，子进程隔离 + 超时控制 + 输出捕获
- **代码格式化** — code_formatter，black 格式化 Python，prettier 格式化 JS/TS/JSON/CSS/HTML，支持文件回写
- **代码文档生成** — code_docgen，基于 ast 解析 Python 源码，提取函数签名/参数/类型注解/docstring，输出 markdown/json

## [v0.7.7] - 2026-06-11

### 新增工具
- **数据处理** — data_processor，CSV/JSON 读取/过滤/转换/统计，7 种过滤操作符（eq/neq/gt/lt/gte/lte/contains），自动识别数值列计算 min/max/mean/sum
- **测试运行器** — test_runner，封装 pytest/unittest/npm/maven/go，自动检测框架，解析输出摘要
- **部署助手** — deploy_helper，Docker 构建/运行/停止/状态 + docker-compose up/down/ps/logs，支持 v2 自动检测

## [v0.7.6] - 2026-06-11

### 新增工具
- **上下文管理** — context_manager，跟踪当前任务/打开文件/待办事项/关键决策，帮助 Agent 在多轮对话中保持连贯
- **错误恢复** — error_recovery，17 种常见错误模式库（Python/Network/Docker/Git/Node），自动分析并建议修复方案
- **批量操作** — batch_ops，安全的批量文件操作（find/replace/move/copy/stats），替代 sed/awk/shell，支持 dry_run 预览

## [v0.7.5] - 2026-06-11

### 新增工具
- **HTTP 客户端** — http_client，支持 GET/POST/PUT/DELETE/PATCH 七种方法，带超时重试、JSON 解析、安全防护（阻止内网端点）
- **工具使用追踪** — tool_stats，记录调用次数/成功率/耗时，JSON 存储，提供 record_tool_call() API 供框架集成

### 提示词优化
- **工具链使用指南** — 三语 AGENTS.md 新增「工具链使用指南」section，教 Agent 组合使用工具完成复杂任务（代码修改/问题排查/外部集成/学习积累四种流程）

## [v0.7.4] - 2026-06-11

### 新增工具
- **会话笔记** — notes，轻量级会话级笔记，支持 add/list/search/delete/clear + tag 标签过滤，与 memory_manager（长期记忆）互补
- **代码审查** — code_review，Python/JS/TS 轻量级静态分析，4类规则共13条（安全/复杂度/最佳实践/代码异味），质量评分机制

### 优化
- **工具标签补全** — 全部 30 个 builtin 工具补全 tags 标签，提升工具可发现性

## [v0.7.3] - 2026-06-11

### 新增工具
- **文件差异对比** — file_diff，支持 unified 和 side_by_side 两种 diff 模式，补全 edit_file 只能替换不能对比的短板
- **项目结构分析** — project_analyzer，扫描目录结构、统计语言分布（35+ 种）、识别项目类型（Python/Node/Go/Rust/Docker/FastAPI/React 等）

### 提示词优化
- **代码修改规范** — 三语 AGENTS.md 新增「代码修改规范」section，指导 Agent 用 edit_file + checkpoint_tool + file_diff 组合安全修改代码

## [v0.7.2] - 2026-06-11

### 新增工具
- **检查点管理** — checkpoint_tool，封装 git commit/checkout/diff/log，支持创建快照、恢复、差异比较、查看历史
- **图像生成** — image_gen，FAL API（AI 文生图）+ 本地占位 SVG 双后端，支持 prompt/size/style 参数
- **会话搜索** — session_search，搜索 JSONL 历史、workspace 聊天记录、memory markdown 三种来源

## [v0.7.1] - 2026-06-11

### 新增工具
- **内置网络搜索** — web_search 工具，支持 Tavily（AI 搜索）+ DDGS（免费）双后端自动 fallback，10 分钟内存缓存
- **AST 代码搜索** — ast_search 工具，封装 ast-grep CLI，支持 Python/JS/Go/Rust 等 18 种语言的语法级精准搜索，与 grep_search 互补
- **结构化记忆管理** — memory_manager 工具，JSON 索引存储在 memory/ 目录，支持 add/search/remove/list 操作和模糊搜索

## [v0.7.0] - 2026-06-11

### 新增工具
- **TODO 工具** — 会话级任务清单管理，支持 add/update/remove/complete/list 五种操作，存储在 `files/.todo.json`，适用于 3+ 步骤复杂任务的执行追踪

### 安全增强
- **敏感文件名拦截** — file_guardian 新增 28 个敏感文件名模式（.env、config.yaml、docker-compose.yml、id_rsa、*.pem、*.db 等），自动拦截敏感配置和密钥文件的读写
- **危险命令规则扩展** — YAML 规则从 20 条增至 24 条，新增 SQL 注入（DROP TABLE/DATABASE）、rm -rf 强制删除、环境变量 dump、chmod 递归危险权限 检测

### 提示词优化
- **主动澄清指引** — 三语 AGENTS.md（zh/en/ru）新增「主动澄清」section，引导 Agent 在任务目标不明确、多路径选择、关键参数缺失、不可逆操作、表述模糊矛盾 5 种场景下主动向用户提问

## [v0.6.2] - 2026-06-11

### Bug 修复
- **发送按钮状态修复** — 流式输出期间正确显示停止按钮，SSE 完成后及时重置 loading 状态，解决停止按钮卡住问题
- **停止按钮样式优化** — 流式输出时停止按钮改为红色，视觉上更明确区分发送与停止操作
- **备份页容错加载** — 备份列表页 agents API 调用失败时优雅降级，不阻塞备份列表正常加载

## [v0.5.2] - 2026-06-11

### 安全加固
- **CronManager owner_user_id 约束** — 所有定时任务的 target_user_id 在加载和执行时强制校验，不匹配自动修正+日志告警，防止越权执行
- **Executor 执行层断言** — CronExecutor 执行时二次校验 target_user_id == owner_user_id，不匹配直接 abort

### 心跳 Session 路径修复
- **心跳存储路由** — 有 user_id 时写入 `workspaces/{user}/chat/`（标准路径），无 user_id 时写入 `tmp/heartbeat/{agent_id}/`，不再写入 `agents/{agent_id}/sessions/`
- **心跳清理简化** — `_cleanup_heartbeat_sessions` 只清理 `tmp/heartbeat/`，标准路径由 ChatManager 负责

### 测试
- 新增 11 个单元测试：owner 校验(2)、Executor 断言(2)、心跳路径路由(3)、Registry 传入(1)、清理逻辑(3)

## [v0.5.1] - 2026-06-10

### 记忆系统重构
- **简化用户级目录结构** — 移除 `workspaces/{user}/evolution/`，用户目录仅保留 `MEMORY.md` + `memory/` + `agents/`，逻辑更清晰
- **进化数据集中化** — 用户级进化数据统一存储在 `system/evolution/`，不再每个用户重复存放
- **临时数据独立目录** — 新增根目录 `tmp/`，存放对话轨迹、经验缓冲等临时数据，与系统配置 `system/` 分离
- **BackendReview 路径修复** — Review 文件从 `user/evolution/reviews/` 迁移到 `system/reviews/`，全局共享

### Bug 修复
- **EvolutionEngine 路径错误** — 新增 `workspace_dir` 参数，替代隐式的 `data_dir.parent` 推断，修复智能体记忆文件定位错误
- **用户级进化路径** — `workspace.py`（旧版/新版）中用户智能体的进化数据不再错误写入用户目录

### 运维增强
- **CleanupManager** — 新增系统过程数据自动清理管理器，支持按规则删除/归档过期文件（默认：轨迹1天、经验7天、Review 30天、审计90天）
- **DiskMonitor** — 新增磁盘空间监控器，实时监控各目录使用情况，空间不足时告警
- **数据迁移脚本** — 新增 `migrate_memory.py`，支持 `--dry-run` 预览模式，自动备份旧数据，一键迁移到新结构
- **MemoryManager 简化** — 仅管理 `USER.md` 和 `MEMORY.md`，移除 `AGENTS.md`/`SOUL.md` 的重复读写逻辑

### 测试
- 新增 15 个单元测试 + 3 个集成测试，覆盖路径常量、MemoryManager、EvolutionEngine、CleanupManager、DiskMonitor、迁移脚本

## [v0.5.0] - 2026-06-09

### 技能进化系统
- **触发因果链追踪** — 从用户提问到技能选择到执行效果，完整记录每次技能使用的因果关系
- **五维效能评估** — 量化评估每个技能的触发率、成功率、用户满意度等指标
- **版本管理与回滚** — 技能每次变更自动归档，支持一键回滚到任意历史版本
- **自进化机制** — 技能根据使用数据自动优化触发词和内容，所有改进草稿需人工审批
- **晋升与退役** — 高效技能自动晋升到更高级别，长期低效技能标记退役
- **跨 Agent 传播** — 一个 Agent 验证有效的技能改进，可安全地推广给其他 Agent
- **三级技能体系** — 全局 → 用户 → 智能体级技能，逐层覆盖，灵活定制

### 权限体系
- **细粒度权限管控** — 后端统一管控，前端只读/写入模式自适应
- **魔法命令分级** — 高危命令（模型切换、跨会话停止、守护进程管理）按角色分级控制
- **前端只读模式** — 普通用户隐藏管理类写操作，界面自动适配

### 多用户与安全
- **聊天历史缓存修复** — 三层防御确保每次查看历史都拉取最新数据
- **ACP 跨 Agent 通信** — 统一配置路由，支持 Agent 间协作
- **用户数据隔离加固** — 9 层防护确保用户间数据零泄露

## [v0.3.7] - 2026-06-09

### Added
- 技能列表按分类分组展示，支持来源标记（全局/用户/智能体）
- 全局技能可被智能体级禁用
- 技能分类管理界面

## [v0.3.6] - 2026-06-09

### Added
- 技能按需加载优化，减少 prompt 膨胀
- 工具使用统计埋点
- 幂等工具调用缓存
- 技能描述分层加载（摘要 → 详情按需展开）
- 插件式工具注册机制

## [v0.3.5] - 2026-06-09

### Added
- 权限管理架构改造：后端统一管控菜单和功能访问
- 前端移除硬编码权限判断，改用服务端驱动的访问控制

## [v0.3.0] - 2026-06-08

### Added
- 多模块存储架构改造：消息按智能体隔离存储
- JSONL 轮转策略（10MB 阈值，保留历史备份）
- 心跳 session 过期清理与执行结果持久化
- 统一 Cron 定时任务 API

## [v0.2.2] - 2026-06-08

### Added
- Admin/用户权限隔离与越权测试验证

## [v0.1.0] - 2026-05-06

### Initial Release
- 多用户服务端 AI 智能体平台
- Docker 一键部署
- 聊天、文件管理、进化仪表盘
- 企业级功能：多租户隔离、审计日志、用户管理
- 分层记忆与智能进化系统
- 37+ 内置技能，按需加载
