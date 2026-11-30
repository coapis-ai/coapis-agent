# -*- coding: utf-8 -*-
"""内置场景剧本升级（scene playbooks）。

职责单一：把随包发布的六段式剧本 ``data/scene_playbooks/<scene_id>.md``
应用到**系统内置**场景（``created_by='system'``），让存量安装的干瘪剧本
升级成可执行的规格说明。

三条不越界的规矩：
1. 只动 ``created_by='system'`` 的行；用户自建场景一律不碰。
2. 旧剧本已经过闸门（无问题）就不覆盖 —— 天然幂等，也保护管理员的手改。
3. 新剧本自己过不了闸门就不写 —— 不把垃圾推进运行时。

技能挂载只补「运行时真实存在」的技能（来自 ``index.json`` 的建议清单），
不删已有声明。运行时不存在的技能不挂载，由健康度看板另行暴露。
"""
from __future__ import annotations

import json
import re
import logging
import os
import sqlite3
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

logger = logging.getLogger(__name__)

# 剧本包目录：<package>/data/scene_playbooks
DEFAULT_PACK_DIR = Path(__file__).resolve().parent.parent / "data" / "scene_playbooks"

__all__ = [
    "DEFAULT_PACK_DIR",
    "load_playbook_pack",
    "apply_scene_playbooks",
]


def load_playbook_pack(pack_dir: Optional[os.PathLike] = None) -> Dict[str, Dict[str, Any]]:
    """读取剧本包：``<scene_id>.md`` 正文 + ``index.json`` 的技能建议。

    Returns:
        ``{scene_id: {"prompt": str, "skills": [str]}}``；目录不存在返回 ``{}``。
    """
    root = Path(pack_dir) if pack_dir else DEFAULT_PACK_DIR
    if not root.is_dir():
        return {}

    index: Dict[str, Any] = {}
    index_path = root / "index.json"
    if index_path.is_file():
        try:
            raw = json.loads(index_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                index = raw
        except Exception as exc:  # noqa: BLE001 - 建议清单坏了不该影响剧本升级
            logger.warning("scene playbook index.json 解析失败: %s", exc)

    pack: Dict[str, Dict[str, Any]] = {}
    for md in sorted(root.glob("*.md")):
        scene_id = md.stem
        try:
            text = md.read_text(encoding="utf-8").strip()
        except Exception as exc:  # noqa: BLE001
            logger.warning("scene playbook 读取失败 %s: %s", md.name, exc)
            continue
        entry = index.get(scene_id) or {}
        skills = entry.get("skills") if isinstance(entry, dict) else None
        pack[scene_id] = {
            "prompt": text,
            "skills": [str(s) for s in (skills or []) if str(s).strip()],
        }
    return pack


def _rough_split(raw: str) -> List[str]:
    """非 JSON 的技能字段按分隔符粗拆，保住原有声明。"""
    parts = re.split(r"[,，、;；]+", str(raw or ""))
    return [x.strip("[]\"' ") for x in parts if x.strip("[]\"' ")]


def _merge_skills(current_json: str, add: Iterable[str]) -> Optional[str]:
    """把建议技能并入现有声明（保序去重）。无变化返回 ``None``。"""
    current: List[str] = []
    raw = str(current_json or "").strip()
    try:
        parsed = json.loads(raw or "[]")
        if isinstance(parsed, list):
            current = [str(x).strip() for x in parsed if str(x).strip()]
        else:
            current = _rough_split(raw)
    except Exception:
        # 脏数据（逗号分隔、半截 JSON）不能当空处理：那样一次升级就会把用户已有
        # 的技能声明整列清空。先按分隔符粗拆保住原词，再谈去重。
        current = _rough_split(raw)
    merged = list(current)
    changed = False
    for name in add:
        if name and name not in merged:
            merged.append(name)
            changed = True
    if not changed:
        return None
    return json.dumps(merged, ensure_ascii=False)


def apply_scene_playbooks(
    db_path: os.PathLike,
    pack: Optional[Dict[str, Dict[str, Any]]] = None,
    installed_skills: Optional[Iterable[str]] = None,
    pack_dir: Optional[os.PathLike] = None,
    dry_run: bool = False,
) -> Dict[str, int]:
    """把剧本包应用到系统内置场景。

    Args:
        db_path: coapis.db 路径。
        pack: 已加载的剧本包；为 ``None`` 时从 ``pack_dir`` 读取。
        installed_skills: 运行时真实可用的技能名；``None`` 时不挂载任何技能。
        pack_dir: 剧本包目录（默认随包目录）。
        dry_run: 只统计不落库。

    Returns:
        ``{"scanned", "updated", "skill_updated", "skip_ok", "skip_user",
        "skip_missing", "skip_bad_pack", "errors"}``
    """
    stats = {
        "scanned": 0,
        "updated": 0,
        "skill_updated": 0,
        "skip_ok": 0,
        "skip_user": 0,
        "skip_missing": 0,
        "skip_bad_pack": 0,
        "errors": 0,
    }

    if pack is None:
        pack = load_playbook_pack(pack_dir)
    if not pack:
        return stats

    # 延迟导入，避免启动期循环依赖
    from coapis.models.scene_spec import check_scene_prompt

    installed = set(installed_skills) if installed_skills is not None else set()

    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        rows = {
            r["scene_id"]: r
            for r in conn.execute(
                "select scene_id, name, skills, system_prompt, created_by from scenes"
            )
        }
        for scene_id, entry in sorted(pack.items()):
            stats["scanned"] += 1
            row = rows.get(scene_id)
            if row is None:
                stats["skip_missing"] += 1
                continue
            if (row["created_by"] or "") != "system":
                stats["skip_user"] += 1
                continue

            new_prompt = (entry.get("prompt") or "").strip()
            if not new_prompt:
                stats["skip_bad_pack"] += 1
                continue

            declared: List[str] = []
            try:
                parsed = json.loads(row["skills"] or "[]")
                if isinstance(parsed, list):
                    declared = [str(x) for x in parsed if str(x).strip()]
            except Exception:  # noqa: BLE001
                declared = []

            # 旧剧本已经合格 -> 不动（幂等 + 保护管理员手改）
            if not check_scene_prompt(row["system_prompt"] or "", name=row["name"] or "", skills=declared):
                stats["skip_ok"] += 1
                continue

            # 新剧本必须自己过闸门，否则宁可不写
            if check_scene_prompt(new_prompt, name=row["name"] or "", skills=declared):
                stats["skip_bad_pack"] += 1
                continue

            try:
                if dry_run:
                    stats["updated"] += 1
                else:
                    conn.execute(
                        "update scenes set system_prompt = ? where scene_id = ?",
                        (new_prompt, scene_id),
                    )
                    stats["updated"] += 1

                mountable = [s for s in entry.get("skills") or [] if s in installed]
                if mountable:
                    merged = _merge_skills(row["skills"] or "[]", mountable)
                    if merged is not None:
                        if not dry_run:
                            conn.execute(
                                "update scenes set skills = ? where scene_id = ?",
                                (merged, scene_id),
                            )
                        stats["skill_updated"] += 1
            except sqlite3.Error as exc:  # noqa: BLE001
                stats["errors"] += 1
                logger.warning("scene playbook 落库失败 %s: %s", scene_id, exc)

        if not dry_run:
            conn.commit()
    finally:
        conn.close()

    return stats
