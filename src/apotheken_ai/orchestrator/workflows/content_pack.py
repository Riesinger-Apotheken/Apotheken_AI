from __future__ import annotations

import datetime as dt
import logging
from pathlib import Path
from typing import Any

import yaml

from apotheken_ai.clients.pool import get_router, get_staff_nc
from apotheken_ai.config import get_settings
from apotheken_ai.mcp_servers.mcp_nextcloud import slugify
from apotheken_ai.orchestrator.jobs import JobRecord, append_log, save_job
from apotheken_ai.orchestrator.workflows.common import chat_validated_json
from apotheken_ai.orchestrator.workflows.content_pack_schemas import (
    FacebookPackSpec,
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
    """Generate deterministic scaffolds + AI-optimized Instagram, Facebook, Short Video, and Training Pack."""
    cfg = get_settings()
    router = get_router()
    nc = get_staff_nc()
    from apotheken_ai.mcp_servers.mcp_content_studio import (
        ensure_content_scaffolds_impl,
        render_facebook_post_impl,
        render_instagram_carousel_impl,
        render_short_video_impl,
        render_staff_training_pack_impl,
    )
    prompts = _load_scaffold_prompts()
    compliance = str(prompts.get("compliance_rules") or "")

    article_url = article.article_url or f"https://riesinger24.de/news/{article.slug}"
    if not article.article_url:
        article = article.model_copy(update={"article_url": article_url})

    date_prefix = dt.date.today().isoformat()
    clean_slug = slugify(article.slug or article.title)
    base_dir = f"{cfg.content_packs_nc_dir.strip('/')}/{date_prefix}_{clean_slug}"
    context_block = _article_context_block(article)

    def _log(msg: str) -> None:
        if job is not None:
            append_log(job, msg)
        else:
            logger.info("content_pack[%s]: %s", clean_slug, msg)

    await ensure_content_scaffolds_impl(force=False)
    _log(f"Erstelle Content-Paket in Nextcloud: {base_dir}")

    async def _gen_channel(channel: str, schema: type, fallback_fn, max_tokens: int):
        ch_cfg = prompts.get(channel) or {}
        sys_prompt = f"{ch_cfg.get('system_prompt', '').strip()}\n\n{compliance}".strip()
        usr_prompt = str(ch_cfg.get("user_template") or "{article_context}").format(
            article_context=context_block,
            article_url=article_url,
        )
        try:
            spec, reply = await chat_validated_json(
                router,
                messages=[
                    {"role": "system", "content": sys_prompt},
                    {"role": "user", "content": usr_prompt},
                ],
                schema=schema,
                privacy="local_only",
                prefer_frontier=False,
                fast=True,
                enable_thinking=False,
                temperature=0.25,
                max_tokens=max_tokens,
            )
            return spec, reply.get("model", "local")
        except Exception as exc:
            logger.warning("Channel '%s' LLM generation fell back to deterministic scaffold: %s", channel, exc)
            return fallback_fn(article), "deterministic-fallback"

    _log("1/4 Erzeuge Instagram-Karussell-Spezifikation (lokales LLM)...")
    ig_spec, ig_model = await _gen_channel("instagram", InstagramPackSpec, _fallback_instagram, 1400)
    _log(f"Rendere Instagram-Karussell ({len(ig_spec.slides)} Slides, Modell: {ig_model})...")
    ig_out = await render_instagram_carousel_impl(article, ig_spec, target_dir=base_dir)

    _log("2/4 Erzeuge Facebook-Post-Spezifikation (lokales LLM)...")
    fb_spec, fb_model = await _gen_channel("facebook", FacebookPackSpec, _fallback_facebook, 1000)
    _log(f"Rendere Facebook-Linkkarte & Text (Modell: {fb_model})...")
    fb_out = await render_facebook_post_impl(article, fb_spec, target_dir=base_dir)

    _log("3/4 Erzeuge Short-Video-Skript (lokales LLM)...")
    short_spec, short_model = await _gen_channel("short_video", ShortVideoSpec, _fallback_short, 1400)
    _log(f"Rendere Hochformat-Short inkl. TTS & Untertitel (Modell: {short_model})...")
    short_out = await render_short_video_impl(article, short_spec, target_dir=base_dir)

    _log("4/4 Erzeuge internes Team-Schulungsskript (lokales LLM)...")
    tr_spec, tr_model = await _gen_channel("staff_training", StaffTrainingScriptSpec, _fallback_training, 3600)
    _log(f"Rendere Schulungsskript (.md), Handout (.docx) & Folien (.pptx) (Modell: {tr_model})...")
    tr_out = await render_staff_training_pack_impl(article, tr_spec, target_dir=base_dir)

    overview_md = (
        f"# Content-Paket: {article.title}\n\n"
        f"**Erstellt am:** {dt.datetime.now().strftime('%d.%m.%Y %H:%M')}  \n"
        f"**Auslöser:** `{article.trigger_source}` | **Artikel-Status:** `{article.status}`  \n"
        f"**Basisartikel:** {article_url}  \n"
        f"**Ordner:** `{base_dir}`  \n"
        f"**Scaffolds & Stimmprobe:** `{cfg.content_scaffolds_nc_path}/` & `{cfg.voice_sample_nc_path}/`\n\n"
        f"## Enthaltene Deliverables\n\n"
        f"| Kanal | Dateien | Modell / Audio |\n"
        f"|---|---|---|\n"
        f"| **Instagram (1080×1350)** | {', '.join(f'`{f}`' for f in ig_out['slides'])} + `instagram_post.md` | `{ig_model}` |\n"
        f"| **Facebook (1200×630)** | `facebook_card.png` + `facebook_post.md` | `{fb_model}` |\n"
        f"| **Short-Video (1080×1920)** | `short_video.mp4` ({short_out['duration_seconds']} s) + `short_voiceover.wav` + `short_subtitles.srt` + `short_skript.md` | `{short_model}` / `{short_out['tts_model']}` (`{short_out['voice_mode']}`) |\n"
        f"| **Mitarbeiterschulung** | `mitarbeiter_schulung_skript.md` + `mitarbeiter_schulung_handout.docx` + `mitarbeiter_schulung_folien.pptx` | `{tr_model}` |\n\n"
        f"## Nächste Schritte (Human-in-the-Loop)\n"
        f"1. **Fachliche & HWG-Prüfung:** Texte, Grafiken und `short_video.mp4` kurz gegenprüfen.\n"
        f"2. **Team-Schulung freigeben:** Setze bei `mitarbeiter_schulung_skript.md` bzw. `mitarbeiter_schulung_folien.pptx` den Nextcloud-Tag **`Freigegeben`** → automatische Übernahme ins Riesinger-Handbuch & ins Qdrant-Wissensgedächtnis.\n"
        f"3. **Eigene Stimme nutzen:** Lege deine 25-Sekunden-Aufnahme (Text unter `{cfg.voice_sample_nc_path}/BITTE_LESEN_Aufnahmetext.md`) als `{cfg.voice_sample_nc_path}/sebastian_stimme.wav` ab — ab dem nächsten Content-Paket nutzt jedes Short automatisch deine geklonte Stimme.\n"
    )
    overview_path = f"{base_dir}/00_Uebersicht_und_Freigabe.md"
    await nc.upload_markdown(overview_path, overview_md)

    all_files = [overview_path, *ig_out["files"], *fb_out["files"], *short_out["files"], *tr_out["files"]]
    return {
        "base_dir": base_dir,
        "overview_path": overview_path,
        "instagram": ig_out,
        "facebook": fb_out,
        "short_video": short_out,
        "staff_training": tr_out,
        "models": {
            "instagram": ig_model,
            "facebook": fb_model,
            "short_video": short_model,
            "staff_training": tr_model,
            "tts": short_out["tts_model"],
        },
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
