# -*- coding: utf-8 -*-
"""场景共享记忆进化触发器（B7 stage1，2026-12-25 迁自 react_agent）。

从 ``coapis/agents/react_agent.py`` 原样搬出：native 轨 builtin_hooks
（POST_EXECUTE 调用期懒导入）与 v1 共用这个脱离用户流的后台任务入口。
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

async def _run_scene_evolution(
    agent: "CoApisAgent",
    scene_id: str,
    scene_name: str,
    message: str,
    response: str,
    user_id: str,
) -> None:
    """Evolve a scene's shared knowledge base from one conversation.

    Runs as a detached task after POST_EXECUTE so the user's reply is never
    delayed. Shared entries land in the scene's global agent directory
    (``agents/scene-{scene_id}/MEMORY.md``), which every member of that scene
    reads from.
    """
    from ..constant import AGENTS_DIR
    from ..evolution.dual_layer_evolution import DualLayerEvolutionEngine

    try:
        # The engine resolves agents_dir as data_dir / "agents"; passing
        # AGENTS_DIR.parent makes it resolve to the authoritative AGENTS_DIR.
        engine = DualLayerEvolutionEngine(
            data_dir=AGENTS_DIR.parent,
            model=agent.model,
        )
        shared, personal = await engine.evolve(
            scene_id=scene_id,
            user_id=user_id,
            conversation=[
                {"role": "user", "content": message},
                {"role": "assistant", "content": response},
            ],
            metadata={"scene_name": scene_name},
        )
        logger.info(
            "Scene evolution %s: shared=%s personal=%s",
            scene_id,
            (shared[:60] if shared else None),
            (personal[:60] if personal else None),
        )
    except Exception as exc:
        logger.warning("Scene evolution failed for %s: %s", scene_id, exc)
