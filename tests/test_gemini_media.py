from __future__ import annotations

import base64
import io
import wave
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from apotheken_ai.clients.model_router import ModelRouter, _GEMINI_COOLDOWN_UNTIL
from apotheken_ai.config import Settings
from apotheken_ai.mcp_servers.mcp_content_studio import render_short_video_impl
from apotheken_ai.orchestrator.workflows.content_pack_schemas import (
    NewsArticleInput,
    ShortScene,
    ShortVideoSpec,
)


def _dummy_spec() -> ShortVideoSpec:
    return ShortVideoSpec(
        video_title="Vitamin D Short",
        scenes=[
            ShortScene(scene_type="hook", on_screen_title="Eins", spoken_text="Erster Satz."),
            ShortScene(scene_type="fact", on_screen_title="Zwei", spoken_text="Zweiter Satz."),
            ShortScene(scene_type="tip", on_screen_title="Drei", spoken_text="Dritter Satz."),
            ShortScene(scene_type="cta", on_screen_title="Vier", spoken_text="Vierter Satz."),
        ],
    )


def _dummy_wav(n_bytes: int = 2400) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(24000)
        wf.writeframes(b"\x00" * n_bytes)
    return buf.getvalue()


@pytest.mark.anyio
async def test_model_router_gemini_image_tts_wav_and_veo() -> None:
    _GEMINI_COOLDOWN_UNTIL.clear()
    cfg = Settings(
        gemini_api_key="test-key",
        lemonade_chat_model="Qwen3.8-27B",
        lemonade_fast_model="Qwen4-35B",
    )
    router = ModelRouter(cfg)

    # Privacy guard blocks local_only for all 3 paid media helpers
    with pytest.raises(PermissionError):
        await router.generate_gemini_image("test", privacy="local_only")
    with pytest.raises(PermissionError):
        await router.generate_gemini_tts_wav("test", privacy="local_only")
    with pytest.raises(PermissionError):
        await router.generate_veo_video_clip("test", privacy="local_only")

    # Image generation
    img_resp = MagicMock()
    img_resp.status_code = 200
    img_resp.json.return_value = {
        "candidates": [
            {"content": {"parts": [{"inlineData": {"data": base64.b64encode(b"\x89PNGIMG").decode()}}]}}
        ]
    }
    fake_http = AsyncMock()
    fake_http.post = AsyncMock(return_value=img_resp)
    router._get_http = lambda: fake_http  # type: ignore[method-assign]

    img_bytes, img_model = await router.generate_gemini_image("Pharmacy backdrop", aspect_ratio="9:16")
    assert img_bytes == b"\x89PNGIMG"
    assert img_model == cfg.gemini_image_model

    # TTS wraps raw PCM into valid RIFF WAV header
    raw_pcm = b"\x00\x01" * 600
    tts_resp = MagicMock()
    tts_resp.status_code = 200
    tts_resp.json.return_value = {
        "candidates": [
            {"content": {"parts": [{"inlineData": {"data": base64.b64encode(raw_pcm).decode()}}]}}
        ]
    }
    fake_http.post = AsyncMock(return_value=tts_resp)
    wav_bytes, tts_model = await router.generate_gemini_tts_wav("Hallo z. B. Vitamin D!")
    assert wav_bytes.startswith(b"RIFF")
    assert tts_model == cfg.gemini_tts_model

    # Veo LRO start -> poll -> download
    veo_start = MagicMock()
    veo_start.status_code = 200
    veo_start.json.return_value = {"name": "operations/veo-123"}
    veo_poll = MagicMock()
    veo_poll.raise_for_status = MagicMock()
    veo_poll.json.return_value = {
        "done": True,
        "response": {
            "generateVideoResponse": {
                "generatedSamples": [
                    {"video": {"bytesBase64Encoded": base64.b64encode(b"FTYPVEO").decode()}}
                ]
            }
        },
    }
    fake_http.post = AsyncMock(return_value=veo_start)
    fake_http.get = AsyncMock(return_value=veo_poll)
    mp4_bytes, veo_model = await router.generate_veo_video_clip("Calm pharmacy", poll_interval_seconds=0.01)
    assert mp4_bytes == b"FTYPVEO"
    assert veo_model == cfg.gemini_veo_model

    # fast=True fallback stays on lemonade_fast_model
    router._call_gemini = AsyncMock(return_value=(None, RuntimeError("billing off")))  # type: ignore[method-assign]
    router._call_lemonade = AsyncMock(return_value={"provider": "lemonade-fallback", "model": "Qwen4-35B", "text": "ok"})  # type: ignore[method-assign]
    await router.chat([{"role": "user", "content": "hi"}], privacy="public_ok", prefer_frontier=True, fast=True)
    assert router._call_lemonade.await_args.kwargs["model"] == "Qwen4-35B"

    # gemini_status includes all fields cleanly
    st = router.gemini_status()
    assert st["configured"] is True
    assert st["veo_broll_enabled"] is False
    assert st["ai_visuals_enabled"] is True
    assert st["cloud_tts_enabled"] is True


@pytest.mark.anyio
async def test_short_video_voice_clone_priority_and_ai_visuals_modes() -> None:
    uploaded: dict[str, bytes] = {}
    fake_nc = AsyncMock()
    fake_nc.exists = AsyncMock(return_value=False)
    fake_nc.download_bytes = AsyncMock(side_effect=FileNotFoundError("no asset"))
    fake_nc.upload_bytes = AsyncMock(side_effect=lambda p, b, content_type="": uploaded.__setitem__(p, b))
    fake_nc.upload_markdown = AsyncMock(side_effect=lambda p, txt: uploaded.__setitem__(p, txt.encode("utf-8")))

    fake_composed = {
        "mp4_bytes": b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 256,
        "voiceover_bytes": _dummy_wav(),
        "srt_text": "1\n00:00:00,000 --> 00:00:02,000\nTest\n",
        "ass_text": "",
        "duration_seconds": 8.0,
        "scene_durations": [2.0, 2.0, 2.0, 2.0],
        "has_audio": True,
        "renderer": "hyperframes",
    }

    fake_router = AsyncMock()
    fake_router.generate_gemini_image = AsyncMock(return_value=(b"\x89PNGAI", "gemini-3.1-flash-image"))
    fake_router.generate_veo_video_clip = AsyncMock(return_value=(b"MP4VEO", "veo-3.1-fast-generate-001"))
    fake_router.generate_gemini_tts_wav = AsyncMock(return_value=(_dummy_wav(), "gemini-3.8-flash-tts"))
    fake_router.synthesize_speech = AsyncMock(return_value=(_dummy_wav(), "OpenMOSS-TTS"))

    cfg = Settings(gemini_api_key="test-key", media_renderer_url="", media_renderer_api_key="")

    # 1) veo_broll mode uploads AI backdrop + Veo B-Roll + uses Gemini Cloud TTS when no voice clone exists
    article = NewsArticleInput(
        slug="veo-test",
        title="Veo Test",
        ai_mode="cloud",
        video_visual_mode="veo_broll",
    )
    with (
        patch("apotheken_ai.mcp_servers.mcp_content_studio.get_settings", return_value=cfg),
        patch("apotheken_ai.mcp_servers.mcp_content_studio.get_staff_nc", return_value=fake_nc),
        patch("apotheken_ai.mcp_servers.mcp_content_studio.get_router", return_value=fake_router),
        patch("apotheken_ai.mcp_servers.mcp_content_studio.compose_short_video", return_value=fake_composed),
    ):
        res = await render_short_video_impl(article, _dummy_spec())
    assert res["ai_backdrop_path"].endswith("short_backdrop_ai.png")
    assert res["veo_broll_path"].endswith("short_veo_broll.mp4")
    assert res["voice_mode"] == "gemini-cloud-tts"
    assert res["tts_model"] == "gemini-3.8-flash-tts"

    # 2) Uploaded voice clone ALWAYS takes priority over Gemini Cloud TTS
    fake_router.generate_gemini_tts_wav.reset_mock()
    fake_router.synthesize_speech.reset_mock()
    with (
        patch("apotheken_ai.mcp_servers.mcp_content_studio.get_settings", return_value=cfg),
        patch("apotheken_ai.mcp_servers.mcp_content_studio.get_staff_nc", return_value=fake_nc),
        patch("apotheken_ai.mcp_servers.mcp_content_studio.get_router", return_value=fake_router),
        patch("apotheken_ai.mcp_servers.mcp_content_studio.compose_short_video", return_value=fake_composed),
        patch(
            "apotheken_ai.mcp_servers.mcp_content_studio.fetch_voice_reference_wav_b64",
            new_callable=AsyncMock,
            return_value=("QUJD", "KI-Workspace/02_Master-Vorlagen/Stimmprobe/sebastian_stimme.wav"),
        ),
    ):
        res_clone = await render_short_video_impl(article, _dummy_spec())
    fake_router.generate_gemini_tts_wav.assert_not_awaited()
    assert fake_router.synthesize_speech.await_count == 4
    assert "cloned" in res_clone["voice_mode"]

    # 3) ai_mode="local" never touches Gemini image/TTS/Veo
    fake_router.generate_gemini_image.reset_mock()
    fake_router.generate_gemini_tts_wav.reset_mock()
    fake_router.generate_veo_video_clip.reset_mock()
    local_article = NewsArticleInput(slug="local-test", title="Local Test", ai_mode="local")
    with (
        patch("apotheken_ai.mcp_servers.mcp_content_studio.get_settings", return_value=cfg),
        patch("apotheken_ai.mcp_servers.mcp_content_studio.get_staff_nc", return_value=fake_nc),
        patch("apotheken_ai.mcp_servers.mcp_content_studio.get_router", return_value=fake_router),
        patch("apotheken_ai.mcp_servers.mcp_content_studio.compose_short_video", return_value=fake_composed),
    ):
        res_local = await render_short_video_impl(local_article, _dummy_spec())
    fake_router.generate_gemini_image.assert_not_awaited()
    fake_router.generate_gemini_tts_wav.assert_not_awaited()
    fake_router.generate_veo_video_clip.assert_not_awaited()
    assert res_local["tts_model"] == "OpenMOSS-TTS"
