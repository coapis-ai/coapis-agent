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

    async def register_mcp_clients(self) -> None:
        """v1 契约触点。MCP 原生迁移在 W2.6，此前安全空转。"""
        logger.debug("native track: register_mcp_clients no-op（MCP 迁移在 W2.6）")

    def set_console_output_enabled(self, enabled: bool = True) -> None:
        """v1 print 队列开关。native 轨输出走事件泵（stream_utils 管队列），
        这里只记录标志保持契约存在。"""
        self._console_output_enabled = bool(enabled)

    def apply_query_preactivation(self, query: str = "") -> List[str]:
        """v1 工具组预激活。native 轨工具组策略在 W2.4/W2.5 落地，先返回空。"""
        return []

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