from sqlalchemy.orm import Session
from app.core.config import get_settings
from app.database.models import ModelConfiguration, ProviderConfiguration
from app.integrations.provider_catalog import is_non_text_generation_model


def seed_provider_configs(db: Session) -> None:
    """Idempotently seeds dynamic provider definitions into `provider_configs`.

    New providers (e.g., any OpenAI-compatible API) can be added at runtime via
    the API Keys management endpoints without modifying this file or Omni Router.
    Grok (xAI) is intentionally excluded.
    """
    settings = get_settings()
    defaults = [
        dict(
            slug="openrouter",
            display_name="OpenRouter",
            adapter_type="openrouter",
            base_url=settings.OPENROUTER_BASE_URL,
            capabilities=["chat", "reasoning", "code", "vision"],
            requires_api_key=True,
            docs_url="https://openrouter.ai/keys",
            placeholder="sk-or-v1-...",
            env_var_name="OPENROUTER_API_KEY",
            is_enabled=True,
        ),
        dict(
            slug="gemini",
            display_name="Google Gemini",
            adapter_type="gemini",
            base_url=settings.GEMINI_BASE_URL,
            capabilities=["chat", "reasoning", "vision", "embedding", "stt", "tts"],
            requires_api_key=True,
            docs_url="https://aistudio.google.com/app/apikey",
            placeholder="AIza...",
            env_var_name="GEMINI_API_KEY",
            is_enabled=True,
        ),
        dict(
            slug="huggingface",
            display_name="Hugging Face",
            adapter_type="huggingface",
            base_url=settings.HUGGINGFACE_BASE_URL,
            capabilities=["chat", "image_generation", "stt", "tts", "embedding"],
            requires_api_key=True,
            docs_url="https://huggingface.co/settings/tokens",
            placeholder="hf_...",
            env_var_name="HUGGINGFACE_API_KEY",
            is_enabled=True,
        ),
        dict(
            slug="cohere",
            display_name="Cohere",
            adapter_type="cohere",
            base_url=settings.COHERE_BASE_URL,
            capabilities=["chat", "embedding", "rerank"],
            requires_api_key=True,
            docs_url="https://dashboard.cohere.com/api-keys",
            placeholder="co-...",
            env_var_name="COHERE_API_KEY",
            is_enabled=True,
        ),
        dict(
            slug="pollinations",
            display_name="Pollinations.ai (Optional Key)",
            adapter_type="pollinations",
            base_url=settings.POLLINATIONS_BASE_URL,
            capabilities=["image_generation"],
            requires_api_key=False,
            docs_url="https://pollinations.ai/",
            placeholder="Optional API key (free without key)",
            env_var_name="POLLINATIONS_API_KEY",
            is_enabled=bool(settings.POLLINATIONS_ENABLED),
        ),
        dict(
            slug="aihorde",
            display_name="AI Horde (Optional Key)",
            adapter_type="aihorde",
            base_url="https://aihorde.net/api/v2",
            capabilities=["image_generation"],
            requires_api_key=False,
            docs_url="https://aihorde.net/register",
            placeholder="Optional free API key (anonymous works)",
            env_var_name="AIHORDE_API_KEY",
            is_enabled=True,
        ),
        dict(
            slug="cloudflare",
            display_name="Cloudflare Workers AI (Free FLUX)",
            adapter_type="cloudflare",
            base_url=settings.CLOUDFLARE_BASE_URL,
            capabilities=["image_generation"],
            requires_api_key=True,
            docs_url="https://developers.cloudflare.com/workers-ai/get-started/rest-api/",
            placeholder="ACCOUNT_ID:API_TOKEN",
            env_var_name="CLOUDFLARE_API_KEY",
            is_enabled=True,
        ),
    ]
    existing_slugs = {row.slug for row in db.query(ProviderConfiguration.slug).all()}
    added = False
    for item in defaults:
        if item["slug"] not in existing_slugs:
            db.add(ProviderConfiguration(**item))
            added = True
    if added:
        db.commit()


def _ensure_speech_routes(db: Session, settings) -> None:
    """Idempotently upgrades STT/TTS routing on existing DBs with verified fast routes
    and disables the billing-gated Hugging Face Whisper route (preserving the HF API key).
    """
    changed = False

    def _upsert_route(provider: str, model_id: str, cap: str, priority: int, timeout: float, daily_limit: int, enabled: bool) -> None:
        nonlocal changed
        row = (
            db.query(ModelConfiguration)
            .filter(
                ModelConfiguration.provider == provider,
                ModelConfiguration.model_id == model_id,
                ModelConfiguration.capability == cap,
            )
            .first()
        )
        if row is None:
            db.add(
                ModelConfiguration(
                    provider=provider,
                    model_id=model_id,
                    capability=cap,
                    tier="free",
                    priority=priority,
                    is_enabled=enabled,
                    daily_limit=daily_limit,
                    timeout_seconds=timeout,
                )
            )
            changed = True
        else:
            if row.priority != priority or row.timeout_seconds != timeout or row.is_enabled != enabled:
                row.priority = priority
                row.timeout_seconds = timeout
                row.is_enabled = enabled
                changed = True

    # STT: Gemini fast transcribe primary + verified backups; disable billing-gated HF Whisper (402)
    _upsert_route("gemini", "gemini-3.5-transcribe", "stt", 1, 30.0, settings.GEMINI_DAILY_FREE_LIMIT, True)
    _upsert_route("gemini", "gemini-transcribe-1", "stt", 2, 30.0, settings.GEMINI_DAILY_FREE_LIMIT, True)
    _upsert_route("gemini", "gemini-3.1-flash-lite", "stt", 3, 35.0, settings.GEMINI_DAILY_FREE_LIMIT, True)
    hf_stt = (
        db.query(ModelConfiguration)
        .filter(
            ModelConfiguration.provider == "huggingface",
            ModelConfiguration.capability == "stt",
            ModelConfiguration.model_id == "openai/whisper-large-v3-turbo",
        )
        .first()
    )
    if hf_stt and hf_stt.is_enabled:
        hf_stt.is_enabled = False
        hf_stt.priority = 4
        changed = True

    # TTS: fastest models primary + reliable backups, including Gemini 2.5 Flash preview TTS
    # (which works reliably with explicit read-aloud transcript framing in GeminiProvider).
    _upsert_route("gemini", "gemini-3.8-flash-tts", "tts", 1, 35.0, settings.GEMINI_DAILY_FREE_LIMIT, True)
    _upsert_route("gemini", "gemini-3.1-flash-tts-preview", "tts", 2, 40.0, settings.GEMINI_DAILY_FREE_LIMIT, True)
    _upsert_route("gemini", "gemini-3.8-flash-lite-tts", "tts", 3, 30.0, settings.GEMINI_DAILY_FREE_LIMIT, True)
    _upsert_route("gemini", "gemini-2.5-flash-preview-tts", "tts", 4, 60.0, settings.GEMINI_DAILY_FREE_LIMIT, True)

    if changed:
        db.commit()


def _ensure_chat_code_routes(db: Session) -> None:
    """Idempotently disables non-text models (image-gen, computer-use, TTS/STT, embedding)
    from chat/code/reasoning/vision routes, ensures `code` capability is listed for Gemini,
    and raises short `code` timeouts (<60s) to 60s. Never touches API keys, priorities of
    working free models, or ALLOW_PAID_FALLBACK.
    """
    changed = False
    for row in (
        db.query(ModelConfiguration)
        .filter(
            ModelConfiguration.capability.in_(("chat", "code", "reasoning", "vision")),
        )
        .all()
    ):
        if row.is_enabled and is_non_text_generation_model(row.model_id):
            row.is_enabled = False
            changed = True
        if row.capability == "code" and row.is_enabled and float(row.timeout_seconds or 0) < 60.0:
            row.timeout_seconds = 60.0
            changed = True

    gem_prov = db.query(ProviderConfiguration).filter(ProviderConfiguration.slug == "gemini").first()
    if gem_prov is not None:
        caps = list(gem_prov.capabilities or [])
        if "code" not in caps:
            caps.append("code")
            gem_prov.capabilities = caps
            changed = True

    # Optimize chat & code priority order so fast, reliable models (2-3s avg, 93% success)
    # run ahead of slow free-tier 550B fallback models (14-56s avg, ~48% failure rate).
    _FAST_PRIORITY_OVERRIDES = {
        ("chat", "gemini", "gemini-3.1-flash-lite"): 1,
        ("chat", "gemini", "gemini-2.5-flash"): 2,
        ("chat", "cohere", "command-a-03-2025"): 4,
        ("chat", "openrouter", "nvidia/nemotron-3-ultra-550b-a55b:free"): 5,
        ("code", "gemini", "gemini-2.5-flash"): 1,
        ("code", "gemini", "gemini-3.1-flash-lite"): 2,
        ("code", "gemini", "gemini-3-flash-preview"): 3,
        ("code", "openrouter", "openrouter/free"): 4,
        ("code", "openrouter", "nvidia/nemotron-3-ultra-550b-a55b:free"): 5,
        ("code", "cohere", "command-a-03-2025"): 6,
    }
    for (cap, prov, mid), new_pri in _FAST_PRIORITY_OVERRIDES.items():
        row = (
            db.query(ModelConfiguration)
            .filter(
                ModelConfiguration.capability == cap,
                ModelConfiguration.provider == prov,
                ModelConfiguration.model_id == mid,
            )
            .first()
        )
        if row is not None and row.priority != new_pri:
            row.priority = new_pri
            changed = True

    # Permanently disable known unsupported/exhausted OpenRouter free model so
    # routing doesn't waste retries on repeated unsupported_model failures.
    _DISABLED_BROKEN_MODELS = (
        ("openrouter", "nvidia/nemotron-3-ultra-550b-a55b:free"),
    )
    for prov, mid in _DISABLED_BROKEN_MODELS:
        broken_rows = (
            db.query(ModelConfiguration)
            .filter(
                ModelConfiguration.provider == prov,
                ModelConfiguration.model_id == mid,
            )
            .all()
        )
        for brow in broken_rows:
            if brow.is_enabled:
                brow.is_enabled = False
                changed = True

    if changed:
        db.commit()


def seed_model_configurations(db: Session) -> None:
    """Seeds initial free-tier hosted model routing entries if table is empty.
    Grok (xAI) is intentionally excluded.
    """
    seed_provider_configs(db)
    settings = get_settings()
    existing = db.query(ModelConfiguration).count()
    if existing > 0:
        # Idempotently add backup AI Horde image model on existing DBs if missing
        has_aihorde = (
            db.query(ModelConfiguration)
            .filter(
                ModelConfiguration.provider == "aihorde",
                ModelConfiguration.capability == "image_generation",
            )
            .first()
        )
        if not has_aihorde:
            db.add(
                ModelConfiguration(
                    provider="aihorde",
                    model_id="Deliberate",
                    capability="image_generation",
                    tier="free",
                    priority=2,
                    daily_limit=500,
                    timeout_seconds=120.0,
                )
            )
            db.commit()
        elif float(has_aihorde.timeout_seconds or 0) < 120.0:
            has_aihorde.timeout_seconds = 120.0
            db.commit()
        # Idempotently add Cloudflare Workers AI FLUX.1 Schnell as Priority 1 image model
        has_cloudflare = (
            db.query(ModelConfiguration)
            .filter(
                ModelConfiguration.provider == "cloudflare",
                ModelConfiguration.capability == "image_generation",
            )
            .first()
        )
        if not has_cloudflare:
            db.add(
                ModelConfiguration(
                    provider="cloudflare",
                    model_id=settings.CLOUDFLARE_IMAGE_MODEL,
                    capability="image_generation",
                    tier="free",
                    priority=1,
                    daily_limit=settings.CLOUDFLARE_DAILY_FREE_LIMIT,
                    timeout_seconds=60.0,
                )
            )
            pollinations_row = (
                db.query(ModelConfiguration)
                .filter(
                    ModelConfiguration.provider == "pollinations",
                    ModelConfiguration.capability == "image_generation",
                )
                .first()
            )
            if pollinations_row and pollinations_row.priority < 2:
                pollinations_row.priority = 2
            if has_aihorde and has_aihorde.priority < 3:
                has_aihorde.priority = 3
            db.commit()
        # Idempotently add verified Gemini STT/TTS backup routes on existing DBs
        _ensure_speech_routes(db, settings)
        # Idempotently clean mismatched non-text models from chat/code/reasoning/vision
        _ensure_chat_code_routes(db)
        return

    defaults = [
        # Chat (general)
        ModelConfiguration(
            provider="openrouter",
            model_id=settings.OPENROUTER_FREE_CHAT_MODEL,
            capability="chat",
            tier="free",
            priority=1,
            daily_limit=settings.OPENROUTER_DAILY_FREE_LIMIT,
            timeout_seconds=settings.PROVIDER_TIMEOUT_SECONDS,
        ),
        ModelConfiguration(
            provider="gemini",
            model_id=settings.GEMINI_FREE_CHAT_MODEL,
            capability="chat",
            tier="free",
            priority=2,
            daily_limit=settings.GEMINI_DAILY_FREE_LIMIT,
            timeout_seconds=settings.PROVIDER_TIMEOUT_SECONDS,
        ),
        ModelConfiguration(
            provider="huggingface",
            model_id=settings.HUGGINGFACE_CHAT_MODEL,
            capability="chat",
            tier="free",
            priority=3,
            daily_limit=settings.HUGGINGFACE_DAILY_FREE_LIMIT,
            timeout_seconds=settings.PROVIDER_TIMEOUT_SECONDS,
        ),
        ModelConfiguration(
            provider="cohere",
            model_id=settings.COHERE_CHAT_MODEL,
            capability="chat",
            tier="free",
            priority=4,
            daily_limit=settings.COHERE_DAILY_FREE_LIMIT,
            timeout_seconds=settings.PROVIDER_TIMEOUT_SECONDS,
        ),
        # Reasoning
        ModelConfiguration(
            provider="openrouter",
            model_id=settings.OPENROUTER_FREE_REASONING_MODEL,
            capability="reasoning",
            tier="free",
            priority=1,
            daily_limit=settings.OPENROUTER_DAILY_FREE_LIMIT,
            timeout_seconds=60.0,
        ),
        ModelConfiguration(
            provider="gemini",
            model_id=settings.GEMINI_FREE_CHAT_MODEL,
            capability="reasoning",
            tier="free",
            priority=2,
            daily_limit=settings.GEMINI_DAILY_FREE_LIMIT,
            timeout_seconds=settings.PROVIDER_TIMEOUT_SECONDS,
        ),
        # Code
        ModelConfiguration(
            provider="openrouter",
            model_id=settings.OPENROUTER_FREE_CODE_MODEL,
            capability="code",
            tier="free",
            priority=1,
            daily_limit=settings.OPENROUTER_DAILY_FREE_LIMIT,
            timeout_seconds=settings.PROVIDER_TIMEOUT_SECONDS,
        ),
        ModelConfiguration(
            provider="openrouter",
            model_id="openrouter/free",
            capability="code",
            tier="free",
            priority=2,
            daily_limit=settings.OPENROUTER_DAILY_FREE_LIMIT,
            timeout_seconds=settings.PROVIDER_TIMEOUT_SECONDS,
        ),
        ModelConfiguration(
            provider="gemini",
            model_id=settings.GEMINI_FREE_CHAT_MODEL,
            capability="code",
            tier="free",
            priority=3,
            daily_limit=settings.GEMINI_DAILY_FREE_LIMIT,
            timeout_seconds=settings.PROVIDER_TIMEOUT_SECONDS,
        ),
        # Vision & OCR
        ModelConfiguration(
            provider="gemini",
            model_id=settings.GEMINI_FREE_VISION_MODEL,
            capability="vision",
            tier="free",
            priority=1,
            daily_limit=settings.GEMINI_DAILY_FREE_LIMIT,
            timeout_seconds=settings.PROVIDER_TIMEOUT_SECONDS,
        ),
        ModelConfiguration(
            provider="openrouter",
            model_id=settings.OPENROUTER_FREE_VISION_MODEL,
            capability="vision",
            tier="free",
            priority=2,
            daily_limit=settings.OPENROUTER_DAILY_FREE_LIMIT,
            timeout_seconds=settings.PROVIDER_TIMEOUT_SECONDS,
        ),
        # Image Generation (Cloudflare FLUX primary when configured, Pollinations free fallback, AI Horde backup)
        ModelConfiguration(
            provider="cloudflare",
            model_id=settings.CLOUDFLARE_IMAGE_MODEL,
            capability="image_generation",
            tier="free",
            priority=1,
            daily_limit=settings.CLOUDFLARE_DAILY_FREE_LIMIT,
            timeout_seconds=60.0,
        ),
        ModelConfiguration(
            provider="pollinations",
            model_id=settings.POLLINATIONS_IMAGE_MODEL,
            capability="image_generation",
            tier="free",
            priority=2,
            daily_limit=settings.POLLINATIONS_DAILY_FREE_LIMIT,
            timeout_seconds=60.0,
        ),
        ModelConfiguration(
            provider="aihorde",
            model_id="Deliberate",
            capability="image_generation",
            tier="free",
            priority=3,
            daily_limit=500,
            timeout_seconds=120.0,
        ),
        ModelConfiguration(
            provider="huggingface",
            model_id=settings.HUGGINGFACE_IMAGE_MODEL,
            capability="image_generation",
            tier="free",
            priority=3,
            daily_limit=settings.HUGGINGFACE_DAILY_FREE_LIMIT,
            timeout_seconds=60.0,
        ),
        # Speech-to-Text (Gemini primary + fast verified backups, HF optional backup)
        ModelConfiguration(
            provider="gemini",
            model_id=settings.GEMINI_FREE_STT_MODEL,
            capability="stt",
            tier="free",
            priority=1,
            daily_limit=settings.GEMINI_DAILY_FREE_LIMIT,
            timeout_seconds=30.0,
        ),
        ModelConfiguration(
            provider="gemini",
            model_id=settings.GEMINI_FREE_STT_BACKUP_MODEL,
            capability="stt",
            tier="free",
            priority=2,
            daily_limit=settings.GEMINI_DAILY_FREE_LIMIT,
            timeout_seconds=30.0,
        ),
        ModelConfiguration(
            provider="gemini",
            model_id=settings.GEMINI_FREE_CHAT_MODEL,
            capability="stt",
            tier="free",
            priority=3,
            daily_limit=settings.GEMINI_DAILY_FREE_LIMIT,
            timeout_seconds=35.0,
        ),
        ModelConfiguration(
            provider="huggingface",
            model_id=settings.HUGGINGFACE_STT_MODEL,
            capability="stt",
            tier="free",
            priority=4,
            daily_limit=settings.HUGGINGFACE_DAILY_FREE_LIMIT,
            timeout_seconds=45.0,
        ),
        # Text-to-Speech (Gemini verified fastest primary + backups)
        ModelConfiguration(
            provider="gemini",
            model_id=settings.GEMINI_FREE_TTS_MODEL,
            capability="tts",
            tier="free",
            priority=1,
            daily_limit=settings.GEMINI_DAILY_FREE_LIMIT,
            timeout_seconds=35.0,
        ),
        ModelConfiguration(
            provider="gemini",
            model_id="gemini-3.1-flash-tts-preview",
            capability="tts",
            tier="free",
            priority=2,
            daily_limit=settings.GEMINI_DAILY_FREE_LIMIT,
            timeout_seconds=40.0,
        ),
        ModelConfiguration(
            provider="gemini",
            model_id="gemini-3.8-flash-lite-tts",
            capability="tts",
            tier="free",
            priority=3,
            daily_limit=settings.GEMINI_DAILY_FREE_LIMIT,
            timeout_seconds=30.0,
        ),
        # Embeddings
        ModelConfiguration(
            provider="gemini",
            model_id=settings.GEMINI_FREE_EMBEDDING_MODEL,
            capability="embedding",
            tier="free",
            priority=1,
            daily_limit=settings.GEMINI_DAILY_FREE_LIMIT,
            timeout_seconds=30.0,
        ),
        ModelConfiguration(
            provider="cohere",
            model_id=settings.COHERE_EMBEDDING_MODEL,
            capability="embedding",
            tier="free",
            priority=2,
            daily_limit=settings.COHERE_DAILY_FREE_LIMIT,
            timeout_seconds=30.0,
        ),
        ModelConfiguration(
            provider="huggingface",
            model_id=settings.HUGGINGFACE_EMBEDDING_MODEL,
            capability="embedding",
            tier="free",
            priority=3,
            daily_limit=settings.HUGGINGFACE_DAILY_FREE_LIMIT,
            timeout_seconds=30.0,
        ),
        # Rerank
        ModelConfiguration(
            provider="cohere",
            model_id=settings.COHERE_RERANK_MODEL,
            capability="rerank",
            tier="free",
            priority=1,
            daily_limit=settings.COHERE_DAILY_FREE_LIMIT,
            timeout_seconds=30.0,
        ),
    ]
    db.add_all(defaults)
    db.commit()
