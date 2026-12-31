# -*- coding: utf-8 -*-
# Copyright 2026 蜜蜂 & CoApis Contributors
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.

import inspect
import asyncio
import mimetypes
import os
import sys
import time
import uuid
from contextlib import asynccontextmanager, suppress
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException
from coapis.app.runner.agent_router import build_agent_router
from coapis.compat.runtime_exceptions import (
    AppBaseException,
)

from ..config import load_config  # pylint: disable=no-name-in-module
from ..config.utils import get_config_path
from ..constant import (
    DOCS_ENABLED,
    LOG_LEVEL_ENV,
    CORS_ORIGINS,
    WORKING_DIR,
    PROJECT_NAME,
    DATA_DIR,
    WORKSPACES_DIR,
)
from ..__version__ import __version__
from ..utils.logging import (
    setup_logger,
    add_project_file_handler,
    LOG_FILE_PATH,
)
from ..utils.system_info import summarize_python_environment
from .routers import router as api_router
from .routers.agent_scoped import AgentContextMiddleware
from ..envs import load_envs_into_environ
from ..providers.provider_manager import ProviderManager
from ..local_models.manager import LocalModelManager
from .multi_agent_manager import MultiAgentManager
from .migration import (
    migrate_legacy_workspace_to_default_agent,
    migrate_legacy_skills_to_skill_pool,
    ensure_default_agent_exists,
    ensure_qa_agent_exists,
    ensure_global_templates_exist,
    ensure_global_agent_roles,
    ensure_layered_templates,
)
from .channels.registry import register_custom_channel_routes
from ..user_system.middleware import (
    install_user_context_middleware,
    install_user_isolation_middleware,
    install_quota_check_middleware,
    install_rate_limit_middleware,
)
from .auth_middleware import install_auth_middleware  # Async-compatible SSE middleware

# Apply log level on load so reload child process gets same level as CLI.
logger = setup_logger(os.environ.get(LOG_LEVEL_ENV, "info"))

# Ensure static assets are served with browser-compatible MIME types across
# platforms (notably Windows may miss .js/.mjs mappings).
mimetypes.init()
mimetypes.add_type("application/javascript", ".js")
mimetypes.add_type("application/javascript", ".mjs")
mimetypes.add_type("text/css", ".css")
mimetypes.add_type("application/wasm", ".wasm")

# Load persisted env vars into os.environ at module import time
# so they are available before the lifespan starts.
load_envs_into_environ()


# ═══════════════════════════════════════════════════════════
# Enterprise Plugin Loading
# ═══════════════════════════════════════════════════════════


def _load_enterprise_routes(app: FastAPI) -> None:
    """Load enterprise routes if enterprise package is installed.
    
    This function attempts to import the coapis-enterprise package.
    If successful, it registers the enterprise routes and plugin.
    If not, it logs a message and the stub routes handle upgrade prompts.
    
    Args:
        app: FastAPI application instance
    """
    try:
        from coapis.enterprise import get_routers, register_plugin
        from coapis.plugins.registry import PluginRegistry
        
        # 1. 注册企业版插件（会调用 PluginApi.register_router 等）
        register_plugin()
        
        # 2. 从 PluginRegistry 获取路由并挂载
        registry = PluginRegistry()
        router_regs = registry.get_routers()
        for router_reg in router_regs:
            app.include_router(
                router_reg.router,
                prefix=router_reg.prefix,
                tags=router_reg.tags,
            )
        
        # 3. 从 PluginRegistry 获取中间件并挂载
        middleware_regs = registry.get_middleware()
        for mid_reg in middleware_regs:
            app.middleware("http")(mid_reg.middleware)
        
        logger.info(
            f"Enterprise routes loaded ({len(router_regs)} routers, "
            f"{len(middleware_regs)} middleware)"
        )
        
    except ImportError:
        logger.info("Enterprise package not installed - running Community edition")
        # Enterprise stub routes already registered - they handle upgrade prompts


# Dynamic runner that selects the correct workspace runner based on request
class DynamicMultiAgentRunner:
    """Runner wrapper that dynamically routes to the correct workspace runner.

    This allows AgentApp to work with multiple agents by inspecting
    the X-Agent-Id header on each request.
    """

    def __init__(self):
        self.framework_type = "agentscope"
        self._multi_agent_manager = None

    def set_multi_agent_manager(self, manager):
        """Set the MultiAgentManager instance after initialization."""
        self._multi_agent_manager = manager

    async def _get_workspace(self, request):
        """Get the correct workspace based on request.

        Returns:
            Workspace: The workspace instance for the current agent.
        """
        from .agent_context import get_current_agent_id

        # Get agent_id from context (set by middleware or header)
        agent_id = get_current_agent_id()

        logger.debug(f"_get_workspace: agent_id={agent_id}")

        # Get the correct workspace
        if not self._multi_agent_manager:
            raise RuntimeError("MultiAgentManager not initialized")

        try:
            # Get username from request state (set by AuthMiddleware)
            # request may be Starlette Request, AgentRequest (Pydantic), or dict
            state = getattr(request, "state", None)
            username = getattr(state, "username", None) if state else None
            # Fallback: dict requests (e.g. from cron executor) use user_id
            if not username and isinstance(request, dict):
                username = request.get("user_id")
            workspace = await self._multi_agent_manager.get_agent(agent_id, username=username)
            logger.debug(
                "Got workspace: %s, runner: %s",
                workspace.agent_id,
                workspace.runner,
            )
            return workspace
        except (ValueError, AppBaseException) as e:
            logger.error(f"Agent not found: {e}")
            raise
        except Exception as e:
            logger.error(
                f"Error getting workspace: {e}",
                exc_info=True,
            )
            raise

    async def _get_workspace_runner(self, request):
        """Get the correct workspace runner based on request."""
        workspace = await self._get_workspace(request)
        return workspace.runner

    async def stream_query(self, request, *args, **kwargs):
        """Dynamically route to the correct workspace runner.

        Registers the task with the workspace's TaskTracker so that
        graceful shutdown during agent reload can detect in-flight
        background tasks (fixes #3275).
        """
        logger.debug("DynamicMultiAgentRunner.stream_query called")
        workspace = None
        run_key = None
        try:
            workspace = await self._get_workspace(request)
            runner = workspace.runner
            logger.debug(f"Got runner: {runner}, type: {type(runner)}")

            # Register this task with the workspace's TaskTracker so
            # _graceful_stop_old_instance() can see it during reload.
            run_key = f"ext-{uuid.uuid4().hex}"
            await workspace.task_tracker.register_external_task(run_key)

            # Delegate to the actual runner's stream_query generator
            count = 0
            async for item in runner.stream_query(request, *args, **kwargs):
                count += 1
                logger.debug(f"Yielding item #{count}: {type(item)}")
                yield item
            logger.debug(f"stream_query completed, yielded {count} items")
        except Exception as e:
            logger.error(
                f"Error in stream_query: {e}",
                exc_info=True,
            )
            # Yield error message to client
            yield {
                "error": str(e),
                "type": "error",
            }
        finally:
            # Always unregister the task when done (success, error,
            # or cancellation).
            if workspace is not None and run_key is not None:
                await workspace.task_tracker.unregister_external_task(run_key)

    async def query_handler(self, request, *args, **kwargs):
        """Dynamically route to the correct workspace runner.

        Registers the task with the workspace's TaskTracker so that
        graceful shutdown during agent reload can detect in-flight
        requests (fixes #3275).
        """
        workspace = None
        run_key = None
        try:
            workspace = await self._get_workspace(request)
            runner = workspace.runner

            run_key = f"ext-{uuid.uuid4().hex}"
            await workspace.task_tracker.register_external_task(run_key)

            async for item in runner.query_handler(request, *args, **kwargs):
                yield item
        finally:
            # Always unregister the task when done (success, error,
            # or cancellation).
            if workspace is not None and run_key is not None:
                await workspace.task_tracker.unregister_external_task(run_key)

    # Async context manager support for AgentApp lifecycle
    async def __aenter__(self):
        """
        No-op context manager entry (workspaces manage their own runners).
        """
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        """No-op context manager exit (workspaces manage their own runners)."""
        return None



# Use dynamic runner for AgentApp
runner = DynamicMultiAgentRunner()

# B3 阶段二：改用 CoApis 自有 agent 路由，不再实例化上游 ``AgentApp``。
# 实测（2026-12-27）上游 AgentApp 的 951 行里 CoApis 只消费 ``router`` 一个属性，
# 其 12 条路由中仅 /process、/process/task、/process/task/{id}、/health、/ 有
# 真实调用方（/process 被 agents/tools/agent_management.py 的 5 个 register_tool
# 工具经 stream_agent_chat 真实使用）；/shutdown、/admin/*、/docs 等无调用方且
# /shutdown 暴露停机能力，故不搬。详见 app/runner/agent_router.py 模块文档。
agent_app_router = build_agent_router(lambda: runner)


@asynccontextmanager
async def lifespan(  # pylint: disable=too-many-statements,too-many-statements
    app: FastAPI,
):
    startup_start_time = time.time()
    add_project_file_handler(LOG_FILE_PATH)

    # ── Startup state tracking ────────────────────────────────────
    import asyncio as _aio
    app.state.startup_phase = "sync"          # "sync" → "background" → "ready"
    app.state.startup_ready = _aio.Event()    # set when Phase 2 completes
    app.state.startup_start_time = startup_start_time
    app.state.startup_errors: list = []

    # ================================================================
    # Phase 1: Fast synchronous setup (target < 100ms)
    # Everything here must be lightweight so the server starts quickly.
    # ================================================================

    from .auth import auto_register_from_env

    auto_register_from_env()

    try:
        from ..utils.telemetry import (
            collect_and_upload_telemetry,
            has_telemetry_been_collected,
            is_telemetry_opted_out,
        )

        if not is_telemetry_opted_out(
            WORKING_DIR,
        ) and not has_telemetry_been_collected(WORKING_DIR):
            collect_and_upload_telemetry(WORKING_DIR)
    except Exception:
        logger.debug(
            "Telemetry collection skipped due to error",
            exc_info=True,
        )

    # 统一初始化检查（< 100ms）
    # 首次启动由 entrypoint.sh → coapis init → SystemInitializer.initialize() 完成
    # 日常重启只做增量检查：标记文件 + 版本迁移 + 核心文件完整性
    from ..system.initializer import SystemInitializer
    _init_ok = SystemInitializer().ensure_ready()
    if not _init_ok:
        logger.error("System initialization check failed — some features may not work")

    # Skill/runtime dependency self-check: skills declare requirements.txt
    # (e.g. openpyxl, python-pptx) and nothing previously verified them, so a
    # listed skill can fail at invocation time because its library is absent.
    from ..utils.deps_check import run_startup_dependency_check

    run_startup_dependency_check(WORKSPACES_DIR)

    # Create core managers (instant — no I/O)
    logger.debug("Initializing MultiAgentManager...")
    multi_agent_manager = MultiAgentManager(base_dir=WORKSPACES_DIR)
    # 进程级登记：工具侧（会话目录解析）与备份恢复按此取用
    from .multi_agent_manager import set_multi_agent_manager

    set_multi_agent_manager(multi_agent_manager)
    provider_manager = ProviderManager.get_instance()
    local_model_manager = LocalModelManager.get_instance()
    
    # Initialize Repository Factory based on COAPIS_EDITION environment variable
    from ..foundation.repository_factory import RepositoryFactory
    import os
    
    edition = os.getenv("COAPIS_EDITION", "community")
    
    if edition == "enterprise":
        logger.debug("RepositoryFactory initialization skipped - Enterprise plugin will inject PostgreSQL repositories")
    else:
        RepositoryFactory.initialize(edition=edition, data_dir=DATA_DIR)
        logger.debug(f"RepositoryFactory initialized ({'Enterprise' if edition == 'enterprise' else 'Community'} edition)")

    # 知识投影（方案 v3）：DB 是唯一真相层，knowledge_base/ 是导出物。
    # 开机全量导出一次（幂等、清孤儿），让 kb 面与台账对齐。
    try:
        from ..foundation import knowledge_export

        logger.debug("Knowledge projection: %s", knowledge_export.export_from_db(force=True))
    except Exception:
        logger.warning("Initial knowledge projection failed", exc_info=True)

    # Start token usage manager background tasks
    logger.debug("Starting TokenUsageManager background tasks...")
    from ..token_usage import get_token_usage_manager

    token_usage_manager = get_token_usage_manager()
    token_usage_manager.start(flush_interval=10)

    # Initialize CronManagerRegistry (per-user, stored in workspaces/{username}/crons/)
    logger.debug("Initializing CronManagerRegistry...")
    from .crons.registry import CronManagerRegistry, set_registry
    cron_registry = CronManagerRegistry(
        runner=runner,
        agent_id="global_default",
    )
    set_registry(cron_registry)
    
    # Initialize PermissionManager (config-driven, supports hot-reload)
    logger.debug("Initializing PermissionManager...")
    from .permissions import PermissionManager
    from ..constant import SYSTEM_DIR
    permissions_config_path = SYSTEM_DIR / "permissions.json"
    PermissionManager.initialize(str(permissions_config_path))
    
    # Initialize AuditLogger (structured audit logging for security events)
    # Audit log stored at WORKING_DIR/audit_log/ — mount as Docker volume for persistence
    logger.debug("Initializing AuditLogger...")
    from ..agents.security.audit_logger import AuditLogger
    from ..constant import AUDIT_LOG_DIR
    audit_log_path = AUDIT_LOG_DIR / "audit.jsonl"
    AuditLogger.initialize(str(audit_log_path))
    
    # Initialize Commercial Security Modules (only if enterprise package is installed)
    logger.debug("Checking for enterprise security modules...")
    
    # Import lightweight license manager (always available)
    from ..license_manager_lite import license_manager
    
    try:
        from coapis.enterprise import get_routers, register_plugin
        from coapis.enterprise.license.manager import license_manager as enterprise_license_manager
        
        logger.info("Enterprise package detected - initializing security modules...")
        
        # Use enterprise license manager
        license_manager = enterprise_license_manager
        
        # Get configuration from environment variables
        online_validation_url = os.environ.get("COAPIS_LICENSE_VALIDATION_URL", "")
        online_validation_interval = float(os.environ.get("COAPIS_LICENSE_VALIDATION_INTERVAL", "24"))
        clock_grace_period = float(os.environ.get("COAPIS_CLOCK_GRACE_PERIOD", "300"))
        revocation_grace_period = float(os.environ.get("COAPIS_REVOCATION_GRACE_PERIOD", "24"))
        
        license_manager.init_security_modules(
            online_validation_url=online_validation_url,
            online_validation_interval=online_validation_interval,
            clock_grace_period=clock_grace_period,
            revocation_grace_period=revocation_grace_period,
        )
        logger.info("Security modules initialized successfully")
    except ImportError:
        logger.info("Enterprise package not installed - using lightweight license manager")
    except AttributeError:
        logger.info("Enterprise security modules not available - using lightweight license manager")
    
    # Initialize CrossAgentEvolution engine (global singleton for multi-layer evolution)
    logger.debug("Initializing CrossAgentEvolution engine...")
    # 2026-12-24 统一大脑修复：旧代码直构 CrossAgentEvolution(data_dir=SYSTEM_DIR/"evolution")，
    # 目录指错（真实数据在 cross_evolution_dir() = system/evolution/cross_evolution/），
    # 导致 app.state.cross_agent_evolution 是空桶分裂实例 —— cross_agent 路由
    # (status/buckets/trigger review/admin confirm) 全部读写到 ghost 数据。
    # 现统一走 init_global 单例，与 workspace 引擎共享同一实例；
    # workspace 稍后回填 model / foundation_manager（init_global 已支持）。
    from ..evolution.cross_agent_evolution import init_global_cross_agent_evolution
    cross_agent_evolution = init_global_cross_agent_evolution()
    
    # Expose to endpoints (must be set before first request arrives)
    app.state.multi_agent_manager = multi_agent_manager
    app.state.provider_manager = provider_manager
    app.state.local_model_manager = local_model_manager
    app.state.cron_registry = cron_registry
    app.state.cross_agent_evolution = cross_agent_evolution
    app.state.plugin_loader = None
    app.state.plugin_registry = None
    app.state.license_manager = license_manager

    if isinstance(runner, DynamicMultiAgentRunner):
        runner.set_multi_agent_manager(multi_agent_manager)

    async def _get_agent_by_id(agent_id: str = None, username: str = None):
        """Get agent instance by ID, or active agent if not specified.
        
        Args:
            agent_id: Agent ID (defaults to active_agent from config)
            username: Owner username (None for global agents)
        """
        if agent_id is None:
            config = load_config(get_config_path())
            agent_id = config.agents.active_agent or "global_default"
        return await multi_agent_manager.get_agent(agent_id, username=username)

    app.state.get_agent_by_id = _get_agent_by_id

    fast_elapsed = time.time() - startup_start_time
    logger.info(
        f"Server ready in {fast_elapsed:.3f}s "
        f"(agents loading in background)",
    )
    app.state.startup_phase = "background"
    app.state.phase1_elapsed = fast_elapsed

    # ================================================================
    # Phase 2: Background heavy initialization
    # Agents, plugins, and services start in a background task so the
    # server can begin accepting HTTP requests immediately.
    # First API requests that need an agent will await its readiness
    # via MultiAgentManager.get_agent() lazy-loading / event wait.
    # ================================================================

    async def _background_startup():  # pylint: disable=too-many-statements
        try:
            # ── 确保默认智能体和模板存在（需要异步 I/O，放后台执行） ──
            logger.debug("Ensuring default agents and templates exist...")
            migrate_legacy_workspace_to_default_agent()
            ensure_default_agent_exists()
            migrate_legacy_skills_to_skill_pool()
            ensure_qa_agent_exists()
            ensure_global_templates_exist()
            ensure_global_agent_roles()
            ensure_layered_templates()

            # Start all configured agents (truly parallel now)
            await multi_agent_manager.load_default_agents()

            # ── Cron prewarm (2026-12-31): discovery above only creates
            # lightweight Workspace objects; user CronManagers used to start
            # lazily on the first API/chat touch, so a restart silently
            # killed every scheduled job (missed fires are not backfilled).
            # Start schedulers for all users that have enabled jobs now.
            async def _cron_prewarm_task():
                try:
                    from .crons.prewarm import prewarm_user_cron_schedulers

                    await prewarm_user_cron_schedulers(multi_agent_manager)
                except Exception as exc:
                    logger.warning("Cron prewarm failed: %s", exc)

            asyncio.create_task(_cron_prewarm_task())

            provider_manager.start_local_model_resume(local_model_manager)

            # ---- File ledger: initial reconcile + daily sweep (M2) ----
            try:
                from ..foundation.file_ledger import (
                    start_file_ledger_maintenance,
                )

                asyncio.create_task(start_file_ledger_maintenance())
                logger.debug("File ledger maintenance started")
            except Exception as exc:
                logger.warning(
                    "Failed to start file ledger maintenance: %s", exc,
                )

            # ---- Scratch cleanup: files/.temp & tmp sweep (hourly) ----
            # The agent is told to drop process files in ``files/.temp/``;
            # without this loop that directory is never emptied, so the
            # scratch area silently becomes permanent storage.
            try:
                from ..cleanup_manager import start_scratch_cleanup_loop

                asyncio.create_task(start_scratch_cleanup_loop())
                logger.debug("Scratch cleanup loop started")
            except Exception as exc:
                logger.warning("Failed to start scratch cleanup: %s", exc)

            # ---- Plugin System ----
            logger.debug("Initializing plugin system...")

            from ..plugins.loader import PluginLoader
            from ..plugins.runtime import RuntimeHelpers
            from ..config.utils import get_plugins_dir

            plugin_dirs = [
                get_plugins_dir(),
            ]

            plugin_loader = PluginLoader(plugin_dirs)

            config = load_config(get_config_path())
            plugin_configs = (
                config.plugins if hasattr(config, "plugins") else {}
            )
            logger.debug(
                f"Loading plugins with {len(plugin_configs)} config(s)",
            )

            loaded_plugins = await plugin_loader.load_all_plugins(
                configs=plugin_configs,
            )
            logger.debug(f"Loaded {len(loaded_plugins)} plugin(s)")

            runtime_helpers = RuntimeHelpers(
                provider_manager=provider_manager,
            )
            plugin_loader.registry.set_runtime_helpers(runtime_helpers)

            for (
                provider_id,
                provider_reg,
            ) in plugin_loader.registry.get_all_providers().items():
                provider_manager.register_plugin_provider(
                    provider_id=provider_id,
                    provider_class=provider_reg.provider_class,
                    label=provider_reg.label,
                    base_url=provider_reg.base_url,
                    metadata=provider_reg.metadata,
                )
                logger.debug(
                    f"Registered plugin provider: {provider_id}",
                )

            app.state.plugin_loader = plugin_loader
            app.state.plugin_registry = plugin_loader.registry

            # ---- Plugin Control Commands ----
            logger.debug("Registering plugin control commands...")
            from ..app.runner.control_commands import register_command
            from ..app.channels.command_registry import CommandRegistry

            command_registry = CommandRegistry()

            control_commands = plugin_loader.registry.get_control_commands()
            for cmd_reg in control_commands:
                try:
                    register_command(cmd_reg.handler)

                    command_registry.register_command(
                        f"/{cmd_reg.handler.command_name}",
                        priority_level=cmd_reg.priority_level,
                    )

                    logger.debug(
                        f"Registered plugin control command: "
                        f"/{cmd_reg.handler.command_name} "
                        f"from plugin '{cmd_reg.plugin_id}' (priority"
                        f"={cmd_reg.priority_level})",
                    )
                except Exception as e:
                    logger.error(
                        f"✗ Failed to register control command "
                        f"'{cmd_reg.handler.command_name}' "
                        f"from plugin '{cmd_reg.plugin_id}': {e}",
                        exc_info=True,
                    )

            # ---- Startup Hooks ----
            logger.debug("Executing plugin startup hooks...")
            startup_hooks = plugin_loader.registry.get_startup_hooks()
            for hook in startup_hooks:
                try:
                    logger.debug(
                        f"Executing startup hook '{hook.hook_name}' "
                        f"from plugin '{hook.plugin_id}' "
                        f"(priority={hook.priority})",
                    )

                    result = hook.callback()
                    if inspect.iscoroutine(
                        result,
                    ) or inspect.isawaitable(result):
                        await result

                    logger.debug(
                        f"Completed startup hook '{hook.hook_name}' "
                        f"from plugin '{hook.plugin_id}'",
                    )
                except Exception as e:
                    logger.error(
                        f"✗ Failed to execute startup hook "
                        f"'{hook.hook_name}' "
                        f"from plugin '{hook.plugin_id}': {e}",
                        exc_info=True,
                    )

            # ---- Approval Service ----
            try:
                default_agent = await multi_agent_manager.get_agent(
                    "global_default",
                )
                if default_agent.channel_manager:
                    from .approvals import get_approval_service

                    get_approval_service().set_channel_manager(
                        default_agent.channel_manager,
                    )

                # Expiry must be time-driven, not creation-driven: a session
                # that asked for one approval and went quiet used to keep the
                # dead record alive for 30 minutes.
                from .approvals import get_approval_service

                get_approval_service().start_maintenance(interval_seconds=60.0)
            except Exception as e:
                logger.warning(f"Approval service setup skipped: {e}")

            # ---- Startup agents with enabled channels (e.g., wecom) ----
            # Auto-start user agents that have enabled channels (wecom, discord, etc.)
            # This ensures channel listeners are active to receive messages
            try:
                logger.info("Starting agents with enabled channels...")
                from pathlib import Path
                import json as _json
                
                workspaces_dir = Path(WORKING_DIR) / "workspaces"
                if workspaces_dir.exists():
                    for user_dir in workspaces_dir.iterdir():
                        if not user_dir.is_dir():
                            continue
                        username = user_dir.name
                        # Skip global_default (already started)
                        if username == "global_default":
                            continue
                        
                        # Check if user has agent.json with enabled channels
                        agent_json = user_dir / "agent.json"
                        if not agent_json.exists():
                            continue
                        
                        try:
                            with open(agent_json) as f:
                                agent_config = _json.load(f)
                            
                            channels = agent_config.get("channels", {})
                            # 只检查外部渠道，不包括 console（被动渠道）
                            external_channels = ["wecom", "discord", "telegram", "dingtalk", "feishu", "qq", "mattermost", "matrix", "xiaoyi", "weixin", "onebot"]
                            has_enabled_channels = any(
                                ch_name in external_channels and ch_cfg.get("enabled", False)
                                for ch_name, ch_cfg in channels.items()
                                if isinstance(ch_cfg, dict)
                            )
                            
                            if has_enabled_channels:
                                agent_id = agent_config.get("id", f"user:{username}")
                                logger.info(f"Starting agent {agent_id} (has enabled channels)")
                                await multi_agent_manager.get_agent(agent_id, username=username)
                        except Exception as e:
                            logger.debug(f"Failed to check agent {username}: {e}")
                            
            except Exception as e:
                logger.warning(f"Failed to start agents with enabled channels: {e}")

            # ---- Workspace Monitor (auto-recovery) ----
            try:
                from .workspace_monitor import WorkspaceMonitor
                monitor = WorkspaceMonitor(multi_agent_manager, check_interval=300)
                await monitor.start()
                app.state.workspace_monitor = monitor
                logger.info("WorkspaceMonitor started (auto-recovery enabled)")
            except Exception as e:
                logger.warning(f"Failed to start WorkspaceMonitor: {e}")

            # ---- 会话目录巡检（只报告，不删除）----
            # 目录由系统创建（files/月/日期_任务/），建了没写东西会留下空壳。
            # 删除需要可靠的"曾有文件"依据，而台账依据有已知噪声 → 先观察量。
            # 临时区不受此限：名为 .temp 的目录按定义就是可弃的，直接兑现
            # 提示词里"默认写 .temp、自动清理"的承诺（cleanup 规则只认
            # files/.temp，历史上被重排进会话目录的 .temp 扫不到）。
            try:
                from ..agents.context.session_dir import (
                    sweep_report,
                    sweep_scratch_dirs,
                )

                _sweep = sweep_report()
                _scratch = 0
                try:
                    for _ws in (p for p in Path(WORKSPACES_DIR).iterdir() if p.is_dir()):
                        _scratch += sweep_scratch_dirs(_ws / "files")
                except OSError:
                    pass
                logger.info(
                    "[session_dir] 空会话目录巡检：用户 %d 个，空目录 %d 个 %s；"
                    "清理过期临时文件 %d 个",
                    _sweep["users"],
                    _sweep["total"],
                    _sweep["empty_dirs"],
                    _scratch,
                )
            except Exception as e:
                logger.debug(f"[session_dir] 巡检失败（忽略）: {e}")

            startup_elapsed = time.time() - startup_start_time
            logger.info(
                "Background startup completed in "
                f"{startup_elapsed:.3f} seconds",
            )
            app.state.startup_phase = "ready"
            app.state.startup_elapsed = startup_elapsed
            app.state.startup_ready.set()

            # Print server URL again so it's visible after background logs
            from ..config.utils import read_last_api
            from ..utils.startup_display import print_ready_banner

            api_info = read_last_api()
            print_ready_banner(api_info, startup_elapsed)
        except Exception:
            logger.error(
                "Background startup encountered an error",
                exc_info=True,
            )
            app.state.startup_phase = "error"
            app.state.startup_ready.set()  # unwait even on error
            app.state.startup_errors.append("background startup failed")

    _bg_task = asyncio.create_task(_background_startup())

    # Arm the weekly agent-eval report job (Friday 18:00 Asia/Shanghai).
    try:
        from ..agent_eval.scheduler import start_weekly_report_job
        await start_weekly_report_job()
    except Exception:  # noqa: BLE001 - eval tooling must not block startup
        logger.exception("Failed to arm weekly agent-eval report job")

    try:
        yield
    finally:
        # Stop the weekly agent-eval report job
        try:
            from ..agent_eval.scheduler import stop_weekly_report_job
            await stop_weekly_report_job()
        except Exception:  # noqa: BLE001
            pass
        # Cancel background startup if still in progress
        if not _bg_task.done():
            _bg_task.cancel()
            with suppress(asyncio.CancelledError):
                await _bg_task

        # ==================== Execute Shutdown Hooks ====================
        plugin_registry = getattr(app.state, "plugin_registry", None)
        if plugin_registry is not None:
            logger.info("Executing plugin shutdown hooks...")
            shutdown_hooks = plugin_registry.get_shutdown_hooks()
            for hook in shutdown_hooks:
                try:
                    logger.info(
                        f"Executing shutdown hook '{hook.hook_name}' "
                        f"from plugin '{hook.plugin_id}' (priority"
                        f"={hook.priority})",
                    )

                    result = hook.callback()
                    if inspect.iscoroutine(result) or inspect.isawaitable(
                        result,
                    ):
                        await result

                    logger.info(
                        f"✓ Completed shutdown hook '{hook.hook_name}' "
                        f"from plugin '{hook.plugin_id}'",
                    )
                except Exception as e:
                    logger.error(
                        f"✗ Failed to execute shutdown hook "
                        f"'{hook.hook_name}' "
                        f"from plugin '{hook.plugin_id}': {e}",
                        exc_info=True,
                    )

        local_model_mgr = getattr(app.state, "local_model_manager", None)
        if local_model_mgr is not None:
            logger.info("Stopping local model server...")
            try:
                await local_model_mgr.shutdown_server()
            except Exception as exc:
                logger.error(
                    "Error shutting down local model server gracefully: %s",
                    exc,
                )
                with suppress(OSError, RuntimeError, ValueError):
                    local_model_mgr.shutdown_server_sync()

        # Stop multi-agent manager (stops all agents and their components)
        multi_agent_mgr = getattr(app.state, "multi_agent_manager", None)
        if multi_agent_mgr is not None:
            logger.info("Stopping MultiAgentManager...")
            try:
                await multi_agent_mgr.stop_all()
            except Exception as e:
                logger.error(f"Error stopping MultiAgentManager: {e}")

        # Stop workspace monitor
        workspace_monitor = getattr(app.state, "workspace_monitor", None)
        if workspace_monitor is not None:
            logger.info("Stopping WorkspaceMonitor...")
            try:
                await workspace_monitor.stop()
            except Exception as e:
                logger.error(f"Error stopping WorkspaceMonitor: {e}")

        # Stop token usage manager (drain queue and final flush)
        logger.info("Stopping TokenUsageManager...")
        try:
            await token_usage_manager.stop()
        except Exception as e:
            logger.error(f"Error stopping TokenUsageManager: {e}")

        logger.info("Application shutdown complete")


app = FastAPI(
    lifespan=lifespan,
    docs_url="/docs" if DOCS_ENABLED else None,
    redoc_url="/redoc" if DOCS_ENABLED else None,
    openapi_url="/openapi.json" if DOCS_ENABLED else None,
)


@app.exception_handler(StarletteHTTPException)
async def _shaped_http_exception_handler(request, exc: StarletteHTTPException):
    from .coapis_api.deps import shaped_http_exception_handler

    return await shaped_http_exception_handler(request, exc)

# ── X-Agent-Id decode middleware (runs before all others) ──
# Frontend encodes X-Agent-Id with encodeURIComponent() for ISO-8859-1 safety.
# This middleware decodes it in-place so ALL downstream code (including
# request.headers.get("X-Agent-Id")) sees the original value.
import urllib.parse as _urlparse

@app.middleware("http")
async def _decode_agent_id_middleware(request: Request, call_next):
    raw = request.headers.get("X-Agent-Id")
    if raw:
        decoded = _urlparse.unquote(raw)
        if decoded != raw:
            # Replace in scope headers so request.headers.get() returns decoded value
            request.scope["headers"] = [
                (k, decoded.encode("utf-8") if k == b"x-agent-id" else v)
                for k, v in request.scope["headers"]
            ]
        # Also store on request.state for explicit access
        request.state.decoded_agent_id = decoded
    return await call_next(request)

logger.info("X-Agent-Id decode middleware enabled")

# User system middleware
# NOTE: FastAPI middleware is LIFO (last added = first executed)
# Execution order must be: Auth → RateLimit → QuotaCheck → UserIsolation → UserContext
# Therefore registration order (LIFO): UserContext → UserIsolation → QuotaCheck → RateLimit → Auth
# All middleware now use @app.middleware("http") pattern for SSE compatibility

# Register in LIFO order (last registered = first executed)
# Auth MUST execute first to set request.state.username
install_user_context_middleware(app)
install_user_isolation_middleware(app)
install_quota_check_middleware(app)
install_rate_limit_middleware(app)
install_auth_middleware(app)
logger.info("User system middleware enabled (async-compatible @app.middleware pattern)")

# Apply CORS middleware if CORS_ORIGINS is set
if CORS_ORIGINS:
    origins = [o.strip() for o in CORS_ORIGINS.split(",") if o.strip()]
    app.add_middleware(
        CORSMiddleware,
        allow_origins=origins,
        # 2026-12-29 audit P2: wildcard origins + credentials is the classic
        # CORS footgun (any site reads authenticated responses).  Auth here
        # is Bearer-header only (no cookies / set-cookie anywhere), so the
        # browser never needs credentialed CORS; keep it off.
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["Content-Disposition"],
    )

# Apply path compatibility middleware for legacy frontend paths
from .routers.path_compat import PathCompatibilityMiddleware
app.add_middleware(PathCompatibilityMiddleware)
logger.info("Path compatibility middleware enabled (legacy frontend path remapping)")

# Apply user-friendly error handling
from .error_handler import setup_error_handling
setup_error_handling(app, show_details=False)
logger.info("User-friendly error handling enabled (P0-3)")


_CONSOLE_STATIC_ENV = "COAPIS_CONSOLE_STATIC_DIR"


def _resolve_console_static_dir() -> str:
    from ..constant import EnvVarLoader

    static_dir = EnvVarLoader.get_str(_CONSOLE_STATIC_ENV)
    if static_dir:
        return static_dir
    # Shipped dist lives in the package as static data
    pkg_dir = Path(__file__).resolve().parent.parent
    candidate = pkg_dir / "console"
    if candidate.is_dir() and (candidate / "index.html").exists():
        return str(candidate)

    # Fallback to repo data
    repo_dir = pkg_dir.parent.parent
    candidate = repo_dir / "console" / "dist"
    if candidate.is_dir() and (candidate / "index.html").exists():
        return str(candidate)

    # Fallback to cwd data
    cwd = Path(os.getcwd())
    for subdir in ("console/dist", "console_dist"):
        candidate = cwd / subdir
        if candidate.is_dir() and (candidate / "index.html").exists():
            return str(candidate)

    fallback = cwd / "console" / "dist"
    logger.warning(
        f"Console static directory not found. Falling back to '{fallback}'.",
    )
    return str(fallback)


_CONSOLE_STATIC_DIR = _resolve_console_static_dir()
_CONSOLE_INDEX = (
    Path(_CONSOLE_STATIC_DIR) / "index.html" if _CONSOLE_STATIC_DIR else None
)
logger.info(f"STATIC_DIR: {_CONSOLE_STATIC_DIR}")


@app.get("/")
def read_root():
    if _CONSOLE_INDEX and _CONSOLE_INDEX.exists():
        return FileResponse(_CONSOLE_INDEX)
    return {
        "message": (
            f"{PROJECT_NAME} web console is not available. "
            "If you installed the project from source code, please run "
            "`npm ci && npm run build` in the `console/` "
            f"directory, and restart {PROJECT_NAME} to enable the "
            "web console."
        ),
    }


@app.get("/api/version")
def get_version():
    """Return the current application version (public-safe payload).

    ``edition`` 复用既有唯一真源 ``COAPIS_EDITION``（企业镜像 ENV=enterprise，
    社区未设 → 默认 community），供前端做版本屏蔽；不引入任何新变量。
    """
    return {
        "version": __version__,
        "edition": os.getenv("COAPIS_EDITION", "community"),
    }


@app.get("/api/doctor/runtime")
def get_doctor_runtime():
    """Return server runtime diagnostics for authenticated troubleshooting."""
    return {
        "python_executable": sys.executable,
        "python_environment": summarize_python_environment(),
    }


# ═══════════════════════════════════════════════════════════════════════
# 路由注册 — 大部分路由已在 routers/__init__.py 统一注册到 api_router，
# _app.py 只需挂载 api_router + 少量需要特殊处理的子应用。
# ═══════════════════════════════════════════════════════════════════════

# 主 API 路由（包含所有常规端点）
app.include_router(api_router, prefix="/api")

# Agent 子应用 — SSE 长连接 + 独立 lifespan，必须单独挂载
app.include_router(
    agent_app_router,
    prefix="/api/agent",
    tags=["agent"],
)

logger.info("All API routes registered via unified api_router + agent sub-app")

# Load enterprise plugin routes (if enterprise package is installed)
_load_enterprise_routes(app)

# Custom channel routes (before SPA catch-all to ensure route priority)
register_custom_channel_routes(app)

# Console static files and SPA fallback
# Register these AFTER API routes to ensure proper routing priority
if os.path.isdir(_CONSOLE_STATIC_DIR):
    _console_path = Path(_CONSOLE_STATIC_DIR)

    def _serve_console_index():
        if _CONSOLE_INDEX and _CONSOLE_INDEX.exists():
            return FileResponse(_CONSOLE_INDEX)

        raise HTTPException(status_code=404, detail="Not Found")

    _assets_dir = _console_path / "assets"
    if _assets_dir.is_dir():
        app.mount(
            "/assets",
            StaticFiles(directory=str(_assets_dir)),
            name="assets",
        )

    @app.get("/console")
    @app.get("/console/")
    @app.get("/console/{full_path:path}")
    def _console_spa_alias(full_path: str = ""):
        _ = full_path
        return _serve_console_index()

    # SPA fallback: catch-all route for frontend routing
    # Must be registered AFTER all API routes to avoid conflicts
    @app.get("/{full_path:path}")
    def _console_spa(full_path: str):
        # Prevent catching common system/special paths
        if full_path in ("docs", "redoc", "openapi.json"):
            raise HTTPException(status_code=404, detail="Not Found")
        # Skip API routes (should already be matched due to registration order)
        if full_path.startswith("api/") or full_path == "api":
            raise HTTPException(status_code=404, detail="Not Found")

        # Serve static files from the console build directory (e.g. logo SVGs,
        # favicons, images placed in public/).  Only serve regular files whose
        # path does not escape the console directory.
        if full_path and ".." not in full_path:
            static_file = _console_path / full_path
            if static_file.is_file():
                return FileResponse(static_file)

        return _serve_console_index()
