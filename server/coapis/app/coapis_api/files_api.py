# -*- coding: utf-8 -*-
"""CoApis API 文件薄封装（W2-4）：上传 / 列表，归属校验在入口.

复用既有 FileService 存储路径（不另写存储层）；文件归属 = 执行密钥的
``owner_user``/映射用户自己的文件空间，请求方无法读写他人文件。
file_ref 形态与前端 selected_files 一致（``{type, name, path}``），
聊天端经 ``files`` 参数传 file_ref 的 ``path``。
"""

from __future__ import annotations

from typing import Any, Dict, List

from fastapi import Depends, File, Form, UploadFile

from ...foundation.db.models.coapis_api_key import CoapisApiKey
from .deps import open_error, require_coapis_api_key

_MAX_UPLOAD_BYTES = 64 * 1024 * 1024


async def _resolve_username(key: CoapisApiKey, user: str) -> str:
    from .chat import resolve_identity

    username, _ = await resolve_identity(key, user)
    return username


async def open_files_upload(
    file: UploadFile = File(...),
    path: str = Form("/"),
    category: str = Form("files"),
    user: str = Form(""),
    key: CoapisApiKey = Depends(require_coapis_api_key),
) -> Dict[str, Any]:
    """上传文件到执行者自己的文件空间，返回 file_ref（path 用于聊天引用）。"""
    from ..services.file_service import FileServiceFactory

    username = await _resolve_username(key, user)
    buf = bytearray()
    while True:
        _chunk = await file.read(1024 * 1024)
        if not _chunk:
            break
        buf += _chunk
        if len(buf) > _MAX_UPLOAD_BYTES:
            raise open_error(400, "invalid_request", "File exceeds 64MB limit")
    content = bytes(buf)
    filename = file.filename or "unnamed"
    service = FileServiceFactory.get_service()
    target_dir = path if path.strip("/") else "/"
    try:
        result = await service.upload_file_with_content(
            username=username,
            path=target_dir,
            filename=filename,
            content=content,
            category=category,
            overwrite=True,
        )
    except Exception as exc:
        raise open_error(400, "invalid_request", f"Upload failed: {exc}") from exc
    rel = str(getattr(result, "path", "") or "").lstrip("/")
    return {
        "file_ref": rel,
        "name": getattr(result, "name", filename),
        "size": len(content),
    }


async def open_files_list(
    path: str = "/",
    category: str = "files",
    user: str = "",
    key: CoapisApiKey = Depends(require_coapis_api_key),
) -> Dict[str, Any]:
    """列出执行者文件空间（只列自己，天然归属校验）。"""
    from ..services.file_service import FileServiceFactory

    username = await _resolve_username(key, user)
    service = FileServiceFactory.get_service()
    try:
        listing = await service.list_files(username=username, path=path, category=category)
    except TypeError:
        listing = await service.list_files(username, path, category)
    items: List[Dict[str, Any]] = []
    raw_items = listing.get("items", []) if isinstance(listing, dict) else listing or []
    for it in raw_items:
        if isinstance(it, dict):
            items.append(
                {
                    "name": it.get("name"),
                    "path": it.get("path"),
                    "is_dir": bool(it.get("is_dir", it.get("type") == "directory")),
                    "size": it.get("size"),
                }
            )
        else:
            items.append(
                {
                    "name": getattr(it, "name", ""),
                    "path": getattr(it, "path", ""),
                    "is_dir": bool(getattr(it, "is_dir", False)),
                    "size": getattr(it, "size", None),
                }
            )
    return {"path": path, "category": category, "items": items}