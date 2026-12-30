"""W1.5：把 v1 ``CoApisAgent._acting`` 的 CoApis 闸层迁到原生 2.x ``on_acting`` 中间件。

## 背景与定位

v1 的 ``CoApisAgent._acting``（``react_agent.py``）在委托基类执行工具**之前/之后**
叠加了一整套 CoApis 治理闸层：计划工具闸、交付新鲜度闸、循环保护、幂等缓存、
低频工具按需注册、运行时依赖预检、软失败观测、用量台账。原生 2.x ``Agent`` 的
工具执行走 ``_execute_tool_call → _acting → _acting_impl → toolkit.call_tool``，
其中 ``_acting`` 是官方 middleware 钩子点（``on_acting``）。本模块把这些闸层
**忠实复刻**为一个 ``on_acting`` 中间件，挂到 ``CoApisAgentNative`` 上，使原生
基座在切换内核后仍保持与 v1 一致的工具治理能力。

## 契约（2026-12-21 实测钉死，勿凭记忆改）

* ``on_acting(agent, input_kwargs, next_handler)``：``input_kwargs={"tool_call": tc}``；
  ``next_handler(**kwargs)`` 是 async generator，**可传修改后的 tool_call 下传**
  （``agentscope/agent/_agent.py`` ``_acting`` 的 ``execute_chain``）。
* **拦截** = 直接 ``yield`` 一个 ``ToolResponse`` 而**不调** ``next_handler``：
  ``_execute_tool_call`` 会把任何 ``ToolResponse`` 转成 ``ToolResultBlock``
  （``id=tool_call.id``/``name=tool_call.name`` 由原生从 tool_call 取）写进
  ``state.context`` 并喂回模型——与 v1「写一条 tool_result 进 memory」语义等价。
* **放行** = ``async for chunk in next_handler(...): yield chunk``。
* ``ToolCallBlock.input`` 在 2.x 是 **JSON 字符串**（v1 是 dict），读入参必须经
  ``coapis.compat.tool_use_input`` 解析；字段是 pydantic 属性（``.name``/``.id``），
  **不能**用 v1 的 ``tool_call.get("name")`` dict 读法。
* ``ToolResponse(content: List[TextBlock|DataBlock], state, metadata, id)``；
  拦截响应用 ``state="error"``。``TextBlock(text=...)`` 自动补 ``type='text'``。

## 与 v1 的行为对齐 / 已知差异（诚实记录，勿误读为完全等价）

1. **Policy 引擎**：忠实复刻 ``if self._policy_engine is not None`` 这道闸。但
   v1 的 ``_register_policy_rules`` **全仓无定义**（``react_agent.py:763`` 只调用），
   故 v1 里 ``self._policy_engine`` 实际恒为 ``None``（Policy 当前禁用）。native 同样
   不装配 → 本闸在两侧都**休眠**，行为一致；将来若实现规则注册即自动生效。
2. **工具闸（hub_tool_gate）/ 判官 HINT**：**本批不迁**。它依赖 v1 的
   ``_decision_scope`` + ``_inject_advisor_hint`` 两个判官子系统（且属决策模型增强项，
   按「决策模型依赖铁律」不得作为核心路径前置）。留待判官子系统整体迁移的批次。
3. **_note_turn_tool_call / 计划生命周期认领**：属 v1 reply 循环的「边跑边补计划」
   机制（``_qp_plan_turn`` 是 v1 回合态），native 尚无该机制，**本批不迁**。
4. **ProgressTracker**：v1 惰性建 ``self._progress_tracker``；native 未装配。本批
   保留 ``if hasattr(agent, "_progress_tracker")`` 的忠实转发（当前休眠）。
5. **异常兜底**：v1 ``_acting`` 自带 try/except 把工具异常转成 error tool_result。
   native 的 ``_execute_tool_call`` 只对**参数校验**异常兜底，``_acting`` 本身不包。
   本中间件对 ``next_handler`` 的异常做兜底转 error ``ToolResponse``，保证「单个坏
   工具不炸整条会话」（与 v1 同姿态），并在 finally 里记台账。
6. **依赖预检已修 v1 bug**：v1 用 ``RuntimeDependencyManager.ensure_for_tool(name)``
   类调用实例方法 → 必抛 TypeError 被吞 → **v1 依赖预检实为死代码**（实测确认）。native
   改用模块单例 ``_manager``（带安装缓存），闸层真正生效（详见 ``_dep_precheck``）。
7. **ImportError 自愈延后**：v1 执行块里 ``super()._acting`` 抛 ImportError 时会
   ``_install_dependency_from_error`` 自动装包重试。本批未迁（生成器重试复杂、且依赖预检
   现已前置覆盖多数缺依赖场景）；留作后续批次。当前 ImportError 走第 5 点兜底转 error。

## 闸层执行顺序（与 v1 ``_acting`` 2217-2500 一致）

JSON 参修复 → Policy 闸 → 计划工具闸 → finish_plan 交付新鲜度 → 循环保护 →
幂等缓存命中 → 低频工具按需注册 → 依赖预检 → 放行（透传）→ 后置（缓存写入/失效、
软失败观测、用量台账）→ revise_current_plan 变更标记。
"""

from __future__ import annotations

import json
import logging
import time as _time
from typing import Any, Optional

from agentscope.middleware import MiddlewareBase
from agentscope.tool import ToolResponse

from coapis.compat import TextBlock, tool_use_input
from coapis.plan.hints import check_plan_tool_gate
from coapis.agents.tools.policy_engine import PolicyContext
from coapis.agents.utils.tool_result_cache import get_cache, is_idempotent
from coapis.agents.runtime_dependency import (
    _manager as _dep_manager,  # 单例（带 _install_cache），见 _dep_precheck 说明
)
from coapis.agents.utils.usage_tracker import record_tool_call
from coapis.agents.utils.tool_call_guard import report_loop_verdict
from coapis.agents import native_loop_detection as _nld
from coapis.agents import native_security_gates as _nsg
from coapis.agents import native_approval_pump as _nap
# v1 模块级纯函数（无实例依赖，可直接复用；import react_agent 已实测无循环依赖）
from coapis.plan.delivery import (
    _detect_soft_failure,
    _verify_delivery_freshness,
)

logger = logging.getLogger(__name__)


# ─────────────────────────────────────────────────────────────────────────
# 模块级小工具
# ─────────────────────────────────────────────────────────────────────────
def _tool_name(tool_call: Any) -> str:
    """从 ToolCallBlock 取工具名（2.x 是 pydantic 属性，非 dict）。"""
    return str(getattr(tool_call, "name", "") or "")


def _tc_id(tool_call: Any) -> str:
    return str(getattr(tool_call, "id", "") or "")


def _response_text(response: Any) -> str:
    """从 ToolResponse 抽取可读文本（软失败观测 / output_len 用）。

    ``ToolResponse.content`` 是 ``List[TextBlock|DataBlock]``；TextBlock 有 ``.text``，
    DataBlock 走 ``.data`` 兜底。与 v1 ``_extract_result_text`` 语义对齐但适配 2.x 块型。
    """
    if response is None:
        return ""
    parts: list[str] = []
    content = getattr(response, "content", None) or []
    for block in content:
        text = getattr(block, "text", None)
        if text:
            parts.append(str(text))
            continue
        data = getattr(block, "data", None)
        if data is not None:
            parts.append(str(data))
    return "\n".join(parts)


def _error_response(text: str) -> ToolResponse:
    """构造一个拦截用的 error ToolResponse（原生会转成 tool_result 喂回模型）。"""
    return ToolResponse(content=[TextBlock(text=text)], state="error")


# ─────────────────────────────────────────────────────────────────────────
# 中间件本体
# ─────────────────────────────────────────────────────────────────────────
class CoApisActingMiddleware(MiddlewareBase):
    """W1.5：v1 ``_acting`` 闸层的原生 ``on_acting`` 中间件复刻。

    详见模块 docstring 的契约与行为对齐说明。仅实现 ``on_acting``（其余钩子
    ``is_implemented`` 返回 False），与 ``ContextManagerMiddleware`` /
    ``ExperienceInjectionMiddleware`` 分链互不干扰。
    """

    # 镜像 v1 CoApisAgent._PLAN_TOOLS_WITH_JSON_ARGS / _PLAN_JSON_KEYS（react_agent.py:2169/2175）
    _PLAN_TOOLS_WITH_JSON_ARGS = frozenset({"create_plan", "revise_current_plan"})
    _PLAN_JSON_KEYS = ("subtask", "subtasks")
    # 循环保护阈值兜底（正常从 agent_config.running.loop_protection_threshold 读，
    # config 校验器默认 max(5, max_iters*0.6)，见 config.py:1078）
    _LOOP_THRESHOLD_FALLBACK = 5

    def __init__(self) -> None:
        # 循环保护计数（镜像 v1 self._recent_tool_calls/_consecutive_same_tool/
        # _last_acting_tool；中间件实例随 agent 生命周期存活，与 v1 同语义）
        self._consecutive_same_tool: int = 0
        self._last_acting_tool: str = ""

    def is_implemented(self, hook: str) -> bool:  # noqa: D102
        return hook == "on_acting"

    # ── 主钩子 ──────────────────────────────────────────────────────────
    async def on_acting(self, agent: Any, input_kwargs: dict, next_handler: Any):
        tool_call = input_kwargs.get("tool_call")
        tool_name = _tool_name(tool_call)

        # 1) JSON 参修复（create_plan/revise_current_plan 的 subtask 双重编码）
        tool_call = self._fix_stringified_json_args(tool_call)

        # 2) Policy 引擎闸（当前休眠：_policy_engine 恒 None，与 v1 一致）
        denied = self._policy_gate(agent, tool_name)
        if denied is not None:
            yield _error_response(denied)
            return

        # 2.5) 每轮调用预算闸（默认关：预算 0 只计数不拦）——compat
        # tool_guard_mixin:752 对位；命中即不执行工具、转文本汇报。
        # compat 复用 auto_denied 的 i18n/markdown UI 链；这里直接用简短
        # 提示（该旋钮默认关，不值得为它搬整套 UI 链）。
        if _nld.check_round_budget(agent, tool_name):
            logger.warning(
                "loop-gate: round call budget exhausted tool=%s", tool_name,
            )
            yield _error_response(
                "[循环闸] 本轮工具调用预算已耗尽，请停止调用工具，"
                "用文字向用户汇报当前进展与卡点。",
            )
            return

        # 3) 计划工具闸（check_plan_tool_gate）
        gate_err = self._plan_gate(agent, tool_name)
        if gate_err:
            yield _error_response(gate_err)
            return

        # 4) finish_plan(done) 交付新鲜度闸（P0-2）
        freshness = await self._delivery_gate(agent, tool_call, tool_name)
        if freshness:
            yield _error_response(freshness)
            return

        # 4.5) ToolCallGuard：exact-dedup / 空结果硬阻断（自 compat 轨
        # tool_guard_mixin._acting 迁入，位于循环闸之前——镜像 v1 闸序：
        # guard 短路的调用不消耗循环闸计数。exact_dedup/empty_streak/
        # session_warn 三旋钮的执行前半边，记账在 _postprocess.record_call）
        guard_msg = _nld.tool_guard_check(agent, tool_call, tool_name)
        if guard_msg is not None:
            yield ToolResponse(content=[TextBlock(text=guard_msg)], state="success")
            return

        # 4.7) Tool security gates (W2.4 phase-1, 2026-12-30 audit P0):
        # ToolCallMonitor / InputGuardEngine / UnifiedToolGuardEngine —
        # v1 ToolGuardMixin._acting parity. The native track previously
        # ran with NONE of the three (COAPIS_AGENT_NATIVE=1 has been the
        # runtime track since 2026-12-23, so the whole command-policy
        # layer was inert in production traffic).
        sec = _nsg.security_gate_check(agent, tool_call, tool_name)
        if sec is not None:
            sec_kind, sec_payload = sec
            if sec_kind == "approval":
                # W2.4 第二阶段：审批泵（v1 _acting_with_approval 对位）。
                # None = 已批准 → 落回下方正常执行链；ToolResponse =
                # 拒绝/超时 → 短路喂回模型。泵自身故障退回第一阶段
                # 硬阻断文本（fail-closed，不因泵挂掉而放行高危命令）。
                try:
                    blocked_resp = await _nap.request_approval(
                        agent, tool_call, tool_name, sec_payload,
                    )
                except Exception:  # noqa: BLE001
                    logger.warning(
                        "acting: approval pump failed, fail-closed tool=%s",
                        tool_name, exc_info=True,
                    )
                    blocked_resp = _error_response(
                        f"[策略阻断] 工具 '{tool_name}' 命中高危规则，且审批"
                        "服务暂不可用；请把命令与风险原样告知用户，由用户"
                        "本人决定。",
                    )
                if blocked_resp is not None:
                    yield blocked_resp
                    return
            else:
                yield _error_response(sec_payload)
                return

        # 5) 循环保护（连续同工具超阈值）
        loop_msg = self._loop_guard(agent, tool_name)
        if loop_msg:
            yield _error_response(loop_msg)
            return

        # 6) 幂等缓存命中
        cache = get_cache() if is_idempotent(tool_name) else None
        params = tool_use_input(tool_call)
        if cache is not None:
            try:
                cached = cache.get(tool_name, params)
            except Exception:  # noqa: BLE001
                cached = None
            if cached is not None:
                logger.debug("Cache hit for %s", tool_name)
                yield self._as_response(cached)
                return

        # 7) 低频工具按需注册（import 触发 @register_tool）
        await self._ensure_registered(tool_name)

        # 8) 运行时依赖预检 / 恢复提示
        recovery_hint = await self._dep_precheck(tool_name)
        if recovery_hint:
            yield _error_response(recovery_hint)
            return

        # 9) 放行 + 后置观测
        _t0 = _time.monotonic()
        _success = True
        _error_msg: Optional[str] = None
        _output_len = 0
        final_response: Any = None
        try:
            async for chunk in next_handler(tool_call=tool_call):
                if isinstance(chunk, ToolResponse):
                    final_response = chunk
                yield chunk
            # 后置：软失败观测 + 缓存写入 + 缓存失效 + 进度跟踪
            _output_len = self._postprocess(
                agent, tool_name, params, final_response, cache,
            )
        except Exception as exc:  # noqa: BLE001 - 单个坏工具不炸整条会话
            _success = False
            _error_msg = str(exc)[:500]
            logger.warning(
                "Tool %s execution failed: %s — returning error to agent "
                "instead of crashing", tool_name, _error_msg,
            )
            yield _error_response(f"[Tool Error] {tool_name}: {_error_msg}")
        finally:
            self._record_usage(agent, tool_name, params, _t0,
                               _success, _error_msg, _output_len)
            # revise_current_plan 变更标记（镜像 v1 react_agent.py:2495）
            if tool_name == "revise_current_plan":
                nb = getattr(agent, "plan_notebook", None)
                if nb is not None:
                    try:
                        nb._plan_just_mutated = True  # pylint: disable=protected-access
                    except Exception:  # noqa: BLE001
                        pass

    # ── 各闸层 ──────────────────────────────────────────────────────────
    def _fix_stringified_json_args(self, tool_call: Any) -> Any:
        """修复模型把 subtask/subtasks 写成 JSON 字符串的双重编码（镜像 v1
        ``CoApisAgent._fix_stringified_json_args``）。返回（可能修复后的）tool_call。

        2.x 的 ``ToolCallBlock.input`` 是 JSON 字符串，故：解析 → 修复内层字符串
        字段 → 重新序列化 → ``model_copy`` 出新块下传（不改原块）。
        """
        if _tool_name(tool_call) not in self._PLAN_TOOLS_WITH_JSON_ARGS:
            return tool_call
        inp = tool_use_input(tool_call)
        if not isinstance(inp, dict):
            return tool_call
        changed = False
        for key in self._PLAN_JSON_KEYS:
            val = inp.get(key)
            if isinstance(val, str):
                try:
                    inp[key] = json.loads(val)
                    changed = True
                except (ValueError, TypeError):
                    pass
            elif isinstance(val, list):
                for i, item in enumerate(val):
                    if isinstance(item, str):
                        try:
                            val[i] = json.loads(item)
                            changed = True
                        except (ValueError, TypeError):
                            pass
        if not changed:
            return tool_call
        fixed_json = json.dumps(inp, ensure_ascii=False)
        try:
            return tool_call.model_copy(update={"input": fixed_json})
        except Exception:  # noqa: BLE001 - model_copy 不可用时退化为原地改
            try:
                tool_call.input = fixed_json
            except Exception:  # noqa: BLE001
                pass
            return tool_call

    def _policy_gate(self, agent: Any, tool_name: str) -> Optional[str]:
        """Policy 引擎闸。忠实复刻 v1 ``if self._policy_engine is not None``。

        当前 v1/native 的 ``_policy_engine`` 均为 None（v1 ``_register_policy_rules``
        无定义）→ 本闸休眠、恒放行。实现规则注册后即自动生效。
        """
        engine = getattr(agent, "_policy_engine", None)
        if engine is None:
            return None
        toolkit = getattr(agent, "toolkit", None)
        registry = getattr(toolkit, "registry", None) or {}
        reg = registry.get(tool_name)
        if reg is None:
            return None
        cfg = getattr(agent, "_agent_config", None)
        running = getattr(cfg, "running", None)
        try:
            ctx = PolicyContext(
                registration=reg,
                user_modes=list(getattr(cfg, "modes", []) or []),
                user_skills=list(getattr(cfg, "skills", []) or []),
                features=list(getattr(cfg, "features", []) or []),
                sandbox_enabled=bool(getattr(running, "sandbox", False)),
            )
            allowed, reason = engine.evaluate(ctx)
            if not allowed:
                return f"[PolicyDenied] {reason}"
        except Exception:  # noqa: BLE001 - Policy 失败不挡动作
            logger.debug("policy gate skipped", exc_info=True)
        return None

    def _plan_gate(self, agent: Any, tool_name: str) -> Optional[str]:
        """计划工具闸（镜像 v1 ``check_plan_tool_gate(nb, tool_name)``）。"""
        nb = getattr(agent, "plan_notebook", None)
        if nb is None:
            return None
        try:
            return check_plan_tool_gate(nb, tool_name) or None
        except Exception:  # noqa: BLE001
            logger.debug("plan gate skipped", exc_info=True)
            return None

    async def _delivery_gate(self, agent: Any, tool_call: Any,
                             tool_name: str) -> Optional[str]:
        """P0-2 交付新鲜度：计划收口前校验引用交付物是否本会话产出。

        v1 轨拦 ``finish_plan(state=done)``；B5 甲 native 轨拦
        ``TaskUpdate(status=completed)``——TaskUpdate 没有 outcome 参数，
        outcome 从 metadata 合并位读（``metadata.outcome``），缺失时回退
        任务 description；校验链同一把尺子（宁漏勿误杀）。
        """
        inp = tool_use_input(tool_call)
        if not isinstance(inp, dict):
            return None
        if tool_name == "finish_plan":
            if str(inp.get("state") or "") != "done":
                return None
            outcome = str(inp.get("outcome") or "")
            finish_tool = "finish_plan"
        elif tool_name == "TaskUpdate":
            if str(inp.get("status") or "") != "completed":
                return None
            meta = inp.get("metadata")
            outcome = str((meta or {}).get("outcome") or "") if isinstance(meta, dict) else ""
            if not outcome:
                outcome = self._task_outcome_fallback(agent, inp)
            finish_tool = "TaskUpdate"
        else:
            return None
        viol = await self._verify_delivery(agent, outcome)
        if not viol:
            return None
        return (
            "交付校验未通过：outcome 引用的交付物不是本会话产出（%s）。"
            "引用历史文件不算完成交付——请继续完成真实交付（生成/写入文件后"
            "复述其路径），再调 %s。计划保持未完成。" % ("；".join(viol[:3]), finish_tool)
        )

    @staticmethod
    def _task_outcome_fallback(agent: Any, inp: dict) -> str:
        """native 轨 outcome 缺失时回退任务 description（按 task_id 查真值源）。"""
        try:
            task_id = str(inp.get("task_id") or "")
            if not task_id:
                return ""
            tasks = getattr(
                getattr(getattr(agent, "state", None), "tasks_context", None),
                "tasks", None,
            ) or []
            for t in tasks:
                if str(getattr(t, "id", "")) == task_id:
                    return str(getattr(t, "description", "") or "")
        except Exception:  # noqa: BLE001 - 回退失败按无 outcome 处理（跳过校验）
            pass
        return ""

    async def _verify_delivery(self, agent: Any, outcome: str) -> list:
        """复刻 v1 ``CoApisAgent._verify_delivery``（react_agent.py:3943）：
        cutoff=本会话最早计划创建时间；无计划/解析失败→跳过（宁漏勿误杀）。
        """
        try:
            nb = getattr(agent, "plan_notebook", None)
            cur = getattr(nb, "current_plan", None) if nb is not None else None
            if cur is None:
                return []
            from datetime import datetime as _dt

            def _created(obj: Any) -> str:
                # B5 甲：TasksPlanAdapter 的 current_plan 是 dict；
                # v1 notebook 的是 Plan 模型。两种形状都认。
                if isinstance(obj, dict):
                    return str(obj.get("created_at") or "")
                return str(getattr(obj, "created_at", "") or "")

            stamps = []
            storage = getattr(nb, "storage", None)
            if storage is not None:
                try:
                    plans = await storage.get_plans()
                    stamps += [getattr(p, "created_at", "") for p in (plans or [])]
                except Exception:  # noqa: BLE001
                    pass
            stamps.append(_created(cur))
            cuts = []
            for s in stamps:
                try:
                    cuts.append(_dt.fromisoformat(str(s).replace("Z", "+00:00")))
                except Exception:  # noqa: BLE001
                    continue
            if not cuts:
                return []
            cutoff = min(cuts)
            username = str(
                (getattr(agent, "_request_context", {}) or {}).get("username", "")
            )
            from coapis.agents.context.reference_collector import _workspace_root

            ws = _workspace_root(username)
            if ws is None:
                return []
            return _verify_delivery_freshness(outcome, ws, cutoff)
        except Exception:  # noqa: BLE001
            logger.debug("delivery freshness check skipped", exc_info=True)
            return []

    def _loop_guard(self, agent: Any, tool_name: str) -> Optional[str]:
        """循环保护：连续同工具调用超阈值即拦截（镜像 v1 react_agent.py:2320）。"""
        threshold = self._loop_threshold(agent)
        if tool_name == self._last_acting_tool:
            self._consecutive_same_tool += 1
        else:
            self._consecutive_same_tool = 1
            self._last_acting_tool = tool_name
        if self._consecutive_same_tool >= threshold:
            logger.warning(
                "Loop-level protection: %s called %d times consecutively "
                "(threshold: %d)", tool_name, self._consecutive_same_tool, threshold,
            )
            report_loop_verdict(
                "acting.loop_guard",
                action="block",
                hits=self._consecutive_same_tool,
                detail=f"{tool_name} (threshold={threshold})",
            )
            return (
                f"[循环保护] {tool_name} 已连续调用 {self._consecutive_same_tool} 次，"
                f"已触发循环保护（阈值: {threshold}）。请基于已有信息直接给出结论。"
            )
        return None

    def _loop_threshold(self, agent: Any) -> int:
        # L2 阈值归一：hub 三层链优先（loop_gate_loop_protection > 0 时），
        # 其次 running.loop_protection_threshold（兼容旧配置），最后回退逻辑。
        try:
            from coapis.agents.utils.tool_call_guard import _gate_thresholds
            _th = _gate_thresholds()
            if _th is not None and getattr(_th, "loop_protection", 0) > 0:
                return int(_th.loop_protection)
        except Exception:
            pass
        cfg = getattr(agent, "_agent_config", None)
        running = getattr(cfg, "running", None)
        threshold = getattr(running, "loop_protection_threshold", None)
        if threshold is None:
            max_iters = getattr(getattr(agent, "react_config", None), "max_iters", 15)
            threshold = max(self._LOOP_THRESHOLD_FALLBACK, int(max_iters * 0.6))
        try:
            return int(threshold)
        except (TypeError, ValueError):
            return self._LOOP_THRESHOLD_FALLBACK

    async def _ensure_registered(self, tool_name: str) -> None:
        """低频工具按需注册（B4 工作项 5 去重：委托共享实现，与 v1 同源）."""
        from coapis.agents.tools.registry import ensure_tool_registered

        ensure_tool_registered(tool_name)

    async def _dep_precheck(self, tool_name: str) -> Optional[str]:
        """运行时依赖预检（镜像 v1 ``RuntimeDependencyManager.ensure_for_tool``）：
        依赖缺失时返回恢复提示（拦截并告知模型），而非让工具执行炸掉。

        ⚠️ **修正 v1 bug**：v1 写的是 ``RuntimeDependencyManager.ensure_for_tool(
        tool_name)``——类调用，但 ``ensure_for_tool(self, tool_name)`` 是**实例方法**，
        类调用必抛 ``TypeError: missing 1 required positional argument``，被 v1 的
        try/except 吞 → **v1 的依赖预检实为死代码**（实测 2026-12-21 确认）。native 改用
        模块单例 ``_manager``（带 ``_install_cache``，与 v1 意图一致）：无依赖工具零副作用
        （实测 ok=True），仅当工具声明的必需依赖真装不上时才拦截，符合闸层设计意图。
        """
        try:
            ensure = await _dep_manager.ensure_for_tool(tool_name)
            if not ensure.ok:
                return ensure.hint
        except Exception as exc:  # noqa: BLE001
            logger.debug("Dependency pre-check skipped for %s: %s", tool_name, exc)
        return None

    # ── 后置观测 ────────────────────────────────────────────────────────
    def _postprocess(self, agent: Any, tool_name: str, params: dict,
                     final_response: Any, cache: Any) -> int:
        """放行后的观测：软失败标记、缓存写入、缓存失效、进度跟踪。返回 output_len。"""
        _output_len = 0
        try:
            _result_text = _response_text(final_response)
            _output_len = len(_result_text)
            _soft_code = _detect_soft_failure(_result_text)
            if _soft_code:
                logger.debug(
                    "Soft failure detected for %s: %s", tool_name,
                    _result_text[:200],
                )
            # 失败签名闸（compat tool_guard_mixin:587 对位）：同签名
            # 连败达阈值 → 诊断提示注入上下文；advisor 处方随 W2.4
            # 接线（见 native_loop_detection.observe_tool_failure）。
            _nld.observe_tool_failure(agent, tool_name, _result_text)
            # 幂等工具写缓存
            if cache is not None and final_response is not None:
                try:
                    cache.put(tool_name, params, final_response)
                except Exception:  # noqa: BLE001
                    pass
            # 文件变更类工具使读缓存失效
            if tool_name in ("write_file", "edit_file"):
                try:
                    c = get_cache()
                    c.invalidate("read_file")
                    c.invalidate("grep_search")
                    c.invalidate("glob_search")
                    logger.debug("Cache invalidated after %s", tool_name)
                except Exception:  # noqa: BLE001
                    pass
            # ProgressTracker（native 当前未装配，hasattr 忠实转发）
            tracker = getattr(agent, "_progress_tracker", None)
            if tracker is not None:
                try:
                    tracker.record(tool_name, params, final_response)
                except Exception:  # noqa: BLE001
                    pass
            # ToolCallGuard 记账 + ReasoningLoopDetector 进展信号
            # （自 compat 轨 tool_guard_mixin._acting 后置段迁入）
            _nld.record_call(agent, tool_name, params, _result_text)
        except Exception:  # noqa: BLE001 - 观测绝不影响执行
            logger.debug("acting postprocess skipped", exc_info=True)
        return _output_len

    def _record_usage(self, agent: Any, tool_name: str, params: dict,
                      _t0: float, _success: bool, _error_msg: Optional[str],
                      _output_len: int) -> None:
        """用量台账（镜像 v1 finally 块 react_agent.py:2468）。绝不破坏执行。"""
        try:
            ctx = getattr(agent, "_request_context", None) or {}
            _dur_ms = (_time.monotonic() - _t0) * 1000
            record_tool_call(
                tool_name=tool_name,
                params=params,
                duration_ms=_dur_ms,
                success=_success,
                error=_error_msg,
                user=ctx.get("username", "unknown"),
                agent=ctx.get("agent_id", "default"),
                output_len=_output_len,
            )
        except Exception:  # noqa: BLE001
            pass  # Never let tracking break tool execution

    @staticmethod
    def _as_response(cached: Any) -> ToolResponse:
        """把缓存值转成 ToolResponse 下发。缓存里存的已是 ToolResponse 则直接用；
        若是 dict（v1 格式残留）则尽力转换；否则包成文本。
        """
        if isinstance(cached, ToolResponse):
            return cached
        if isinstance(cached, dict):
            content = cached.get("content")
            if isinstance(content, list):
                blocks = []
                for b in content:
                    if isinstance(b, dict) and b.get("type") == "text":
                        blocks.append(TextBlock(text=str(b.get("text", ""))))
                    elif isinstance(b, TextBlock):
                        blocks.append(b)
                if blocks:
                    return ToolResponse(content=blocks, state="success")
            return _error_response(json.dumps(cached, ensure_ascii=False)[:2000])
        return ToolResponse(content=[TextBlock(text=str(cached))], state="success")