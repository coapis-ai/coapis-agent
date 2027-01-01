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

"""跨 Agent 进化引擎 — AB 桶管理 + AI 关键字提取 + 搜索聚合 + 评审晋升。

与 Agent 内部进化（EvolutionEngine）的区别:
- EvolutionEngine: Agent 内部经验提取 → 个人记忆（Level-3 内部）
- CrossAgentEvolution: 跨 Agent 经验聚合 → AI 评审 → 晋升到全局基础层

核心流程:
1. 经验上报 → B 桶（待审核）
2. AI 提取关键字 → 搜索相似经验
3. 相似经验聚合 → AI 评审
4. 评审通过 → A 桶（已纳入）+ 写入全局基础层
"""
from __future__ import annotations

import asyncio
import json
import logging
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Optional

from ..utils.file_lock import safe_read_json, safe_write_json

logger = logging.getLogger(__name__)


# =========================================================================
# 配置
# =========================================================================

@dataclass
class CrossAgentEvolutionConfig:
    """进化引擎配置（全部可配置）。"""
    enabled: bool = True
    promotion_threshold: int = 3          # 多少条相似经验触发评审
    cold_start_threshold: int = 2         # 冷启动期（经验数<50）降低阈值
    review_interval_minutes: int = 30     # 后台评审间隔（分钟）
    bucket_a_capacity: int = 200          # A 桶最大容量
    bucket_b_capacity: int = 2000         # B 桶最大容量
    archive_ttl_days: int = 180           # 归档保留天数
    min_confidence: float = 0.6           # 经验上报最低置信度
    max_keywords: int = 5                 # 每条经验最多提取关键字数
    similarity_threshold: float = 0.5     # Jaccard 相似度阈值


# =========================================================================
# 数据模型
# =========================================================================

@dataclass
class ExperienceEntry:
    """经验条目（直接存 JSON，不预设 KV 归类）。"""
    id: str = field(default_factory=lambda: str(uuid.uuid4()))
    content: str = ""                      # 经验原文
    category: str = "general"              # 分类
    source_user: str = ""                  # 来源用户
    source_agent: str = ""                 # 来源 Agent ID
    agent_level: str = "global"            # 来源 Agent 类型（global/user）
    confidence: float = 0.5                # 置信度
    created_at: str = field(default_factory=lambda: datetime.now().isoformat())
    bucket: str = "B"                      # 所在桶（A=已纳入，B=待审核）
    status: str = "pending"                # pending/reviewed/promoted/archived/rejected
    keywords: list[str] = field(default_factory=list)  # AI 提取的关键字
    review_result: Optional[str] = None    # AI 评审结果
    # D4（2027-01-01 体检批）：基础设施级评审失败累计计数，随桶文件持久化。
    # 旧守卫只有周期内连续计数（内存），模型持续不可用时同一批条目跨周期
    # 反复烧 token；累计到 3 次熔断跳过该条目。
    infra_failures: int = 0
    is_generalizable: Optional[bool] = None  # 是否可泛化（适用于所有用户）
    needs_admin_confirm: bool = False      # 是否需要管理员确认
    admin_confirmed: bool = False          # 管理员是否已确认
    admin_confirmed_by: Optional[str] = None  # 确认人
    admin_confirmed_at: Optional[str] = None  # 确认时间
    # Promotion/Demotion tracking fields
    promoted_at: Optional[str] = None      # 晋升时间
    promoted_by: Optional[str] = None      # 晋升操作人
    promotion_comment: Optional[str] = None  # 晋升备注
    demotion_comment: Optional[str] = None   # 降级备注
    affected_users: list[str] = field(default_factory=list)  # 影响的用户列表
    affected_agents: list[str] = field(default_factory=list)  # 影响的 Agent 列表
    embedding: list[float] = field(default_factory=list)      # 语义向量 (embedding)

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "content": self.content,
            "category": self.category,
            "source_user": self.source_user,
            "source_agent": self.source_agent,
            "agent_level": self.agent_level,
            "confidence": self.confidence,
            "created_at": self.created_at,
            "bucket": self.bucket,
            "status": self.status,
            "keywords": self.keywords,
            "review_result": self.review_result,
            "infra_failures": self.infra_failures,
            "is_generalizable": self.is_generalizable,
            "needs_admin_confirm": self.needs_admin_confirm,
            "admin_confirmed": self.admin_confirmed,
            "admin_confirmed_by": self.admin_confirmed_by,
            "admin_confirmed_at": self.admin_confirmed_at,
            "promoted_at": self.promoted_at,
            "promoted_by": self.promoted_by,
            "promotion_comment": self.promotion_comment,
            "demotion_comment": self.demotion_comment,
            "affected_users": self.affected_users,
            "affected_agents": self.affected_agents,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "ExperienceEntry":
        return cls(**{k: v for k, v in data.items() if k in cls.__dataclass_fields__})


# =========================================================================
# 核心引擎
# =========================================================================

class ReviewLLMClient:
    """评审 LLM 适配器（2026-12-24）。

    评审/关键词抽取代码的契约要求 model 对象提供：
      1. ``.chat.completions.create(...)`` — 由 workspace 的 AsyncOpenAI 客户端转发；
      2. ``._current_model`` — 模型名字符串。
    此前 workspace 直接注入原生 AsyncOpenAI 客户端（无 ``_current_model``），
    评审 LLM 调用全部抛 AttributeError，错误结果被当作评审结论
    （should_promote=False）导致 B 桶条目被逐条归档（实测单周期 29/30 软消费）。
    本适配器把两者组装成满足契约的对象。
    """

    def __init__(self, client, model_name):
        self._client = client
        self._current_model = model_name or ""

    @property
    def chat(self):
        return self._client.chat


class CrossAgentEvolution:
    """
    跨 Agent 进化引擎（后台服务）。

    职责:
    1. AB 桶管理（JSON 文件存储，容量限制）
    2. AI 关键字提取
    3. 搜索模式聚合（关键词匹配，Jaccard 相似度）
    4. AI 评审（LLM 判断是否晋升）
    5. 晋升到全局基础层
    """

    def __init__(
        self,
        data_dir: str | Path,
        model: Any = None,                # LLM client (AsyncOpenAI)
        config: CrossAgentEvolutionConfig | None = None,
        foundation_manager: Any = None,   # 全局基础层管理器
    ):
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        
        self.model = model
        self.config = config or CrossAgentEvolutionConfig()
        self.foundation_manager = foundation_manager
        
        # 桶数据（内存缓存，定期持久化）
        self._bucket_a: list[ExperienceEntry] = []
        self._bucket_b: list[ExperienceEntry] = []
        self._foundation: list[ExperienceEntry] = []  # 全局基础层（独立存储）
        self._review_log: list[dict] = []
        
        # 异步锁（防止并发桶操作导致数据不一致）
        self._lock: asyncio.Lock = asyncio.Lock()
        
        # 持久化文件路径
        self._bucket_a_file = self.data_dir / "bucket_a.json"
        self._bucket_b_file = self.data_dir / "bucket_b.json"
        self._foundation_file = self.data_dir / "foundation.json"
        self._review_log_file = self.data_dir / "review_log.json"
        self._archive_dir = self.data_dir / "archive"
        self._archive_dir.mkdir(parents=True, exist_ok=True)
        
        # 加载已有数据
        self._load_buckets()
        self._load_foundation()
        
        # 定时评审任务
        self._review_task: Optional[asyncio.Task] = None
        
        logger.info(
            "CrossAgentEvolution: initialized (A=%d, B=%d, enabled=%s)",
            len(self._bucket_a), len(self._bucket_b), self.config.enabled,
        )

    # ------------------------------------------------------------------
    # Property accessors for external use (routes, APIs)
    # ------------------------------------------------------------------

    @property
    def bucket_a(self) -> list[ExperienceEntry]:
        """Bucket A entries (public accessor)."""
        return self._bucket_a

    @property
    def bucket_b(self) -> list[ExperienceEntry]:
        """Bucket B entries (public accessor)."""
        return self._bucket_b

    @property
    def bucket_a_count(self) -> int:
        return len(self._bucket_a)

    @property
    def bucket_b_count(self) -> int:
        return len(self._bucket_b)

    @property
    def review_log(self) -> list[dict]:
        return self._review_log

    @property
    def foundation(self) -> list[ExperienceEntry]:
        """Foundation layer entries (public accessor)."""
        return self._foundation

    @property
    def foundation_count(self) -> int:
        return len(self._foundation)

    # ------------------------------------------------------------------
    # 经验上报
    # ------------------------------------------------------------------

    def report_experience(
        self,
        content: str,
        category: str = "general",
        source_user: str = "",
        agent_level: str = "global",
        confidence: float = 0.5,
    ) -> ExperienceEntry:
        """
        上报经验到 B 桶（待审核）。

        Args:
            content: 经验原文
            category: 分类（skill/preference/behavior/domain）
            source_user: 来源用户
            agent_level: 来源 Agent 类型（global/user）
            confidence: 置信度

        Returns:
            创建的 ExperienceEntry
        """
        if not self.config.enabled:
            logger.debug("CrossAgentEvolution: disabled, skipping report")
            return ExperienceEntry()

        # 低质量自动降级：置信度 < 0.3 直接标记 archived（优先于 min_confidence 过滤）
        if confidence < 0.3:
            entry = ExperienceEntry(
                content=content, category=category, source_user=source_user,
                agent_level=agent_level, confidence=confidence,
                bucket="B", status="archived",
            )
            logger.info(
                "CrossAgentEvolution: auto-archived low quality (id=%s, conf=%.2f)",
                entry.id[:8], confidence,
            )
            return entry

        if confidence < self.config.min_confidence:
            logger.debug(
                "CrossAgentEvolution: confidence %.2f < %.2f, skipping",
                confidence, self.config.min_confidence,
            )
            return ExperienceEntry()
        
        entry = ExperienceEntry(
            content=content,
            category=category,
            source_user=source_user,
            agent_level=agent_level,
            confidence=confidence,
            bucket="B",
            status="pending",
        )
        
        # 检查 B 桶容量
        if len(self._bucket_b) >= self.config.bucket_b_capacity:
            self._evict_oldest_from_bucket_b()
        
        self._bucket_b.append(entry)
        self._save_bucket_b()
        
        logger.info(
            "CrossAgentEvolution: reported experience (id=%s, user=%s, bucket=%s)",
            entry.id[:8], source_user, entry.bucket,
        )
        
        return entry

    def report_trigger_enhancement(
        self,
        skill_name: str,
        trigger_keyword: str,
        signal_type: str,
        source_user: str = "",
        confidence: float = 0.7,
    ) -> ExperienceEntry:
        """上报触发词优化信号到跨 Agent 进化系统。

        当 ≥3 个用户独立提出相同的触发词优化（添加/移除），该优化可晋升为全局。

        Args:
            skill_name: 目标技能名
            trigger_keyword: 触发词关键词
            signal_type: "false_positive" (建议移除) 或 "false_negative" (建议添加)
            source_user: 来源用户
            confidence: 置信度
        """
        content = json.dumps({
            "skill_name": skill_name,
            "trigger_keyword": trigger_keyword,
            "signal_type": signal_type,
        }, ensure_ascii=False)

        entry = ExperienceEntry(
            content=content,
            category="trigger_enhancement",
            source_user=source_user,
            confidence=confidence,
            bucket="B",
            status="pending",
        )
        entry.keywords = [skill_name, trigger_keyword, signal_type]

        if len(self._bucket_b) >= self.config.bucket_b_capacity:
            self._evict_oldest_from_bucket_b()

        self._bucket_b.append(entry)
        self._save_bucket_b()

        logger.info(
            "CrossAgentEvolution: reported trigger enhancement (id=%s, skill=%s, kw=%s, type=%s, user=%s)",
            entry.id[:8], skill_name, trigger_keyword, signal_type, source_user,
        )
        return entry

    def report_skill_improvement(
        self,
        skill_name: str,
        improvement_type: str,
        description: str,
        source_user: str = "",
        confidence: float = 0.7,
    ) -> ExperienceEntry:
        """上报技能改进经验到跨 Agent 进化系统。

        Args:
            skill_name: 技能名
            improvement_type: 改进类型 (content_improvement / trigger_enhanced / version_bumped)
            description: 改进描述
            source_user: 来源用户
            confidence: 置信度
        """
        content = json.dumps({
            "skill_name": skill_name,
            "improvement_type": improvement_type,
            "description": description,
        }, ensure_ascii=False)

        entry = ExperienceEntry(
            content=content,
            category="skill_improvement",
            source_user=source_user,
            confidence=confidence,
            bucket="B",
            status="pending",
        )
        entry.keywords = [skill_name, improvement_type]

        if len(self._bucket_b) >= self.config.bucket_b_capacity:
            self._evict_oldest_from_bucket_b()

        self._bucket_b.append(entry)
        self._save_bucket_b()

        logger.info(
            "CrossAgentEvolution: reported skill improvement (id=%s, skill=%s, type=%s)",
            entry.id[:8], skill_name, improvement_type,
        )
        return entry

    def aggregate_trigger_enhancements(
        self,
        skill_name: str,
        signal_type: str = None,
    ) -> list[dict]:
        """聚合跨用户的触发词优化信号。

        当 ≥3 个不同用户独立提出相同的触发词优化时，返回可晋升的优化列表。

        Returns:
            [{"keyword": str, "signal_type": str, "user_count": int, "users": [str], "promotable": bool}]
        """
        keyword_signals: dict[str, dict] = {}

        # 扫描 B 桶中所有 trigger_enhancement 类型的经验
        for entry in self._bucket_b + self._bucket_a:
            if entry.category != "trigger_enhancement":
                continue
            try:
                data = json.loads(entry.content)
            except (json.JSONDecodeError, TypeError):
                continue

            if data.get("skill_name") != skill_name:
                continue
            if signal_type and data.get("signal_type") != signal_type:
                continue

            kw = data.get("trigger_keyword", "")
            sig_type = data.get("signal_type", "")
            key = f"{kw}:{sig_type}"

            if key not in keyword_signals:
                keyword_signals[key] = {
                    "keyword": kw,
                    "signal_type": sig_type,
                    "users": set(),
                    "count": 0,
                }
            keyword_signals[key]["users"].add(entry.source_user or "anonymous")
            keyword_signals[key]["count"] += 1

        # 转换为可序列化格式
        threshold = self.config.promotion_threshold
        results = []
        for key, info in keyword_signals.items():
            results.append({
                "keyword": info["keyword"],
                "signal_type": info["signal_type"],
                "user_count": len(info["users"]),
                "users": sorted(info["users"]),
                "total_reports": info["count"],
                "promotable": len(info["users"]) >= threshold,
            })

        results.sort(key=lambda x: x["user_count"], reverse=True)
        return results

    # ------------------------------------------------------------------
    # AI 关键字提取
    # ------------------------------------------------------------------

    async def _extract_keywords(self, entry: ExperienceEntry) -> list[str]:
        """使用 AI 提取经验关键字，失败时回退到规则提取。"""
        # 优先尝试 AI 提取
        if self.model:
            try:
                prompt = (
                    f"请为以下经验提取 {self.config.max_keywords} 个关键字，用于后续搜索相似经验。\n"
                    f"\n"
                    f"经验: {entry.content}\n"
                    f"分类: {entry.category}\n"
                    f"\n"
                    f"要求:\n"
                    f"- 使用中文或英文关键词\n"
                    f"- 选择最能代表经验本质的词\n"
                    f"- 避免过于通用的词（如'问题''方法'）\n"
                    f"\n"
                    f"返回纯 JSON 数组格式: [\"keyword1\", \"keyword2\", ...]"
                )
                
                response = await self.model.chat.completions.create(
                    model=self.model._current_model or "default",
                    messages=[{"role": "user", "content": prompt}],
                    temperature=0.1,
                    # 故意不传 max_tokens：小预算会被推理 token 吃光，关键词 JSON 会静默截断
                )
                
                text = response.choices[0].message.content.strip()
                # 兼容推理字段：OpenAI 兼容服务（Qwen/DeepSeek 等）实际放的是
                # reasoning_content；旧写法只探 reasoning 恒为假，推理吃光预算时完全看不见
                if not text:
                    _rm = response.choices[0].message
                    for _attr in ("reasoning_content", "reasoning"):
                        _v = getattr(_rm, _attr, None)
                        if _v:
                            text = _v
                            break
                
                # 提取 JSON 数组
                start = text.find("[")
                end = text.rfind("]") + 1
                if start >= 0 and end > start:
                    keywords = json.loads(text[start:end])
                    if keywords:
                        return keywords[:self.config.max_keywords]
                
                logger.warning("CrossAgentEvolution: keyword extraction failed to parse JSON, falling back to rule-based")
            except Exception as e:
                logger.warning("CrossAgentEvolution: AI keyword extraction error: %s, falling back to rule-based", e)
        
        # 回退：规则关键字提取（基于常见中文/英文分词）
        return self._rule_based_keywords(entry)

    def _rule_based_keywords(self, entry: ExperienceEntry) -> list[str]:
        """规则关键字提取（不依赖 LLM）。"""
        import re
        import jieba
        
        text = entry.content
        # 移除标点符号
        text = re.sub(r'[^\w\s]', '', text)
        
        try:
            # 使用 jieba 分词
            words = list(jieba.cut(text))
            # 过滤停用词和单字符
            STOP_WORDS = {
                '的', '了', '在', '是', '我', '有', '和', '就', '不', '人', '都', '一',
                '一个', '上', '也', '很', '到', '说', '要', '去', '你', '会', '着', '个',
                'that', 'the', 'a', 'an', 'is', 'are', 'was', 'were', 'be', 'been',
                'being', 'have', 'has', 'had', 'do', 'does', 'did', 'will', 'would',
                'could', 'should', 'may', 'might', 'can', 'shall', 'to', 'of', 'in',
                'for', 'on', 'with', 'at', 'by', 'from', 'as', 'into', 'through',
                'during', 'before', 'after', 'above', 'below', 'between', 'under',
            }
            keywords = [w for w in words if len(w) > 1 and w.lower() not in STOP_WORDS]
            return list(set(keywords))[:self.config.max_keywords]
        except ImportError:
            # jieba 未安装，使用简单分词
            words = re.findall(r'\w{2,}', text)
            return list(set(words))[:self.config.max_keywords]

    # ------------------------------------------------------------------
    # 搜索模式聚合（语义相似度 + Jaccard 降级）
    # ------------------------------------------------------------------

    def _generate_text_embedding(self, text: str) -> list[float]:
        """基于字符 n-gram 频率生成文本向量（轻量级，无需外部 API）。

        用 bigram/unigram 频率映射到固定维度，通过哈希分散。
        可通过 override 方法替换为真实向量。
        """
        import hashlib
        import math

        if not text:
            return []

        # 提取 token（中文按字+bigram，英文按字符）
        chars = []
        for ch in text:
            if ch.strip():
                chars.append(ch.lower())

        if not chars:
            return []

        dim = 128
        vec = [0.0] * dim

        # unigram 频率
        for ch in chars:
            h = hashlib.md5(ch.encode("utf-8")).digest()
            idx = h[0] % dim
            vec[idx] += 1.0

        # bigram 频率（更强的语义信号）
        for i in range(len(chars) - 1):
            bg = chars[i] + chars[i + 1]
            h = hashlib.md5(bg.encode("utf-8")).digest()
            idx = h[0] % dim
            vec[idx] += 2.0  # bigram 权重更高

        # trigram
        for i in range(len(chars) - 2):
            tg = chars[i] + chars[i + 1] + chars[i + 2]
            h = hashlib.md5(tg.encode("utf-8")).digest()
            idx = h[0] % dim
            vec[idx] += 3.0

        # L2 归一化
        norm = math.sqrt(sum(v * v for v in vec))
        if norm > 0:
            vec = [v / norm for v in vec]

        return vec

    @staticmethod
    def _cosine_similarity(vec1: list[float], vec2: list[float]) -> float:
        """计算两个向量的余弦相似度。"""
        if not vec1 or not vec2 or len(vec1) != len(vec2):
            return 0.0
        dot = sum(a * b for a, b in zip(vec1, vec2))
        norm1 = sum(a * a for a in vec1) ** 0.5
        norm2 = sum(b * b for b in vec2) ** 0.5
        if norm1 == 0 or norm2 == 0:
            return 0.0
        return dot / (norm1 * norm2)

    def _jaccard_similarity(self, keywords1: list[str], keywords2: list[str]) -> float:
        """计算两个关键字列表的 Jaccard 相似度（降级方案）。"""
        if not keywords1 or not keywords2:
            return 0.0
        set1 = set(keywords1)
        set2 = set(keywords2)
        intersection = set1 & set2
        union = set1 | set2
        return len(intersection) / len(union) if union else 0.0

    def _find_similar_experiences(
        self,
        entry: ExperienceEntry,
        bucket: list[ExperienceEntry] | None = None,
    ) -> list[ExperienceEntry]:
        """通过语义相似度找到相似经验（降级到 Jaccard）。"""
        search_bucket = bucket or self._bucket_b
        similar = []

        # 确保当前 entry 有 embedding
        if not entry.embedding:
            entry.embedding = self._generate_text_embedding(entry.content)

        use_embedding = bool(entry.embedding)

        for other in search_bucket:
            if other.id == entry.id:
                continue
            if other.status != "pending":
                continue

            if use_embedding and other.embedding:
                # 语义相似度
                if not other.embedding:
                    other.embedding = self._generate_text_embedding(other.content)
                similarity = self._cosine_similarity(entry.embedding, other.embedding)
            elif entry.keywords and other.keywords:
                # 降级到 Jaccard
                similarity = self._jaccard_similarity(entry.keywords, other.keywords)
            else:
                continue

            if similarity >= self.config.similarity_threshold:
                similar.append(other)

        return similar

    # ------------------------------------------------------------------
    # AI 评审
    # ------------------------------------------------------------------

    async def _review_experiences(
        self,
        entry: ExperienceEntry,
        similar: list[ExperienceEntry],
    ) -> dict:
        """
        使用 AI 评审经验是否值得晋升。

        Returns:
            {"same_pattern": bool, "should_promote": bool, "principle": str, "reason": str}
        """
        if not self.model:
            logger.warning("CrossAgentEvolution: no model available, skipping review")
            return {"same_pattern": False, "should_promote": False, "principle": "", "reason": "no model"}
        
        # 构建评审 Prompt
        experiences_text = ""
        for i, exp in enumerate([entry] + similar[:4], 1):
            experiences_text += (
                f"经验{i}: {exp.content}\n"
                f"用户: {exp.source_user}\n"
                f"分类: {exp.category}\n\n"
            )
        
        threshold = (
            self.config.cold_start_threshold
            if len(self._bucket_b) < 50
            else self.config.promotion_threshold
        )
        
        prompt = (
            f"你是 CoApis 系统的知识评审员。\n"
            f"\n"
            f"以下 {len([entry] + similar)} 条经验都涉及相似模式:\n"
            f"\n"
            f"{experiences_text}"
            f"请判断:\n"
            f"1. 这些经验是否指向同一个真实模式？（是/否）\n"
            f"2. 这个模式是否值得成为全局基础原则？\n"
            f"   标准: 对绝大多数用户都有价值，且具备普适性\n"
            f"3. 这个模式是否可泛化——对来源用户之外的其他用户是否依然成立、"
            f"依然可用？拿不准一律答 no，宁可漏不可滥（答 yes 必须给出跨用户复用场景）：\n"
            f"4. 如果应该，请提炼核心原则（一句话，简洁准确）\n"
            f"5. 给出理由\n"
            f"\n"
            f"返回JSON: {{\n"
            f'  "same_pattern": "yes/no",\n'
            f'  "should_promote": "yes/no",\n'
            f'  "is_generalizable": "yes/no",\n'
            f'  "principle": "...",\n'
            f'  "reason": "..."}}'
        )
        
        try:
            response = await self.model.chat.completions.create(
                model=self.model._current_model or "default",
                messages=[{"role": "user", "content": prompt}],
                temperature=0.1,
                # D4（2027-01-01 体检批）：显式给足评审预算。旧实现「故意不传」
                # 依赖 provider 默认值，推理模型下默认预算被 reasoning token
                # 吃光（实测 finish_reason=length、正文空），评审 JSON 静默截断
                # 被当解析失败反复重试。8192 给推理与正文都留余量。
                max_tokens=8192,
            )
            
            _msg = response.choices[0].message
            text = (_msg.content or "").strip()
            # 提取 JSON
            start = text.find("{")
            end = text.rfind("}") + 1
            if start >= 0 and end > start:
                result = json.loads(text[start:end])
                return {
                    "same_pattern": result.get("same_pattern", "no") == "yes",
                    "should_promote": result.get("should_promote", "no") == "yes",
                    "is_generalizable": result.get("is_generalizable", "no") == "yes",
                    "principle": result.get("principle", ""),
                    "reason": result.get("reason", ""),
                }
            
            logger.warning(
                "CrossAgentEvolution: review response not JSON - finish_reason=%s "
                "content_empty=%s has_reasoning=%s reasoning_chars=%d head=%r",
                getattr(response.choices[0], "finish_reason", "?"),
                not text,
                bool(getattr(_msg, "reasoning_content", None) or getattr(_msg, "reasoning", None)),
                len(getattr(_msg, "reasoning_content", None) or getattr(_msg, "reasoning", None) or ""),
                text[:80],
            )
            return {
                "same_pattern": False,
                "should_promote": False,
                "principle": "",
                "reason": "parse error",
                "_infra_error": True,
            }
            
        except Exception as e:
            logger.error("CrossAgentEvolution: review error: %s", e)
            return {
                "same_pattern": False,
                "should_promote": False,
                "principle": "",
                "reason": str(e),
                "_infra_error": True,
            }

    async def _llm_auto_review(
        self,
        entry: ExperienceEntry,
        first_review: dict,
    ) -> dict:
        """L1 LLM 自动审核：二次审核中置信度经验，决定是否晋升。

        Returns:
            {"approve": bool, "reason": str, "confidence": float}
        """
        if not self.model:
            return {"approve": False, "reason": "no model available", "confidence": 0.0}

        prompt = (
            f"你是 CoApis 系统的自动审核员。请审核以下经验是否应该晋升到全局知识库。\n\n"
            f"经验内容: {entry.content}\n"
            f"来源用户: {entry.source_user}\n"
            f"分类: {entry.category}\n"
            f"置信度: {entry.confidence}\n"
            f"首次评审理由: {first_review.get('reason', '')}\n"
            f"提炼原则: {first_review.get('principle', '')}\n\n"
            f"审核标准:\n"
            f"1. 内容是否准确、无误导？\n"
            f"2. 是否对多数用户有价值？\n"
            f"3. 是否与已有全局知识冲突？\n\n"
            f'返回JSON: {{"approve": "yes/no", "reason": "...", "confidence": 0.0-1.0}}'
        )

        try:
            response = await self.model.chat.completions.create(
                model=self.model._current_model or "default",
                messages=[{"role": "user", "content": prompt}],
                temperature=0.1,
                # 故意不传 max_tokens：小预算会被推理 token 吃光，审核 JSON 会静默截断
            )
            text = response.choices[0].message.content.strip()
            start = text.find("{")
            end = text.rfind("}") + 1
            if start >= 0 and end > start:
                result = json.loads(text[start:end])
                return {
                    "approve": result.get("approve", "no") == "yes",
                    "reason": result.get("reason", ""),
                    "confidence": float(result.get("confidence", 0.5)),
                }
            return {"approve": False, "reason": "parse error", "confidence": 0.0}
        except Exception as e:
            logger.error("CrossAgentEvolution: llm_auto_review error: %s", e)
            return {"approve": False, "reason": str(e), "confidence": 0.0}

    # ------------------------------------------------------------------
    # 定时评审周期
    # ------------------------------------------------------------------

    async def run_review_cycle(self) -> list[dict]:
        """
        执行一次评审周期。

        Returns:
            评审结果列表
        """
        if not self.config.enabled:
            return []
        
        # D4（2027-01-01 体检批）：评审熔断按条目持久化计数——模型持续
        # 不可用时同一批条目跨周期反复烧 token（实测 dev 空转数轮）。
        # 累计 infra_failures>=3 的条目本周期直接跳过，等模型恢复后人工
        # 重置（把计数归零即可重新排队）。
        pending = [e for e in self._bucket_b if e.status == "pending"]
        _skipped_burned = [e for e in pending if e.infra_failures >= 3]
        pending = [e for e in pending if e.infra_failures < 3]
        if _skipped_burned:
            logger.warning(
                "CrossAgentEvolution: %d pending entries skipped (review "
                "infra failures >= 3, persisted counter)", len(_skipped_burned))
        results = []
        
        logger.info(
            "CrossAgentEvolution: review cycle started (%d pending)",
            len(pending),
        )
        # D3（2027-01-01 体检批）：评审链路显式声明会话前缀，记账入口据此
        # 归到 evolution/background 来源，不再混进 chat。
        from coapis.config.session_context import set_current_session_id
        set_current_session_id(f"evolution:{uuid.uuid4().hex[:8]}")
        # 非破坏性守卫（2026-12-24）：LLM 不可用时整个周期必须跳过。
        # 旧实现把 LLM 调用异常当作评审结论（should_promote=False），
        # else 分支会逐条归档 B 桶条目并污染 review_result 字段
        #（实测单周期 29/30 条被软消费）。铁律：基础设施故障不得消费数据。
        if self.model is None or not getattr(self.model, "_current_model", None):
            logger.warning(
                "CrossAgentEvolution: review cycle skipped - LLM review model not usable; "
                "%d pending entries left untouched",
                len(pending),
            )
            return []
        
        reviewed_ids = set()
        infra_failures = 0
        
        for entry in pending:
            if entry.id in reviewed_ids:
                continue
            
            # 1. 提取关键字
            if not entry.keywords:
                entry.keywords = await self._extract_keywords(entry)
            
            # 2. 搜索相似经验
            similar = self._find_similar_experiences(entry)
            
            # 3. 判断是否达到评审阈值
            threshold = (
                self.config.cold_start_threshold
                if len(self._bucket_b) < 50
                else self.config.promotion_threshold
            )
            
            if len(similar) + 1 < threshold:
                continue  # 相似经验不足，跳过
            
            # 4. AI 评审
            review_result = await self._review_experiences(entry, similar)
            # 非破坏性消费守卫（F1，2026-12-24）：LLM 异常/解析失败等基础设施级
            # 故障不得当作评审结论消费条目——保持 pending；连续 3 次熔断整周期。
            if review_result.get("_infra_error"):
                infra_failures += 1
                entry.infra_failures += 1  # D4：持久化计数，跨周期熔断
                logger.warning(
                    "CrossAgentEvolution: review infra error for entry %s - kept pending "
                    "(reason=%s, consecutive=%d, entry_total=%d)",
                    entry.id[:8], review_result.get("reason", ""),
                    infra_failures, entry.infra_failures,
                )
                if infra_failures >= 3:
                    logger.error(
                        "CrossAgentEvolution: %d consecutive infra failures - cycle aborted, "
                        "remaining entries untouched", infra_failures,
                    )
                    break
                continue
            infra_failures = 0
            
            # 5. 处理评审结果
            entry.review_result = json.dumps(review_result, ensure_ascii=False)
            is_generalizable = review_result.get("is_generalizable", False)
            entry.is_generalizable = is_generalizable
            
            if review_result.get("should_promote"):
                # ── 风险分级 ──
                from ..constant import AUTO_APPROVE_CONFIDENCE
                confidence = entry.confidence
                llm_approve = review_result.get("should_promote", False)

                if is_generalizable and confidence >= AUTO_APPROVE_CONFIDENCE:
                    # L0: 可泛化 + 高置信度 → 自动晋升到基础层
                    self.promote_to_foundation(
                        experience_id=entry.id,
                        promoted_by="auto_L0",
                        comment=f"自动晋升: 置信度{confidence:.2f}≥{AUTO_APPROVE_CONFIDENCE}",
                    )
                    self._bucket_b.remove(entry)
                    risk_level = "L0"
                    review_method = "auto"
                    logger.info(
                        "CrossAgentEvolution: L0 auto-promote (id=%s, confidence=%.2f)",
                        entry.id[:8], confidence,
                    )
                elif is_generalizable and confidence >= self.config.min_confidence:
                    # L1: 可泛化 + 中置信度 → LLM 二次审核后自动执行
                    llm_review = await self._llm_auto_review(entry, review_result)
                    self._bucket_b.remove(entry)
                    if llm_review.get("approve"):
                        self.promote_to_foundation(
                            experience_id=entry.id,
                            promoted_by="llm_L1",
                            comment=f"LLM审核通过: {llm_review.get('reason', '')}",
                        )
                        risk_level = "L1"
                        review_method = "llm"
                        logger.info(
                            "CrossAgentEvolution: L1 llm-approved (id=%s)",
                            entry.id[:8],
                        )
                    else:
                        entry.status = "archived"
                        self._archive_entry(entry)
                        risk_level = "L1"
                        review_method = "llm"
                        logger.info(
                            "CrossAgentEvolution: L1 llm-rejected (id=%s, reason=%s)",
                            entry.id[:8], llm_review.get("reason", ""),
                        )
                else:
                    # L2: 不可泛化 或 低置信度 → 管理员确认
                    entry.bucket = "A"
                    entry.status = "pending_admin_confirm"
                    entry.needs_admin_confirm = True
                    self._bucket_b.remove(entry)
                    self._bucket_a.append(entry)
                    risk_level = "L2"
                    review_method = "manual"
                    logger.info(
                        "CrossAgentEvolution: L2 needs admin confirm (id=%s, generalizable=%s, confidence=%.2f)",
                        entry.id[:8], is_generalizable, confidence,
                    )

                # 审计日志
                try:
                    from .audit_logger import get_audit_logger, AuditEntry
                    get_audit_logger().log(AuditEntry(
                        change_type="promote" if risk_level != "L1" or review_method == "llm" else "delete",
                        target_type="experience",
                        target_id=entry.id,
                        risk_level=risk_level,
                        review_method=review_method,
                        decision="approved" if risk_level in ("L0", "L1") else "pending",
                        reason=review_result.get("reason", ""),
                        content_before=entry.content[:500],
                        content_after="[foundation]" if risk_level in ("L0", "L1") else "[pending_admin]",
                        source_user=entry.source_user,
                        source_agent=entry.source_agent,
                        rollback_available=(risk_level in ("L0", "L1")),
                    ))
                except Exception:
                    pass
                
                # 标记相似条目为已评审
                for s in similar:
                    s.status = "reviewed"
                    reviewed_ids.add(s.id)
            else:
                # 归档
                entry.status = "archived"
                self._archive_entry(entry)
                
                logger.info(
                    "CrossAgentEvolution: archived experience (id=%s, reason=%s)",
                    entry.id[:8], review_result.get("reason", ""),
                )
            
            # 记录评审日志
            self._review_log.append({
                "timestamp": datetime.now().isoformat(),
                "entry_id": entry.id,
                "result": review_result,
                "similar_count": len(similar),
            })
            
            results.append({
                "entry_id": entry.id,
                "promoted": review_result.get("should_promote", False),
                "principle": review_result.get("principle", ""),
                "reason": review_result.get("reason", ""),
            })
        
        # 持久化
        self._save_bucket_a()
        self._save_bucket_b()
        self._save_review_log()
        
        logger.info(
            "CrossAgentEvolution: review cycle completed (%d promoted, %d archived)",
            sum(1 for r in results if r["promoted"]),
            sum(1 for r in results if not r["promoted"]),
        )
        
        return results

    # ------------------------------------------------------------------
    # 定时任务管理
    # ------------------------------------------------------------------

    async def _periodic_review_loop(self):
        """后台定时评审循环。"""
        while self.config.enabled:
            await asyncio.sleep(self.config.review_interval_minutes * 60)
            try:
                await self.run_review_cycle()
            except Exception as e:
                logger.error("CrossAgentEvolution: periodic review error: %s", e)

    def start_periodic_review(self) -> None:
        """启动后台定时评审任务。"""
        if self._review_task and not self._review_task.done():
            logger.warning("CrossAgentEvolution: periodic review already running")
            return
        
        self._review_task = asyncio.create_task(self._periodic_review_loop())
        logger.info("CrossAgentEvolution: periodic review started")

    def stop_periodic_review(self) -> None:
        """停止后台定时评审任务。"""
        if self._review_task:
            self._review_task.cancel()
            self._review_task = None
            logger.info("CrossAgentEvolution: periodic review stopped")

    # ------------------------------------------------------------------
    # 晋升/降级
    # ------------------------------------------------------------------

    def promote_to_foundation(
        self,
        experience_id: str,
        promoted_by: str = "",
        comment: str = "",
    ) -> ExperienceEntry | None:
        """从 Bucket A 晋升经验到全局基础层。"""
        exp = next((e for e in self._bucket_a if e.id == experience_id), None)
        if not exp:
            logger.warning("CrossAgentEvolution: promote failed - not found in A (id=%s)", experience_id[:8])
            return None

        # 设置晋升元数据
        exp.status = "promoted"
        exp.promoted_at = datetime.now().isoformat()
        exp.promoted_by = promoted_by
        exp.promotion_comment = comment
        exp.bucket = "foundation"

        # 从 A 桶移除并加入基础层
        self._bucket_a.remove(exp)
        self._foundation.append(exp)

        # 持久化
        self._save_bucket_a()
        self._save_foundation()

        # 审计日志
        try:
            from .audit_logger import get_audit_logger, AuditEntry
            get_audit_logger().log(AuditEntry(
                change_type="promote",
                target_type="experience",
                target_id=experience_id,
                risk_level="L1",
                review_method="auto" if not promoted_by else "manual",
                reviewer=promoted_by or "system",
                decision="approved",
                reason=comment or "晋升到全局基础层",
                content_before=exp.content[:500],
                content_after="[foundation]",
                source_user=exp.source_user,
                source_agent=exp.source_agent,
                rollback_available=True,
            ))
        except Exception:
            pass

        logger.info(
            "CrossAgentEvolution: promoted to foundation (id=%s, by=%s)",
            exp.id[:8], promoted_by,
        )
        return exp

    def demote_from_foundation(
        self,
        experience_id: str,
        comment: str = "",
    ) -> ExperienceEntry | None:
        """从全局基础层降级回 Bucket A。"""
        exp = next((e for e in self._foundation if e.id == experience_id), None)
        if not exp:
            logger.warning("CrossAgentEvolution: demote failed - not found in foundation (id=%s)", experience_id[:8])
            return None

        # 设置降级元数据
        exp.status = "reviewed"
        exp.demotion_comment = comment
        exp.bucket = "A"

        # 从基础层移除并加入 A 桶
        self._foundation.remove(exp)
        self._bucket_a.append(exp)

        # 持久化
        self._save_foundation()
        self._save_bucket_a()

        logger.info(
            "CrossAgentEvolution: demoted from foundation (id=%s)",
            exp.id[:8],
        )
        return exp

    # ------------------------------------------------------------------
    # 容量管理
    # ------------------------------------------------------------------

    def auto_review_and_promote(self) -> dict:
        """自动评审B桶经验并晋升到A桶。

        评审规则（纯阈值，不调LLM）：
        - confidence >= 0.7 → 晋升A桶
        - confidence < 0.5  → 丢弃归档
        - 其余保留等待更多证据

        A桶溢出时，最高置信度条目晋升Foundation。

        Returns:
            dict: {promoted, discarded, remaining, to_foundation}
        """
        if not self._bucket_b:
            return {"promoted": 0, "discarded": 0, "remaining": 0, "to_foundation": 0}

        promoted = 0
        discarded = 0
        remaining = []

        for exp in list(self._bucket_b):
            if exp.confidence >= 0.7:
                exp.bucket = "A"
                exp.status = "approved"
                exp.promoted_at = datetime.now().isoformat()
                self._bucket_a.append(exp)
                promoted += 1
            elif exp.confidence < 0.5:
                exp.status = "discarded"
                self._archive_entry(exp)
                discarded += 1
            else:
                remaining.append(exp)

        self._bucket_b = remaining

        # A桶溢出 → 最高置信度晋升Foundation
        to_foundation = 0
        if len(self._bucket_a) > self.config.bucket_a_capacity:
            self._bucket_a.sort(key=lambda e: e.confidence, reverse=True)
            # 方向修正（2026-12-29 审计阶段二 #7）：降序排序后头部才是最高
            # 置信度切片——旧代码切的是尾部（最低置信度），与文档规则完全
            # 相反。 同时晋升前过滤 needs_admin_confirm：待管理员确认的条目
            # 留在 A 桶头部等待，不得静默晋升 Foundation。
            excess = len(self._bucket_a) - self.config.bucket_a_capacity
            head, tail = self._bucket_a[:excess], self._bucket_a[excess:]
            promote_pool = [
                e for e in head if not e.needs_admin_confirm
            ]
            hold_pool = [e for e in head if e.needs_admin_confirm]
            self._bucket_a = hold_pool + tail
            for exp in promote_pool:
                exp.bucket = "foundation"
                exp.status = "promoted"
                exp.promoted_at = datetime.now().isoformat()
                self._foundation.append(exp)
                to_foundation += 1
            self._save_foundation()

        self._save_buckets()

        if promoted or discarded or to_foundation:
            logger.info(
                "CrossAgentEvolution: auto_review completed "
                "(promoted=%d, discarded=%d, remaining=%d, to_foundation=%d)",
                promoted, discarded, len(remaining), to_foundation,
            )

        return {
            "promoted": promoted,
            "discarded": discarded,
            "remaining": len(remaining),
            "to_foundation": to_foundation,
        }

    def _evict_oldest_from_bucket_b(self) -> ExperienceEntry | None:
        """B 桶满时淘汰最早的未审核条目。"""
        if not self._bucket_b:
            return None
        
        # 按创建时间排序，淘汰最早的
        self._bucket_b.sort(key=lambda e: e.created_at)
        evicted = self._bucket_b.pop(0)
        evicted.status = "archived"
        self._archive_entry(evicted)
        
        logger.info(
            "CrossAgentEvolution: evicted oldest from B bucket (id=%s)",
            evicted.id[:8],
        )
        
        return evicted

    def _evict_lowest_from_bucket_a(self) -> ExperienceEntry | None:
        """A 桶满时淘汰最低置信度的条目。"""
        if not self._bucket_a:
            return None
        
        # 按置信度排序，淘汰最低的
        self._bucket_a.sort(key=lambda e: e.confidence)
        evicted = self._bucket_a.pop(0)
        evicted.bucket = "B"
        evicted.status = "pending"
        self._bucket_b.append(evicted)
        
        logger.info(
            "CrossAgentEvolution: evicted lowest from A bucket (id=%s, confidence=%.2f)",
            evicted.id[:8], evicted.confidence,
        )
        
        return evicted

    # ------------------------------------------------------------------
    # 归档管理
    # ------------------------------------------------------------------

    def admin_confirm(self, entry_id: str, confirmed_by: str = "admin") -> bool:
        """管理员确认经验写入全局基础层。

        Args:
            entry_id: 经验条目 ID
            confirmed_by: 确认人

        Returns:
            是否确认成功
        """
        entry = None
        for e in self._bucket_a:
            if e.id == entry_id:
                entry = e
                break

        if not entry:
            logger.warning("admin_confirm: entry %s not found in bucket A", entry_id)
            return False

        entry.admin_confirmed = True
        entry.admin_confirmed_by = confirmed_by
        entry.admin_confirmed_at = datetime.now().isoformat()
        entry.needs_admin_confirm = False
        entry.status = "promoted"

        # 写入全局基础层
        if self.foundation_manager:
            try:
                principle = ""
                if entry.review_result:
                    try:
                        rr = json.loads(entry.review_result)
                        principle = rr.get("principle", entry.content)
                    except (json.JSONDecodeError, TypeError):
                        principle = entry.content
                else:
                    principle = entry.content

                self.foundation_manager.add_principle(
                    principle=principle,
                    source_entry=entry,
                    source_users=[entry.source_user] if entry.source_user else [],
                    category=entry.category,
                    review_reason=f"Admin confirmed by {confirmed_by}",
                )
                logger.info(
                    "admin_confirm: entry %s written to global foundation by %s",
                    entry_id[:8], confirmed_by,
                )
            except Exception as e:
                logger.warning("admin_confirm: failed to write to foundation: %s", e)

        self._save_buckets()
        return True

    def admin_reject(self, entry_id: str, rejected_by: str = "admin", reason: str = "") -> bool:
        """管理员拒绝经验晋升。"""
        entry = None
        for e in self._bucket_a:
            if e.id == entry_id:
                entry = e
                break

        if not entry:
            return False

        entry.status = "rejected"
        entry.admin_confirmed = False
        entry.admin_confirmed_by = rejected_by
        entry.admin_confirmed_at = datetime.now().isoformat()
        entry.demotion_comment = reason or f"Rejected by {rejected_by}"
        self._bucket_a.remove(entry)
        self._archive_entry(entry)
        self._save_buckets()
        logger.info("admin_reject: entry %s rejected by %s", entry_id[:8], rejected_by)
        # 审计日志
        try:
            from .audit_logger import get_audit_logger, AuditEntry
            get_audit_logger().log(AuditEntry(
                change_type="delete", target_type="experience", target_id=entry_id,
                risk_level="L2", review_method="manual", reviewer=rejected_by,
                decision="rejected", reason=reason or f"管理员拒绝: {rejected_by}",
                content_before=entry.content[:500],
                source_user=entry.source_user, source_agent=entry.source_agent,
            ))
        except Exception:
            pass
        return True

    def get_pending_confirmations(self) -> list[ExperienceEntry]:
        """获取待管理员确认的经验条目。"""
        return [e for e in self._bucket_a if e.needs_admin_confirm]

    def _archive_entry(self, entry: ExperienceEntry) -> None:
        """归档经验条目。"""
        archive_file = self._archive_dir / f"archived_{datetime.now().strftime('%Y%m')}.json"
        
        entries = []
        if archive_file.exists():
            with open(archive_file, "r", encoding="utf-8") as f:
                entries = json.load(f)
        
        entries.append(entry.to_dict())
        
        with open(archive_file, "w", encoding="utf-8") as f:
            json.dump(entries, f, ensure_ascii=False, indent=2)

    def cleanup_expired_archives(self) -> int:
        """清理过期归档（超过 archive_ttl_days 天）。"""
        cutoff = datetime.now() - timedelta(days=self.config.archive_ttl_days)
        cleaned = 0
        
        for archive_file in self._archive_dir.glob("archived_*.json"):
            # 从文件名提取月份
            month_str = archive_file.stem.replace("archived_", "")
            if len(month_str) == 6:
                archive_date = datetime.strptime(month_str, "%Y%m")
                if archive_date < cutoff:
                    archive_file.unlink()
                    cleaned += 1
        
        if cleaned:
            logger.info("CrossAgentEvolution: cleaned %d expired archives", cleaned)
        
        return cleaned

    # ------------------------------------------------------------------
    # 持久化
    # ------------------------------------------------------------------

    def _load_buckets(self) -> None:
        """从文件加载桶数据。"""
        data_a = safe_read_json(self._bucket_a_file, default=[])
        if data_a:
            self._bucket_a = [ExperienceEntry.from_dict(d) for d in data_a]
        
        data_b = safe_read_json(self._bucket_b_file, default=[])
        if data_b:
            self._bucket_b = [ExperienceEntry.from_dict(d) for d in data_b]
        
        self._review_log = safe_read_json(self._review_log_file, default=[])

    def _load_foundation(self) -> None:
        """从文件加载基础层数据。"""
        data = safe_read_json(self._foundation_file, default=[])
        if data:
            self._foundation = [ExperienceEntry.from_dict(d) for d in data]
            logger.info("CrossAgentEvolution: loaded %d foundation entries", len(self._foundation))

    def _save_foundation(self) -> None:
        """保存基础层到文件。"""
        safe_write_json(self._foundation_file, [e.to_dict() for e in self._foundation])

    def _save_bucket_a(self) -> None:
        """保存 A 桶到文件。"""
        safe_write_json(self._bucket_a_file, [e.to_dict() for e in self._bucket_a])

    def _save_bucket_b(self) -> None:
        """保存 B 桶到文件。"""
        safe_write_json(self._bucket_b_file, [e.to_dict() for e in self._bucket_b])

    def _save_buckets(self) -> None:
        """同时持久化 A、B 两桶。

        2026-12-24 根因修复：本方法此前缺失，但 auto_review_and_promote 与
        admin_confirm / admin_reject 共三处调用它，导致每次调用都在最后落盘行
        抛 AttributeError，异常被上层日志吞没 —— B 桶高置信度经验因此永远
        无法持久化（实测 10 条 confidence>=0.7 卡死数周、A 桶恒空）。
        """
        self._save_bucket_a()
        self._save_bucket_b()

    def _save_review_log(self) -> None:
        """保存评审日志到文件。"""
        safe_write_json(self._review_log_file, self._review_log)

    # ------------------------------------------------------------------
    # 查询接口
    # ------------------------------------------------------------------

    def get_bucket_stats(self) -> dict:
        """获取桶统计信息。"""
        return {
            "bucket_a": {
                "total": len(self._bucket_a),
                "capacity": self.config.bucket_a_capacity,
                "by_category": self._count_by_category(self._bucket_a),
                "by_status": self._count_by_status(self._bucket_a),
            },
            "bucket_b": {
                "total": len(self._bucket_b),
                "capacity": self.config.bucket_b_capacity,
                "pending": sum(1 for e in self._bucket_b if e.status == "pending"),
                "by_category": self._count_by_category(self._bucket_b),
                "by_status": self._count_by_status(self._bucket_b),
            },
            "foundation": {
                "total": len(self._foundation),
                "by_category": self._count_by_category(self._foundation),
                "by_status": self._count_by_status(self._foundation),
            },
            "review_log": {
                "total": len(self._review_log),
            },
        }

    def _count_by_category(self, entries: list[ExperienceEntry]) -> dict:
        result = {}
        for e in entries:
            result[e.category] = result.get(e.category, 0) + 1
        return result

    def _count_by_status(self, entries: list[ExperienceEntry]) -> dict:
        result = {}
        for e in entries:
            result[e.status] = result.get(e.status, 0) + 1
        return result

    def get_entries(self, bucket: str = "B", status: str | None = None) -> list[ExperienceEntry]:
        """获取桶中的经验条目。"""
        entries = self._bucket_a if bucket == "A" else self._bucket_b
        if status:
            entries = [e for e in entries if e.status == status]
        return entries


# =========================================================================
# 全局单例工厂
# =========================================================================

_global_instance: CrossAgentEvolution | None = None


def get_global_cross_agent_evolution() -> CrossAgentEvolution | None:
    """获取全局共享的 CrossAgentEvolution 实例（单例）。"""
    return _global_instance


def init_global_cross_agent_evolution(
    model: Any = None,
    config: CrossAgentEvolutionConfig | None = None,
    foundation_manager: Any = None,
) -> CrossAgentEvolution:
    """初始化全局共享的 CrossAgentEvolution。

    数据目录统一使用 system/evolution/cross_evolution/，
    所有全局 agent 共享同一个实例（AB 桶数据不再分散）。
    """
    global _global_instance
    if _global_instance is not None:
        # 更新 model 和 foundation_manager（启动后才可用）
        if model is not None:
            _global_instance.model = model
        if foundation_manager is not None:
            _global_instance.foundation_manager = foundation_manager
        return _global_instance

    from ..evolution.paths import cross_evolution_dir
    data_dir = cross_evolution_dir()
    data_dir.mkdir(parents=True, exist_ok=True)

    if config is None:
        config = CrossAgentEvolutionConfig()
        from ..constant import SYSTEM_DIR

        config_file = SYSTEM_DIR / "config" / "evolution_config.json"
        if config_file.exists():
            try:
                import json as _json
                with open(config_file) as _f:
                    config_data = _json.load(_f)
                config = CrossAgentEvolutionConfig(**config_data)
                logger.info("Loaded CrossAgentEvolution config from %s", config_file)
            except Exception as e:
                logger.warning("Failed to load CrossAgentEvolution config: %s", e)

    _global_instance = CrossAgentEvolution(
        data_dir=data_dir,
        model=model,
        config=config,
        foundation_manager=foundation_manager,
    )
    logger.info(
        "Global CrossAgentEvolution initialized at %s (A=%d, B=%d)",
        data_dir, _global_instance.bucket_a_count, _global_instance.bucket_b_count,
    )
    return _global_instance
