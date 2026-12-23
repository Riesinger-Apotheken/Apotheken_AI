from __future__ import annotations

import base64
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from starlette.testclient import TestClient

from apotheken_ai.clients.media_renderer import MediaRendererClient
from apotheken_ai.clients.social_publishers import (
    build_nextcloud_web_url,
    get_platform_status,
    validate_managed_social_nc_path,
)
from apotheken_ai.config import Settings
from apotheken_ai.mcp_servers.mcp_social_publisher import (
    social_archive_asset_impl,
    social_delete_asset_impl,
    social_publish_asset_impl,
    social_upload_custom_asset_impl,
    social_verify_assets_impl,
)
import apotheken_ai.server as srv


def _cfg(**overrides) -> Settings:
    base = dict(
        nextcloud_url="https://nextcloud.apo-riesinger.de",
        content_packs_nc_dir="KI-Workspace/01_KI-Review-Staging/Content-Pakete",
        social_archive_nc_dir="KI-Workspace/30_Social-Media-Archiv",
        orchestrator_api_key="admin-tok",
        orchestrator_website_api_key="web-tok",
    )
    base.update(overrides)
    return Settings(**base)


def test_build_nextcloud_web_url_and_path_guardrails():
    cfg = _cfg()
    assert "dir=/KI-Workspace/30_Social-Media-Archiv/2026/12/test/instagram" in build_nextcloud_web_url(
        "KI-Workspace/30_Social-Media-Archiv/2026/12/test/instagram/post.png",
        cfg.nextcloud_url,
    )
    assert "dir=/KI-Workspace/01_KI-Review-Staging/Content-Pakete/2026-12-23_test" in build_nextcloud_web_url(
        "KI-Workspace/01_KI-Review-Staging/Content-Pakete/2026-12-23_test",
        cfg.nextcloud_url,
    )

    # Valid managed child paths
    assert (
        validate_managed_social_nc_path(
            "KI-Workspace/01_KI-Review-Staging/Content-Pakete/2026-12-23_test/short_video.mp4",
            cfg,
        )
        == "KI-Workspace/01_KI-Review-Staging/Content-Pakete/2026-12-23_test/short_video.mp4"
    )
    assert (
        validate_managed_social_nc_path(
            "KI-Workspace/30_Social-Media-Archiv/2026/12/test/custom/clip.mp4",
            cfg,
        )
        == "KI-Workspace/30_Social-Media-Archiv/2026/12/test/custom/clip.mp4"
    )

    # Forbidden paths (root dirs, traversal, HR, handbook, control bytes)
    bad_paths = [
        "",
        "KI-Workspace/01_KI-Review-Staging/Content-Pakete",
        "KI-Workspace/30_Social-Media-Archiv",
        "KI-Workspace/01_KI-Review-Staging/Content-Pakete/../SOP-Entwuerfe/a.md",
        "KI-Verwaltung/01_Personalakten/test.pdf",
        "KI-Workspace/10_Riesinger-Handbuch/01_HV/sop.md",
        "KI-Workspace/30_Social-Media-Archiv/a\\b.png",
        "KI-Workspace/30_Social-Media-Archiv/a\x00b.png",
    ]
    for bad in bad_paths:
        with pytest.raises(PermissionError):
            validate_managed_social_nc_path(bad, cfg)


def test_platform_status_modes():
    empty_status = get_platform_status(_cfg())
    assert set(empty_status.keys()) == {"instagram", "facebook", "google", "tiktok", "youtube"}
    assert all(v["configured"] is False and v["mode"] == "manual_only" for v in empty_status.values())

    webhook_status = get_platform_status(_cfg(social_publish_webhook_url="http://10.0.20.10:8093/webhook/social"))
    assert all(v["configured"] is True and v["mode"] == "webhook" for v in webhook_status.values())

    direct_status = get_platform_status(
        _cfg(
            meta_page_access_token="tok",
            meta_fb_page_id="123",
            meta_ig_user_id="456",
            tiktok_access_token="tt",
        )
    )
    assert direct_status["facebook"]["mode"] == "direct_api"
    assert direct_status["instagram"]["mode"] == "direct_api"
    assert direct_status["tiktok"]["mode"] == "direct_api"
    assert direct_status["google"]["mode"] == "manual_only"
    assert direct_status["youtube"]["mode"] == "manual_only"


@pytest.mark.anyio
async def test_upload_archive_publish_and_delete_flows():
    cfg = _cfg()
    uploaded: dict[str, bytes] = {}
    deleted: list[str] = []
    copied: list[tuple[str, str]] = []

    fake_nc = AsyncMock()
    fake_nc.upload_bytes = AsyncMock(side_effect=lambda p, b, content_type="": uploaded.__setitem__(p, b))
    fake_nc.upload_markdown = AsyncMock(side_effect=lambda p, txt: uploaded.__setitem__(p, txt.encode("utf-8")))
    fake_nc.copy_file = AsyncMock(side_effect=lambda s, d: copied.append((s, d)) or d)
    fake_nc.download_bytes = AsyncMock(return_value=b"FAKE_PNG_DATA")
    fake_nc.delete_file = AsyncMock(side_effect=lambda p: deleted.append(p))

    with (
        patch("apotheken_ai.mcp_servers.mcp_social_publisher.get_settings", return_value=cfg),
        patch("apotheken_ai.mcp_servers.mcp_social_publisher.get_staff_nc", return_value=fake_nc),
    ):
        up = await social_upload_custom_asset_impl(
            slug="vitamin-d-tipp",
            channel="instagram",
            filename="mein post!.png",
            content_b64=base64.b64encode(b"\x89PNGFAKE").decode("ascii"),
            title="Eigener Beitrag",
            caption="Mein eigener Text.",
        )
        assert up["nc_path"].startswith("KI-Workspace/30_Social-Media-Archiv/")
        assert up["nc_path"].endswith(".png")
        assert up["companion_md_path"].endswith(".md")
        assert "https://nextcloud.apo-riesinger.de/apps/files/files?dir=" in up["nc_web_url"]
        assert up["nc_path"] in uploaded

        # Reject invalid filename traversal / disallowed extension
        with pytest.raises(ValueError):
            await social_upload_custom_asset_impl(
                slug="vitamin-d",
                channel="instagram",
                filename="../evil.png",
                content_b64=base64.b64encode(b"x").decode("ascii"),
            )
        with pytest.raises(ValueError):
            await social_upload_custom_asset_impl(
                slug="vitamin-d",
                channel="instagram",
                filename="malware.exe",
                content_b64=base64.b64encode(b"x").decode("ascii"),
            )

        # Manual publish copies from Content-Pakete to 30_Social-Media-Archiv
        src_pack = "KI-Workspace/01_KI-Review-Staging/Content-Pakete/2026-12-23_test/facebook_card.png"
        man = await social_publish_asset_impl(
            platform="facebook",
            nc_path=src_pack,
            slug="test",
            mark_manual=True,
        )
        assert man["status"] == "published_manual"
        assert man["archived_nc_path"].startswith("KI-Workspace/30_Social-Media-Archiv/")
        assert len(copied) == 1

        # Unconfigured direct publish returns clean not_configured response
        unconf = await social_publish_asset_impl(
            platform="youtube",
            nc_path=src_pack,
            slug="test",
            mark_manual=False,
        )
        assert unconf["status"] == "not_configured"
        assert "YOUTUBE_CLIENT_ID" in unconf["missing_env"]

        # Delete works for managed path and rejects traversal
        del_res = await social_delete_asset_impl(src_pack)
        assert del_res == {"deleted": True, "nc_path": src_pack}
        assert src_pack in deleted
        with pytest.raises(PermissionError):
            await social_delete_asset_impl("KI-Workspace/10_Riesinger-Handbuch/01_HV/sop.md")

    # Webhook publish archives automatically on success
    wh_cfg = _cfg(social_publish_webhook_url="http://10.0.20.10:8093/webhook/social", social_publish_webhook_token="sec")
    fake_resp = MagicMock()
    fake_resp.content = b'{"external_id":"ig_12345","message":"ok"}'
    fake_resp.raise_for_status = MagicMock()
    fake_resp.json = MagicMock(return_value={"external_id": "ig_12345", "message": "ok"})
    fake_http = AsyncMock()
    fake_http.post = AsyncMock(return_value=fake_resp)
    fake_http.__aenter__ = AsyncMock(return_value=fake_http)
    fake_http.__aexit__ = AsyncMock(return_value=False)

    with (
        patch("apotheken_ai.mcp_servers.mcp_social_publisher.get_settings", return_value=wh_cfg),
        patch("apotheken_ai.mcp_servers.mcp_social_publisher.get_staff_nc", return_value=fake_nc),
        patch("apotheken_ai.clients.social_publishers.httpx.AsyncClient", return_value=fake_http),
    ):
        wh = await social_publish_asset_impl(
            platform="instagram",
            nc_path=src_pack,
            slug="test",
            title="Test",
            caption="Caption",
        )
        assert wh["status"] == "published"
        assert wh["mode"] == "webhook"
        assert wh["external_id"] == "ig_12345"
        assert wh["archived_nc_path"].startswith("KI-Workspace/30_Social-Media-Archiv/")


@pytest.mark.anyio
async def test_media_renderer_client_parses_response():
    cfg = _cfg(media_renderer_url="http://10.0.20.10:8098", media_renderer_api_key="mr-key")
    client = MediaRendererClient(cfg)
    assert client.is_configured() is True

    fake_resp = MagicMock()
    fake_resp.raise_for_status = MagicMock()
    fake_resp.json = MagicMock(
        return_value={
            "mp4_b64": base64.b64encode(b"\x00\x00\x00\x18ftypmp42").decode("ascii"),
            "voiceover_b64": base64.b64encode(b"RIFFWAVE").decode("ascii"),
            "srt_text": "1\n00:00:00,000 --> 00:00:02,000\nHallo\n",
            "duration_seconds": 14.2,
            "scene_durations": [7.1, 7.1],
            "has_audio": True,
            "renderer": "hyperframes",
        }
    )
    fake_http = AsyncMock()
    fake_http.post = AsyncMock(return_value=fake_resp)
    fake_http.__aenter__ = AsyncMock(return_value=fake_http)
    fake_http.__aexit__ = AsyncMock(return_value=False)

    with patch("apotheken_ai.clients.media_renderer.httpx.AsyncClient", return_value=fake_http):
        res = await client.render_hyperframes_short(
            title="Test Short",
            scenes=[{"scene_type": "hook", "on_screen_title": "Hi", "spoken_text": "Hallo"}],
        )
    assert res["renderer"] == "hyperframes"
    assert res["mp4_bytes"].startswith(b"\x00\x00\x00\x18ftyp")
    assert res["duration_seconds"] == 14.2


@pytest.mark.anyio
async def test_render_short_video_falls_back_locally_when_remote_times_out():
    import httpx
    from apotheken_ai.mcp_servers.mcp_content_studio import render_short_video_impl
    from apotheken_ai.orchestrator.workflows.content_pack_schemas import (
        NewsArticleInput,
        ShortScene,
        ShortVideoSpec,
    )

    cfg = _cfg(media_renderer_url="http://10.0.20.10:8098", media_renderer_api_key="mr-key")
    article = NewsArticleInput(slug="fallback-test", title="Fallback Test Artikel")
    spec = ShortVideoSpec(
        video_title="Fallback Short",
        scenes=[
            ShortScene(scene_type="hook", on_screen_title="Eins", spoken_text="Erster Satz."),
            ShortScene(scene_type="fact", on_screen_title="Zwei", spoken_text="Zweiter Satz."),
            ShortScene(scene_type="tip", on_screen_title="Drei", spoken_text="Dritter Satz."),
            ShortScene(scene_type="cta", on_screen_title="Vier", spoken_text="Vierter Satz."),
        ],
    )
    uploaded: dict[str, bytes] = {}
    fake_nc = AsyncMock()
    fake_nc.exists = AsyncMock(return_value=False)
    fake_nc.download_bytes = AsyncMock(side_effect=FileNotFoundError("no asset"))
    fake_nc.upload_bytes = AsyncMock(side_effect=lambda p, b, content_type="": uploaded.__setitem__(p, b))
    fake_nc.upload_markdown = AsyncMock(side_effect=lambda p, txt: uploaded.__setitem__(p, txt.encode("utf-8")))
    fake_router = AsyncMock()
    fake_router.synthesize_speech = AsyncMock(return_value=(b"WAV" * 500, "OpenMOSS-TTS"))
    fake_composed = {
        "mp4_bytes": b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 512,
        "voiceover_bytes": b"RIFFWAVE",
        "srt_text": "1\n00:00:00,000 --> 00:00:02,000\nTest\n",
        "ass_text": "",
        "duration_seconds": 8.0,
        "scene_durations": [2.0, 2.0, 2.0, 2.0],
        "has_audio": True,
    }

    with (
        patch("apotheken_ai.mcp_servers.mcp_content_studio.get_settings", return_value=cfg),
        patch("apotheken_ai.mcp_servers.mcp_content_studio.get_staff_nc", return_value=fake_nc),
        patch("apotheken_ai.mcp_servers.mcp_content_studio.get_router", return_value=fake_router),
        patch(
            "apotheken_ai.mcp_servers.mcp_content_studio.MediaRendererClient.render_hyperframes_short",
            new_callable=AsyncMock,
            side_effect=httpx.ConnectTimeout("port 8098 filtered"),
        ),
        patch("apotheken_ai.mcp_servers.mcp_content_studio.compose_short_video", return_value=fake_composed),
    ):
        res = await render_short_video_impl(article, spec)

    assert res["renderer"] == "local-ffmpeg-fallback"
    assert any(p.endswith("short_video.mp4") for p in uploaded)


def test_website_bearer_allowlist_for_social_routes():
    from apotheken_ai.orchestrator.jobs import JobRecord

    cfg = _cfg()
    tc = TestClient(srv.app)
    fake_job = JobRecord(
        job_id="abcdef123456",
        job_type="content_pack",
        status="completed",
        created_at="2026-12-23T00:00:00+00:00",
        updated_at="2026-12-23T00:00:01+00:00",
        result={"base_dir": "KI-Workspace/01_KI-Review-Staging/Content-Pakete/x"},
        logs=["done"],
    )

    other_job = JobRecord(
        job_id="111111222222",
        job_type="hr_doc",
        status="completed",
        created_at="2026-12-23T00:00:00+00:00",
        updated_at="2026-12-23T00:00:01+00:00",
    )

    with (
        patch("apotheken_ai.server.get_settings", return_value=cfg),
        patch("apotheken_ai.server.load_job", side_effect=lambda jid: fake_job if jid == "abcdef123456" else other_job),
        patch("apotheken_ai.server.social_delete_asset_impl", new_callable=AsyncMock, return_value={"deleted": True}),
        patch(
            "apotheken_ai.server.social_verify_assets_impl",
            new_callable=AsyncMock,
            return_value={"exists": {"a": True, "b": False}, "checked": 2},
        ),
    ):
        assert tc.get("/api/public/website-news/social-status", headers={"Authorization": "Bearer web-tok"}).status_code == 200
        r_ok = tc.get("/api/public/website-news/content-pack/abcdef123456", headers={"Authorization": "Bearer web-tok"})
        assert r_ok.status_code == 200 and r_ok.json()["status"] == "completed"
        # Non content_pack job must never be exposed via website token
        r_hr = tc.get("/api/public/website-news/content-pack/111111222222", headers={"Authorization": "Bearer web-tok"})
        assert r_hr.status_code == 404
        # General job listing stays forbidden
        assert tc.get("/api/jobs", headers={"Authorization": "Bearer web-tok"}).status_code == 403
        assert tc.post("/api/jobs/hr-doc", headers={"Authorization": "Bearer web-tok"}, json={}).status_code == 403
        # Delete route works with website token
        r_del = tc.post(
            "/api/public/website-news/content-delete",
            headers={"Authorization": "Bearer web-tok"},
            json={"nc_path": "KI-Workspace/30_Social-Media-Archiv/2026/12/x/a.png"},
        )
        assert r_del.status_code == 200

        r_ver = tc.post(
            "/api/public/website-news/content-verify",
            headers={"Authorization": "Bearer web-tok"},
            json={"nc_paths": ["a", "b"]},
        )
        assert r_ver.status_code == 200
        assert r_ver.json()["exists"]["b"] is False


@pytest.mark.anyio
async def test_social_verify_assets_handles_missing_and_unmanaged_paths():
    cfg = _cfg()
    existing_path = "KI-Workspace/01_KI-Review-Staging/Content-Pakete/2026-12-23_ok/google_card.png"
    missing_path = "KI-Workspace/01_KI-Review-Staging/Content-Pakete/2026-12-23_gone/short_video.mp4"
    forbidden_path = "KI-Verwaltung/01_Personalakten/secret.pdf"

    fake_nc = AsyncMock()
    fake_nc.exists = AsyncMock(side_effect=lambda p: p == existing_path)

    with (
        patch("apotheken_ai.mcp_servers.mcp_social_publisher.get_settings", return_value=cfg),
        patch("apotheken_ai.mcp_servers.mcp_social_publisher.get_staff_nc", return_value=fake_nc),
    ):
        out = await social_verify_assets_impl([existing_path, missing_path, forbidden_path, existing_path])

    assert out["checked"] == 3
    assert out["exists"][existing_path] is True
    assert out["exists"][missing_path] is False
    assert out["exists"][forbidden_path] is False


def test_content_pack_deduplicates_active_slug_and_allows_after_completion(tmp_path):
    from apotheken_ai.orchestrator.jobs import load_job, save_job

    cfg = _cfg(data_dir=tmp_path)
    tc = TestClient(srv.app)
    hdr = {"Authorization": "Bearer web-tok"}
    run_mock = AsyncMock(return_value=None)

    with (
        patch("apotheken_ai.server.get_settings", return_value=cfg),
        patch("apotheken_ai.orchestrator.jobs.get_settings", return_value=cfg),
        patch("apotheken_ai.server.run_content_pack_job", new=run_mock),
    ):
        r1 = tc.post(
            "/api/public/website-news/content-pack",
            headers=hdr,
            json={"slug": "vitamin-d", "title": "Vitamin D Ratgeber"},
        )
        assert r1.status_code == 200
        d1 = r1.json()
        assert d1["already_running"] is False
        j1 = d1["job_id"]

        # Second request for same slug reuses active job and does not spawn another task
        r2 = tc.post(
            "/api/public/website-news/content-pack",
            headers=hdr,
            json={"slug": "vitamin-d", "title": "Vitamin D Ratgeber"},
        )
        assert r2.status_code == 200
        d2 = r2.json()
        assert d2["already_running"] is True
        assert d2["job_id"] == j1
        assert run_mock.call_count == 1

        # Different slug starts normally
        r_other = tc.post(
            "/api/public/website-news/content-pack",
            headers=hdr,
            json={"slug": "pollenallergie", "title": "Pollenallergie"},
        )
        assert r_other.status_code == 200
        assert r_other.json()["already_running"] is False
        assert r_other.json()["job_id"] != j1

        # Once j1 finishes, same slug may start a fresh job
        rec = load_job(j1)
        assert rec is not None
        rec.status = "completed"
        save_job(rec)

        r3 = tc.post(
            "/api/public/website-news/content-pack",
            headers=hdr,
            json={"slug": "vitamin-d", "title": "Vitamin D Ratgeber"},
        )
        assert r3.status_code == 200
        d3 = r3.json()
        assert d3["already_running"] is False
        assert d3["job_id"] != j1
