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

"""Definition of Provider."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import TYPE_CHECKING, Any, Dict, List, Literal, Type
from urllib.parse import urlparse

from pydantic import BaseModel, Field
from pydantic import ConfigDict

from agentscope.model import ChatModelBase
from coapis.exceptions import ProviderError

if TYPE_CHECKING:
    from .multimodal_prober import ProbeResult

# Model type enumeration
ModelType = Literal["chat", "embedding", "rerank", "audio", "vision"]


_LOCAL_HOSTS = {
    "localhost",
    "127.0.0.1",
    "0.0.0.0",
    "::1",
    "host.docker.internal",
    "host.containers.internal",
    "host.minikube.internal",
}
_LOCAL_PORTS = (11434, 8080, 8081, 8082, 8000)  # ollama / vLLM / llama.cpp


def is_local_endpoint(base_url: Any) -> bool:
    """端点是否指向**本地/内网的自托管推理服务**（ollama、vLLM、llama.cpp…）。

    用途只有一个：**判断中枢给决策模型排超时预算**（本地链路跑思考模型 5~15 秒，
    远端 API 通常 1~3 秒，见 ``decision/resolver.is_local_base_url``，它委托到
    本函数，全项目一份尺子）。

    2026-11-09 拍板后，本判定**不再参与 Key**：空 Key 由提供商层无条件兜成
    ``"EMPTY"``（见 ``OpenAIProvider.effective_api_key``），端点要不要鉴权由
    服务器自己裁决。原因：这个函数本质是**猜**网络位置（私网 IP 段 +
    ``.local/.internal`` + 常见推理端口），内网域名（如 ``llm-gw.corp.com``）
    猜不到，拿它当 Key 闸门会误杀能跑的内网模型。

    与元数据 ``require_api_key`` 无关——实测 a3 ``http://172.16.6.241:8083/v1``
    不带任何 Authorization 头就是 HTTP 200，但元数据写着 ``require_api_key=true``。
    """
    raw = str(base_url or "").strip()
    if not raw:
        return False
    parsed = urlparse(raw if "//" in raw else f"//{raw}")
    host = (parsed.hostname or "").lower()
    if not host:
        return False
    if host in _LOCAL_HOSTS or host.startswith("127."):
        return True
    # RFC1918 内网段 + 链路本地：自托管服务常跑在局域网机器上
    parts = host.split(".")
    if len(parts) == 4 and all(p.isdigit() for p in parts):
        a, b = int(parts[0]), int(parts[1])
        if a in (10, 127) or (a == 172 and 16 <= b <= 31) or (a == 192 and b == 168):
            return True
    if host.endswith(".local") or host.endswith(".internal"):
        return True
    return parsed.port in _LOCAL_PORTS


class ModelInfo(BaseModel):
    id: str = Field(..., description="Model identifier used in API calls")
    name: str = Field(..., description="Human-readable model name")
    
    # Model type (chat, embedding, rerank, audio, vision)
    model_type: ModelType = Field(
        default="chat",
        description="Model type: chat, embedding, rerank, audio, or vision",
    )
    
    # Embedding model specific fields
    embedding_dimension: int | None = Field(
        default=None,
        description="Embedding vector dimension (for embedding models)",
    )
    max_sequence_length: int | None = Field(
        default=None,
        description=(
            "Context window the model itself reports, in tokens.  For chat "
            "models this is the authoritative window (Ollama "
            "``details.context_length``, vLLM ``max_model_len``, OpenAI "
            "``meta.n_ctx``); for embedding models it is the embedding "
            "input limit.  ``None`` means the provider does not report it, "
            "and callers fall back to ``RunningConfig.max_input_length``."
        ),
    )
    
    # Multimodal support (for chat/vision models)
    supports_multimodal: bool | None = Field(
        default=None,
        description="Whether this model supports multimodal input "
        "(image/audio/video). None means not yet probed.",
    )
    supports_image: bool | None = Field(
        default=None,
        description="Whether this model supports image input. "
        "None means not yet probed.",
    )
    supports_video: bool | None = Field(
        default=None,
        description="Whether this model supports video input. "
        "None means not yet probed.",
    )
    
    # Other metadata
    probe_source: str | None = Field(
        default=None,
        description=(
            "Probe result source: 'documentation' (from docs)"
            " or 'probed' (actual probe)"
        ),
    )
    is_free: bool = Field(
        default=False,
        description="Whether this model is free to use (e.g., no API cost)",
    )
    generate_kwargs: Dict[str, Any] = Field(
        default_factory=dict,
        description="Per-model generation parameters that override "
        "provider-level generate_kwargs.",
    )
    source: str = Field(
        default="builtin",
        description="Model source: 'builtin' (defined in code), "
        "'added' (typed in by hand via UI/API) or 'discovered' "
        "(imported by model discovery / the background window probe).  "
        "Only 'added' models are treated as 'the models I chose'.",
    )


class ExtendedModelInfo(ModelInfo):
    """Extended model info with additional metadata for providers."""

    provider: str = Field(
        default="",
        description="Provider/series (e.g., 'openai', 'google')",
    )
    input_modalities: List[str] = Field(
        default_factory=list,
        description="Supported input modalities",
    )
    output_modalities: List[str] = Field(
        default_factory=list,
        description="Supported output modalities",
    )
    pricing: Dict[str, str] = Field(
        default_factory=dict,
        description="Pricing info (prompt/completion)",
    )


class ProviderInfo(BaseModel):
    """Provider configuration and metadata."""

    # Allow flexible typing for test environments where ModelInfo
    # may be reloaded (different object identity)
    model_config = ConfigDict(
        arbitrary_types_allowed=True,
        validate_default=False,
    )

    id: str = Field(..., description="Provider identifier")
    name: str = Field(..., description="Human-readable provider name")
    base_url: str = Field(default="", description="API base URL")
    api_key: str = Field(default="", description="API key for authentication")
    chat_model: str = Field(
        default="OpenAIChatModel",
        description="AgentScope ChatModel name (e.g., 'OpenAIChatModel')",
    )
    models: List[ModelInfo] = Field(
        default_factory=list,
        description="All models (builtin + user-added). "
        "Use ModelInfo.source to distinguish.",
    )

    api_key_prefix: str = Field(
        default="",
        description="Expected prefix for the API key (e.g., 'sk-')",
    )
    is_local: bool = Field(
        default=False,
        description="Whether this provider is for a local hosting platform",
    )
    freeze_url: bool = Field(
        default=False,
        description="Whether the base_url should be frozen (not editable)",
    )
    require_api_key: bool = Field(
        default=True,
        description="Whether this provider requires an API key",
    )
    is_custom: bool = Field(
        default=False,
        description=("Whether this provider is user-created (not built-in)."),
    )
    owner: str = Field(
        default="",
        description=(
            "Username of the creator. Empty string means global/shared. "
            "Non-empty means the provider is private to this user."
        ),
    )
    support_model_discovery: bool = Field(
        default=False,
        description=(
            "Whether this provider supports fetching available models"
            " from the provider's API"
        ),
    )
    manual_models_only: bool | None = Field(
        default=None,
        description=(
            "True: model discovery never *adds* models to this provider — "
            "the model list is exactly what was added by hand (discovery "
            "may still fill in context-window numbers it learned).  "
            "``None`` means 'not decided': the default applies, which is "
            "True for custom providers and False for built-in ones.  Set "
            "explicitly from the UI to override per provider."
        ),
    )
    support_connection_check: bool = Field(
        default=True,
        description=(
            "Whether this provider supports checking connection to the API "
            "without model configuration"
        ),
    )
    generate_kwargs: Dict[str, Any] = Field(
        default_factory=dict,
        description="Generation parameters for agentscope chat models.",
    )
    meta: Dict[str, Any] = Field(
        default_factory=dict,
        description="Additional metadata for the provider "
        "(e.g., api_key_url, api_key_hint).",
    )

    def keeps_models_manual(self) -> bool:
        """Effective "only the models I added by hand" flag for this provider.

        ``manual_models_only`` is tri-state so existing provider files,
        which never wrote the key, keep working unchanged: an explicit
        True/False wins, ``None`` falls back to the per-kind default --
        custom providers are manual-only, built-in ones are not.
        """
        if self.manual_models_only is None:
            return self.is_custom
        return bool(self.manual_models_only)


class Provider(ProviderInfo, ABC):
    """Represents a provider instance with its configuration."""

    @abstractmethod
    async def check_connection(self, timeout: float = 5) -> tuple[bool, str]:
        """Check if the provider is reachable with the current config."""

    @abstractmethod
    async def fetch_models(self, timeout: float = 5) -> List[ModelInfo]:
        """Fetch the list of available models from the provider."""

    @abstractmethod
    async def check_model_connection(
        self,
        model_id: str,
        timeout: float = 5,  # pylint: disable=unused-argument
    ) -> tuple[bool, str]:
        """Check if a specific model is reachable/usable."""

    async def add_model(
        self,
        model_info: ModelInfo,
        target: str = "models",
        timeout: float = 10,  # pylint: disable=unused-argument
    ) -> tuple[bool, str]:
        """Add a model to the provider's model list."""
        model_info.id = model_info.id.strip()
        if any(
            model.id.strip() == model_info.id
            for model in self.models
        ):
            return False, f"Model '{model_info.id}' already exists"
        model_info.source = "added"
        self.models.append(model_info)
        return True, ""

    async def delete_model(
        self,
        model_id: str,
        timeout: float = 10,  # pylint: disable=unused-argument
    ) -> tuple[bool, str]:
        """Delete a model from the provider's model list.

        For custom providers, any model can be deleted.
        For builtin providers, only models that arrived through the user
        (hand-added or imported by discovery) can be deleted -- the
        built-in catalogue is pinned in code.
        """
        model_id = model_id.strip()
        original_len = len(self.models)
        if self.is_custom:
            # Custom provider: allow deleting any model
            self.models = [
                model for model in self.models
                if model.id.strip() != model_id
            ]
        else:
            # Builtin provider: only allow deleting user-facing models
            self.models = [
                model
                for model in self.models
                if not (
                    model.id.strip() == model_id
                    and model.source in ("added", "discovered")
                )
            ]
        if len(self.models) == original_len:
            return False, f"Model '{model_id}' not found or not deletable"
        return True, ""

    def update_config(self, config: Dict) -> None:
        """Update provider configuration with the given dictionary."""
        if "name" in config and config["name"] is not None:
            self.name = str(config["name"]).strip()
        if (
            not self.freeze_url
            and "base_url" in config
            and config["base_url"] is not None
        ):
            self.base_url = str(config["base_url"]).strip()
        if "api_key" in config and config["api_key"] is not None:
            self.api_key = str(config["api_key"]).strip()
        if (
            self.is_custom
            and "chat_model" in config
            and config["chat_model"] is not None
        ):
            self.chat_model = str(config["chat_model"])
        if "api_key_prefix" in config and config["api_key_prefix"] is not None:
            self.api_key_prefix = str(config["api_key_prefix"])
        if "require_api_key" in config and config["require_api_key"] is not None:
            self.require_api_key = bool(config["require_api_key"])
        # Tri-state on purpose: None restores the per-kind default
        # (custom providers only ever use hand-added models).
        if "manual_models_only" in config:
            value = config["manual_models_only"]
            self.manual_models_only = (
                None if value is None else bool(value)
            )
        if (
            "generate_kwargs" in config
            and config["generate_kwargs"] is not None
            and isinstance(config["generate_kwargs"], dict)
        ):
            self.generate_kwargs = config["generate_kwargs"]

    def get_chat_model_cls(self) -> Type[ChatModelBase]:
        """Return the chat model class associated with this provider."""
        import agentscope.model

        chat_model_cls = getattr(
            agentscope.model,
            self.chat_model,
            None,
        )
        if chat_model_cls is None:
            raise ProviderError(
                message=(
                    f"Chat model class '{self.chat_model}' "
                    f"not found for provider '{self.name}'."
                ),
            )
        # Every OpenAI-shaped provider goes through the compat class: it
        # sanitizes streaming deltas.  Endpoints like Ollama (and custom
        # proxies such as the dev "A3") send ``"audio": null`` on every
        # chunk, and the plain agentscope parser dies on it with
        # ``TypeError: 'NoneType' object is not iterable`` — the user sees
        # a chat that answers ``Error: ...`` and nothing else.
        if chat_model_cls is agentscope.model.OpenAIChatModel:
            from .openai_chat_model_compat import OpenAIChatModelCompat

            return OpenAIChatModelCompat
        return chat_model_cls

    @staticmethod
    def _deep_merge(
        base: Dict[str, Any],
        override: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Recursively merge *override* into *base* (returns a new dict)."""
        result = dict(base)
        for key, val in override.items():
            if (
                key in result
                and isinstance(result[key], dict)
                and isinstance(val, dict)
            ):
                result[key] = Provider._deep_merge(result[key], val)
            else:
                result[key] = val
        return result

    def get_effective_generate_kwargs(self, model_id: str) -> Dict[str, Any]:
        """Return merged generate_kwargs: provider-level as base, model-level
        overrides on top (deep merge for nested dicts).

        Always returns a new dict so callers never mutate provider state.
        """
        for model in self.models:
            if model.id == model_id:
                if model.generate_kwargs:
                    return self._deep_merge(
                        self.generate_kwargs,
                        model.generate_kwargs,
                    )
                break
        return dict(self.generate_kwargs)

    def update_model_metadata(
        self,
        model_id: str,
        metadata: Dict,
    ) -> bool:
        """Update mutable model metadata (model_type / name / is_free).

        Only keys present in *metadata* with non-None values are applied.
        Returns True if the model exists, False otherwise.
        """
        from .model_type import is_valid_model_type

        for model in self.models:
            if model.id == model_id:
                if (
                    "model_type" in metadata
                    and metadata["model_type"] is not None
                    and is_valid_model_type(str(metadata["model_type"]))
                ):
                    model.model_type = metadata["model_type"]
                if (
                    "name" in metadata
                    and metadata["name"] is not None
                    and str(metadata["name"]).strip()
                ):
                    model.name = str(metadata["name"]).strip()
                if "is_free" in metadata and metadata["is_free"] is not None:
                    model.is_free = bool(metadata["is_free"])
                return True
        return False

    def update_model_config(
        self,
        model_id: str,
        config: Dict,
    ) -> bool:
        """Update per-model configuration (e.g. generate_kwargs)."""
        for model in self.models:
            if model.id == model_id:
                if (
                    "generate_kwargs" in config
                    and config["generate_kwargs"] is not None
                    and isinstance(config["generate_kwargs"], dict)
                ):
                    model.generate_kwargs = config["generate_kwargs"]
                # Context window, in tokens.  This is the one number the
                # user may want to pin by hand: OpenAI-compatible
                # ``/models`` payloads do not carry it, so for a gateway
                # endpoint discovery leaves the field None and the context
                # budget falls back to the global configured value.
                if "max_sequence_length" in config:
                    value = config["max_sequence_length"]
                    if value is None:
                        model.max_sequence_length = None
                    elif isinstance(value, (int, float)) and not isinstance(
                        value,
                        bool,
                    ):
                        if int(value) > 0:
                            model.max_sequence_length = int(value)
                return True
        return False

    def has_model(self, model_id: str) -> bool:
        """Check if the provider has a model with the given ID."""
        return any(
            model.id == model_id for model in self.models
        )

    @staticmethod
    def client_timeout_kwargs() -> dict:
        """``client_kwargs`` capping how long one model request may hang.

        Measured on dev 2026-10-18: a chat whose upstream stalled stayed
        ``running`` for 18 minutes 40 seconds and logged **nothing**, because
        the client was built with the SDK default of 600 s per request and the
        SDK retried it in silence.  ``timeout`` is a per-read timeout, so a
        stream that keeps producing chunks is unaffected; only a stalled
        request dies, and it dies loudly.

        ``max_retries=0`` leaves retrying to ``RetryChatModel``, the one place
        that knows about quota, backoff and rate limits.  Left at the SDK
        default of 2, the worst case was 3 SDK attempts nested in 3 of our
        own -- nine requests per step, each allowed 600 s.
        """
        import httpx2 as httpx

        from coapis.constant import LLM_REQUEST_TIMEOUT_SECONDS

        return {
            "timeout": httpx.Timeout(
                LLM_REQUEST_TIMEOUT_SECONDS,
                connect=10.0,
            ),
            "max_retries": 0,
        }

    # ── B3 判官适配器（收尾方案 v1 §5/§6.1）──────────────────────────
    def judge_capability(self, model_id: str) -> dict:
        """这个 provider 的某个模型当决策模型的底牌（能力元数据，不是猜测）。

        三样都按"有没有证据"口径，None = 未观测：
        - ``structured_output``：探测缓存里 json_mode 的结论（探测过才有）；
        - ``context_window``：模型自报的 ``max_sequence_length``；
        - ``supports_thinking``：``support_reasoning`` 标记（思考型模型要把
          推理文字与正文分开，否则 JSON 结论被推理文字淹没 → parse_fail）。

        为什么不猜：决策模型选错模型的代价是"看起来决策模型不行"——嵌入模型当决策模型
        9/9 全超时（v14 实测）、窗口不够的模型读不完被判内容，两者在台账
        上都长成 timeout/parse_fail。能力闸（decision.resolver.
        judge_capability_ok）吃的就是这三样，**未观测 = 放行**。
        """
        from .model_capability_cache import get_capability_cache

        info = None
        for model in self.models:
            if getattr(model, "id", None) == model_id:
                info = model
                break
        key = f"{self.id}:{model_id}"
        try:
            structured = get_capability_cache().get(key, "json_mode", None)
        except Exception:  # noqa: BLE001 - 缓存不可用不参与判定
            structured = None
        return {
            "provider_id": self.id,
            "model_id": model_id,
            "availability_key": key,
            "structured_output": structured,
            "context_window": getattr(info, "max_sequence_length", None)
            if info is not None
            else None,
            "supports_thinking": getattr(info, "support_reasoning", None)
            if info is not None
            else None,
            "model_type": getattr(info, "model_type", None) if info else None,
        }

    def as_judge_model(self, model_id: str | None = None, **kwargs):
        """把本 provider 的模型包成"决策模型可用的模型对象"（B3 适配器）。

        为什么要有它：决策模型在网关里直连 HTTP（自带超时/预算/熔断那套），
        绕开了重试与限流——于是决策模型"连不上"在可用性台账里不留痕，看板把
        "决策模型没意见"与"决策模型连不上"混成一格。需要**模型对象**（而不是裸
        HTTP）的消费方——第一个就是离线评测体系（B5）——从这里拿，拿到的
        是带重试/限流/可用性记账的包装件，与聊天主链同一口径。

        调用方禁止按 provider 类型分支（60+ provider 分支不可维护，chatml
        那串 provider 名就是这种枚举烧出来的）：差异由 provider 覆写本方法，
        基类给默认实现 = 本 provider 的 chat 模型 + RetryChatModel 包装。
        """
        from .retry_chat_model import RetryChatModel

        target = str(model_id or "").strip()
        if not target:
            # 回落本 provider 的默认模型（provider.default_model_id）。
            # 注意：判官槽位为空时**不回落聊天激活模型**——那是 v15 D1 的
            # 反语义红线；这里的回落只发生在调用方显式向本 provider 要模型
            # 却没给型号的场景，语义与判官选模无关。
            target = str(getattr(self, "default_model_id", "") or "").strip()
        if not target:
            raise ValueError(
                f"provider {self.id} 没有可当决策模型的模型"
                "（未指定 model_id 且 provider 无默认模型）",
            )
        wrapped = RetryChatModel(
            self.get_chat_model_instance(target),
            rate_limit_config=kwargs.get("rate_limit_config"),
        )
        # 能力底牌随对象走：拿到判官模型的人同时知道"它凭什么判、能不能判"
        wrapped.judge_capability = self.judge_capability(target)
        return wrapped

    @abstractmethod
    def get_chat_model_instance(self, model_id: str) -> ChatModelBase:
        """Return an instance of the chat model associated with this
        provider and model_id."""

    async def probe_model_multimodal(
        self,
        model_id: str,  # pylint: disable=unused-argument
        timeout: float = 10,  # pylint: disable=unused-argument
        image_only: bool = False,  # pylint: disable=unused-argument
    ) -> ProbeResult:
        """Probe if a model supports multimodal input.

        Args:
            model_id: Model identifier.
            timeout: Per-probe timeout in seconds.
            image_only: When True, skip the video probe and return after
                the image probe only.  Use this for fast checks (e.g.
                from ``view_image``) to avoid blocking on the slower
                video probe.

        Default implementation returns ProbeResult() (all False).
        Subclasses with API access should override.
        """
        from .multimodal_prober import ProbeResult

        return ProbeResult()

    async def get_info(self, mock_secret: bool = True) -> ProviderInfo:
        """Return a ProviderInfo instance with the provider's details."""
        api_key = (
            self.api_key_prefix + "*" * 6
            if mock_secret and self.api_key
            else self.api_key
        )
        # Serialize models to plain dicts so that
        # ProviderInfo constructs fresh ModelInfo instances using
        # the class in its own module scope.  This avoids pydantic
        # class-identity mismatches when the same module is loaded
        # via two different import paths (e.g. PYTHONPATH + pip install).
        return ProviderInfo(
            id=self.id,
            name=self.name,
            base_url=self.base_url,
            api_key=api_key,
            chat_model=self.chat_model,
            models=[m.model_dump() for m in self.models],
            api_key_prefix=self.api_key_prefix,
            is_local=self.is_local,
            is_custom=self.is_custom,
            support_model_discovery=self.support_model_discovery,
            manual_models_only=self.manual_models_only,
            # custom providers are assumed to not support connection check
            support_connection_check=self.support_connection_check
            and not self.is_custom,
            freeze_url=self.freeze_url,
            require_api_key=self.require_api_key,
            generate_kwargs=self.generate_kwargs,
        )


# ============================================================================
# Default Models Configuration
# ============================================================================


class DefaultModelSlot(BaseModel):
    """Default model configuration for a specific slot."""

    provider_id: str = Field(..., description="Provider ID")
    model_id: str = Field(..., description="Model ID")
    # 槽位名（chat/embedding/.../decision）本身就是权威，所以这里刻意可选：
    # 历史落盘文件（to_dict 曾漏写 model_type）必须能读回来。
    # 消费方一律按槽位名取（get_by_type），不读这个字段。
    model_type: str = Field(
        default="chat",
        description="Slot name（槽位名的冗余副本，可选以兼容旧文件）",
    )


# 默认模型槽位 = 五个模型类型 + ``decision``（决策/判断模型）。类型枚举
# 里刻意不含 decision：模型本身的类型只有五种，decision 是一个"用途槽位"，
# 里面必须放 chat 模型（判官要输出 JSON 判决，embedding/rerank 干不了）。
DEFAULT_MODEL_SLOTS: tuple[str, ...] = (
    "chat",
    "embedding",
    "rerank",
    "audio",
    "vision",
    "decision",
)


class DefaultModelsConfig(BaseModel):
    """Default models configuration for all model slots."""

    chat: DefaultModelSlot | None = Field(
        default=None, description="Default chat model"
    )
    embedding: DefaultModelSlot | None = Field(
        default=None, description="Default embedding model"
    )
    rerank: DefaultModelSlot | None = Field(
        default=None, description="Default rerank model"
    )
    audio: DefaultModelSlot | None = Field(
        default=None, description="Default audio model"
    )
    vision: DefaultModelSlot | None = Field(
        default=None, description="Default vision model"
    )
    decision: DefaultModelSlot | None = Field(
        default=None,
        description=(
            "Default decision (judge) model: the model the decision hub "
            "asks for its judgements.  Must be a chat-capable model.  "
            "``None`` means the judge does not run and every judgement "
            "falls back to deterministic rules."
        ),
    )

    def get_by_type(self, slot: str) -> DefaultModelSlot | None:
        """Get default model by slot name."""
        return getattr(self, slot, None)

    def set_by_type(self, slot: str, slot_value: DefaultModelSlot) -> None:
        """Set default model by slot name."""
        if hasattr(self, slot):
            setattr(self, slot, slot_value)

    def to_dict(self) -> Dict[str, Dict]:
        """Export to dict format for JSON serialization."""
        result = {}
        for field in DEFAULT_MODEL_SLOTS:
            slot = getattr(self, field)
            if slot:
                # model_type 必须写出去：to_dict 曾漏掉它，而 DefaultModelSlot
                # 把它声明为必填，于是自己写出去的文件自己读不回来——每次启动
                # 都报 "Failed to load default models" 并把默认模型重置成空。
                result[field] = {
                    "provider_id": slot.provider_id,
                    "model_id": slot.model_id,
                    "model_type": slot.model_type,
                }
        return result
