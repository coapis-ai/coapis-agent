# as2 依赖升级 · B0 实测复核（2026-12-01）

> 本文件是 as2 分支的**权威事实口径**。此前 seq 97822 的粗测结论（"100 触点 48 通 52 炸"）
> 是**按模块导入链**统计的，把传递性失败重复计入，严重高估了面。本文件以 AST 实测 + 测试收集实测为准。

## 1. 环境

| 项 | main（现网/dev 运行态） | as2 靶场 |
|---|---|---|
| 容器 | `coapis-server-dev` | `as2-lab`（镜像 `coapis-as2:base`，代码挂载 `/work`） |
| agentscope | 1.0.21 | 2.0.12 |
| agentscope-runtime | 1.1.6.post2 | 1.1.6.post2 |
| mcp | 1.29.0 | 2.3.0（被 agentscope 2.0.12 强制 `>=2.0.0`） |
| agent-client-protocol | 1.0.0 | 1.0.0 |
| 测试可收集 | **2507 / 0 error** | **1259 / 84 error** |

## 2. 崩溃面（84 个测试文件，按根因归组）

| 根因 | 崩的测试文件数 |
|---|---|
| `agentscope.token` 模块删除 | 37 |
| `agentscope.agent._react_agent` 私有路径删除 | 19 |
| `agentscope.agent.ReActAgent` 类删除（2.0 为 `Agent`） | 10 |
| `agentscope.tool.{execute_python_code,view_text_file,write_text_file}` | 9 |
| `agentscope.plan` 模块删除 | 6 |
| `agentscope.memory` 模块删除 | 1 |
| `agentscope.session` 模块删除 | 1 |
| `mcp.shared.session.ClientSession`（mcp 2.x 路径变更） | 1 |

产品侧真实触点：**22 个文件**（`server/tests/as2_v1_surface_allowlist.json`，棘轮基线）。

## 3. 2.0.12 的真实形状（探针实测，非文档转述）

- 入口签名：`Agent(name, system_prompt, model, toolkit, middlewares, state, offloader,
  model_config, context_config, react_config, injection_config)`
  —— `sys_prompt`→`system_prompt`，**formatter 参数消失**，`memory`→`state: AgentState`。
- 公共方法只剩 `reply / reply_stream / observe / compress_context`；
  **没有 `print`、没有 `set_console_output_enabled`、没有 `register_instance_hook`、
  没有 `state_dict/load_state_dict`、没有 `interrupt`**。
  我方现有 `register_instance_hook` 调用 **27 处**，`self.print/agent.print` **29 处**。
- 新增可替代物（实测存在）：`state.{AgentState,Task,StateModule}`、
  `middleware.{MiddlewareBase,ToolMiddlewareBase,ReplyBudgetControlMiddleware,TTSMiddleware,RAGMiddleware,AgenticMemoryMiddleware,Mem0Middleware,ReMeMiddleware}`、
  `event.*`（34 种事件，替代 `stream_printing_messages`）、
  `tool.{Bash,Read,Write,Edit,Glob,Grep,TaskCreate,TaskGet,TaskList,TaskUpdate,FunctionTool,Toolkit,BackendBase}`、
  `skill.{Skill,LocalSkillLoader}`、`sop.*`（SOP 引擎）、`permission.PermissionEngine`、
  `workspace.{DockerWorkspace,E2BWorkspace,K8sWorkspace}`、`app.create_app(...)`。
- 消息块改名：`ToolUseBlock`→`ToolCallBlock`；`ImageBlock/AudioBlock/VideoBlock`→
  `DataBlock + URLSource/Base64Source`。`Msg / TextBlock / ToolResultBlock / ToolResponse` 保留。
- **模型层大换血**：2.0.12 的 `agentscope.model` 里 `ChatModelBase/OpenAIChatModel/
  AnthropicChatModel/DashScopeChatModel` 均不可解析（我方 3 个 ChatModelBase 子类要重写）。
- `agentscope.evaluator` 整体消失。

## 4. 依赖三角（PyPI 元数据实测）

- `agentscope 2.0.12` → `mcp>=2.0.0`、`agent-client-protocol>=0.9.0`、`semantic-kernel==1.4.0`
- `agentscope-runtime 1.1.6.post2` → `mcp>=1.13`、`agentscope>=1.0.14`（**无上界**，声明面兼容）
- `mcp 2.3.0` 拆出 `mcp-types==2.3.0`
- 我方对 mcp SDK 的直接引用 7 个符号，mcp 2.3.0 下 **全部可解析**；
  但 runtime 内部走 `mcp.shared.session.ClientSession`（2.x 已迁走），**runtime 是否真跑得动 mcp 2.3 尚未实测**。

## 5. 被推翻的旧结论

| 旧结论 | 实测 |
|---|---|
| "100 触点 48 通 52 炸" | 按导入链重复计数；真实产品触点 22 文件 / 8 组接面 |
| "mcp 2.3 会让 23 个符号消失" | 我方直接引用 7 个符号全部可解析（旧测把相对导入误判成三方包） |
| "`acp` 缺 8 个符号 = 升级副作用" | **与升级无关**：dev（1.0.21）同样缺，且 `coapis.acp.self_model` 在 dev 里本就 import 失败 |
| "vendor 1.x 模块当脚手架可保行为不变" | 需 vendor 106 文件 / 26k 行（含 model/toolkit/formatter），且仍躲不掉 mcp 2.x —— 等于在仓库里再养一个框架，否决 |

## 6. 修订后的批次（终态 = 全量 2.0 原生，不留 v1 残骸）

| 批次 | 内容 | 出口判据 | 人日 |
|---|---|---|---|
| B0 ✅ | 依赖钉版 2.0.12 + mcp>=2、棘轮闸门、本文件 | 11 条闸门测试绿（已达成） | 0.5 |
| B1 | 块类型与消息面：`ToolCallBlock`/`DataBlock` 迁移，轨迹与 DB 里的旧 `tool_use` JSON 兼容读 | 84→0 收集错误的第一批（token/message 组） | 1.5 |
| B2 | 内核：`react_agent.py` 挂到 `Agent(...)+ReActConfig`，`state: AgentState` 接管记忆 | 内核单测 + 黄金样本对照 | 4 |
| B3 | 钩子：27 处 `register_instance_hook` → `middlewares`；29 处 `print` → event 流 | 工具守卫/审计/埋点行为逐条对账 | 2 |
| B4 | 流式：`stream_printing_messages` → `reply_stream` + `event.*`，SSE 契约不变 | 前端零改动，聊天端到端实测 | 1.5 |
| B5 | 记忆与压缩：`InMemoryMemory/MemoryBase/LongTermMemoryBase` → `AgentState` + `middleware` | 记忆注入/压缩真流量对账 | 2 |
| B6 | 计划：`PlanNotebook/SubTask` → `state.Task` + `Task*` 工具 | 计划卡/看板契约不变 | 1 |
| B7 | 模型层：3 个 `ChatModelBase` 子类 + formatter 并入 model；`ChatResponse` 私有路径收拢 | 模型管理页 + 各 provider 实测 | 1.5 |
| B8 | 工具/MCP/会话/杂项：内置工具换 `Bash/Read/Write`、`StatefulClientBase`、`SessionBase`、tts | 工具端到端 + MCP 连通实测 | 1 |
| B9 | 全量回归 + 黄金样本 + 真流量（聊天/场景/工具/审批/计划/记忆） | 2507 全绿 + 真流量验收 | 2 |

合计 ≈ **17 人日**（原估 6.5 人日系低估，低估原因：当时不知道 formatter 参数消失、hook→middleware、模型层重写、mcp 必须同跳）。

## 7. 现网影响

- as2 分支 **不部署 dev/prod**。dev 与 prod 继续跑 main（agentscope 1.0.21 / mcp 1.29）。
- B1~B8 期间 dev 环境不受影响；B9 通过后才谈上线。
