# -*- coding: utf-8 -*-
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

"""Message processing utilities for agent communication.

This module handles:
- File and media block processing
- Message content manipulation
- Message validation
"""
import asyncio
import logging
import os
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Optional

from coapis.compat import Msg
from coapis.compat import is_msg

from ...config import load_config
from .file_handling import download_file_from_base64, download_file_from_url

logger = logging.getLogger(__name__)


async def _process_single_file_block(
    source: dict,
    filename: Optional[str],
) -> Optional[str]:
    """
    Process a single file block and download the file.

    Args:
        source: The source dict containing file information.
        filename: The filename to save.

    Returns:
        The local file path if successful, None otherwise.
    """
    if isinstance(source, dict) and source.get("type") == "base64":
        if "data" in source:
            base64_data = source.get("data", "")
            local_path = await download_file_from_base64(
                base64_data,
                filename,
            )
            logger.debug(
                "Processed base64 file block: %s -> %s",
                filename or "unnamed",
                local_path,
            )
            return local_path

    elif isinstance(source, dict) and source.get("type") == "url":
        url = source.get("url", "")
        if url:
            parsed = urllib.parse.urlparse(url)
            # file:// URL: 直接返回本地路径，不需要下载
            if parsed.scheme == "file":
                try:
                    local_path = urllib.request.url2pathname(parsed.path)
                    logger.debug(
                        "Processed local file: %s -> %s",
                        url,
                        local_path,
                    )
                    return local_path
                except Exception:
                    return None
            
            # http/https URL: 下载文件
            local_path = await download_file_from_url(
                url,
                filename,
            )
            logger.debug(
                "Processed URL file block: %s -> %s",
                url,
                local_path,
            )
            return local_path

    return None


def _extract_source_and_filename(block: dict, block_type: str):
    """Extract source and filename from a block.

    Supports two formats:
    1. Direct URL format (from @agentscope-ai/chat frontend BEFORE conversion):
       {type: "image", image_url: "/path/to/file.png"}
       {type: "file", file_url: "/media/xxx.pdf", file_name: "xxx.pdf"}
    2. Source dict format (from agentscope message_to_agentscope_msg AFTER conversion):
       {type: "image", source: {type: "url", url: "/path/to/file.png"}}
       {type: "file", source: {type: "url", url: "/media/xxx.pdf"}, filename: "xxx.pdf"}
    """
    # Format 1: Direct URL fields (image_url, video_url, file_url, data for audio)
    if block_type == "file":
        # Handle file_url field from @agentscope-ai/chat frontend (pre-conversion)
        file_url = block.get("file_url")
        if file_url:
            filename = block.get("file_name") or os.path.basename(urllib.parse.urlparse(file_url).path) or None
            resolved_url = _resolve_media_url(file_url)
            return {"type": "url", "url": resolved_url}, filename
        # Fallback: source dict format (post-conversion by message_to_agentscope_msg)
        source = block.get("source", {})
        filename = block.get("filename")
        if isinstance(source, dict) and source.get("type") == "url":
            url = source.get("url", "")
            if url:
                # 关键：source.url 也是相对路径（如 /media/xxx.xlsx），需要解析
                resolved_url = _resolve_media_url(url)
                source = {"type": "url", "url": resolved_url}
                if not filename:
                    filename = os.path.basename(urllib.parse.urlparse(url).path) or None
        return source, filename

    if block_type == "image" and "image_url" in block and "source" not in block:
        url = block["image_url"]
        filename = os.path.basename(urllib.parse.urlparse(url).path) or None
        
        # Resolve to local media path if URL is relative
        resolved_url = _resolve_media_url(url)
        return {"type": "url", "url": resolved_url}, filename
    
    if block_type == "video" and "video_url" in block and "source" not in block:
        url = block["video_url"]
        filename = os.path.basename(urllib.parse.urlparse(url).path) or None
        resolved_url = _resolve_media_url(url)
        return {"type": "url", "url": resolved_url}, filename
    
    if block_type == "audio" and "data" in block and "source" not in block:
        return {"type": "base64", "data": block["data"]}, None

    # Format 2: Source dict format
    source = block.get("source", {})
    if not isinstance(source, dict):
        return None, None

    filename = None
    if source.get("type") == "url":
        url = source.get("url", "")
        if url:
            parsed = urllib.parse.urlparse(url)
            filename = os.path.basename(parsed.path) or None
            # 关键：对 source.url 也调用 _resolve_media_url
            resolved_url = _resolve_media_url(url)
            source = {"type": "url", "url": resolved_url}

    return source, filename


def _resolve_media_url(url: str, workspace_dir: Optional[Path] = None) -> str:
    """Resolve a relative URL to the user's workspace files directory.
    
    Chat attachments are uploaded to workspaces/{user}/files/media/ and the
    frontend sends the URL as /media/{filename}.  This function resolves it
    to a file:// URI pointing to the actual file on disk.
    
    Supported URL patterns:
      /media/{filename}  → workspaces/{user}/files/media/{filename}
      /{filename}        → workspaces/{user}/files/{filename}  (legacy)

    Args:
        url: The raw URL (possibly a bare relative path) to resolve.
        workspace_dir: Optional explicit workspace directory.  The inbound
            channel layer builds the request BEFORE the runner sets the
            workspace contextvars, so callers there must pass this explicitly
            (``WORKSPACES_DIR / sender_id``); otherwise the contextvars are
            used, preserving the historical behaviour for in-runner callers.
    """
    if workspace_dir is None:
        from ...config.context import get_current_workspace_dir, get_current_username

        workspace_dir = get_current_workspace_dir()
        username = get_current_username()

        # 从 workspace_dir 提取用户名（如果 username 未设置）
        # workspace_dir 格式: {WORKSPACES_DIR}/{username}
        if workspace_dir and not username:
            username = Path(workspace_dir).name

        if not workspace_dir or not username:
            logger.debug("_resolve_media_url: no context, url=%s", url)
            return url
    else:
        username = Path(workspace_dir).name

    # Already an absolute URL – nothing to resolve
    if url.startswith("http://") or url.startswith("https://"):
        return url

    # ``file://`` is only usable with an absolute path (``file:///abs/x.docx``).
    # The chat UI used to send ``file://{name}``, where the name sits in the
    # netloc slot and the path is empty: ``url2pathname`` then yielded "", the
    # block was treated as a failed download and the model got
    # "[Error: Unknown file source type or empty data]" with no path at all.
    # Such URIs fall through to the filename lookup below.
    if url.startswith("file://"):
        _uri_path = urllib.parse.urlparse(url).path
        if _uri_path.startswith("/") and os.path.basename(_uri_path):
            return url
    
    parsed = urllib.parse.urlparse(url)
    # 关键：先解码 URL 编码（如 %E6%B5%8B%E8%AF%95 → 测试）
    basename = urllib.parse.unquote(os.path.basename(parsed.path))
    if not basename and parsed.scheme == "file":
        # file://{name} —— 旧前端把文件名放在 netloc 位
        basename = urllib.parse.unquote(parsed.netloc)
    if not basename:
        return url
    
    # Try media subdirectory first (current convention)
    media_path = Path(workspace_dir) / "files" / "media" / basename
    if media_path.exists():
        logger.debug("_resolve_media_url: %s -> %s", url, media_path)
        return media_path.as_uri()
    
    # Fallback: files root (legacy uploads)
    files_path = Path(workspace_dir) / "files" / basename
    if files_path.exists():
        logger.debug("_resolve_media_url: %s -> %s (legacy)", url, files_path)
        return files_path.as_uri()
    
    # Fallback: workspace media dir
    ws_media = Path(workspace_dir) / "media" / basename
    if ws_media.exists():
        logger.debug("_resolve_media_url: %s -> %s (ws media)", url, ws_media)
        return ws_media.as_uri()
    
    logger.warning("_resolve_media_url: file not found for url=%s, basename=%s, workspace_dir=%s", url, basename, workspace_dir)
    return url
def _lookup_uploaded_file(filename: str) -> Optional[str]:
    """Locate an uploaded/selected file by bare name, returning an abs path.

    Chat file references reach the agent as bare names (the ``+`` picker) or as
    ``biz_params.file_refs`` entries, while the bytes live in one of several
    directories.  Probing the process CWD (the old behaviour) never finds them,
    so every lookup failed and the model was left without a usable path.
    Search order mirrors ``_resolve_media_url`` plus the folder reference:
    folder_ref → workspace/files/media → workspace/files → workspace/media →
    global media dir.
    """
    from ...config.context import get_current_folder_ref, get_current_workspace_dir

    name = os.path.basename((filename or "").strip())
    if not name:
        return None

    candidates: list[Path] = []
    folder_ref = get_current_folder_ref()
    if folder_ref:
        candidates.append(Path(folder_ref) / name)
    workspace_dir = get_current_workspace_dir()
    if workspace_dir:
        ws = Path(workspace_dir)
        candidates += [
            ws / "files" / "media" / name,
            ws / "files" / name,
            ws / "media" / name,
            ws / name,
        ]
    try:
        from ...constant import DEFAULT_MEDIA_DIR

        candidates.append(Path(DEFAULT_MEDIA_DIR) / name)
    except Exception:  # constant unavailable (tests with stubbed config)
        pass

    for cand in candidates:
        try:
            if cand.is_file():
                logger.info(
                    "_lookup_uploaded_file: %s -> %s",
                    filename,
                    cand,
                )
                return str(cand)
        except OSError:
            continue
    return None


def _media_type_from_path(path: str) -> str:
    """Infer audio media_type from file path suffix."""
    ext = (os.path.splitext(path)[1] or "").lower()
    return {
        ".amr": "audio/amr",
        ".wav": "audio/wav",
        ".mp3": "audio/mp3",
        ".opus": "audio/opus",
        ".ogg": "audio/ogg",
        ".flac": "audio/flac",
        ".m4a": "audio/mp4",
        ".aac": "audio/aac",
    }.get(ext, "audio/octet-stream")


# Extensions accepted by the agentscope OpenAIChatFormatter
_FORMATTER_SUPPORTED_AUDIO_EXTS = {".wav", ".mp3"}
_AMR_EXTENSIONS = (".amr", ".amr-wb")
_AMR_FFMPEG_PROBE_PARAMS = ["-analyzeduration", "200M", "-probesize", "200M"]
_WAV_AUDIO_CODEC = "pcm_s16le"


def _convert_audio_to_wav(src_path: str) -> Optional[str]:
    """Convert an audio file to .wav using ffmpeg if the extension is not
    natively supported by the LLM formatter.

    Uses a unique temporary file name to avoid overwriting existing files.

    Returns the path to the converted .wav file, or None if conversion
    failed or was not needed.
    """
    ext = (os.path.splitext(src_path)[1] or "").lower()
    if ext in _FORMATTER_SUPPORTED_AUDIO_EXTS:
        return None  # already supported, no conversion needed

    import subprocess
    import shutil
    import tempfile

    if not shutil.which("ffmpeg"):
        logger.warning(
            "ffmpeg not found; cannot convert %s audio to wav. "
            "Install ffmpeg to enable audio format conversion.",
            ext,
        )
        return None

    # Use a temp file in the same directory to avoid clobbering.
    src_dir = os.path.dirname(src_path) or "."
    fd, dst_path = tempfile.mkstemp(suffix=".wav", dir=src_dir)
    os.close(fd)

    # AMR (AMR-NB/AMR-WB) used by QQ voice messages has non-standard
    # encapsulation; increase analyzeduration and probesize so ffmpeg
    # can correctly detect the codec before decoding.
    amr_extra: list = (
        _AMR_FFMPEG_PROBE_PARAMS if ext in _AMR_EXTENSIONS else []
    )

    try:
        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-loglevel",
                "error",
                *amr_extra,
                "-i",
                src_path,
                "-acodec",
                _WAV_AUDIO_CODEC,
                "-ar",
                "16000",
                "-ac",
                "1",
                dst_path,
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            timeout=30,
            check=True,
        )
        logger.debug("Converted audio %s -> %s", src_path, dst_path)
        return dst_path
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
        stderr = getattr(e, "stderr", b"") or b""
        logger.warning(
            "Audio conversion failed for %s: %s\nffmpeg stderr: %s",
            src_path,
            e,
            stderr.decode(errors="replace"),
        )
        # Clean up the temp file on failure.
        try:
            os.unlink(dst_path)
        except OSError:
            pass
        return None


def _update_block_with_local_path(
    block: dict,
    block_type: str,
    local_path: str,
) -> dict:
    """Update block with downloaded local path.
    
    For all block types, source is set to a dict with type and url,
    so the frontend can consistently extract the URL for display/download.
    """
    file_uri = Path(local_path).as_uri()
    if block_type == "file":
        block["source"] = {
            "type": "url",
            "url": file_uri,
        }
        if not block.get("filename"):
            block["filename"] = os.path.basename(local_path)
        # 保留原始相对路径供前端下载链接使用（如 /media/xxx.xlsx）
        # 如果 block 中已有 file_url（来自前端），保留它
        if not block.get("file_url"):
            # 从 local_path 推导相对路径：workspaces/{user}/files/media/xxx.xlsx → /media/xxx.xlsx
            parts = Path(local_path).parts
            if "files" in parts:
                files_idx = parts.index("files")
                relative = "/".join(parts[files_idx + 1:])
                block["file_url"] = f"/{relative}"
            else:
                block["file_url"] = f"/{os.path.basename(local_path)}"
    elif block_type == "audio":
        block["source"] = {
            "type": "url",
            "url": file_uri,
            "media_type": _media_type_from_path(local_path),
        }
    else:
        block["source"] = {
            "type": "url",
            "url": file_uri,
        }
    return block


def _handle_download_failure(block_type: str) -> Optional[dict]:
    """Handle download failure based on block type."""
    if block_type == "file":
        return {
            "type": "text",
            "text": "[Error: Unknown file source type or empty data]",
        }
    logger.debug("Failed to download %s block, keeping original", block_type)
    return None


async def _process_audio_block(
    message_content: list,
    index: int,
    local_path: str,
    block: dict,
) -> bool:
    """Handle an audio block according to the configured audio_mode.

    Modes:
      - ``"auto"`` (default): try transcription; if it succeeds, replace
        the audio block with the transcribed text and suppress file
        metadata.  If transcription fails (no provider, missing deps,
        API error), show a file-uploaded placeholder instead.  Audio is
        never sent directly to the model in this mode.
      - ``"native"``: send the audio block directly to the model
        (convert via ffmpeg if needed).  No transcription is attempted.
        If the file format is unsupported and conversion fails, a text
        placeholder is shown instead.

    Returns:
        True if the audio was fully handled (transcribed or sent natively)
        — the "file downloaded" notification will be suppressed.
        False if transcription failed — the notification is kept so the
        LLM knows the file path.
    """
    from .audio_transcription import transcribe_audio

    audio_mode = load_config().agents.audio_mode

    if audio_mode == "native":
        converted = await asyncio.to_thread(
            _convert_audio_to_wav,
            local_path,
        )
        ext = (os.path.splitext(local_path)[1] or "").lower()
        if converted:
            audio_path = converted
        elif ext in _FORMATTER_SUPPORTED_AUDIO_EXTS:
            # Already a supported format, no conversion needed.
            audio_path = local_path
        else:
            # Unsupported format and conversion failed — show placeholder
            # instead of sending an unsupported audio block to the model.
            message_content[index] = {
                "type": "text",
                "text": (
                    "[Voice message]: (audio conversion failed, "
                    "install ffmpeg to enable native audio)"
                ),
            }
            return True
        block["source"] = {
            "type": "url",
            "url": Path(audio_path).as_uri(),
            "media_type": _media_type_from_path(audio_path),
        }
        return True

    # "auto": attempt transcription.
    text = await transcribe_audio(local_path)
    if text:
        message_content[index] = {
            "type": "text",
            "text": f"[Voice message]: {text}",
        }
        return True

    # Transcription failed — show file-uploaded placeholder.
    message_content[index] = {
        "type": "text",
        "text": "[Voice message]: (audio file received)",
    }
    return False


async def _process_single_block(
    message_content: list,
    index: int,
    block: dict,
) -> Optional[str]:
    """
    Process a single file or media block.

    Returns:
        Optional[str]: The local path if download was successful,
        None otherwise.
    """
    block_type = block.get("type")
    if not isinstance(block_type, str):
        return None

    source, filename = _extract_source_and_filename(block, block_type)
    if source is None:
        return None

    # Normalize: when source is "base64" but data is a local path (e.g.
    # DingTalk voice returns path), treat as url only if under allowed dir.
    if (
        block_type == "audio"
        and isinstance(source, dict)
        and source.get("type") == "base64"
    ):
        data = source.get("data")
        if isinstance(data, str) and os.path.isfile(data):
            block["source"] = {
                "type": "url",
                "url": Path(data).as_uri(),
                "media_type": _media_type_from_path(data),
            }
            source = block["source"]

    try:
        local_path = await _process_single_file_block(source, filename)

        if not local_path and block_type == "file" and filename:
            # The block carried a name without a usable path (e.g. the old
            # ``file://{name}`` shape).  Search the workspace for the file
            # before declaring the block unusable, so the model still gets a
            # real absolute path instead of an error string.
            local_path = _lookup_uploaded_file(filename)

        if local_path:
            if block_type == "audio":
                # Audio blocks need transcription or format conversion
                # depending on the configured audio_mode.
                _update_block_with_local_path(block, block_type, local_path)
                handled = await _process_audio_block(
                    message_content,
                    index,
                    local_path,
                    block,
                )
                if handled:
                    # Audio was transcribed or sent natively; suppress the
                    # "file downloaded" notification that would follow.
                    return None
            else:
                message_content[index] = _update_block_with_local_path(
                    block,
                    block_type,
                    local_path,
                )
            logger.debug(
                "Updated %s block with local path: %s",
                block_type,
                local_path,
            )
            return local_path
        else:
            error_block = _handle_download_failure(block_type)
            if error_block:
                message_content[index] = error_block
            return None

    except Exception as e:
        logger.error("Failed to process %s block: %s", block_type, e)
        if block_type == "file":
            message_content[index] = {
                "type": "text",
                "text": f"[Error: Failed to download file - {e}]",
            }
        return None


def _upload_notice(local_path: str, lang: str) -> str:
    """上传提示语（A6）：路径之外补「会话归属 / 台账 / 版次」。

    只说台账查得到的事——台账里没有这条上传（外部渠道下载的媒体、
    未入台账的路径）就不宣称「已入台账」，避免提示语与台账两套口径。
    上下文缺失（无用户名/会话 id）时退回原来的纯路径提示，行为不变。
    """
    zh = lang == "zh"
    base = (
        f"用户上传文件，已经下载到 {local_path}"
        if zh
        else f"User uploaded a file, downloaded to {local_path}"
    )
    try:
        from ...config.session_context import (
            get_current_chat_id,
            get_current_session_id,
            get_current_username,
        )
        from ...foundation.file_ledger import get_file_ledger

        username = get_current_username()
        if not username:
            from ...app.agent_context import get_current_username as _legacy

            username = _legacy()
        marks: list[str] = []
        if get_current_chat_id() or get_current_session_id():
            marks.append("已归入本会话" if zh else "attached to this chat")
        if username:
            version = get_file_ledger().upload_version(username, local_path)
            if version:
                marks.append(
                    f"已入台账 第{version}版" if zh else f"ledgered v{version}",
                )
        if not marks:
            return base
        joined = " · ".join(marks)
        return (
            f"{base}（{joined}）" if zh else f"{base} ({joined})"
        )
    except Exception:  # pragma: no cover - 提示语绝不阻断消息路径
        return base


#: 解析状态话术（A5）：台账里没有 = 从未解析过。
_PARSE_LABELS = {
    "ok": "已解析（{chars} 字符）",
    "degraded": "只解析了部分（{chars} 字符，方式 {method}）",
    "timeout": "解析超时",
    "fail": "解析失败",
}


def _attachment_manifest(files: list, lang: str) -> str:
    """A5：附件清单 + 解析状态，进判档输入与执行判据。

    解析状态取自文件台账（A1）。智能体据此知道哪些附件真读通过、
    哪些只读了部分、哪些压根没解析过，而不是对着文件名臆测。
    台账不可用时返回空串——绝不阻断消息路径。
    """
    if not files:
        return ""
    zh = lang == "zh"
    try:
        from ...config.session_context import get_current_username
        from ...foundation.file_ledger import get_file_ledger

        ledger = get_file_ledger()
        username = get_current_username()
    except Exception:  # pragma: no cover - 基础设施缺失
        return ""
    lines = []
    for name, local_path in files:
        info = (
            ledger.parse_status_of(username, local_path)
            if (username and local_path)
            else None
        )
        if not info:
            state = "未解析" if zh else "not parsed"
        else:
            st = info.get("status") or "fail"
            if zh:
                tmpl = _PARSE_LABELS.get(st, "未解析")
                state = tmpl.format(
                    chars=info.get("chars") or 0,
                    method=info.get("method") or "?",
                )
            else:
                state = f"{st} ({info.get('chars') or 0} chars)"
        lines.append(f"- {name}: {state}")
    if not lines:
        return ""
    if zh:
        return (
            "[附件清单]\n"
            + "\n".join(lines)
            + "\n判据：标为未解析/解析失败/解析超时的附件不要臆测内容——"
              "先用 doc_reader 读取；读不通就明说并给出替代方案。"
        )
    return (
        "[Attachment manifest]\n"
        + "\n".join(lines)
        + "\nRule: never guess the content of attachments marked "
          "not parsed / failed / timed out — read them with doc_reader "
          "first, and say so plainly if reading fails."
    )


async def process_file_and_media_blocks_in_message(msg) -> None:
    """
    Process file and media blocks (file, image, audio, video) in messages.
    Downloads to local and updates paths/URLs.

    Args:
        msg: The message object (Msg or list[Msg]) to process.
    """
    messages = (
        [msg] if is_msg(msg) else msg if isinstance(msg, list) else []
    )

    for message in messages:
        if not is_msg(message):
            continue

        if not isinstance(message.content, list):
            continue

        downloaded_files = []

        for i, block in enumerate(message.content):
            if not isinstance(block, dict):
                continue

            block_type = block.get("type")
            if block_type not in ["file", "image", "audio", "video"]:
                continue

            local_path = await _process_single_block(message.content, i, block)
            if local_path:
                downloaded_files.append((i, local_path))

        if downloaded_files:
            lang = load_config().agents.language
            for i, local_path in reversed(downloaded_files):
                text_block = {"type": "text", "text": _upload_notice(local_path, lang)}
                message.content.insert(i + 1, text_block)
            # A5：本轮附件清单 + 解析状态（台账 A1 提供），随消息进入
            # 判档输入与执行判据——智能体从此知道附件到底读没读通。
            manifest = _attachment_manifest(
                [(Path(p).name, p) for _i, p in downloaded_files],
                lang,
            )
            if manifest:
                message.content.append({"type": "text", "text": manifest})


def is_first_user_interaction(messages: list) -> bool:
    """Check if this is the first user interaction.

    Args:
        messages: List of Msg objects from memory.

    Returns:
        bool: True if this is the first user message with no assistant
              responses.
    """
    system_prompt_count = sum(1 for msg in messages if msg.role == "system")
    non_system_messages = messages[system_prompt_count:]

    user_msg_count = sum(
        1 for msg in non_system_messages if msg.role == "user"
    )
    assistant_msg_count = sum(
        1 for msg in non_system_messages if msg.role == "assistant"
    )

    return user_msg_count == 1 and assistant_msg_count == 0


def prepend_to_message_content(msg, guidance: str) -> None:
    """Prepend guidance text to message content.

    .. deprecated::
        Kept for backward-compatibility only.  New bootstrap flow uses
        ``build_bootstrap_guidance_v2`` which injects an independent
        system message instead of mutating the user message.

    Args:
        msg: Msg object to modify.
        guidance: Text to prepend to the message content.
    """
    if isinstance(msg.content, str):
        msg.content = guidance + "\n\n" + msg.content
        return

    if not isinstance(msg.content, list):
        return

    for block in msg.content:
        if isinstance(block, dict) and block.get("type") == "text":
            block["text"] = guidance + "\n\n" + block.get("text", "")
            return

    msg.content.insert(0, {"type": "text", "text": guidance})


def has_pending_bootstrap(working_dir) -> bool:
    """Check whether bootstrap is still pending (not completed).

    This replaces ``is_first_user_interaction`` for bootstrap flow
    decisions.  It checks for the ``.bootstrap_completed`` flag file
    and the attempt counter in ``.bootstrap_state``.

    Args:
        working_dir: Path-like to the agent's working directory.

    Returns:
        True if bootstrap should still be triggered.
    """
    import json as _json
    from pathlib import Path as _Path

    wd = _Path(working_dir)
    completed_flag = wd / ".bootstrap_completed"
    if completed_flag.exists():
        return False

    state_file = wd / ".bootstrap_state"
    if state_file.exists():
        try:
            state = _json.loads(state_file.read_text(encoding="utf-8"))
            if state.get("attempts", 0) >= state.get("max_attempts", 3):
                return False
        except Exception:
            pass

    # Also check BOOTSTRAP.md existence
    if not (wd / "BOOTSTRAP.md").exists():
        return False

    return True
