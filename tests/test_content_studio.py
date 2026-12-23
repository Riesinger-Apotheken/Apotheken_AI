from __future__ import annotations

import io
import json
import shutil
import struct
import wave
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from PIL import Image

from apotheken_ai.clients.model_router import ModelRouter, normalize_german_tts_text
from apotheken_ai.config import Settings
from apotheken_ai.orchestrator.workflows.content_pack import generate_content_pack_for_article
from apotheken_ai.orchestrator.workflows.content_pack_schemas import (
    FacebookPackSpec,
    GoogleBusinessPostSpec,
    HvDialogue,
    InstagramPackSpec,
    InstagramSlide,
    NewsArticleInput,
    QuizItem,
    ShortScene,
    ShortVideoSpec,
    StaffTrainingScriptSpec,
    TrainingSection,
)
from apotheken_ai.templates.social_scaffolds import (
    CONTENT_SCAFFOLD_DOCS,
    build_subtitles,
    compose_short_video,
    render_facebook_card_png,
    render_google_card_png,
    render_instagram_carousel_pngs,
    render_short_scene_pngs,
    render_staff_training_docx,
    render_staff_training_markdown,
    render_staff_training_pptx,
)


def _sample_article() -> NewsArticleInput:
    return NewsArticleInput(
        slug="vitamin-d-winter-tipps",
        title="Vitamin D im Winter richtig dosieren",
        category="Ernährung & Mikronährstoffe",
        summary="Von Oktober bis März reicht das Sonnenlicht in Süddeutschland oft nicht für die Eigenbildung von Vitamin D.",
        meta_description="Wann Vitamin D sinnvoll ist und wie Sie es richtig einnehmen.",
        key_takeaways=[
            "Fettlöslich: immer zu einer Mahlzeit einnehmen.",
            "Keine blinde Hochdosis ohne Blutwert-Check.",
            "Individuelle Beratung in allen 6 Riesinger Standorten.",
        ],
        body_markdown="## Vitamin D im Winter\n\nDie DGE nennt 800 I.E. (20 µg) pro Tag als Schätzwert.",
        faq_items=[{"question": "Morgens oder abends?", "answer": "Entscheidend ist eine Mahlzeit mit Fett."}],
        article_url="https://riesinger24.de/news/vitamin-d-winter-tipps",
        status="Draft",
        trigger_source="test",
    )


def _make_dummy_wav(duration_sec: float = 0.8, sample_rate: int = 24000) -> bytes:
    buf = io.BytesIO()
    n_samples = int(duration_sec * sample_rate)
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(struct.pack("<" + "h" * n_samples, *([0] * n_samples)))
    return buf.getvalue()


def test_normalize_german_tts_text():
    raw = "Nehmen Sie z. B. 800 I.E. (20 µg) bzw. ca. 5 mg mit der **eGK** unter https://riesinger24.de/news!"
    out = normalize_german_tts_text(raw)
    assert "zum Beispiel" in out
    assert "Internationale Einheiten" in out
    assert "Mikrogramm" in out
    assert "beziehungsweise" in out
    assert "circa" in out
    assert "Milligramm" in out
    assert "elektronische Gesundheitskarte" in out
    assert "https://" not in out
    assert "**" not in out


def test_renderers_produce_exact_dimensions_and_valid_files():
    article = _sample_article()
    ig_spec = InstagramPackSpec(
        slides=[
            InstagramSlide(slide_type="cover", headline="Vitamin D im Winter: Das sollten Sie wissen", subtext="Kurzer Überblick aus Ihrer Apotheke."),
            InstagramSlide(slide_type="fact", headline="Warum es knapp wird", bullets=["Weniger UV-B-Licht", "DGE-Schätzwert: 800 I.E.", "Fettlösliches Vitamin"]),
            InstagramSlide(slide_type="tip", headline="So klappt die Einnahme", bullets=["Zu einer Mahlzeit nehmen", "Auf Qualität achten", "Wechselwirkungen prüfen"]),
            InstagramSlide(slide_type="check", headline="Wann zum Arzt?", bullets=["Vor Hochdosis 25(OH)D messen", "Bei Vorerkrankungen abklären"]),
            InstagramSlide(slide_type="cta", headline="Persönlich für Sie da", subtext="Mehr auf riesinger24.de", bullets=["6 Standorte in der Region"]),
        ],
        caption="Kompakter Ratgeber zu Vitamin D.",
        hashtags=["RiesingerApotheke", "VitaminD"],
    )
    ig_pngs = render_instagram_carousel_pngs(ig_spec)
    assert len(ig_pngs) == 5
    for fname, data in ig_pngs:
        assert fname.endswith(".png")
        im = Image.open(io.BytesIO(data))
        assert im.size == (1080, 1350)

    fb_spec = FacebookPackSpec(
        card_headline="Vitamin D im Winter richtig dosieren",
        card_highlights=["Zu einer Mahlzeit nehmen", "Keine blinde Hochdosis", "Beratung vor Ort"],
        post_text="Kurzer Facebook-Post.",
        first_comment="https://riesinger24.de/news/vitamin-d-winter-tipps",
    )
    fb_png = render_facebook_card_png(fb_spec)
    assert Image.open(io.BytesIO(fb_png)).size == (1200, 630)

    gbp_spec = GoogleBusinessPostSpec(
        card_headline="Vitamin D im Winter richtig dosieren",
        summary="Kompakter Hinweis für unsere Patientinnen und Patienten an allen 6 Standorten.",
        cta_url="https://riesinger24.de/news/vitamin-d-winter-tipps",
    )
    gbp_png = render_google_card_png(gbp_spec)
    assert Image.open(io.BytesIO(gbp_png)).size == (1200, 900)
    assert "06_Google_Unternehmensprofil_Scaffold.md" in CONTENT_SCAFFOLD_DOCS

    short_spec = ShortVideoSpec(
        video_title="Vitamin D kurz erklärt",
        description="Tipps aus der Apotheke.",
        scenes=[
            ShortScene(scene_type="hook", on_screen_title="Vitamin D im Winter?", spoken_text="Brauchen Sie im Winter Vitamin D?"),
            ShortScene(scene_type="fact", on_screen_title="Wenig Sonne", on_screen_bullets=["Oktober bis März"], spoken_text="Die Sonne steht zu flach."),
            ShortScene(scene_type="tip", on_screen_title="Mit Mahlzeit", on_screen_bullets=["Etwas Fett"], spoken_text="Immer zu einer Mahlzeit einnehmen."),
            ShortScene(scene_type="check", on_screen_title="Blutwert prüfen", on_screen_bullets=["Keine blinde Hochdosis"], spoken_text="Lassen Sie vor Hochdosen Ihren Wert prüfen."),
            ShortScene(scene_type="cta", on_screen_title="Riesinger Apotheken", on_screen_bullets=["riesinger24.de"], spoken_text="Wir beraten Sie gerne vor Ort."),
        ],
    )
    scene_pngs = render_short_scene_pngs(short_spec)
    assert len(scene_pngs) == 5
    for _, data in scene_pngs:
        assert Image.open(io.BytesIO(data)).size == (1080, 1920)

    srt, ass = build_subtitles(short_spec.scenes, [1.5, 1.5, 1.5, 1.5, 1.5])
    assert "00:00:00,000 -->" in srt
    assert "Dialogue: 0," in ass
    assert "MarginV" in ass
    assert "&H003A2F08" in ass

    tr_spec = StaffTrainingScriptSpec(
        title="Team-Briefing: Vitamin D",
        learning_objectives=["DGE-Wert kennen"],
        key_facts=["Fettlöslich"],
        hv_dialogues=[
            HvDialogue(
                situation="Kunde fragt nach Dosis",
                customer_question="Wie viel Vitamin D brauche ich?",
                recommended_answer="Orientierung 800 I.E. nach DGE bei fehlender Eigenbildung.",
                follow_up_question="Nehmen Sie bereits Präparate ein?",
            )
        ],
        red_flags_arztverweis=["Niereninsuffizienz"],
        moderator_script_sections=[TrainingSection(heading="1. Einstieg", talking_points=["Relevanz"])],
        quiz_questions=[QuizItem(question="Wann einnehmen?", options=["A) Zur Mahlzeit", "B) Nüchtern"], correct_answer="A) Zur Mahlzeit", explanation="Fettlöslich.")],
    )
    md = render_staff_training_markdown(article, tr_spec)
    assert "category: wissen" in md
    assert md.startswith("---")
    docx_bytes = render_staff_training_docx(article, tr_spec)
    assert docx_bytes[:2] == b"PK" and len(docx_bytes) > 5000
    pptx_bytes = render_staff_training_pptx(article, tr_spec)
    assert pptx_bytes[:2] == b"PK" and len(pptx_bytes) > 10000
    assert "05_Stimmprobe_Aufnahmetext.md" in CONTENT_SCAFFOLD_DOCS


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is installed on pve-agent")
def test_compose_short_video_with_ffmpeg():
    short_spec = ShortVideoSpec(
        video_title="Test Short",
        scenes=[
            ShortScene(scene_type="hook", on_screen_title="Test Hook", spoken_text="Erster Test Satz."),
            ShortScene(scene_type="fact", on_screen_title="Test Fakt", on_screen_bullets=["Fakt eins"], spoken_text="Zweiter Satz."),
            ShortScene(scene_type="tip", on_screen_title="Test Tipp", on_screen_bullets=["Tipp eins"], spoken_text="Dritter Satz."),
            ShortScene(scene_type="cta", on_screen_title="Riesinger", on_screen_bullets=["riesinger24.de"], spoken_text="Vierter Satz."),
        ],
    )
    pngs = render_short_scene_pngs(short_spec)
    wavs = [_make_dummy_wav(0.6) for _ in short_spec.scenes]
    res = compose_short_video(pngs, wavs, short_spec.scenes, fps=15)
    assert res["has_audio"] is True
    assert res["duration_seconds"] > 2.0
    assert len(res["mp4_bytes"]) > 10000
    assert b"ftyp" in res["mp4_bytes"][:32]
    assert len(res["voiceover_bytes"]) > 10000


@pytest.mark.anyio
async def test_synthesize_speech_cloning_and_fallback():
    cfg = Settings(
        lemonade_base_url="http://127.0.0.1:13305/v1",
        lemonade_tts_model="OpenMOSS-TTS",
        lemonade_tts_fallback_model="kokoro-german",
    )
    router = ModelRouter(cfg)
    dummy_wav = _make_dummy_wav(0.5)
    calls: list[dict] = []

    async def fake_post(url, headers=None, json=None, timeout=None):
        calls.append({"url": url, "json": json})
        resp = MagicMock()
        if len(calls) == 1:
            resp.status_code = 500
            resp.content = b""
            resp.text = "boom"
        else:
            resp.status_code = 200
            resp.content = dummy_wav
            resp.text = ""
        return resp

    fake_http = AsyncMock()
    fake_http.post = fake_post
    router._get_http = lambda: fake_http  # type: ignore[method-assign]

    audio, used_model = await router.synthesize_speech(
        "Nehmen Sie z. B. Vitamin D.",
        reference_wav_b64="QUJD",
    )
    assert audio == dummy_wav
    assert used_model == "kokoro-german"
    assert calls[0]["json"]["reference_wav_b64"] == "QUJD"
    assert "zum Beispiel" in calls[0]["json"]["input"]
    assert calls[1]["json"]["model"] == "kokoro-german"


@pytest.mark.anyio
async def test_content_pack_fallback_pipeline_and_website_auth_allowlist():
    article = _sample_article()
    uploaded: dict[str, bytes] = {}

    fake_nc = AsyncMock()
    fake_nc.exists = AsyncMock(return_value=False)
    fake_nc.mkcol_p = AsyncMock()
    fake_nc.download_bytes = AsyncMock(side_effect=FileNotFoundError("no asset"))
    fake_nc.upload_bytes = AsyncMock(side_effect=lambda p, b, content_type="": uploaded.__setitem__(p, b))
    fake_nc.upload_markdown = AsyncMock(side_effect=lambda p, txt: uploaded.__setitem__(p, txt.encode("utf-8")))

    fake_router = AsyncMock()
    # Force deterministic scaffold fallback even if LLM returns invalid JSON
    fake_router.chat = AsyncMock(return_value={"text": "NOT_JSON", "provider": "lemonade", "model": "Qwen4-35B-A3B-GGUF"})
    fake_router.synthesize_speech = AsyncMock(return_value=(_make_dummy_wav(0.5), "OpenMOSS-TTS"))

    fake_composed = {
        "mp4_bytes": b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 1024,
        "voiceover_bytes": _make_dummy_wav(0.5),
        "srt_text": "1\n00:00:00,000 --> 00:00:02,000\nTest\n",
        "ass_text": "[Script Info]\n",
        "duration_seconds": 12.5,
        "scene_durations": [2.5, 2.5, 2.5, 2.5, 2.5],
        "has_audio": True,
    }
    patch_compose = (
        patch("apotheken_ai.mcp_servers.mcp_content_studio.compose_short_video", return_value=fake_composed)
        if shutil.which("ffmpeg") is None
        else patch("apotheken_ai.mcp_servers.mcp_content_studio.logger.debug")
    )

    with (
        patch("apotheken_ai.orchestrator.workflows.content_pack.get_staff_nc", return_value=fake_nc),
        patch("apotheken_ai.orchestrator.workflows.content_pack.get_router", return_value=fake_router),
        patch("apotheken_ai.mcp_servers.mcp_content_studio.get_staff_nc", return_value=fake_nc),
        patch("apotheken_ai.mcp_servers.mcp_content_studio.get_router", return_value=fake_router),
        patch_compose,
    ):
        res = await generate_content_pack_for_article(article)

    assert res["models"]["instagram"] == "deterministic-fallback"
    assert res["models"]["facebook"] == "deterministic-fallback"
    assert res["models"]["google"] == "deterministic-fallback"
    assert res["models"]["short_video"] == "deterministic-fallback"
    assert res["models"]["staff_training"] == "deterministic-fallback"
    assert any(p.endswith("00_Uebersicht_und_Freigabe.md") for p in uploaded)
    assert any(p.endswith("instagram_slide_01_cover.png") for p in uploaded)
    assert any(p.endswith("facebook_card.png") for p in uploaded)
    assert any(p.endswith("google_card.png") for p in uploaded)
    assert any(p.endswith("google_business_post.md") for p in uploaded)
    assert any(p.endswith("short_video.mp4") for p in uploaded)
    assert any(p.endswith("mitarbeiter_schulung_skript.md") for p in uploaded)
    assert any(p.endswith("mitarbeiter_schulung_handout.docx") for p in uploaded)
    assert any(p.endswith("mitarbeiter_schulung_folien.pptx") for p in uploaded)
    assert len(res["deliverables"]) == 5
    assert res["nc_web_url"].startswith("https://nextcloud.apo-riesinger.de/apps/files/files?dir=")

    # Confirm website bearer token allowlist includes POST /api/public/website-news/content-pack
    from starlette.testclient import TestClient
    import apotheken_ai.server as srv

    cfg = Settings(
        orchestrator_api_key="admin-tok",
        orchestrator_website_api_key="web-tok",
    )
    with (
        patch("apotheken_ai.server.get_settings", return_value=cfg),
        patch("apotheken_ai.server.find_active_content_pack_job", return_value=None),
        patch("apotheken_ai.server.create_job") as mock_create,
        patch("apotheken_ai.server.run_content_pack_job", new_callable=AsyncMock),
    ):
        fake_job = MagicMock()
        fake_job.job_id = "abcdef123456"
        fake_job.status = "queued"
        mock_create.return_value = fake_job
        tc = TestClient(srv.app)
        r_ok = tc.post(
            "/api/public/website-news/content-pack",
            headers={"Authorization": "Bearer web-tok"},
            json={"slug": "test-slug", "title": "Test Artikel"},
        )
        assert r_ok.status_code == 200
        assert r_ok.json()["job_id"] == "abcdef123456"
        r_denied = tc.post(
            "/api/jobs/content-pack",
            headers={"Authorization": "Bearer web-tok"},
            json={"slug": "test-slug", "title": "Test Artikel"},
        )
        assert r_denied.status_code == 403


@pytest.mark.anyio
async def test_content_pack_custom_prompt_and_channel_filter():
    article = _sample_article().model_copy(
        update={
            "custom_prompt": "Bitte besonders freundlich für Senioren formulieren.",
            "channels": ["google"],
        }
    )
    uploaded: dict[str, bytes] = {}
    seen_prompts: list[str] = []

    fake_nc = AsyncMock()
    fake_nc.exists = AsyncMock(return_value=False)
    fake_nc.mkcol_p = AsyncMock()
    fake_nc.download_bytes = AsyncMock(side_effect=FileNotFoundError("no asset"))
    fake_nc.upload_bytes = AsyncMock(side_effect=lambda p, b, content_type="": uploaded.__setitem__(p, b))
    fake_nc.upload_markdown = AsyncMock(side_effect=lambda p, txt: uploaded.__setitem__(p, txt.encode("utf-8")))

    async def fake_chat(messages, **kwargs):
        seen_prompts.append(messages[-1]["content"])
        return {
            "text": json.dumps(
                {
                    "card_kicker": "RIESINGER APOTHEKEN",
                    "card_headline": "Vitamin D im Alter sicher dosieren",
                    "summary": "Freundlicher Google-Hinweis für Seniorinnen und Senioren.",
                    "cta_label": "MEHR ERFAHREN",
                    "cta_url": article.article_url,
                }
            ),
            "provider": "lemonade",
            "model": "Qwen4-35B-A3B-GGUF",
        }

    fake_router = AsyncMock()
    fake_router.chat = AsyncMock(side_effect=fake_chat)

    with (
        patch("apotheken_ai.orchestrator.workflows.content_pack.get_staff_nc", return_value=fake_nc),
        patch("apotheken_ai.orchestrator.workflows.content_pack.get_router", return_value=fake_router),
        patch("apotheken_ai.mcp_servers.mcp_content_studio.get_staff_nc", return_value=fake_nc),
        patch("apotheken_ai.mcp_servers.mcp_content_studio.get_router", return_value=fake_router),
    ):
        res = await generate_content_pack_for_article(article)

    assert res["channels"] == ["google"]
    assert res["models"] == {"google": "Qwen4-35B-A3B-GGUF"}
    assert len(res["deliverables"]) == 1
    assert res["deliverables"][0]["channel"] == "google"
    assert any("besonders freundlich für Senioren" in p for p in seen_prompts)
    assert any(p.endswith("google_card.png") for p in uploaded)
    assert not any(p.endswith("instagram_slide_01_cover.png") for p in uploaded)
    assert not any(p.endswith("short_video.mp4") for p in uploaded)
