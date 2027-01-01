from typing import Dict, Optional
from app.integrations.base import BaseAIProvider
from app.integrations.aihorde import AIHordeProvider
from app.integrations.cloudflare import CloudflareWorkersAIProvider
from app.integrations.cohere import CohereProvider
from app.integrations.gemini import GeminiProvider
from app.integrations.huggingface import HuggingFaceProvider
from app.integrations.openai_compat import OpenAICompatibleProvider
from app.integrations.openrouter import OpenRouterProvider
from app.integrations.pollinations import PollinationsProvider


class ProviderRegistry:
    """Dynamic registry mapping provider slugs to reusable API adapter instances.

    Adapters are resolved by slug from registered instances or instantiated
    dynamically from `provider_configs` (e.g., any OpenAI-compatible provider)
    so new providers can be added via the database without modifying Omni Router.
    Grok (xAI) is intentionally excluded.
    """

    def __init__(self) -> None:
        self._providers: Dict[str, BaseAIProvider] = {}
        self.register(OpenRouterProvider())
        self.register(GeminiProvider())
        self.register(HuggingFaceProvider())
        self.register(CohereProvider())
        self.register(PollinationsProvider())
        self.register(AIHordeProvider())
        self.register(CloudflareWorkersAIProvider())

    def register(self, provider: BaseAIProvider) -> None:
        self._providers[provider.name] = provider

    def register_dynamic(
        self,
        *,
        slug: str,
        adapter_type: str = "openai_compatible",
        base_url: str = "",
        requires_api_key: bool = True,
    ) -> BaseAIProvider:
        if slug in self._providers and adapter_type != "openai_compatible":
            return self._providers[slug]
        if adapter_type == "openai_compatible":
            adapter = OpenAICompatibleProvider(
                slug=slug,
                default_base_url=base_url,
                requires_key=requires_api_key,
            )
            self._providers[slug] = adapter
            return adapter
        # Known specialized adapter fallback by type name
        type_map = {
            "openrouter": OpenRouterProvider,
            "gemini": GeminiProvider,
            "huggingface": HuggingFaceProvider,
            "cohere": CohereProvider,
            "pollinations": PollinationsProvider,
            "aihorde": AIHordeProvider,
            "cloudflare": CloudflareWorkersAIProvider,
        }
        factory = type_map.get(adapter_type)
        if factory:
            adapter = factory()
            adapter.name = slug
            self._providers[slug] = adapter
            return adapter
        adapter = OpenAICompatibleProvider(
            slug=slug, default_base_url=base_url, requires_key=requires_api_key
        )
        self._providers[slug] = adapter
        return adapter

    def get(self, name: str) -> Optional[BaseAIProvider]:
        if name in self._providers:
            return self._providers[name]
        # Lazy lookup against cached dynamic provider_configs
        from app.security.api_keys import get_cached_provider_config

        cfg = get_cached_provider_config(name)
        if cfg and cfg.get("is_enabled", True):
            return self.register_dynamic(
                slug=name,
                adapter_type=cfg.get("adapter_type", "openai_compatible"),
                base_url=cfg.get("base_url", ""),
                requires_api_key=bool(cfg.get("requires_api_key", True)),
            )
        return None

    def lookup_catalog(self, raw_name: str):
        """Looks up a verified integration definition by custom provider name/alias."""
        from app.integrations.provider_catalog import lookup_catalog_provider

        return lookup_catalog_provider(raw_name)

    def configured_providers(self) -> list[str]:
        return [name for name, prov in self._providers.items() if prov.is_configured()]

    def all_providers(self) -> Dict[str, BaseAIProvider]:
        return dict(self._providers)


provider_registry = ProviderRegistry()
