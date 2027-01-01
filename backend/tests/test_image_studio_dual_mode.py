import base64
import io

import pytest
from PIL import Image

from app.core.config import get_settings
from app.core.exceptions import ProviderError
from app.database.models import FileRecord, ModelConfiguration, UsageRecord
from app.integrations.aihorde import AIHordeProvider
from app.integrations.base import ProviderImageResponse
from app.integrations.cloudflare import (
    DEFAULT_CLOUDFLARE_EDIT_MODEL,
    CloudflareWorkersAIProvider,
    _prepare_reference_png,
)
from app.router.omni_router import OmniRouter
from tests.conftest import MockAIProvider, register_and_login


def _make_png_bytes(size=(640, 480), color=(110, 140, 210)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color=color).save(buf, format="PNG")
    return buf.getvalue()


def _make_jpeg_bytes(size=(512, 512), color=(210, 160, 120)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color=color).save(buf, format="JPEG")
    return buf.getvalue()


class EditMockProvider(MockAIProvider):
    supports_image_edit = True

    def __init__(self, name: str, *, consent: bool = False, configured: bool = True, error=None, model_id=None):
        super().__init__(name, configured=configured, error=error)
        self.requires_community_consent = consent
        self.edit_calls: list[dict] = []
        self._edit_model_id = model_id or (DEFAULT_CLOUDFLARE_EDIT_MODEL if name == "cloudflare" else "Deliberate")

    async def edit_image(
        self,
        prompt: str,
        reference_image_bytes: bytes,
        reference_mime_type: str,
        model_id: str,
        width: int = 768,
        height: int = 768,
        strength: float = 0.55,
        timeout_seconds: float = 90.0,
    ) -> ProviderImageResponse:
        self.edit_calls.append(
            {
                "prompt": prompt,
                "ref_len": len(reference_image_bytes),
                "ref_mime": reference_mime_type,
                "model_id": model_id,
                "width": width,
                "height": height,
                "strength": strength,
            }
        )
        if self.error:
            raise self.error
        return ProviderImageResponse(
            image_bytes=_make_jpeg_bytes(size=(512, 512)),
            mime_type="image/jpeg",
            provider=self.name,
            model_id=self._edit_model_id,
            latency_ms=120,
        )


def test_mode1_regular_generation_preserved(client, restore_providers):
    headers, _ = register_and_login(client, email="img_m1@example.com", name="Mode 1")
    cf = EditMockProvider("cloudflare", configured=True)
    restore_providers.register(cf)
    restore_providers.register(MockAIProvider("pollinations", configured=False))
    restore_providers.register(MockAIProvider("aihorde", configured=False))

    resp = client.post(
        "/api/v1/multimodal/image/generate",
        json={"prompt": "A calm mountain lake at sunrise", "width": 768, "height": 768},
        headers=headers,
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["success"] is True
    assert resp.json()["file_id"]
    assert len(cf.calls) == 1
    assert len(cf.edit_calls) == 0


def test_mode2_presets_endpoint_requires_auth_and_returns_nine_presets(client):
    assert client.get("/api/v1/multimodal/image/presets").status_code == 401
    headers, _ = register_and_login(client, email="img_pre@example.com", name="Presets")
    resp = client.get("/api/v1/multimodal/image/presets", headers=headers)
    assert resp.status_code == 200
    presets = resp.json()["data"]["presets"]
    ids = {p["id"] for p in presets}
    assert len(presets) == 9
    assert {"bollywood_90s", "vintage_90s", "y2k_fashion", "retro_film", "cinematic_portrait", "vintage_magazine", "anime_transform", "professional_portrait", "custom"} == ids


def test_mode2_transform_preserves_original_enhances_prompt_and_supports_refinement(
    client, db_session, restore_providers
):
    headers, _ = register_and_login(client, email="img_m2@example.com", name="Mode 2")

    # Upload reference photo
    orig_bytes = _make_png_bytes((640, 480))
    up = client.post(
        "/api/v1/files/upload",
        files={"file": ("portrait.png", orig_bytes, "image/png")},
        headers=headers,
    )
    assert up.status_code == 201, up.text
    ref_id = up.json()["id"]

    # Configure text model for prompt enhancement + Cloudflare for edit_image
    cf = EditMockProvider("cloudflare", configured=True)
    text_mock = MockAIProvider(
        "openrouter",
        configured=True,
        reply_text=(
            "Glamorous 1990s Bollywood cinema portrait preserving recognizable facial identity "
            "from the reference photograph, flowing embroidered chiffon saree, warm golden studio rim lighting, soft film grain."
        ),
    )
    restore_providers.register(cf)
    restore_providers.register(text_mock)
    restore_providers.register(MockAIProvider("pollinations", configured=True))
    restore_providers.register(EditMockProvider("aihorde", consent=True, configured=True))

    resp = client.post(
        "/api/v1/multimodal/image/transform",
        json={
            "reference_file_id": ref_id,
            "prompt": "Transform my photo into a 1990s Bollywood actress portrait",
            "preset_id": "bollywood_90s",
            "strength": 0.5,
            "enhance_prompt": True,
            "allow_community_provider": False,
        },
        headers=headers,
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["success"] is True
    assert body["data"]["mode"] == "photo_transform"
    assert body["data"]["prompt_enhanced"] is True
    assert body["data"]["provider"] == "cloudflare"
    assert body["data"]["model_id"] == DEFAULT_CLOUDFLARE_EDIT_MODEL
    assert "recognizable facial identity" in body["data"]["enhanced_prompt"].lower()
    assert len(cf.edit_calls) == 1
    assert cf.edit_calls[0]["strength"] == 0.5

    # Original upload stays untouched in DB
    orig_rec = db_session.query(FileRecord).filter_by(id=ref_id).one()
    assert orig_rec.category == "upload"
    assert orig_rec.original_name == "portrait.png"

    # Refinement uses previous generated image as the new reference!
    gen_id = body["file_id"]
    refine_resp = client.post(
        "/api/v1/multimodal/image/transform",
        json={
            "reference_file_id": gen_id,
            "prompt": "Make the lighting warmer and more dramatic",
            "preset_id": "custom",
            "strength": 0.4,
            "enhance_prompt": False,
            "allow_community_provider": False,
        },
        headers=headers,
    )
    assert refine_resp.status_code == 200
    assert refine_resp.json()["data"]["reference_file_id"] == gen_id
    assert refine_resp.json()["file_id"] != gen_id
    assert len(cf.edit_calls) == 2

    # Usage recorded under image_edit capability
    usage = db_session.query(UsageRecord).filter_by(capability="image_edit", success=True).all()
    assert len(usage) == 2


def test_mode2_consent_guard_blocks_aihorde_and_never_falls_back_to_text_to_image(
    client, db_session, restore_providers
):
    headers, _ = register_and_login(client, email="img_consent@example.com", name="Consent")
    up = client.post(
        "/api/v1/files/upload",
        files={"file": ("selfie.png", _make_png_bytes((512, 512)), "image/png")},
        headers=headers,
    )
    ref_id = up.json()["id"]

    # Cloudflare fails; Pollinations (text-only) is configured; AI Horde requires consent
    cf_fail = EditMockProvider("cloudflare", configured=True, error=ProviderError(internal_detail="cf down", retryable=False))
    poll_text = MockAIProvider("pollinations", configured=True)
    horde = EditMockProvider("aihorde", consent=True, configured=True)
    restore_providers.register(cf_fail)
    restore_providers.register(poll_text)
    restore_providers.register(horde)

    # Without consent -> MUST NOT call AI Horde AND MUST NOT call Pollinations text-to-image!
    r_block = client.post(
        "/api/v1/multimodal/image/transform",
        json={
            "reference_file_id": ref_id,
            "preset_id": "vintage_90s",
            "allow_community_provider": False,
            "enhance_prompt": False,
        },
        headers=headers,
    )
    assert r_block.status_code == 503
    assert r_block.json()["error"] == "community_consent_required"
    assert len(horde.edit_calls) == 0
    assert len(poll_text.calls) == 0

    # With EXPLICIT consent -> AI Horde runs img2img backup cleanly (still NEVER Pollinations!)
    r_ok = client.post(
        "/api/v1/multimodal/image/transform",
        json={
            "reference_file_id": ref_id,
            "preset_id": "vintage_90s",
            "allow_community_provider": True,
            "enhance_prompt": False,
        },
        headers=headers,
    )
    assert r_ok.status_code == 200
    assert r_ok.json()["data"]["provider"] == "aihorde"
    assert len(horde.edit_calls) == 1
    assert len(poll_text.calls) == 0


def test_mode2_user_isolation_and_invalid_reference_rejected(client, restore_providers):
    headers_a, _ = register_and_login(client, email="img_a@example.com", name="Alice")
    headers_b, _ = register_and_login(client, email="img_b@example.com", name="Bob")

    up_a = client.post(
        "/api/v1/files/upload",
        files={"file": ("alice.png", _make_png_bytes((256, 256)), "image/png")},
        headers=headers_a,
    )
    ref_a = up_a.json()["id"]

    # Non-image file upload rejected when used as reference
    up_txt = client.post(
        "/api/v1/files/upload",
        files={"file": ("notes.txt", b"hello world", "text/plain")},
        headers=headers_a,
    )
    txt_id = up_txt.json()["id"]

    r_unauth = client.post(
        "/api/v1/multimodal/image/transform",
        json={"reference_file_id": ref_a, "preset_id": "y2k_fashion"},
    )
    assert r_unauth.status_code == 401

    # Bob cannot use Alice's private photo
    r_cross = client.post(
        "/api/v1/multimodal/image/transform",
        json={"reference_file_id": ref_a, "preset_id": "y2k_fashion"},
        headers=headers_b,
    )
    assert r_cross.status_code == 404

    # Text file rejected as reference image
    r_txt = client.post(
        "/api/v1/multimodal/image/transform",
        json={"reference_file_id": txt_id, "preset_id": "y2k_fashion"},
        headers=headers_a,
    )
    assert r_txt.status_code == 400


def test_mode2_prompt_enhancement_falls_back_safely_when_text_model_unavailable(
    client, restore_providers
):
    headers, _ = register_and_login(client, email="img_fb@example.com", name="Fallback")
    up = client.post(
        "/api/v1/files/upload",
        files={"file": ("me.png", _make_png_bytes((300, 300)), "image/png")},
        headers=headers,
    )
    ref_id = up.json()["id"]

    cf = EditMockProvider("cloudflare", configured=True)
    restore_providers.register(cf)
    restore_providers.register(MockAIProvider("openrouter", configured=False))
    restore_providers.register(MockAIProvider("gemini", configured=False))
    restore_providers.register(MockAIProvider("cohere", configured=False))
    restore_providers.register(MockAIProvider("huggingface", configured=False))

    resp = client.post(
        "/api/v1/multimodal/image/transform",
        json={
            "reference_file_id": ref_id,
            "prompt": "Warm retro studio vibe with red dupatta",
            "preset_id": "bollywood_90s",
            "enhance_prompt": True,
        },
        headers=headers,
    )
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["prompt_enhanced"] is False
    # User's custom instruction is preserved intact alongside preset style!
    assert "red dupatta" in data["enhanced_prompt"]
    assert "1990s Bollywood" in data["enhanced_prompt"]


@pytest.mark.asyncio
async def test_mode2_cloudflare_flux2_multipart_format_and_exif_downscale(monkeypatch):
    from app.integrations import cloudflare as cf_mod

    # Ensure reference prep downscales to <=512x512 JPEG
    big_bytes = _make_png_bytes((1200, 900))
    prepped, mime = _prepare_reference_png(big_bytes, max_dim=512)
    assert mime == "image/jpeg"
    with Image.open(io.BytesIO(prepped)) as im:
        assert max(im.size) <= 512

    seen = {}
    fake_out_b64 = base64.b64encode(_make_jpeg_bytes((512, 512))).decode("ascii")

    class FakeResp:
        status_code = 200
        headers = {"content-type": "application/json"}

        def raise_for_status(self):
            return None

        def json(self):
            return {"success": True, "result": {"image": fake_out_b64}}

    class FakeClient:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, headers=None, files=None):
            seen["url"] = url
            seen["headers"] = headers or {}
            seen["files"] = files or {}
            return FakeResp()

    monkeypatch.setattr(cf_mod, "get_effective_api_key", lambda _n: "acct123456:tok_secret_value")
    monkeypatch.setattr(cf_mod, "get_cached_provider_config", lambda _n: {"is_enabled": True})
    monkeypatch.setattr(cf_mod.httpx, "AsyncClient", FakeClient)

    prov = CloudflareWorkersAIProvider()
    res = await prov.edit_image(
        prompt="1990s Bollywood portrait",
        reference_image_bytes=big_bytes,
        reference_mime_type="image/png",
        model_id="@cf/black-forest-labs/flux-1-schnell",  # MUST remap away from txt2img!
        width=768,
        height=768,
        strength=0.55,
    )
    assert DEFAULT_CLOUDFLARE_EDIT_MODEL in seen["url"]
    assert "flux-1-schnell" not in seen["url"]
    assert "input_image_0" in seen["files"]
    assert res.model_id == DEFAULT_CLOUDFLARE_EDIT_MODEL
    assert res.mime_type == "image/jpeg"


@pytest.mark.asyncio
async def test_mode2_aihorde_img2img_payload_format(monkeypatch):
    from app.integrations import aihorde as ah_mod

    seen = {}
    fake_webp = _make_png_bytes((256, 256))

    class FakeResp:
        def __init__(self, status_code=200, json_data=None, content=b"", headers=None):
            self.status_code = status_code
            self._json = json_data or {}
            self.content = content
            self.headers = headers or {"content-type": "image/png"}

        def raise_for_status(self):
            return None

        def json(self):
            return self._json

    class FakeClient:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, headers=None, json=None):
            seen["payload"] = json
            return FakeResp(json_data={"id": "job-1"})

        async def get(self, url, headers=None, timeout=None):
            if "/check/" in url:
                return FakeResp(json_data={"done": True})
            if "/status/" in url:
                return FakeResp(json_data={"generations": [{"img": "https://cdn.example.com/out.png", "censored": False}]})
            return FakeResp(content=fake_webp, headers={"content-type": "image/png"})

    async def _fast_sleep(_s):
        return None

    monkeypatch.setattr(ah_mod.httpx, "AsyncClient", FakeClient)
    monkeypatch.setattr(ah_mod.asyncio, "sleep", _fast_sleep)

    prov = AIHordeProvider()
    res = await prov.edit_image(
        prompt="Anime style portrait",
        reference_image_bytes=_make_png_bytes((600, 600)),
        reference_mime_type="image/png",
        model_id="Deliberate",
        strength=0.45,
    )
    assert seen["payload"]["source_processing"] == "img2img"
    assert seen["payload"]["source_image"]
    assert seen["payload"]["params"]["denoising_strength"] == 0.45
    assert seen["payload"]["nsfw"] is False
    assert seen["payload"]["censor_nsfw"] is True
    assert res.provider == "aihorde"


@pytest.mark.asyncio
async def test_mode2_allow_paid_fallback_false_blocks_paid_edit_provider(
    db_session, restore_providers, monkeypatch
):
    settings = get_settings()
    monkeypatch.setattr(settings, "ALLOW_PAID_FALLBACK", False)

    # Disable all free image_generation rows and add a paid one
    for row in db_session.query(ModelConfiguration).filter_by(capability="image_generation").all():
        row.is_enabled = False
    db_session.add(
        ModelConfiguration(
            provider="cloudflare",
            model_id="paid-edit-model",
            capability="image_generation",
            tier="paid",
            priority=1,
            is_enabled=True,
        )
    )
    db_session.commit()

    paid_cf = EditMockProvider("cloudflare", configured=True)
    restore_providers.register(paid_cf)

    router = OmniRouter(registry=restore_providers)
    with pytest.raises(Exception):
        await router.route_image_edit(
            db_session,
            prompt="Transform",
            reference_image_bytes=_make_png_bytes((256, 256)),
            reference_mime_type="image/png",
        )
    assert len(paid_cf.edit_calls) == 0


def test_bollywood_90s_preset_is_gender_neutral_and_all_nine_presets_preserved():
    from app.services.image_service import TREND_PRESETS

    ids = [p["id"] for p in TREND_PRESETS]
    assert len(ids) == 9
    assert set(ids) == {
        "bollywood_90s",
        "vintage_90s",
        "y2k_fashion",
        "retro_film",
        "cinematic_portrait",
        "vintage_magazine",
        "anime_transform",
        "professional_portrait",
        "custom",
    }

    gendered_terms = (
        "saree",
        "lehenga",
        "kurta",
        "sherwani",
        "bindi",
        "sindoor",
        "makeup",
        "lipstick",
        "eyeliner",
        "earrings",
        "necklace",
        "bangles",
        "actress",
        "beard",
        "mustache",
    )
    non_custom_guidance = []
    for preset in TREND_PRESETS:
        guidance = preset["style_guidance"].lower()
        for banned in gendered_terms:
            assert banned not in guidance, f"Preset {preset['id']} had gendered term '{banned}'"
        if preset["id"] != "custom":
            assert "gender presentation" in guidance
            assert "original clothing" not in guidance  # no contradictory lock vs Balanced/Creative
            non_custom_guidance.append(guidance)

    # All 8 style presets must have distinct styling instructions
    assert len(set(non_custom_guidance)) == 8
    bollywood = next(p for p in TREND_PRESETS if p["id"] == "bollywood_90s")
    assert "1990s bollywood" in bollywood["style_guidance"].lower()
    assert "clothing" in bollywood["style_guidance"].lower()
    assert "hairstyle" in bollywood["style_guidance"].lower()


def test_strength_instructions_reinforce_identity_and_gender_presentation():
    from app.services.image_service import (
        _resolve_transform_level,
        _strength_instruction,
    )

    assert _resolve_transform_level(0.30) == "subtle"
    assert _resolve_transform_level(0.55) == "balanced"
    assert _resolve_transform_level(0.85) == "creative"

    from app.services.image_service import _preset_style_for_level

    sub_b90 = _preset_style_for_level("bollywood_90s", "subtle").lower()
    assert "clothing" not in sub_b90
    assert "hairstyle" not in sub_b90
    bal_b90 = _preset_style_for_level("bollywood_90s", "balanced").lower()
    assert "clothing" in bal_b90
    assert "hairstyle" in bal_b90

    low = _strength_instruction(0.30).lower()
    med = _strength_instruction(0.55).lower()
    high = _strength_instruction(0.85).lower()

    for txt in (low, med, high):
        assert "gender presentation" in txt
        assert "identity" in txt or "same person" in txt

    # Subtle preserves original clothing, hairstyle, accessories, and pose
    assert "original clothing" in low
    assert "original hairstyle" in low
    assert "original accessories" in low
    assert "original pose" in low

    # Balanced allows trend-appropriate clothing, hairstyle, accessories, and pose/composition
    assert "balanced" in med
    assert "clothing, hairstyle, accessories" in med
    assert "pose/composition" in med

    # Creative allows bolder trend-inspired transformations while keeping identity & gender
    assert "creative" in high
    assert "bolder" in high
    assert "unless explicitly requested otherwise" in high


@pytest.mark.asyncio
async def test_prompt_enhancement_prohibits_gender_assumptions_and_preserves_explicit_requests(
    db_session, restore_providers
):
    from app.services.image_service import ImageService

    text_mock = MockAIProvider(
        "openrouter",
        configured=True,
        reply_text=(
            "A 1990s Bollywood cinematic portrait of the person in the reference photo, "
            "preserving their gender presentation, facial structure, and distinctive features."
        ),
    )
    restore_providers.register(text_mock)
    restore_providers.register(MockAIProvider("gemini", configured=False))
    restore_providers.register(MockAIProvider("cohere", configured=False))
    restore_providers.register(MockAIProvider("huggingface", configured=False))

    svc = ImageService(router=OmniRouter(registry=restore_providers))

    # 1. Empty user prompt with bollywood_90s preset
    enhanced, was_enh = await svc.enhance_transform_prompt(
        db_session, user_id="u-test", user_prompt="", preset_id="bollywood_90s", strength=0.55
    )
    assert was_enh is True
    assert enhanced
    assert len(text_mock.calls) == 1
    sys_content = text_mock.calls[0]["messages"][0].content.lower()
    assert "cannot see the uploaded reference" in sys_content
    assert "he/she/his/her" in sys_content
    assert "transformation level balanced" in sys_content
    assert "bindi" in sys_content
    assert "sindoor" in sys_content
    assert "never invent gender-specific items unless explicitly requested" in sys_content

    # 2. Explicit user instruction (e.g., wearing saree/makeup intentionally) is passed through untouched
    text_mock.calls.clear()
    explicit_req = "Classic 1990s Bollywood actress wearing a red chiffon saree and soft makeup"
    await svc.enhance_transform_prompt(
        db_session,
        user_id="u-test",
        user_prompt=explicit_req,
        preset_id="bollywood_90s",
        strength=0.55,
    )
    user_payload = text_mock.calls[0]["messages"][1].content
    assert explicit_req in user_payload


@pytest.mark.asyncio
async def test_cloudflare_edit_prompt_anchors_input_image_0_without_duplication(monkeypatch):
    from app.integrations import cloudflare as cf_mod

    seen_prompts = []
    fake_out_b64 = base64.b64encode(_make_jpeg_bytes((512, 512))).decode("ascii")

    class FakeResp:
        status_code = 200
        headers = {"content-type": "application/json"}

        def raise_for_status(self):
            return None

        def json(self):
            return {"success": True, "result": {"image": fake_out_b64}}

    class FakeClient:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, headers=None, files=None):
            seen_prompts.append(files["prompt"][1])
            assert "input_image_0" in files
            return FakeResp()

    monkeypatch.setattr(cf_mod, "get_effective_api_key", lambda _n: "acct123456:tok_secret_value")
    monkeypatch.setattr(cf_mod, "get_cached_provider_config", lambda _n: {"is_enabled": True})
    monkeypatch.setattr(cf_mod.httpx, "AsyncClient", FakeClient)

    prov = CloudflareWorkersAIProvider()
    ref_bytes = _make_png_bytes((600, 600))

    # Case 1: unanchored prompt gets anchored to input_image_0 while preserving user text
    await prov.edit_image(
        prompt="Warm 1990s studio lighting",
        reference_image_bytes=ref_bytes,
        reference_mime_type="image/png",
    )
    assert seen_prompts[0].count("input_image_0") == 1
    assert "gender presentation" in seen_prompts[0].lower()
    assert "Warm 1990s studio lighting" in seen_prompts[0]

    # Case 2: already anchored prompt is NOT duplicated
    already = "Keep the exact same person from input_image_0 in dramatic studio lighting."
    await prov.edit_image(
        prompt=already,
        reference_image_bytes=ref_bytes,
        reference_mime_type="image/png",
    )
    assert seen_prompts[1] == already
    assert seen_prompts[1].count("input_image_0") == 1


@pytest.mark.asyncio
async def test_enhancer_blocks_unrequested_female_and_male_hallucinations(
    db_session, restore_providers
):
    from app.services.image_service import ImageService

    # 1. Text-only LLM tries to inject female bindi/sindoor/saree/jewelry/makeup/earrings/lipstick
    female_hallucination = (
        "A 1990s Bollywood portrait. She is draped in a flowing, intricately embroidered "
        "chiffon saree with traditional gold-toned jewelry, earrings, bangles, a red bindi, "
        "sindoor, and lipstick."
    )
    mock_llm = MockAIProvider("openrouter", configured=True, reply_text=female_hallucination)
    restore_providers.register(mock_llm)
    restore_providers.register(MockAIProvider("gemini", configured=False))
    restore_providers.register(MockAIProvider("cohere", configured=False))
    restore_providers.register(MockAIProvider("huggingface", configured=False))
    svc = ImageService(router=OmniRouter(registry=restore_providers))

    out_f, was_enh_f = await svc.enhance_transform_prompt(
        db_session, user_id="u-guard", user_prompt="", preset_id="bollywood_90s", strength=0.55
    )
    assert was_enh_f is False
    for blocked in ("she is draped", "saree", "bindi", "sindoor", "earrings", "bangles", "lipstick", "gold-toned jewelry"):
        assert blocked not in out_f.lower()
    assert "gender presentation" in out_f.lower()

    # 1b. Balanced mode ALLOWS gender-neutral trend styling phrases from the enhancer!
    neutral_balanced = (
        "A 1990s Bollywood cinematic portrait of the person in the reference photo. "
        "The subject is styled in elegant, period-appropriate festive attire with a classic "
        "90s hairstyle matched strictly to their gender presentation, warm golden rim lighting, "
        "and soft Kodak film grain."
    )
    mock_llm.reply_text = neutral_balanced
    out_bal, was_enh_bal = await svc.enhance_transform_prompt(
        db_session, user_id="u-guard", user_prompt="", preset_id="bollywood_90s", strength=0.55
    )
    assert was_enh_bal is True
    assert "period-appropriate festive attire" in out_bal.lower()

    # 1c. Subtle mode BLOCKS generic wardrobe/hairstyle changes when not explicitly requested!
    out_sub, was_enh_sub = await svc.enhance_transform_prompt(
        db_session, user_id="u-guard", user_prompt="", preset_id="bollywood_90s", strength=0.30
    )
    assert was_enh_sub is False
    assert "original clothing" in out_sub.lower()

    # 1d. Individual gendered ornament/makeup/clothing hallucinations are blocked at every level
    for bad_phrase in (
        "A warm portrait with a small red bindi on the forehead and golden studio glow.",
        "A warm portrait with sindoor and soft golden rim lighting in vintage film style.",
        "A warm portrait wearing a silk lehenga against a soft-focus studio backdrop.",
        "A warm portrait with sparkling earrings and a delicate necklace in warm lighting.",
        "A warm portrait with glossy lipstick and bold eyeliner in classic cinema light.",
    ):
        mock_llm.reply_text = bad_phrase
        out_single, enh_single = await svc.enhance_transform_prompt(
            db_session, user_id="u-guard", user_prompt="", preset_id="bollywood_90s", strength=0.55
        )
        assert enh_single is False, f"Should have blocked: {bad_phrase}"
        assert "gender presentation" in out_single.lower()

    # 2. Text-only LLM tries to inject male pronouns/beard/sherwani with neutral user prompt
    mock_llm.reply_text = (
        "A 1990s Bollywood portrait. He wears a royal embroidered sherwani with a thick beard "
        "and neatly trimmed mustache."
    )
    out_m, was_enh_m = await svc.enhance_transform_prompt(
        db_session,
        user_id="u-guard",
        user_prompt="Warm golden lighting",
        preset_id="bollywood_90s",
        strength=0.55,
    )
    assert was_enh_m is False
    assert "he wears" not in out_m.lower()
    assert "thick beard" not in out_m.lower()
    assert "mustache" not in out_m.lower()
    assert "Warm golden lighting" in out_m

    # 3. Explicit user request for bindi, saree, jewelry & makeup is ALLOWED through unchanged!
    explicit_reply = (
        "A classic 1990s Bollywood portrait of the subject wearing a red chiffon saree, "
        "a small bindi, gold earrings, and soft makeup with warm golden rim light."
    )
    mock_llm.reply_text = explicit_reply
    out_exp, was_enh_exp = await svc.enhance_transform_prompt(
        db_session,
        user_id="u-guard",
        user_prompt="Red chiffon saree, bindi, gold earrings, and soft makeup",
        preset_id="bollywood_90s",
        strength=0.55,
    )
    assert was_enh_exp is True
    assert "red chiffon saree" in out_exp.lower()
    assert "bindi" in out_exp.lower()
    assert "gold earrings" in out_exp.lower()
    assert "soft makeup" in out_exp.lower()


@pytest.mark.asyncio
async def test_final_prompt_identity_constraint_survives_truncation_and_disable_enhance(
    client, restore_providers
):
    from app.integrations.cloudflare import _anchor_reference_prompt
    from app.services.image_service import _ensure_identity_constraint

    # 1. Long prompt (3000+ chars) with input_image_0 only at the very end past max_len
    long_body = ("Cinematic warm film lighting. " * 120) + " input_image_0"
    assert len(long_body) > 3000

    svc_prompt = _ensure_identity_constraint(long_body, user_prompt="", level="balanced", max_len=1600)
    assert len(svc_prompt) <= 1600
    assert svc_prompt.startswith("Keep the exact same person from the reference photo")
    assert "unrequested bindi, sindoor, saree, lehenga" in svc_prompt.lower()

    cf_prompt = _anchor_reference_prompt(long_body, max_len=2048)
    assert len(cf_prompt) <= 2048
    assert "input_image_0" in cf_prompt
    assert "gender presentation" in cf_prompt.lower()
    assert "unrequested bindi, sindoor, saree, lehenga" in cf_prompt.lower()
    # Balanced/Creative anchor must NOT demand keeping original clothing
    assert "original clothing and outfit" not in cf_prompt.lower()

    # 2. End-to-end transform with enhance_prompt=False still includes identity constraint
    headers, _ = register_and_login(client, email="img_boundary@example.com", name="Boundary")
    up = client.post(
        "/api/v1/files/upload",
        files={"file": ("male_ref.png", _make_png_bytes((512, 512)), "image/png")},
        headers=headers,
    )
    ref_id = up.json()["id"]

    cf = EditMockProvider("cloudflare", configured=True)
    restore_providers.register(cf)
    resp = client.post(
        "/api/v1/multimodal/image/transform",
        json={
            "reference_file_id": ref_id,
            "prompt": "",
            "preset_id": "bollywood_90s",
            "enhance_prompt": False,
        },
        headers=headers,
    )
    assert resp.status_code == 200
    sent_prompt = cf.edit_calls[0]["prompt"].lower()
    assert "gender presentation" in sent_prompt
    assert "clothing, hairstyle, accessories" in sent_prompt
    assert "never add unrequested bindi, sindoor, saree, lehenga" in sent_prompt
    assert "sherwani" in sent_prompt


@pytest.mark.asyncio
async def test_mocked_cloudflare_bollywood_final_prompt_captures_full_constraints(
    monkeypatch,
):
    from app.integrations import cloudflare as cf_mod
    from app.services.image_service import _PRESETS_BY_ID, _ensure_identity_constraint

    captured = {}
    fake_out_b64 = base64.b64encode(_make_jpeg_bytes((512, 512))).decode("ascii")

    class FakeResp:
        status_code = 200
        headers = {"content-type": "application/json"}

        def raise_for_status(self):
            return None

        def json(self):
            return {"success": True, "result": {"image": fake_out_b64}}

    class FakeClient:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, headers=None, files=None):
            captured["url"] = url
            captured["prompt"] = files["prompt"][1]
            captured["has_input_image_0"] = "input_image_0" in files
            return FakeResp()

    monkeypatch.setattr(cf_mod, "get_effective_api_key", lambda _n: "acct123456:tok_secret_value")
    monkeypatch.setattr(cf_mod, "get_cached_provider_config", lambda _n: {"is_enabled": True})
    monkeypatch.setattr(cf_mod.httpx, "AsyncClient", FakeClient)

    service_prompt = _ensure_identity_constraint(
        _PRESETS_BY_ID["bollywood_90s"]["style_guidance"],
        user_prompt="",
        level="balanced",
        max_len=1600,
    )
    prov = CloudflareWorkersAIProvider()
    await prov.edit_image(
        prompt=service_prompt,
        reference_image_bytes=_make_png_bytes((512, 512)),
        reference_mime_type="image/png",
    )
    assert captured["has_input_image_0"] is True
    final = captured["prompt"].lower()
    assert "input_image_0" in final
    assert final.count("unrequested bindi, sindoor, saree, lehenga") == 1
    assert "original clothing" not in final  # no contradiction with Balanced trend styling!
    assert "clothing, hairstyle, accessories" in final
    assert "male subject" in final and "female subject" in final
    assert "1990s bollywood" in final


def test_cloudflare_daily_neuron_429_classified_as_daily_quota():
    import httpx
    from app.integrations.cloudflare import CloudflareWorkersAIProvider

    prov = CloudflareWorkersAIProvider()
    req = httpx.Request("POST", "https://api.cloudflare.com/client/v4/accounts/x/ai/run/test")
    resp = httpx.Response(
        429,
        request=req,
        json={
            "errors": [
                {
                    "message": "AiError: you have used up your daily free allocation of 10,000 neurons",
                    "code": 4006,
                }
            ],
            "success": False,
        },
    )
    err = prov._parse_rate_limit_error(resp, "@cf/black-forest-labs/flux-2-klein-4b")
    assert err.is_daily_quota is True
    assert err.error_code == "daily_quota_exhausted"
    assert err.reset_after_seconds and err.reset_after_seconds >= 60.0
