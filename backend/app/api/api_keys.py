from fastapi import APIRouter, Depends, status
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from app.core.config import get_settings
from app.core.exceptions import NotFoundError, ValidationError
from app.database.models import ModelConfiguration, ProviderApiKey, ProviderConfiguration, User
from app.database.session import get_db
from app.integrations.provider_catalog import (
    detect_provider_by_api_key,
    discover_and_validate_provider,
    discover_gemini_models,
    resolve_builtin_provider_slug,
)
from app.integrations.registry import provider_registry
from app.router.model_metadata import set_cached_context_limit
from app.schemas.api_key import (
    ALL_KNOWN_CAPABILITIES,
    ApiKeyCreateRequest,
    ApiKeyResponse,
    ApiKeysOverviewResponse,
    ApiKeyUpdateRequest,
    ModelConfigCreateRequest,
    ModelConfigResponse,
    ModelConfigUpdateRequest,
    ProviderCreateRequest,
    ProviderStatusItem,
    ProviderUpdateRequest,
    normalize_custom_provider_name,
)
from app.security.api_keys import (
    encrypt_secret,
    get_effective_key_source,
    mask_secret,
    refresh_dynamic_key_cache,
    refresh_user_provider_keys,
)
from app.security.dependencies import get_current_user, require_admin

router = APIRouter(prefix="/api-keys", tags=["API Keys & Providers"])


def _get_provider_row(db: Session, slug: str) -> ProviderConfiguration:
    row = db.query(ProviderConfiguration).filter(ProviderConfiguration.slug == slug).first()
    if not row:
        raise NotFoundError(f"Provider '{slug}' is not registered.")
    return row


def _is_provider_integrated(prov: ProviderConfiguration | None) -> bool:
    if prov is None:
        return False
    if not prov.requires_api_key:
        return True
    return bool((prov.base_url or "").strip())


def _register_discovered_models(
    db: Session,
    provider_slug: str,
    discovery,
) -> tuple[list[str], int, int]:
    """Registers newly discovered models without overwriting existing priorities."""
    discovered_model_ids: list[str] = []
    added_models = 0
    for idx, m in enumerate(discovery.models):
        if m.context_limit:
            set_cached_context_limit(provider_slug, m.model_id, m.context_limit)
        for cap in m.capabilities:
            exists_model = (
                db.query(ModelConfiguration.id)
                .filter(
                    ModelConfiguration.provider == provider_slug,
                    ModelConfiguration.model_id == m.model_id,
                    ModelConfiguration.capability == cap,
                )
                .first()
            )
            if not exists_model:
                db.add(
                    ModelConfiguration(
                        provider=provider_slug,
                        model_id=m.model_id,
                        capability=cap,
                        tier=m.tier,
                        priority=25 + idx,
                        daily_limit=100,
                        timeout_seconds=45.0,
                        is_enabled=True,
                    )
                )
                added_models += 1
        discovered_model_ids.append(m.model_id)
    return discovered_model_ids, discovery.model_count_total, added_models


def _grant_catalog_capabilities(
    requested: list[str] | None,
    supported_capabilities: list[str],
    display_name: str,
) -> list[str]:
    supported_set = set(supported_capabilities)
    if not requested:
        return list(supported_capabilities)
    requested_clean: list[str] = []
    for raw_cap in requested:
        c = str(raw_cap or "").strip().lower()
        if c not in ALL_KNOWN_CAPABILITIES:
            raise ValidationError(f"Unsupported permission '{c}'.")
        if c not in requested_clean:
            requested_clean.append(c)
    granted = [c for c in requested_clean if c in supported_set]
    if not granted:
        raise ValidationError(
            f"None of the selected permissions are supported by discovered '{display_name}' models. "
            f"Supported capabilities: {', '.join(supported_capabilities)}."
        )
    return granted


def _cleanup_unintegrated_provider_if_orphaned(db: Session, prov: ProviderConfiguration | None) -> bool:
    """Removes an unintegrated custom provider row when no keys or models reference it."""
    if prov is None or _is_provider_integrated(prov):
        return False
    has_keys = db.query(ProviderApiKey.id).filter(ProviderApiKey.provider == prov.slug).first() is not None
    has_models = db.query(ModelConfiguration.id).filter(ModelConfiguration.provider == prov.slug).first() is not None
    if not has_keys and not has_models:
        db.delete(prov)
        return True
    return False


def _validate_capabilities(
    requested: list[str] | None,
    prov: ProviderConfiguration,
    *,
    is_unintegrated_custom: bool = False,
) -> list[str]:
    """Validates selected permissions against a provider's actual supported capabilities.

    Never grants unsupported permissions automatically.
    """
    supported = list(prov.capabilities or [])
    if requested is None:
        return [] if is_unintegrated_custom else supported

    deduped: list[str] = []
    for raw in requested:
        cap = str(raw or "").strip().lower()
        if not cap:
            continue
        if cap not in ALL_KNOWN_CAPABILITIES:
            raise ValidationError(f"Unsupported permission '{cap}'.")
        if cap not in deduped:
            deduped.append(cap)

    if is_unintegrated_custom:
        # Provider has no verified adapter/endpoint yet; never grant unverified permissions.
        return []

    unsupported = [cap for cap in deduped if cap not in set(supported)]
    if unsupported:
        raise ValidationError(
            f"Provider '{prov.display_name}' does not support permission(s): {', '.join(unsupported)}."
        )
    return deduped


def _to_key_response(
    row: ProviderApiKey,
    provider_map: dict[str, ProviderConfiguration],
    *,
    integration_status: str | None = None,
    integration_message: str | None = None,
    discovered_models_count: int = 0,
    discovered_models: list[str] | None = None,
) -> ApiKeyResponse:
    prov = provider_map.get(row.provider)
    derived_status = integration_status
    if derived_status is None and prov is not None:
        derived_status = "connected" if _is_provider_integrated(prov) else "requires_integration"
    caps = list(row.capabilities) if row.capabilities is not None else (list(prov.capabilities or []) if prov else [])
    return ApiKeyResponse(
        id=row.id,
        label=row.label,
        provider=row.provider,
        provider_display_name=prov.display_name if prov else row.provider.title(),
        key_mask=row.key_mask,
        capabilities=caps,
        is_active=row.is_active,
        last_used_at=row.last_used_at,
        created_at=row.created_at,
        updated_at=row.updated_at,
        integration_status=derived_status,
        integration_message=integration_message,
        discovered_models_count=discovered_models_count,
        discovered_models=list(discovered_models or []),
    )


def _provider_statuses(db: Session, user_id: str | None = None) -> list[ProviderStatusItem]:
    rows = db.query(ProviderConfiguration).order_by(ProviderConfiguration.created_at.asc()).all()
    items: list[ProviderStatusItem] = []
    for p in rows:
        integrated = _is_provider_integrated(p)
        source = get_effective_key_source(p.slug, user_id=user_id)
        if not integrated:
            source = "requires_integration"
        elif source == "none" and not p.requires_api_key and p.is_enabled:
            source = "keyless"
        items.append(
            ProviderStatusItem(
                provider=p.slug,
                display_name=p.display_name,
                adapter_type=p.adapter_type,
                base_url=p.base_url,
                capabilities=list(p.capabilities or []),
                requires_api_key=bool(p.requires_api_key),
                is_enabled=bool(p.is_enabled),
                configured=(p.is_enabled and integrated and source != "none"),
                source=source,
                env_var=p.env_var_name or "",
                docs_url=p.docs_url or "",
                placeholder=p.placeholder or "",
            )
        )
    return items


@router.get("", response_model=ApiKeysOverviewResponse)
async def list_api_keys(
    conversation_id: str | None = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    from app.router.model_metadata import enrich_model_configs_with_usage

    refresh_dynamic_key_cache(db)
    prov_rows = db.query(ProviderConfiguration).all()
    prov_map = {p.slug: p for p in prov_rows}
    rows_q = db.query(ProviderApiKey)
    if current_user.role != "admin":
        rows_q = rows_q.filter(ProviderApiKey.created_by_user_id == current_user.id)
    rows = rows_q.order_by(ProviderApiKey.is_active.desc(), ProviderApiKey.updated_at.desc()).all()
    models = (
        db.query(ModelConfiguration)
        .order_by(ModelConfiguration.capability.asc(), ModelConfiguration.priority.asc())
        .all()
    )
    enriched_models, active_model, valid_conv_id = await enrich_model_configs_with_usage(
        db, current_user.id, models, conversation_id
    )
    providers = _provider_statuses(db, user_id=current_user.id)
    return ApiKeysOverviewResponse(
        keys=[_to_key_response(r, prov_map) for r in rows],
        providers=providers,
        models=[ModelConfigResponse(**m) for m in enriched_models],
        active_count=sum(1 for p in providers if p.configured),
        conversation_id=valid_conv_id,
        active_model=active_model,
    )


@router.post("", response_model=ApiKeyResponse, status_code=status.HTTP_201_CREATED)
async def create_api_key(
    payload: ApiKeyCreateRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    integration_status: str | None = None
    integration_message: str | None = None
    is_new_custom = False
    clean_key = payload.api_key.strip()
    discovered_model_ids: list[str] = []
    discovered_total = 0

    existing_direct_prov = (
        None
        if payload.provider == "custom"
        else db.query(ProviderConfiguration).filter(ProviderConfiguration.slug == payload.provider).first()
    )
    direct_catalog_entry = (
        provider_registry.lookup_catalog(payload.provider)
        if payload.provider != "custom" and existing_direct_prov is None
        else None
    )
    is_custom_request = (
        payload.provider == "custom"
        or direct_catalog_entry is not None
        or (bool((payload.custom_provider_name or "").strip()) and existing_direct_prov is None)
    )

    if is_custom_request:
        raw_custom_name = (payload.custom_provider_name or "").strip() or (
            direct_catalog_entry.display_name if direct_catalog_entry is not None else ""
        )
        try:
            display_name, slug = normalize_custom_provider_name(raw_custom_name)
        except ValueError as exc:
            raise ValidationError(str(exc))

        # 1. Exact collision with an already-registered provider name/slug -> reject duplicate.
        exact_existing = (
            db.query(ProviderConfiguration)
            .filter(
                (ProviderConfiguration.slug == slug)
                | (func.lower(ProviderConfiguration.display_name) == display_name.lower())
            )
            .first()
        )

        catalog_entry = provider_registry.lookup_catalog(raw_custom_name)
        builtin_alias_slug = resolve_builtin_provider_slug(raw_custom_name)
        key_detected_slug = detect_provider_by_api_key(clean_key)

        # 2. If user typed a nickname (e.g. "Gem" or "Gemini API") that resolves via
        #    built-in alias or unambiguous official key prefix, seamlessly integrate
        #    with that existing built-in/catalog provider instead of creating a bogus
        #    "Integration Required" duplicate row!
        auto_resolved_slug: str | None = None
        if exact_existing is None or not _is_provider_integrated(exact_existing):
            if builtin_alias_slug is not None:
                auto_resolved_slug = builtin_alias_slug
            elif catalog_entry is None and key_detected_slug is not None:
                auto_resolved_slug = key_detected_slug

        stale_unintegrated_prov: ProviderConfiguration | None = None

        if auto_resolved_slug is not None:
            existing_builtin = (
                db.query(ProviderConfiguration)
                .filter(ProviderConfiguration.slug == auto_resolved_slug)
                .first()
            )
            if existing_builtin is not None:
                if exact_existing is not None and exact_existing.slug != existing_builtin.slug:
                    stale_unintegrated_prov = exact_existing
                prov = existing_builtin
                target_provider_slug = prov.slug
                is_unintegrated = not _is_provider_integrated(prov)
                if is_unintegrated:
                    integration_status = "requires_integration"
                    integration_message = (
                        f"Integration Required: Provider '{prov.display_name}' requires adapter/endpoint "
                        "integration before it can be marked connected or used for routing."
                    )
                    caps = []
                else:
                    # Validate permissions softly: intersect requested caps with provider's supported caps
                    supported_set = set(prov.capabilities or [])
                    if payload.capabilities:
                        requested_clean = []
                        for raw_cap in payload.capabilities:
                            c = str(raw_cap or "").strip().lower()
                            if c in ALL_KNOWN_CAPABILITIES and c not in requested_clean:
                                requested_clean.append(c)
                        caps = [c for c in requested_clean if c in supported_set] or list(prov.capabilities or [])
                    else:
                        caps = list(prov.capabilities or [])

                    if target_provider_slug == "gemini" and get_settings().VALIDATE_GEMINI_ON_CREATE:
                        discovery = await discover_gemini_models(prov.base_url, clean_key)
                        discovered_model_ids, discovered_total, added_models = _register_discovered_models(
                            db, "gemini", discovery
                        )
                        if not prov.is_enabled:
                            prov.is_enabled = True
                        integration_status = "connected"
                        integration_message = (
                            f"Automatically integrated '{display_name}' with '{prov.display_name}' "
                            f"({discovered_total} supported model(s) verified"
                            f"{f', {added_models} newly registered' if added_models else ''}). "
                            "Your key is encrypted and ready to use."
                        )
                    else:
                        if not prov.is_enabled:
                            prov.is_enabled = True
                        integration_status = "connected"
                        integration_message = (
                            f"Automatically integrated '{display_name}' with '{prov.display_name}'. "
                            "Your key is encrypted and ready to use."
                        )
                is_new_custom = False
                # Jump straight to storing the encrypted key below
                catalog_entry = None
            else:
                # Key prefix matched a trusted catalog provider (e.g. "My Fast AI" + gsk_...)
                catalog_entry = provider_registry.lookup_catalog(auto_resolved_slug)
        elif exact_existing is not None:
            if not _is_provider_integrated(exact_existing) and catalog_entry is not None:
                # Existing unintegrated row now matches a catalog entry (e.g. "open ai" -> OpenAI)
                discovery = await discover_and_validate_provider(catalog_entry, clean_key)
                granted_caps = _grant_catalog_capabilities(
                    payload.capabilities, discovery.supported_capabilities, catalog_entry.display_name
                )
                exact_existing.adapter_type = catalog_entry.adapter_type
                exact_existing.base_url = catalog_entry.base_url
                exact_existing.capabilities = list(discovery.supported_capabilities)
                exact_existing.docs_url = catalog_entry.docs_url
                exact_existing.placeholder = catalog_entry.placeholder
                exact_existing.is_enabled = True
                db.flush()
                discovered_model_ids, discovered_total, _ = _register_discovered_models(
                    db, exact_existing.slug, discovery
                )
                provider_registry.register_dynamic(
                    slug=exact_existing.slug,
                    adapter_type=exact_existing.adapter_type,
                    base_url=exact_existing.base_url,
                    requires_api_key=True,
                )
                prov = exact_existing
                target_provider_slug = prov.slug
                caps = granted_caps
                is_new_custom = True
                integration_status = "connected"
                integration_message = (
                    f"Connected '{prov.display_name}' ({len(discovered_model_ids)} verified model(s) added "
                    f"to Dynamic Model Routing with permissions: {', '.join(granted_caps)}). "
                    "Your active model was not changed."
                )
                # Skip the new-provider creation block below
                auto_resolved_slug = prov.slug
                catalog_entry = None
            else:
                raise ValidationError(
                    f"Provider '{exact_existing.display_name}' is already registered. Select it directly or choose a different provider name."
                )

        if auto_resolved_slug is None or (auto_resolved_slug is not None and catalog_entry is not None):
            if catalog_entry is not None:
                canonical_slug = catalog_entry.slug
                canonical_display = catalog_entry.display_name
            else:
                canonical_slug = slug
                canonical_display = display_name

            existing = (
                db.query(ProviderConfiguration)
                .filter(
                    (ProviderConfiguration.slug == canonical_slug)
                    | (func.lower(ProviderConfiguration.display_name) == canonical_display.lower())
                    | (func.lower(ProviderConfiguration.display_name) == display_name.lower())
                )
                .first()
            )
            if existing:
                raise ValidationError(
                    f"Provider '{existing.display_name}' is already registered. Select it directly or choose a different provider name."
                )

            if catalog_entry is not None:
                # Recognized provider: authenticate API key, discover live models,
                # and verify supported capabilities BEFORE marking connected.
                discovery = await discover_and_validate_provider(catalog_entry, clean_key)

                # Determine permitted capabilities: strictly intersect user selection with
                # verified discovered capabilities & adapter capabilities.
                supported_set = set(discovery.supported_capabilities)
                if payload.capabilities:
                    requested_clean = []
                    for raw_cap in payload.capabilities:
                        c = str(raw_cap or "").strip().lower()
                        if c not in ALL_KNOWN_CAPABILITIES:
                            raise ValidationError(f"Unsupported permission '{c}'.")
                        if c not in requested_clean:
                            requested_clean.append(c)
                    granted_caps = [c for c in requested_clean if c in supported_set]
                    if not granted_caps:
                        raise ValidationError(
                            f"None of the selected permissions are supported by discovered '{canonical_display}' models. "
                            f"Supported capabilities: {', '.join(discovery.supported_capabilities)}."
                        )
                else:
                    granted_caps = list(discovery.supported_capabilities)

                prov = ProviderConfiguration(
                    slug=canonical_slug,
                    display_name=canonical_display,
                    adapter_type=catalog_entry.adapter_type,
                    base_url=catalog_entry.base_url,
                    capabilities=list(discovery.supported_capabilities),
                    requires_api_key=True,
                    docs_url=catalog_entry.docs_url,
                    placeholder=catalog_entry.placeholder,
                    is_enabled=True,
                )
                db.add(prov)
                try:
                    db.flush()
                except IntegrityError:
                    db.rollback()
                    raise ValidationError(f"Provider '{canonical_display}' is already registered.")

                # Register discovered models at lower priority (25+) so the user's
                # currently active primary model is NEVER changed automatically.
                for idx, m in enumerate(discovery.models):
                    if m.context_limit:
                        set_cached_context_limit(canonical_slug, m.model_id, m.context_limit)
                    for cap in m.capabilities:
                        exists_model = (
                            db.query(ModelConfiguration.id)
                            .filter(
                                ModelConfiguration.provider == canonical_slug,
                                ModelConfiguration.model_id == m.model_id,
                                ModelConfiguration.capability == cap,
                            )
                            .first()
                        )
                        if not exists_model:
                            db.add(
                                ModelConfiguration(
                                    provider=canonical_slug,
                                    model_id=m.model_id,
                                    capability=cap,
                                    tier=m.tier,
                                    priority=25 + idx,
                                    daily_limit=100,
                                    timeout_seconds=45.0,
                                    is_enabled=True,
                                )
                            )
                    discovered_model_ids.append(m.model_id)
                discovered_total = discovery.model_count_total

                provider_registry.register_dynamic(
                    slug=prov.slug,
                    adapter_type=prov.adapter_type,
                    base_url=prov.base_url,
                    requires_api_key=True,
                )
                target_provider_slug = prov.slug
                caps = granted_caps
                is_new_custom = True
                integration_status = "connected"
                integration_message = (
                    f"Connected '{canonical_display}' ({len(discovered_model_ids)} verified model(s) added "
                    f"to Dynamic Model Routing with permissions: {', '.join(granted_caps)}). "
                    "Your active model was not changed."
                )
            else:
                # Unknown provider: never invent endpoints, model IDs, or capabilities.
                prov = ProviderConfiguration(
                    slug=canonical_slug,
                    display_name=canonical_display,
                    adapter_type="openai_compatible",
                    base_url="",
                    capabilities=[],
                    requires_api_key=True,
                    docs_url="",
                    placeholder="Paste API key...",
                    is_enabled=False,
                )
                db.add(prov)
                try:
                    db.flush()
                except IntegrityError:
                    db.rollback()
                    raise ValidationError(f"Provider '{canonical_display}' is already registered.")

                provider_registry.register_dynamic(
                    slug=prov.slug,
                    adapter_type=prov.adapter_type,
                    base_url="",
                    requires_api_key=True,
                )
                target_provider_slug = prov.slug
                caps = _validate_capabilities(payload.capabilities, prov, is_unintegrated_custom=True)
                is_new_custom = True
                integration_status = "requires_integration"
                integration_message = (
                    f"Integration Required: No verified adapter or key format matched '{canonical_display}'. "
                    "Your API key is stored encrypted in the vault, but the provider is not marked connected "
                    "and no unsupported permissions were granted."
                )
    else:
        stale_unintegrated_prov = None
        prov = _get_provider_row(db, payload.provider)
        target_provider_slug = prov.slug
        is_unintegrated = not _is_provider_integrated(prov)

        if is_unintegrated:
            resolved_builtin = (
                resolve_builtin_provider_slug(prov.display_name or prov.slug)
                or detect_provider_by_api_key(clean_key)
            )
            resolved_catalog = provider_registry.lookup_catalog(prov.display_name or prov.slug)
            if resolved_builtin is not None:
                existing_builtin = (
                    db.query(ProviderConfiguration)
                    .filter(ProviderConfiguration.slug == resolved_builtin)
                    .first()
                )
                if existing_builtin is not None and _is_provider_integrated(existing_builtin):
                    if prov.slug != existing_builtin.slug:
                        stale_unintegrated_prov = prov
                    prov = existing_builtin
                    target_provider_slug = prov.slug
                    is_unintegrated = False
            elif resolved_catalog is not None:
                discovery = await discover_and_validate_provider(resolved_catalog, clean_key)
                granted_caps = _grant_catalog_capabilities(
                    payload.capabilities, discovery.supported_capabilities, resolved_catalog.display_name
                )
                prov.adapter_type = resolved_catalog.adapter_type
                prov.base_url = resolved_catalog.base_url
                prov.capabilities = list(discovery.supported_capabilities)
                prov.docs_url = resolved_catalog.docs_url
                prov.placeholder = resolved_catalog.placeholder
                prov.is_enabled = True
                db.flush()
                discovered_model_ids, discovered_total, _ = _register_discovered_models(
                    db, prov.slug, discovery
                )
                provider_registry.register_dynamic(
                    slug=prov.slug,
                    adapter_type=prov.adapter_type,
                    base_url=prov.base_url,
                    requires_api_key=True,
                )
                caps = granted_caps
                is_new_custom = True
                is_unintegrated = False
                integration_status = "connected"
                integration_message = (
                    f"Connected '{prov.display_name}' ({len(discovered_model_ids)} verified model(s) added "
                    f"to Dynamic Model Routing with permissions: {', '.join(granted_caps)}). "
                    "Your active model was not changed."
                )

        if is_unintegrated:
            integration_status = "requires_integration"
            integration_message = (
                f"Integration Required: Provider '{prov.display_name}' requires adapter/endpoint "
                "integration before it can be marked connected or used for routing."
            )
        if integration_status != "connected":
            caps = _validate_capabilities(
                payload.capabilities,
                prov,
                is_unintegrated_custom=is_unintegrated,
            )

        # For built-in Google Gemini, validate the key & discover models securely
        # against the official API without overwriting existing models/priorities.
        if target_provider_slug == "gemini" and get_settings().VALIDATE_GEMINI_ON_CREATE:
            discovery = await discover_gemini_models(prov.base_url, clean_key)
            discovered_model_ids, discovered_total, added_models = _register_discovered_models(
                db, "gemini", discovery
            )
            if not prov.is_enabled:
                prov.is_enabled = True
            integration_status = "connected"
            integration_message = (
                f"Connected 'Google Gemini' ({discovered_total} supported model(s) verified"
                f"{f', {added_models} newly registered' if added_models else ''}). "
                "Existing Gemini configuration was preserved."
            )

    if payload.is_active:
        deact_q = db.query(ProviderApiKey).filter(
            ProviderApiKey.provider == target_provider_slug,
            ProviderApiKey.is_active.is_(True),
        )
        if current_user.role != "admin":
            deact_q = deact_q.filter(ProviderApiKey.created_by_user_id == current_user.id)
        deact_q.update({"is_active": False})

    if not target_provider_slug or target_provider_slug == "custom":
        raise ValidationError("Please provide a valid provider name instead of 'custom'.")

    row = ProviderApiKey(
        label=payload.label.strip(),
        provider=target_provider_slug,
        encrypted_key=encrypt_secret(clean_key),
        key_mask=mask_secret(clean_key),
        capabilities=caps,
        is_active=payload.is_active,
        created_by_user_id=current_user.id,
    )
    db.add(row)
    db.flush()
    if stale_unintegrated_prov is not None:
        _cleanup_unintegrated_provider_if_orphaned(db, stale_unintegrated_prov)
    db.commit()
    db.refresh(row)

    if is_new_custom:
        refresh_dynamic_key_cache(db)
    else:
        refresh_user_provider_keys(db, row.created_by_user_id, row.provider)
    return _to_key_response(
        row,
        {prov.slug: prov},
        integration_status=integration_status or "connected",
        integration_message=integration_message,
        discovered_models_count=discovered_total,
        discovered_models=discovered_model_ids,
    )


@router.patch("/{key_id}", response_model=ApiKeyResponse)
def update_api_key(
    key_id: str,
    payload: ApiKeyUpdateRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    key_q = db.query(ProviderApiKey).filter(ProviderApiKey.id == key_id)
    if current_user.role != "admin":
        key_q = key_q.filter(ProviderApiKey.created_by_user_id == current_user.id)
    row = key_q.first()
    if not row:
        raise NotFoundError("API key entry not found.")

    prov = db.query(ProviderConfiguration).filter(ProviderConfiguration.slug == row.provider).first()
    if payload.label is not None:
        row.label = payload.label.strip()
    if payload.api_key is not None:
        clean_key = payload.api_key.strip()
        row.encrypted_key = encrypt_secret(clean_key)
        row.key_mask = mask_secret(clean_key)
    if payload.capabilities is not None:
        if prov is not None:
            row.capabilities = _validate_capabilities(
                payload.capabilities,
                prov,
                is_unintegrated_custom=not _is_provider_integrated(prov),
            )
        else:
            row.capabilities = []
    if payload.is_active is not None:
        if payload.is_active:
            other_q = db.query(ProviderApiKey).filter(
                ProviderApiKey.provider == row.provider,
                ProviderApiKey.id != row.id,
                ProviderApiKey.is_active.is_(True),
            )
            if current_user.role != "admin":
                other_q = other_q.filter(ProviderApiKey.created_by_user_id == current_user.id)
            other_q.update({"is_active": False})
        row.is_active = payload.is_active

    db.commit()
    db.refresh(row)

    refresh_user_provider_keys(db, row.created_by_user_id, row.provider)
    return _to_key_response(row, {prov.slug: prov} if prov else {})


@router.delete("/{key_id}", status_code=status.HTTP_204_NO_CONTENT)
def revoke_api_key(
    key_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    del_q = db.query(ProviderApiKey).filter(ProviderApiKey.id == key_id)
    if current_user.role != "admin":
        del_q = del_q.filter(ProviderApiKey.created_by_user_id == current_user.id)
    row = del_q.first()
    if not row:
        raise NotFoundError("API key entry not found.")
    owner_id = row.created_by_user_id
    provider_slug = row.provider
    db.delete(row)
    db.flush()
    prov = db.query(ProviderConfiguration).filter(ProviderConfiguration.slug == provider_slug).first()
    removed_orphan = _cleanup_unintegrated_provider_if_orphaned(db, prov)
    db.commit()

    if removed_orphan:
        refresh_dynamic_key_cache(db)
    else:
        refresh_user_provider_keys(db, owner_id, provider_slug)
    return None


# ---- Dynamic Provider Management ----

@router.post("/providers", response_model=ProviderStatusItem, status_code=status.HTTP_201_CREATED)
def register_provider(
    payload: ProviderCreateRequest,
    current_user: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    existing = db.query(ProviderConfiguration).filter(ProviderConfiguration.slug == payload.slug).first()
    if existing:
        raise ValidationError(f"Provider '{payload.slug}' is already registered.")
    prov = ProviderConfiguration(
        slug=payload.slug,
        display_name=payload.display_name.strip(),
        adapter_type=payload.adapter_type,
        base_url=payload.base_url.strip(),
        capabilities=list(payload.capabilities),
        requires_api_key=payload.requires_api_key,
        docs_url=payload.docs_url.strip(),
        placeholder=payload.placeholder.strip(),
        is_enabled=payload.is_enabled,
    )
    db.add(prov)
    db.commit()
    db.refresh(prov)

    refresh_dynamic_key_cache(db)
    provider_registry.register_dynamic(
        slug=prov.slug,
        adapter_type=prov.adapter_type,
        base_url=prov.base_url,
        requires_api_key=prov.requires_api_key,
    )
    return next(item for item in _provider_statuses(db, user_id=current_user.id) if item.provider == prov.slug)


@router.patch("/providers/{slug}", response_model=ProviderStatusItem)
def update_provider(
    slug: str,
    payload: ProviderUpdateRequest,
    current_user: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    prov = _get_provider_row(db, slug)
    if payload.display_name is not None:
        prov.display_name = payload.display_name.strip()
    if payload.base_url is not None and payload.base_url.strip() != prov.base_url:
        # Prevent redirecting a provider's base_url when another user owns an active key for it
        foreign_key = (
            db.query(ProviderApiKey.id)
            .filter(
                ProviderApiKey.provider == slug,
                ProviderApiKey.is_active.is_(True),
                ProviderApiKey.created_by_user_id != current_user.id,
            )
            .first()
        )
        if foreign_key and current_user.role != "admin":
            raise ValidationError("Cannot change the base URL for a provider with another user's active key.")
        prov.base_url = payload.base_url.strip()
    if payload.capabilities is not None:
        prov.capabilities = list(payload.capabilities)
    if payload.requires_api_key is not None:
        prov.requires_api_key = payload.requires_api_key
    if payload.is_enabled is not None:
        prov.is_enabled = payload.is_enabled
    db.commit()
    refresh_dynamic_key_cache(db)
    return next(item for item in _provider_statuses(db, user_id=current_user.id) if item.provider == prov.slug)


# ---- Dynamic Model Registry Management ----

@router.get("/models", response_model=list[ModelConfigResponse])
async def list_models(
    capability: str | None = None,
    conversation_id: str | None = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    from app.router.model_metadata import enrich_model_configs_with_usage

    q = db.query(ModelConfiguration)
    if capability:
        q = q.filter(ModelConfiguration.capability == capability)
    rows = q.order_by(ModelConfiguration.capability.asc(), ModelConfiguration.priority.asc()).all()
    enriched_models, _, _ = await enrich_model_configs_with_usage(
        db, current_user.id, rows, conversation_id
    )
    return [ModelConfigResponse(**m) for m in enriched_models]


@router.post("/models", response_model=ModelConfigResponse, status_code=status.HTTP_201_CREATED)
def create_model(
    payload: ModelConfigCreateRequest,
    current_user: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    _get_provider_row(db, payload.provider.strip().lower())
    model = ModelConfiguration(
        provider=payload.provider.strip().lower(),
        model_id=payload.model_id.strip(),
        capability=payload.capability.strip().lower(),
        tier=payload.tier,
        priority=payload.priority,
        daily_limit=payload.daily_limit,
        timeout_seconds=payload.timeout_seconds,
        is_enabled=payload.is_enabled,
    )
    db.add(model)
    db.commit()
    db.refresh(model)
    return model


@router.patch("/models/{model_config_id}", response_model=ModelConfigResponse)
def update_model(
    model_config_id: str,
    payload: ModelConfigUpdateRequest,
    current_user: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    model = db.query(ModelConfiguration).filter(ModelConfiguration.id == model_config_id).first()
    if not model:
        raise NotFoundError("Model configuration not found.")
    if payload.priority is not None:
        model.priority = payload.priority
    if payload.daily_limit is not None:
        model.daily_limit = payload.daily_limit
    if payload.timeout_seconds is not None:
        model.timeout_seconds = payload.timeout_seconds
    if payload.tier is not None:
        model.tier = payload.tier
    if payload.is_enabled is not None:
        model.is_enabled = payload.is_enabled
    db.commit()
    db.refresh(model)
    return model


@router.delete("/models/{model_config_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_model(
    model_config_id: str,
    current_user: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    model = db.query(ModelConfiguration).filter(ModelConfiguration.id == model_config_id).first()
    if not model:
        raise NotFoundError("Model configuration not found.")
    db.delete(model)
    db.commit()
    return None
