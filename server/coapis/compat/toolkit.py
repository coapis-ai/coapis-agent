"""agentscope 2.x Toolkit 兼容层.

2.x 把 ``Toolkit.register_tool_function`` / ``create_tool_group`` /
``reset_equipped_tools`` / agent skill API 全部换掉了。这里保留 v1 的
公开语义，并把原生 ``Toolkit`` 作为基类，保证现有类型注解和 ``isinstance``
仍能成立。
"""
from __future__ import annotations

import asyncio
import inspect
from copy import deepcopy
import json
import os
from dataclasses import dataclass, field
from typing import Any, Callable, get_args, get_origin, get_type_hints

from .agentscope_v2 import V2
from .native_blocks import to_native_content

__all__ = ["CompatToolkit", "install_toolkit_compat"]


def _drop_unserializable_defaults(node: Any) -> Any:
    """递归丢掉无法 JSON 序列化的参数默认值。

    产品里用哨兵表示"必填", 例如 ``query: str = _REQUIRED``(``object()``)。
    v1 的 schema 由 pydantic 生成, 它会自动排除这类 default(并打 UserWarning);
    内迁的 docstring 解析版不会, 结果就是 ``json.dumps(schemas)`` 直接炸。
    这里对齐 v1 的净效果: 只删 default 键, 类型与描述照旧保留。

    必须递归 —— 2.x 送来的 schema 里 default 可能藏在任意深度
    (顶层 properties / parameters.properties / items / anyOf ...)。
    """
    if isinstance(node, dict):
        for key in list(node.keys()):
            if key == "default":
                try:
                    json.dumps(node[key])
                except (TypeError, ValueError):
                    del node[key]
                continue
            _drop_unserializable_defaults(node[key])
    elif isinstance(node, list):
        for item in node:
            _drop_unserializable_defaults(item)
    return node


def _flat_v1_schema(schema: dict, tool_name: str = "") -> dict:
    """把 schema 归一成 v1 的 ``{"name","description","parameters"}`` 形态。

    2.x 的 MCP/工具 schema 可能已经是 ``{"type":"function","function":{...}}``
    这种 OpenAI 包装形态; 直接 ``**schema`` 展开后顶层就没有 ``parameters``,
    下游按 v1 方式读 ``schema["function"]["parameters"]`` 会 KeyError。
    顺手给缺 parameters 的工具补空对象 schema, 免得调用方各自兜底。
    """
    if not isinstance(schema, dict):
        return {
            "name": tool_name,
            "description": "",
            "parameters": {"type": "object", "properties": {}},
        }
    inner = schema.get("function")
    if isinstance(inner, dict):
        merged = {k: v for k, v in schema.items() if k not in ("type", "function")}
        merged.update(inner)
        schema = merged
    # name 缺失时用注册名兜底。不能兜成空串: 模型侧靠 name 认工具, 兜成空串
    # 会让所有工具的 schema 名字塌成一个空字符串。
    schema.setdefault("name", tool_name)
    schema.setdefault("description", "")
    if not isinstance(schema.get("parameters"), dict):
        schema["parameters"] = {"type": "object", "properties": {}}

    # 第三类形态: 2.x 可能直接给一份"顶层就是 JSON Schema"的描述
    # ({name, type, properties, required, parameters:{...空}})。v1 的读法是
    # schema["parameters"]["properties"], 顶层那份对它不存在 —— 模型会看到
    # 一个参数列表为空的工具, 等于没告诉它怎么调用。把顶层那份提升进
    # parameters, 并清掉顶层冗余键。
    if isinstance(schema.get("properties"), dict):
        parameters = schema["parameters"]
        if not parameters.get("properties"):
            parameters["properties"] = schema.pop("properties")
        if not parameters.get("required") and schema.get("required"):
            parameters["required"] = schema["required"]
        schema.pop("required", None)
        schema.pop("type", None)

    return _drop_unserializable_defaults(schema)


def _shortuuid5() -> str:
    """同名工具改名时用的 5 位后缀。

    v1 用 ``shortuuid.uuid()[:5]``; 这里同款, 拿不到 shortuuid 时退化成
    uuid4 的十六进制前 5 位 —— 后缀只要短且足够避免碰撞, 不参与语义。
    """
    try:
        import shortuuid

        return shortuuid.uuid()[:5]
    except ImportError:  # pragma: no cover - 依赖缺失时的兜底
        import uuid

        return uuid.uuid4().hex[:5]


@dataclass
class ToolGroup:
    name: str
    description: str = ""
    tools: set[str] = field(default_factory=set)
    notes: str = ""
    active: bool = True


@dataclass
class AgentSkill:
    name: str
    description: str
    dir: str


@dataclass
class RegisteredToolFunction:
    tool_func: Callable
    original_func: Callable
    group: str = "basic"
    extended_json_schema: dict[str, Any] | None = None
    postprocess_func: Callable | None = None
    source: str = "function"
    mcp_name: str | None = None


_BASIC_TYPE = {
    str: "string",
    int: "integer",
    float: "number",
    bool: "boolean",
    dict: "object",
    list: "array",
    Any: "string",
}


def _type_schema(annotation: Any) -> dict[str, Any]:
    if annotation is inspect.Parameter.empty:
        return {"type": "string"}
    if annotation is None or annotation is type(None):
        return {"type": "string", "nullable": True}
    if annotation in _BASIC_TYPE:
        return {"type": _BASIC_TYPE[annotation]}

    origin = get_origin(annotation)
    if origin in (list, tuple, set, frozenset):
        args = get_args(annotation)
        return {
            "type": "array",
            "items": _type_schema(args[0]) if args else {"type": "string"},
        }
    if origin is dict:
        args = get_args(annotation)
        return {
            "type": "object",
            "additionalProperties": (
                _type_schema(args[1]) if len(args) > 1 else {"type": "string"}
            ),
        }
    if origin is type(Any):
        return {"type": "string"}

    args = [arg for arg in get_args(annotation) if arg is not type(None)]
    if args and len(args) == 1:
        schema = _type_schema(args[0])
        schema["nullable"] = True
        return schema
    if args:
        return {"anyOf": [_type_schema(arg) for arg in args]}
    return {"type": "string"}


def _parse_return_doc(doc: str) -> tuple[str, dict[str, str]]:
    if not doc:
        return "", {}
    lines = doc.splitlines()
    desc_lines = []
    for line in lines:
        stripped = line.strip()
        if stripped.startswith(("Args:", "Parameters:", "Returns:", "Raises:")):
            break
        desc_lines.append(stripped)
    return " ".join(desc_lines).strip(), {}


def _create_json_schema(
    func: Callable,
    preset_kwargs: dict[str, Any] | None = None,
) -> dict[str, Any]:
    preset_kwargs = preset_kwargs or {}
    hints = get_type_hints(func)
    signature = inspect.signature(func)
    description, _ = _parse_return_doc(inspect.getdoc(func) or "")
    properties: dict[str, Any] = {}
    required: list[str] = []

    for name, param in signature.parameters.items():
        if name in preset_kwargs or param.kind in (
            inspect.Parameter.VAR_POSITIONAL,
            inspect.Parameter.VAR_KEYWORD,
        ):
            continue
        schema = _type_schema(hints.get(name, param.annotation))
        if param.default is not inspect.Parameter.empty:
            schema["default"] = param.default
        else:
            required.append(name)
        properties[name] = schema

    result: dict[str, Any] = {
        "type": "object",
        "properties": properties,
        "required": required,
    }
    if description:
        result["description"] = description
    return result


def _wrap_sync_function(
    func: Callable,
    post_process: Callable | None,
) -> Callable:
    async def wrapper(**kwargs: Any):
        result = func(**kwargs)
        if post_process is None:
            return result
        return post_process(result)

    wrapper.__name__ = getattr(func, "__name__", "tool")
    return wrapper


def _wrap_async_function(
    func: Callable,
    post_process: Callable | None,
) -> Callable:
    async def wrapper(**kwargs: Any):
        result = await func(**kwargs)
        if post_process is None:
            return result
        return post_process(result)

    wrapper.__name__ = getattr(func, "__name__", "tool")
    return wrapper


def _wrap_generator_function(
    func: Callable,
    post_process: Callable | None,
) -> Callable:
    async def wrapper(**kwargs: Any):
        async for chunk in func(**kwargs):
            yield chunk
        if post_process is not None:
            yield post_process(None)

    wrapper.__name__ = getattr(func, "__name__", "tool")
    return wrapper


def _wrap_async_generator_function(
    func: Callable,
    post_process: Callable | None,
) -> Callable:
    async def wrapper(**kwargs: Any):
        async for chunk in func(**kwargs):
            yield chunk
        if post_process is not None:
            yield post_process(None)

    wrapper.__name__ = getattr(func, "__name__", "tool")
    return wrapper


def _wrap_tool_function(
    func: Callable,
    post_process: Callable | None,
) -> Callable:
    if inspect.isasyncgenfunction(func):
        return _wrap_async_generator_function(func, post_process)
    if inspect.iscoroutinefunction(func):
        return _wrap_async_function(func, post_process)
    if inspect.isgeneratorfunction(func):
        return _wrap_generator_function(func, post_process)
    return _wrap_sync_function(func, post_process)


def _parse_frontmatter(markdown: str) -> dict | None:
    if not markdown.startswith("---"):
        return None
    try:
        end = markdown.index("---", 3)
        payload = markdown[3:end].strip()
        import yaml

        value = yaml.safe_load(payload)
    except (ValueError, Exception):
        return None
    return value if isinstance(value, dict) else None


class CompatToolChunk:
    """v1 形状的工具流式 chunk。

    2.x 把 v1 的 ``Toolkit.call_tool_function`` 整个删了，换成
    ``call_tool(tool_call, state)``；而 v1 内圈
    （``_v1_impl/v1_react_agent.py``）仍然按 v1 约定消费：``await
    call_tool_function(...)`` 拿异步生成器，逐块读 ``content`` /
    ``is_last`` / ``is_interrupted`` / ``metadata``。本类就是这层形状适配，
    不改动 2.x 的原生类型。
    """

    __slots__ = ("content", "metadata", "is_last", "is_interrupted")

    def __init__(self, content, metadata=None, is_last=False, is_interrupted=False):
        self.content = content
        self.metadata = metadata
        self.is_last = is_last
        self.is_interrupted = is_interrupted

    def __repr__(self):
        return "CompatToolChunk(is_last=%s blocks=%d)" % (
            self.is_last,
            len(self.content or []),
        )


def _tool_result_blocks(payload):
    """工具返回值 → 原生内容块列表（str / dict / list / ToolResponse 都接）。"""
    body = getattr(payload, "content", payload)
    if body is None:
        body = ""
    native = to_native_content(body)
    return native if isinstance(native, list) else [native]


def _tool_result_metadata(payload, fallback):
    """工具返回值上的 metadata；没有则沿用上一次的。"""
    meta = getattr(payload, "metadata", None)
    return fallback if meta is None else meta


def _read_tool_call(tool_call):
    """从 ToolUseBlock(dict) 或 2.x 的 block 里取出 ``(name, input)``。"""
    if isinstance(tool_call, dict):
        return tool_call.get("name"), tool_call.get("input", {})
    return getattr(tool_call, "name", None), getattr(tool_call, "input", {})


def _parse_tool_input(raw):
    """工具入参：dict 直接用，JSON 字符串解析，其余按空参数处理。"""
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
        except Exception:  # noqa: BLE001 - 非 JSON 入参按空处理
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _read_call_tool_args(args, kwargs):
    """同时接住 v1 ``call_tool(name, tool_input)`` 和 2.x ``call_tool(block, state)``。"""
    if args and isinstance(args[0], str):
        raw_input = kwargs.get("tool_input")
        if raw_input is None and len(args) > 1:
            raw_input = args[1]
        return {"name": args[0], "input": raw_input or {}}, None
    tool_call = args[0] if args else (kwargs.get("tool_call") or kwargs.get("tool_use"))
    state = args[1] if len(args) > 1 else kwargs.get("state")
    return tool_call, state
class _BaseCompatToolkit:
    """v1 Toolkit 的最小可运行实现。"""

    def __init__(
        self,
        agent_skill_instruction: str | None = None,
        agent_skill_template: str | None = None,
    ) -> None:
        self.tools: dict[str, RegisteredToolFunction] = {}
        self.groups: dict[str, ToolGroup] = {
            "basic": ToolGroup(
                name="basic",
                description="Basic tools that are always available.",
                active=True,
            ),
        }
        # v1 的 AgentSkill 是 TypedDict，因此 skills 的值必须是 dict（业务侧与测试都按 skills[name]["description"] 取值）。
        self.skills: dict[str, dict[str, str]] = {}
        self.agent_skill_instruction = (
            agent_skill_instruction
            or """# Agent Skills
The agent skills are a collection of folds of instructions, scripts, and \
resources that you can load to perform better at a specific task. This \
section will automatically update as you install or update skills.
"""
        )
        self.agent_skill_template = (
            agent_skill_template
            or """## {name}
{name}: {description}
Usage: {dir}/SKILL.md
"""
        )
        self._post_only: set[str] = set()
        self._reserved: set[str] = set()
        # list 语义（2026-12-24 修复）：B3 收口时误写成 dict，而本文件全部
        # 消费方（.clear()/.append()/列表推导重赋值）都是 list 语义 →
        # register_mcp_client 最后一行必炸 AttributeError，MCP 工具静默入册失败。
        self._mcp_clients: list[Any] = []
        self._skill_related_tools: set[str] = set()
        self._meta_tool: Any = None
        self._tool_reference: dict[str, dict[str, Any]] = {}
        self._builtin_skill_root: dict[str, str] = {}

    def _validate_group(self, group_name: str) -> None:
        if group_name not in self.groups:
            raise ValueError(f"Tool group '{group_name}' not found.")

    def create_tool_group(
        self,
        group_name: str,
        description: str,
        active: bool = False,
        notes: str = "",
    ) -> None:
        if group_name in self.groups:
            raise ValueError(f"Tool group '{group_name}' already exists.")
        self.groups[group_name] = ToolGroup(
            name=group_name,
            description=description,
            notes=notes,
            active=active,
        )

    def register_tool_group(
        self,
        group_name: str,
        description: str,
        active: bool = False,
        notes: str = "",
    ) -> None:
        if group_name in self.groups:
            self.update_tool_groups([group_name], active)
            return
        self.create_tool_group(group_name, description, active, notes)

    def update_tool_groups(
        self,
        group_names: list[str],
        active: bool,
    ) -> None:
        self._update_tool_groups_state(group_names, active)

    def _update_tool_groups_state(
        self,
        group_names: list[str],
        active: bool,
    ) -> None:
        for name in group_names:
            self._validate_group(name)
            self.groups[name].active = active

    def remove_tool_function(
        self,
        tool_name: str,
        allow_not_exist: bool = True,
    ) -> None:
        """移除注册的工具；默认容忍"名字不存在"。

        v1 (agentscope 1.0.21) 的签名是
        ``remove_tool_function(tool_name, allow_not_exist=True)``，缺名字时
        静默 ``pop`` 返回。v1 的 ReActAgent 在无结构化输出分支里会**无条件**
        调用它收尾（``_v1_impl/v1_react_agent.py`` 里 remove finish_function）；
        若这里改成抛错，一轮正常聊天会直接崩成空气泡。因此语义必须与 v1 对齐，
        只有显式 ``allow_not_exist=False`` 才抛 ``ValueError``。
        """
        registered = self.tools.pop(tool_name, None)
        if registered is None:
            if not allow_not_exist:
                raise ValueError(f"Tool function '{tool_name}' not found.")
            return
        group = self.groups.get(registered.group)
        if group is not None:
            group.tools.discard(tool_name)
        self._post_only.discard(tool_name)
        self._reserved.discard(tool_name)

    def remove_tool(
        self,
        tool_name: str,
        allow_not_exist: bool = True,
    ) -> None:
        self.remove_tool_function(tool_name, allow_not_exist=allow_not_exist)

    def register_tool_function(
        self,
        tool_func: Callable,
        group_name: str = "basic",
        preset_kwargs: dict[str, Any] | None = None,
        func_description: str | None = None,
        post_process_func: Callable | None = None,
        namesake_strategy: str = "overwrite",
        post_only: bool = False,
        json_schema: dict[str, Any] | None = None,
        extended_json_schema: dict[str, Any] | None = None,
        func_name: str | None = None,
        postprocess_func: Any = None,
        include_long_description: bool = True,
        include_var_positional: bool = False,
        include_var_keyword: bool = False,
        async_execution: bool = False,
    ) -> None:
        self._validate_group(group_name)
        func_obj = getattr(tool_func, "__wrapped__", tool_func)
        if post_process_func is None and postprocess_func is not None:
            post_process_func = postprocess_func
        tool_name = func_name or getattr(func_obj, "__name__", "tool")
        if namesake_strategy not in {"overwrite", "skip", "error", "rename"}:
            raise ValueError(f"Invalid namesake_strategy: {namesake_strategy}")

        if tool_name in self.tools:
            if namesake_strategy == "skip":
                return
            if namesake_strategy == "error":
                raise ValueError(f"Tool function '{tool_name}' already exists.")
            if namesake_strategy == "rename":
                # 对齐 v1 (agentscope 1.0.21 _toolkit.py:497-503): 同名时加 5 位
                # 随机后缀直到不冲突, 最多 100 次。v1 还会同步改函数对象的
                # __name__, 这里照做 —— 否则同一函数再注册两次时, 由函数名推导的
                # schema/日志会指着旧名。
                renamed = False
                for _ in range(100):
                    candidate = f"{tool_name}_{_shortuuid5()}"
                    if candidate not in self.tools:
                        try:
                            func_obj.__name__ = candidate
                        except (AttributeError, TypeError):
                            pass
                        tool_name = candidate
                        renamed = True
                        break
                if not renamed:
                    raise RuntimeError(
                        f"Failed to rename tool function '{tool_name}' "
                        "after 100 attempts."
                    )
            else:
                self.remove_tool_function(tool_name)

        schema = json_schema or extended_json_schema
        if schema is None:
            schema = _create_json_schema(tool_func, preset_kwargs or {})
        if func_description:
            schema["description"] = func_description
        # 摊平成 v1 形态再入库: 2.x 的 MCP/工具 schema 可能已带 OpenAI 包装,
        # 直接展开会让 get_json_schemas() 的顶层缺 parameters。复制一份再改,
        # 不污染调用方传进来的 dict。
        schema = _flat_v1_schema(dict(schema), tool_name)

        if post_only:
            wrapped = _wrap_tool_function(tool_func, None)
            registered = RegisteredToolFunction(
                tool_func=wrapped,
                original_func=func_obj,
                group=group_name,
                extended_json_schema=schema,
            )
            self.tools[tool_name] = registered
            self.groups[group_name].tools.add(tool_name)
            self._post_only.add(tool_name)
            return

        wrapped = _wrap_tool_function(tool_func, post_process_func)
        registered = RegisteredToolFunction(
            tool_func=wrapped,
            original_func=func_obj,
            group=group_name,
            extended_json_schema=schema,
            postprocess_func=post_process_func,
        )
        self.tools[tool_name] = registered
        self.groups[group_name].tools.add(tool_name)

    def register_tool(self, *args: Any, **kwargs: Any) -> None:
        self.register_tool_function(*args, **kwargs)

    def _sync_meta_tool_catalog(self) -> None:
        """把当前可开关的组写进 reset_equipped_tools 的参数表。

        对齐 v1 (agentscope 1.0.21 _toolkit.py:596-613): 每次取 schema 都按
        ``self.groups`` 重建 meta 工具的参数。不做这件事的话, 模型只看到注册
        那一刻的组, 之后 create_tool_group 出来的 search/shell 等组对它不存在,
        reset_equipped_tools 就成了摆设。
        """
        meta = self.tools.get("reset_equipped_tools")
        if meta is None:
            return
        schema = meta.extended_json_schema
        if not isinstance(schema, dict):
            return
        parameters = schema.setdefault("parameters", {})
        properties = parameters.setdefault("properties", {})
        if not isinstance(properties, dict):
            properties = {}
            parameters["properties"] = properties

        wanted = {
            name: group
            for name, group in self.groups.items()
            if name != "basic"
        }
        # 先清掉已经不存在的组, 再写入当前描述(组可能被重建过)。
        for stale in [k for k in properties if k not in wanted]:
            del properties[stale]
        for name, group in wanted.items():
            properties[name] = {
                "type": "boolean",
                "default": False,
                "description": getattr(group, "description", "") or "",
            }

    def get_json_schemas(self) -> list[dict[str, Any]]:
        self._sync_meta_tool_catalog()
        schemas: list[dict[str, Any]] = []
        seen: set[str] = set()
        for group in self.groups.values():
            if not group.active:
                continue
            for name, registered in self.tools.items():
                if registered.group != group.name or name in seen:
                    continue
                if name in self._post_only:
                    continue
                seen.add(name)
                schemas.append(
                    {
                        "type": "function",
                        "function": {
                            "name": name,
                            **registered.extended_json_schema,
                        },
                    },
                )
        return schemas

    def get_tool_schemas(self, groups: list[str] | None = None) -> list:
        return self.get_json_schemas()

    async def call_tool(self, *args: Any, **kwargs: Any):
        """v1 入口：执行工具并返回最终结果。

        两种调用形态都接住：v1 的 ``call_tool(name, tool_input)``，以及 2.x
        的 ``call_tool(tool_call_block, state)``。``state`` 收下不用——工具可
        用性由 v1 的 ``self.tools`` 注册表决定，不依赖 2.x 的 ToolGroup 激活
        模型。真正的执行在 ``_iter_tool_chunks``。
        """
        tool_call, state = _read_call_tool_args(args, kwargs)
        final = None
        async for chunk in self._iter_tool_chunks(tool_call, state):
            final = chunk
        return final

    async def _iter_tool_chunks(self, tool_call, state=None):
        """执行一次工具调用，按 v1 流式约定产出 chunk。

        v1 的约定是：每块都带**累积**到现在的 ``content``，最后一块
        ``is_last=True``；工具抛异常时不吞，原样上抛给 v1 内圈，由
        ``ToolGuardMixin._acting`` 统一转成错误工具结果（保留它更丰富的
        台账与安全语义）。
        """
        name, raw_input = _read_tool_call(tool_call)
        registered = self.tools.get(name)
        if registered is None:
            yield CompatToolChunk(
                content=_tool_result_blocks(
                    {"type": "text", "text": "Tool '%s' not found in registry." % name},
                ),
                is_last=True,
            )
            return

        tool_input = _parse_tool_input(raw_input)
        accumulated: list = []
        metadata: Any = None
        result = registered.tool_func(**tool_input)
        if inspect.isasyncgen(result):
            async for piece in result:
                accumulated.extend(_tool_result_blocks(piece))
                metadata = _tool_result_metadata(piece, metadata)
                yield CompatToolChunk(content=list(accumulated), metadata=metadata)
            if not accumulated:
                accumulated = _tool_result_blocks("")
        else:
            if inspect.iscoroutine(result):
                result = await result
            accumulated = _tool_result_blocks(result)
            metadata = _tool_result_metadata(result, metadata)

        yield CompatToolChunk(content=accumulated, metadata=metadata, is_last=True)
    def register_agent_skill(self, skill_dir: str) -> None:
        abs_dir = os.path.abspath(skill_dir)
        if not os.path.exists(abs_dir) or not os.path.isdir(abs_dir):
            raise ValueError("skill_dir is not a valid directory")
        if abs_dir in {skill["dir"] for skill in self.skills.values()}:
            return
        skill_md = os.path.join(abs_dir, "SKILL.md")
        if not os.path.exists(skill_md):
            raise ValueError("No SKILL.md file found in the skill_dir")
        with open(skill_md, encoding="utf-8") as f:
            frontmatter = _parse_frontmatter(f.read())
        if not frontmatter:
            raise ValueError("Invalid SKILL.md frontmatter format")
        name = frontmatter.get("name")
        description = frontmatter.get("description")
        if not isinstance(name, str) or not isinstance(description, str):
            raise ValueError("SKILL.md frontmatter must contain name and description")
        self.skills[name] = {
            "name": name,
            "description": description,
            "dir": abs_dir,
        }
        self._update_skill_instructions()

    def remove_agent_skill(self, name: str) -> None:
        if name not in self.skills:
            raise ValueError(f"Agent skill '{name}' not found.")
        self.skills.pop(name, None)
        self._update_skill_instructions()

    def get_agent_skill_prompt(self) -> str | None:
        """v1 同名方法：把技能清单渲染成系统提示词，无技能时返回 None。"""
        if not self.skills:
            return None
        prompt = self.agent_skill_instruction
        for skill in self.skills.values():
            prompt += self.agent_skill_template.format(**skill)
        return prompt

    def _update_skill_instructions(self) -> None:
        self._skill_prompt = self.get_agent_skill_prompt() or ""

    def reset_equipped_tools(self, **kwargs: Any):
        """Reset and equip/disable required tool groups according to users' natural
        language requests, typically in multi-turn conversations.

        When a conversation started, this tool function will be **REPLACED**
        with the instance of `FunctionCaller` in the toolkit, which will
        keep only the tool group that user requires to be activated in the
        following conversation turns.

        .. note:: Please keep your mind on the tool groups in the JSON
            format, and don't show the content of the parameter fields
            like the format example below.

            The parameters should be in JSON format like:
            {"group-1": true, "group-2": false}
        """
        from agentscope.message import TextBlock
        from agentscope.tool import ToolResponse

        if self._meta_tool is not None:
            self._meta_tool.register_tool_skill = self.register_agent_skill
            self._meta_tool.remove_tool_skill = self.remove_agent_skill
        available = {
            name: group.active
            for name, group in self.groups.items()
            if name != "essential"
        }
        if not available:
            return ToolResponse(
                content=[
                    TextBlock(
                        type="text",
                        text="No tool groups are available, so you don't need "
                        "to call this function.",
                    ),
                ],
            )
        if not kwargs:
            lines = [
                "Please specify the tool groups to activate by "
                "setting the input parameter to a dictionary. ",
            ]
            if available:
                lines.append("\nAvailable tool groups and their statuses:\n")
                for name, status in available.items():
                    group = self.groups[name]
                    lines.append(
                        f"- {name} (active={status}): {group.description}",
                    )
            return ToolResponse(
                content=[
                    TextBlock(
                        type="text",
                        text="".join(lines),
                    ),
                ],
            )

        required = set(kwargs)
        if not required.issubset(available):
            raise ValueError(
                f"Tool group(s) {required - set(available)} not found.",
            )
        # v1 (agentscope 1.0.21 reset_equipped_tools) 的语义是"重置": 先把所有
        # 组全停, 再激活 kwargs 里为 True 的那些 —— 没被提及的组必须关掉。
        # 这里原先只处理被提及的组, 导致 reset(web=True) 之后 shell 组仍然是
        # 激活状态, 模型看到的工具集越积越大。
        self._update_tool_groups_state(list(self.groups.keys()), active=False)
        for name in available:
            if name in required:
                self._update_tool_groups_state([name], bool(kwargs[name]))
        response_lines = []
        for name in available:
            if not bool(kwargs.get(name, False)):
                continue
            active = bool(kwargs[name])
            group = self.groups[name]
            tools_info = (
                "\n- ".join(group.tools) if group.tools else "None"
            )
            response_lines.append(f"\nThe tool group '{name}' is {active}")
            response_lines.append(f"- description: {group.description}")
            if group.notes:
                response_lines.append(f"- notes: {group.notes}")
            response_lines.append(f"- available tools: {tools_info}")
        text = "Now the tool groups are set as required:\n" + "\n".join(
            response_lines,
        )
        return ToolResponse(
            content=[TextBlock(type="text", text=text)],
        )

    def get_skill_instructions(self) -> str | None:
        return self.get_agent_skill_prompt()

    def remove_skills(self, skill_names: list[str]) -> None:
        for name in skill_names:
            self.skills.pop(name, None)
        self._update_skill_instructions()

    def register_tool_skill(self, skill_dir: str) -> None:
        self.register_agent_skill(skill_dir)

    def remove_tool_skill(self, name: str) -> None:
        self.remove_agent_skill(name)


    # ------------------------------------------------------------------
    # v1 表面补齐：as2 上业务侧（MCP 接入、扩展模型、会话状态）仍按 v1 契约调用
    # ------------------------------------------------------------------
    def update_tool_groups(self, group_names: str | list[str], active: bool) -> None:
        "v1 ``Toolkit.update_tool_groups``：批量激活/停用分组。"
        self._update_tool_groups_state(group_names, active)

    def remove_tool_groups(self, group_names: str | list[str]) -> None:
        "v1 ``Toolkit.remove_tool_groups``：删分组并连带删掉组内工具。"
        names = [group_names] if isinstance(group_names, str) else list(group_names)
        for name in names:
            group = self.groups.pop(name, None)
            if group is None:
                continue
            for tool_name in list(group.tools):
                self.tools.pop(tool_name, None)

    def get_activated_notes(self) -> str:
        "v1 ``Toolkit.get_activated_notes``：拼接激活分组（basic 除外）的 notes。"
        return " ".join(
            group.notes
            for group in self.groups.values()
            if group.active and group.name != "basic" and group.notes
        )

    def clear(self) -> None:
        "v1 ``Toolkit.clear``：清空工具、分组与技能。"
        self.tools.clear()
        self.groups.clear()
        self.skills.clear()
        self._tool_skills.clear()
        self._mcp_clients.clear()
        self._post_only.clear()
        self._skill_prompt = ""

    def state_dict(self) -> dict[str, Any]:
        "v1 ``Toolkit.state_dict``：只持久化分组激活态。"
        return {
            "groups": {
                name: bool(group.active) for name, group in self.groups.items()
            },
        }

    def load_state_dict(self, state: dict[str, Any], *, strict: bool = True) -> None:
        "v1 ``Toolkit.load_state_dict``：恢复分组激活态，未知分组按 strict 处理。"
        saved = dict((state or {}).get("groups") or {})
        for name, active in saved.items():
            group = self.groups.get(name)
            if group is None:
                if strict:
                    raise KeyError("unknown tool group in state dict: " + str(name))
                continue
            group.active = bool(active)

    async def call_tool_function(self, tool_call: dict) -> Any:
        """v1 入口：协程返回异步生成器，调用方 ``await`` 之后 ``async for`` 消费。"""
        return self._iter_tool_chunks(tool_call)

    def register_skill(self, skill: Any = None, **kwargs: Any) -> None:
        "v2 的方法名，参数按 v1 容错：目录路径或技能 dict 都收。"
        payload = skill
        if payload is None:
            payload = kwargs.get("skill") or kwargs
        if isinstance(payload, str):
            self.register_agent_skill(payload)
            return
        if isinstance(payload, dict):
            directory = (
                payload.get("dir") or payload.get("path") or payload.get("skill_dir")
            )
            if directory:
                self.register_agent_skill(str(directory))
                return
            name = payload.get("name")
            if not name:
                raise ValueError("register_skill: dict 里必须有 name 或 dir")
            self.skills[str(name)] = {
                "name": str(name),
                "description": str(payload.get("description") or ""),
                "dir": "",
            }
            self._update_skill_instructions()
            return
        raise TypeError("register_skill: 需要目录路径或技能 dict")

    def set_extended_model(self, func_name: str, model: Any) -> None:
        "v1 ``Toolkit.set_extended_model``：给工具参数表追加扩展模型字段。"
        if model is not None and not (
            isinstance(model, type) and issubclass(model, BaseModel)
        ):
            raise TypeError(
                "The extended model must be a pydantic BaseModel subclass.",
            )
        registered = self.tools.get(func_name)
        if registered is None:
            raise ValueError(
                "Tool function '%s' not found in the toolkit." % func_name,
            )
        if getattr(registered, "base_json_schema", None) is None:
            registered.base_json_schema = deepcopy(registered.extended_json_schema)
        if model is None:
            registered.extended_json_schema = deepcopy(registered.base_json_schema)
            return
        merged = deepcopy(registered.base_json_schema)
        extra = model.model_json_schema()
        params = merged.setdefault("parameters", {})
        props = params.setdefault("properties", {})
        props.update(extra.get("properties", {}))
        required = params.setdefault("required", [])
        for key in extra.get("required", []):
            if key not in required:
                required.append(key)
        registered.extended_json_schema = merged

    async def register_mcp_client(
        self,
        mcp_client: Any,
        group_name: str = "basic",
        enable_funcs: Any = None,
        disable_funcs: Any = None,
        preset_kwargs_mapping: Any = None,
        postprocess_func: Any = None,
        execution_timeout: float | None = None,
        namesake_strategy: str = "overwrite",
        **kwargs: Any,
    ) -> None:
        "v1 ``Toolkit.register_mcp_client``：把 MCP 客户端的工具登记进分组。"
        if group_name not in self.groups:
            self.create_tool_group(
                group_name=group_name,
                description=group_name,
                active=True,
            )
        client_name = _client_name(mcp_client)
        enabled = set(enable_funcs) if enable_funcs else None
        disabled = set(disable_funcs) if disable_funcs else set()
        for tool in await mcp_client.list_tools():
            tool_name = getattr(tool, "name", None)
            if not tool_name:
                continue
            if enabled is not None and tool_name not in enabled:
                continue
            if tool_name in disabled:
                continue
            if tool_name in self.tools and namesake_strategy == "skip":
                continue
            getter = getattr(mcp_client, "get_callable_function", None)
            if getter is not None:
                # v1 客户端能给出资实签名的可调用对象，schema 由参数内省生成
                func = await getter(
                    func_name=tool_name,
                    wrap_tool_result=True,
                    execution_timeout=execution_timeout,
                )
                schema = None
            else:
                # v2 客户端没有该方法，直接拿 MCP 的 inputSchema 显式传 schema
                func = _mcp_tool_callable(mcp_client, tool_name, execution_timeout)
                schema = {
                    "description": getattr(tool, "description", None) or tool_name,
                    "parameters": _mcp_input_schema(tool),
                }
            self.register_tool_function(
                func,
                group_name=group_name,
                func_name=tool_name,
                func_description=getattr(tool, "description", None),
                json_schema=schema,
                postprocess_func=postprocess_func,
                namesake_strategy=namesake_strategy,
            )
            registered = self.tools.get(tool_name)
            if registered is not None:
                registered.mcp_name = client_name
                registered.source = "mcp"
        if not any(_client_name(client) == client_name for client in self._mcp_clients):
            self._mcp_clients.append(mcp_client)

    async def remove_mcp_clients(self, client_names: list[str] | None = None) -> None:
        "v1 ``Toolkit.remove_mcp_clients``：按客户端名摘掉它登记的工具。"
        target = set(client_names or []) or {
            _client_name(client) for client in self._mcp_clients
        }
        for name in [
            key for key, reg in self.tools.items() if reg.mcp_name in target
        ]:
            self.remove_tool_function(name)
        self._mcp_clients = [
            client for client in self._mcp_clients if _client_name(client) not in target
        ]


def _client_name(client: Any) -> str:
    "MCP 客户端的稳定标识（v1 用 name 反查工具归属）。"
    return str(getattr(client, "name", None) or type(client).__name__)


def _mcp_input_schema(tool: Any) -> dict[str, Any]:
    "MCP 工具的入参 JSON Schema（v1 驼峰、v2 下划线两种写法都吃）。"
    raw = getattr(tool, "inputSchema", None) or getattr(tool, "input_schema", None)
    schema = dict(raw) if isinstance(raw, dict) else {}
    schema.setdefault("type", "object")
    schema.setdefault("properties", {})
    return schema


def _mcp_tool_callable(client: Any, tool_name: str, timeout: float | None) -> Any:
    "把 v2 MCP 客户端的单个工具包成 compat 能登记、能调用的函数。"

    async def _call(**arguments: Any) -> Any:
        getter = getattr(client, "get_tool", None)
        if getter is not None:
            target = getter(tool_name)
            if inspect.isawaitable(target):
                target = await target
            result = target(**arguments)
        else:
            result = client.call_tool(tool_name, arguments)
        if inspect.isawaitable(result):
            if timeout:
                result = await asyncio.wait_for(result, timeout)
            else:
                result = await result
        return result

    return _call

if V2:
    from agentscope.tool import Toolkit as _NativeToolkit

    class CompatToolkit(_NativeToolkit, _BaseCompatToolkit):
        """v1-compatible ``Toolkit`` subclass."""
        # 2.x 原生 Toolkit 自带 ``call_tool(tool_call, state)``，在 MRO 上比适配层
        # 靠前；不显式绑回的话 v1 内圈会拿到 2.x 签名并抛 TypeError（缺 state），
        # 表现为工具结果永远为空。
        call_tool = _BaseCompatToolkit.call_tool
        call_tool_function = _BaseCompatToolkit.call_tool_function


        def __init__(self, *args: Any, **kwargs: Any) -> None:
            _BaseCompatToolkit.__init__(self, *args, **kwargs)

else:  # pragma: no cover
    from agentscope.tool import Toolkit as CompatToolkit


def install_toolkit_compat() -> None:
    """Patch ``agentscope.tool.Toolkit`` in v2, leave v1 untouched."""
    if not V2:
        return
    import agentscope.tool as tool_module

    current = getattr(tool_module, "Toolkit", None)
    if current is CompatToolkit:
        return
    if hasattr(current, "register_tool_function"):
        return
    tool_module.Toolkit = CompatToolkit
