# agentscope 依赖升级执行细则（as2 · v2）

日期：2026-12-01　分支：`as2`（gitee origin / github 均已推送）
状态：**排期细化版**。本轮不改产品代码，只把"升哪些、按什么顺序升、每步怎么证明没漏功能"钉死。

> v1（commit `381c4e3`）里有 4 个数字是错的，本版全部用实测重做。见 §0。

---

## 0. 对 v1 的更正（先自曝，再谈方案）

| v1 的说法 | 实测结果 | 取证方式 |
|---|---|---|
| runtime 1.0.4 | dev 容器实装 **agentscope-runtime 1.1.6.post2**（PyPI 最新也是它） | `importlib.metadata.version` in `coapis-server-dev`；`pip index versions agentscope-runtime` |
| 2.x 需要 mcp 2.4.x | agentscope 2.0.12 METADATA 写 **`mcp>=1.13`**；mcp 线最新 **2.3.0** | wheel METADATA；`pip index versions mcp` |
| "21 个触点模块 / 10 个断" | AST 全量：**1262 个 prod py 文件里 100 个受影响、209 个 import 站点**；agentscope 侧 39 个符号对（15 模块），runtime 侧 37 个符号对（6 模块） | AST 扫描 `server/`（排除 `.trash`/`tests`） |
| 暗示 ReActAgent 只是换基类 | **agentscope 2.0.12 里没有 `class ReActAgent`**（1.0.21 有 2 处定义 / 25 处文本；2.0.12 有 0 处定义 / 5 处文本） | `grep -r "class ReActAgent"` 计数 |
| 约束文件 `deploy/docker/requirements-constraints.txt:22-24` | 该路径不存在。真实钉位在 **`server/pyproject.toml:9,10,53`**、**`server/requirements.txt:27,28,85,96`**、**`server/deploy/Dockerfile:136,164-165`** | `grep -n` |

教训已记进智能体侧规范（结论一律附探针计数）。

---

## 1. 依赖矩阵（实装 / 声明 / 目标）

### 1.1 dev 容器实装 vs 仓库声明

| 包 | dev 实装 | 仓库声明 | 最新可装 | 谁钉的 |
|---|---|---|---|---|
| agentscope | 1.0.21 | `server/pyproject.toml:9` `>=1.0.0,<2.0.0` | 2.0.12 | pyproject + requirements.txt:27 |
| agentscope-runtime | 1.1.6.post2 | `pyproject.toml:10` `>=1.1.0,<2.0.0` | 1.1.6.post2（**已停更**） | pyproject + requirements.txt:28 |
| mcp | 1.29.0 | `pyproject.toml:53` `==1.29.0` | 2.3.0 | pyproject + requirements.txt:85 + `server/deploy/Dockerfile:136,164-165`（装完 browser-use 后**二次回锁**，防止被抬到 2.x） |
| browser-use | 1.0.6 | `pyproject.toml:30` `==1.0.6` | — | 它自己钉 **`mcp==2.3.0`** ← 与我们的 `==1.29.0` 直接冲突 |
| openai | 3.52.0 | `pyproject.toml:67` `>=2.0.0` | — | 宽松 |
| pydantic | 2.14.3 | 未钉 | — | 由 runtime/as 传递约束 |
| fastapi / starlette / uvicorn / httpx / anyio | 0.163.1 / 1.10.0 / 0.54.0 / 0.28.1 / 4.16.0 | 未钉 | — | 全部由传递依赖决定 ← **升级时最容易漂移的一栏** |

### 1.2 升级会带来的依赖树变化（METADATA 实测）

- agentscope **1.0.21 核心依赖 13 项**：docstring_parser, numpy, **tiktoken**, opentelemetry-{api,sdk,exporter-otlp,semantic-conventions}, python-datauri, python-frontmatter, python-socketio, shortuuid, json5, genson, mcp
- agentscope **2.0.12 核心依赖 26 项**，新增：**mcp>=1.13**, **fastmcp-slim[client,server]>=0.6.0**, **httpx2>=2.5.0**, aiofiles, tree-sitter, tree-sitter-bash, pypdf, referencing, json_repair[schema], jinja2, websocket, cryptography, **jsonschema**, psutil；**移除 tiktoken**
- 2.0.12 的 extras 从 `a2a/models/tokens/memory/redis-memory/...` 改名为 `models-gemini/... / storage-redis / memory / a2a / full`
- **mcp 2.3.0 核心依赖 12 项**，含 **mcp-types==2.3.0**（协议类型被拆成独立包）、**httpx2>=2.10**、**sse-starlette>=3.0.0**、starlette>=0.27

⇒ 供应链新增面不小（tree-sitter / pypdf / json_repair / fastmcp-slim / httpx2 / mcp-types），B5 前必须过一轮许可与安全扫描（当前 dev 里 23 个包缺 METADATA，见 §7）。

---

## 2. mcp 三角：v1 说"死锁"，v2 给出真实边界

三条硬约束（全部实测）：
1. `browser-use 1.0.6` 钉 `mcp==2.3.0`
2. `agentscope 1.0.21` 与 `agentscope-runtime 1.1.6.post2` 只使用 **mcp 1.x** 的 API
3. `agentscope 2.0.12` 只使用 **mcp 2.x** 的 API（`mcp.Client`、`create_mcp_http_client`）

### 2.1 mcp 1.29.0 → 2.3.0 符号断点（真装 mcp 2.3.0 跑 import 实测，非猜测）

| mcp 符号 | 1.29 | 2.3 | 谁会挂 |
|---|---|---|---|
| `mcp.Client` | ✗ | ✓ | as 2.0.12 需要 |
| `mcp.client.streamable_http.streamablehttp_client` | ✓ | **✗ 消失**（改名 `create_mcp_http_client`，后者在 1.29 里不存在） | **我方 `mcp_manager.py`/`mcp_stateful_client.py` + as 1.0.21 的 `_http_streamable_client.py`** |
| `mcp.shared.exceptions.McpError` | ✓ | **✗ 消失** | 我方 + as 1.0.21 + runtime |
| `mcp.shared.memory` | ✓ | **✗ 模块消失** | runtime |
| `mcp.server.fastmcp` | ✓ | **✗ 导入即报错**（迁到 `mcp.server.mcpserver`） | runtime（沙箱 browser MCP server） |
| `mcp.types.{Tool,TextContent,CallToolResult,ImageContent,EmbeddedResource}` | ✓ | ✓ | — |
| `mcp.client.session.ClientSession`、`mcp.client.stdio.*`、`mcp.client.sse.sse_client`、`mcp.server.Server` | ✓ | ✓ | — |

### 2.2 结论（口径与 v1 不同）

- **不是"完全死锁"，是"没有中间态"**：`mcp==1.29.0` 下装 as 2.0.12 → 我方/as 用到的 `streamablehttp_client`、`McpError` 全断；`mcp==2.3.0` 下留 as 1.0.21 → as 自己的 streamable 客户端断。
- 所以 **B0–B4 期间 mcp 必须冻结在 1.29.0**，mcp 升 2.3 与 agentscope 升 2.0.12 **必须同一个 commit 内完成**（B5a）。
- browser-use 的冲突今天就在（`pip check` 红），化解方式是**继续不装它**（我方 `agents/builtin/browser_use/tool.py` 已有 MCP 回退路径）。

---

## 3. agentscope 符号级迁移映射（39 对，AST 实测）

### 3.1 零改动 SAME —— 17 对

| module | symbol | nf |
|---|---|---|
| agentscope.model | OpenAIChatFormatter | 15 |
| agentscope.message | ToolResultBlock | 4 |
| agentscope.message | ThinkingBlock | 3 |
| agentscope.model | ChatUsage | 3 |
| agentscope.model | OpenAIChatModel | 3 |
| agentscope.message | Msg | 3 |
| agentscope.model._model_response | ChatResponse | 2 |
| agentscope.message | TextBlock / URLSource / Base64Formatter(FormatterBase) | 2 each |
| agentscope.formatter | AnthropicChatFormatter / GeminiChatFormatter / DeepSeekChatFormatter / OllamaChatFormatter | 2 each |
| agentscope.tool | Toolkit | 2 |

（合计引用最密的 `Msg`/`TextBlock`/`ToolResponse`/`FormatterBase` 都在 SAME 里，这是好消息：消息主干与格式器不动。）

### 3.2 模块还在、符号没了 GONE-SYMBOL —— 11 对

| module | symbol | nf | 2.0.12 的去处 |
|---|---|---|---|
| agentscope.agent | **ReActAgent** | 4 | **无同名类**。改为 `agentscope.agent.Agent` + `ReActConfig/ModelConfig/ContextConfig`；钩子从 `_reasoning/_acting/print` 迁到 `middleware`（2.0.12 有 `MiddlewareBase`、`ReplyBudgetControlMiddleware`、`RAGMiddleware`、`AgenticMemoryMiddleware` 等） |
| agentscope.mcp | StatefulClientBase | 1 | 无。2.0.12 换成 `MCPClient` + `HttpMCPConfig/StdioMCPConfig` |
| agentscope.message | ToolUseBlock | 1 | 改名 `ToolCallBlock`（另有 `ToolCallState`） |
| agentscope.message | ImageBlock / VideoBlock / AudioBlock | 2/2/1 | 合并为 **`DataBlock`** + `Base64Source/URLSource`（我方已直接用 Base64/URLSource，改一处块类型即可） |
| agentscope.pipeline | stream_printing_messages | 1 | 无。2.0.12 走 `agentscope.event` 事件流 + `reply_stream` |
| agentscope.tool | execute_python_code / view_text_file / write_text_file | 1 each | 换成 `ToolBase` 体系（`Bash/Read/Write/Edit/Glob/Grep` + `LocalBackend`） |
| agentscope.model | OpenAIResponseChatFormatter | 1 | 改名 `OpenAIResponseFormatter` |
| agentscope.agent | AgentBase | 1 | 2.0.12 为 `Agent`/`A2AAgent`/`RealtimeAgent` + `AgentState/AgentData` |

### 3.3 整个模块被删 GONE-MODULE —— 11 对（**这批最费工，2.0.12 里没有等价物**）

| module | symbol | nf | 处置 |
|---|---|---|---|
| agentscope.plan | PlanNotebook / InMemoryPlanStorage / Plan / SubTask / DefaultPlanToHint | 2/2/1/1/1 | **无 plan 包**。用 `agentscope.state.{Task,TaskContext}` + 工具 `TaskCreate/TaskGet/TaskList/TaskUpdate` 重做，或整体内迁我方 `plan_notebook.py`（已 900 行，倾向后者） |
| agentscope.memory | InMemoryMemory / LongTermMemoryBase / InMemoryLongTermMemory / MemorizedToolBlock / ReMeTaskMemory | 9/1/1/1/1 | 2.0.12 无 `agentscope.memory` 包；长期记忆改走 `middleware`（`AgenticMemoryMiddleware`/`Mem0Middleware`/`RAGMiddleware`/`WriteCommitPolicy`），短期历史改走 `agentscope.state` |
| agentscope.agent._react_agent | _MemoryMark | 4 | 私有符号，随 ReActAgent 一起消失；我方仅用它做标记，改为自有枚举 |
| agentscope.token | CharTokenCounter / TokenCounterBase | 2/1 | **无 token 包**，且 tiktoken 被移除。计量改走 `agentscope.model.ChatModelBase.count_tokens`（2.0.12 在 `model/_base.py` 提供）或我方 `evolution/token_count.py` 自研 |
| agentscope.session | SessionBase | 1 | 无 session 包；会话态并入 `agentscope.state` |
| agentscope.agent | _react_agent 模块本体 | 4 | 见上，ReActAgent 行 |

### 3.4 agentscope_runtime 侧 —— 37 对 / 6 模块，全部内迁

| runtime 模块 | 符号数 | 符号 |
|---|---|---|
| engine.schemas.agent_schemas | 17 | AgentContent/AgentMessage/AgentRequest/AgentResponse/AgentRole/Content/ContentType/Error/Event/FunctionCall/FunctionCallOutput/MCPStatusMessage/Message/MessageType/Request/Response/RunStatus |
| engine.schemas.exception | 13 | AppBaseException + AgentRuntimeErrorException/-InternalError/-Model* / -UnknownAgentException/-UnsupportedAgentTypeException/ModelExecutionException/ModelTimeoutException/SSEException/ServerDiscoveryException/ToolsExecutionException |
| engine | 3 | AgentApp、Runner、`engine.constant.SSE_RESP_FORMAT` |
| a2a.protocol/a2a.registry/a2a.request_kwargs/a2a.agent_card_builder/protocol/app_protocol | 4 | A2AFastAPIAdapter/Metadata/MIMEType/protocol adapter |

→ 这些是 pydantic v2 纯模型，与运行时无关，**内迁即可切断 runtime 依赖**（B3）。runtime 上游已停更且钉 mcp 1.25 线，内迁是唯一出路。

---

## 4. "功能不遗漏"的尺子（用户最关心的那一条）

v1 的失误是**只列模块、没列功能**。本版用三重尺子：

### 尺子 A：受影响文件 → 产品能力映射（100 文件 / 209 站点，已实测生成）

| 目录 | 文件 | 站点 | 产品能力 |
|---|---|---|---|
| agents/ | 43 | 69 | 主智能体运行时、场景智能体基类、MCP 客户端、计划本、沙箱、A2A |
| agentscope_runtime/ | 15 | 41 | 协议模型、A2A 适配、Runner（**B3 内迁后此目录归我方所有**） |
| app/ | 7 | 37 | 服务入口、路由、渠道适配、Studio |
| adapters/ | 4 | 14 | 企业 IM 渠道（钉钉/企微/飞书/Telegram 等） |
| hooks/ | 7 | 13 | 对话钩子（记忆注入、进化、审计） |
| observability/ | 5 | 8 | 埋点、tracing 包装 |
| evolution/ | 3 | 7 | 经验池、记忆检索、token 计量 |
| providers/ | 3 | 7 | 模型供应商（含无 Key 模式） |
| local_adapter/ | 3 | 6 | 本地适配层 |
| agents/builtin/ + tools | 其余 | 其余 | 内置工具（文件读写/浏览器/PPT/截图） |

（完整 100 行明细在 `/tmp/caps.txt`，B0 会把它固化成 `tech_docs/as2-affected-files.md` 并逐行标注"由谁承接"。）

### 尺子 B：符号覆盖表（76 对必须逐对销号）
§3 的每张表每行都有"处置"列。B5 完成判据 = 表内每行状态为 `已迁+测试绿` 或 `已删（确认无调用）`，**不允许空着**。

### 尺子 C：导入闸（防"升级后偷偷漏"）
在 `server/tests/test_as2_import_gate.py` 加 AST 规则扫描：**除 `coapis/compat/**`、`coapis/agentscope_runtime/**` 白名单外，任何 prod 文件禁止 `import agentscope_runtime`**（B3 后生效）；B5 结束后追加"禁止 import 已删模块（`agentscope.plan`/`agentscope.memory`/`agentscope.token`/`agentscope.session`）"。这条闸是"功能不遗漏"的机器保证，不靠人记忆。

### 尺子 D：黄金样本回放（真功能验收，不是单测）
B0 录制 4 类真实会话的 **SSE 事件序列 + 轨迹 JSON**：①纯问答 ②带工具（文件读写）③带 MCP ④带计划/多步。升级每批后用同一批样本回放，逐事件 diff（事件数、类型序列、工具入出参、最终文本非空）。**这是"功能没丢"的最终裁判**；v1 最大的问题就是没有这个尺子。

---

## 5. 批次（B0–B6，含文件级与判据）

> 每批一个 commit，`as2` 上走；前一批判据不齐不进下一批。工时为净工时。

| 批 | 内容 | 关键文件 | 判据 | 工时 |
|---|---|---|---|---|
| **B0** | 基线与尺子：钉依赖、录黄金样本、写导入闸（先只禁用 `agentscope_runtime`）、把 §4 尺子 A 落盘 | `server/requirements.txt`、`server/tests/test_as2_import_gate.py`(新)、`tests/golden/as2/*.json`(新) | 闸能红→绿；4 样本可重放并 diff 出报告；dev `curl :4308/api/version` 200 | 1.0d |
| **B1** | 适配层骨架 + 消息/类型面：`coapis/compat/`（异常双继承、Msg/Block/TextBlock/DataBlock、ToolResponse、TruncatedFormatterBase 兜底） | 新增 `coapis/compat/{messages,exceptions,formatters}.py`；改 `agents/worker.py`、`agents/context_manager.py` | 2522 全绿；`_as_msg_to_chatml`/`_coapis_to_blocks` 单测覆盖 DataBlock | 1.0d |
| **B2** | 模型/格式器/工具面：ChatUsage/FinishedReason/OpenAIResponseFormatter 改名、`FormatterBase` 边界包装、内置工具走 ToolBase | `providers/*`、`agents/builtin/{file_system,execute_python_code}.py`、`model_factory.py` | 模型调用活体 4 家供应商各 1 次成功；内置文件工具活体读写成功 | 1.0d |
| **B3** | runtime 内迁：37 符号 → `coapis/agentscope_runtime/`，并让 `app/runner.py` 的 `MethodCall` 兜底路径修正 | `agentscope_runtime/**`(15 文件搬入)、`app/runner.py:468` 附近 | 导入闸对 `import agentscope_runtime` 报 0 命中；A2A 端点活体通；A2A 测试全绿 | 1.5d |
| **B4** | 服务外壳：AgentApp/Runner/A2A adapter 换成我方 FastAPI 薄壳（D2 已定：原生 FastAPI 化） | `agentscope_runtime/engine/{app,runner}.py`、`app/_service_engine.py`、`adapters/*`、`app/runner/studio/*` | 4300 首页/登录/聊天/渠道 webhook 全通；渠道 4 个 IM 活体各 1 条消息 | 1.0d |
| **B5a** | **依赖同批升**：`mcp 1.29.0→2.3.0` + `agentscope 1.0.21→2.0.12`（含 Dockerfile 二次回锁改动、新增 tree-sitter/pypdf/json_repair/fastmcp-slim/httpx2/mcp-types 入清单、许可与安全扫描） | `server/pyproject.toml:9,53`、`server/requirements.txt:27,85`、`server/deploy/Dockerfile:136,164-165` | `pip check` 0 冲突；容器起得来、`/api/version` 200；此时**允许**功能测试红（下一步修） | 0.5d |
| **B5b** | 主智能体基类：`ReActAgent`→`Agent`+Config/middleware（4 文件继承链，D1 双继承）；`_MemoryMark` 自有化；`stream_printing_messages`→事件流 | `agents/react_agent.py`、`agents/worker.py`、`agents/_app.py`、`agents/a2a/*` | 黄金样本 4/4 事件序列 diff 通过；停止/中断（UserInterruptEvent）活体生效 | 1.5d |
| **B5c** | 被删三包处置：`plan`(5 符号) 内迁我方实现并接 `state.Task`；`memory`(5 符号) 改走 state+middleware；`token`(2 符号) 改 `count_tokens`；`session.SessionBase` 内迁 | `agents/plan_notebook.py`、`evolution/*`、`agents/memory_manager.py`、`app/runner/*` | 计划面板活体出计划且勾不跳变；经验注入日志仍出现；台账 token 非 0 | 1.5d |
| **B5d** | mcp 面：`StatefulClientBase`→`MCPClient`、`streamablehttp_client`→`create_mcp_http_client`、`McpError`/`mcp.server.fastmcp` 处置；DataBlock/ToolCallBlock 全量替换 | `agents/mcp_manager.py`、`agents/mcp_stateful_client.py`、`agents/tools/skill_*` | MCP 活体：mcp-server-oa 工具列表可见且调用成功；图片消息渲染正常 | 1.0d |
| **B6** | 收口：导入闸全开（禁 `agentscope_runtime` + 禁已删模块）、全量回归、文档、tag | `server/tests/*` | 全量测试绿；4 类黄金样本 0 diff；dev 真流量 3 场景（问答/工具/MCP）通过 | 0.5d |

合计 **≈11.0 人日**（v1 估 6.5，因 ReActAgent 消失 + plan/memory/token/session 四包整删 + mcp 拆包，上调）。

**升完 B6 后 `agentscope-runtime` 彻底移出依赖**（D4 已定：不再作为 extra，直接摘掉，因为上游停更且钉 mcp 1.25 线）。

---

## 6. 拍板落地（D1–D5 按推荐）

| 号 | 决议 | 落地位置 |
|---|---|---|
| D1 | 异常**双继承**（我方 `AppBaseException` 同时继承 runtime 版与 stdlib 版），调用方 except 零改动 | B1 |
| D2 | 服务外壳走**原生 FastAPI 化**，不自研第二套 SSE 壳 | B4 |
| D3 | **不暂停渠道功能开发**（单人开发，暂停不现实）。风险缓解：B4 单独 commit + 4 个 IM 活体回归清单 | B4 |
| D4 | runtime 最终**彻底移除**（比 v1 的"降为 extra"更硬，理由：上游停更 + mcp 版本线冲突） | B6 |
| D5 | as2 已推 **gitee(origin) + github**，三方 hash 一致 `381c4e3` | 已完成 |

---

## 7. 风险与未决

1. **高：ReActAgent 无等价物** —— 4 个继承文件 + 6 个钩子语义（pre_reasoning/post_reasoning/pre_acting/post_acting/pre_observe/post_observe）要重铺。B5b 是唯一可能推翻工时的批。
2. **高：plan/memory/token/session 四包整体消失** —— 我方计划面板、经验注入、token 计量、会话态四条链都要改道，且 2.0.12 的对应能力（middleware/state）语义不同，需 B5c 实测才知差多少。
3. **中：mcp 拆包（mcp-types）+ httpx2 与 httpx 并存** —— 两套 http 客户端库并存的传递依赖漂移风险。
4. **中：dev 环境已有 23 个包缺 METADATA**（`pip check` 报 not installed）——B5a 前最好做一次干净的 venv 重建，否则"能不能装"的判断会被环境污染。**建议 B0 顺手做**。
5. **未决：B5 之后 agentscope 版本怎么钉？** 建议 `>=2.0.12,<2.1`，并把 `mcp`/`mcp-types` 一起钉死。
6. **未决：agentscope 1.x 侧的 CVE** —— `aiohttp<3.13.4`、`pydantic<2.14.4` 这类约束在 2.0.12 里是否仍成立，B5a 前查一次 2.x 的 METADATA 上界（已在 §1.2 列出核心依赖，需逐条比对 CVE 清单）。

---

## 附：本文件所有数字的取证方式

- 触点面/符号面：AST 扫描 `server/`（排除 `.trash`、`tests`），脚本 `/tmp/probe_freeze.py`、`/tmp/probe_same.py`
- 1.0.21 vs 2.0.12 符号存在性：两棵 wheel 解包树 `/tmp/as20/x_agentscope-{1.0.21,2.0.12}-py3-none-any/agentscope`
- mcp 2.3 兼容性：**真装 mcp 2.3.0 到 `/tmp/mt23` 做 import 实测**（`/tmp/probe_mcp23imp.py`），不是 AST 猜
- 依赖声明：两版 wheel 的 `*.dist-info/METADATA`
- 实装版本：`docker exec coapis-server-dev python -c "importlib.metadata..."`
- 钉位行号：`grep -n` on `server/pyproject.toml`、`server/requirements.txt`、`server/deploy/Dockerfile`
