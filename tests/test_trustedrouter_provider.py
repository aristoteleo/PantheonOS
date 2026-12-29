"""TrustedRouter is a catalog provider beside OpenRouter. No network is used."""

import pytest

from pantheon.repl.setup_wizard import PROVIDER_MENU
from pantheonos.settings import Settings
from pantheonos.utils.llm_providers import (
    ProviderType,
    detect_provider,
    should_use_responses_api,
)
from pantheonos.utils.model_selector import (
    DEFAULT_PROVIDER_MODELS,
    PROVIDER_API_KEYS,
    ModelSelector,
)
from pantheonos.utils.provider_registry import find_provider_for_model, get_model_info
from pantheonos.utils.vision_capability import supports_tool_result_image


@pytest.fixture(autouse=True)
def only_a_trustedrouter_key(monkeypatch):
    for name in (*PROVIDER_API_KEYS.values(), "LLM_API_KEY", "LLM_API_BASE", "PLATFORM_MODEL_MODE",
                 "LLM_FORCE_PROXY", "OPENAI_API_BASE", "TRUSTEDROUTER_API_BASE"):
        if name:
            monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("TRUSTEDROUTER_API_KEY", "tr-key")


@pytest.mark.parametrize("sent", ["z-ai/glm-5.3", "trustedrouter/confidential", "some-vendor/not-in-catalog"])
def test_model_ids_keep_their_vendor(sent):
    config = detect_provider(f"trustedrouter/{sent}", relaxed_schema=False)
    assert config.provider_type == ProviderType.OPENAI
    assert config.model_name == sent
    assert config.base_url == "https://api.trustedrouter.com/v1"
    assert config.api_key == "tr-key"
    # Like OpenRouter: Chat Completions, whose tool messages cannot carry images.
    assert not should_use_responses_api(config)
    assert not supports_tool_result_image(f"trustedrouter/{sent}")


def test_its_key_alone_selects_its_models(tmp_path):
    selector = ModelSelector(Settings(tmp_path))
    assert selector.detect_available_provider() == "trustedrouter"
    assert selector.resolve_model("normal")[0] == "trustedrouter/z-ai/glm-5.3"


def test_every_default_model_is_in_the_catalog():
    for models in DEFAULT_PROVIDER_MODELS["trustedrouter"].values():
        for model in models:
            provider, name, config = find_provider_for_model(model)
            assert provider == "trustedrouter"
            assert name in config["models"]
            assert get_model_info(model)["supports_function_calling"]


def test_the_setup_wizard_offers_it_after_openrouter():
    keys = [entry.provider_key for entry in PROVIDER_MENU]
    assert keys[keys.index("openrouter") + 1] == "trustedrouter"
