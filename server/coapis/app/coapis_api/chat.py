# -*- coding: utf-8 -*-
"""聊天核心：OpenAI 兼容 ``/coapisapi/v1/chat/completions`` + ``/coapisapi/v1/usage``.

设计要点（社区版执行方案 §3，逐条对账）：
- **复用 console_chat 全链路**（TaskTracker / ChatManager / SSE / 场景注入），
  不另起 runner；open 路由预置 ``request.state.user_info`` 后直接调用。
- **场景锁定**：``biz_params.scene_id = key.scene_id``；agent_id 一律不传，
  由 console 回落到执行者自己的 ``user:{username}``——请求方无法切能力。
- **身份两模式**：模式 A = key.owner_user（缺号时 create_local_user 兜底建号）；
  模式 B（map_users）= ``user`` 字段经 external_bindings(provider=coapisapi)
  映射/建号；map_users 关闭时传 user → 400。
- **会话分治与归属**：open 会话预建 ChatSpec(channel=coapisapi,
  meta.coapis_api_key_id=key.id)；续接别人/别的 key 的会话一律 404（不泄漏存在性）。
- **context[] 唯一外部输入通道**：拼接在最后一条 user 消息前，带明确分隔符；
  system 角色消息同样并入该前缀（console input 契约无 system 语义保证）。
- **限流/配额**：每密钥滑动窗口限流（429）；token_quota_monthly 对当月
  token_usage 汇总校验（402 quota_exceeded）。
- SSE 转译：只透传 ``type=message`` 的 text 增量（reasoning 不出网），
  结束补 finish_reason=stop 与 ``[DONE]``；stream=false 聚合为单个
  chat.completion，usage 从逐轮台账（token_usage.chat_id）回查。
"""

from __future__ import annotations

import json
import logging
import re
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from fastapi import Depends, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from ...foundation.db.engine import get_session_factory
from ...foundation.db.models.external import ExternalBinding
from ...foundation.db.models.coapis_api_key import CoapisApiKey
from ...foundation.db.models.usage import TokenUsage
from ...foundation.db.models.user import AuditLog, User
from .deps import open_error, require_coapis_api_key

logger = logging.getLogger(__name__)

COAPIS_API_PROVIDER = "coapisapi"
_CONTEXT_MAX_BYTES = 32 * 1024
_USERNAME_SAFE = re.compile(r"[^A-Za-z0-9_-]+")


# ── 请求模型 ────────────────────────────────────────────────────
class ChatCompletionRequest(BaseModel):
    """OpenAI 兼容请求体（社区版子集：无 tools/functions）。"""

    model: str = Field(default="", description="可忽略；模型由场景锁定")
    messages: List[Dict[str, Any]] = Field(default_factory=list)
    stream: bool = True
    user: str = Field(default="", description="终端用户标识（map_users 模式必填）")
    session_id: str = Field(default="", description="续接会话；缺省按 key 独立建会话")
    context: List[Dict[str, Any]] = Field(
        default_factory=list, description="外部上下文（唯一外部输入通道）"
    )
    files: List[str] = Field(
        default_factory=list, description="文件引用（/coapisapi/v1/files 返回的 file_ref）"
    )


# ── 身份解析 ────────────────────────────────────────────────────
def _ensure_local_user(username: str, display_name: str) -> bool:
    from ..external_login_core import create_local_user

    return create_local_user(username, display_name, role="user")


def _user_row(username: str) -> Optional[User]:
    from ..user_store import get_user

    return get_user(username)


def _sanitize_ext_user(ext: str) -> str:
    return _USERNAME_SAFE.sub("_", ext).strip("_")[:48] or "user"


async def resolve_identity(
    key: CoapisApiKey, user_field: str
) -> Tuple[str, Dict[str, Any]]:
    """返回 (username, user_info)。模式 B 走外部身份存储协议（有 store
    时）；异常一律 4xx/5xx 显式。"""
    ext = (user_field or "").strip()
    if not key.map_users:
        if ext:
            raise open_error(
                400,
                "invalid_request",
                "This API key does not enable map_users; remove the 'user' field",
            )
        owner = (key.owner_user or "").strip()
        if not owner:
            raise open_error(
                500, "server_error", "API key has no owner_user configured"
            )
        if _user_row(owner) is None and not _ensure_local_user(
            owner, key.name or owner
        ):
            raise open_error(500, "server_error", f"Failed to provision user {owner}")
        return owner, {"username": owner, "role": "user"}

    # 模式 B：map_users 开启，user 字段必填
    if not ext:
        raise open_error(
            400, "invalid_request", "map_users API key requires the 'user' field"
        )
    store = _get_ext_store()
    if store is not None:
        return await _resolve_via_store(store, ext)
    return await _resolve_via_orm(ext)


def _get_ext_store():
    """已注入/已注册的外部身份存储，未初始化返回 None。

    与 ``external_identity._get_ext_store`` 同口径：任何异常都不允许
    拖垮身份解析——工厂未初始化时回退直查 ORM 路径。
    """
    try:
        from ...foundation.repository_factory import RepositoryFactory

        if RepositoryFactory.is_initialized():
            return RepositoryFactory.get_external_identity_store()
    except Exception:
        return None
    return None


async def _resolve_via_store(store: Any, ext: str) -> Tuple[str, Dict[str, Any]]:
    """模式 B：经存储协议解析（企业注入 store 或社区 Sqla store）。

    绑定行 ``user_id`` 双查兜底：存储契约（对齐企业 ``bind_user``）存
    **username**；本模块旧直查 ORM 路径存过 **user PK**——先按用户名查，
    miss 再按主键查。写入走 ``bind_user`` 增量 upsert（严禁 ``save_bindings``
    全量替换——会清掉其他 provider 的行）。
    """
    binding = await store.get_binding(COAPIS_API_PROVIDER, ext)
    uid = str(binding.get("user_id") or "") if binding else ""
    if uid:
        user = _user_row(uid)  # username 语义（存储契约）
        if user is None:
            factory = get_session_factory()
            with factory() as session:
                user = session.get(User, uid)  # PK 语义（旧 ORM 路径存量行）
        if user is not None:
            uname = user["username"] if isinstance(user, dict) else user.username
            return uname, {"username": uname, "role": "user"}
        # 绑定悬空（用户被删）→ 下面重建同名账号，再由 bind_user 的
        # update 分支把绑定指回新账号（自愈，不新增行）
    username = f"coapisapi_{_sanitize_ext_user(ext)}"
    if _user_row(username) is None and not _ensure_local_user(
        username, f"CoApis API {ext}"
    ):
        raise open_error(500, "server_error", f"Failed to provision user {username}")
    user = _user_row(username)
    if user is None:
        raise open_error(500, "server_error", f"Failed to load user {username}")
    # 先建号后 bind（企业 bind_user 对不存在的用户会 raise ValueError）；
    # user_id 传 username（存储契约，企业行 user_id 即调用方标识，
    # 真外键是企业的 local_user_id）。
    await store.bind_user(
        COAPIS_API_PROVIDER, ext, username, external_name=ext, source="coapisapi"
    )
    return username, {"username": username, "role": "user"}


async def _resolve_via_orm(ext: str) -> Tuple[str, Dict[str, Any]]:
    """模式 B 直查 ORM 路径（无 store 接线时）。原直查逻辑原样保留。"""
    factory = get_session_factory()
    with factory() as session:
        binding = (
            session.query(ExternalBinding)
            .filter(
                ExternalBinding.external_system == COAPIS_API_PROVIDER,
                ExternalBinding.external_user_id == ext,
            )
            .one_or_none()
        )
        if binding is not None:
            user = session.get(User, binding.user_id)
            if user is not None:
                return user.username, {"username": user.username, "role": "user"}
            # 绑定悬空（用户被删）→ 按原 external_id 重建账号并修复绑定
            username = f"coapisapi_{_sanitize_ext_user(ext)}"
        else:
            username = f"coapisapi_{_sanitize_ext_user(ext)}"
    if _user_row(username) is None and not _ensure_local_user(
        username, f"CoApis API {ext}"
    ):
        raise open_error(500, "server_error", f"Failed to provision user {username}")
    # 写入/修复绑定（增量 add，勿用 save_bindings 全量替换——会清掉其他 provider）
    user = _user_row(username)
    with factory() as session:
        exists = (
            session.query(ExternalBinding)
            .filter(
                ExternalBinding.external_system == COAPIS_API_PROVIDER,
                ExternalBinding.external_user_id == ext,
            )
            .one_or_none()
        )
        if exists is not None and user is not None:
            # 绑定悬空自愈：旧账号被删后按同名重建时，绑定行要指向新账号，
            # 否则永远悬空、每次调用都走重建路径
            _pk = user["id"] if isinstance(user, dict) else user.id
            if str(exists.user_id) != str(_pk):
                exists.user_id = str(_pk)
                session.commit()
        elif exists is None and user is not None:
            # get_user 返回 dict（_normalize_row），ORM 路径返回 User——两者都取 id
            user_pk = user["id"] if isinstance(user, dict) else user.id
            session.add(
                ExternalBinding(
                    user_id=str(user_pk),
                    external_system=COAPIS_API_PROVIDER,
                    external_user_id=ext,
                    display_name=ext,
                    created_at=time.strftime("%Y-%m-%dT%H:%M:%S"),
                )
            )
            session.commit()
    return username, {"username": username, "role": "user"}


# ── 输入归一 ────────────────────────────────────────────────────
def _message_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                parts.append(str(item.get("text", "")))
        return "\n".join(parts)
    return ""


def _to_console_input(messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """OpenAI messages → console input 契约；校验角色与末条角色。"""
    if not messages:
        raise open_error(400, "invalid_request", "'messages' must not be empty")
    out: List[Dict[str, Any]] = []
    system_parts: List[str] = []
    for msg in messages:
        role = msg.get("role")
        text = _message_text(msg.get("content"))
        if role == "system":
            if text.strip():
                system_parts.append(text.strip())
            continue
        if role not in ("user", "assistant"):
            raise open_error(
                400, "invalid_request", f"Unsupported role: {role!r}"
            )
        if not text.strip():
            continue
        out.append({"role": role, "content": [{"type": "text", "text": text}]})
    if not out or out[-1]["role"] != "user":
        raise open_error(
            400,
            "invalid_request",
            "The last message must be role='user' with non-empty content",
        )
    if system_parts:
        _prepend_prefix(out, "\n\n".join(system_parts))
    return out


def _prepend_prefix(console_msgs: List[Dict[str, Any]], prefix: str) -> None:
    last = console_msgs[-1]
    first = last["content"][0]
    first["text"] = prefix + "\n\n" + first["text"]


def _inject_context(console_msgs: List[Dict[str, Any]], context: List[Dict[str, Any]]) -> None:
    if not context:
        return
    try:
        blob = json.dumps(context, ensure_ascii=False)
    except (TypeError, ValueError):
        raise open_error(400, "invalid_request", "'context' must be JSON-serializable")
    if len(blob.encode("utf-8")) > _CONTEXT_MAX_BYTES:
        raise open_error(
            400, "invalid_request", f"'context' exceeds {_CONTEXT_MAX_BYTES} bytes"
        )
    _prepend_prefix(
        console_msgs,
        "[外部上下文 External Context]\n" + blob + "\n[/外部上下文]",
    )


# ── 会话归属 ────────────────────────────────────────────────────
async def resolve_session(
    request: Request,
    key: CoapisApiKey,
    username: str,
    session_id: str,
) -> Tuple[str, str, bool]:
    """返回 (chat_id, session_id, is_new)。续接会话必须属于本 key，否则 404。"""
    manager = request.app.state.multi_agent_manager
    if not manager:
        raise open_error(503, "server_error", "Service temporarily unavailable")
    user_cm = manager.get_user_chat_manager(username)
    if not user_cm:
        raise open_error(503, "server_error", "Chat manager not available")

    # 场景停用闸门：/scene 会透出 disabled，但聊天/续接此前不设防
    from ..routers.scenes import get_scene_service as _get_scene_svc

    _scene_cfg = _get_scene_svc().get_scene(key.scene_id)
    if _scene_cfg is not None and getattr(_scene_cfg, "status", "active") != "active":
        raise open_error(403, "scene_disabled", f"Scene is disabled: {key.scene_id}")

    if session_id:
        # 续接按 session_id 查（manager.get_chat 只认 chat_id 主键，
        # 拿 session_id 去查永远 miss → 续接必 404，2026-12-16 审查实锤）；
        # 查不到再按 chat_id 兜底（旧契约允许直接传 chat_id，w2 测试锁过）
        found_id = await user_cm.get_chat_id_by_session(session_id, "coapisapi")
        chat = await user_cm.get_chat(found_id or session_id)
        meta = getattr(chat, "meta", None) or {} if chat is not None else {}
        if chat is None or meta.get("coapis_api_key_id") != key.id:
            # 不泄漏存在性：别人/别 key/控制台会话一律 404
            raise open_error(404, "not_found", "Session not found for this API key")
        return chat.id, session_id, False

    chat_id = uuid.uuid4().hex
    default_session = f"coapisapi:{key.id}"
    if key.map_users:
        default_session += f":{username}"

    # 场景锁定必须落 ChatSpec.scene_config 快照（runner 优先读快照，
    # meta["scene_id"] 只是向后兼容且转换中可能丢失——scenes.py:362 惯例）。
    from ..routers.scenes import get_scene_service

    snapshot = get_scene_service().build_snapshot(key.scene_id)
    if not snapshot:
        raise open_error(
            404,
            "not_found",
            f"Scene not found for this API key: {key.scene_id}",
        )

    from ..runner.models import ChatSpec

    spec = ChatSpec(
        id=chat_id,
        session_id=default_session,
        user_id=username,
        channel="coapisapi",
        name=(key.name or "CoApis API")[:20],
        scene_id=key.scene_id,
        scene_config=snapshot,
        meta={
            "coapis_api_key_id": key.id,
            "scene_id": key.scene_id,
            "scene_name": snapshot.get("name", ""),
        },
    )
    await user_cm.create_chat(spec)
    return chat_id, default_session, True


# ── 续接历史注入（open 路径专属）───────────────────────────────
def _msg_text(m: Any) -> str:
    c = getattr(m, "content", None)
    if isinstance(c, str):
        return c
    if isinstance(c, list):
        return "".join(
            str(b.get("text", ""))
            for b in c
            if isinstance(b, dict) and b.get("type") == "text"
        )
    return ""


async def load_history_for_continuation(
    username: str, chat_id: str, limit: int = 20
) -> List[Dict[str, Any]]:
    """续接会话时读取该 chat 的历史轮次（与 GET /chats/{id} 同源存储）。

    平台 runtime 不做服务端历史注入（控制台靠前端库每请求重发全量
    history）；open 路径的 session_id 承诺"续接会话"，故在此补注入。
    只取 user/assistant 的纯文本轮次，工具结果与 system 不注入。
    """
    import json as _json
    from pathlib import Path

    from ...constant import WORKSPACES_DIR

    f = Path(WORKSPACES_DIR) / username / "sessions" / f"{username}_{chat_id}.json"
    if not f.exists():
        return []
    try:
        state = _json.loads(f.read_text(encoding="utf-8"))
        memory_state = (state or {}).get("agent", {}).get("memory", {})
        if not memory_state:
            return []
        from coapis.compat import InMemoryMemory

        mem = InMemoryMemory()
        mem.load_state_dict(memory_state, strict=False)
        memories = await mem.get_memory(prepend_summary=False)
    except Exception:
        logger.warning("open api history load failed", exc_info=True)
        return []
    out: List[Dict[str, Any]] = []
    for m in list(memories)[-limit:]:
        role = getattr(m, "role", "")
        if role not in ("user", "assistant"):
            continue
        text = _msg_text(m)
        if text.strip():
            out.append({"role": role, "text": text})
    return out


# ── 配额与审计 ──────────────────────────────────────────────────
def _month_start_utc() -> datetime:
    """当月起点（UTC 带时区 datetime）。

    token_usage.created_at 在 PostgreSQL 是 timestamp with time zone，
    比较必须绑 datetime；绑裸浮点纪元会抛
    ``operator does not exist: timestamptz >= numeric``（2026-12-15 dev 实测，
    与 token_usage/db_writer.py 的绑定约定一致）。
    """
    now = datetime.now(timezone.utc)
    return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def check_monthly_quota(key: CoapisApiKey, username: str) -> None:
    """token_quota_monthly：当月（UTC）token_usage 汇总超限 → 402。"""
    quota = key.token_quota_monthly
    if not quota or quota <= 0:
        return
    factory = get_session_factory()
    with factory() as session:
        row = (
            session.query(
                TokenUsage.input_tokens, TokenUsage.output_tokens
            )
            .filter(
                TokenUsage.username == username,
                TokenUsage.created_at >= _month_start_utc(),
            )
            .all()
        )
    used = sum(int(r[0] or 0) + int(r[1] or 0) for r in row)
    if used >= quota:
        raise open_error(
            402, "quota_exceeded", f"Monthly token quota {quota} exceeded"
        )


def write_audit(
    key: CoapisApiKey,
    username: str,
    chat_id: str,
    session_id: str,
    stream: bool,
) -> None:
    # audit_logs 存在两套方言 schema（2026-12-15 dev 实测），按 bind.dialect.name
    # 分支——沿用 0031 迁移已确立的约定：
    # - PostgreSQL（企业版）：id/user_id 是 uuid、created_at 是 timestamptz。
    #   user_id 必须放 users.id 的 uuid（放用户名抛 invalid input syntax for type
    #   uuid）；created_at 必须绑 datetime（绑浮点纪元抛 DatatypeMismatch）。
    #   不能省略 created_at 靠库默认——ORM 会把未赋值列显式插 NULL 顶掉 DEFAULT。
    # - SQLite（社区独立部署）：created_at 是 REAL，绑浮点纪元。
    uid = None
    # get_user 走社区契约返回 dict（不是 ORM 对象），必须字典取值；
    # 用 getattr 取 .id 永远拿不到，审计行 user_id 会静默落空（2026-12-15 dev 实测）
    urow = _user_row(username)
    if isinstance(urow, dict) and urow.get("id"):
        uid = str(urow["id"])
    factory = get_session_factory()
    with factory() as session:
        is_sqlite = session.get_bind().dialect.name == "sqlite"
        session.add(
            AuditLog(
                user_id=uid,
                username=username,
                action="coapisapi_chat",
                resource_type="coapis_api_key",
                resource_id=key.id,
                details=json.dumps(
                    {
                        "chat_id": chat_id,
                        "session_id": session_id,
                        "stream": stream,
                        "scene_id": key.scene_id,
                    },
                    ensure_ascii=False,
                ),
                created_at=(
                    time.time() if is_sqlite else datetime.now(timezone.utc)
                ),
            )
        )
        session.commit()


# ── SSE 转译 ────────────────────────────────────────────────────
def _openai_chunk(chat_id: str, delta: Dict[str, Any], finish: Optional[str] = None) -> str:
    payload = {
        "id": f"chatcmpl-{chat_id}",
        "object": "chat.completion.chunk",
        "created": int(time.time()),
        "model": "coapis-scene",
        "choices": [
            {"index": 0, "delta": delta, "finish_reason": finish}
        ],
    }
    return "data: " + json.dumps(payload, ensure_ascii=False) + "\n\n"


async def _translate_sse(raw, chat_id: str):
    """console SSE → OpenAI chunk 流；只放行 type=message 的 text 增量。"""
    msg_type_by_id: Dict[str, str] = {}
    try:
        async for line in raw:
            text_line = line.decode("utf-8") if isinstance(line, bytes) else line
            if not text_line.startswith("data:"):
                continue
            body = text_line[len("data:"):].strip()
            if not body or body == "[DONE]":
                continue
            try:
                event = json.loads(body)
            except json.JSONDecodeError:
                continue
            obj = event.get("object")
            if obj == "message" and event.get("type") == "heartbeat":
                # wave-2 W2-1：保活帧以 SSE 注释行透传，防 nginx 300s 读超时
                # 掐断外部 API 长连接；SSE 客户端按规范忽略注释行。
                yield ": heartbeat\n\n"
                continue
            if obj == "message":
                msg_type_by_id[event.get("id")] = event.get("type") or ""
            elif obj == "content":
                if event.get("type") != "text":
                    continue
                if msg_type_by_id.get(event.get("msg_id"), "message") != "message":
                    continue  # reasoning 不出网
                delta_text = event.get("text")
                if delta_text:
                    yield _openai_chunk(chat_id, {"content": delta_text})
        yield _openai_chunk(chat_id, {}, finish="stop")
        yield "data: [DONE]\n\n"
    except Exception:
        logger.exception("open api SSE translation failed")
        yield _openai_chunk(chat_id, {}, finish="stop")
        yield "data: [DONE]\n\n"


def _query_usage(chat_id: str) -> Dict[str, int]:
    factory = get_session_factory()
    with factory() as session:
        # 只取计量列、不整行加载：token_usage.created_at ORM 声明 REAL，
        # 但企业版 PG 实列是 timestamptz——整行加载时浮点结果处理器解
        # 时间戳列抛 "Unknown PG numeric type: 1184"（2026-12-15 dev 实测）。
        # 与 check_monthly_quota 的只取 token 列写法保持同一惯例。
        rows = (
            session.query(
                TokenUsage.input_tokens,
                TokenUsage.output_tokens,
                TokenUsage.total_tokens,
                TokenUsage.cached_tokens,
            )
            .filter(TokenUsage.chat_id == chat_id)
            .all()
        )
    return {
        "prompt_tokens": sum(int(r[0] or 0) for r in rows),
        "completion_tokens": sum(int(r[1] or 0) for r in rows),
        "total_tokens": sum(int(r[2] or 0) for r in rows),
        "cached_tokens": sum(int(r[3] or 0) for r in rows),
    }


# ── 主端点 ──────────────────────────────────────────────────────
async def open_chat_completions(
    request: Request,
    payload: ChatCompletionRequest,
    key: CoapisApiKey = Depends(require_coapis_api_key),
):
    # 限流已前移至依赖 require_coapis_api_key（覆盖全部对外端点）
    username, user_info = await resolve_identity(key, payload.user)
    check_monthly_quota(key, username)

    console_msgs = _to_console_input(payload.messages)
    if payload.context:
        _inject_context(console_msgs, payload.context)
    chat_id, session_id, is_new = await resolve_session(
        request, key, username, payload.session_id
    )
    if not is_new:
        # 续接：把该会话历史轮次前插（调用方续接时只需发新消息）
        hist = await load_history_for_continuation(username, chat_id)
        if hist:
            console_msgs = [
                {
                    "role": h["role"],
                    "content": [{"type": "text", "text": h["text"]}],
                }
                for h in hist
            ] + console_msgs

    files = [str(f).strip() for f in (payload.files or []) if str(f).strip()]
    biz_params: Dict[str, Any] = {"scene_id": key.scene_id}
    if files:
        biz_params["selected_files"] = files

    # 预置身份：console_chat 内部 get_current_user / state.username 均读这里
    request.state.user_info = user_info
    request.state.username = username
    request.state.role = user_info.get("role", "user")

    from ..routers.console import console_chat

    console_payload = {
        "input": console_msgs,
        "session_id": session_id,
        "chat_id": chat_id,
        "channel": "coapisapi",
        "biz_params": biz_params,
    }
    write_audit(key, username, chat_id, session_id, payload.stream)

    if not payload.stream:
        result = await console_chat(request, console_payload)
        # console_chat 非流式分支返回聚合 JSON（dict）或 StreamingResponse
        text, usage = await _aggregate_non_stream(result, chat_id)
        return {
            "id": f"chatcmpl-{chat_id}",
            "object": "chat.completion",
            "created": int(time.time()),
            "model": "coapis-scene",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": text},
                    "finish_reason": "stop",
                }
            ],
            "usage": usage,
            "session_id": session_id,
            "chat_id": chat_id,
        }

    raw = await console_chat(request, console_payload)
    body = getattr(raw, "body_iterator", None)
    if body is None:
        raise open_error(500, "server_error", "Upstream chat did not stream")
    return StreamingResponse(
        _translate_sse(body, chat_id),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "X-CoApis-Session-Id": session_id,
            "X-CoApis-Chat-Id": chat_id,
        },
    )


async def _aggregate_non_stream(result: Any, chat_id: str) -> Tuple[str, Dict[str, int]]:
    """stream=false：聚合 console 返回（SSE 流则就地转译收集，dict 直取）。"""
    if isinstance(result, dict):
        return _extract_text_from_console_dict(result), _query_usage(chat_id)
    body = getattr(result, "body_iterator", None)
    if body is None:
        raise open_error(500, "server_error", "Upstream chat returned no body")
    chunks: List[str] = []
    msg_type_by_id: Dict[str, str] = {}
    async for line in body:
        text_line = line.decode("utf-8") if isinstance(line, bytes) else line
        if not text_line.startswith("data:"):
            continue
        body_str = text_line[len("data:"):].strip()
        if not body_str or body_str == "[DONE]":
            continue
        try:
            event = json.loads(body_str)
        except json.JSONDecodeError:
            continue
        obj = event.get("object")
        if obj == "message":
            msg_type_by_id[event.get("id")] = event.get("type") or ""
        elif obj == "content" and event.get("type") == "text":
            if msg_type_by_id.get(event.get("msg_id"), "message") != "message":
                continue
            if event.get("text"):
                chunks.append(event["text"])
    return "".join(chunks), _query_usage(chat_id)


def _extract_text_from_console_dict(result: Dict[str, Any]) -> str:
    for choice in result.get("choices") or []:
        msg = choice.get("message") or {}
        if msg.get("content"):
            return str(msg["content"])
    return json.dumps(result, ensure_ascii=False)


# ── stop：中断进行中的任务 ─────────────────────────────
class StopRequest(BaseModel):
    """stop 请求体（chat_id/user 必须走 JSON body，query 参数会被 body 忽略）.

    chat_id 缺省 = 停该执行者（username）名下全部活跃任务；
    传 chat_id = 只停该会话（须属本 key，否则 404）。
    """

    chat_id: str = Field(default="", description="本 key 名下的会话 id；缺省停当前活跃任务")
    user: str = Field(default="", description="终端用户标识（map_users 模式）")


async def open_stop(
    request: Request,
    body: StopRequest = None,
    key: CoapisApiKey = Depends(require_coapis_api_key),
) -> Dict[str, Any]:
    """中断本 key 名下会话的进行中任务；非本 key 会话一律 404（同归属校验）."""
    chat_id = (body.chat_id if body else "") or ""
    user = (body.user if body else "") or ""
    username, _ = await resolve_identity(key, user)
    manager = request.app.state.multi_agent_manager
    if not manager:
        raise open_error(503, "server_error", "Service temporarily unavailable")

    if chat_id:
        user_cm = manager.get_user_chat_manager(username)
        chat = await user_cm.get_chat(chat_id) if user_cm else None
        meta = (getattr(chat, "meta", None) or {}) if chat is not None else {}
        if chat is None or meta.get("coapis_api_key_id") != key.id:
            raise open_error(404, "not_found", "Session not found for this API key")

    agent_id = f"user:{username}"
    workspace = manager.get_workspace(agent_id, username=username)
    if not workspace or not workspace.task_tracker:
        return {"ok": True, "message": "No active task found"}
    tracker = workspace.task_tracker
    if chat_id:
        stopped = await tracker.request_stop(chat_id)
        return {"ok": True, "message": "Chat stopped" if stopped else "No active task found"}
    # 缺省 chat_id：停该执行者全部活跃任务（旧实现把空串当 run_key 查，恒 miss）
    active = await tracker.list_active_tasks()
    stopped_n = 0
    for run_key in active:
        if await tracker.request_stop(run_key):
            stopped_n += 1
    return {"ok": True, "message": f"Stopped {stopped_n} active task(s)" if stopped_n else "No active task found"}


# ── usage 端点 ──────────────────────────────────────────────────
async def open_usage(
    key: CoapisApiKey = Depends(require_coapis_api_key),
    user: str = "",
) -> Dict[str, Any]:
    """当月用量（模式 B 需 user 字段对应终端账号；模式 A 为属主账号）。"""
    username, _ = await resolve_identity(key, user)
    factory = get_session_factory()
    with factory() as session:
        # 同 _query_usage：只取计量列，避开 created_at ORM(REAL)↔PG(timestamptz)
        # 的整行加载炸点（2026-12-15 dev 实测）
        rows = (
            session.query(
                TokenUsage.input_tokens,
                TokenUsage.output_tokens,
                TokenUsage.total_tokens,
                TokenUsage.cached_tokens,
            )
            .filter(
                TokenUsage.username == username,
                TokenUsage.created_at >= _month_start_utc(),
            )
            .all()
        )
    return {
        "username": username,
        "period": "month",
        "input_tokens": sum(int(r[0] or 0) for r in rows),
        "output_tokens": sum(int(r[1] or 0) for r in rows),
        "total_tokens": sum(int(r[2] or 0) for r in rows),
        "cached_tokens": sum(int(r[3] or 0) for r in rows),
        "quota_monthly": key.token_quota_monthly,
    }