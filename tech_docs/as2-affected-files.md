# as2 受影响文件全清单（AST 实测，逐文件可销号）

生成方式：AST 扫描 `server/`（排除 `.trash`、`tests`），凡 `import agentscope*` 即入表。
本表是升级期间「功能不遗漏」的销号尺子：每行必须填「承接方式」，不允许空白。

受影响 prod 文件 = 100 ，import 站点 = 209

| # | 文件 | 站点 | 首行 docstring / 主要类 | 涉及模块 | 承接方式(待填) |
|---|---|---|---|---|---|
| 1 | `coapis/agents/react_agent.py` | 26 | CoApis Agent - Main agent implementation. ⟨CoApisAgent⟩ | AS:agentscope.agent; AS:agentscope.agent._react_agent; AS:agentscope.memory; AS:agentscope.message; AS:agentscope.model; AS:agentscope.plan; AS:agents …(共8种) | |
| 2 | `coapis/agents/tool_guard_mixin.py` | 9 | Tool-guard mixin for CoApisAgent. ⟨_GuardAction,ToolGuardMixin⟩ | AS:agentscope.message; AS:agentscope.tool | |
| 3 | `coapis/app/runner/runner.py` | 8 | (无docstring) ⟨AgentRunner⟩ | AS:agentscope.memory; AS:agentscope.message; AS:agentscope.plan; RT:agentscope_runtime.engine.runner; RT:agentscope_runtime.engine.schemas.agent_schem …(共6种) | |
| 4 | `coapis/agents/model_factory.py` | 6 | Factory for creating chat models and formatters. | AS:agentscope.formatter; AS:agentscope.model | |
| 5 | `coapis/agents/context/light_context_manager.py` | 4 | Context manager for agents with compaction support. ⟨LightContextManager⟩ | AS:agentscope.agent; AS:agentscope.agent._react_agent; AS:agentscope.message; AS:agentscope.token | |
| 6 | `coapis/app/channels/xiaoyi/channel.py` | 4 | XiaoYi Channel implementation. ⟨XiaoYiChannel⟩ | RT:agentscope_runtime.engine.schemas.agent_schemas | |
| 7 | `coapis/agents/context/agent_context.py` | 3 | Custom memory implementation with bugfixes and extensions. ⟨AgentContext⟩ | AS:agentscope.agent._react_agent; AS:agentscope.memory; AS:agentscope.message | |
| 8 | `coapis/agents/core.py` | 3 | AgentCore - The brain of each agent. ⟨ResponseBlock,AgentCore⟩ | AS:agentscope.tool | |
| 9 | `coapis/agents/memory/proactive/proactive_responder.py` | 3 | Responder logic for proactive conversation feature. | AS:agentscope.agent; AS:agentscope.message; AS:agentscope.tool | |
| 10 | `coapis/agents/memory/proactive/proactive_utils.py` | 3 | Utility functions for proactive messaging features. | AS:agentscope.agent; AS:agentscope.memory; AS:agentscope.message | |
| 11 | `coapis/agents/routing_chat_model.py` | 3 | ChatModel router for local/cloud model selection. ⟨RoutingDecision,RoutingPolicy,RoutingEndpoint⟩ | AS:agentscope.formatter; AS:agentscope.model; AS:agentscope.model._model_response | |
| 12 | `coapis/app/_app.py` | 3 | (无docstring) ⟨DynamicMultiAgentRunner⟩ | RT:agentscope_runtime.engine.app; RT:agentscope_runtime.engine.deployers.adapter.a2a.a2a_protocol_adapter; RT:agentscope_runtime.engine.schemas.except …(共3种) | |
| 13 | `coapis/app/channels/base.py` | 3 | Base Channel: bound to AgentRequest/AgentResponse, unified by pr ⟨BaseChannel⟩ | RT:agentscope_runtime.engine.schemas.agent_schemas | |
| 14 | `coapis/app/channels/feishu/channel.py` | 3 | Feishu (Lark) Channel. ⟨_EventLoopProxy,FeishuChannel⟩ | RT:agentscope_runtime.engine.schemas.agent_schemas | |
| 15 | `coapis/app/runner/command_dispatch.py` | 3 | Command dispatch: run command path without creating CoApisAgent. | AS:agentscope.message; AS:agentscope.plan; RT:agentscope_runtime.engine.schemas.exception | |
| 16 | `coapis/app/runner/utils.py` | 3 | (无docstring) | AS:agentscope.message; RT:agentscope_runtime.engine.schemas.agent_schemas; RT:agentscope_runtime.engine.schemas.exception | |
| 17 | `coapis/providers/retry_chat_model.py` | 3 | Retry wrapper for ChatModelBase instances. ⟨RetryConfig,RateLimitConfig,RetryChatModel⟩ | AS:agentscope.model; AS:agentscope.model._model_response; RT:agentscope_runtime.engine.schemas.exception | |
| 18 | `coapis/token_usage/model_wrapper.py` | 3 | Model wrapper that records token usage from LLM responses. ⟨TokenRecordingModelWrapper⟩ | AS:agentscope.model; AS:agentscope.model._model_response; AS:agentscope.model._model_usage | |
| 19 | `coapis/agents/acp/server.py` | 2 | CoApis ACP Agent server. ⟨_StreamTracker,CoApisACPAgent⟩ | AS:agentscope.message; RT:agentscope_runtime.engine.schemas.agent_schemas | |
| 20 | `coapis/agents/acp/tool_adapter.py` | 2 | ACP to ToolResponse adapter helpers for external agent delegatio | AS:agentscope.message; AS:agentscope.tool | |
| 21 | `coapis/agents/memory/base_memory_manager.py` | 2 | Abstract base class for memory managers. ⟨BaseMemoryManager⟩ | AS:agentscope.message; AS:agentscope.tool | |
| 22 | `coapis/agents/memory/reme_light_memory_manager.py` | 2 | File-based memory manager with LLM-enhanced search. ⟨ReMeLightMemoryManager⟩ | AS:agentscope.message; AS:agentscope.tool | |
| 23 | `coapis/agents/mission/mission_runner.py` | 2 | Mission Mode execution engine. ⟨PrdValidationError⟩ | AS:agentscope.message; AS:agentscope.pipeline | |
| 24 | `coapis/agents/tools/agent_management.py` | 2 | Tools and shared helpers for agent discovery and inter-agent cha | AS:agentscope.message; AS:agentscope.tool | |
| 25 | `coapis/agents/tools/browser_control.py` | 2 | Browser automation tool using Playwright. ⟨DirectUrlDownloadRejectedError⟩ | AS:agentscope.message; AS:agentscope.tool | |
| 26 | `coapis/agents/tools/daily_memory.py` | 2 | Tool for recording events to daily memory notes. | AS:agentscope.message; AS:agentscope.tool | |
| 27 | `coapis/agents/tools/desktop_screenshot.py` | 2 | Desktop/screen screenshot tool. | AS:agentscope.message; AS:agentscope.tool | |
| 28 | `coapis/agents/tools/file_convert.py` | 2 | ``convert_file`` — one-shot format conversion at delivery. | AS:agentscope.message; AS:agentscope.tool | |
| 29 | `coapis/agents/tools/file_io.py` | 2 | (无docstring) | AS:agentscope.message; AS:agentscope.tool | |
| 30 | `coapis/agents/tools/file_search.py` | 2 | File search tools: grep (content search) and glob (file discover | AS:agentscope.message; AS:agentscope.tool | |
| 31 | `coapis/agents/tools/get_current_time.py` | 2 | Tools for getting and setting the user timezone. | AS:agentscope.message; AS:agentscope.tool | |
| 32 | `coapis/agents/tools/get_token_usage.py` | 2 | Tool to query token usage statistics. | AS:agentscope.message; AS:agentscope.tool | |
| 33 | `coapis/agents/tools/install_dependency.py` | 2 | Install runtime dependencies into the shared runtime pool. | AS:agentscope.message; AS:agentscope.tool | |
| 34 | `coapis/agents/tools/send_file.py` | 2 | (无docstring) | AS:agentscope.message; AS:agentscope.tool | |
| 35 | `coapis/agents/tools/shell.py` | 2 | The shell command tool. | AS:agentscope.message; AS:agentscope.tool | |
| 36 | `coapis/agents/tools/view_media.py` | 2 | Load image or video files into the LLM context for analysis. | AS:agentscope.message; AS:agentscope.tool | |
| 37 | `coapis/agents/workspace.py` | 2 | Agent workspace - isolated environment for each agent. ⟨ChatContext,Workspace⟩ | AS:agentscope.message; RT:agentscope_runtime.engine.schemas.agent_schemas | |
| 38 | `coapis/app/channels/dingtalk/channel.py` | 2 | DingTalk Channel. ⟨DingTalkChannel⟩ | RT:agentscope_runtime.engine.schemas.agent_schemas | |
| 39 | `coapis/app/channels/renderer.py` | 2 | Message Renderer — channel-aware display configuration. ⟨BlockRenderAction,RenderStyle,MessageRenderer⟩ | RT:agentscope_runtime.engine.schemas.agent_schemas | |
| 40 | `coapis/app/channels/sip/__init__.py` | 2 | SIP voice channel -- dual-track architecture. ⟨SIPChannel⟩ | RT:agentscope_runtime.engine.schemas; RT:agentscope_runtime.engine.schemas.agent_schemas | |
| 41 | `coapis/app/channels/voice/conversation_relay.py` | 2 | ConversationRelay WebSocket handler for a single call. ⟨ConversationRelayHandler⟩ | RT:agentscope_runtime.engine.schemas.agent_schemas | |
| 42 | `coapis/app/crons/executor.py` | 2 | (无docstring) ⟨CronExecutor⟩ | AS:agentscope.memory; AS:agentscope.message | |
| 43 | `coapis/app/routers/chats.py` | 2 | Chats router - Chat session management with strict user isolatio ⟨ChatSpec,Message,ChatHistory⟩ | AS:agentscope.memory; AS:agentscope.message | |
| 44 | `coapis/app/routers/console.py` | 2 | Console router - Console endpoints (CoApis console compatible). | AS:agentscope.memory; AS:agentscope.message | |
| 45 | `coapis/app/runner/daemon_commands.py` | 2 | Daemon command execution layer and DaemonCommandHandlerMixin. ⟨RestartInProgressError,DaemonContext,DaemonCommandHandlerMixin⟩ | AS:agentscope.message | |
| 46 | `coapis/app/runner/session.py` | 2 | Safe JSON session with filename sanitization for cross-platform ⟨SafeJSONSession⟩ | AS:agentscope.session; RT:agentscope_runtime.engine.schemas.exception | |
| 47 | `coapis/plan/hints.py` | 2 | Custom plan-to-hint generator for CoApis. | AS:agentscope.plan; AS:agentscope.plan._plan_notebook | |
| 48 | `coapis/providers/anthropic_provider.py` | 2 | An Anthropic provider implementation. ⟨AnthropicProvider⟩ | AS:agentscope.model | |
| 49 | `coapis/providers/gemini_provider.py` | 2 | A Google Gemini provider implementation using AgentScope's nativ ⟨GeminiProvider⟩ | AS:agentscope.model | |
| 50 | `coapis/providers/openai_chat_model_compat.py` | 2 | OpenAI chat model compatibility wrappers. ⟨_SanitizedStream,OpenAIChatModelCompat⟩ | AS:agentscope.model; AS:agentscope.model._model_response | |
| 51 | `coapis/providers/provider.py` | 2 | Definition of Provider. ⟨ModelInfo,ExtendedModelInfo,ProviderInfo⟩ | AS:agentscope.model | |
| 52 | `coapis/providers/provider_manager.py` | 2 | A Manager class to handle all providers, including built-in and  ⟨ProviderManager⟩ | AS:agentscope.model; RT:agentscope_runtime.engine.schemas.exception | |
| 53 | `coapis/agents/command_handler.py` | 1 | Agent command handler for system commands. ⟨ConversationCommandHandlerMixin,CommandHandler⟩ | AS:agentscope.message | |
| 54 | `coapis/agents/context/as_msg_handler.py` | 1 | Handler for AgentScope message, token counting, and context. ⟨AsMsgHandler⟩ | AS:agentscope.message | |
| 55 | `coapis/agents/context/base_context_manager.py` | 1 | Abstract base class for context managers. ⟨BaseContextManager⟩ | AS:agentscope.message | |
| 56 | `coapis/agents/context/context_budget.py` | 1 | The gate in front of the model: fixed overhead counts against th ⟨CompactionTimeoutError,ContextOverflowError,BudgetSnapshot⟩ | AS:agentscope.agent._react_agent | |
| 57 | `coapis/agents/memory/proactive/proactive_trigger.py` | 1 | Trigger logic for proactive conversation feature. | AS:agentscope.memory | |
| 58 | `coapis/agents/prompt.py` | 1 | System prompt building utilities. ⟨PromptConfig,PromptBuilder,SectionMerger⟩ | RT:agentscope_runtime.engine.schemas.exception | |
| 59 | `coapis/agents/schema.py` | 1 | Agent tools schema: type definitions for agent tool responses. ⟨FileBlock⟩ | AS:agentscope.message | |
| 60 | `coapis/agents/skills_hub.py` | 1 | Skills hub client and install helpers. ⟨HubSkillResult,HubInstallResult,SkillImportCancelled⟩ | RT:agentscope_runtime.engine.schemas.exception | |
| 61 | `coapis/agents/stream_utils.py` | 1 | Shared streaming utilities for CoApis agent message queues. ⟨ResponseBlock⟩ | AS:agentscope.message | |
| 62 | `coapis/agents/tools/__init__.py` | 1 | (无docstring) | AS:agentscope.tool | |
| 63 | `coapis/agents/tools/doc_digest.py` | 1 | B4: the digest layer — read a document *for a goal*, not in full | AS:agentscope.message | |
| 64 | `coapis/agents/utils/estimate_token_counter.py` | 1 | Estimated token counter implementation. ⟨EstimatedTokenCounter,TokenCounterAdapter⟩ | AS:agentscope.token | |
| 65 | `coapis/agents/utils/file_handling.py` | 1 | File handling utilities for downloading and managing files. | RT:agentscope_runtime.engine.schemas.exception | |
| 66 | `coapis/agents/utils/message_processing.py` | 1 | Message processing utilities for agent communication. | AS:agentscope.message | |
| 67 | `coapis/agents/utils/message_request_normalizer.py` | 1 | Normalization helpers for provider chat payloads. | AS:agentscope.message | |
| 68 | `coapis/agents/utils/tool_message_utils.py` | 1 | Tool message validation and sanitization utilities. | AS:agentscope.message | |
| 69 | `coapis/app/channels/console/channel.py` | 1 | Console Channel for CoApis. ⟨ConsoleChannel⟩ | RT:agentscope_runtime.engine.schemas.agent_schemas | |
| 70 | `coapis/app/channels/dingtalk/content_utils.py` | 1 | DingTalk content parsing and session helpers. | RT:agentscope_runtime.engine.schemas.agent_schemas | |
| 71 | `coapis/app/channels/dingtalk/handler.py` | 1 | DingTalk Stream callback handler: message -> native dict -> repl ⟨DingTalkChannelHandler⟩ | RT:agentscope_runtime.engine.schemas.agent_schemas | |
| 72 | `coapis/app/channels/discord_/channel.py` | 1 | (无docstring) ⟨DiscordChannel⟩ | RT:agentscope_runtime.engine.schemas.agent_schemas | |
| 73 | `coapis/app/channels/imessage/channel.py` | 1 | (无docstring) ⟨IMessageChannel⟩ | RT:agentscope_runtime.engine.schemas.agent_schemas | |
| 74 | `coapis/app/channels/matrix/channel.py` | 1 | MatrixChannel: CoApis BaseChannel implementation for Matrix (via ⟨HistoryEntry,MatrixChannelConfig,MatrixChannel⟩ | RT:agentscope_runtime.engine.schemas.agent_schemas | |
| 75 | `coapis/app/channels/mattermost/channel.py` | 1 | Mattermost channel: WebSocket event listener + REST API replies. ⟨MattermostChannel⟩ | RT:agentscope_runtime.engine.schemas.agent_schemas | |
| 76 | `coapis/app/channels/mqtt/channel.py` | 1 | MQTT Channel for IoT devices and robots ⟨MQTTChannel⟩ | RT:agentscope_runtime.engine.schemas.agent_schemas | |
| 77 | `coapis/app/channels/onebot/channel.py` | 1 | OneBot v11 Channel. ⟨OneBotChannel⟩ | RT:agentscope_runtime.engine.schemas.agent_schemas | |
| 78 | `coapis/app/channels/qq/channel.py` | 1 | QQ Channel. ⟨_MessageEventSpec,_WSState,_HeartbeatController⟩ | RT:agentscope_runtime.engine.schemas.agent_schemas | |
| 79 | `coapis/app/channels/telegram/channel.py` | 1 | Telegram channel: Bot API with polling; receive/send via chat_id ⟨_FileTooLargeError,_MediaFileUnavailableError,TelegramChannel⟩ | RT:agentscope_runtime.engine.schemas.agent_schemas | |
| 80 | `coapis/app/channels/voice/channel.py` | 1 | Voice Channel: Twilio ConversationRelay + Cloudflare Tunnel. ⟨VoiceChannel⟩ | RT:agentscope_runtime.engine.schemas.agent_schemas | |
| 81 | `coapis/app/channels/wecom/channel.py` | 1 | WeCom (Enterprise WeChat) Channel. ⟨WecomChannel⟩ | RT:agentscope_runtime.engine.schemas.agent_schemas | |
| 82 | `coapis/app/channels/weixin/channel.py` | 1 | WeChat (iLink Bot) Channel. ⟨WeixinChannel⟩ | RT:agentscope_runtime.engine.schemas.agent_schemas | |
| 83 | `coapis/app/crons/manager.py` | 1 | (无docstring) ⟨_Runtime,CronManager⟩ | RT:agentscope_runtime.engine.schemas.exception | |
| 84 | `coapis/app/crons/models.py` | 1 | (无docstring) ⟨ScheduleSpec,DispatchTarget,DispatchSpec⟩ | RT:agentscope_runtime.engine.schemas.exception | |
| 85 | `coapis/app/mcp/stateful_client.py` | 1 | MCP stateful clients with proper cross-task lifecycle management ⟨_IdentityTaggingWriteStream,StdIOStatefulClient,HttpStatefulClient⟩ | AS:agentscope.mcp | |
| 86 | `coapis/app/multi_agent_manager.py` | 1 | MultiAgentManager - Manages multiple agent workspaces with user  ⟨MultiAgentManager⟩ | RT:agentscope_runtime.engine.schemas.exception | |
| 87 | `coapis/app/routers/messages.py` | 1 | API router for sending messages to channels. ⟨SendMessageRequest,SendMessageResponse⟩ | RT:agentscope_runtime.engine.schemas.exception | |
| 88 | `coapis/app/routers/providers.py` | 1 | API routes for LLM providers and models. ⟨ProviderConfigRequest,ModelSlotRequest,SetDefaultModelRequest⟩ | RT:agentscope_runtime.engine.schemas.exception | |
| 89 | `coapis/app/routers/skills.py` | 1 | Workspace and skill-pool APIs. ⟨SkillSpec,PoolSkillSpec,WorkspaceSkillSummary⟩ | RT:agentscope_runtime.engine.schemas.exception | |
| 90 | `coapis/app/routers/skills_stream.py` | 1 | Streaming AI skill optimization API ⟨AIOptimizeSkillRequest⟩ | RT:agentscope_runtime.engine.schemas.exception | |
| 91 | `coapis/app/runner/api.py` | 1 | Chat management API. | AS:agentscope.memory | |
| 92 | `coapis/app/runner/mission_dispatch.py` | 1 | Mission Mode dispatch for the runner. | AS:agentscope.message | |
| 93 | `coapis/cli/channels_cmd.py` | 1 | CLI channel: list and interactively configure channels in config | RT:agentscope_runtime.engine.schemas.exception | |
| 94 | `coapis/cli/providers_cmd.py` | 1 | CLI commands for managing LLM providers. | RT:agentscope_runtime.engine.schemas.exception | |
| 95 | `coapis/cli/task_cmd.py` | 1 | (无docstring) | AS:agentscope.message | |
| 96 | `coapis/config/config.py` | 1 | (无docstring) ⟨ModelSlotConfig,ActiveModelsInfo,ACPAgentConfig⟩ | RT:agentscope_runtime.engine.schemas.exception | |
| 97 | `coapis/exceptions.py` | 1 | CoApis exception definitions and converters. ⟨ProviderError,ModelFormatterError,SystemCommandException⟩ | RT:agentscope_runtime.engine.schemas.exception | |
| 98 | `coapis/providers/ollama_provider.py` | 1 | An Ollama provider implementation. ⟨OllamaProvider⟩ | AS:agentscope.model | |
| 99 | `coapis/providers/openai_provider.py` | 1 | An OpenAI provider implementation. ⟨OpenAIProvider⟩ | AS:agentscope.model | |
| 100 | `coapis/providers/openrouter_provider.py` | 1 | An OpenRouter provider implementation. ⟨OpenRouterProvider⟩ | AS:agentscope.model | |
