# -*- coding: utf-8 -*-
"""Scene readiness: a read-only health view of a scene definition.

Why this exists
---------------
Two failure modes were invisible before:

1. A scene demands skills that no workspace actually has, so at runtime the
   skill segment silently degrades (the "ghost skill" case).
2. A scene playbook is too thin to steer the model, yet it looks fine in the
   editor because nobody measures it.

``check_scene_prompt`` (models/scene_spec.py) already gates writes, but the
result was never shown next to the scene. This module turns both signals into
one machine-readable readiness view that the admin UI can render, without
changing any scene data.

Everything here is read-only: it never writes to disk or mutates a scene.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Iterable

logger = logging.getLogger(__name__)

#: Scoring weights. A missing playbook section is cheaper than a missing skill,
#: because a missing skill means the scene cannot do what it promises.
SECTION_PENALTY = 12
MISSING_SKILL_PENALTY = 15

#: Section labels come from the gate itself (``scene_spec.SCENE_SECTIONS``);
#: hardcoding them here would silently drift when the ruler changes.
def scene_sections() -> tuple:
    try:
        from coapis.models.scene_spec import SCENE_SECTIONS

        return tuple(SCENE_SECTIONS)
    except Exception:  # pragma: no cover - gate unavailable
        return ()


def _strip_lang_suffix(name: str) -> str:
    """``pdf-zh`` / ``pdf_en`` -> ``pdf``.

    The bundled skill pool stores one folder per language
    (``agent/skills/pdf-zh``, ``browser_cdp-en``), while a scene declares the
    bare skill name. Without this normalisation every declared skill would be
    reported as missing.
    """
    text = str(name or "")
    for sep in ("-", "_"):
        for code in ("zh", "en", "cn"):
            if text.lower().endswith(sep + code):
                return text[: -len(code) - 1]
    return ""


def list_installed_skill_names(search_dirs: Iterable[Path]) -> set:
    """Collect skill names from directories that contain a ``SKILL.md``.

    Both the folder name and its language-stripped stem are recorded, so a
    scene declaring ``pdf`` matches an installed ``pdf-zh``. Hidden folders and
    folders without SKILL.md are ignored. Never raises: a bad dir is skipped.
    """
    found = set()
    for base in search_dirs:
        try:
            base = Path(base)
            if not base.is_dir():
                continue
            for child in base.iterdir():
                try:
                    if not child.is_dir() or child.name.startswith((".", "_")):
                        continue
                    if (child / "SKILL.md").is_file():
                        found.add(child.name)
                        stem = _strip_lang_suffix(child.name)
                        if stem:
                            found.add(stem)
                except OSError:
                    continue
        except OSError:
            continue
    return found


def default_skill_search_dirs(agent_id: str = "") -> list:
    """Directories where skills may live (best effort, never raises).

    Includes the bundled skill pool shipped inside the package, because that is
    where the platform's own skills actually live (``agent/skills/<name>-zh``).
    """
    dirs = []
    try:
        import coapis

        dirs.append(Path(coapis.__file__).parent / "agent" / "skills")
    except Exception:  # pragma: no cover - defensive
        pass
    try:
        from coapis.constant import SKILLS_DIR

        dirs.append(Path(SKILLS_DIR))
    except Exception:  # pragma: no cover - constant missing
        pass
    try:
        from coapis.constant import AGENTS_DIR

        if agent_id:
            dirs.append(Path(AGENTS_DIR) / str(agent_id) / "skills")
    except Exception:  # pragma: no cover - constant missing
        pass
    return dirs


def _as_names(raw: Any) -> list:
    """Normalize a scene's skill declarations to plain names.

    Scene configs may store bare strings or dicts such as {"name": ...},
    so both shapes are accepted.
    """
    names = []
    try:
        items = raw or []
        if isinstance(items, str):
            items = [items]
        for item in items:
            if isinstance(item, str):
                name = item.strip()
            elif isinstance(item, dict):
                name = str(item.get("name") or item.get("id") or "").strip()
            else:
                name = str(getattr(item, "name", "") or "").strip()
            if name:
                names.append(name)
    except Exception:  # pragma: no cover - defensive
        return []
    return names


def scene_readiness(scene: Any, installed_skills: Any = None) -> dict:
    """Compute the readiness view for one scene. Never raises.

    Returns a flat dict suitable for JSON:
        prompt_chars, missing_sections, skills_declared, skills_missing,
        issues, ready, score.
    """
    scene_id = str(getattr(scene, "id", "") or "")
    name = str(getattr(scene, "name", "") or "")
    category = str(getattr(scene, "category", "") or "")
    system_prompt = str(getattr(scene, "system_prompt", "") or "")
    declared = _as_names(getattr(scene, "skills", None))

    missing_sections = []
    try:
        from coapis.models.scene_spec import check_scene_prompt

        missing_sections = list(
            check_scene_prompt(system_prompt, name=name or None, skills=declared or None),
        )
    except Exception as exc:  # pragma: no cover - gate unavailable
        logger.debug("check_scene_prompt unavailable for %s: %s", scene_id, exc)

    if installed_skills is None:
        installed = list_installed_skill_names(default_skill_search_dirs())
    else:
        installed = set(installed_skills)
    skills_missing = [s for s in declared if installed and s not in installed]

    issues = len(missing_sections) + len(skills_missing)
    score = 100 - SECTION_PENALTY * len(missing_sections) - MISSING_SKILL_PENALTY * len(skills_missing)
    score = max(0, score)

    total_sections = len(scene_sections())
    present_sections = max(0, total_sections - len(missing_sections))

    top_issue = ""
    if missing_sections:
        top_issue = str(missing_sections[0])[:80]
    elif skills_missing:
        top_issue = "技能未安装: " + "、".join(skills_missing)

    return {
        "scene_id": scene_id,
        "name": name,
        "category": category,
        "prompt_chars": len(system_prompt),
        "prompt_sections": present_sections,
        "total_sections": total_sections,
        "missing_sections": missing_sections,
        "skills_declared": declared,
        "skills_missing": skills_missing,
        "skills_checked": bool(installed),
        "issues": issues,
        "ready": issues == 0,
        "score": score,
        "top_issue": top_issue,
    }


def scenes_db_path():
    """Path of the sqlite store that actually holds scenes, or None."""
    try:
        from coapis.constant import SYSTEM_DIR

        path = Path(SYSTEM_DIR) / "coapis.db"
        if path.is_file():
            return path
    except Exception:  # pragma: no cover - constant missing
        pass
    return None


def load_scenes_from_sqlite(db_path) -> list:
    """Read scenes straight from the sqlite store as lightweight objects.

    Why this exists: the community scene service currently points at the
    enterprise (PostgreSQL) repository and returns an empty list, so a board
    built only from that service would silently report "0 scenes" while the
    store holds dozens. Read-only; never a write path.
    """
    rows = []
    try:
        import json
        import sqlite3
        from types import SimpleNamespace

        con = sqlite3.connect(str(db_path))
        con.row_factory = sqlite3.Row
        try:
            cursor = con.execute(
                "select scene_id as id, name, category, system_prompt, skills, status"
                " from scenes where coalesce(status, 'active') <> 'deleted'"
            )
            for row in cursor:
                skills = []
                raw = row["skills"]
                if isinstance(raw, str) and raw.strip():
                    try:
                        loaded = json.loads(raw)
                        if isinstance(loaded, list):
                            skills = loaded
                    except ValueError:
                        skills = []
                rows.append(SimpleNamespace(
                    id=row["id"],
                    name=row["name"],
                    category=row["category"],
                    system_prompt=row["system_prompt"] or "",
                    skills=skills,
                    status=row["status"],
                ))
        finally:
            con.close()
    except Exception as exc:
        logger.warning("Scene sqlite fallback failed: %s", exc)
        return []
    return rows


def collect_scenes(service=None) -> list:
    """Scenes for the board: service first, sqlite store as authority backstop."""
    scenes = []
    try:
        if service is not None:
            listed = service.list_scenes()
            scenes = list(getattr(listed, "scenes", None) or [])
    except Exception as exc:  # pragma: no cover - service unavailable
        logger.debug("scene service unavailable: %s", exc)
    if scenes:
        return scenes
    path = scenes_db_path()
    return load_scenes_from_sqlite(path) if path else []


def _scene_status(scene: Any) -> str:
    """Best-effort status of a scene coming from either data path."""
    if isinstance(scene, dict):
        return str(scene.get("status") or "active").lower()
    return str(getattr(scene, "status", None) or "active").lower()


def readiness_board(scenes: Iterable[Any], installed_skills: Any = None) -> dict:
    """Aggregate readiness across scenes, worst first. Never raises."""
    if installed_skills is None:
        # 这里要的是「技能名」集合，不是目录集合：曾经直接塞 default_skill_search_dirs()
        # 的 Path，导致 installed_skills 恒等于目录数（2），且所有声明技能一律判为未安装。
        installed_skills = list_installed_skill_names(default_skill_search_dirs())
    rows = []
    for scene in scenes or []:
        try:
            # 已软删的场景不进看板：否则看板说「在跑 57」、列表说「启用 51」，两把尺子，
            # 而且已删场景会被写进「待补全清单」，把治理指向不存在的对象。
            if _scene_status(scene) == "deleted":
                continue
            rows.append(scene_readiness(scene, installed_skills=installed_skills))
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning("readiness skipped for one scene: %s", exc)
    rows.sort(key=lambda r: (r["score"], r["scene_id"]))
    total = len(rows)
    ready = sum(1 for r in rows if r["ready"])
    return {
        "total": total,
        "ready": ready,
        "not_ready": total - ready,
        "ready_ratio": round(ready / total, 4) if total else 0.0,
        "installed_skills": len(installed_skills),
        "scenes": rows,
    }
