from __future__ import annotations

import datetime as dt
import logging
from pathlib import Path
from typing import Any

import yaml

from apotheken_ai.clients.pool import get_router, get_staff_nc
from apotheken_ai.clients.social_publishers import build_nextcloud_web_url
from apotheken_ai.config import get_settings
from apotheken_ai.mcp_servers.mcp_nextcloud import slugify
from apotheken_ai.orchestrator.jobs import JobRecord, append_log, save_job
from apotheken_ai.orchestrator.workflows.common import chat_validated_json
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

logger = logging.getLogger(__name__)


def _load_scaffold_prompts() -> dict[str, Any]:
    for cand in (
        Path("prompts") / "content_scaffolds.yaml",
        Path(__file__).resolve().parents[4] / "prompts" / "content_scaffolds.yaml",
    ):
        if cand.exists():
            return yaml.safe_load(cand.read_text(encoding="utf-8")) or {}
    return {}


def _article_context_block(article: NewsArticleInput) -> str:
    takeaways = "\n".join(f"- {t}" for t in article.key_takeaways[:6]) or "- (siehe Artikeltext)"
    faqs = "\n".join(
        f"- Q: {f.get('question', '')} | A: {f.get('answer', '')}"
        for f in article.faq_items[:4]
        if isinstance(f, dict)
    ) or "- (keine)"
    body_excerpt = (article.body_markdown or article.summary or "").strip()[:3800]
    url = article.article_url or f"https://riesinger24.de/news/{article.slug}"
    return (
        f"TITEL: {article.title}\n"
        f"KATEGORIE: {article.category}\n"
        f"URL: {url}\n"
        f"KEYWORDS: {article.keywords or '-'}\n"
        f"KURZFASSUNG (TL;DR): {article.summary or article.meta_description}\n"
        f"KERNAUSSAGEN:\n{takeaways}\n"
        f"FAQS:\n{faqs}\n"
        f"ARTIKELTEXT (Auszug):\n{body_excerpt}"
    )


def _fallback_instagram(article: NewsArticleInput) -> InstagramPackSpec:
    pts = [t for t in article.key_takeaways if t.strip()]
    if len(pts) < 3:
        pts.extend(
            [
                "Sprechen Sie bei Unsicherheiten mit Ihrem Apothekenteam.",
                "Persönliche Beratung an allen 6 Riesinger Standorten.",
                "Aktuelle Infos jederzeit auf riesinger24.de/news.",
            ]
        )
    url = article.article_url or f"https://riesinger24.de/news/{article.slug}"
    return InstagramPackSpec(
        slides=[
            InstagramSlide(
                slide_type="cover",
                badge="GESUNDHEITS-TIPP",
                headline=article.title[:70],
                subtext=(article.summary or article.meta_description or "Kompakt erklärt von Ihrer Apotheke.")[:150],
            ),
            InstagramSlide(
                slide_type="fact",
                badge="GUT ZU WISSEN",
                headline="Das Wichtigste auf einen Blick",
                bullets=pts[:3],
            ),
            InstagramSlide(
                slide_type="tip",
                badge="PRAXIS-TIPP",
                headline="So setzen Sie es sicher um",
                bullets=pts[1:4] if len(pts) >= 4 else pts[:3],
            ),
            InstagramSlide(
                slide_type="check",
                badge="WANN ZUM ARZT?",
                headline="Sicherheit geht vor",
                bullets=[
                    "Bei anhaltenden oder unklaren Beschwerden ärztlich abklären lassen.",
                    "Vorerkrankungen & Dauermedikation immer berücksichtigen.",
                    "Wir prüfen mögliche Wechselwirkungen gern vor Ort.",
                ],
            ),
            InstagramSlide(
                slide_type="cta",
                badge="IHRE APOTHEKE",
                headline="Persönlich für Sie da",
                subtext=f"Den vollständigen Ratgeber finden Sie unter {url}",
                bullets=[
                    "Wertingen · Dillingen · Gundelfingen · Meitingen · Buttenwiesen · Altenmünster",
                    "Fragen? Kommen Sie gerne persönlich vorbei.",
                ],
            ),
        ],
        caption=(
            f"{article.title}\n\n"
            f"{article.summary or article.meta_description}\n\n"
            f"Den vollständigen Ratgeber mit FAQ und Quellen finden Sie auf {url}. "
            "Bei persönlichen Fragen beraten wir Sie gerne in allen Riesinger Apotheken."
        ),
        hashtags=["RiesingerApotheke", "ApothekeVorOrt", "Gesundheitstipps", "Wertingen", "Dillingen", "Meitingen"],
        alt_texts=[f"Slide {i}: {article.title}" for i in range(1, 6)],
    )


def _fallback_facebook(article: NewsArticleInput) -> FacebookPackSpec:
    url = article.article_url or f"https://riesinger24.de/news/{article.slug}"
    highlights = (article.key_takeaways[:3] or [
        "Wissenschaftlich fundiert & verständlich eingeordnet",
        "Alltagstipps direkt aus Ihrer Apotheke vor Ort",
        "Persönliche Beratung an 6 Standorten",
    ])
    return FacebookPackSpec(
        card_kicker="RIESINGER RATGEBER",
        card_headline=article.title[:90],
        card_highlights=highlights,
        post_text=(
            f"{article.title}\n\n"
            f"{article.summary or article.meta_description}\n\n"
            "Sie haben Fragen dazu oder nehmen regelmäßig weitere Arzneimittel ein? "
            "Unser Team in Wertingen, Dillingen, Gundelfingen, Meitingen, Buttenwiesen "
            "und im Medipoint Altenmünster berät Sie gerne persönlich.\n\n"
            "Den kompletten Artikel finden Sie im ersten Kommentar."
        ),
        first_comment=f"Zum vollständigen Ratgeber mit FAQ & Quellen: {url}",
        hashtags=["RiesingerApotheken", "ApothekeVorOrt", "Gesundheit", "Wertingen", "Dillingen"],
    )


def _fallback_google(article: NewsArticleInput) -> GoogleBusinessPostSpec:
    url = article.article_url or f"https://riesinger24.de/news/{article.slug}"
    summary = (
        f"{article.summary or article.meta_description or article.title}\n\n"
        "Unser pharmazeutisches Team berät Sie gerne persönlich in Wertingen, Dillingen, "
        "Gundelfingen, Meitingen, Buttenwiesen und im Medipoint Altenmünster. "
        "Bei anhaltenden oder unklaren Beschwerden wenden Sie sich bitte an Ihre Ärztin oder Ihren Arzt."
    )
    return GoogleBusinessPostSpec(
        card_kicker="RIESINGER APOTHEKEN",
        card_headline=article.title[:85],
        summary=summary[:1380],
        cta_label="MEHR ERFAHREN",
        cta_url=url,
    )


def _fallback_short(article: NewsArticleInput) -> ShortVideoSpec:
    url = article.article_url or f"https://riesinger24.de/news/{article.slug}"
    pts = article.key_takeaways or [article.summary or article.title]
    return ShortVideoSpec(
        video_title=article.title[:80],
        description=f"{article.summary or article.title}\n\nMehr erfahren: {url}",
        hashtags=["Shorts", "Reels", "Apotheke", "RiesingerApotheken", "Gesundheitstipp"],
        scenes=[
            ShortScene(
                scene_type="hook",
                badge="KURZ ERKLÄRT",
                on_screen_title=article.title[:58],
                spoken_text=f"Kurz erklärt aus Ihrer Riesinger Apotheke: {article.title}.",
            ),
            ShortScene(
                scene_type="fact",
                badge="DER FAKT",
                on_screen_title="Das Wichtigste im Überblick",
                on_screen_bullets=[pts[0][:70]],
                spoken_text=(article.summary or pts[0])[:240],
            ),
            ShortScene(
                scene_type="tip",
                badge="APOTHEKEN-TIPP",
                on_screen_title="Unser Tipp für den Alltag",
                on_screen_bullets=[p[:70] for p in pts[1:3]] or ["Persönlich beraten lassen"],
                spoken_text="Achten Sie im Alltag auf eine korrekte Anwendung und lassen Sie offene Fragen direkt bei uns klären.",
            ),
            ShortScene(
                scene_type="check",
                badge="WICHTIG",
                on_screen_title="Grenzen der Selbstmedikation",
                on_screen_bullets=["Bei anhaltenden Beschwerden zum Arzt"],
                spoken_text="Bei anhaltenden oder unklaren Beschwerden wenden Sie sich bitte an Ihre Ärztin oder Ihren Arzt.",
            ),
            ShortScene(
                scene_type="cta",
                badge="RIESINGER APOTHEKEN",
                on_screen_title="Wir beraten Sie gern",
                on_screen_bullets=["6 Standorte in der Region", "riesinger24.de/news"],
                spoken_text="Schauen Sie gerne in Ihrer Riesinger Apotheke vorbei oder lesen Sie den Ratgeber auf riesinger24 punkt de.",
            ),
        ],
    )


def _fallback_training(article: NewsArticleInput) -> StaffTrainingScriptSpec:
    pts = article.key_takeaways[:4] or [article.summary or article.title]
    return StaffTrainingScriptSpec(
        title=f"Team-Briefing: {article.title[:75]}",
        subtitle="Praxisschulung für Apotheker, PTA & PKA zum neuen Website-Ratgeber",
        duration_minutes=10,
        target_roles=["Apotheker", "PTA", "PKA"],
        learning_objectives=[
            "Kernaussagen des neuen Website-Ratgebers sicher wiedergeben.",
            "Häufige Kundenfragen einheitlich und HWG-konform beantworten.",
            "Red Flags für den Arztverweis sicher erkennen.",
        ],
        key_facts=pts,
        hv_dialogues=[
            HvDialogue(
                situation="Kunde spricht den neuen Ratgeber am HV-Tisch an",
                customer_question=f"Ich habe auf Ihrer Website etwas über {article.title} gelesen – worauf sollte ich achten?",
                recommended_answer=(article.summary or article.meta_description or "Gerne gehe ich die wichtigsten Punkte mit Ihnen durch.")[:320],
                follow_up_question="Nehmen Sie aktuell weitere Medikamente ein oder bestehen Vorerkrankungen?",
            ),
        ],
        red_flags_arztverweis=[
            "Anhaltende, zunehmende oder unklare Beschwerden.",
            "Bekannte chronische Vorerkrankungen oder Polymedikation ohne ärztliche Rücksprache.",
        ],
        moderator_script_sections=[
            TrainingSection(heading="1. Einstieg & Relevanz", duration_hint="2 Min.", talking_points=[article.title]),
            TrainingSection(heading="2. Kernaussagen", duration_hint="3 Min.", talking_points=pts[:3]),
            TrainingSection(heading="3. HV-Praxis & Red Flags", duration_hint="3 Min.", talking_points=["Dialogbeispiel besprechen", "Arztverweis klären"]),
            TrainingSection(heading="4. Abschluss & Kurz-Quiz", duration_hint="2 Min.", talking_points=["Fragen klären", "Auf riesinger24.de verweisen"]),
        ],
        quiz_questions=[
            QuizItem(
                question="Was gilt bei anhaltenden oder unklaren Beschwerden?",
                options=["A) Ärztlich abklären lassen", "B) Einfach abwarten"],
                correct_answer="A) Ärztlich abklären lassen",
                explanation="Sicherheit der Patientinnen und Patienten hat stets Vorrang.",
            ),
        ],
    )


async def generate_content_pack_for_article(
    article: NewsArticleInput,
    *,
    job: JobRecord | None = None,
) -> dict[str, Any]:
    """Generate deterministic scaffolds + AI-optimized Instagram, Facebook, Google, Short Video, and Training Pack."""
    cfg = get_settings()
    router = get_router()
    nc = get_staff_nc()
    from apotheken_ai.mcp_servers.mcp_content_studio import (
        ensure_content_scaffolds_impl,
        render_facebook_post_impl,
        render_google_post_impl,
        render_instagram_carousel_impl,
        render_short_video_impl,
        render_staff_training_pack_impl,
    )
    prompts = _load_scaffold_prompts()
    compliance = str(prompts.get("compliance_rules") or "")

    article_url = article.article_url or f"https://riesinger24.de/news/{article.slug}"
    if not article.article_url:
        article = article.model_copy(update={"article_url": article_url})

    requested = list(article.channels)
    custom_prompt = (article.custom_prompt or "").strip()
    use_cloud = (
        False
        if article.ai_mode == "local"
        else bool(
            (cfg.gemini_api_key or "").strip()
            and (cfg.gemini_content_studio_enabled or article.ai_mode == "cloud")
        )
    )
    channel_privacy = "public_ok" if use_cloud else "local_only"
    mode_label = "Gemini + Fallback" if use_cloud else "lokales LLM"

    date_prefix = dt.date.today().isoformat()
    clean_slug = slugify(article.slug or article.title)
    base_dir = f"{cfg.content_packs_nc_dir.strip('/')}/{date_prefix}_{clean_slug}"
    base_web_url = build_nextcloud_web_url(base_dir, cfg.nextcloud_url)
    context_block = _article_context_block(article)

    deliverables: list[dict[str, Any]] = []
    completed_channels: list[str] = []
    models: dict[str, str] = {}
    all_files: list[str] = []

    def _log(msg: str) -> None:
        if job is not None:
            job.result = {
                "base_dir": base_dir,
                "nc_web_url": base_web_url,
                "channels": requested,
                "completed_channels": list(completed_channels),
                "total_channels": len(requested),
                "current_step": msg,
                "deliverables": list(deliverables),
                "models": dict(models),
                "file_count": len(all_files),
            }
            append_log(job, msg)
        else:
            logger.info("content_pack[%s]: %s", clean_slug, msg)

    await ensure_content_scaffolds_impl(force=False)
    _log(
        f"Erstelle Content-Paket in Nextcloud: {base_dir} "
        f"(Kanäle: {', '.join(requested)}, KI-Modus: {article.ai_mode}/{channel_privacy}, "
        f"Video-Visuals: {article.video_visual_mode})"
    )

    async def _gen_channel(channel: str, schema: type, fallback_fn, max_tokens: int):
        ch_cfg = prompts.get(channel) or {}
        sys_prompt = f"{ch_cfg.get('system_prompt', '').strip()}\n\n{compliance}".strip()
        usr_prompt = str(ch_cfg.get("user_template") or "{article_context}").format(
            article_context=context_block,
            article_url=article_url,
        )
        if custom_prompt:
            usr_prompt += (
                "\n\nZUSÄTZLICHE REDAKTIONS-ANWEISUNG (vom Admin vorgegeben, HWG bleibt verbindlich):\n"
                f"{custom_prompt}"
            )
        try:
            spec, reply = await chat_validated_json(
                router,
                messages=[
                    {"role": "system", "content": sys_prompt},
                    {"role": "user", "content": usr_prompt},
                ],
                schema=schema,
                privacy=channel_privacy,
                prefer_frontier=use_cloud,
                fast=True,
                enable_thinking=False,
                temperature=0.25,
                max_tokens=max_tokens,
            )
            return spec, reply.get("model", "local")
        except Exception as exc:
            logger.warning("Channel '%s' LLM generation fell back to deterministic scaffold: %s", channel, exc)
            return fallback_fn(article), "deterministic-fallback"

    ig_out: dict[str, Any] = {}
    fb_out: dict[str, Any] = {}
    gbp_out: dict[str, Any] = {}
    short_out: dict[str, Any] = {}
    tr_out: dict[str, Any] = {}
    overview_rows: list[str] = []

    if "instagram" in requested:
        _log(f"Erzeuge Instagram-Karussell-Spezifikation ({mode_label})...")
        ig_spec, ig_model = await _gen_channel("instagram", InstagramPackSpec, _fallback_instagram, 1400)
        models["instagram"] = ig_model
        _log(f"Rendere Instagram-Karussell ({len(ig_spec.slides)} Slides, Modell: {ig_model})...")
        ig_out = await render_instagram_carousel_impl(article, ig_spec, target_dir=base_dir)
        all_files.extend(ig_out["files"])
        primary_ig = f"{base_dir}/{ig_out['slides'][0]}" if ig_out.get("slides") else ig_out["markdown_path"]
        deliverables.append(
            {
                "channel": "instagram",
                "title": f"Instagram-Karussell: {article.title[:80]}",
                "caption": (ig_spec.caption + ("\n\n" + " ".join(ig_spec.hashtags) if ig_spec.hashtags else "")).strip(),
                "primary_nc_path": primary_ig,
                "primary_nc_web_url": build_nextcloud_web_url(primary_ig, cfg.nextcloud_url),
                "files": ig_out["files"],
            }
        )
        overview_rows.append(
            f"| **Instagram (1080×1350)** | {', '.join(f'`{f}`' for f in ig_out['slides'])} + `instagram_post.md` | `{ig_model}` |"
        )
        completed_channels.append("instagram")
        _log(f"Instagram abgeschlossen ({len(completed_channels)}/{len(requested)})")

    if "facebook" in requested:
        _log(f"Erzeuge Facebook-Post-Spezifikation ({mode_label})...")
        fb_spec, fb_model = await _gen_channel("facebook", FacebookPackSpec, _fallback_facebook, 1000)
        models["facebook"] = fb_model
        _log(f"Rendere Facebook-Linkkarte & Text (Modell: {fb_model})...")
        fb_out = await render_facebook_post_impl(article, fb_spec, target_dir=base_dir)
        all_files.extend(fb_out["files"])
        deliverables.append(
            {
                "channel": "facebook",
                "title": fb_spec.card_headline or article.title[:80],
                "caption": (fb_spec.post_text + ("\n\n" + " ".join(fb_spec.hashtags) if fb_spec.hashtags else "")).strip(),
                "primary_nc_path": fb_out["card_path"],
                "primary_nc_web_url": build_nextcloud_web_url(fb_out["card_path"], cfg.nextcloud_url),
                "files": fb_out["files"],
            }
        )
        overview_rows.append(f"| **Facebook (1200×630)** | `facebook_card.png` + `facebook_post.md` | `{fb_model}` |")
        completed_channels.append("facebook")
        _log(f"Facebook abgeschlossen ({len(completed_channels)}/{len(requested)})")

    if "google" in requested:
        _log(f"Erzeuge Google-Unternehmensprofil-Beitrag ({mode_label})...")
        gbp_spec, gbp_model = await _gen_channel("google", GoogleBusinessPostSpec, _fallback_google, 900)
        models["google"] = gbp_model
        _log(f"Rendere Google-Update-Grafik & Text (Modell: {gbp_model})...")
        gbp_out = await render_google_post_impl(article, gbp_spec, target_dir=base_dir)
        all_files.extend(gbp_out["files"])
        deliverables.append(
            {
                "channel": "google",
                "title": gbp_spec.card_headline or article.title[:80],
                "caption": gbp_spec.summary,
                "primary_nc_path": gbp_out["card_path"],
                "primary_nc_web_url": build_nextcloud_web_url(gbp_out["card_path"], cfg.nextcloud_url),
                "files": gbp_out["files"],
            }
        )
        overview_rows.append(
            f"| **Google Unternehmensprofil (1200×900)** | `google_card.png` + `google_business_post.md` | `{gbp_model}` |"
        )
        completed_channels.append("google")
        _log(f"Google abgeschlossen ({len(completed_channels)}/{len(requested)})")

    if "short_video" in requested:
        _log(f"Erzeuge Short-Video-Skript ({mode_label})...")
        short_spec, short_model = await _gen_channel("short_video", ShortVideoSpec, _fallback_short, 1400)
        models["short_video"] = short_model
        _log(f"Rendere Hochformat-Short inkl. TTS & Untertitel (Modell: {short_model})...")
        short_out = await render_short_video_impl(article, short_spec, target_dir=base_dir)
        models["tts"] = short_out["tts_model"]
        all_files.extend(short_out["files"])
        deliverables.append(
            {
                "channel": "short_video",
                "title": short_spec.video_title or article.title[:80],
                "caption": (
                    short_spec.description + ("\n\n" + " ".join(short_spec.hashtags) if short_spec.hashtags else "")
                ).strip(),
                "primary_nc_path": short_out["video_path"],
                "primary_nc_web_url": build_nextcloud_web_url(short_out["video_path"], cfg.nextcloud_url),
                "renderer": short_out.get("renderer", "local-ffmpeg"),
                "files": short_out["files"],
            }
        )
        overview_rows.append(
            f"| **Short-Video (1080×1920)** | `short_video.mp4` ({short_out['duration_seconds']} s, `{short_out.get('renderer', 'local-ffmpeg')}`) + `short_voiceover.wav` + `short_subtitles.srt` + `short_skript.md` | `{short_model}` / `{short_out['tts_model']}` (`{short_out['voice_mode']}`) |"
        )
        completed_channels.append("short_video")
        _log(f"Short-Video abgeschlossen ({len(completed_channels)}/{len(requested)})")

    if "staff_training" in requested:
        _log(f"Erzeuge internes Team-Schulungsskript ({mode_label})...")
        tr_spec, tr_model = await _gen_channel("staff_training", StaffTrainingScriptSpec, _fallback_training, 3600)
        models["staff_training"] = tr_model
        _log(f"Rendere Schulungsskript (.md), Handout (.docx) & Folien (.pptx) (Modell: {tr_model})...")
        tr_out = await render_staff_training_pack_impl(article, tr_spec, target_dir=base_dir)
        all_files.extend(tr_out["files"])
        deliverables.append(
            {
                "channel": "staff_training",
                "title": tr_spec.title,
                "caption": tr_spec.subtitle,
                "primary_nc_path": tr_out["slides_path"],
                "primary_nc_web_url": build_nextcloud_web_url(tr_out["slides_path"], cfg.nextcloud_url),
                "files": tr_out["files"],
            }
        )
        overview_rows.append(
            f"| **Mitarbeiterschulung** | `mitarbeiter_schulung_skript.md` + `mitarbeiter_schulung_handout.docx` + `mitarbeiter_schulung_folien.pptx` | `{tr_model}` |"
        )
        completed_channels.append("staff_training")
        _log(f"Team-Schulung abgeschlossen ({len(completed_channels)}/{len(requested)})")

    prompt_note = f"\n**Zusatz-Prompt:** {custom_prompt}  " if custom_prompt else ""
    overview_md = (
        f"# Content-Paket: {article.title}\n\n"
        f"**Erstellt am:** {dt.datetime.now().strftime('%d.%m.%Y %H:%M')}  \n"
        f"**Auslöser:** `{article.trigger_source}` | **Artikel-Status:** `{article.status}`  \n"
        f"**Basisartikel:** {article_url}  \n"
        f"**Ordner:** `{base_dir}`  \n"
        f"**KI-Modus:** `{article.ai_mode}` (`{channel_privacy}`) | **Video-Visuals:** `{article.video_visual_mode}`  \n"
        f"**Kanäle:** {', '.join(requested)}{prompt_note}\n"
        f"**Scaffolds & Stimmprobe:** `{cfg.content_scaffolds_nc_path}/` & `{cfg.voice_sample_nc_path}/`\n\n"
        f"## Enthaltene Deliverables\n\n"
        f"| Kanal | Dateien | Modell / Audio |\n"
        f"|---|---|---|\n"
        + "\n".join(overview_rows)
        + "\n\n## Nächste Schritte (Human-in-the-Loop)\n"
        f"1. **Fachliche & HWG-Prüfung:** Texte, Grafiken und ggf. `short_video.mp4` kurz gegenprüfen.\n"
        f"2. **Team-Schulung freigeben:** Setze bei `mitarbeiter_schulung_skript.md` bzw. `mitarbeiter_schulung_folien.pptx` den Nextcloud-Tag **`Freigegeben`** → automatische Übernahme ins Riesinger-Handbuch & ins Qdrant-Wissensgedächtnis.\n"
        f"3. **Eigene Stimme nutzen:** Lege deine 25-Sekunden-Aufnahme (Text unter `{cfg.voice_sample_nc_path}/BITTE_LESEN_Aufnahmetext.md`) als `{cfg.voice_sample_nc_path}/sebastian_stimme.wav` ab — ab dem nächsten Content-Paket nutzt jedes Short automatisch deine geklonte Stimme.\n"
    )
    overview_path = f"{base_dir}/00_Uebersicht_und_Freigabe.md"
    await nc.upload_markdown(overview_path, overview_md)
    all_files.insert(0, overview_path)

    return {
        "base_dir": base_dir,
        "nc_web_url": base_web_url,
        "overview_path": overview_path,
        "channels": requested,
        "completed_channels": completed_channels,
        "total_channels": len(requested),
        "current_step": "Abgeschlossen",
        "ai_mode": article.ai_mode,
        "video_visual_mode": article.video_visual_mode,
        "custom_prompt": custom_prompt,
        "instagram": ig_out,
        "facebook": fb_out,
        "google": gbp_out,
        "short_video": short_out,
        "staff_training": tr_out,
        "deliverables": deliverables,
        "models": models,
        "file_count": len(all_files),
    }


async def run_content_pack_job(job: JobRecord, raw_params: dict[str, Any] | None = None) -> None:
    """Async background job wrapper around generate_content_pack_for_article."""
    job.status = "running"
    save_job(job)
    params = raw_params or job.params
    try:
        article = NewsArticleInput.model_validate(params)
        result = await generate_content_pack_for_article(article, job=job)
        job.status = "completed"
        job.result = result
        append_log(job, f"Fertig! {result['file_count']} Dateien abgelegt unter {result['base_dir']}")
    except Exception as exc:
        logger.exception("Content pack job failed")
        job.status = "failed"
        job.error = str(exc)
        append_log(job, f"FEHLER: {exc}")
