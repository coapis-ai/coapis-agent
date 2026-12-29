# -*- coding: utf-8 -*-
"""W2.7: 原生 CoApisAgentNative 的 v1 runner 契约兼容层。

背景：双轨开关（``COAPIS_AGENT_NATIVE``）此前是"休眠开关"——``runner.py``
与 ``cli/task_cmd.py`` 直连 v1 类绕过 loader。要让开关真正可切，原生 agent
必须满足 runner 主链的 v1 契约面。本模块提供：

1. :class:`_NativeMemoryBridge` —— v1 ``agent.memory``（InMemoryMemory）契约
   的门面：``content``（``[(Msg, marks)]`` 元组列表）、``add``、``get_memory``、
   ``state_dict`` / ``load_state_dict``。底层存储是原生 ``agent.state.context``
   （唯一真源），桥只做形态转换与增删传播：

   - **context 新增**（原生 reply 追加）→ ``content`` 读取时同步进视图；
   - **视图删除**（``_drop_pre_persisted_placeholder`` 的 ``content.pop()``）
     → 同步从 context 摘除对应消息；
   - **context 截断**（压缩）→ 视图按位置对齐截尾。

2. :class:`NativeRunnerCompatMixin` —— runner 对 agent 的其余触点：
   ``register_mcp_clients``（W2.6 前 no-op）、``set_console_output_enabled``、
   ``apply_query_preactivation``、``rebuild_sys_prompt``、``interrupt``、
   ``state_dict`` / ``load_state_dict``（含 plan_notebook 分发）。

3. :func:`ensure_toolkit_runner_attrs` —— 给原生 Toolkit 实例补齐 runner
   会读的 ``skills`` / ``tools`` / ``get_json_schemas``（仅补缺失，不覆盖
   compat toolkit 已有实现）。

设计约束（与既有铁律一致）：
- 桥是**过渡层**：native 轨转正后随 v1 记忆机制一起退役；
- 所有增强路径失败均降级不断 reply（决策模型依赖铁律同款保守姿态）；
- 桥不引入决策模型依赖。
"""

from __future__ import annotations

import logging
from typing import Any, Iterator, List, Optional

logger = logging.getLogger(__name__)

from coapis.compat import Msg as _CompatMsg
from coapis.compat.msg import to_compat_msg


def _block_len(msg: Any) -> int:
    """消息内容块数（list 按元素计，str 按 1 计，None 按 0）。"""
    c = getattr(msg, "content", None)
    if isinstance(c, (list, tuple)):
        return len(c)
    if c is None:
        return 0
    return 1


class _ContentView(list):
    """``memory.content`` 的持久视图列表，与 ``state.context`` 双向对齐。

    元素形态与 v1 InMemoryMemory 一致：``(Msg, list[str] marks)`` 二元组。
    runner 侧消费（3079 快照长度、3801 新消息提取、705 占位摘除）全部按
    此形态读写；marks 在 native 轨恒为空列表（无人消费 mark 机制）。

    同步规则（context 为唯一真源）：
    - 任何读操作先 ``_sync_in``：context 尾部新增的消息补进视图；
      context 被截短（压缩）时视图按位置截尾；
    - ``pop`` / ``clear`` / ``__delitem__`` 把删除传播回 context
      （占位摘除语义：占位用户消息要同时从模型上下文里消失）。
    """

    def __init__(self, bridge: "_NativeMemoryBridge", source: list) -> None:
        super().__init__()
        self._bridge = bridge
        self._source = source
        self._sync_in()

    # ── 读路径：先同步 ─────────────────────────────────────────
    def _sync_in(self) -> None:
        ctx = self._bridge._context_list()
        if ctx is None:
            return
        n = list.__len__(self)  # 不走 __len__（会再进 _sync_in 造成递归）
        if len(ctx) > n:
            for m in ctx[n:]:
                list.append(self, (to_compat_msg(m), []))
        elif len(ctx) < n:
            # context 被截短（压缩/清空）→ 视图按位置截尾对齐
            while list.__len__(self) > len(ctx):
                list.pop(self)
        elif n > 0:
            # ── 尾消息补块重同步（2026-12-23 孤儿源头断根）──
            # append_context 把 tool_result 等块追加进**已有**尾部消息
            # （不新增条目），而视图元素是一次性快照 → 追加块永远同步
            # 不进来 → 会话持久化丢 tool_result → 恢复后孤儿 tool_use。
            # 检测"id 相同而内容长度不同"即重拷尾部（保留 marks）。
            try:
                _tail_ctx = ctx[n - 1]
                _tail_view = self[n - 1][0]
                _cid = getattr(_tail_ctx, "id", None)
                if (
                    _cid
                    and _cid == getattr(_tail_view, "id", None)
                    and _block_len(_tail_ctx) != _block_len(_tail_view)
                ):
                    self[n - 1] = (to_compat_msg(_tail_ctx), self[n - 1][1])
            except Exception:  # noqa: BLE001 - 同步失败不得打断读路径
                pass

    def __len__(self) -> int:
        self._sync_in()
        return super().__len__()

    def __getitem__(self, idx: Any) -> Any:
        self._sync_in()
        return super().__getitem__(idx)

    def __iter__(self) -> Iterator:
        self._sync_in()
        return list.__iter__(self)

    # __bool__ 不覆写：list 真值走 __len__（已覆写并同步）。

    def __repr__(self) -> str:  # pragma: no cover - 调试用
        self._sync_in()
        return list.__repr__(self)

    # ── 写路径：删除传播回 context ─────────────────────────────
    def pop(self, idx: int = -1) -> Any:
        self._sync_in()
        item = super().pop(idx)
        self._bridge._detach(item)
        return item

    def clear(self) -> None:
        self._sync_in()
        # 全清语义：视图与 context 一起清空。禁止逐条 super().pop()——
        # 那不走 detach，_sync_in 会把视图从 context 回填造成死循环
        # （2026-12-22 测试实锤）。
        list.clear(self)
        ctx = self._bridge._context_list()
        if ctx is not None:
            ctx.clear()

    def __delitem__(self, idx: Any) -> None:
        self._sync_in()
        if isinstance(idx, slice):
            items = list(self[idx])
            for _ in range(len(items)):
                super().pop(idx)
            for it in items:
                self._bridge._detach(it)
        else:
            item = super().__getitem__(idx)
            super().__delitem__(idx)
            self._bridge._detach(item)


class _NativeMemoryBridge:
    """v1 ``agent.memory`` 契约门面（详见模块 docstring）。"""

    def __init__(self, agent: Any) -> None:
        self._agent = agent
        self._compressed_summary: str = ""
        self._view = _ContentView(self, self._context_list() or [])

    # ── 底层 context ───────────────────────────────────────────
    def _context_list(self) -> Optional[list]:
        state = getattr(self._agent, "state", None)
        ctx = getattr(state, "context", None)
        return ctx if isinstance(ctx, list) else None

    def _detach(self, item: Any) -> None:
        """视图删除一条 → 从 context 摘除对应消息（位置对齐优先）。"""
        msg = item[0] if isinstance(item, (tuple, list)) else item
        ctx = self._context_list()
        if ctx is None:
            return
        for i in range(len(ctx) - 1, -1, -1):
            if ctx[i] is msg:
                del ctx[i]
                return
        # 兜底：视图与 context 位置对齐（load/add 均保序），按尾部对齐删
        if ctx:
            del ctx[-1]

    # ── v1 memory 契约 ─────────────────────────────────────────
    @property
    def content(self) -> _ContentView:
        return self._view

    async def add(self, msg: Any, **kwargs: Any) -> None:
        msgs = list(msg) if isinstance(msg, (list, tuple)) else [msg]
        ctx = self._context_list()
        for m in msgs:
            cm = m if isinstance(m, _CompatMsg) else to_compat_msg(m)
            if ctx is None:
                logger.warning("memory bridge: agent.state.context 不可用，消息丢弃")
                continue
            ctx.append(cm)
            self._view.append((cm, []))

    async def get_memory(
        self,
        mark: Optional[str] = None,
        exclude_mark: Optional[str] = None,
        prepend_summary: bool = True,
        **kwargs: Any,
    ) -> List[Any]:
        out: List[Any] = []
        for m, marks in list(self._view):
            if mark is not None and mark not in marks:
                continue
            if exclude_mark is not None and exclude_mark in marks:
                continue
            out.append(m)
        if prepend_summary and self._compressed_summary:
            out.insert(
                0,
                _CompatMsg(
                    name="system",
                    role="system",
                    content=self._compressed_summary,
                ),
            )
        return out

    def get_compressed_summary(self) -> str:
        """v1 契约触点：后台压缩观测（_read_compressed_summary）读取。"""
        return self._compressed_summary

    async def update_compressed_summary(self, text: str) -> None:
        """v1 契约触点：后台压缩保留旧摘要（_run_background_compaction）写回。"""
        self._compressed_summary = text or ""

    # ── hint 文本孪生：落盘过滤 + 取证（2026-12-24）────────────────────────
    # stringified hint 文本块（HintBlock 被 JSON 化后混入 content 的孪生形态，
    # 会话 75982cb1 实锤 2 桩）永不落盘：
    # ①会话文件保持干净；②阻断孪生经 load_state_dict 传染下一轮上下文；
    # ③取证日志（消息 id + cur_iter + 调用栈摘要）捕捉出现时机，供定位写者。
    # 写者静态排查结论：compat ruler/_blocks、泵、中间件栈、压缩、模型兼容层、
    # normalizer（克隆）、proactive（磁盘副本）全部排除——藏于动态组合路径。
    _INTERNAL_HINT_MARKERS = ('"type": "hint"',)

    def _scrub_internal_hint_twins(self, d: Any) -> Any:
        if not isinstance(d, dict):
            return d
        blocks = d.get("content")
        if not isinstance(blocks, list):
            return d
        kept = []
        removed = 0
        for b in blocks:
            if isinstance(b, dict) and b.get("type") == "text":
                t = b.get("text") or ""
                if any(mk in t for mk in self._INTERNAL_HINT_MARKERS):
                    removed += 1
                    continue
            kept.append(b)
        if removed:
            d["content"] = kept
            try:
                import traceback as _tb

                agent_state = getattr(self._agent, "state", None)
                cur_iter = getattr(agent_state, "cur_iter", "?")
                frames = " | ".join(
                    f"{f.filename.rsplit('/', 1)[-1]}:{f.lineno}:{f.name}"
                    for f in _tb.extract_stack(limit=10)[:-1]
                )
                logger.error(
                    "[HINT_TWIN_LEAK] scrubbed %d stringified-hint text block(s)"
                    " from msg id=%s at persist time (cur_iter=%s); stack: %s",
                    removed, d.get("id"), cur_iter, frames,
                )
            except Exception:  # noqa: BLE001 - 取证绝不能影响落盘
                pass
        return d

    def state_dict(self) -> dict:
        """v1 会话文件形态：``{"content": [[msg_dict, marks], ...], ...}``。

        直接产出纯 JSON 结构（与 dev 实测存量文件一致），不依赖序列化钩子。
        """
        content: List[Any] = []
        for m, marks in list(self._view):
            if hasattr(m, "to_dict"):
                d = m.to_dict()
            elif isinstance(m, dict):
                d = dict(m)
            else:
                d = {
                    "name": getattr(m, "name", ""),
                    "content": getattr(m, "content", ""),
                    "role": getattr(m, "role", "user"),
                }
            d = self._scrub_internal_hint_twins(d)
            content.append([d, list(marks)])
        return {
            "content": content,
            "_compressed_summary": self._compressed_summary,
        }

    def load_state_dict(self, state_dict: Any, strict: bool = True) -> None:
        state_dict = state_dict if isinstance(state_dict, dict) else {}
        self._compressed_summary = state_dict.get("_compressed_summary") or ""
        entries = state_dict.get("content")
        entries = entries if isinstance(entries, list) else []
        msgs: List[tuple] = []
        for item in entries:
            if isinstance(item, (list, tuple)):
                if not item:
                    continue
                d = item[0]
                marks = list(item[1]) if len(item) > 1 and isinstance(item[1], list) else []
            elif isinstance(item, dict):
                d, marks = item, []
            else:
                continue
            if not isinstance(d, dict):
                continue
            try:
                msgs.append((_CompatMsg(**d), marks))
            except Exception:  # noqa: BLE001 - 坏条目跳过不炸恢复
                logger.warning("memory bridge: 会话消息条目恢复失败，已跳过", exc_info=True)
        ctx = self._context_list()
        if ctx is not None:
            ctx[:] = [m for m, _ in msgs]
        self._view[:] = msgs


class NativeRunnerCompatMixin:
    """runner 主链对 agent 的其余 v1 触点（详见模块 docstring）。"""

    _native_memory_bridge: Optional[_NativeMemoryBridge] = None
    _console_output_enabled: bool = True

    @property
    def memory(self) -> _NativeMemoryBridge:  # type: ignore[override]
        if self._native_memory_bridge is None:
            self._native_memory_bridge = _NativeMemoryBridge(self)
        return self._native_memory_bridge

    # ── MCP 桥接（2026-12-24 修复）─────────────────────────────────────────
    # v1 的 register_mcp_clients/_ensure_mcp_group 等实现在 CoApisAgent 类本体
    # （react_agent.py），native 轨 CoApisAgentNative 不继承该类 → 旧 no-op 造成
    # 「MCP 已配置但 0 工具入册」（2026-12-24 实锤：yxbj-mcp + mcp-server-oa
    # 均已配置且连接正常，toolkit_mcp_tools=0，模型全程看不见 MCP 工具）。
    # 组管理语义与 v1 一致：每 server 独立组（默认不激活，server 名成为预激活
    # 关键词）；组描述带工具名清单（模型装备组前唯一可见的发现依据）；激活靠
    # apply_query_preactivation 关键词命中，或模型经 ResetTools 主动装备。

    _mcp_group_keywords: dict = {}

    def _ensure_mcp_group(self, client_name: str) -> str:
        """为 MCP server 创建（仅一次）其工具组，返回组名。

        与 v1 CoApisAgent._ensure_mcp_group 同语义：tool_groups 启用时每
        server 独立组、默认不激活、server 名作预激活关键词；否则回退 basic。
        """
        import re as _re

        enabled = True
        cfg = getattr(self, "_agent_config", None)
        if cfg is not None:
            enabled = bool(
                getattr(getattr(cfg, "running", None), "tool_groups_enabled", True),
            )
        if not enabled:
            return "basic"

        slug = _re.sub(r"[^0-9a-zA-Z]+", "_", str(client_name)).strip("_").lower()
        group_name = f"mcp_{slug}" if slug else "mcp_server"
        # 原生 Toolkit：没有 .groups 字典/create_tool_group 方法，组在
        # .tool_groups（list[ToolGroup]）。2026-12-27 W2.0 接线。
        if not hasattr(self.toolkit, "groups"):
            self._ensure_mcp_group_native(group_name, client_name)
            return group_name
        if group_name not in self.toolkit.groups:
            self.toolkit.create_tool_group(
                group_name,
                description=f"Tools from MCP server '{client_name}'.",
                active=False,
            )
            tokens = {
                t.lower()
                for t in _re.split(r"[^0-9a-zA-Z]+", str(client_name))
                if len(t) >= 3
            }
            tokens.add(str(client_name).lower())
            if not isinstance(getattr(self, "_mcp_group_keywords", None), dict):
                self._mcp_group_keywords = {}
            self._mcp_group_keywords[group_name] = tokens
        return group_name

    def _ensure_mcp_group_native(self, group_name: str, client_name: str) -> None:
        """原生 Toolkit 的组确保：直接操作 tool_groups 列表（幂等）。"""
        groups_list = getattr(self.toolkit, "tool_groups", None)
        if groups_list is None:
            return
        if any(getattr(g, "name", "") == group_name for g in groups_list):
            return
        from agentscope.tool import ToolGroup

        groups_list.append(
            ToolGroup(
                name=group_name,
                description=f"Tools from MCP server '{client_name}'.",
            ),
        )
        import re as _re

        tokens = {
            t.lower()
            for t in _re.split(r"[^0-9a-zA-Z]+", str(client_name))
            if len(t) >= 3
        }
        tokens.add(str(client_name).lower())
        if not isinstance(getattr(self, "_mcp_group_keywords", None), dict):
            self._mcp_group_keywords = {}
        self._mcp_group_keywords[group_name] = tokens

    def _finalize_mcp_group_description(self, group_name: str, client_name: str) -> None:
        """把 server 的工具名写进组描述（模型发现 MCP 工具的唯一前置依据）。"""
        groups = getattr(self.toolkit, "groups", None) or {}
        group = groups.get(group_name)
        if group is None:
            return
        tool_names = sorted(
            name[len("mcp_"):] if name.startswith("mcp_") else name
            for name, tool in (getattr(self.toolkit, "tools", None) or {}).items()
            if getattr(tool, "group", None) == group_name
        )
        if tool_names:
            shown = ", ".join(tool_names[:12])
            more = f", +{len(tool_names) - 12} more" if len(tool_names) > 12 else ""
            group.description = f"MCP server '{client_name}' tools: {shown}{more}."

    async def register_mcp_clients(self, namesake_strategy: str = "skip") -> None:
        """把已连接 MCP 客户端的工具注册进 toolkit（v1 契约触点）。

        2026-12-24 修复：旧 no-op 是迁移缺口——v1 实现在 CoApisAgent 类本体，
        native 轨不继承该类，导致 MCP 服务器配置后从未入册（实锤：OA 17 工具
        + 印象笔记 2 工具全丢）。单客户端失败只告警不影响其余（与 v1 一致）。
        """
        clients = list(getattr(self, "_mcp_clients", None) or [])
        if not clients:
            return
        toolkit = getattr(self, "toolkit", None)
        if toolkit is None:
            return
        if not hasattr(toolkit, "register_mcp_client"):
            # 原生 Toolkit（W2.0 起 native 轨主形态）没有 register_mcp_client
            # 方法；MCP 客户端改放 ToolGroup.mcps 结构——原生 _get_schemas
            # 每次构建 schema 时动态读 group.mcps 并 await client.list_tools()
            # （_toolkit.py:523，单客户端失败仅 warning 不炸整轮）。
            # 2026-12-27 实测：缺本分支时 yxbj-mcp + mcp-server-oa 全丢
            # （[MCP_BROKEN] 2 clients / 0 tools）。
            await self._register_mcp_clients_native(clients)
            return
        from coapis.app.mcp.description_sanitizer import wrap_client_list_tools

        registered = 0
        for i, client in enumerate(clients):
            client_name = str(getattr(client, "name", "") or repr(client))
            try:
                client = wrap_client_list_tools(client)
                clients[i] = client
                group_name = self._ensure_mcp_group(client_name)
                await toolkit.register_mcp_client(
                    client,
                    group_name=group_name,
                    namesake_strategy=namesake_strategy,
                    execution_timeout=getattr(client, "timeout", None),
                )
                self._finalize_mcp_group_description(group_name, client_name)
                registered += 1
            except Exception as e:
                logger.warning(
                    "MCP client '%s' registration failed: %s",
                    client_name, e, exc_info=True,
                )
        logger.info(
            "native track: registered %d/%d MCP client(s) into toolkit",
            registered, len(clients),
        )

    async def _register_mcp_clients_native(self, clients: list) -> None:
        """原生 Toolkit 分支：客户端挂进 ToolGroup.mcps（2026-12-27 接线）。

        - 幂等：按客户端名去重（本方法每轮都被 register_mcp_clients 调）；
        - 沿用 wrap_client_list_tools 脱敏（与 compat 同语义）；
        - 组描述写入工具名单（原生 prompt 的 MCP 工具发现依据，等价
          compat 的 _finalize_mcp_group_description）；
        - 单客户端失败不阻塞其余。
        """
        from coapis.app.mcp.description_sanitizer import wrap_client_list_tools

        groups_list = getattr(self.toolkit, "tool_groups", None)
        if groups_list is None:
            logger.error(
                "native track: toolkit has no tool_groups; %d MCP client(s) "
                "NOT registered",
                len(clients),
            )
            return
        registered = 0
        for client in clients:
            client_name = str(getattr(client, "name", "") or repr(client))
            try:
                client = wrap_client_list_tools(client)
                group_name = self._ensure_mcp_group(client_name)
                grp = next(
                    (g for g in groups_list if getattr(g, "name", "") == group_name),
                    None,
                )
                if grp is None:
                    logger.warning(
                        "MCP native: group '%s' missing for client '%s'",
                        group_name, client_name,
                    )
                    continue
                existing = {
                    str(getattr(c, "name", ""))
                    for c in (getattr(grp, "mcps", None) or [])
                }
                if client_name in existing:
                    registered += 1  # 幂等：上一轮已挂
                    continue
                grp.mcps.append(client)
                try:
                    tools = await client.list_tools()
                    names = sorted(
                        str(getattr(t, "name", ""))
                        for t in tools
                        if getattr(t, "name", "")
                    )
                    if names:
                        shown = ", ".join(names[:12])
                        more = f"，等共{len(names)}个" if len(names) > 12 else ""
                        grp.description = (
                            f"MCP server '{client_name}' tools: {shown}{more}."
                        )
                except Exception:
                    pass  # 描述拉取失败不阻塞注册
                registered += 1
                logger.info(
                    "MCP native: client '%s' attached to group '%s'",
                    client_name, group_name,
                )
            except Exception as e:
                logger.warning(
                    "MCP native: client '%s' registration failed: %s",
                    client_name, e, exc_info=True,
                )
        logger.info(
            "MCP native: registered %d/%d client(s) into toolkit groups",
            registered, len(clients),
        )

    def set_console_output_enabled(self, enabled: bool = True) -> None:
        """v1 print 队列开关。native 轨输出走事件泵（stream_utils 管队列），
        这里只记录标志保持契约存在。"""
        self._console_output_enabled = bool(enabled)

    def apply_query_preactivation(self, query: str = "") -> List[str]:
        """v1 工具组预激活（MCP 组部分，2026-12-24 落地）。

        与 v1 CoApisAgent.apply_query_preactivation 同语义：query 关键词命中
        MCP server 名 token → 激活对应组。其余组（技能组等）native 轨策略
        仍在后续批次，未命中时返回空与 v1 行为一致。
        """
        from .tools.groups import active_groups_for_query

        hits = set(active_groups_for_query(query or ""))
        lowered = (query or "").lower()
        for group_name, keywords in (
            getattr(self, "_mcp_group_keywords", None) or {}
        ).items():
            if group_name in hits:
                continue
            if any(k in lowered for k in keywords):
                hits.add(group_name)
        if not hits:
            return []
        groups = sorted(hits)
        try:
            updater = getattr(self.toolkit, "update_tool_groups", None)
            if updater is not None:
                updater(groups, active=True)
            else:
                # 原生 Toolkit 没有 update_tool_groups（那是 v1 compat 方法）；
                # 激活状态载体是 state.tool_context.activated_groups——与
                # reset_tools 元工具同一处（_meta.py:142）。缺了本分支，原生轨
                # 预激活必吃 AttributeError 且被下方 except 吞掉（2026-12-24
                # 实测：native 轨预激活形同 dead code）。
                state = getattr(self, "state", None)
                ctx = getattr(state, "tool_context", None)
                agg = getattr(ctx, "activated_groups", None)
                if agg is None:
                    raise AttributeError(
                        "toolkit has no update_tool_groups and state has no "
                        "activated_groups",
                    )
                for g in groups:
                    if g not in agg:
                        agg.append(g)
        except Exception as e:  # pragma: no cover - defensive
            logger.warning("Tool group pre-activation failed: %s", e)
            return []
        logger.info("Tool groups pre-activated for query: %s", ", ".join(groups))
        return groups
    def rebuild_sys_prompt(self) -> None:
        """v1 契约触点。native 轨系统提示由 ExperienceInjectionMiddleware
        每轮重建（W1.4），此处无需动作。"""
        return None

    async def interrupt(self) -> None:
        """v1 契约触点。native 轨取消走 CancelledError 内建路径（W2.3 实测），
        悬挂工具调用由 runner 侧 closure 逻辑收口。"""
        logger.debug("native track: interrupt no-op（取消走 CancelledError 路径）")

    def _register_runtime_hooks(self) -> None:
        """W2.7 内置 hook 补齐：审计日志 + 场景记忆进化。

        native_agent 构造尾部（HookManager 建好之后）以
        ``hasattr(self, "_register_runtime_hooks")`` 探测并调用——本方法
        让探测命中，native 轨与 v1 轨的内置增强对齐。v1 的实现在
        react_agent.py（保持原样，行为一致）；共享实现在
        runtime/builtin_hooks.py。注册失败不断构造（缺 hook 不炸问答）。
        """
        manager = getattr(self, "_hook_manager", None)
        if manager is None:
            return
        try:
            from .runtime.builtin_hooks import register_builtin_runtime_hooks
            register_builtin_runtime_hooks(manager, self)
        except Exception:  # noqa: BLE001 - hook 是增强项，不得阻断构造
            logger.warning(
                "builtin runtime hooks registration failed (audit/scene "
                "evolution disabled on native track)",
                exc_info=True,
            )

    def state_dict(self) -> dict:  # type: ignore[override]
        return {"memory": self.memory.state_dict()}

    def load_state_dict(self, state_dict: Any, strict: bool = True) -> None:
        """v1 StateModule 契约。分发 memory；plan_notebook 存在时一并恢复
        （runner 的计划门禁依赖跨轮 current_plan）。未知键忽略（strict 语义
        由调用方 _load_state_tolerant 的 strict=False 承担）。"""
        state_dict = state_dict if isinstance(state_dict, dict) else {}
        mem = state_dict.get("memory")
        if isinstance(mem, dict):
            self.memory.load_state_dict(mem, strict=False)
        nb_saved = state_dict.get("plan_notebook")
        if isinstance(nb_saved, dict):
            nb = getattr(self, "plan_notebook", None)
            if nb is not None and hasattr(nb, "load_state_dict"):
                try:
                    nb.load_state_dict(nb_saved, strict=False)
                except Exception:  # noqa: BLE001 - 恢复失败不炸会话
                    logger.warning("plan_notebook 恢复失败（已跳过）", exc_info=True)


def _collect_tool_names(tk: Any) -> List[str]:
    """同步收集原生 Toolkit 各组的工具名（不走 async get_tool_schemas）。

    原生 ``Toolkit.get_tool_schemas`` / ``_get_available_tools`` 均为
    async（2026-12-22 实测 2.0.12），runner 的调用点是同步 debug 日志；
    ``tool_groups[i].tools`` 是同步可达的注册表。
    """
    names: List[str] = []
    for group in getattr(tk, "tool_groups", None) or []:
        for tool in getattr(group, "tools", None) or []:
            name = getattr(tool, "name", None)
            if not name and isinstance(tool, dict):
                name = tool.get("name")
            if name:
                names.append(str(name))
    return names


def ensure_toolkit_runner_attrs(agent: Any) -> None:
    """给 agent.toolkit 补齐 runner 主链会读的属性（仅补缺失）。

    runner 触点：``toolkit.skills``（2889 无保护直读）、``toolkit.tools``
    （2767/2768 仅用于日志计数与排序）、``toolkit.get_json_schemas()``
    （3396 同步调试日志，只取 name）。原生 ``agentscope.tool.Toolkit``
    三者皆无且 schemas API 为 async——因此这里提供**同步**的轻量实现：
    工具名从 ``tool_groups`` 同步收集，schema 骨架只含 ``function.name``
    （runner 只消费 name）。compat toolkit 已有实现则不动。实例级补属性
    （Toolkit 无 __slots__，实测可写），不做类级 monkey-patch。
    """
    tk = getattr(agent, "toolkit", None)
    if tk is None:
        return
    try:
        if not hasattr(tk, "skills"):
            # native 轨技能走目录级注册（W2.0 builder），runner 的 mission
            # 技能注入在 native 轨降级为空集。
            object.__setattr__(tk, "skills", {})
        names = _collect_tool_names(tk)
        if not hasattr(tk, "tools"):
            # 静态快照仅供日志/计数（runner 不消费 value），按需注册后
            # 的增量不影响正确性。
            object.__setattr__(tk, "tools", {n: None for n in names})
        if not hasattr(tk, "get_json_schemas"):
            object.__setattr__(
                tk, "get_json_schemas",
                lambda: [{"function": {"name": n}} for n in _collect_tool_names(tk)],
            )
    except Exception:  # noqa: BLE001 - 补属性失败不炸装配
        logger.warning("ensure_toolkit_runner_attrs failed", exc_info=True)