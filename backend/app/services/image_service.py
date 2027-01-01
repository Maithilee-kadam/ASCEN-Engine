import re
from typing import Any, Optional
from sqlalchemy.orm import Session
from app.core.exceptions import NotFoundError, ProviderError, ValidationError
from app.database.models import FileRecord
from app.integrations.base import ChatMessage
from app.router.omni_router import OmniRouter, omni_router
from app.security.file_validation import (
    resolve_user_storage_path,
    save_user_file,
    validate_image_bytes,
)

# Trend presets for Mode 2 (Reference Photo Transformation).
# Presets NEVER override the user's custom instructions — they provide cohesive style framing.
TREND_PRESETS: list[dict[str, str]] = [
    {
        "id": "bollywood_90s",
        "label": "1990s Bollywood",
        "description": "Glamorous classic Hindi cinema portrait with warm golden glow",
        "style_guidance": (
            "1990s Bollywood Hindi cinema fashion and portrait transformation; "
            "era-appropriate cinematic styling, clothing, and hairstyle inspired by classic 90s Indian "
            "film aesthetics and matched strictly to the subject's gender presentation; "
            "dramatic classic studio backdrop, warm golden rim lighting, rich Kodak warm film color grading, "
            "gentle 35mm film grain, soft halation, shallow depth of field, timeless romantic film composition"
        ),
    },
    {
        "id": "vintage_90s",
        "label": "1990s Vintage Portrait",
        "description": "Authentic 90s studio portrait with soft analog texture",
        "style_guidance": (
            "authentic 1990s vintage portrait transformation; understated 90s era fashion, casual retro "
            "clothing, and natural 90s hairstyle matched strictly to the subject's gender presentation; "
            "soft diffused studio lighting, muted warm nostalgic color tones, subtle 35mm analog film grain, "
            "classic portrait studio backdrop, candid timeless framing"
        ),
    },
    {
        "id": "y2k_fashion",
        "label": "Y2K Fashion",
        "description": "Early-2000s glossy editorial pop fashion vibe",
        "style_guidance": (
            "early-2000s Y2K pop-editorial fashion transformation; sleek Y2K-inspired outfit, hairstyle, "
            "and subtle metallic or chrome accessories matched strictly to the subject's gender presentation; "
            "cool pastel and silver color palette, crisp direct flash photography, glossy magazine finish, "
            "clean minimalist futuristic backdrop"
        ),
    },
    {
        "id": "retro_film",
        "label": "Retro Film Photography",
        "description": "Analog 35mm Kodak Portra look with organic grain",
        "style_guidance": (
            "retro analog 35mm film photography transformation; understated timeless vintage-inspired styling "
            "matched strictly to the subject's gender presentation; Kodak Portra 400 color grading, natural "
            "window lighting, gentle halation and organic film grain, soft atmospheric shadows, candid editorial composition"
        ),
    },
    {
        "id": "cinematic_portrait",
        "label": "Cinematic Portrait",
        "description": "Dramatic movie-still lighting and moody color grading",
        "style_guidance": (
            "dramatic feature-film movie-still portrait transformation; polished screen-ready moody styling "
            "and cinematic presence matched strictly to the subject's gender presentation; chiaroscuro lighting "
            "with teal and amber color grading, 85mm lens shallow bokeh, rich atmospheric background, crisp detail"
        ),
    },
    {
        "id": "vintage_magazine",
        "label": "Vintage Magazine Cover",
        "description": "Retro editorial studio portrait with classic glamour lighting",
        "style_guidance": (
            "classic retro fashion magazine cover editorial transformation; poised refined editorial styling, "
            "tailored period clothing, and polished hairstyle matched strictly to the subject's gender presentation; "
            "soft sculptural key lighting, crisp vintage color print finish, clean uncluttered studio backdrop "
            "without text or gibberish overlays"
        ),
    },
    {
        "id": "anime_transform",
        "label": "Anime Transformation",
        "description": "Clean hand-painted Japanese animation character portrait",
        "style_guidance": (
            "high-craft hand-painted Japanese anime character portrait illustration; clean crisp linework, "
            "soft cel shading, stylized anime clothing, accessories, and expressive hair rendering matched "
            "to the subject's recognizable likeness and gender presentation; vibrant painted scenic background"
        ),
    },
    {
        "id": "professional_portrait",
        "label": "Professional Portrait",
        "description": "Sharp modern corporate headshot with studio lighting",
        "style_guidance": (
            "polished modern corporate headshot transformation; sharp tailored smart-professional attire "
            "and neat camera-ready grooming matched strictly to the subject's gender presentation; confident "
            "natural expression, softly blurred modern office background, balanced studio key and fill lighting"
        ),
    },
    {
        "id": "custom",
        "label": "Custom Prompt",
        "description": "Use your own transformation instructions freely",
        "style_guidance": "",
    },
]

_PRESETS_BY_ID = {p["id"]: p for p in TREND_PRESETS}


_EXPLICIT_APPEARANCE_RE = re.compile(
    r"\b("
    r"woman|women|female|girl|lady|actress|bride|feminine|"
    r"man|men|male|boy|gentleman|actor|groom|masculine|"
    r"she|her|hers|he|him|his|"
    r"gender\s*swap|swap\s*gender|change\s*gender|turn\s+into\s+a\s+(?:woman|man|girl|boy)|"
    r"outfit|wardrobe|clothing|clothes|attire|wear(?:ing)?|dressed\s+in|costume|"
    r"saree|sari|chiffon|lehenga|dupatta|blouse|kurta|kurti|sherwani|dhoti|suit|tuxedo|blazer|jacket|shirt|dress|gown|skirt|heels|"
    r"makeup|make-up|lipstick|lip\s*gloss|matte\s*lip|kohl|kajal|eyeliner|mascara|blush|eyeshadow|"
    r"bindi|sindoor|tilak|forehead\s+decoration|maang\s+tikka|nath|nose\s+ring|mehendi|henna|"
    r"jewelry|jewellery|ornaments?|earrings?|necklace|choker|bangles?|bracelet|chain|jhumka|mangalsutra|anklet|accessories|"
    r"beard|bearded|mustache|moustache|goatee|stubble|clean[- ]shaven|hairstyle|haircut|wig"
    r")\b",
    re.IGNORECASE,
)

# Strict gendered or opposite-gender-risk terms a blind text-only LLM must NEVER invent unrequested
_UNREQUESTED_GENDERED_INJECTION_RE = re.compile(
    r"\b("
    r"she|her|hers|he|him|his|"
    r"woman|women|female|girl|lady|actress|bride|feminine|"
    r"man|men|male|boy|gentleman|actor|groom|masculine|"
    r"chiffon\s+saree|saree|sari|lehenga|dupatta|blouse|kurta|kurti|sherwani|dhoti|tuxedo|gown|skirt|heels|"
    r"bindi|sindoor|tilak|forehead\s+decoration|maang\s+tikka|nath|nose\s+ring|mehendi|henna|"
    r"kohl|kohl-lined|kajal|eyeliner|mascara|lipstick|matte\s+lip|warm-toned\s+lips|lip\s+gloss|eyeshadow|blush|makeup|make-up|"
    r"gold\s+jewelry|gold-toned\s+jewelry|traditional\s+jewelry|earrings?|bangles?|necklace|choker|jhumka|mangalsutra|anklet|"
    r"beard|bearded|mustache|moustache|goatee|stubble|clean[- ]shaven"
    r")\b",
    re.IGNORECASE,
)

# Extra wardrobe/styling changes blocked ONLY in `subtle` mode when not explicitly requested
_SUBTLE_DISALLOWED_STYLING_RE = re.compile(
    r"\b("
    r"festive\s+attire|traditional\s+attire|traditional\s+wear|retro\s+clothing|business\s+attire|"
    r"tailored\s+attire|trendy\s+outfit|new\s+outfit|changed\s+outfit|new\s+hairstyle|period\s+hairstyle|"
    r"dressed\s+in|wear(?:ing)?\s+(?:a|an|sleek|trendy|tailored|retro|vintage|traditional|festive)|"
    r"embroidered\s+attire|intricate\s+embroidery|metallic\s+accents"
    r")\b",
    re.IGNORECASE,
)

_LEVEL_IDENTITY_CONSTRAINTS: dict[str, str] = {
    "subtle": (
        "Keep the exact same person from the reference photo with their recognizable facial identity, "
        "facial structure, gender presentation, original clothing, original hairstyle, original accessories, "
        "and original pose. Transform only lighting, background, color grading, camera aesthetics, and film "
        "effects; do not add unrequested bindi, sindoor, saree, lehenga, makeup, jewelry, beard, mustache, "
        "or clothing changes."
    ),
    "balanced": (
        "Keep the exact same person from the reference photo with their recognizable facial identity, "
        "facial structure, core facial features, and gender presentation. Apply trend-appropriate clothing, "
        "hairstyle, accessories, background, lighting, and reasonable pose/composition matching the subject's "
        "gender presentation; never add unrequested bindi, sindoor, saree, lehenga, feminine makeup, or "
        "feminine jewelry onto a male subject, and never add unrequested beard, mustache, sherwani, or "
        "masculine styling onto a female subject."
    ),
    "creative": (
        "Keep the exact same recognizable person from the reference photo with their recognizable facial "
        "identity and gender presentation (unless explicitly requested otherwise by the user). Apply bold "
        "trend-inspired changes to clothing, hairstyle, accessories, background, composition, and pose "
        "matching the subject's gender presentation; never add unrequested bindi, sindoor, saree, lehenga, "
        "feminine makeup, or feminine jewelry onto a male subject, and never add unrequested beard, mustache, "
        "sherwani, or masculine styling onto a female subject."
    ),
}

# Backwards-compatible alias referencing the default balanced policy
_FINAL_IDENTITY_CONSTRAINT = _LEVEL_IDENTITY_CONSTRAINTS["balanced"]


_SUBTLE_ATMOSPHERE_BY_PRESET: dict[str, str] = {
    "bollywood_90s": (
        "1990s Bollywood Hindi cinema photographic atmosphere; dramatic classic studio backdrop, "
        "warm golden rim lighting, rich Kodak warm film color grading, gentle 35mm film grain, "
        "soft halation, shallow depth of field, timeless romantic film composition"
    ),
    "vintage_90s": (
        "authentic 1990s vintage portrait photographic atmosphere; soft diffused studio lighting, "
        "muted warm nostalgic color tones, subtle 35mm analog film grain, classic portrait studio "
        "backdrop, candid timeless framing"
    ),
    "y2k_fashion": (
        "early-2000s Y2K pop-editorial photographic atmosphere; cool pastel and silver color palette, "
        "crisp direct flash photography, glossy magazine finish, clean minimalist futuristic backdrop"
    ),
    "retro_film": (
        "retro analog 35mm film photography aesthetic; Kodak Portra 400 color grading, natural window "
        "lighting, gentle halation and organic film grain, soft atmospheric shadows, candid editorial composition"
    ),
    "cinematic_portrait": (
        "dramatic feature-film movie-still photographic atmosphere; chiaroscuro lighting with teal "
        "and amber color grading, 85mm lens shallow bokeh, rich atmospheric background, crisp detail"
    ),
    "vintage_magazine": (
        "classic retro fashion magazine cover photographic atmosphere; soft sculptural key lighting, "
        "crisp vintage color print finish, clean uncluttered studio backdrop without text or gibberish overlays"
    ),
    "anime_transform": (
        "high-craft hand-painted Japanese anime portrait illustration style; clean crisp linework, "
        "soft cel shading, vibrant painted scenic background"
    ),
    "professional_portrait": (
        "polished modern corporate headshot photographic atmosphere; softly blurred modern office "
        "background, balanced studio key and fill lighting, crisp sharp portrait framing"
    ),
    "custom": "",
}


def _preset_style_for_level(preset_id: str, level: str) -> str:
    if level == "subtle" and preset_id in _SUBTLE_ATMOSPHERE_BY_PRESET:
        return _SUBTLE_ATMOSPHERE_BY_PRESET[preset_id]
    preset = _PRESETS_BY_ID.get(preset_id or "custom") or _PRESETS_BY_ID["custom"]
    return preset["style_guidance"]


def _resolve_transform_level(strength: float) -> str:
    """Maps existing transformation strength (0.15-0.92) to internal transformation level."""
    s = float(strength if strength is not None else 0.55)
    if s <= 0.42:
        return "subtle"
    if s <= 0.68:
        return "balanced"
    return "creative"


def _user_explicitly_requested_appearance(user_prompt: str) -> bool:
    return bool(_EXPLICIT_APPEARANCE_RE.search(user_prompt or ""))


def _validate_enhanced_prompt(
    enhanced: str,
    *,
    user_prompt: str,
    deterministic_fallback: str,
    level: str = "balanced",
) -> tuple[str, bool]:
    """Blocks unrequested gendered/conflicting hallucinations from the text-only enhancer.

    - Explicit user requests always pass through untouched.
    - All levels block unrequested gender-specific terms/pronouns (bindi, sindoor, saree,
      lehenga, makeup, lipstick, jewelry, earrings, beard, mustache, sherwani, he/she, etc.).
    - Only `subtle` additionally blocks generic wardrobe/hairstyle changes; `balanced` and
      `creative` permit gender-neutral trend styling phrases.
    """
    clean_enhanced = " ".join((enhanced or "").strip().strip('"').split())
    if len(clean_enhanced) < 20:
        return deterministic_fallback, False
    if _user_explicitly_requested_appearance(user_prompt):
        return clean_enhanced[:1600], True
    if _UNREQUESTED_GENDERED_INJECTION_RE.search(clean_enhanced):
        return deterministic_fallback, False
    if level == "subtle" and _SUBTLE_DISALLOWED_STYLING_RE.search(clean_enhanced):
        return deterministic_fallback, False
    return clean_enhanced[:1600], True


def _ensure_identity_constraint(
    prompt: str,
    *,
    user_prompt: str = "",
    level: str = "balanced",
    max_len: int = 1600,
) -> str:
    """Guarantees the final provider prompt retains an un-truncated level-aware identity constraint.

    Respects explicit user requests for gender/outfit/appearance changes without overriding them.
    """
    clean = (prompt or "").strip()
    resolved_level = level if level in _LEVEL_IDENTITY_CONSTRAINTS else "balanced"
    if _user_explicitly_requested_appearance(user_prompt):
        prefix = (
            "Depict the exact same person from the reference photo while preserving their "
            "recognizable facial identity and applying the user's explicit styling instructions. "
        )
    else:
        prefix = f"{_LEVEL_IDENTITY_CONSTRAINTS[resolved_level]} "

    lowered = clean[:max_len].lower()
    if (
        "unrequested bindi, sindoor, saree, lehenga" in lowered
        or "unrequested bindi, sindoor, makeup" in lowered
        or ("preserving their recognizable facial identity" in lowered and "explicit styling" in lowered)
    ):
        return clean[:max_len]

    if not clean:
        return prefix.strip()[:max_len]

    available = max(0, max_len - len(prefix))
    return f"{prefix}{clean[:available]}".strip()


def _strength_instruction(strength: float) -> str:
    level = _resolve_transform_level(strength)
    if level == "subtle":
        return (
            "Subtle transformation: preserve the exact same person, facial identity, facial structure, "
            "gender presentation, original clothing, original hairstyle, original accessories, and original "
            "pose while refining lighting, background atmosphere, color grading, and photographic finish."
        )
    if level == "balanced":
        return (
            "Balanced trend transformation: preserve the exact same person, recognizable facial identity, "
            "core facial features, and gender presentation while adapting clothing, hairstyle, accessories, "
            "background, lighting, and reasonable pose/composition to fit the selected trend."
        )
    return (
        "Creative trend transformation: preserve the exact same person, recognizable facial identity, "
        "and gender presentation (unless explicitly requested otherwise) while applying bolder "
        "trend-inspired clothing, hairstyle, accessories, background, composition, and pose changes "
        "without extreme unrelated alterations."
    )


class ImageService:
    """Generates images from text prompts via hosted AI APIs, validates image bytes,
    and stores outputs per user.
    """

    def __init__(self, router: Optional[OmniRouter] = None) -> None:
        self.router = router or omni_router

    def list_presets(self) -> list[dict[str, str]]:
        return list(TREND_PRESETS)

    async def enhance_transform_prompt(
        self,
        db: Session,
        *,
        user_id: str,
        user_prompt: str,
        preset_id: str = "custom",
        strength: float = 0.55,
    ) -> tuple[str, bool]:
        """Expands a short user request + optional preset into a focused image-edit prompt.

        Uses existing free-tier `omni_router.route_chat()` with safe deterministic fallback.
        Never drops the user's explicit instructions.
        """
        preset = _PRESETS_BY_ID.get(preset_id or "custom") or _PRESETS_BY_ID["custom"]
        clean_user = (user_prompt or "").strip()
        level = _resolve_transform_level(strength)
        style_guide = _preset_style_for_level(preset["id"], level)
        likeness_note = _strength_instruction(strength)

        fallback_parts = []
        if clean_user:
            fallback_parts.append(clean_user)
        if style_guide:
            fallback_parts.append(style_guide)
        fallback_parts.append(likeness_note)
        fallback_parts.append("Natural skin texture, cohesive lighting, sharp focus, high quality, no watermarks, no garbled text.")
        deterministic_prompt = " ".join(fallback_parts).strip()[:1600]

        if not clean_user and not style_guide:
            return deterministic_prompt, False

        if level == "subtle":
            level_rule = (
                "Transformation level SUBTLE: describe ONLY lighting, background, color grading, camera "
                "aesthetics, and film effects; keep original clothing, hairstyle, accessories, and pose unchanged."
            )
        elif level == "balanced":
            level_rule = (
                "Transformation level BALANCED: describe authentic trend-appropriate clothing, hairstyle, "
                "accessories, lighting, background, color grading, and reasonable pose/composition changes "
                "using strictly gender-neutral wording (e.g. 'period-appropriate attire matched to the subject's "
                "gender presentation', 'era-appropriate hairstyle matching the subject')."
            )
        else:
            level_rule = (
                "Transformation level CREATIVE: describe bolder trend-inspired clothing, hairstyle, "
                "accessories, lighting, background, composition, and pose changes using strictly gender-neutral "
                "wording matched to the subject's gender presentation."
            )

        system_msg = ChatMessage(
            role="system",
            content=(
                "You are an expert prompt writer for reference-photo trend transformation (FLUX.2 / img2img). "
                "You CANNOT see the uploaded reference photograph. Convert the user's request, preset, and "
                "transformation level into ONE concise, vivid paragraph (under 110 words). "
                "Rules you MUST follow: "
                "1) Never assume or claim to know the subject's gender, and never use assumed pronouns "
                "(he/she/his/her); refer only to 'the subject' or 'the person in the reference photo' and use 'their'. "
                "2) NEVER invent gender-specific items unless explicitly requested by the user — do NOT add "
                "bindi, sindoor, saree, lehenga, dupatta, blouse, makeup, lipstick, eyeliner, kohl, earrings, "
                "necklaces, bangles, jewelry, beard, mustache, sherwani, dhoti, or tuxedo on your own. "
                "3) " + level_rule + " "
                "4) Always preserve the subject's recognizable facial identity, facial structure, core features, "
                "and gender presentation unless explicitly requested otherwise. "
                "5) Always honor explicit user instructions, including requested clothing, ornaments, makeup, "
                "facial hair, or appearance transformations. "
                "Do not add text overlays, watermarks, or markdown. Return ONLY the final prompt text."
            ),
        )
        user_msg = ChatMessage(
            role="user",
            content=(
                f"User instruction: {clean_user or '(apply preset trend transformation to the uploaded photo)'}\n"
                f"Selected preset: {preset['label']}\n"
                f"Transformation level: {level}\n"
                f"Preset guidance: {style_guide or 'none'}\n"
                f"Likeness guidance: {likeness_note}"
            ),
        )
        try:
            res = await self.router.route_chat(
                db=db,
                messages=[system_msg, user_msg],
                capability="chat",
                user_id=user_id,
                temperature=0.5,
                max_tokens=220,
            )
            return _validate_enhanced_prompt(
                res.content or "",
                user_prompt=clean_user,
                deterministic_fallback=deterministic_prompt,
                level=level,
            )
        except Exception:
            pass
        return deterministic_prompt, False

    async def generate_artifact(
        self,
        db: Session,
        user_id: str,
        prompt: str,
        width: int = 768,
        height: int = 768,
    ) -> tuple[FileRecord, dict[str, Any]]:
        cleaned_prompt = (prompt or "").strip()
        if not cleaned_prompt:
            raise ValidationError("Please describe the image you would like to generate.")

        result = await self.router.route_image(
            db=db,
            prompt=cleaned_prompt,
            width=width,
            height=height,
            user_id=user_id,
        )

        # Strictly validate bytes, magic signature, MIME type, format, and dimensions
        try:
            meta = validate_image_bytes(result.image_bytes, result.mime_type)
        except ValidationError as exc:
            raise ProviderError(
                message="The image service returned an invalid or corrupted image. Please try again.",
                status_code=502,
                error_code="invalid_image_response",
                internal_detail=f"Image validation failed for {result.provider}/{result.model_id}: {exc.message}",
                retryable=False,
            )

        ext = meta["extension"]
        mime_type = meta["mime_type"]
        stored_name = save_user_file(user_id, ext, result.image_bytes)
        filename = f"generated_{stored_name[:8]}{ext}"

        record = FileRecord(
            user_id=user_id,
            original_name=filename,
            stored_name=stored_name,
            mime_type=mime_type,
            size_bytes=meta["size_bytes"],
            category="generated",
            extracted_text=cleaned_prompt,
        )
        db.add(record)
        db.commit()
        db.refresh(record)

        download_url = f"/api/v1/files/{record.id}/download"
        artifact = {
            "type": "image",
            "status": "completed",
            "filename": record.original_name,
            "name": record.original_name,
            "file_id": record.id,
            "url": download_url,
            "preview_url": download_url,
            "download_url": download_url,
            "mime_type": mime_type,
            "metadata": {
                "width": meta["width"],
                "height": meta["height"],
                "format": meta["format"],
                "size_bytes": meta["size_bytes"],
            },
        }
        return record, artifact

    async def transform_artifact(
        self,
        db: Session,
        *,
        user_id: str,
        reference_file_id: str,
        prompt: str = "",
        preset_id: str = "custom",
        strength: float = 0.55,
        enhance_prompt: bool = True,
        allow_community_provider: bool = False,
        width: int = 768,
        height: int = 768,
    ) -> tuple[FileRecord, dict[str, Any]]:
        """Transforms a user-owned uploaded reference photo without modifying the original."""
        preset = _PRESETS_BY_ID.get(preset_id or "custom")
        if preset is None:
            raise ValidationError("Unknown style preset selected.")
        clean_user_prompt = (prompt or "").strip()
        if not clean_user_prompt and preset["id"] == "custom":
            raise ValidationError("Please select a style preset or enter transformation instructions.")

        ref_record = (
            db.query(FileRecord)
            .filter(FileRecord.id == reference_file_id, FileRecord.user_id == user_id)
            .first()
        )
        if not ref_record:
            raise NotFoundError("Reference photo not found.")
        if not (ref_record.mime_type or "").startswith("image/"):
            raise ValidationError("Selected reference file must be an image (PNG, JPG, WebP, or GIF).")

        ref_path = resolve_user_storage_path(user_id, ref_record.stored_name)
        if not ref_path.exists():
            raise NotFoundError("Reference photo file is missing from storage.")
        ref_bytes = ref_path.read_bytes()
        validate_image_bytes(ref_bytes, ref_record.mime_type)

        level = _resolve_transform_level(strength)
        if enhance_prompt:
            final_prompt, was_enhanced = await self.enhance_transform_prompt(
                db,
                user_id=user_id,
                user_prompt=clean_user_prompt,
                preset_id=preset["id"],
                strength=strength,
            )
        else:
            style_for_level = _preset_style_for_level(preset["id"], level)
            parts = [p for p in (clean_user_prompt, style_for_level, _strength_instruction(strength)) if p]
            final_prompt = " ".join(parts).strip()[:1600]
            was_enhanced = False

        # Enforce level-aware identity & gender-presentation preservation at the final prompt boundary
        final_prompt = _ensure_identity_constraint(
            final_prompt,
            user_prompt=clean_user_prompt,
            level=level,
            max_len=1600,
        )

        result = await self.router.route_image_edit(
            db=db,
            prompt=final_prompt,
            reference_image_bytes=ref_bytes,
            reference_mime_type=ref_record.mime_type,
            width=width,
            height=height,
            strength=strength,
            allow_community_provider=allow_community_provider,
            user_id=user_id,
        )

        try:
            meta = validate_image_bytes(result.image_bytes, result.mime_type)
        except ValidationError as exc:
            raise ProviderError(
                message="The image transformation service returned an invalid image. Please try again.",
                status_code=502,
                error_code="invalid_image_response",
                internal_detail=f"Image edit validation failed for {result.provider}/{result.model_id}: {exc.message}",
                retryable=False,
            )

        ext = meta["extension"]
        mime_type = meta["mime_type"]
        stored_name = save_user_file(user_id, ext, result.image_bytes)
        filename = f"transformed_{stored_name[:8]}{ext}"

        record = FileRecord(
            user_id=user_id,
            original_name=filename,
            stored_name=stored_name,
            mime_type=mime_type,
            size_bytes=meta["size_bytes"],
            category="generated",
            extracted_text=final_prompt,
            metadata_json={
                "mode": "photo_transform",
                "preset_id": preset["id"],
                "reference_file_id": ref_record.id,
                "user_prompt": clean_user_prompt,
                "strength": round(float(strength), 2),
                "prompt_enhanced": was_enhanced,
                "provider": result.provider,
                "model_id": result.model_id,
            },
        )
        db.add(record)
        db.commit()
        db.refresh(record)

        download_url = f"/api/v1/files/{record.id}/download"
        artifact = {
            "type": "image",
            "mode": "photo_transform",
            "status": "completed",
            "filename": record.original_name,
            "name": record.original_name,
            "file_id": record.id,
            "reference_file_id": ref_record.id,
            "url": download_url,
            "preview_url": download_url,
            "download_url": download_url,
            "mime_type": mime_type,
            "enhanced_prompt": final_prompt,
            "prompt_enhanced": was_enhanced,
            "preset_id": preset["id"],
            "strength": round(float(strength), 2),
            "provider": result.provider,
            "model_id": result.model_id,
            "metadata": {
                "width": meta["width"],
                "height": meta["height"],
                "format": meta["format"],
                "size_bytes": meta["size_bytes"],
                "mode": "photo_transform",
                "provider": result.provider,
                "model_id": result.model_id,
            },
        }
        return record, artifact

    async def generate(
        self,
        db: Session,
        user_id: str,
        prompt: str,
        width: int = 768,
        height: int = 768,
    ) -> FileRecord:
        record, _ = await self.generate_artifact(
            db=db,
            user_id=user_id,
            prompt=prompt,
            width=width,
            height=height,
        )
        return record


image_service = ImageService()
