# -*- coding: utf-8 -*-
"""场景资源绑定装配（Scene Resource Binding）。

场景表此前只有 ``system_prompt`` + ``skills`` 两列被运行时消费，用户在场景里
指定"用哪个知识库、哪些工具、哪个 MCP"这件事根本没有落点，所以场景进会话后
只是换了段提示词——该查的库查不到，该优先的工具也没有优先。

本模块把绑定变成真实的会话装配，语义统一为 **优先，而非排他**：

* 绑定了几类资源，就在会话里声明几类，并自动带入可检索的内容；
* 智能体仍然可以使用未绑定的任何工具与资源（用户明确要求"不限于这些"）；
* 未绑定任何资源的场景，输出为空串，行为与改造前逐字节一致；
* 检索/装配任何一步失败都静默降级，绝不阻断会话。

真检索源（社区版可用）：``FoundationManager.search_knowledge`` —— 治理知识索引
（``foundation/knowledge_base/index.json``，由记忆投影而来）。企业版知识库插件
若可用，则由 ``runner`` 里的 ``enrich_chat_context`` 另行处理，两者不冲突。
"""
from __future__ import annotations

import asyncio
import logging
import threading
from typing import Any, Dict, Iterable, List, Optional, Tuple

logger = logging.getLogger(__name__)

# 注入预算：宁少勿多，场景资源块不能把用户问题挤出去
MAX_KB_HITS = 6
MAX_SNIPPET_CHARS = 520
MAX_LISTED = 12


def _clean(names: Optional[Iterable[Any]]) -> List[str]:
    """去空、去重、保序。"""
    out: List[str] = []
    for raw in names or []:
        text = str(raw or "").strip()
        if text and text not in out:
            out.append(text)
    return out


def _snippet(text: str) -> str:
    body = " ".join(str(text or "").split())
    if len(body) > MAX_SNIPPET_CHARS:
        return body[:MAX_SNIPPET_CHARS] + "…"
    return body


_RUN_TIMEOUT_SECONDS = 6.0


def _run_coro_sync(coro_factory, timeout: float = _RUN_TIMEOUT_SECONDS):
    """在同步入口里安全跑一次协程（runner 已在事件循环内，不能直接 asyncio.run）。

    超时/异常一律返回 None：调用方回落到另一把检索尺子，绝不让场景装配卡住消息链路。
    """
    box: dict[str, Any] = {}

    def _worker() -> None:
        try:
            box["value"] = asyncio.run(coro_factory())
        except Exception as exc:  # noqa: BLE001 - 检索失败要静默降级
            box["error"] = exc

    thread = threading.Thread(target=_worker, name="scene-kb-search", daemon=True)
    thread.start()
    thread.join(timeout)
    if thread.is_alive():
        logger.warning("[Scene-Resources] 知识库检索超过 %.0fs，本轮跳过", timeout)
        return None
    if "error" in box:
        logger.debug("[Scene-Resources] 知识库检索失败: %s", box["error"])
        return None
    return box.get("value")


def _registry_kb_hits(query: str, kb_names: list[str], limit: int) -> list[dict[str, Any]]:
    """走一次统一资源消费面（``agents/resources/registry.search(scope="kb")``）。

    那一面已经接好语义检索器：企业版注入向量检索，社区版回落到投影文件的
    bigram 打分。场景不再自己造第二把检索尺子；取不到就返回空让调用方回落。
    """
    if not query:
        return []

    async def _factory():
        from coapis.agents.resources import registry

        return await registry.search("kb", query, limit=limit)

    raw = _run_coro_sync(_factory)
    if not raw:
        return []
    out: list[dict[str, Any]] = []
    for hit in raw:
        if isinstance(hit, dict):
            name = str(hit.get("title") or hit.get("ref") or "")
            body = str(hit.get("snippet") or "")
        else:
            name = str(getattr(getattr(hit, "meta", None), "title", "") or "")
            body = str(getattr(hit, "snippet", "") or "")
        body = body.strip()
        if not body:
            continue
        out.append({
            "id": name,
            "name": name,
            "content": _snippet(body),
            "source": "kb",
        })
    return order_by_binding(out, kb_names, key="name")[:limit]


def retrieve_bound_knowledge(
    query: str,
    kb_names: list[str],
    limit: int = MAX_KB_HITS,
    *,
    manager: Any = None,
    workspace_id: str = "",
) -> list[dict[str, Any]]:
    """取"场景绑定的知识库"里与本轮问题相关的内容。

    真尺子：先走统一资源 kb 面（语义检索器在位时即真检索），拿不到内容才回落到
    治理知识索引 ``FoundationManager.search_knowledge``。任一面异常都返回空列表 ——
    决策模型不可用那条铁律同样适用于知识库：绑定失效不能拖垮消息链路。

    传 ``manager`` 即只用那一把尺子（测试与单面调用用）。
    """
    kb = _clean(kb_names)
    if not kb or not (query or "").strip():
        return []
    if manager is None:
        hits = _registry_kb_hits(query, kb, limit)
        if hits:
            return hits
    if manager is None:
        try:
            from coapis.foundation.foundation_manager import get_foundation_manager

            manager = get_foundation_manager()
        except Exception as exc:
            logger.debug("[Scene-Resources] 知识库检索器不可用: %s", exc)
            return []
    if manager is None or not hasattr(manager, "search_knowledge"):
        return []
    try:
        rows = manager.search_knowledge(
            query, category=kb[0], limit=max(1, min(limit, 50)))
    except Exception as exc:
        logger.warning("[Scene-Resources] 知识库检索失败（已跳过）: %s", exc)
        return []
    hits: list[dict[str, Any]] = []
    for row in rows or []:
        # 治理知识索引既可能回 dict，也可能回 ORM 行对象，两种都要接住
        if isinstance(row, dict):
            body = (row.get("content") or "").strip()
            rid = str(row.get("id") or "")
            title = str(row.get("title") or "")
        else:
            body = (getattr(row, "content", "") or "").strip()
            rid = str(getattr(row, "id", "") or "")
            title = str(getattr(row, "title", "") or getattr(row, "category", "") or "")
        if not body:
            continue
        hits.append({
            "id": rid,
            "name": title,
            "content": _snippet(body),
        })
        if len(hits) >= limit:
            break
    return hits


def build_scene_resource_block(
    scene_name: str,
    kb_names: List[str],
    tool_names: List[str],
    mcp_names: List[str],
    model_binding: Dict[str, str],
    kb_hits: List[Dict[str, str]],
) -> str:
    """把绑定与检索结果拼成注入系统提示的块；无绑定时返回空串。

    注意：``model`` 绑定会被记录进统计与日志，但**不会**写进提示词。
    运行时目前没有"按轮次换模型"的能力，把模型名写进提示词等于给
    智能体一个假承诺，所以宁可只记账不吹牛。
    """
    kb_names = _clean(kb_names)
    tool_names = _clean(tool_names)
    mcp_names = _clean(mcp_names)
    model_text = ""
    if isinstance(model_binding, dict):
        bits = [
            "%s=%s" % (k, v)
            for k, v in model_binding.items()
            if str(v or "").strip()
        ]
        model_text = " ".join(bits)
    if not (kb_names or tool_names or mcp_names or model_text):
        return ""

    lines: List[str] = ["<scene_resources>"]
    lines.append(
        "本会话由场景「%s」驱动。场景指定了下列资源：**优先选择它们**，"
        "但不限于它们——其它工具、技能与资源同样可用，够用就继续用。"
        % (scene_name or "未命名场景")
    )
    if kb_names:
        lines.append(
            "- 指定知识库：%s" % "、".join(kb_names[:MAX_LISTED]),
        )
        if kb_hits:
            lines.append(
                "  已按当前问题自动检索到 %d 条相关内容，回答时优先采信："
                % len(kb_hits),
            )
            for idx, hit in enumerate(kb_hits, 1):
                lines.append(
                    "  %d. [%s] %s"
                    % (idx, hit.get("source", "knowledge"), hit.get("content", "")),
                )
        else:
            lines.append(
                "  本轮自动检索未命中；需要资料时优先检索/查阅上述知识库再作答。",
            )
    if tool_names:
        lines.append(
            "- 指定工具：%s（完成任务时优先选用）"
            % "、".join(tool_names[:MAX_LISTED]),
        )
    if mcp_names:
        lines.append(
            "- 指定 MCP 服务：%s（其工具优先于同类本地工具）"
            % "、".join(mcp_names[:MAX_LISTED]),
        )
    lines.append(
        "调用工具前，先在判断里说明是否使用了上述指定资源。"
        "</scene_resources>",
    )
    return "\n".join(lines)


def assemble_scene_resources(
    query: str,
    scene_name: str,
    kb_names: Optional[Iterable[Any]],
    tool_names: Optional[Iterable[Any]],
    mcp_names: Optional[Iterable[Any]],
    model_binding: Optional[Dict[str, str]],
    workspace_id: str = "",
) -> Tuple[str, Dict[str, Any]]:
    """一次调用给出注入块与统计，供 runner 装配与日志取证。"""
    kb = _clean(kb_names)
    tools = _clean(tool_names)
    mcp = _clean(mcp_names)
    model = dict(model_binding or {}) if isinstance(model_binding, dict) else {}
    stats: Dict[str, Any] = {
        "kb": len(kb),
        "tools": len(tools),
        "mcp": len(mcp),
        "model": bool(model),
        "kb_hits": 0,
        "chars": 0,
    }
    if not (kb or tools or mcp or model):
        return "", stats
    hits = retrieve_bound_knowledge(query, kb) if kb else []
    stats["kb_hits"] = len(hits)
    block = build_scene_resource_block(
        scene_name, kb, tools, mcp, model, hits,
    )
    stats["chars"] = len(block)
    if block:
        logger.info(
            "[Scene-Resources] scene=%s kb=%d tools=%d mcp=%d model=%s "
            "kb_hits=%d chars=%d workspace=%s",
            scene_name or "-", stats["kb"], stats["tools"], stats["mcp"],
            stats["model"], stats["kb_hits"], stats["chars"], workspace_id or "-",
        )
    return block, stats


def order_by_binding(items: List[Any], names: List[str], key=None) -> List[Any]:
    """把命中的 MCP 客户端/工具排到列表前面（优先，不移除其它项）。"""
    wanted = _clean(names)
    if not wanted or not items:
        return items
    getter = key or (
        lambda it: str(
            getattr(it, "name", None)
            or getattr(it, "server_name", None)
            or getattr(it, "key", None)
            or ""
        )
    )
    def rank(item: Any) -> int:
        name = getter(item)
        for idx, target in enumerate(wanted):
            if target and (target == name or target in name):
                return idx
        return len(wanted)

    # 稳定排序：绑定项在前，其余保持原顺序
    return sorted(items, key=rank)
