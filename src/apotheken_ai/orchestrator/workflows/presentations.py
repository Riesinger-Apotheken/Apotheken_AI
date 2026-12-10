from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
from typing import Any

from apotheken_ai.clients.pool import get_router
from apotheken_ai.clients.research import gather_topic_sources
from apotheken_ai.mcp_servers.mcp_brain_rag import brain_query_impl
from apotheken_ai.mcp_servers.mcp_nextcloud import slugify
from apotheken_ai.mcp_servers.mcp_presentations import build_presentation_deck_impl
from apotheken_ai.orchestrator.jobs import JobRecord, append_log, save_job
from apotheken_ai.orchestrator.workflows.common import (
    chat_validated_json,
    load_applicable_domain_rules,
    resolve_agent_privacy,
)
from apotheken_ai.orchestrator.workflows.schemas import PresentationDeckDraft
from apotheken_ai.privacy import redact_accidental_pii

logger = logging.getLogger(__name__)


async def run_presentation_job(job: JobRecord) -> None:
    """Two-pass Slide Architect + Clinical Reviewer presentation pipeline with Pydantic validation."""
    job.status = "running"
    save_job(job)

    topic = job.params["topic"]
    audience = job.params.get("audience", "Apotheker, PTA & PKA")
    slide_count = int(job.params.get("slide_count", 7))
    extra_notes = job.params.get("extra_notes", "")

    agent, privacy, prefer_frontier = resolve_agent_privacy(
        "deep_research_presenter", job.params.get("privacy")
    )
    router = get_router()

    try:
        append_log(job, f"Starte multimodale Recherche zu: {topic}")
        safe_topic = redact_accidental_pii(topic) if privacy == "public_ok" else topic
        safe_extra_notes = redact_accidental_pii(extra_notes) if privacy == "public_ok" else extra_notes

        rag_coro = brain_query_impl(question=topic, user_roles=["Apotheker", "PTA", "PKA"], top_k=6)
        if privacy == "public_ok":
            short_kw = " ".join(
                w for w in safe_topic.replace(":", " ").replace("–", " ").split() if len(w) > 3
            )[:90]
            sources, grounded, rag_hits = await asyncio.gather(
                gather_topic_sources(short_kw),
                router.gemini_grounded_research(safe_topic, privacy=privacy),
                rag_coro,
            )
        else:
            sources = []
            grounded = {"grounded": False, "model": "", "text": "", "sources": []}
            rag_hits = await rag_coro

        if grounded.get("grounded"):
            append_log(
                job,
                f"Google Search Grounding aktiv ({grounded['model']}, {len(grounded['sources'])} Quellen).",
            )
        else:
            append_log(
                job,
                f"Literaturrecherche abgeschlossen ({len(sources)} EuropePMC/Wikipedia-Treffer; KI-Wissen aktiv).",
            )
        append_log(job, f"{len(rag_hits)} interne Nextcloud-Kontexttreffer geladen.")

        ext_parts = []
        if grounded.get("text"):
            ext_parts.append(f"### Google Search Grounding:\n{grounded['text'][:3500]}")
        for s in sources:
            ext_parts.append(f"- [{s.source_type}] **{s.title}** ({s.url})\n  {s.snippet}")
        ext_ctx = "\n\n".join(ext_parts) or "Aktuelle deutsche ABDA-/BAK-Standards & Leitlinien anwenden."

        int_ctx = "\n\n".join(
            f"- [{h['nc_path']}]: {redact_accidental_pii(h['excerpt'][:550]) if privacy == 'public_ok' else h['excerpt'][:550]}"
            for h in rag_hits
        ) or "Keine spezifischen internen Dokumente vorhanden."

        domain_rules = load_applicable_domain_rules(f"{safe_topic}\n{safe_extra_notes}")
        domain_block = f"\n{domain_rules}\n" if domain_rules else ""

        author_prompt = (
            f"Erstelle eine praxisnahe, fachlich hochpräzise Schulungspräsentation auf Deutsch für die Riesinger Apotheken.\n"
            f"Thema: {safe_topic}\n"
            f"Zielgruppe: {audience}\n"
            f"Anzahl Inhaltsfolien (ohne Titelfolie): {slide_count}\n"
            f"Zusatzhinweise: {safe_extra_notes or 'Keine'}\n\n"
            f"EXTERNE QUELLEN:\n{ext_ctx}\n\n"
            f"INTERNES APOTHEKENWISSEN:\n{int_ctx}\n\n"
            f"GESTALTUNGSREGELN (STRIKT EINHALTEN):\n"
            f"1. Nutze vielfältige visuelle Layouts statt reiner Textwände — verwende im Deck mindestens "
            f"'hero_cards', 'process_steps', 'table', 'callout_bullets', 'two_column' und am Ende 'takeaway'.\n"
            f"2. JEDE Folie MUSS konkreten, inhaltsreichen Text haben (niemals leere Folien!).\n"
            f"3. Formuliere Bullets nach dem Muster 'Schlagwort: präzise Kernaussage (max. 14 Wörter)'.\n"
            f"4. Achte strikt auf aktuelle deutsche pharmazeutische Leitlinien (ABDA/BAK)."
            f"{domain_block}\n\n"
            f"Antworte AUSSCHLIESSLICH mit validem JSON:\n"
            f"{{\n"
            f'  "title": "Präsentationstitel",\n'
            f'  "subtitle": "Untertitel mit Zielgruppe",\n'
            f'  "executive_summary": "Kurzzusammenfassung (3-5 Sätze)",\n'
            f'  "slides": [\n'
            f'    {{\n'
            f'      "layout": "callout_bullets | hero_cards | process_steps | table | two_column | takeaway",\n'
            f'      "category_tag": "Kurzer Themen-Tag",\n'
            f'      "title": "Aussagekräftiger Folientitel",\n'
            f'      "subtitle": "Einordnender Untertitel",\n'
            f'      "bullets": ["Schlagwort: Inhalt", "..."],\n'
            f'      "callout_title": "Für callout_bullets: Sidebar-Titel",\n'
            f'      "callout_bullets": ["Praxis-Tipp 1", "Praxis-Tipp 2"],\n'
            f'      "cards": [{{"badge": "01", "title": "Kartentitel", "body": "2-3 prägnante Sätze"}}],\n'
            f'      "table_headers": ["Spalte 1", "Spalte 2", "Spalte 3"],\n'
            f'      "table_rows": [["Wert 1", "Wert 2", "Wert 3"]],\n'
            f'      "left_title": "Bei two_column: Links",\n'
            f'      "left_bullets": [],\n'
            f'      "right_title": "Bei two_column: Rechts",\n'
            f'      "right_bullets": [],\n'
            f'      "speaker_notes": "Ausführliche Moderations- und Fachnotizen (4-6 Sätze)."\n'
            f"    }}\n"
            f"  ]\n"
            f"}}"
        )

        append_log(job, "Pass 1: Entwerfe strukturierte Folien...")
        draft_model, draft_reply = await chat_validated_json(
            router,
            messages=[
                {
                    "role": "system",
                    "content": agent.system_prompt if agent else "Du bist Apotheken-Fortbildungsexperte.",
                },
                {"role": "user", "content": author_prompt},
            ],
            schema=PresentationDeckDraft,
            privacy=privacy,
            prefer_frontier=prefer_frontier,
            temperature=0.25,
            max_tokens=6144,
            fallback_meta={"title": safe_topic, "subtitle": audience},
        )

        append_log(job, f"Pass 2: Fachliche & didaktische Qualitätsprüfung ({draft_reply['model']})...")
        critic_prompt = (
            f"Prüfe folgenden Präsentationsentwurf zum Thema '{safe_topic}' als leitender Apotheker & BAK-Fortbildungsprüfer.\n"
            f"Korrigiere konsequent ALLE fachlichen & sprachlichen Fehler:\n"
            f"- Reines, natürliches Deutsch ohne unnötige Anglizismen (z. B. 'PKV' statt 'PKW').\n"
            f"{domain_block}"
            f"- Stelle sicher, dass KEINE Folie leer ist und die passenden Felder gefüllt sind: "
            f"'process_steps' -> 'bullets', 'two_column' -> 'left_bullets'/'right_bullets', "
            f"'table' -> 'table_headers'/'table_rows', 'hero_cards' -> 'cards', 'takeaway' -> 'bullets'.\n\n"
            f"ENTWURF JSON:\n{json.dumps(draft_model.model_dump(), ensure_ascii=False)}\n\n"
            f'Gib das vollständige JSON-Objekt {{"title": "...", "subtitle": "...", "executive_summary": "...", "slides": [...]}} zurück.'
        )
        deck_model, final_reply = await chat_validated_json(
            router,
            messages=[
                {
                    "role": "system",
                    "content": "Du bist ein strenger pharmazeutischer Fachprüfer für deutsche Apotheken-Fortbildungen.",
                },
                {"role": "user", "content": critic_prompt},
            ],
            schema=PresentationDeckDraft,
            privacy=privacy,
            prefer_frontier=prefer_frontier,
            temperature=0.15,
            max_tokens=6144,
            fallback_meta={
                "title": draft_model.title or safe_topic,
                "subtitle": draft_model.subtitle or audience,
                "executive_summary": draft_model.executive_summary,
            },
        )

        grounding_links = "\n".join(
            f"- [{s.get('title') or s['url']}]({s['url']})" for s in grounded.get("sources", [])
        )
        sources_md = (
            f"# Quellen & Briefing: {deck_model.title}\n\n"
            f"**Zielgruppe:** {audience}  \n"
            f"**Erstellt durch:** {final_reply['provider']} (`{final_reply['model']}`, Two-Pass QA)  \n"
            f"**Datum:** {dt.date.today().isoformat()}\n\n"
            f"## Zusammenfassung\n{deck_model.executive_summary}\n\n"
            f"## Externe Recherche-Quellen\n{ext_ctx}\n"
            + (f"\n### Verifizierte Web-Links\n{grounding_links}\n" if grounding_links else "")
            + f"\n## Verknüpftes internes Apothekenwissen\n{int_ctx}\n"
        )

        slides_payload = [s.model_dump() for s in deck_model.slides]
        append_log(job, f"Rendere Executive-PowerPoint ({len(slides_payload) + 1} Folien)...")
        out = await build_presentation_deck_impl(
            topic_slug=slugify(topic),
            title=deck_model.title or topic,
            subtitle=deck_model.subtitle or audience,
            slides=slides_payload,
            sources_markdown=sources_md,
        )
        job.status = "completed"
        job.result = {
            **out,
            "provider": final_reply["provider"],
            "model": final_reply["model"],
        }
        append_log(job, f"Fertig! Abgelegt unter: {out['pptx_path']}")
    except Exception as exc:
        logger.exception("Presentation job failed")
        job.status = "failed"
        job.error = str(exc)
        append_log(job, f"FEHLER: {exc}")
