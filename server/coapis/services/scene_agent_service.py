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

"""Scene Agent Service - manages scene configuration and scene agents.

Scene Agent Architecture:
    - Scene Agent: Global shared agent providing business capabilities
    - User Agent: Personal isolated agent providing identity and memory
    - Runtime: Scene Agent + User Agent = Complete AI capability

This service handles:
    - Scene CRUD (create, read, update, delete)
    - Scene Agent lifecycle management
    - In community edition: Scenes are stored in a JSON file: {data_dir}/scenes.json
    - In enterprise edition: Scenes are stored in PostgreSQL database via RepositoryFactory.
"""

from __future__ import annotations

import json

# 场景必载技能上限：这些技能每次对话都强制加载、常驻上下文。
# 不设上限会让提示词无限膨胀（上下文成本上升 + 注意力稀释），
# 因此在写入处拒绝超限配置。
MAX_REQUIRED_SKILLS = 5
import logging
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

try:
    from ..enterprise_plugin import is_enterprise_installed, get_enterprise_plugin
except ImportError:
    is_enterprise_installed = lambda: False
    get_enterprise_plugin = lambda: None

from ..models.scene import (
    SceneConfig,
    SceneConfigCreate,
    SceneConfigUpdate,
    SceneAgentConfig,
    SceneInfo,
    Capabilities,
    EvolutionConfig,
    ModelConfig,
    SceneListResponse,
    ScenesFile,
    EnterSceneRequest,
    EnterSceneResponse,
)
from ..exceptions import SceneNotFoundError, SceneAgentError
from ..models.scene_spec import raise_for_scene_prompt

logger = logging.getLogger(__name__)


class SceneAgentService:
    """Service for managing scene configuration and scene agents.
    
    Storage:
        - scenes.json: Scene index file
        - agents/scene-{scene_id}/: Scene agent directory
        - agents/scene-{scene_id}/agent.json: Scene agent configuration
        - agents/scene-{scene_id}/MEMORY.md: Shared evolution memory
    
    Scene Agent Naming Convention:
        - Scene ID: meeting-minutes
        - Scene Agent ID: scene-meeting-minutes
        - Scene Agent Directory: agents/scene-meeting-minutes/
    """
    
    def __init__(self, data_dir: Optional[Path] = None):
        """Initialize scene agent service.
        
        Args:
            data_dir: Data directory path (default: WORKING_DIR)
        """
        if data_dir is None:
            # Use WORKING_DIR from constant
            from ..constant import WORKING_DIR
            data_dir = Path(WORKING_DIR)
        
        self.data_dir = Path(data_dir)
        self.scenes_file = self.data_dir / "scenes.json"
        self.agents_dir = self.data_dir / "agents"
        self._enterprise_repo = None
        self._community_repo = None

        # 选仓判据 = **版本 + 仓储能力**，不是「企业包能否 import」。
        # is_enterprise_installed() 判的是包在不在：社区镜像同样打包了
        # coapis/enterprise/ 源码，因此它在社区版里恒为 True，旧写法遂把
        # SqliteSceneRepository 当企业版 PG 仓使用，去调 PG 专属的
        # get_scene_by_id / create_scene / update_scene → AttributeError，
        # 前端表现为「进入场景失败」（2026-11-10 dev 实测：enter / 场景详情 /
        # 场景编辑全线 500，error_id 68b75b45 等）。
        try:
            from ..foundation.repository_factory import RepositoryFactory
            if RepositoryFactory.is_initialized():
                repo = RepositoryFactory.get_scene_repository()
                edition = RepositoryFactory.get_edition()
                if edition == "enterprise" and hasattr(repo, "get_scene_by_id"):
                    self._enterprise_repo = repo
                    logger.info("SceneAgentService using Enterprise PostgreSQL scene repository")
                elif repo is not None:
                    self._community_repo = repo
                    logger.info(
                        "SceneAgentService using community SQLite scene repository "
                        "(%s, edition=%s)", type(repo).__name__, edition,
                    )
        except Exception as e:
            logger.warning(f"Failed to get scene repository: {e}, falling back to JSON")

        # 启动自检（F2·防再犯）：判成企业版分支就必须具备 PG 契约方法，缺一个
        # 直接拒绝启动并写清原因——把「用户点击才炸」提前到「启动即暴露」。
        if self._enterprise_repo is not None:
            missing = [
                m for m in ("get_scene_by_id", "get_scene", "create_scene",
                            "update_scene", "delete_scene")
                if not hasattr(self._enterprise_repo, m)
            ]
            if missing:
                raise RuntimeError(
                    "scene repository 缺 PG 契约方法 "
                    f"{missing}（edition={RepositoryFactory.get_edition()}, "
                    f"type={type(self._enterprise_repo).__name__}），拒绝按企业版分支运行"
                )
        
        # Ensure directories exist (for agent storage)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.agents_dir.mkdir(parents=True, exist_ok=True)
    
    # -------------------------------------------------------------------------
    # Scene Configuration Management
    # -------------------------------------------------------------------------
    
    # 仓储列可为 NULL，而 SceneConfig 这些字段声明为非空 str —— 映射时必须落回默认值，
    # 否则 Pydantic 校验当场炸（列表/详情接口 500）。
    _SCENE_STR_DEFAULTS = {
        "name": "", "icon": "📝", "description": "", "short_description": "",
        "system_prompt": "", "welcome_message": "", "category": "", "status": "active",
    }

    def _dto_to_scene_config(self, dto: dict) -> SceneConfig:
        """仓储投影 → 前端契约 SceneConfig：只认契约字段，None 落回默认值。"""
        keys = set(SceneConfig.model_fields)
        payload = {k: v for k, v in dto.items() if k in keys}
        for field, default in self._SCENE_STR_DEFAULTS.items():
            if payload.get(field) is None:
                payload[field] = default
        for field in ("tag_ids", "skills", "tags"):
            if payload.get(field) is None:
                payload[field] = []
        return SceneConfig(**payload)

    def _validate_skill_names(self, skills: list[str]) -> list[str]:
        """B0.2: 写入校验 —— 场景声明的技能必须真实存在于技能池。

        幽灵技能在**写入时**被拒绝（400），而不是运行时静默跳过——这是
        幽灵数据（19 表引用 + 12 agent.json）的源头治理。

        Raises:
            ValueError: 技能名在技能池中不存在（含空名）。
        """
        if not skills:
            return []
        names = [s for s in skills if s and s.strip()]
        if len(names) != len(skills):
            raise ValueError("场景技能列表含空值")
        # 必载技能上限：这些技能每次对话都强制加载、常驻上下文。不设上限会让
        # 提示词无限膨胀（上下文成本上升 + 注意力稀释），因此在写入处直接拒绝。
        if len(names) > MAX_REQUIRED_SKILLS:
            raise ValueError(
                f"场景必载技能最多 {MAX_REQUIRED_SKILLS} 个，当前 {len(names)} 个："
                f"请保留最核心的技能，其余改为按需加载"
            )
        from ..agents.skills_manager import get_skill_pool_dir
        pool = get_skill_pool_dir()
        ghosts = [s for s in names if not (pool / s).is_dir()]
        if ghosts:
            raise ValueError(
                f"场景技能不存在于技能池: {ghosts}（技能池: {pool}）"
            )
        return names

    @staticmethod
    def _parse_dt(value):
        """Parse timestamp arriving as str (SQLite) or datetime (enterprise PG)."""
        if value is None:
            return datetime.now(timezone.utc)
        if isinstance(value, datetime):
            return value
        try:
            return datetime.fromisoformat(str(value))
        except (TypeError, ValueError):
            return datetime.now(timezone.utc)

    def list_scenes(
        self,
        status: Optional[str] = None,
        category: Optional[str] = None,
        tag: Optional[str] = None,
    ) -> SceneListResponse:
        """List all scenes with optional filtering.
        
        Args:
            status: Filter by status (active/disabled/deleted)
            category: Filter by category
            tag: Filter by tag
        
        Returns:
            SceneListResponse with scene list
        """
        if self._enterprise_repo:
            return self._list_scenes_from_repository(status=status, primary_tag_id=tag or None)
        
        scenes_file = self._load_scenes_file()
        scenes = scenes_file.scenes
        
        # Apply filters
        if status:
            scenes = [s for s in scenes if s.status == status]
        if category:
            scenes = [s for s in scenes if s.category == category]
        if tag:
            # 前端传的是标签 ID（工作台左侧菜单项），而 `tags` 是历史关键词字段
            # （存的是「会议/纪要」这类中文词）。只比 `tags` 会让按标签筛选恒为空，
            # 因此同时认 primary_tag_id / tag_ids，并保留关键词兼容。
            scenes = [
                s for s in scenes
                if s.primary_tag_id == tag or tag in s.tag_ids or tag in s.tags
            ]
        
        # JSON 回退分支（无仓储）对齐仓储 ORDER BY 契约：sort_order, created_at, id
        scenes = sorted(
            scenes, key=lambda s: (s.sort_order or 0, s.created_at or "", s.id)
        )

        return SceneListResponse(scenes=scenes, total=len(scenes))

    def _list_scenes_from_repository(self, status: Optional[str] = None, primary_tag_id: Optional[str] = None) -> SceneListResponse:
        """List scenes from enterprise PostgreSQL repository.
        
        Returns:
            SceneListResponse with scene list
        """
        try:
            db_scenes = self._enterprise_repo.list_scenes(
                status=status if status else "active",
                primary_tag_id=primary_tag_id,
                limit=1000,
                offset=0,
            )
            
            scenes = []
            for db_scene in db_scenes:
                # Convert SQLAlchemy model to Pydantic SceneConfig
                scenes.append(self._dto_to_scene_config({
                    "id": db_scene.id,
                    "name": getattr(db_scene, 'name', ''),
                    "icon": getattr(db_scene, 'icon', None),
                    "description": getattr(db_scene, 'description', None) or '',
                    "short_description": getattr(db_scene, 'short_description', None) or '',
                    "primary_tag_id": getattr(db_scene, 'primary_tag_id', None),
                    "tag_ids": getattr(db_scene, 'tag_ids', []) or [],
                    "skills": getattr(db_scene, 'skills', []) or [],
                    "knowledge_bases": getattr(db_scene, 'knowledge_bases', []) or [],
                    "tools": getattr(db_scene, 'tools', []) or [],
                    "mcp_servers": getattr(db_scene, 'mcp_servers', []) or [],
                    "model": getattr(db_scene, 'model', {}) or {},
                    "system_prompt": getattr(db_scene, 'system_prompt', None) or '',
                    "welcome_message": getattr(db_scene, 'welcome_message', None) or '',
                    "status": db_scene.status if hasattr(db_scene, 'status') else "active",
                    "category": getattr(db_scene, 'category', None),
                    "created_at": self._parse_dt(getattr(db_scene, 'created_at', None)).isoformat(),
                    "updated_at": self._parse_dt(getattr(db_scene, 'updated_at', None)).isoformat(),
                    "created_by": getattr(db_scene, 'created_by', None),
                    "usage_count": getattr(db_scene, 'usage_count', 0),
                }))
            
            return SceneListResponse(scenes=scenes, total=len(scenes))
        except Exception as e:
            # 收紧（D4）：带标签筛选时**绝不**静默回落全量。旧写法把 TypeError
            # （如给 SQLite 仓传 PG 专属的 primary_tag_id）吞成「返回全部场景」，
            # 前端表现为筛选控件失效却毫无报错（2026-11-10 实测 ?tag=office-common
            # 返回 total=57=全量）。全量回落只在无筛选时保留，作为可读性兜底。
            logger.error("Failed to list scenes from repository: %s", e, exc_info=True)
            if primary_tag_id:
                raise
            scenes_file = self._load_scenes_file()
            return SceneListResponse(scenes=scenes_file.scenes, total=len(scenes_file.scenes))
    
    def get_scene(self, scene_id: str) -> Optional[SceneConfig]:
        """Get scene configuration by ID.
        
        Args:
            scene_id: Scene ID (e.g., meeting-minutes)
        
        Returns:
            SceneConfig or None if not found
        """
        if self._enterprise_repo:
            db_scene = self._enterprise_repo.get_scene_by_id(scene_id)
            if not db_scene:
                return None
            
            # Convert SQLAlchemy model to Pydantic SceneConfig
            # （走 _dto_to_scene_config：category 等企业侧列可以为 NULL）
            return self._dto_to_scene_config({
                "id": db_scene.id,
                "name": getattr(db_scene, 'name', ''),
                "icon": getattr(db_scene, 'icon', None),
                "description": getattr(db_scene, 'description', None) or '',
                "short_description": getattr(db_scene, 'short_description', None) or '',
                "primary_tag_id": getattr(db_scene, 'primary_tag_id', None),
                "tag_ids": getattr(db_scene, 'tag_ids', []) or [],
                "skills": getattr(db_scene, 'skills', []) or [],
                "knowledge_bases": getattr(db_scene, 'knowledge_bases', []) or [],
                "tools": getattr(db_scene, 'tools', []) or [],
                "mcp_servers": getattr(db_scene, 'mcp_servers', []) or [],
                "model": getattr(db_scene, 'model', {}) or {},
                "system_prompt": getattr(db_scene, 'system_prompt', None) or '',
                "welcome_message": getattr(db_scene, 'welcome_message', None) or '',
                "status": db_scene.status if hasattr(db_scene, 'status') else "active",
                "category": getattr(db_scene, 'category', None),
                "created_at": self._parse_dt(getattr(db_scene, 'created_at', None)).isoformat(),
                "updated_at": self._parse_dt(getattr(db_scene, 'updated_at', None)).isoformat(),
                "created_by": getattr(db_scene, 'created_by', None),
                "usage_count": getattr(db_scene, 'usage_count', 0),
            })
        
        scenes_file = self._load_scenes_file()
        for scene in scenes_file.scenes:
            if scene.id == scene_id:
                return scene
        return None
    
    #: 场景 ID 命名规则：小写字母数字 + 连字符，首位字母数字（与存量 ID 风格同源）
    _SCENE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")

    def rename_scene(self, old_id: str, new_id: str, dry_run: bool = False) -> Dict[str, Any]:
        """改场景 ID 并级联更新全部引用点（社区版）。

        级联面：scenes 行 / coapis_api_keys / resource_refs / user_scene_settings
        （仓储单事务原子），外加 agents/scene-<id> 目录与 scenes.json 回退。
        dry_run=True 只回引用计数不落盘（前端确认弹窗用）。
        企业版仓储 schema 不同 → 直接抛 ValueError（路由层映射 501）。
        """
        new_id = (new_id or "").strip()
        if not self._SCENE_ID_RE.match(new_id):
            raise ValueError("场景 ID 须为小写字母数字或连字符，且以字母数字开头")
        if new_id == old_id:
            raise ValueError("新 ID 与旧 ID 相同")
        if not self.get_scene(old_id):
            raise ValueError(f"场景不存在: {old_id}")
        if self.get_scene(new_id):
            raise ValueError(f"新 ID 已被占用: {new_id}")
        if self._enterprise_repo is not None:
            raise ValueError("企业版暂不支持场景 ID 改名")

        counts: Dict[str, Any] = {}
        if self._community_repo is not None and hasattr(self._community_repo, "rename_cascade"):
            if dry_run:
                counts = dict(self._community_repo.rename_preview(old_id))
            else:
                counts = dict(self._community_repo.rename_cascade(old_id, new_id))
        else:
            counts = {
                "scenes": 0,
                "coapis_api_keys": 0,
                "resource_refs": 0,
                "user_scene_settings": 0,
            }

        # 智能体目录 agents/scene-<id>（MEMORY.md / agent.json 等随 ID 走）
        old_dir = self.agents_dir / f"scene-{old_id}"
        new_dir = self.agents_dir / f"scene-{new_id}"
        if dry_run:
            counts["agent_dir"] = int(old_dir.exists())
        elif old_dir.exists() and not new_dir.exists():
            old_dir.rename(new_dir)
            counts["agent_dir"] = 1
        else:
            counts["agent_dir"] = 0

        # scenes.json 回退：无仓储连接时同步改 id
        if self._community_repo is None and self.scenes_file.exists():
            if dry_run:
                data = json.loads(self.scenes_file.read_text(encoding="utf-8"))
                counts["scenes"] = sum(1 for s in data.get("scenes", []) if s.get("id") == old_id)
            else:
                data = json.loads(self.scenes_file.read_text(encoding="utf-8"))
                hit = 0
                for s in data.get("scenes", []):
                    if s.get("id") == old_id:
                        s["id"] = new_id
                        hit += 1
                if hit:
                    self.scenes_file.write_text(
                        json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
                    )
                counts["scenes"] = hit
        if dry_run:
            counts["dry_run"] = True
        return counts

    def create_scene(
        self,
        scene_create: SceneConfigCreate,
        created_by: Optional[str] = None,
    ) -> SceneConfig:
        """Create a new scene.
        
        This method:
        1. Creates scene configuration in scenes.json or PostgreSQL repository
        2. Creates scene agent directory and configuration
        
        Args:
            scene_create: Scene creation request
            created_by: Creator username
        
        Returns:
            Created SceneConfig
        
        Raises:
            ValueError: If scene ID already exists
        """
        # B0.2: 写入校验 —— 幽灵技能在写入时被拒绝
        self._validate_skill_names(scene_create.skills or [])

        # 场景能力闸门（2026-11-29）：六段式剧本不合格在写入期拒绝，
        # 不再让"一句人设"进库后全靠模型即兴发挥。
        # 模式由 COAPIS_SCENE_SPEC_MODE 控制（strict/warn/off）。
        raise_for_scene_prompt(
            scene_create.system_prompt,
            scene_id=scene_create.id,
            name=scene_create.name,
            skills=list(scene_create.skills or []),
        )

        if self._enterprise_repo:
            return self._create_scene_in_repository(scene_create, created_by)
        
        # Check if scene ID already exists
        if self.get_scene(scene_create.id):
            raise ValueError(f"Scene ID already exists: {scene_create.id}")
        
        # Create scene configuration
        now = datetime.now(timezone.utc).isoformat()
        scene_config = SceneConfig(
            id=scene_create.id,
            name=scene_create.name,
            icon=scene_create.icon,
            description=scene_create.description,
            short_description=scene_create.short_description,
            primary_tag_id=scene_create.primary_tag_id,
            tag_ids=scene_create.tag_ids,
            skills=scene_create.skills,
            knowledge_bases=list(scene_create.knowledge_bases or []),
            tools=list(scene_create.tools or []),
            mcp_servers=list(scene_create.mcp_servers or []),
            model=dict(scene_create.model or {}),
            system_prompt=scene_create.system_prompt,
            welcome_message=scene_create.welcome_message,
            status=scene_create.status,
            created_at=now,
            updated_at=now,
            created_by=created_by,
        )
        
        # Add to scenes.json
        scenes_file = self._load_scenes_file()
        scenes_file.scenes.append(scene_config)
        self._save_scenes_file(scenes_file)
        
        # Create scene agent
        self._create_scene_agent(scene_config, created_by)
        
        logger.info(f"Created scene: {scene_config.id} by {created_by}")
        return scene_config

    def _create_scene_in_repository(self, scene_create: SceneConfigCreate, created_by: Optional[str] = None) -> SceneConfig:
        """Create a new scene in PostgreSQL repository.
        
        Args:
            scene_create: Scene creation request
            created_by: Creator username
            
        Returns:
            Created SceneConfig
            
        Raises:
            ValueError: If scene ID already exists
        """
        # Check if scene ID already exists
        existing = self._enterprise_repo.get_scene_by_id(scene_create.id)
        if existing:
            raise ValueError(f"Scene ID already exists: {scene_create.id}")
        
        from ..enterprise.database.models import scene as scene_model
        
        now_dt = datetime.now(timezone.utc)
        db_scene = scene_model.Scene(
            id=scene_create.id,
            name=scene_create.name,
            icon=getattr(scene_create, 'icon', None),
            description=scene_create.description or '',
            short_description=scene_create.short_description or '',
            primary_tag_id=scene_create.primary_tag_id,
            tag_ids=scene_create.tag_ids or [],
            skills=scene_create.skills or [],
            knowledge_bases=list(scene_create.knowledge_bases or []),
            tools=list(scene_create.tools or []),
            mcp_servers=list(scene_create.mcp_servers or []),
            model=dict(scene_create.model or {}),
            system_prompt=scene_create.system_prompt or '',
            welcome_message=scene_create.welcome_message or '',
            status=scene_create.status if scene_create.status else "active",
            category=getattr(scene_create, 'category', None),
            created_at=now_dt,
            updated_at=now_dt,
            created_by=created_by or "system",
            usage_count=0,
        )
        
        # 平台仓储契约统一为 dict 入参（社区 SQLite save_scene / 企业 PG
        # create_scene 均为 dict），这里显式构造载荷，保留 created_by。
        scene_payload = {
            "id": db_scene.id,
            "name": db_scene.name,
            "icon": db_scene.icon,
            "description": db_scene.description,
            "short_description": db_scene.short_description,
            "primary_tag_id": db_scene.primary_tag_id,
            "tag_ids": db_scene.tag_ids,
            "skills": db_scene.skills,
            "knowledge_bases": db_scene.knowledge_bases,
            "tools": db_scene.tools,
            "mcp_servers": db_scene.mcp_servers,
            "model": db_scene.model,
            "system_prompt": db_scene.system_prompt,
            "welcome_message": db_scene.welcome_message,
            "status": db_scene.status,
            "created_at": db_scene.created_at,
            "updated_at": db_scene.updated_at,
            "created_by": created_by,
        }
        saved_scene = self._enterprise_repo.create_scene(scene_payload)
        
        # Convert to Pydantic SceneConfig
        scene_config = SceneConfig(
            id=saved_scene.id,
            name=getattr(saved_scene, 'name', ''),
            icon=getattr(saved_scene, 'icon', None) or "📝",
            description=getattr(saved_scene, 'description', '') or '',
            short_description=getattr(saved_scene, 'short_description', '') or '',
            primary_tag_id=getattr(saved_scene, 'primary_tag_id', None),
            tag_ids=getattr(saved_scene, 'tag_ids', []) or [],
            skills=getattr(saved_scene, 'skills', []) or [],
            knowledge_bases=list(saved_scene.get('knowledge_bases') or []),
            tools=list(saved_scene.get('tools') or []),
            mcp_servers=list(saved_scene.get('mcp_servers') or []),
            model=dict(saved_scene.get('model') or {}),
            system_prompt=getattr(saved_scene, 'system_prompt', '') or '',
            welcome_message=getattr(saved_scene, 'welcome_message', '') or '',
            status=saved_scene.status if hasattr(saved_scene, 'status') else "active",
            category=getattr(saved_scene, 'category', None) or "",
            # SceneConfig 的 created_at/updated_at 是 str（ISO 字符串），
            # 仓储 DTO 已保证返回字符串，直接透传，不要再 fromisoformat
            # 转成 datetime 对象（会导致 pydantic 校验 500，而库已提交）。
            created_at=getattr(saved_scene, 'created_at', None) or datetime.now(timezone.utc).isoformat(),
            updated_at=getattr(saved_scene, 'updated_at', None) or datetime.now(timezone.utc).isoformat(),
            created_by=getattr(saved_scene, 'created_by', None),
            usage_count=getattr(saved_scene, 'usage_count', 0),
        )
        
        # Create scene agent (still stored in agents directory for backward compatibility)
        self._create_scene_agent(scene_config, created_by or "system")
        
        logger.info(f"Created scene in repository: {scene_config.id} by {created_by}")
        return scene_config
    
    def update_scene(
        self,
        scene_id: str,
        scene_update: SceneConfigUpdate,
    ) -> Optional[SceneConfig]:
        """Update scene configuration.
        
        Args:
            scene_id: Scene ID
            scene_update: Scene update request
        
        Returns:
            Updated SceneConfig or None if not found
        """
        # B0.2: 写入校验 —— 只在显式提交 skills 时校验（exclude_unset 语义）
        if "skills" in scene_update.model_dump(exclude_unset=True):
            self._validate_skill_names(scene_update.skills or [])

        # 场景能力闸门（2026-11-29）：PATCH 是 partial，必须与存量合并后再判定；
        # 只有显式改动 system_prompt / skills 时才触发，避免只改图标也被卡。
        _gate_fields = scene_update.model_dump(exclude_unset=True)
        if "system_prompt" in _gate_fields or "skills" in _gate_fields:
            _current = self.get_scene(scene_id)
            if _current is not None:
                raise_for_scene_prompt(
                    _gate_fields.get("system_prompt", _current.system_prompt),
                    scene_id=scene_id,
                    name=_gate_fields.get("name", _current.name),
                    skills=list(_gate_fields.get("skills", _current.skills or [])),
                )

        if self._enterprise_repo:
            return self._update_scene_in_repository(scene_id, scene_update)
        
        scenes_file = self._load_scenes_file()
        
        for i, scene in enumerate(scenes_file.scenes):
            if scene.id == scene_id:
                # Update fields
                update_data = scene_update.model_dump(exclude_unset=True)
                for key, value in update_data.items():
                    if value is not None:
                        setattr(scene, key, value)
                
                # Update timestamp
                scene.updated_at = datetime.now(timezone.utc).isoformat()
                
                # Save
                scenes_file.scenes[i] = scene
                self._save_scenes_file(scenes_file)
                
                # Update scene agent
                self._update_scene_agent(scene)
                
                logger.info(f"Updated scene: {scene_id}")
                return scene
        
        return None

    def _update_scene_in_repository(self, scene_id: str, scene_update: SceneConfigUpdate) -> Optional[SceneConfig]:
        """Update a scene in PostgreSQL repository.
        
        Args:
            scene_id: Scene ID
            scene_update: Scene update request
            
        Returns:
            Updated SceneConfig or None if not found
        """
        db_scene = self._enterprise_repo.get_scene_by_id(scene_id)
        if not db_scene:
            return None

        # 契约对齐：企业仓储 update_scene(scene_id, updates: dict) 接收字典载荷，
        # 此前直接把 DTO 对象传入导致 TypeError。
        update_data = scene_update.model_dump(exclude_unset=True)
        payload = {
            key: value
            for key, value in update_data.items()
            if key != 'created_at' and value is not None
        }
        payload['updated_at'] = datetime.now(timezone.utc)

        saved = self._enterprise_repo.update_scene(scene_id, payload)
        if not saved:
            return None
        saved_scene = self._enterprise_repo.get_scene_by_id(scene_id)
        if not saved_scene:
            return None
        
        # Convert to Pydantic SceneConfig
        scene_config = SceneConfig(
            id=saved_scene.id,
            name=getattr(saved_scene, 'name', ''),
            icon=getattr(saved_scene, 'icon', None) or "📝",
            description=getattr(saved_scene, 'description', '') or '',
            short_description=getattr(saved_scene, 'short_description', '') or '',
            primary_tag_id=getattr(saved_scene, 'primary_tag_id', None),
            tag_ids=getattr(saved_scene, 'tag_ids', []) or [],
            skills=getattr(saved_scene, 'skills', []) or [],
            knowledge_bases=list(saved_scene.get('knowledge_bases') or []),
            tools=list(saved_scene.get('tools') or []),
            mcp_servers=list(saved_scene.get('mcp_servers') or []),
            model=dict(saved_scene.get('model') or {}),
            system_prompt=getattr(saved_scene, 'system_prompt', '') or '',
            welcome_message=getattr(saved_scene, 'welcome_message', '') or '',
            status=saved_scene.status if hasattr(saved_scene, 'status') else "active",
            category=getattr(saved_scene, 'category', None) or "",
            # 同上：时间戳保持 ISO 字符串透传，不能塞 datetime 对象
            created_at=getattr(saved_scene, 'created_at', None) or datetime.now(timezone.utc).isoformat(),
            updated_at=getattr(saved_scene, 'updated_at', None) or datetime.now(timezone.utc).isoformat(),
            created_by=getattr(saved_scene, 'created_by', None),
            usage_count=getattr(saved_scene, 'usage_count', 0),
        )
        
        # Update scene agent (still stored in agents directory for backward compatibility)
        self._update_scene_agent(scene_config)
        
        logger.info(f"Updated scene in repository: {scene_id}")
        return scene_config
    
    def delete_scene(self, scene_id: str, hard_delete: bool = False) -> bool:
        """Delete scene (soft delete by default).
        
        Args:
            scene_id: Scene ID
            hard_delete: If True, permanently delete scene and agent
        
        Returns:
            True if deleted, False if not found
        """
        if self._enterprise_repo:
            return self._delete_scene_in_repository(scene_id, hard_delete)

        # 社区 M1：SQLite 硬删除必须走仓储定向 DELETE。
        # 若走 load-all→pop→save-all，当删掉的是最后一个场景时列表为空，
        # save_many 的空列表 no-op 保护会跳过 reconcile，行永远删不掉。
        if self._community_repo is not None and hard_delete:
            if self._community_repo.get_scene(scene_id) is None:
                return False
            self._community_repo.delete_scene(scene_id)
            agent_dir = self.agents_dir / f"scene-{scene_id}"
            if agent_dir.exists():
                import shutil
                shutil.rmtree(agent_dir)
            logger.info(f"Hard deleted scene (SQLite): {scene_id}")
            return True

        scenes_file = self._load_scenes_file()
        for i, scene in enumerate(scenes_file.scenes):
            if scene.id == scene_id:
                if hard_delete:
                    # Remove from scenes.json
                    scenes_file.scenes.pop(i)
                    self._save_scenes_file(scenes_file)
                    
                    # Delete scene agent directory
                    agent_dir = self.agents_dir / f"scene-{scene_id}"
                    if agent_dir.exists():
                        import shutil
                        shutil.rmtree(agent_dir)
                    
                    logger.info(f"Hard deleted scene: {scene_id}")
                else:
                    # Soft delete
                    scene.status = "deleted"
                    scene.updated_at = datetime.now(timezone.utc).isoformat()
                    scenes_file.scenes[i] = scene
                    self._save_scenes_file(scenes_file)
                    
                    logger.info(f"Soft deleted scene: {scene_id}")
                
                return True
        
        return False

    def _delete_scene_in_repository(self, scene_id: str, hard_delete: bool = False) -> bool:
        """Delete a scene in enterprise repository.
        
        默认软删除（标记 status=deleted，保留行），与社区版 JSON 软删语义一致；
        hard_delete=True 时才物理删除。
        
        Args:
            scene_id: Scene ID
            hard_delete: If True, permanently delete the row
        
        Returns:
            True if deleted, False if not found
        """
        if hard_delete:
            success = self._enterprise_repo.delete_scene(scene_id)
            if success:
                # §48 A1-1（2026-12-26）：硬删必须同步清理磁盘人设档案。
                # 此前只删库行，agents/scene-<id>/ 目录成孤儿，runner 的
                # 文件回退会据此复活已删场景人设（幽灵运行，活体实证：
                # 删场景后工作流运行仍 completed）。与社区 JSON/SQLite
                # 路径的 rmtree 语义对齐。
                import shutil
                agent_dir = self.agents_dir / f"scene-{scene_id}"
                if agent_dir.exists():
                    shutil.rmtree(agent_dir, ignore_errors=True)
                    logger.info(f"Removed agent dir for hard-deleted scene: {agent_dir}")
        else:
            success = self._enterprise_repo.update_scene(
                scene_id,
                {"status": "deleted", "updated_at": datetime.now(timezone.utc)},
            )
        logger.info(f"Deleted scene in repository: {scene_id} (hard={hard_delete})")
        return success

    # -------------------------------------------------------------------------
    # Scene Agent Management
    # -------------------------------------------------------------------------
    
    def get_scene_agent(self, scene_id: str) -> Optional[SceneAgentConfig]:
        """Get scene agent configuration.
        
        Args:
            scene_id: Scene ID (e.g., meeting-minutes)
        
        Returns:
            SceneAgentConfig or None if not found
        """
        agent_file = self.agents_dir / f"scene-{scene_id}" / "agent.json"
        if not agent_file.exists():
            return None
        
        with open(agent_file, "r", encoding="utf-8") as f:
            data = json.load(f)
        
        return SceneAgentConfig(**data)

    def build_snapshot(self, scene_id: str) -> Optional[Dict[str, Any]]:
        """Build the runtime scene snapshot stored on ChatSpec.scene_config.

        Single source of truth: ``enter_scene`` writes it when a chat enters a
        scene, and scene edits rebuild it for already-bound chats (B0.5). The
        runtime reads skills/system_prompt from this snapshot per request, so
        keeping one builder avoids the snapshot drifting from the scene table.

        Args:
            scene_id: Scene ID (e.g., meeting-minutes)

        Returns:
            Snapshot dict, or None if the scene does not exist.
        """
        scene_config = self.get_scene(scene_id)
        if not scene_config:
            return None
        scene_agent = self.get_scene_agent(scene_id)

        # System prompt lives in the scene agent's AGENTS.md (same source as
        # enter_scene); fall back to the scene table field if missing.
        agents_file = self.agents_dir / f"scene-{scene_id}" / "AGENTS.md"
        system_prompt = scene_config.system_prompt
        if agents_file.exists():
            system_prompt = agents_file.read_text(encoding="utf-8")

        capabilities = scene_agent.capabilities if scene_agent else None

        # Resource bindings (2026-11-30): the scenes table is what the user
        # edits in the UI, so it wins; agent.json capabilities remain the
        # legacy source for scenes that predate the binding columns.
        def _pick(table_value, attr):
            value = list(table_value or [])
            if value:
                return value
            if capabilities is not None:
                return list(getattr(capabilities, attr, None) or [])
            return []

        model_binding = dict(scene_config.model or {})
        if not model_binding and capabilities is not None:
            legacy = getattr(capabilities, "model", None)
            if legacy is not None and hasattr(legacy, "model_dump"):
                model_binding = {
                    key: val for key, val in legacy.model_dump().items() if val
                }

        return {
            "id": scene_id,
            "name": scene_config.name,
            "icon": scene_config.icon,
            "system_prompt": system_prompt,
            "skills": (capabilities.skills if capabilities else scene_config.skills) or [],
            "tools": _pick(scene_config.tools, "tools"),
            "knowledge_bases": _pick(
                scene_config.knowledge_bases, "knowledge_bases"
            ),
            "mcp_servers": _pick(scene_config.mcp_servers, "mcp_servers"),
            "model": model_binding,
            "welcome_message": (
                scene_agent.welcome_message if scene_agent
                else scene_config.welcome_message
            ) or "",
        }

    def _create_scene_agent(
        self,
        scene_config: SceneConfig,
        created_by: Optional[str] = None,
    ) -> SceneAgentConfig:
        """Create scene agent configuration and directory.
        
        Args:
            scene_config: Scene configuration
            created_by: Creator username
        
        Returns:
            Created SceneAgentConfig
        """
        agent_id = f"scene-{scene_config.id}"
        # The scene id is caller-supplied and becomes a directory name here.
        from ..constant import normalize_agent_key

        try:
            normalize_agent_key(agent_id, kind="scene agent key")
        except ValueError as exc:
            raise ValueError(f"scene id produces an unsafe agent directory: {exc}") from exc
        agent_dir = self.agents_dir / agent_id
        agent_dir.mkdir(parents=True, exist_ok=True)
        
        # Create scene agent configuration
        now = datetime.now(timezone.utc).isoformat()
        agent_config = SceneAgentConfig(
            id=agent_id,
            name=scene_config.name,
            description=scene_config.description,
            scene=SceneInfo(
                id=scene_config.id,
                icon=scene_config.icon,
                category=scene_config.category,
                tags=scene_config.tags,
                status=scene_config.status,
            ),
            capabilities=Capabilities(
                system_prompt=scene_config.system_prompt,
                skills=scene_config.skills,
            ),
            evolution=EvolutionConfig(
                enabled=True,
                shared=True,
            ),
            model=ModelConfig(),  # Use user agent's model by default
            welcome_message=scene_config.welcome_message,
            created_at=now,
            updated_at=now,
            created_by=created_by or "system",
        )
        
        # Save agent.json
        agent_file = agent_dir / "agent.json"
        with open(agent_file, "w", encoding="utf-8") as f:
            json.dump(agent_config.model_dump(), f, indent=2, ensure_ascii=False)
        
        # Create AGENTS.md (scene-specific system prompt)
        # ⭐ 场景智能体的 AGENTS.md 只包含场景特定的内容
        # 通用内容（安全、协作等）在用户智能体的 AGENTS.md 中
        agents_md_file = agent_dir / "AGENTS.md"
        if scene_config.system_prompt:
            agents_md_file.write_text(scene_config.system_prompt, encoding="utf-8")
            logger.info(f"Created AGENTS.md for scene agent: {agent_id}")
        
        # Create MEMORY.md (shared evolution memory)
        memory_file = agent_dir / "MEMORY.md"
        if not memory_file.exists():
            memory_file.write_text(
                f"# {scene_config.name} - 共享进化记忆\n\n"
                f"此文件记录 {scene_config.name} 的共享进化经验。\n\n"
                f"---\n\n"
                f"## 进化记录\n\n",
                encoding="utf-8",
            )
        
        logger.info(f"Created scene agent: {agent_id}")
        return agent_config
    
    def _update_scene_agent(self, scene_config: SceneConfig) -> None:
        """Update scene agent configuration based on scene config changes.
        
        Args:
            scene_config: Updated scene configuration
        """
        agent_config = self.get_scene_agent(scene_config.id)
        if not agent_config:
            logger.warning(f"Scene agent not found for update: {scene_config.id}")
            return
        
        # Update scene agent fields
        agent_config.name = scene_config.name
        agent_config.description = scene_config.description
        agent_config.scene = SceneInfo(
            id=scene_config.id,
            icon=scene_config.icon,
            category=scene_config.category,
            tags=scene_config.tags,
            status=scene_config.status,
        )
        agent_config.capabilities = Capabilities(
            system_prompt=scene_config.system_prompt,
            skills=scene_config.skills,
        )
        agent_config.welcome_message = scene_config.welcome_message
        agent_config.updated_at = datetime.now(timezone.utc).isoformat()
        
        # Save
        agent_file = self.agents_dir / f"scene-{scene_config.id}" / "agent.json"
        with open(agent_file, "w", encoding="utf-8") as f:
            json.dump(agent_config.model_dump(), f, indent=2, ensure_ascii=False)
        
        # Update AGENTS.md (scene-specific system prompt)
        agents_md_file = self.agents_dir / f"scene-{scene_config.id}" / "AGENTS.md"
        if scene_config.system_prompt:
            agents_md_file.write_text(scene_config.system_prompt, encoding="utf-8")
            logger.info(f"Updated AGENTS.md for scene agent: scene-{scene_config.id}")
        
        logger.info(f"Updated scene agent: {agent_config.id}")
    
    # -------------------------------------------------------------------------
    # Scene Enter (for scene代入)
    # -------------------------------------------------------------------------
    
    def enter_scene(
        self,
        scene_id: str,
        user_id: str,
        request: Optional[EnterSceneRequest] = None,
    ) -> EnterSceneResponse:
        """Enter a scene - create chat session with scene context.
        
        Scene代入架构：
            - agent_id: 用户默认智能体 (user:{user_id})
            - scene_id: 场景标识，运行时注入场景能力
            - 进化记忆：用户记忆（隔离）+ 场景记忆（共享）
        
        This method:
        1. Validates scene exists
        2. Creates or retrieves scene agent config
        3. Creates chat session with scene context
        4. Returns scene info and welcome message
        
        Args:
            scene_id: Scene ID (e.g., meeting-minutes)
            user_id: User ID
            request: Optional enter scene request
        
        Returns:
            EnterSceneResponse with chat session info
        
        Raises:
            SceneNotFoundError: If scene not found
        """
        # Get scene configuration
        scene_config = self.get_scene(scene_id)
        if not scene_config:
            raise SceneNotFoundError(f"Scene not found: {scene_id}")
        
        if scene_config.status != "active":
            raise SceneAgentError(f"Scene is not active: {scene_id}")
        
        # Get or create scene agent config (for scene capabilities)
        scene_agent = self.get_scene_agent(scene_id)
        if not scene_agent:
            scene_agent = self._create_scene_agent(scene_config)
        
        # ⭐ Scene代入会话管理：固定ID格式，避免重复创建
        # chat_id: scene-{scene_id}-{user_id}
        # session_id: scene:{scene_id}:user:{user_id}
        chat_id = f"scene-{scene_id}-{user_id}"
        session_id = f"scene:{scene_id}:user:{user_id}"
        
        # User's default agent (not a composed agent)
        user_agent_id = f"user:{user_id}"
        
        return EnterSceneResponse(
            chat_id=chat_id,
            session_id=session_id,
            scene=scene_agent.scene,
            agent={
                "id": user_agent_id,
                "type": "user",
                "user_id": user_id,
            },
            welcome_message=scene_agent.welcome_message,
        )
    
    # -------------------------------------------------------------------------
    # File I/O Helpers
    # -------------------------------------------------------------------------
    
    def _load_scenes_file(self) -> ScenesFile:
        """Load the scene registry through whichever repository is wired.

        三条分支的返回体必须与 ScenesFile 契约完全一致：该模型只声明
        version:int 与 scenes 两个字段，且 extra="forbid"——旧实现传入
        并不存在的 self.default_section、并把 version 写成字符串 "1.0"，
        导致任何走仓储的调用（标签聚合 / 工作台 / 热门场景）一进入即抛，
        前端表现为 500。

        企业版下镜像内并没有 scenes.json，场景只存在于 PostgreSQL，
        仓储返回整表投影（多出 tenant_id / org_id / deleted_at 三个平台
        列），因此必须先投影到前端契约字段再构造 SceneConfig。
        """
        if self._community_repo is not None:
            # 逐行过 _dto_to_scene_config：SQLite 的 category 等列可以为 NULL，
            # 而 SceneConfig 对应字段是非空 str——旧写法直接 SceneConfig(**row)，
            # 遇到 NULL 列即 ValidationError，整条场景链路（列表/详情/进入）500。
            return ScenesFile(scenes=[
                self._dto_to_scene_config(dto) for dto in self._community_repo.get_all()
            ])

        if self._enterprise_repo is not None:
            scenes = [
                self._dto_to_scene_config(dto)
                for dto in self._enterprise_repo.get_all()
            ]
            return ScenesFile(scenes=scenes)

        if not self.scenes_file.exists():
            return ScenesFile(scenes=[])
        with open(self.scenes_file, "r", encoding="utf-8") as f:
            return ScenesFile(**json.load(f))


    def _save_scenes_file(self, scenes_file: ScenesFile) -> None:
        """Save scenes (community M1: SQLite reconcile upsert, otherwise scenes.json).
        
        Args:
            scenes_file: ScenesFile object to save
        """
        if self._community_repo is not None:
            self._community_repo.save_many(
                [s.model_dump(mode="json") for s in scenes_file.scenes]
            )
            return

        with open(self.scenes_file, "w", encoding="utf-8") as f:
            json.dump(scenes_file.model_dump(), f, indent=2, ensure_ascii=False)
    
    # -------------------------------------------------------------------------
    # Utility Methods
    # -------------------------------------------------------------------------
    
    
    def get_scene_tags(self) -> List[str]:
        """Get all unique scene tags.
        
        Returns:
            List of tag names
        """
        scenes_file = self._load_scenes_file()
        tags = set()
        for scene in scenes_file.scenes:
            for tag in scene.tags:
                tags.add(tag)
        return sorted(list(tags))
    
    # ---------------------------------------------------------------------------
    # Scene Management Extensions (v0.10.1+)
    # ---------------------------------------------------------------------------
    
    def get_workbench_menu(self) -> List[Dict[str, Any]]:
        """Get workbench menu items (category tags with scene counts).
        
        Returns:
            List of menu items with:
            - id: tag ID
            - name: tag name
            - icon: tag icon
            - scene_count: number of active scenes
        """
        # Load tags from tag service
        from ..app.services.tag_service import TagService
        tag_service = TagService(data_dir=self.data_dir)
        
        # Get category tags (type="category")
        from ..models.tag import TagType
        category_tags = tag_service.list_tags(
            tag_type=TagType.CATEGORY,
            enabled=True,
            show_in_menu=True
        )
        
        # Load scenes
        scenes_file = self._load_scenes_file()
        active_scenes = [s for s in scenes_file.scenes if s.status == "active"]
        
        # Build menu items
        menu_items = []
        for tag in category_tags.tags:
            # Count scenes with this tag as primary_tag_id
            scene_count = sum(
                1 for s in active_scenes
                if s.primary_tag_id == tag.id
            )
            
            if scene_count > 0:  # Only show tags with scenes
                menu_items.append({
                    "id": tag.id,
                    "name": tag.name,
                    "icon": tag.icon,
                    "scene_count": scene_count,
                })
        
        # Sort by scene_count descending
        menu_items.sort(key=lambda x: -x["scene_count"])
        
        return menu_items
    
    def get_workbench_section(self, tag_id: str) -> Dict[str, Any]:
        """Get scenes for a workbench section (by primary tag).
        
        Args:
            tag_id: Primary tag ID
            
        Returns:
            Dict with:
            - tag: tag info (id, name, icon, description)
            - scenes: list of scenes (id, name, icon, short_description)
        """
        # Load tag info
        from ..app.services.tag_service import TagService
        tag_service = TagService(data_dir=self.data_dir)
        tag = tag_service.get_tag(tag_id)
        
        if not tag:
            raise SceneNotFoundError(f"Tag not found: {tag_id}")
        
        # Load scenes with this primary_tag_id
        scenes_file = self._load_scenes_file()
        active_scenes = [
            s for s in scenes_file.scenes
            if s.status == "active" and s.primary_tag_id == tag_id
        ]
        
        # Sort by usage_count descending
        active_scenes.sort(key=lambda x: -x.usage_count)
        
        # Build response
        return {
            "tag": {
                "id": tag.id,
                "name": tag.name,
                "icon": tag.icon,
                "description": tag.description or "",
            },
            "scenes": [
                {
                    "id": s.id,
                    "name": s.name,
                    "icon": s.icon,
                    "short_description": s.short_description,
                    "usage_count": s.usage_count,
                    "tag_ids": s.tag_ids or [],  # 添加交叉标签
                }
                for s in active_scenes
            ]
        }
    
    def increment_usage(self, scene_id: str) -> None:
        """Increment scene usage count.
        
        Args:
            scene_id: Scene ID
        """
        # 仓储分发：企业版（PostgreSQL）优先，其次社区版 SQLite，
        # 与本文件其余读写操作保持同一模式。
        # 企业版镜像内并不存在 scenes.json——此处一旦漏判企业仓储，
        # 执行会落到下方 JSON 分支，因 FileNotFoundError 让前端
        # 把"进入场景"表现为 404（历史缺陷）。
        if self._enterprise_repo is not None:
            if self._enterprise_repo.get_scene(scene_id) is None:
                raise SceneNotFoundError(f"Scene not found: {scene_id}")
            self._enterprise_repo.increment_usage(scene_id)
            return

        if self._community_repo is not None:
            if self._community_repo.get_scene(scene_id) is None:
                raise SceneNotFoundError(f"Scene not found: {scene_id}")
            self._community_repo.increment_usage(scene_id)
            return

        scenes_file = self._load_scenes_file()
        
        # Find scene
        for scene in scenes_file.scenes:
            if scene.id == scene_id:
                scene.usage_count += 1
                scene.updated_at = datetime.now(timezone.utc).isoformat()
                break
        else:
            raise SceneNotFoundError(f"Scene not found: {scene_id}")
        
        # Save
        self._save_scenes_file(scenes_file)
    
    def list_scenes_by_primary_tag(
        self,
        primary_tag_id: str,
        status: Optional[str] = "active"
    ) -> SceneListResponse:
        """List scenes by primary tag.
        
        Args:
            primary_tag_id: Primary tag ID
            status: Filter by status (default: active)
            
        Returns:
            SceneListResponse
        """
        scenes_file = self._load_scenes_file()
        scenes = scenes_file.scenes
        
        # Filter by primary_tag_id
        scenes = [s for s in scenes if s.primary_tag_id == primary_tag_id]
        
        # Filter by status
        if status:
            scenes = [s for s in scenes if s.status == status]
        
        # Sort by usage_count descending
        scenes = sorted(scenes, key=lambda x: -x.usage_count)
        
        return SceneListResponse(scenes=scenes, total=len(scenes))
    
    def get_hot_scenes(self, limit: int = 10) -> List[Dict[str, Any]]:
        """Get hot scenes by usage count.
        
        Args:
            limit: Maximum number of scenes to return
            
        Returns:
            List of scene dictionaries
        """
        scenes_file = self._load_scenes_file()
        scenes = scenes_file.scenes
        
        # Filter active scenes
        active_scenes = [s for s in scenes if s.status == "active"]
        
        # Sort by usage_count descending
        sorted_scenes = sorted(active_scenes, key=lambda x: -x.usage_count)
        
        # Take top N
        top_scenes = sorted_scenes[:limit]
        
        # Convert to dict for JSON serialization
        return [scene.model_dump(exclude_none=True) for scene in top_scenes]

