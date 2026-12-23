from fastapi import APIRouter, Depends, status
from sqlalchemy.orm import Session
from app.core.exceptions import NotFoundError, ValidationError
from app.database.models import ModelConfiguration, ProviderApiKey, ProviderConfiguration, User
from app.database.session import get_db
from app.integrations.registry import provider_registry
from app.schemas.api_key import (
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


def _to_key_response(row: ProviderApiKey, provider_map: dict[str, ProviderConfiguration]) -> ApiKeyResponse:
    prov = provider_map.get(row.provider)
    return ApiKeyResponse(
        id=row.id,
        label=row.label,
        provider=row.provider,
        provider_display_name=prov.display_name if prov else row.provider.title(),
        key_mask=row.key_mask,
        capabilities=row.capabilities or (prov.capabilities if prov else []),
        is_active=row.is_active,
        last_used_at=row.last_used_at,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _provider_statuses(db: Session, user_id: str | None = None) -> list[ProviderStatusItem]:
    rows = db.query(ProviderConfiguration).order_by(ProviderConfiguration.created_at.asc()).all()
    items: list[ProviderStatusItem] = []
    for p in rows:
        source = get_effective_key_source(p.slug, user_id=user_id)
        if source == "none" and not p.requires_api_key and p.is_enabled:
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
                configured=(p.is_enabled and source != "none"),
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
def create_api_key(
    payload: ApiKeyCreateRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    prov = _get_provider_row(db, payload.provider)
    clean_key = payload.api_key.strip()
    caps = list(payload.capabilities) if payload.capabilities else list(prov.capabilities or [])

    if payload.is_active:
        deact_q = db.query(ProviderApiKey).filter(
            ProviderApiKey.provider == payload.provider,
            ProviderApiKey.is_active.is_(True),
        )
        if current_user.role != "admin":
            deact_q = deact_q.filter(ProviderApiKey.created_by_user_id == current_user.id)
        deact_q.update({"is_active": False})

    row = ProviderApiKey(
        label=payload.label.strip(),
        provider=payload.provider,
        encrypted_key=encrypt_secret(clean_key),
        key_mask=mask_secret(clean_key),
        capabilities=caps,
        is_active=payload.is_active,
        created_by_user_id=current_user.id,
    )
    db.add(row)
    db.commit()
    db.refresh(row)

    refresh_user_provider_keys(db, row.created_by_user_id, row.provider)
    return _to_key_response(row, {prov.slug: prov})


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

    if payload.label is not None:
        row.label = payload.label.strip()
    if payload.api_key is not None:
        clean_key = payload.api_key.strip()
        row.encrypted_key = encrypt_secret(clean_key)
        row.key_mask = mask_secret(clean_key)
    if payload.capabilities is not None:
        row.capabilities = list(payload.capabilities)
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
    prov = db.query(ProviderConfiguration).filter(ProviderConfiguration.slug == row.provider).first()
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
    db.commit()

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
