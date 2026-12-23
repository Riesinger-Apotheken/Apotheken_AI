from __future__ import annotations

import asyncio
import base64
import datetime as dt
import json
import logging
from typing import Any

from mcp.server.mcpserver import MCPServer

from apotheken_ai.clients.media_renderer import MediaRendererClient
from apotheken_ai.clients.pool import get_router, get_staff_nc
from apotheken_ai.config import get_settings
from apotheken_ai.mcp_servers.mcp_nextcloud import slugify
from apotheken_ai.orchestrator.workflows.content_pack_schemas import (
    FacebookPackSpec,
    GoogleBusinessPostSpec,
    InstagramPackSpec,
    NewsArticleInput,
    ShortVideoSpec,
    StaffTrainingScriptSpec,
)
from apotheken_ai.templates.master_pptx import MASTER_TEMPLATE_PATH, ensure_master_template
from apotheken_ai.templates.social_scaffolds import (
    compose_short_video,
    ensure_content_scaffolds_in_nextcloud,
    fetch_brand_assets,
    fetch_voice_reference_wav_b64,
    render_facebook_card_png,
    render_facebook_post_markdown,
    render_google_card_png,
    render_google_post_markdown,
    render_instagram_carousel_pngs,
    render_instagram_post_markdown,
    render_short_scene_pngs,
    render_short_script_markdown,
    render_staff_training_docx,
    render_staff_training_markdown,
    render_staff_training_pptx,
)

logger = logging.getLogger(__name__)
mcp = MCPServer("mcp-content-studio")

DEFAULT_VOICE_DESIGN_DESC = (
    "A warm, clear, trustworthy German male pharmacist voice with calm natural pacing and crisp articulation"
)


def _pack_base_dir(article: NewsArticleInput, target_dir: str = "") -> str:
    if target_dir.strip():
        return target_dir.strip().strip("/")
    cfg = get_settings()
    date_prefix = dt.date.today().isoformat()
    clean_slug = slugify(article.slug or article.title)
    return f"{cfg.content_packs_nc_dir.strip('/')}/{date_prefix}_{clean_slug}"


async def ensure_content_scaffolds_impl(force: bool = False) -> dict[str, Any]:
    cfg = get_settings()
    nc = get_staff_nc()
    return await ensure_content_scaffolds_in_nextcloud(
        nc,
        cfg.content_scaffolds_nc_path,
        cfg.voice_sample_nc_path,
        force=force,
    )


async def render_instagram_carousel_impl(
    article: NewsArticleInput,
    spec: InstagramPackSpec,
    *,
    target_dir: str = "",
) -> dict[str, Any]:
    nc = get_staff_nc()
    base = _pack_base_dir(article, target_dir)
    logo_bytes, bg_bytes = await fetch_brand_assets(nc)
    pngs = await asyncio.to_thread(
        render_instagram_carousel_pngs,
        spec,
        logo_bytes=logo_bytes,
        bg_bytes=bg_bytes,
    )
    uploaded: list[str] = []
    slide_names: list[str] = []
    for fname, data in pngs:
        path = f"{base}/{fname}"
        await nc.upload_bytes(path, data, content_type="image/png")
        uploaded.append(path)
        slide_names.append(fname)

    md_text = render_instagram_post_markdown(article, spec, slide_names)
    md_path = f"{base}/instagram_post.md"
    await nc.upload_markdown(md_path, md_text)
    uploaded.append(md_path)
    return {"base_dir": base, "slides": slide_names, "markdown_path": md_path, "files": uploaded}


async def render_facebook_post_impl(
    article: NewsArticleInput,
    spec: FacebookPackSpec,
    *,
    target_dir: str = "",
) -> dict[str, Any]:
    nc = get_staff_nc()
    base = _pack_base_dir(article, target_dir)
    logo_bytes, bg_bytes = await fetch_brand_assets(nc)
    card_bytes = await asyncio.to_thread(
        render_facebook_card_png,
        spec,
        logo_bytes=logo_bytes,
        bg_bytes=bg_bytes,
    )
    card_path = f"{base}/facebook_card.png"
    await nc.upload_bytes(card_path, card_bytes, content_type="image/png")
    md_path = f"{base}/facebook_post.md"
    await nc.upload_markdown(md_path, render_facebook_post_markdown(article, spec))
    return {"base_dir": base, "card_path": card_path, "markdown_path": md_path, "files": [card_path, md_path]}


async def render_google_post_impl(
    article: NewsArticleInput,
    spec: GoogleBusinessPostSpec,
    *,
    target_dir: str = "",
) -> dict[str, Any]:
    nc = get_staff_nc()
    base = _pack_base_dir(article, target_dir)
    logo_bytes, bg_bytes = await fetch_brand_assets(nc)
    card_bytes = await asyncio.to_thread(
        render_google_card_png,
        spec,
        logo_bytes=logo_bytes,
        bg_bytes=bg_bytes,
    )
    card_path = f"{base}/google_card.png"
    await nc.upload_bytes(card_path, card_bytes, content_type="image/png")
    md_path = f"{base}/google_business_post.md"
    await nc.upload_markdown(md_path, render_google_post_markdown(article, spec))
    return {"base_dir": base, "card_path": card_path, "markdown_path": md_path, "files": [card_path, md_path]}


async def render_short_video_impl(
    article: NewsArticleInput,
    spec: ShortVideoSpec,
    *,
    target_dir: str = "",
) -> dict[str, Any]:
    cfg = get_settings()
    nc = get_staff_nc()
    router = get_router()
    media_renderer = MediaRendererClient(cfg)
    base = _pack_base_dir(article, target_dir)

    use_cloud = (
        False
        if article.ai_mode == "local"
        else bool(
            (cfg.gemini_api_key or "").strip()
            and (cfg.gemini_content_studio_enabled or article.ai_mode == "cloud")
        )
    )
    want_ai_bg = use_cloud and (
        article.video_visual_mode in ("ai_backdrop", "veo_broll")
        or (article.video_visual_mode == "auto" and cfg.gemini_enable_ai_visuals)
    )
    want_veo = use_cloud and (
        article.video_visual_mode == "veo_broll"
        or (article.video_visual_mode == "auto" and cfg.gemini_enable_veo_broll)
    )

    logo_bytes, bg_bytes = await fetch_brand_assets(nc)
    ai_backdrop_path = ""
    ai_image_model = ""
    if want_ai_bg:
        visual_prompt = (
            f"Minimalist, calm editorial photography backdrop for a German pharmacy health tip about: "
            f"{article.title}. Deep apothecary teal lighting mood (#082F3A and #1A9BA5), clean shallow "
            f"depth of field, modern bright pharmacy aesthetic. Strictly NO text, NO letters, NO numbers, "
            f"NO logos, NO watermarks, NO brand packaging."
        )
        try:
            ai_bg, ai_image_model = await router.generate_gemini_image(
                visual_prompt,
                aspect_ratio="9:16",
                privacy="public_ok",
            )
            bg_bytes = ai_bg
            ai_backdrop_path = f"{base}/short_backdrop_ai.png"
            await nc.upload_bytes(ai_backdrop_path, ai_bg, content_type="image/png")
        except Exception as exc:
            logger.info("Gemini AI backdrop unavailable (%s); keeping standard Hintergrund.png.", exc)

    veo_broll_path = ""
    veo_model_used = ""
    if want_veo:
        veo_prompt = (
            f"Calm 9:16 vertical cinematic B-roll for a trusted German pharmacy health tip about: "
            f"{article.title}. Soft morning light, clean modern apothecary ambience, subtle deep teal "
            f"accents, smooth slow camera drift. Strictly NO text, NO logos, NO spoken words, NO watermarks."
        )
        try:
            veo_bytes, veo_model_used = await router.generate_veo_video_clip(
                veo_prompt,
                aspect_ratio="9:16",
                duration_seconds=8,
                privacy="public_ok",
            )
            veo_broll_path = f"{base}/short_veo_broll.mp4"
            await nc.upload_bytes(veo_broll_path, veo_bytes, content_type="video/mp4")
        except Exception as exc:
            logger.warning("Gemini Veo B-Roll unavailable (%s); continuing without B-Roll clip.", exc)

    scene_pngs = await asyncio.to_thread(
        render_short_scene_pngs,
        spec,
        logo_bytes=logo_bytes,
        bg_bytes=bg_bytes,
    )

    ref_wav_b64, sample_path = await fetch_voice_reference_wav_b64(
        nc,
        cfg.voice_sample_nc_path,
        media_renderer=media_renderer,
    )
    voice_mode = f"cloned ({sample_path})" if ref_wav_b64 else "voice_design (default)"
    tts_model_used = ""
    scene_wavs: list[bytes | None] = []
    use_cloud_tts = use_cloud and cfg.gemini_enable_cloud_tts and not ref_wav_b64

    for idx, scene in enumerate(spec.scenes, start=1):
        wav_bytes: bytes | None = None
        if use_cloud_tts:
            try:
                wav_bytes, tts_model_used = await router.generate_gemini_tts_wav(
                    scene.spoken_text,
                    privacy="public_ok",
                )
                voice_mode = "gemini-cloud-tts"
            except Exception as exc:
                logger.info("Scene %d Gemini TTS unavailable (%s); falling back to Lemonade TTS.", idx, exc)
                wav_bytes = None
        if wav_bytes is None:
            try:
                wav_bytes, used_model = await router.synthesize_speech(
                    scene.spoken_text,
                    reference_wav_b64=ref_wav_b64,
                    voice_design_description=DEFAULT_VOICE_DESIGN_DESC,
                )
                tts_model_used = used_model
                if not ref_wav_b64 and used_model != cfg.lemonade_tts_model:
                    voice_mode = f"fallback ({used_model})"
                elif not ref_wav_b64:
                    voice_mode = "voice_design (default)"
            except Exception as exc:
                logger.warning("Short scene %d TTS failed (%s); using silent segment.", idx, exc)
        scene_wavs.append(wav_bytes)

    renderer_used = "local-ffmpeg"
    if media_renderer.is_configured():
        hf_scenes = []
        for sc, (_, png_bytes), wav_bytes in zip(spec.scenes, scene_pngs, scene_wavs):
            hf_scenes.append(
                {
                    "scene_type": sc.scene_type,
                    "badge": sc.badge,
                    "on_screen_title": sc.on_screen_title,
                    "on_screen_bullets": sc.on_screen_bullets,
                    "spoken_text": sc.spoken_text,
                    "wav_b64": base64.b64encode(wav_bytes).decode("ascii") if wav_bytes else "",
                    "fallback_png_b64": base64.b64encode(png_bytes).decode("ascii"),
                }
            )
        try:
            composed = await media_renderer.render_hyperframes_short(
                title=spec.video_title or article.title,
                scenes=hf_scenes,
                logo_bytes=logo_bytes,
                bg_bytes=bg_bytes,
                fps=30,
            )
            renderer_used = str(composed.get("renderer") or "hyperframes")
        except Exception as exc:
            logger.warning("Remote HyperFrames renderer failed (%s); falling back to local ffmpeg.", exc)
            composed = await asyncio.to_thread(compose_short_video, scene_pngs, scene_wavs, spec.scenes)
            renderer_used = "local-ffmpeg-fallback"
    else:
        composed = await asyncio.to_thread(compose_short_video, scene_pngs, scene_wavs, spec.scenes)

    uploaded: list[str] = []
    if ai_backdrop_path:
        uploaded.append(ai_backdrop_path)
    if veo_broll_path:
        uploaded.append(veo_broll_path)
    mp4_path = f"{base}/short_video.mp4"
    wav_path = f"{base}/short_voiceover.wav"
    srt_path = f"{base}/short_subtitles.srt"
    md_path = f"{base}/short_skript.md"
    await nc.upload_bytes(mp4_path, composed["mp4_bytes"], content_type="video/mp4")
    await nc.upload_bytes(wav_path, composed["voiceover_bytes"], content_type="audio/wav")
    await nc.upload_markdown(srt_path, composed["srt_text"])
    script_md = render_short_script_markdown(
        article,
        spec,
        tts_model=tts_model_used or "silent-fallback",
        voice_mode=voice_mode,
        duration_seconds=composed["duration_seconds"],
        scene_durations=composed["scene_durations"],
        renderer=renderer_used,
    )
    if ai_backdrop_path or veo_broll_path:
        extras = ["\n## Optionale KI-Visuals"]
        if ai_backdrop_path:
            extras.append(f"- **KI-Hintergrund (9:16):** `{ai_backdrop_path}` (`{ai_image_model}`)")
        if veo_broll_path:
            extras.append(f"- **Veo B-Roll-Clip (8 s, 9:16):** `{veo_broll_path}` (`{veo_model_used}`)")
        script_md += "\n".join(extras) + "\n"
    await nc.upload_markdown(md_path, script_md)
    uploaded.extend([mp4_path, wav_path, srt_path, md_path])

    for fname, pbytes in scene_pngs:
        sp = f"{base}/{fname}"
        await nc.upload_bytes(sp, pbytes, content_type="image/png")
        uploaded.append(sp)

    return {
        "base_dir": base,
        "video_path": mp4_path,
        "voiceover_path": wav_path,
        "srt_path": srt_path,
        "script_path": md_path,
        "ai_backdrop_path": ai_backdrop_path,
        "ai_image_model": ai_image_model,
        "veo_broll_path": veo_broll_path,
        "veo_model": veo_model_used,
        "duration_seconds": composed["duration_seconds"],
        "has_audio": composed["has_audio"],
        "tts_model": tts_model_used or "silent-fallback",
        "voice_mode": voice_mode,
        "renderer": renderer_used,
        "files": uploaded,
    }


async def render_staff_training_pack_impl(
    article: NewsArticleInput,
    spec: StaffTrainingScriptSpec,
    *,
    target_dir: str = "",
) -> dict[str, Any]:
    nc = get_staff_nc()
    base = _pack_base_dir(article, target_dir)
    logo_bytes, _ = await fetch_brand_assets(nc)
    await ensure_master_template(nc)
    master_bytes: bytes | None = None
    try:
        master_bytes = await nc.download_bytes(MASTER_TEMPLATE_PATH)
    except Exception:
        master_bytes = None

    md_text = render_staff_training_markdown(article, spec)
    docx_bytes = await asyncio.to_thread(render_staff_training_docx, article, spec, logo_bytes)
    pptx_bytes = await asyncio.to_thread(
        render_staff_training_pptx,
        article,
        spec,
        logo_bytes=logo_bytes,
        master_template_bytes=master_bytes,
    )

    md_path = f"{base}/mitarbeiter_schulung_skript.md"
    docx_path = f"{base}/mitarbeiter_schulung_handout.docx"
    pptx_path = f"{base}/mitarbeiter_schulung_folien.pptx"
    await nc.upload_markdown(md_path, md_text)
    await nc.upload_bytes(
        docx_path,
        docx_bytes,
        content_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    )
    await nc.upload_bytes(
        pptx_path,
        pptx_bytes,
        content_type="application/vnd.openxmlformats-officedocument.presentationml.presentation",
    )
    return {
        "base_dir": base,
        "script_path": md_path,
        "handout_path": docx_path,
        "slides_path": pptx_path,
        "files": [md_path, docx_path, pptx_path],
    }


@mcp.tool()
async def ensure_content_scaffolds(force: bool = False) -> dict[str, Any]:
    """Bootstrap deterministic social, video, training, and voice-sample scaffolds into Nextcloud."""
    return await ensure_content_scaffolds_impl(force=force)


@mcp.tool()
async def render_instagram_carousel(
    article_json: str,
    spec_json: str,
    target_dir: str = "",
) -> dict[str, Any]:
    """Render 1080x1350 branded Instagram carousel PNGs + caption Markdown into Nextcloud."""
    article = NewsArticleInput.model_validate(json.loads(article_json))
    spec = InstagramPackSpec.model_validate(json.loads(spec_json))
    return await render_instagram_carousel_impl(article, spec, target_dir=target_dir)


@mcp.tool()
async def render_facebook_post(
    article_json: str,
    spec_json: str,
    target_dir: str = "",
) -> dict[str, Any]:
    """Render 1200x630 branded Facebook link card PNG + post Markdown into Nextcloud."""
    article = NewsArticleInput.model_validate(json.loads(article_json))
    spec = FacebookPackSpec.model_validate(json.loads(spec_json))
    return await render_facebook_post_impl(article, spec, target_dir=target_dir)


@mcp.tool()
async def render_google_post(
    article_json: str,
    spec_json: str,
    target_dir: str = "",
) -> dict[str, Any]:
    """Render 1200x900 branded Google Business Profile update PNG + post Markdown into Nextcloud."""
    article = NewsArticleInput.model_validate(json.loads(article_json))
    spec = GoogleBusinessPostSpec.model_validate(json.loads(spec_json))
    return await render_google_post_impl(article, spec, target_dir=target_dir)


@mcp.tool()
async def render_short_video(
    article_json: str,
    spec_json: str,
    target_dir: str = "",
) -> dict[str, Any]:
    """Render 1080x1920 vertical Short MP4 with Lemonade TTS (or voice clone) and burned subtitles."""
    article = NewsArticleInput.model_validate(json.loads(article_json))
    spec = ShortVideoSpec.model_validate(json.loads(spec_json))
    return await render_short_video_impl(article, spec, target_dir=target_dir)


@mcp.tool()
async def render_staff_training_pack(
    article_json: str,
    spec_json: str,
    target_dir: str = "",
) -> dict[str, Any]:
    """Render internal staff training script (.md), handout (.docx), and briefing deck (.pptx)."""
    article = NewsArticleInput.model_validate(json.loads(article_json))
    spec = StaffTrainingScriptSpec.model_validate(json.loads(spec_json))
    return await render_staff_training_pack_impl(article, spec, target_dir=target_dir)


@mcp.tool()
async def generate_article_content_pack(article_json: str) -> dict[str, Any]:
    """Generate the full Instagram, Facebook, Short-Video, and Staff-Training pack from a news article."""
    from apotheken_ai.orchestrator.workflows.content_pack import generate_content_pack_for_article

    article = NewsArticleInput.model_validate(json.loads(article_json))
    return await generate_content_pack_for_article(article)
