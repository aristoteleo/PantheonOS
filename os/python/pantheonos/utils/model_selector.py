"""
Model Selector - Smart default model selection based on environment API keys.

This module provides intelligent model selection that:
1. Auto-detects available providers based on environment API keys
2. Uses a tag system for model selection (quality + capability tags)
3. Returns fallback chains for robust operation

Usage:
    from pantheonos.utils.model_selector import get_model_selector

    selector = get_model_selector()
    models = selector.resolve_model("normal")  # Returns list[str] fallback chain
    models = selector.resolve_model("high,vision")  # Quality + capability combo
"""

import time
from typing import TYPE_CHECKING

from .log import logger


def _load_custom_models_config() -> dict:
    """Deprecated custom model config loader kept as a no-op for compatibility."""
    return {}

if TYPE_CHECKING:
    from pantheonos.settings import Settings


# Deprecated custom endpoint registry kept empty so older imports remain safe.
CUSTOM_ENDPOINT_ENVS: dict[str, object] = {}

SAVED_MODEL_PROVIDERS = ("openai", "anthropic", "gemini")


def _saved_model_provider_order(raw: object = None) -> list[str]:
    """Return providers to preserve in saved model settings.

    Keep the historical core providers present even when empty, then include
    any provider keys already present in user settings.
    """
    providers = list(SAVED_MODEL_PROVIDERS)
    if isinstance(raw, dict):
        for provider in raw:
            if isinstance(provider, str) and provider not in providers:
                providers.append(provider)

    return providers

# Sentinel object for negative cache (better than empty string)
_NOT_FOUND = object()

# ============ Local Provider Detection ============

_OLLAMA_BASE_URL = "http://localhost:11434"
_OLLAMA_CACHE_TTL_SECONDS = 30
_ollama_available = False
_ollama_models: list[str] = []
_ollama_last_checked = 0.0


def get_ollama_cached_state() -> tuple[bool, list[str]]:
    return _ollama_available, list(_ollama_models)


async def fetch_ollama_status(
    base_url: str = _OLLAMA_BASE_URL,
) -> tuple[bool, list[str]]:
    try:
        import httpx

        async with httpx.AsyncClient() as client:
            resp = await client.get(f"{base_url}/api/tags", timeout=2.0)
        if not resp.is_success:
            return False, []
        models = [m["name"] for m in resp.json().get("models", [])]
        return True, models
    except Exception:
        return False, []


async def refresh_ollama_cache(
    force: bool = False, base_url: str = _OLLAMA_BASE_URL
) -> tuple[bool, list[str]]:
    global _ollama_available, _ollama_models, _ollama_last_checked

    now = time.time()
    if (
        not force
        and _ollama_last_checked > 0
        and now - _ollama_last_checked < _OLLAMA_CACHE_TTL_SECONDS
    ):
        return get_ollama_cached_state()

    available, models = await fetch_ollama_status(base_url)
    _ollama_available = available
    _ollama_models = list(models)
    _ollama_last_checked = time.time()
    return get_ollama_cached_state()


def reset_ollama_cache() -> None:
    global _ollama_available, _ollama_models, _ollama_last_checked
    _ollama_available = False
    _ollama_models = []
    _ollama_last_checked = 0.0


def normalize_saved_models(raw: object) -> dict[str, list[str]]:
    """Normalize ``models.saved_models`` into provider -> bare model names."""
    normalized: dict[str, list[str]] = {
        provider: [] for provider in _saved_model_provider_order(raw)
    }
    if not isinstance(raw, dict):
        return normalized

    for provider in normalized:
        seen: set[str] = set()
        values = raw.get(provider, [])
        if not isinstance(values, list):
            continue
        for item in values:
            if not isinstance(item, str):
                continue
            model_name = item.strip()
            if not model_name:
                continue
            prefix = f"{provider}/"
            if model_name.startswith(prefix):
                model_name = model_name[len(prefix):]
            if model_name and model_name not in seen:
                normalized[provider].append(model_name)
                seen.add(model_name)

    return normalized


def get_saved_models(settings: "Settings") -> dict[str, list[str]]:
    """Read normalized saved model names from settings."""
    return normalize_saved_models(settings.get("models.saved_models", {}))


def prefix_saved_models(provider: str, model_names: list[str]) -> list[str]:
    """Return provider-prefixed model ids for saved model names."""
    return [f"{provider}/{name}" for name in model_names if name]

# ============ Default Configuration ============
# Built-in defaults based on May 2026 flagship models
# Users can override in settings.json

DEFAULT_PROVIDER_PRIORITY = ["anthropic", "openai", "gemini", "gemini-cli", "zai", "deepseek", "minimax", "moonshot", "qwen", "groq", "mistral", "together_ai", "openrouter", "trustedrouter", "codex", "ollama"]

# Providers the platform LiteLLM proxy serves. When platform budget (force-proxy)
# is on, model resolution is restricted to these so quality-tier chains (high/
# normal/low) never fall through to a local-only provider (gemini-cli / ollama /
# zai / minimax / …) the proxy can't run. The budget supplies these keys, so they
# are usable even without the user configuring their own.
PLATFORM_PROXY_PROVIDERS = ["anthropic", "openai", "gemini"]

# Quality levels map to MODEL LISTS (not single models) for fallback chains
# Models within each level are ordered by preference
DEFAULT_PROVIDER_MODELS = {
    # OpenAI: GPT-5.5/5.4 series
    # https://platform.openai.com/docs/models
    "openai": {
        "high": ["openai/gpt-5.6-sol", "openai/gpt-5.5", "openai/gpt-5.4", "openai/gpt-5.2"],
        "normal": ["openai/gpt-5.6-terra", "openai/gpt-5.5", "openai/gpt-5.4", "openai/gpt-5.2-codex", "openai/gpt-5.2", "openai/gpt-5"],
        "low": ["openai/gpt-5.6-luna", "openai/gpt-5.4-mini", "openai/gpt-5.4-nano", "openai/gpt-5-mini", "openai/gpt-5-nano"],
    },

    # Anthropic: Claude 4.6 series
    # https://docs.anthropic.com/en/docs/about-claude/models/overview
    "anthropic": {
        "high": [
            "anthropic/claude-fable-5",
            "anthropic/claude-opus-4-8",
            "anthropic/claude-opus-4-7",
            "anthropic/claude-opus-4-6",
            "anthropic/claude-opus-4-5-20251101",
        ],
        "normal": [
            "anthropic/claude-sonnet-5",
            "anthropic/claude-sonnet-4-6",
            "anthropic/claude-sonnet-4-5-20250929",
            "anthropic/claude-sonnet-4-20250514",
        ],
        "low": [
            "anthropic/claude-haiku-4-5",
        ],
    },
    # Gemini: Gemini 3.5/3.1/3/2.5 series
    # https://ai.google.dev/gemini-api/docs/models
    "gemini": {
        "high": ["gemini/gemini-3.1-pro-preview", "gemini/gemini-3-pro-preview", "gemini/gemini-2.5-pro"],
        "normal": ["gemini/gemini-3.5-flash", "gemini/gemini-3-flash-preview", "gemini/gemini-2.5-flash"],
        "low": ["gemini/gemini-3.5-flash", "gemini/gemini-3-flash-preview", "gemini/gemini-2.5-flash-lite"],
    },
    "gemini-cli": {
        "high": ["gemini-cli/gemini-3.1-pro-preview", "gemini-cli/gemini-3-pro-preview", "gemini-cli/gemini-2.5-pro"],
        "normal": ["gemini-cli/gemini-3.5-flash", "gemini-cli/gemini-3-flash-preview", "gemini-cli/gemini-2.5-flash"],
        "low": ["gemini-cli/gemini-3.5-flash", "gemini-cli/gemini-3-flash-preview", "gemini-cli/gemini-2.5-flash-lite"],
    },
    # Z.ai (Zhipu): GLM-4.6/4.5 series
    # https://open.bigmodel.cn/
    "zai": {
        "high": ["zai/glm-5.2", "zai/glm-5.1", "zai/glm-5", "zai/glm-4.6", "zai/glm-4.5", "zai/glm-4.5v"],
        "normal": ["zai/glm-5.2", "zai/glm-5.1", "zai/glm-5", "zai/glm-4.6", "zai/glm-4.5", "zai/glm-4.5v"],
        "low": ["zai/glm-4.5-air", "zai/glm-4.5-flash"],
    },
    # DeepSeek: V4 series (1M context, dual thinking/non-thinking modes)
    # https://api-docs.deepseek.com/
    # Legacy `deepseek-chat` / `deepseek-reasoner` retire 2026-07-24.
    "deepseek": {
        "high": ["deepseek/deepseek-v4-pro"],
        "normal": ["deepseek/deepseek-v4-pro"],
        "low": ["deepseek/deepseek-v4-flash"],
    },
    # MiniMax: M2.7/M2.5 series
    # https://platform.minimaxi.com/
    "minimax": {
        "high": [
            "minimax/MiniMax-M2.7",
            "minimax/MiniMax-M2.7-highspeed",
            "minimax/MiniMax-M2.5-highspeed",
            "minimax/MiniMax-M2.5",
        ],
        "normal": [
            "minimax/MiniMax-M2.7-highspeed",
            "minimax/MiniMax-M2.5-highspeed",
            "minimax/MiniMax-M2.5",
        ],
        "low": [
            "minimax/MiniMax-M2.5",
        ],
    },
    # Moonshot: Kimi K2.6/K2.5 series
    # https://platform.moonshot.cn/
    "moonshot": {
        "high": ["moonshot/kimi-k2.6", "moonshot/kimi-k2.5"],
        "normal": ["moonshot/kimi-k2.6", "moonshot/kimi-k2.5"],
        "low": ["moonshot/kimi-k2.6", "moonshot/kimi-k2.5"],
    },
    # Qwen (DashScope): Qwen3.7/Qwen3 series
    # https://help.aliyun.com/zh/model-studio/
    "qwen": {
        "high": ["qwen/qwen3.7-max", "qwen/qwen3-max", "qwen/qwen3-235b-a22b", "qwen/qwen-max", "qwen/qwq-plus"],
        "normal": ["qwen/qwen-plus", "qwen/qwen3-32b"],
        "low": ["qwen/qwen3-30b-a3b", "qwen/qwen-turbo"],
    },
    # Groq: Ultra-fast inference
    # https://console.groq.com/docs/models
    "groq": {
        "high": ["groq/openai/gpt-oss-120b", "groq/llama-3.3-70b-versatile"],
        "normal": ["groq/openai/gpt-oss-20b", "groq/qwen/qwen3-32b", "groq/meta-llama/llama-4-scout-17b-16e-instruct"],
        "low": ["groq/llama-3.1-8b-instant"],
    },
    # Mistral AI
    # https://docs.mistral.ai/getting-started/models
    "mistral": {
        "high": ["mistral/mistral-medium-3-5", "mistral/mistral-large-2512", "mistral/mistral-large-latest"],
        "normal": ["mistral/mistral-small-2603", "mistral/mistral-small-latest", "mistral/codestral-latest"],
        "low": ["mistral/mistral-small-2603", "mistral/open-mistral-nemo"],
    },
    # Together AI: Open-source model hosting
    # https://docs.together.ai/docs/serverless-models
    "together_ai": {
        "high": ["together_ai/Qwen/Qwen3.7-Max", "together_ai/deepseek-ai/DeepSeek-V4-Pro", "together_ai/Qwen/Qwen3.5-397B-A17B"],
        "normal": ["together_ai/moonshotai/Kimi-K2.6", "together_ai/zai-org/GLM-5.1", "together_ai/meta-llama/Llama-3.3-70B-Instruct-Turbo"],
        "low": ["together_ai/MiniMaxAI/MiniMax-M2.7", "together_ai/openai/gpt-oss-20b", "together_ai/meta-llama/Llama-3.3-70B-Instruct-Turbo"],
    },
    # Codex: OpenAI via ChatGPT OAuth (free with ChatGPT Plus)
    "codex": {
        "high": ["codex/gpt-5.6-sol", "codex/gpt-5.5", "codex/gpt-5.4", "codex/gpt-5.2-codex"],
        "normal": ["codex/gpt-5.6-terra", "codex/gpt-5.4-mini", "codex/gpt-5"],
        "low": ["codex/gpt-5.6-luna", "codex/gpt-5.4-mini"],
    },
    # OpenRouter: Multi-provider aggregator
    # https://openrouter.ai/models
    "openrouter": {
        "high": ["openrouter/x-ai/grok-4.5", "openrouter/qwen/qwen3.7-max", "openrouter/x-ai/grok-4.3", "openrouter/anthropic/claude-sonnet-4-6"],
        "normal": ["openrouter/google/gemini-3.5-flash", "openrouter/mistralai/mistral-medium-3-5", "openrouter/google/gemini-2.5-flash"],
        "low": ["openrouter/openai/gpt-oss-120b", "openrouter/meta-llama/llama-3.3-70b-instruct"],
    },
    # TrustedRouter: Multi-provider gateway that runs in attested hardware
    # https://trustedrouter.com/models
    "trustedrouter": {
        "high": ["trustedrouter/anthropic/claude-opus-5.5", "trustedrouter/moonshotai/kimi-k3.1-pro", "trustedrouter/anthropic/claude-sonnet-5.5"],
        "normal": ["trustedrouter/z-ai/glm-5.3", "trustedrouter/deepseek/deepseek-v4-pro", "trustedrouter/trustedrouter/confidential"],
        "low": ["trustedrouter/deepseek/deepseek-v4.1-flash", "trustedrouter/anthropic/claude-haiku-5.5", "trustedrouter/openai/gpt-oss-120b"],
    },
}

# Platform-OpenRouter quality tiers. In PLATFORM_MODEL_MODE=openrouter, tags (high/normal/low)
# + the default resolve to THESE ids (routed via OpenRouter for unified billing) rather than
# featured_by_tier()'s newest-first picks. Text and vision have separate defaults;
# observation uses the active text model's tier. Keep outage fallbacks after the
# preferred model. OpenRouter's latest aliases include a literal '~' prefix.
PLATFORM_OPENROUTER_TIERS = {
    "high": ["openrouter/anthropic/claude-sonnet-5", "openrouter/anthropic/claude-sonnet-4.6"],
    "normal": ["openrouter/deepseek/deepseek-v4.1-flash", "openrouter/z-ai/glm-5.3", "openrouter/z-ai/glm-5.2", "openrouter/anthropic/claude-sonnet-4.6"],
    "low": ["openrouter/~deepseek/deepseek-v4-flash-latest", "openrouter/deepseek/deepseek-v4-flash", "openrouter/anthropic/claude-haiku-4.5"],
}

PLATFORM_OPENROUTER_VISION_TIERS = {
    "normal": ["openrouter/deepseek/deepseek-v4.1-flash", "openrouter/~z-ai/glm-flash-latest"],
    "low": ["openrouter/deepseek/deepseek-v4-flash-vision-exp"],
}

# Capability tags map to catalog supports_* fields
CAPABILITY_MAP = {
    "vision": "supports_vision",
    "reasoning": "supports_reasoning",
    "audio_in": "supports_audio_input",
    "audio_out": "supports_audio_output",
    "computer": "supports_computer_use",
    "web": "supports_web_search",
    "pdf": "supports_pdf_input",
    "tools": "supports_function_calling",
    "schema": "supports_response_schema",
    "prefill": "supports_assistant_prefill",
}

# Quality level tags
QUALITY_TAGS = {"high", "normal", "low"}

# Ultimate fallback model when nothing else works (must be concrete model, not tag)
ULTIMATE_FALLBACK = "openai/gpt-5.4"

# Recommended fallback tag for general use
FALLBACK_TAG = "low"

# Provider name -> environment variable for API key
PROVIDER_API_KEYS = {
    "openai": "OPENAI_API_KEY",
    "anthropic": "ANTHROPIC_API_KEY",
    "gemini": "GEMINI_API_KEY",
    "google": "GOOGLE_API_KEY",
    "azure": "AZURE_API_KEY",
    "cohere": "COHERE_API_KEY",
    "replicate": "REPLICATE_API_KEY",
    "huggingface": "HUGGINGFACE_API_KEY",
    "together_ai": "TOGETHER_API_KEY",
    "openrouter": "OPENROUTER_API_KEY",
    "trustedrouter": "TRUSTEDROUTER_API_KEY",
    "groq": "GROQ_API_KEY",
    "mistral": "MISTRAL_API_KEY",
    "deepseek": "DEEPSEEK_API_KEY",
    "minimax": "MINIMAX_API_KEY",
    "zai": "ZAI_API_KEY",
    "moonshot": "MOONSHOT_API_KEY",
    "qwen": "DASHSCOPE_API_KEY",
    "codex": "",  # OAuth-based, no env var key
    "gemini-cli": "",  # OAuth-based, no env var key
    "ollama": "",  # Local, no env var key — exposed when cached Ollama status is available
}

# ============ Image Generation Model Defaults ============
# Quality levels for image generation models
DEFAULT_IMAGE_GEN_MODELS = {
    # Gemini: Nano Banana series
    # https://ai.google.dev/gemini-api/docs/image-generation
    # Note: Use gemini/ prefix to ensure correct provider detection (same as chat models)
    "gemini": {
        "high": ["gemini/gemini-3-pro-image-preview"],                                        # Nano Banana Pro
        "normal": ["gemini/gemini-3.1-flash-image-preview"],                                  # Nano Banana 2
        "low": ["gemini/gemini-2.5-flash-image"],                                             # Nano Banana stable
    },
    # OpenAI: GPT-Image series
    # https://platform.openai.com/docs/models
    "openai": {
        "high": ["gpt-image-2", "chatgpt-image-latest", "gpt-image-1.5"],
        "normal": ["gpt-image-2", "chatgpt-image-latest", "gpt-image-1.5"],
        "low": ["gpt-image-2", "gpt-image-1"],
    },
}


class ModelSelector:
    """Smart model selector based on environment API keys and tags."""

    def __init__(self, settings: "Settings", *, scope=None):
        """Initialize selector with settings.

        Args:
            settings: Pantheon Settings instance for reading configuration
        """
        if scope is not None:
            from .model_scope import ModelCallScope
            if not isinstance(scope, ModelCallScope) or scope.settings is not settings:
                raise ValueError('Model selector and scope must own the same settings')
        self.settings, self._scope = settings, scope
        self._detected_provider: str | None = None
        self._available_providers: set[str] | None = None

    def _get_available_providers(self) -> set[str]:
        """Get set of providers with valid API keys (cached)."""
        if self._scope is None and self._available_providers is not None:
            return self._available_providers

        settings = self.settings

        self._available_providers = set()

        for provider, env_key in PROVIDER_API_KEYS.items():
            if not env_key:
                continue
            api_key_value = settings.get_api_key(env_key) or ""
            if api_key_value:
                self._available_providers.add(provider)

        # Check OAuth providers (e.g., Codex, Gemini CLI)
        if self._scope is not None:
            for provider in ('codex', 'gemini-cli'):
                manager = self._scope.oauth_managers.get(provider)
                if manager is not None and manager.is_authenticated():
                    self._available_providers.add(provider)
        else:
            try:
                from pantheonos.utils.oauth import CodexOAuthManager, GeminiCliOAuthManager
                if CodexOAuthManager().is_authenticated():
                    self._available_providers.add("codex")
                if GeminiCliOAuthManager().is_authenticated():
                    self._available_providers.add("gemini-cli")
            except Exception:
                pass

        # Ollama is refreshed by async chatroom code; selector only reads cached state.
        ollama_available, _ = self._ollama_state()
        if ollama_available:
            self._available_providers.add("ollama")

        # Universal OpenAI-compatible fallback: expose OpenAI when fallback is configured.
        llm_base = settings.get_api_key("LLM_API_BASE") or ""
        llm_key = settings.get_api_key("LLM_API_KEY") or ""
        if llm_base and llm_key:
            self._available_providers.add("openai")

        return self._available_providers

    def _ollama_state(self):
        if self._scope is None:
            return get_ollama_cached_state()
        if self._scope.ollama_state is None:
            return False, []
        available, models = self._scope.ollama_state()
        if type(available) is not bool or not isinstance(models, (list, tuple)) or not all(
                isinstance(model, str) and model for model in models):
            raise ValueError('The bound Ollama catalog returned invalid model metadata')
        return available, list(models)

    def _platform_model_mode(self):
        if self._scope is not None:
            return self.settings.get_env('PLATFORM_MODEL_MODE', '').strip().lower()
        import os
        return os.getenv('PLATFORM_MODEL_MODE', '').strip().lower()

    def _effective_providers(self) -> set[str]:
        """Providers usable for model resolution *right now*.

        Under platform budget (force-proxy), only the proxy's providers are usable
        regardless of what the user configured locally: the budget supplies the
        keys, and local-only providers (gemini-cli / ollama / zai / …) aren't
        reachable through the proxy. Read fresh each call (not cached) so a runtime
        budget toggle is reflected.
        """
        try:
            from pantheonos.utils.llm_providers import is_force_proxy_enabled
            if is_force_proxy_enabled(**({'settings': self.settings} if self._scope is not None else {})):
                providers = set(PLATFORM_PROXY_PROVIDERS)
                if self._scope is not None:
                    from .llm_providers import get_force_proxy_config
                    if not all(get_force_proxy_config(settings=self.settings)):
                        raise ValueError('This Agent App has no complete platform budget binding')
                    if self._platform_model_mode() == 'openrouter':
                        providers.add('openrouter')
                return providers
        except Exception:
            if self._scope is not None:
                raise
        return self._get_available_providers()

    def detect_available_provider(self) -> str | None:
        """Detect first available provider based on API keys.

        Priority:
        1. User-configured priority list
        2. Code default priority list
        3. Any other available provider

        Returns:
            Provider name if found, None otherwise
        """
        # Platform-OpenRouter mode: front EVERY tier/default through OpenRouter for unified
        # billing, so quality tags ("high"/"normal"/"low") resolve to openrouter/<vendor>/
        # <model> ids instead of the native anthropic tiers. Overrides the priority list
        # (and any cached pick) whenever OpenRouter is available.
        if self._platform_model_mode() == "openrouter":
            if "openrouter" in self._effective_providers():
                self._detected_provider = "openrouter"
                return "openrouter"

        if self._scope is None and self._detected_provider is not None:
            return self._detected_provider

        # Get available providers from environment
        available = self._effective_providers()
        if not available:
            logger.warning("No LLM providers detected from environment API keys")
            return None

        # 1. Priority: user config > code defaults
        priority = self.settings.get(
            "models.provider_priority", DEFAULT_PROVIDER_PRIORITY
        )

        # 2. Check priority list
        for provider in priority:
            if provider in available:
                self._detected_provider = provider
                logger.info(f"Selected provider '{provider}' from priority list")
                return provider

        # 3. Check any available provider not in priority list
        for provider in available:
            if provider not in priority:
                self._detected_provider = provider
                logger.info(
                    f"Selected provider '{provider}' (not in priority list, "
                    f"consider adding to settings.json)"
                )
                return provider

        return None

    def _get_provider_models(self, provider: str) -> dict[str, list[str]]:
        """Get model configuration for a provider.

        Priority: user config > code defaults > auto-generated

        Args:
            provider: Provider name (e.g., "openai", "anthropic")

        Returns:
            Dict mapping quality levels to model lists
        """
        # Ollama models are maintained by a background refresh so this stays non-blocking.
        if provider == "ollama":
            _available, models = self._ollama_state()
            if models:
                prefixed = [f"ollama/{m}" for m in models]
                return {"high": prefixed, "normal": prefixed, "low": prefixed}
            return {}

        # OpenRouter: featured tiers derived from the live /models catalog (fetched
        # into an in-process cache by list_available_models). Falls back to the
        # static DEFAULT_PROVIDER_MODELS until the first fetch. User config still
        # overrides.
        if provider == "openrouter":
            # Platform-OpenRouter mode: quality tiers + default resolve to
            # PLATFORM_OPENROUTER_TIERS (the platform's tuned default, via OpenRouter), NOT
            # the picker's diverse featured list. (The platform picker uses by_vendor, not
            # this, so it's unaffected.) BYOK openrouter keeps the featured tiers below.
            if self._platform_model_mode() == "openrouter":
                user_config = self.settings.get("models.provider_models.openrouter", {})
                return (
                    {**PLATFORM_OPENROUTER_TIERS, **user_config}
                    if user_config
                    else dict(PLATFORM_OPENROUTER_TIERS)
                )
            try:
                from .openrouter_catalog import is_loaded, featured_by_tier

                if is_loaded():
                    featured = featured_by_tier()
                    user_config = self.settings.get("models.provider_models.openrouter", {})
                    return {**featured, **user_config} if user_config else featured
            except Exception:  # noqa: BLE001
                pass

        # Try user configuration first
        user_config = self.settings.get(f"models.provider_models.{provider}", {})

        # Get code defaults
        default_config = DEFAULT_PROVIDER_MODELS.get(provider, {})

        # Merge: user config overrides defaults
        if user_config or default_config:
            merged = {**default_config, **user_config}
            return merged

        # No configuration - auto-generate from catalog
        return self._auto_generate_provider_config(provider)

    def _auto_generate_provider_config(self, provider: str) -> dict[str, list[str]]:
        """Auto-generate provider config from catalog (sorted by price).

        Used when provider has API key but no configuration.

        Args:
            provider: Provider name

        Returns:
            Dict mapping quality levels to model lists
        """
        from pantheonos.utils.provider_registry import models_by_provider as get_models

        logger.warning(
            f"Provider '{provider}' not configured. Auto-generating from catalog. "
            f"Consider adding it to settings.json models.provider_models for better control."
        )

        all_models = get_models(provider)
        if not all_models:
            logger.warning(f"Provider '{provider}' not found in catalog")
            return {}

        # Collect chat models with prices
        models_with_prices: list[tuple[str, float]] = []
        for model in all_models:
            try:
                info = self._model_info(model)
                mode = info.get("mode", "chat")
                if mode in ("chat", None):
                    input_cost = info.get("input_cost_per_token", 0) or 0
                    models_with_prices.append((model, input_cost))
            except Exception:
                pass

        if not models_with_prices:
            return {}

        # Sort by price descending (most expensive first)
        models_with_prices.sort(key=lambda x: x[1], reverse=True)

        # Split into thirds for quality levels
        n = len(models_with_prices)
        third = max(1, n // 3)

        config = {
            "high": [m[0] for m in models_with_prices[:third]],
            "normal": [m[0] for m in models_with_prices[third : 2 * third]],
            "low": [m[0] for m in models_with_prices[2 * third :]],
        }

        # Ensure each level has at least one model
        if not config["normal"]:
            config["normal"] = config["high"][-1:] if config["high"] else []
        if not config["low"]:
            config["low"] = config["normal"][-1:] if config["normal"] else []

        logger.info(f"Auto-generated config for '{provider}': {config}")
        return config

    def _vision_models_for_tier(self, provider: str, tier: str) -> list[str]:
        """Dedicated vision companions; BYOK providers retain their own defaults."""
        defaults = (
            PLATFORM_OPENROUTER_VISION_TIERS
            if provider == "openrouter"
            and self._platform_model_mode() == "openrouter"
            else {}
        )
        configured = self.settings.get(f"models.provider_vision_models.{provider}", {})
        models = configured.get(tier, defaults.get(tier, []))
        return [models] if isinstance(models, str) else list(models)

    def find_vision_models(
        self, active_model: str | None = None, vision_model: str = "auto"
    ) -> list[str]:
        """Use the active model's vision tier unless the user explicitly pins one.

        The actual model travels with remote tool calls, so this also works in
        file-service processes without a live parent Agent or shared UI state.
        """
        tier = vision_model if vision_model in QUALITY_TAGS else None
        provider = active_model.split("/", 1)[0] if active_model and "/" in active_model else None
        if vision_model == "auto" and provider:
            configured = self._get_provider_models(provider)
            # Match primary models before fallbacks that may occur in many tiers.
            for primary_only in (True, False):
                for candidate in ("normal", "low", "high"):
                    models = configured.get(candidate, [])
                    models = [models] if isinstance(models, str) else models
                    if active_model in (models[:1] if primary_only else models):
                        tier = candidate
                        break
                if tier:
                    break
        kwargs = {}
        if tier:
            kwargs["tier_order"] = [tier] + [t for t in ("normal", "high", "low") if t != tier]
        if provider and vision_model == "auto":
            kwargs["prefer_provider"] = provider
        chain = self.find_capable_models_across_providers("vision", **kwargs)
        if vision_model and vision_model != "auto" and vision_model not in QUALITY_TAGS:
            chain = [vision_model, *chain]
        return list(dict.fromkeys(chain))

    def _model_info(self, model):
        if self._scope is not None:
            return self._scope.model_info(model)
        from .provider_registry import get_model_info
        return get_model_info(model)

    def _fallback(self):
        if self._scope is not None:
            raise ValueError('This Agent App has no models configured for the requested tier')
        return [ULTIMATE_FALLBACK]

    def _current_provider(self):
        if self._scope is not None:
            return self.detect_available_provider()
        return self._detected_provider or self.detect_available_provider()

    def _check_model_capability(self, model: str, capability: str) -> bool:
        """Check if a model supports a specific capability.

        Args:
            model: Model name (e.g., "openai/gpt-5.4")
            capability: Capability tag (e.g., "vision", "reasoning")

        Returns:
            True if model supports the capability
        """
        if capability not in CAPABILITY_MAP:
            return False

        try:
            info = self._model_info(model)
            field = CAPABILITY_MAP[capability]
            return bool(info.get(field))
        except Exception:
            return False

    def resolve_model(self, tag: str) -> list[str]:
        """Resolve tag(s) to a model fallback chain.

        Supports:
        - Quality tags: "high", "normal", "low"
        - Capability tags: "vision", "reasoning", "tools", etc.
        - Combinations: "high,vision", "low,reasoning"

        Args:
            tag: Single tag or comma-separated tags (e.g., "normal", "high,vision")

        Returns:
            List of models as fallback chain, can be passed directly to Agent(model=...)
        """
        # Parse tags
        tags = [t.strip().lower() for t in tag.split(",")]

        provider = self._current_provider()
        if not provider:
            if self._scope is not None:
                raise ValueError('This Agent App has no available model provider')
            logger.warning(
                f"No provider available, using fallback model: {ULTIMATE_FALLBACK}"
            )
            return [ULTIMATE_FALLBACK]

        # Get provider configuration
        provider_models = self._get_provider_models(provider)
        if not provider_models:
            if self._scope is not None:
                raise ValueError('This Agent App has no models configured for the selected provider')
            logger.warning(
                f"No models configured for provider '{provider}', "
                f"using fallback: {ULTIMATE_FALLBACK}"
            )
            return [ULTIMATE_FALLBACK]

        # Separate quality and capability tags
        quality_tag = next((t for t in tags if t in QUALITY_TAGS), "normal")
        capability_tags = [t for t in tags if t in CAPABILITY_MAP]

        # Get models for the quality level
        models = provider_models.get(quality_tag, [])
        if isinstance(models, str):
            models = [models]

        # If no capability tags, return the full quality level list
        if not capability_tags:
            return list(models) if models else self._fallback()

        # Filter models by capability requirements
        result: list[str] = []
        companions = self._vision_models_for_tier(provider, quality_tag) if "vision" in capability_tags else []
        for model in [*companions, *models]:
            if all(
                self._check_model_capability(model, cap) for cap in capability_tags
            ):
                result.append(model)

        # If no models match at current level, search higher levels
        if not result:
            quality_order = ["high", "normal", "low"]
            try:
                start_idx = quality_order.index(quality_tag)
            except ValueError:
                start_idx = 1  # Default to normal

            # Search higher quality levels
            for quality in quality_order[:start_idx]:
                higher_models = provider_models.get(quality, [])
                if isinstance(higher_models, str):
                    higher_models = [higher_models]

                for model in higher_models:
                    if all(
                        self._check_model_capability(model, cap)
                        for cap in capability_tags
                    ):
                        result.append(model)

        # Append remaining models from original quality level as fallback
        for model in models:
            if model not in result:
                result.append(model)

        return result if result else self._fallback()

    def get_default_model(self) -> list[str]:
        """Get default model fallback chain (normal quality).

        Returns:
            List of models for fallback chain
        """
        return self.resolve_model("normal")

    def find_models_with_capability(self, capability: str) -> list[str]:
        """Find all models supporting a specific capability.

        Args:
            capability: Capability tag (e.g., "vision", "reasoning")

        Returns:
            List of models supporting the capability
        """
        if capability not in CAPABILITY_MAP:
            logger.warning(f"Unknown capability: {capability}")
            return []

        provider = self._current_provider()
        if not provider:
            return []

        provider_models = self._get_provider_models(provider)
        result: list[str] = []

        # Check all quality levels
        for quality in QUALITY_TAGS:
            models = provider_models.get(quality, [])
            if isinstance(models, str):
                models = [models]

            for model in models:
                if model not in result and self._check_model_capability(
                    model, capability
                ):
                    result.append(model)

        return result

    def find_capable_models_across_providers(
        self,
        capability: str,
        prefer_provider: str | None = None,
        tier_order: list[str] | None = None,
    ) -> list[str]:
        """Find a fallback chain of capable models reachable with current credentials.

        Unlike `resolve_model("vision")` which only searches the active provider
        and silently falls back to non-capable models when that provider has
        none, this walks the priority list and returns every model whose
        catalog entry actually has the capability flag set.

        Search order:
        1. ``prefer_provider`` (if any of its models match).
        2. The user's configured priority list (``models.provider_priority``)
           or ``DEFAULT_PROVIDER_PRIORITY``.
        3. Any other provider with credentials.

        Within each provider, tiers are walked in ``tier_order`` (default:
        normal → high → low) so a solid mid-tier model wins by default,
        falling back to a stronger one and only then to the cheap tier.

        Returns:
            Ordered list of ``provider/model`` strings (deduplicated). Empty
            list if no provider with valid credentials lists a capable model.
            Callers should iterate and try each on failure (e.g. when a
            provider returns 429 / auth errors and we need to fall through
            to a different provider).
        """
        if capability not in CAPABILITY_MAP:
            logger.warning(f"Unknown capability: {capability}")
            return []

        tier_order = tier_order or ["normal", "high", "low"]
        available = self._effective_providers()
        if not available:
            return []

        priority = list(self.settings.get(
            "models.provider_priority", DEFAULT_PROVIDER_PRIORITY
        ))
        # Stable order: prefer_provider first (if set), then priority list,
        # then any other available provider not in priority.
        ordered: list[str] = []
        if prefer_provider and prefer_provider in available:
            ordered.append(prefer_provider)
        for p in priority:
            if p in available and p not in ordered:
                ordered.append(p)
        for p in available:
            if p not in ordered:
                ordered.append(p)

        chain: list[str] = []
        seen: set[str] = set()
        for provider in ordered:
            provider_models = self._get_provider_models(provider)
            if not provider_models:
                continue
            for tier in tier_order:
                models = provider_models.get(tier, [])
                if isinstance(models, str):
                    models = [models]
                if capability == "vision":
                    models = [*self._vision_models_for_tier(provider, tier), *models]
                for model in models:
                    if model in seen:
                        continue
                    if self._check_model_capability(model, capability):
                        chain.append(model)
                        seen.add(model)
        return chain

    def resolve_model_for_provider(self, tag: str, provider: str | None) -> list[str]:
        """Resolve tag(s) using a preferred provider when possible.

        This is used when the current dialog is already running on a concrete
        provider/model and an internal helper requests a quality tag like
        ``low`` or ``high``. In that case we should stay on the same provider
        instead of re-running global provider auto-selection and accidentally
        hopping to a different backend.
        """
        if not provider or (self._scope is not None and provider not in self._effective_providers()):
            return self.resolve_model(tag)

        provider_models = self._get_provider_models(provider)
        if not provider_models:
            return self.resolve_model(tag)

        tags = [t.strip().lower() for t in tag.split(",")]
        quality_tag = next((t for t in tags if t in QUALITY_TAGS), "normal")
        capability_tags = [t for t in tags if t in CAPABILITY_MAP]

        models = provider_models.get(quality_tag, [])
        if isinstance(models, str):
            models = [models]
        if not models:
            return self.resolve_model(tag)

        if not capability_tags:
            return list(models)

        result: list[str] = []
        companions = self._vision_models_for_tier(provider, quality_tag) if "vision" in capability_tags else []
        for model in [*companions, *models]:
            if all(
                self._check_model_capability(model, cap) for cap in capability_tags
            ):
                result.append(model)

        if result:
            return result

        return self.resolve_model(tag)

    def resolve_image_gen_model(self, quality: str = "normal") -> list[str]:
        """Resolve image generation model based on available providers.

        Args:
            quality: Quality level ("high" or "normal")

        Returns:
            List of image generation models as fallback chain
        """
        available = self._effective_providers()
        
        # Priority order for image generation providers
        priority = ["openai", "gemini"]
        
        for provider in priority:
            if provider in available:
                user_config = self.settings.get(f"image_gen_models.{provider}", {})
                provider_models = user_config or DEFAULT_IMAGE_GEN_MODELS.get(provider, {})
                models = provider_models.get(quality, [])
                if models:
                    return models if isinstance(models, list) else [models]
        
        if self._scope is not None:
            raise ValueError('This Agent App has no available image generation model')
        # Legacy standalone fallback.
        return ["gemini/gemini-3-pro-image-preview"]

    def get_provider_info(self) -> dict:
        """Get information about current provider selection.

        Returns:
            Dict with provider info for debugging
        """
        return {
            "detected_provider": self._current_provider(),
            "available_providers": sorted(self._effective_providers() if self._scope is not None
                                          else self._get_available_providers()),
            "priority": self.settings.get(
                "models.provider_priority", DEFAULT_PROVIDER_PRIORITY
            ),
        }

    def list_available_models(self) -> dict:
        """List all available models grouped by provider.

        Returns models from providers that have valid API keys configured.

        Returns:
            {
                "success": True,
                "available_providers": ["openai", "anthropic"],
                "current_provider": "openai",
                "models_by_provider": {
                    "openai": ["openai/gpt-5.4", "openai/gpt-5.2", ...],
                    "anthropic": ["anthropic/claude-opus-4-5-20251101", ...]
                },
                "supported_tags": ["high", "normal", "low", "vision", ...]
            }
        """
        # _effective_providers() so that under platform budget (force-proxy) the
        # picker lists the proxy-served families (anthropic/openai/gemini) even when
        # the user has no BYOK key for them. Without force-proxy it delegates to
        # _get_available_providers(), so BYOK listings are unchanged.
        available_providers = sorted(self._effective_providers())
        current_provider = self._current_provider()

        # Collect models for each available provider
        models_by_provider: dict[str, list[str]] = {}
        saved_models = get_saved_models(self.settings)
        for provider in available_providers:
            provider_config = self._get_provider_models(provider)
            # Merge all quality levels and deduplicate while preserving order
            all_models: list[str] = []
            seen: set[str] = set()
            for quality in ["high", "normal", "low"]:
                models = provider_config.get(quality, [])
                if isinstance(models, str):
                    models = [models]
                for model in models:
                    if model not in seen:
                        all_models.append(model)
                        seen.add(model)
            for model in prefix_saved_models(provider, saved_models.get(provider, [])):
                if model not in seen:
                    all_models.append(model)
                    seen.add(model)
            models_by_provider[provider] = all_models

        # Collect supported tags
        supported_tags = list(QUALITY_TAGS) + list(CAPABILITY_MAP.keys())

        # Collect models that support reasoning/thinking
        reasoning_models: list[str] = []
        for provider_models in models_by_provider.values():
            for model in provider_models:
                try:
                    info = self._model_info(model)
                except Exception:
                    info = {}
                if info.get("supports_reasoning"):
                    reasoning_models.append(model)

        return {
            "success": True,
            "available_providers": available_providers,
            "current_provider": current_provider,
            "models_by_provider": models_by_provider,
            "reasoning_models": reasoning_models,
            "supported_tags": supported_tags,
        }


# ============ Module-level Helpers ============

_selector_instance: ModelSelector | None = None


def get_model_selector() -> ModelSelector:
    """Get or create the global ModelSelector instance.

    Returns:
        ModelSelector instance
    """
    global _selector_instance

    if _selector_instance is None:
        from pantheonos.settings import get_settings

        _selector_instance = ModelSelector(get_settings())

    return _selector_instance


def reset_model_selector() -> None:
    """Reset the global ModelSelector instance (for testing)."""
    global _selector_instance
    _selector_instance = None
    reset_ollama_cache()


def get_default_model() -> list[str]:
    """Convenience function to get default model fallback chain.

    Returns:
        List of models for fallback chain
    """
    return get_model_selector().get_default_model()


__all__ = [
    "ModelSelector",
    "get_model_selector",
    "reset_model_selector",
    "reset_ollama_cache",
    "fetch_ollama_status",
    "refresh_ollama_cache",
    "get_ollama_cached_state",
    "get_default_model",
    "PROVIDER_API_KEYS",
    "CAPABILITY_MAP",
    "QUALITY_TAGS",
    "DEFAULT_PROVIDER_PRIORITY",
    "DEFAULT_PROVIDER_MODELS",
    "DEFAULT_IMAGE_GEN_MODELS",
    "ULTIMATE_FALLBACK",
    "FALLBACK_TAG",
    "CUSTOM_ENDPOINT_ENVS",
    "SAVED_MODEL_PROVIDERS",
    "normalize_saved_models",
    "get_saved_models",
    "prefix_saved_models",
]
