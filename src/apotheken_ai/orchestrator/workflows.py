from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import re
import time
from pathlib import PurePosixPath
from typing import Any

from apotheken_ai.clients.model_router import ModelRouter, extract_json_block
from apotheken_ai.privacy import (
    mine_names_from_raw_text,
    redact_accidental_pii,
    scrub_hr_value_for_cloud,
)
from apotheken_ai.clients.nextcloud import NextcloudClient
from apotheken_ai.clients.research import gather_topic_sources
from apotheken_ai.mcp_servers.mcp_admin_docs import (
    create_din5008_docx_impl,
    create_hr_arbeitsvertrag_impl,
    create_hr_arbeitszeugnis_impl,
    create_hr_stellenbeschreibung_impl,
)
from apotheken_ai.mcp_servers.mcp_brain_rag import brain_ingest_path_impl, brain_query_impl
from apotheken_ai.mcp_servers.mcp_nextcloud import (
    nc_log_missing_knowledge_impl,
    nc_promote_sop_to_handbook_impl,
    nc_write_staged_sop_impl,
    slugify,
)
from apotheken_ai.mcp_servers.mcp_presentations import build_presentation_deck_impl
from apotheken_ai.orchestrator.jobs import JobRecord, append_log, save_job
from apotheken_ai.orchestrator.registry import AgentDefinition, get_agent, list_agents
from apotheken_ai.templates.corporate_docx import apply_local_pii_placeholders, get_branch
from apotheken_ai.templates.master_pptx import ensure_master_template

logger = logging.getLogger(__name__)


def _resolve_agent_privacy(
    agent_id: str, requested_privacy: str | None = None
) -> tuple[AgentDefinition | None, str, bool]:
    """Fail closed to local_only unless the registered agent explicitly allows public_ok."""
    agent = get_agent(agent_id)
    if agent is None:
        return None, "local_only", False
    if agent.privacy != "public_ok" or requested_privacy == "local_only":
        return agent, "local_only", False
    return agent, "public_ok", bool(agent.prefer_frontier)


async def _chat_json(
    router: ModelRouter,
    messages: list[dict[str, Any]],
    privacy: str,
    prefer_frontier: bool,
    temperature: float = 0.2,
    max_tokens: int = 4096,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Call router.chat and parse JSON, performing 1 automatic syntax-repair call if malformed."""
    reply = await router.chat(
        messages=messages,
        privacy=privacy,
        prefer_frontier=prefer_frontier,
        temperature=temperature,
        max_tokens=max_tokens,
        response_format_json=True,
    )
    try:
        return extract_json_block(reply["text"]), reply
    except json.JSONDecodeError as err:
        logger.warning("JSON parse failed (%s); attempting 1 auto-repair pass.", err)
        repair_reply = await router.chat(
            messages=[
                {
                    "role": "system",
                    "content": "Du bist ein JSON-Syntax-Reparaturwerkzeug. Gib ausschließlich ein einziges valides JSON-Objekt zurück, ohne Markdown oder Kommentare.",
                },
                {
                    "role": "user",
                    "content": (
                        f"Das folgende JSON hat einen Syntaxfehler ({err}). "
                        f"Repariere es inhaltlich unverändert zu gültigem JSON:\n\n{reply['text'][:18000]}"
                    ),
                },
            ],
            privacy=privacy,
            prefer_frontier=prefer_frontier,
            temperature=0.0,
            max_tokens=max_tokens,
            response_format_json=True,
        )
        return extract_json_block(repair_reply["text"]), repair_reply


async def bootstrap_nextcloud_brain(force_master: bool = False) -> dict[str, Any]:
    """Seed branded Master PPTX template and initial onboarding hub pages."""
    nc = NextcloudClient()
    master_path = await ensure_master_template(nc, force=force_master)

    onboarding_pages = {
        "KI-Workspace/10_Riesinger-Handbuch/00_Start-Hier-Onboarding/Willkommen-Ueberblick.md": (
            "# Willkommen bei den Riesinger Apotheken\n\n"
            "Schön, dass du im Team bist! Dieses Handbuch wächst automatisch mit jedem neuen Prozess.\n\n"
            "## Unsere 5 Standorte\n"
            "- Martinus-Apotheke (Wertingen)\n"
            "- Cosmas-Apotheke (Dillingen)\n"
            "- Rathaus-Apotheke (Meitingen)\n"
            "- Apotheke Buttenwiesen\n"
            "- Stadtapotheke Gundelfingen\n\n"
            "## Deine nächsten Schritte\n"
            "1. Öffne deinen Rollen-Leitfaden (`Track-Apotheker.md`, `Track-PTA.md` oder `Track-PKA.md`).\n"
            "2. Lies `KI-Assistenten-Anleitung.md`, um das Nextcloud KI-Gehirn richtig zu nutzen.\n"
        ),
        "KI-Workspace/10_Riesinger-Handbuch/00_Start-Hier-Onboarding/Track-Apotheker.md": (
            "# Onboarding-Track: Apotheker:innen\n\n"
            "## Woche 1 — Orientierung & Kernsysteme\n"
            "- [ ] ADG S3000 Kasse, Rezeptprüfung & Telematikinfrastruktur (E-Rezept)\n"
            "- [ ] Nextcloud QMS-Ordner (`QMS_Fortbildungen`) & `Riesinger-Handbuch`\n"
            "- [ ] BTM-Dokumentation und Rezepturplausibilität\n\n"
            "## Monat 1 — Pharmazeutische Dienstleistungen (pDL) & Verantwortung\n"
            "- [ ] pDL-Abläufe (Blutdruck, Medikationsanalyse) in `pDL_Informationen`\n"
            "- [ ] Retax-Prävention & Einspruchsworkflow (`QMS-Retaxen`)\n"
        ),
        "KI-Workspace/10_Riesinger-Handbuch/00_Start-Hier-Onboarding/Track-PTA.md": (
            "# Onboarding-Track: PTA\n\n"
            "## Woche 1 — HV-Tisch & Labor-Grundlagen\n"
            "- [ ] HV-Beratungsstandards, E-Rezept-Sonderfälle & Lieferengpässe\n"
            "- [ ] Rezepturberechnung & Dokumentation (`2026_QMS_Rezepturberechnung`)\n"
            "- [ ] Kühlketten- und Lagerregeln\n\n"
            "## Monat 1 — Spezialgebiete & pDL-Assistenz\n"
            "- [ ] Blutdruckmessung & Inhalationsberatung vorbereiten\n"
            "- [ ] Direktbestellungen & Retourenregeln (`Bestellungen`)\n"
        ),
        "KI-Workspace/10_Riesinger-Handbuch/00_Start-Hier-Onboarding/Track-PKA.md": (
            "# Onboarding-Track: PKA\n\n"
            "## Woche 1 — Warenwirtschaft & Bestellwesen\n"
            "- [ ] Wareneingang, Verfalldatenprüfung & Kühlware sofort sichern\n"
            "- [ ] Direktbestellungen & Lieferantenkontakte (`Bestellungen`)\n"
            "- [ ] Pflegehilfsmittel-Vorgehensweise (`PHM-Vorgehensweise`)\n\n"
            "## Monat 1 — Organisation & Reklamation\n"
            "- [ ] Retourenbelege & Lieferantenreklamationen\n"
            "- [ ] Unterstützung beim Termin- und Bestellmanagement\n"
        ),
        "KI-Workspace/10_Riesinger-Handbuch/00_Start-Hier-Onboarding/KI-Assistenten-Anleitung.md": (
            "# Anleitung: Unser KI-Ökosystem in Nextcloud\n\n"
            "## So nutzt du die KI-Ordner richtig\n"
            "- **`00_KI-Inbox/`**: Wirf hier grobe Stichpunkte, Sprachnotizen oder Themenwünsche hinein — "
            "die Agenten verarbeiten sie automatisch.\n"
            "- **`01_KI-Review-Staging/`**: Hier landen alle fertigen Präsentationen (`.pptx`), "
            "SOP-Entwürfe (`.md`) und Verwaltungsdokumente (`.docx` für EuroOffice) zur Prüfung.\n"
            "- **`10_Riesinger-Handbuch/`**: Geprüfte, freigegebene Abläufe für das gesamte Team.\n\n"
            "> **Datenschutz:** Lohn-, Personal- und Vertragsdaten (`Apothekenverwaltung` & `KI-Verwaltung`) "
            "sind technisch komplett vom Mitarbeiter-KI-Bereich getrennt.\n"
        ),
    }

    written: list[str] = []
    for path, content in onboarding_pages.items():
        if not await nc.exists(path):
            await nc.upload_markdown(path, content)
            written.append(path)
        fname = PurePosixPath(path).name
        for coll_path in (
            f"Riesinger-Handbuch/{fname}",
            f".Collectives/Riesinger-Handbuch/00_Start-Hier-Onboarding/{fname}",
        ):
            if not await nc.exists(coll_path):
                try:
                    await nc.upload_markdown(coll_path, content)
                except Exception:
                    pass

    return {"master_template": master_path, "onboarding_pages_created": written}


async def run_presentation_job(job: JobRecord) -> None:
    """Two-pass Gemini Slide Architect + BAK Clinical Reviewer presentation pipeline."""
    job.status = "running"
    save_job(job)

    topic = job.params["topic"]
    audience = job.params.get("audience", "Apotheker, PTA & PKA")
    slide_count = int(job.params.get("slide_count", 7))
    extra_notes = job.params.get("extra_notes", "")

    agent, privacy, prefer_frontier = _resolve_agent_privacy(
        "deep_research_presenter", job.params.get("privacy")
    )
    router = ModelRouter()

    try:
        append_log(job, f"Starte multimodale Recherche zu: {topic}")
        safe_topic = redact_accidental_pii(topic) if privacy == "public_ok" else topic
        safe_extra_notes = redact_accidental_pii(extra_notes) if privacy == "public_ok" else extra_notes

        if privacy == "public_ok":
            short_kw = " ".join(
                w for w in safe_topic.replace(":", " ").replace("–", " ").split() if len(w) > 3
            )[:90]
            sources = await gather_topic_sources(short_kw)
            grounded = await router.gemini_grounded_research(safe_topic, privacy=privacy)
        else:
            sources = []
            grounded = {"grounded": False, "model": "", "text": "", "sources": []}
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

        rag_hits = await brain_query_impl(
            question=topic, user_roles=["Apotheker", "PTA", "PKA"], top_k=6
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
            f"   'hero_cards', 'process_steps', 'table', 'callout_bullets', 'two_column' und am Ende 'takeaway'.\n"
            f"2. JEDE Folie MUSS konkreten, inhaltsreichen Text haben (niemals leere Folien!).\n"
            f"3. Formuliere Bullets nach dem Muster 'Schlagwort: präzise Kernaussage (max. 14 Wörter)'.\n"
            f"4. Achte strikt auf deutsche pharmazeutische Vorgaben (z. B. bei pDL Blutdruck: 3 Messungen im "
            f"   Abstand von 1-2 Min., Mittelwert aus 2. und 3. Messung; Durchführung durch Apotheker UND PTA; "
            f"   Ergebnis-Übergabe an Patient/Arzt, NICHT an KV).\n\n"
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

        append_log(job, "Pass 1: Entwerfe strukturierte Folien mit Gemini...")
        draft_json, draft_reply = await _chat_json(
            router,
            messages=[
                {
                    "role": "system",
                    "content": agent.system_prompt if agent else "Du bist Apotheken-Fortbildungsexperte.",
                },
                {"role": "user", "content": author_prompt},
            ],
            privacy=privacy,
            prefer_frontier=prefer_frontier,
            temperature=0.25,
            max_tokens=6144,
        )

        # Pass 2: Clinical & Didactic QA Reviewer
        append_log(job, f"Pass 2: Fachliche & didaktische Qualitätsprüfung ({draft_reply['model']})...")
        critic_prompt = (
            f"Prüfe folgenden Präsentationsentwurf zum Thema '{topic}' als leitender Apotheker & BAK-Fortbildungsprüfer.\n"
            f"Korrigiere konsequent ALLE fachlichen & sprachlichen Fehler:\n"
            f"- 3 Blutdruckmessungen im Abstand von 1–2 Min., Mittelwert aus 2. und 3. Messung.\n"
            f"- Durchführung durch Apotheker UND geschulte PTA; Abrechnung über Nacht- und Notdienstfonds (NNF) mittels Sonderbeleg (NICHT KV, NICHT NRF).\n"
            f"- Reines, natürliches Deutsch ohne Anglizismen (z. B. 'PKV' statt 'PKW', 'Blutdruck' statt 'Blood-Pressure').\n"
            f"- Stelle sicher, dass KEINE Folie leer ist und die passenden Felder gefüllt sind: "
            f"  'process_steps' -> 'bullets', 'two_column' -> 'left_bullets'/'right_bullets', "
            f"  'table' -> 'table_headers'/'table_rows', 'hero_cards' -> 'cards', 'takeaway' -> 'bullets'.\n\n"
            f"ENTWURF JSON:\n{json.dumps(draft_json, ensure_ascii=False)}\n\n"
            f'Gib das vollständige JSON-Objekt {{"title": "...", "subtitle": "...", "executive_summary": "...", "slides": [...]}} zurück (keine bloße Liste).'
        )
        deck_json, final_reply = await _chat_json(
            router,
            messages=[
                {
                    "role": "system",
                    "content": "Du bist ein strenger pharmazeutischer Fachprüfer für deutsche Apotheken-Fortbildungen.",
                },
                {"role": "user", "content": critic_prompt},
            ],
            privacy=privacy,
            prefer_frontier=prefer_frontier,
            temperature=0.15,
            max_tokens=6144,
        )
        if isinstance(deck_json, list):
            base_meta = draft_json if isinstance(draft_json, dict) else {}
            deck_json = {
                "title": base_meta.get("title") or topic,
                "subtitle": base_meta.get("subtitle") or audience,
                "executive_summary": base_meta.get("executive_summary", ""),
                "slides": deck_json,
            }
        slides = deck_json.get("slides", [])
        if not slides:
            raise ValueError("LLM lieferte leeres Folien-Array.")

        grounding_links = "\n".join(
            f"- [{s.get('title') or s['url']}]({s['url']})" for s in grounded.get("sources", [])
        )
        sources_md = (
            f"# Quellen & Briefing: {deck_json.get('title', topic)}\n\n"
            f"**Zielgruppe:** {audience}  \n"
            f"**Erstellt durch:** {final_reply['provider']} (`{final_reply['model']}`, Two-Pass QA)  \n"
            f"**Datum:** {dt.date.today().isoformat()}\n\n"
            f"## Zusammenfassung\n{deck_json.get('executive_summary', '')}\n\n"
            f"## Externe Recherche-Quellen\n{ext_ctx}\n"
            + (f"\n### Verifizierte Web-Links\n{grounding_links}\n" if grounding_links else "")
            + f"\n## Verknüpftes internes Apothekenwissen\n{int_ctx}\n"
        )

        append_log(job, f"Rendere Executive-PowerPoint ({len(slides) + 1} Folien)...")
        out = await build_presentation_deck_impl(
            topic_slug=slugify(topic),
            title=deck_json.get("title", topic),
            subtitle=deck_json.get("subtitle", audience),
            slides=slides,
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


async def run_scribe_job(job: JobRecord, raw_params: dict[str, Any] | None = None) -> None:
    """Two-Pass Author + Senior Pharmacist Math/Logic QA Critic for 3-Speed SOPs."""
    job.status = "running"
    save_job(job)

    params = raw_params if raw_params is not None else job.params
    nc_source_path = params.get("nc_source_path", "")
    raw_text = params.get("raw_text", "")
    title_hint = params.get("title_hint", "")
    category = params.get("category", "hv")
    roles = params.get("roles") or ["Mitarbeiter", "Apotheker", "PTA", "PKA"]

    nc = NextcloudClient()
    router = ModelRouter()
    agent, privacy, prefer_frontier = _resolve_agent_privacy("auto_scribe", params.get("privacy"))

    try:
        source_label = nc_source_path or "Direkte Eingabe"
        if nc_source_path and not raw_text:
            ext = PurePosixPath(nc_source_path).suffix.lower()
            if ext in (".mp3", ".m4a", ".wav", ".ogg", ".webm"):
                append_log(job, f"Transkribiere Sprachnotiz lokal via Whisper: {nc_source_path}")
                audio_bytes = await nc.download_bytes(nc_source_path)
                raw_text = await router.transcribe(audio_bytes, PurePosixPath(nc_source_path).name)
            else:
                append_log(job, f"Lese Quelldokument aus Nextcloud: {nc_source_path}")
                raw_text = await nc.extract_text(nc_source_path, max_chars=24000)

        if not raw_text.strip():
            raise ValueError("Kein Text aus Quelldokument oder Eingabe vorhanden.")

        safe_title_hint = redact_accidental_pii(title_hint) if privacy == "public_ok" else title_hint
        safe_source_text = redact_accidental_pii(raw_text[:18000]) if privacy == "public_ok" else raw_text[:18000]

        author_prompt = (
            f"Verwandle folgenden internen QMS-/Prozess-Text in eine erstklassige, einsteigerfreundliche "
            f"SOP für das Riesinger-Apotheken-Handbuch.\n"
            f"Titel-Hinweis: {safe_title_hint or nc_source_path or 'Neuer Prozess'}\n"
            f"Kategorie: {category}\n"
            f"Zielrollen: {', '.join(roles)}\n\n"
            f"QUELLTEXT:\n{safe_source_text}\n\n"
            f"ANFORDERUNGEN:\n"
            f"1. Bewahre JEDE Zahlen-, Rabatt-, Grenz- und Benennungsregel EXAKT wie im Quelltext "
            f"   (prüfe z. B. genau, wann 100% Rabatt vs. 42 € Abzug gilt: Kassenhöchstbetrag SGB XI = 42 €/Monat -> "
            f"   Warenwert <= 42 € = 100% Auftragsrabatt [0 € Eigenanteil]; Warenwert > 42 € = 42 € Abzug bei Total [Kunde zahlt Differenz]).\n"
            f"2. Ergänze 2–3 konkrete Rechen-/Praxisbeispiele mit echten Euro-Beträgen.\n"
            f"3. Erstelle eine Markdown-Tabelle für häufige Stolperfallen.\n"
            f"4. Erstelle 3 kurze Selbstkontroll-Fragen inkl. Antworten für neue PTA/PKA.\n\n"
            f"Antworte AUSSCHLIESSLICH mit validem JSON:\n"
            f"{{\n"
            f'  "title": "Klarer SOP-Titel",\n'
            f'  "slug": "kurzer-dateiname-ohne-umlaute",\n'
            f'  "roles": ["Mitarbeiter", "PTA", "PKA", "Apotheker"],\n'
            f'  "tldr_checklist": ["Knackiger Checkpunkt 1", "Checkpunkt 2", "Checkpunkt 3", "Checkpunkt 4"],\n'
            f'  "detailed_guide_md": "### Warum machen wir das?\\n...\\n\\n### Schritt-für-Schritt-Ablauf\\n...\\n\\n### Zuständigkeiten & ADG-Verweis\\n...",\n'
            f'  "concrete_examples_md": "- **Beispiel 1 (...):** ...\\n- **Beispiel 2 (...):** ...",\n'
            f'  "pitfalls_table_md": "| Stolperfalle | Auswirkung | Richtige Lösung |\\n|---|---|---|\\n| ... | ... | ... |",\n'
            f'  "onboarding_quiz_md": "1. **Frage:** ... **Antwort:** ...\\n2. **Frage:** ... **Antwort:** ...\\n3. **Frage:** ... **Antwort:** ..."\n'
            f"}}"
        )

        append_log(job, "Pass 1: Erstelle SOP-Entwurf...")
        draft_json, draft_reply = await _chat_json(
            router,
            messages=[
                {"role": "system", "content": agent.system_prompt if agent else "Du bist Auto-Scribe."},
                {"role": "user", "content": author_prompt},
            ],
            privacy=privacy,
            prefer_frontier=prefer_frontier,
            temperature=0.2,
            max_tokens=4096,
        )

        append_log(job, f"Pass 2: Logik- & Rechen-Audit gegen Originaltext ({draft_reply['model']})...")
        qa_prompt = (
            f"Vergleiche den folgenden SOP-Entwurf ZEILE FÜR ZEILE mit dem Original-Quelltext.\n"
            f"Prüfe besonders: Sind Schwellenwerte, < / > Logik, Prozent- vs. Euro-Abzüge, Namensformate "
            f"und alle Praxisbeispiele zu 100% widerspruchsfrei und rechnerisch richtig?\n"
            f"Falls auch nur eine Zahl oder Bedingung verdreht wurde, korrigiere sie im JSON!\n\n"
            f"ORIGINAL-QUELLTEXT:\n{safe_source_text}\n\n"
            f"SOP-ENTWURF JSON:\n{json.dumps(draft_json, ensure_ascii=False)}\n\n"
            f"Gib das geprüfte, korrigierte JSON im exakt gleichen Schema zurück."
        )
        parsed, final_reply = await _chat_json(
            router,
            messages=[
                {
                    "role": "system",
                    "content": "Du bist ein pingeliger Apotheken-QMS-Prüfer. Dein Fokus liegt auf Fehlerfreiheit bei Zahlen, Rabattlogik und Prozessregeln.",
                },
                {"role": "user", "content": qa_prompt},
            ],
            privacy=privacy,
            prefer_frontier=prefer_frontier,
            temperature=0.1,
            max_tokens=4096,
        )

        out = await nc_write_staged_sop_impl(
            slug=parsed.get("slug") or slugify(title_hint or "sop-entwurf"),
            title=parsed.get("title") or title_hint or "Prozess-SOP",
            roles=parsed.get("roles") or roles,
            category=category,
            tldr_checklist=parsed.get("tldr_checklist") or [],
            detailed_guide_md=parsed.get("detailed_guide_md") or "",
            concrete_examples_md=parsed.get("concrete_examples_md") or "",
            pitfalls_table_md=parsed.get("pitfalls_table_md") or "",
            onboarding_quiz_md=parsed.get("onboarding_quiz_md") or "",
            ai_privacy=privacy,
            source_ref=source_label,
        )
        job.status = "completed"
        job.result = {**out, "provider": final_reply["provider"], "model": final_reply["model"]}
        append_log(job, f"SOP-Entwurf gespeichert: {out['staged_path']}")
    except Exception as exc:
        logger.exception("Scribe job failed")
        job.status = "failed"
        job.error = str(exc)
        append_log(job, f"FEHLER: {exc}")


async def run_admin_doc_job(job: JobRecord, raw_params: dict[str, Any] | None = None) -> None:
    """Draft a DIN 5008 pharmacy letter/admin document respecting admin_backoffice privacy ceiling."""
    job.status = "running"
    save_job(job)

    params = raw_params if raw_params is not None else job.params
    doc_type = params.get("doc_type", "retax_einspruch")
    branch_key = params.get("branch", "wertingen")
    instructions = params.get("instructions", "")
    title_hint = params.get("title_hint", "")
    reference_nc_path = params.get("reference_nc_path", "")

    agent, privacy, prefer_frontier = _resolve_agent_privacy(
        "admin_backoffice", params.get("privacy")
    )
    router = ModelRouter()
    nc = NextcloudClient()
    branch = get_branch(branch_key)

    try:
        ref_context = ""
        if reference_nc_path:
            append_log(job, f"Lese Referenzvorlage aus Nextcloud: {reference_nc_path}")
            ref_context = await nc.extract_text(reference_nc_path, max_chars=12000)

        rag_hits = await brain_query_impl(
            question=f"{doc_type} {title_hint} {instructions[:200]}",
            user_roles=["Mitarbeiter", "Apotheker", "Verwaltung"],
            top_k=4,
        )
        if privacy == "public_ok":
            safe_title = redact_accidental_pii(title_hint)
            safe_instr = redact_accidental_pii(instructions)
            safe_ref = redact_accidental_pii(ref_context)
            rag_ctx = "\n".join(
                f"- [{h['nc_path']}]: {redact_accidental_pii(h['excerpt'][:450])}" for h in rag_hits
            )
        else:
            safe_title = title_hint
            safe_instr = instructions
            safe_ref = ref_context
            rag_ctx = "\n".join(
                f"- [{h['nc_path']}]: {h['excerpt'][:450]}" for h in rag_hits
            )

        prompt = (
            f"Erstelle einen rechtssicheren, professionellen deutschen DIN-5008-Geschäftsbrief-Entwurf.\n"
            f"Absender-Filiale: {branch.title}, {branch.street}, {branch.zip_code} {branch.city}\n"
            f"Dokumenttyp: {doc_type}\n"
            f"Titel-Hinweis: {safe_title}\n"
            f"Auftrag / Sachverhalt:\n{safe_instr}\n\n"
            f"INTERNE QMS-REFERENZ:\n{safe_ref or 'Keine'}\n\n"
            f"WEITERE INTERNE HINWEISE:\n{rag_ctx or 'Keine'}\n\n"
            f"FACHLICHE VORGABEN:\n"
            f"- Bei Retax-Einsprüchen: Prüfe die interne QMS-Schwelle (Bearbeitung ab 20 €), "
            f"  argumentiere präzise mit dem Rahmenvertrag nach § 129 SGB V (insb. § 3 / § 6 Heilung formaler Fehler, "
            f"  Unverhältnismäßigkeit von Nullretaxationen) und § 17 Abs. 5 ApBetrO (ärztliche Rücksprache & Dokumentation).\n"
            f"- Verwende klare, höflich-bestimmte Geschäftssprache und markiere fehlende Einzelfalldaten sauber mit [Platzhalter].\n\n"
            f"Antworte AUSSCHLIESSLICH mit validem JSON:\n"
            f"{{\n"
            f'  "subject": "Prägnante Betreffzeile",\n'
            f'  "filename_slug": "kurzer-dateiname",\n'
            f'  "recipient_lines": ["Empfängername / Krankenkasse", "Abteilung", "Straße / Postfach", "PLZ Ort"],\n'
            f'  "meta_fields": {{"Ihr Zeichen": "[Aktenzeichen]", "Rezept-Nr. / Beleg": "[Nr.]", "Datum": "{dt.date.today().strftime("%d.%m.%Y")}"}},\n'
            f'  "salutation": "Sehr geehrte Damen und Herren,",\n'
            f'  "sections": [\n'
            f'    {{"heading": "", "body": "Einleitungsabsatz mit klarem Sachverhalt..."}},\n'
            f'    {{"heading": "Rechtliche und pharmazeutische Würdigung", "body": "..."}},\n'
            f'    {{"heading": "Antrag / Ergebnis", "body": "..."}}\n'
            f"  ],\n"
            f'  "attachments": ["Anlage 1...", "Anlage 2..."]\n'
            f"}}"
        )

        mode_label = "lokal" if privacy == "local_only" else "Cloud"
        append_log(job, f"Pass 1: Erstelle DIN-5008-Entwurf ({mode_label})...")
        sys_p1 = (
            agent.system_prompt
            if agent
            else "Du bist erfahrener Apotheken-Justiziar und Verwaltungsleiter in Deutschland."
        )
        draft_json, draft_reply = await _chat_json(
            router,
            messages=[
                {"role": "system", "content": sys_p1},
                {"role": "user", "content": prompt},
            ],
            privacy=privacy,
            prefer_frontier=prefer_frontier,
            temperature=0.2,
            max_tokens=4096,
        )

        append_log(job, f"Pass 2: Juristische & QMS-Endkontrolle ({draft_reply['model']})...")
        parsed, qa_reply = await _chat_json(
            router,
            messages=[
                {
                    "role": "system",
                    "content": "Du prüfst deutsche Apotheken-Schreiben auf korrekte Normzitate (§ 129 SGB V, Rahmenvertrag, § 17 ApBetrO), QMS-Konformität und professionellen DIN-5008-Stil.",
                },
                {
                    "role": "user",
                    "content": (
                        f"Prüfe und verbessere folgenden Briefentwurf (Sachverhalt: {safe_instr}):\n"
                        f"{json.dumps(draft_json, ensure_ascii=False)}\n"
                        f"Gib das finale JSON im gleichen Schema zurück."
                    ),
                },
            ],
            privacy=privacy,
            prefer_frontier=prefer_frontier,
            temperature=0.1,
            max_tokens=4096,
        )

        out = await create_din5008_docx_impl(
            doc_type=doc_type,
            filename_slug=parsed.get("filename_slug") or slugify(title_hint or doc_type),
            branch_key=branch.key,
            recipient_lines=parsed.get("recipient_lines") or [],
            meta_fields=parsed.get("meta_fields") or {},
            subject=parsed.get("subject") or title_hint or doc_type,
            salutation=parsed.get("salutation") or "Sehr geehrte Damen und Herren,",
            sections=parsed.get("sections") or [],
            attachments=parsed.get("attachments") or [],
        )
        job.status = "completed"
        job.result = {**out, "provider": qa_reply["provider"], "model": qa_reply["model"]}
        append_log(job, f"DIN-5008-Dokument erstellt: {out['docx_path']}")
    except Exception as exc:
        logger.exception("Admin doc job failed")
        job.status = "failed"
        job.error = str(exc)
        append_log(job, f"FEHLER: {exc}")


def _build_pii_map(local_pii: dict[str, Any], branch_key: str, weekly_hours: str) -> tuple[dict[str, str], str, str, str]:
    branch = get_branch(branch_key)
    first_name = (local_pii.get("first_name") or "[Vorname]").strip()
    last_name = (local_pii.get("last_name") or "[Nachname]").strip()
    salutation = (local_pii.get("salutation") or "Frau").strip()
    deputy_name = (local_pii.get("deputy_name") or "[Stellvertretung]").strip()
    full_name = f"{first_name} {last_name}".strip()
    pii_map = {
        "{{VORNAME}}": first_name,
        "{{NACHNAME}}": last_name,
        "{{VOLLER_NAME}}": full_name,
        "{{ANREDE}}": salutation,
        "{{HERR_FRAU}}": salutation or "Herr/Frau",
        "{{GEBURTSDATUM}}": (local_pii.get("birth_date") or "[Geburtsdatum]").strip(),
        "{{ADRESSE}}": (local_pii.get("address") or "[Straße, PLZ Ort]").strip(),
        "{{EINTRITTSDATUM}}": (local_pii.get("start_date") or "[Eintrittsdatum]").strip(),
        "{{AUSTRITTSDATUM}}": (local_pii.get("end_date") or "[Austrittsdatum]").strip(),
        "{{BRUTTOGEHALT}}": (local_pii.get("gross_salary_eur") or "[Bruttogehalt]").strip(),
        "{{WOCHENSTUNDEN}}": str(weekly_hours or "40"),
        "{{STELLVERTRETUNG}}": deputy_name,
        "{{FILIALE_NAME}}": branch.title,
        "{{FILIALE_ADRESSE}}": f"{branch.street}, {branch.zip_code} {branch.city}",
    }
    return pii_map, first_name, last_name, salutation


def _scrub_names(text: str, names: list[str], replacement: str = "{{NAME}}") -> str:
    """Backward-compatible wrapper around morphology-aware German name scrubbing."""
    from apotheken_ai.privacy import scrub_names_morphology_aware

    return scrub_names_morphology_aware(text, names, replacement=replacement)


async def _generate_arbeitsvertrag_doc(
    job: JobRecord,
    router: ModelRouter,
    sys_prompt: str,
    branch_key: str,
    position: str,
    fixed_term: str,
    tariff_mode: str,
    pii_map: dict[str, str],
    first_name: str,
    last_name: str,
    extra_duties_notes: str = "",
    privacy: str = "public_ok",
    prefer_frontier: bool = True,
) -> dict[str, Any]:
    branch = get_branch(branch_key)
    full_name = pii_map["{{VOLLER_NAME}}"]
    append_log(job, "Pass 1: Erstelle anonymisiertes Arbeitsvertrags-Template via Gemini...")
    prompt = (
        f"Erstelle einen vollständigen, professionellen deutschen Arbeitsvertrag für eine Apotheke.\n"
        f"WICHTIG: Verwende AUSSCHLIESSLICH folgende Platzhalter für Personendaten (keine echten Namen erfinden):\n"
        f"Arbeitnehmer: {{{{ANREDE}}}} {{{{VOLLER_NAME}}}}, geb. am {{{{GEBURTSDATUM}}}}, wohnhaft {{{{ADRESSE}}}}\n"
        f"Arbeitgeber: Riesinger Apotheken, {{{{FILIALE_NAME}}}}, {{{{FILIALE_ADRESSE}}}}\n"
        f"Eckdaten:\n"
        f"- Position / Berufsbild: {position}\n"
        f"- Befristung: {fixed_term}\n"
        f"- Eintrittsdatum: {{{{EINTRITTSDATUM}}}}\n"
        f"- Arbeitszeit: {{{{WOCHENSTUNDEN}}}} Stunden/Woche (inkl. möglicher Einsatz in Filialen des Filialverbunds & Notdienstregelung)\n"
        f"- Vergütung: {{{{BRUTTOGEHALT}}}} EUR brutto/Monat ({tariff_mode})\n"
        + (f"- Aufgabenschwerpunkte (anonymisiert): {extra_duties_notes}\n" if extra_duties_notes else "")
        + f"- Besondere Apotheken-Klauseln: Probezeit (6 Monate), § 203 StGB / DSGVO-Schweigepflicht, "
        f"Urlaubsanspruch, Entgeltfortzahlung, Nebentätigkeit, Kündigungsfristen (§ 622 BGB / Tarif), "
        f"Nachweisgesetz, Schlussbestimmungen/Schriftform.\n\n"
        f"Antworte AUSSCHLIESSLICH mit validem JSON:\n"
        f"{{\n"
        f'  "title": "ARBEITSVERTRAG ({position})",\n'
        f'  "employer_block": "Riesinger Apotheken\\n{{{{FILIALE_NAME}}}}\\n{{{{FILIALE_ADRESSE}}}}\\nvertreten durch die Apothekenleitung",\n'
        f'  "employee_block": "{{{{ANREDE}}}} {{{{VOLLER_NAME}}}}\\ngeb. am {{{{GEBURTSDATUM}}}}\\n{{{{ADRESSE}}}}",\n'
        f'  "clauses": [\n'
        f'    {{"heading": "§ 1 Beginn und Art der Tätigkeit", "body": "..."}}\n'
        f"  ]\n"
        f"}}"
    )
    draft_json, draft = await _chat_json(
        router,
        messages=[{"role": "system", "content": sys_prompt}, {"role": "user", "content": prompt}],
        privacy=privacy,
        prefer_frontier=prefer_frontier,
        temperature=0.15,
        max_tokens=6144,
    )

    append_log(job, f"Pass 2: Arbeitsrechtliche Prüfung (NachweisG, § 203 StGB, BGB) via {draft['model']}...")
    final_template, qa = await _chat_json(
        router,
        messages=[
            {
                "role": "system",
                "content": "Du bist Fachanwalt für deutsches Arbeitsrecht mit Schwerpunkt Apothekenrecht.",
            },
            {
                "role": "user",
                "content": (
                    f"Prüfe folgenden anonymisierten Arbeitsvertragsentwurf auf rechtliche Lücken, "
                    f"unwirksame Pauschalklauseln und vollständige Erhaltung aller {{{{PLACEHOLDER}}}}-Tokens:\n"
                    f"{json.dumps(draft_json, ensure_ascii=False)}\n"
                    f"Gib das geprüfte JSON im exakt gleichen Schema zurück."
                ),
            },
        ],
        privacy=privacy,
        prefer_frontier=prefer_frontier,
        temperature=0.1,
        max_tokens=6144,
    )
    hydrated = apply_local_pii_placeholders(final_template, pii_map)
    slug = f"arbeitsvertrag-{slugify(last_name)}-{slugify(first_name)}"
    out = await create_hr_arbeitsvertrag_impl(
        filename_slug=slug,
        branch_key=branch.key,
        title=hydrated.get("title", f"Arbeitsvertrag {position}"),
        employer_block=hydrated.get("employer_block", branch.title),
        employee_block=hydrated.get("employee_block", full_name),
        clauses=hydrated.get("clauses") or [],
        employee_name=full_name,
    )
    return {**out, "provider": qa["provider"], "model": qa["model"], "pii_local_only": True}


async def _generate_arbeitszeugnis_doc(
    job: JobRecord,
    router: ModelRouter,
    sys_prompt: str,
    branch_key: str,
    hr_type: str,
    position: str,
    overall_grade: int,
    key_duties: list[str],
    performance_notes: str,
    pii_map: dict[str, str],
    first_name: str,
    last_name: str,
    salutation: str,
    privacy: str = "public_ok",
    prefer_frontier: bool = True,
) -> dict[str, Any]:
    branch = get_branch(branch_key)
    is_interim = hr_type == "zwischenzeugnis"
    doc_heading = "QUALIFIZIERTES ZWISCHENZEUGNIS" if is_interim else "QUALIFIZIERTES ARBEITSZEUGNIS"
    grade_map = {
        1: "Note 1 (sehr gut) — 'stets zu unserer vollsten Zufriedenheit'",
        2: "Note 2 (gut) — 'stets zu unserer vollen Zufriedenheit'",
        3: "Note 3 (befriedigend) — 'zu unserer vollen Zufriedenheit'",
        4: "Note 4 (ausreichend) — 'zu unserer Zufriedenheit'",
    }
    grade_desc = grade_map.get(overall_grade, grade_map[1])
    duties_str = (
        ", ".join(key_duties)
        if key_duties
        else "Kundenberatung im Handverkauf, Rezeptprüfung, Labor/Rezeptur, Warenwirtschaft"
    )

    append_log(job, f"Pass 1: Entwerfe anonymisiertes {doc_heading} mit authentischer Zeugnissprache...")
    prompt = (
        f"Erstelle ein qualifiziertes deutsches {doc_heading} für eine Apotheke.\n"
        f"WICHTIG: Verwende AUSSCHLIESSLICH diese Platzhalter (keine echten Namen):\n"
        f"- Name: {{{{ANREDE}}}} {{{{VOLLER_NAME}}}} (Nachname: {{{{NACHNAME}}}})\n"
        f"- Grammatikalische Anrede/Pronomen: '{salutation or 'Frau/Herr'}' — schreibe durchgehend natürliche Pronomen passend zu '{salutation or 'Frau/Herr'}' (KEIN 'sie/er' oder 'ihr/sein'!)\n"
        f"- Geburtsdatum: {{{{GEBURTSDATUM}}}}\n"
        f"- Beschäftigungszeitraum: ab {{{{EINTRITTSDATUM}}}}"
        + ("" if is_interim else " bis {{{{AUSTRITTSDATUM}}}}")
        + f"\n- Einsatzort: {{{{FILIALE_NAME}}}}, {{{{FILIALE_ADRESSE}}}}\n"
        f"- Position: {position}\n"
        f"- Hauptaufgaben: {duties_str}\n"
        f"- Leistungs- & Führungsnote: {grade_desc}\n"
        f"- Zusätzliche Schwerpunkte (anonymisiert): {performance_notes or 'Keine'}\n\n"
        f"ZEUGNIS-VORGABEN:\n"
        f"- Keine verbotenen Geheimcodes, wohlwollend und wahrheitsgemäß nach § 109 GewO.\n"
        f"- Klare Struktur: Einleitung mit Werdegang -> Spiegelstriche Aufgabenbereich -> "
        f"  Leistungsbeurteilung (Fachwissen, Arbeitsweise, Belastbarkeit, Arbeitserfolg, Verhalten gegenüber "
        f"  Apothekenleitung, Team und Patienten/Ärzten) -> Gesamtnote -> Schlussformel (Dank, ggf. Bedauern, Zukunftswünsche).\n\n"
        f"Antworte AUSSCHLIESSLICH mit validem JSON:\n"
        f"{{\n"
        f'  "title": "{doc_heading}",\n'
        f'  "intro_paragraph": "...",\n'
        f'  "duties_bullets": ["Aufgabe 1", "Aufgabe 2", "Aufgabe 3", "Aufgabe 4"],\n'
        f'  "evaluation_paragraphs": ["Fachkompetenz & Arbeitsweise...", "Belastbarkeit & Gesamtleistung...", "Verhalten & Zusammenarbeit..."],\n'
        f'  "closing_paragraph": "..."\n'
        f"}}"
    )
    draft_json, draft = await _chat_json(
        router,
        messages=[{"role": "system", "content": sys_prompt}, {"role": "user", "content": prompt}],
        privacy=privacy,
        prefer_frontier=prefer_frontier,
        temperature=0.2,
        max_tokens=4096,
    )

    append_log(job, f"Pass 2: Zeugnissprache- & Notenkonsistenz-Audit ({draft['model']})...")
    final_template, qa = await _chat_json(
        router,
        messages=[
            {
                "role": "system",
                "content": "Du bist Fachprüfer für deutsche Arbeitszeugnisse (§ 109 GewO).",
            },
            {
                "role": "user",
                "content": (
                    f"Prüfe diesen Zeugnis-Entwurf für Gesamtnote '{grade_desc}':\n"
                    f"1. Stimmt jeder Absatz (Leistung, Verhalten, Schlussformel) konsistent zur gewünschten Note?\n"
                    f"2. Sind alle {{{{PLACEHOLDER}}}}-Tokens exakt erhalten?\n"
                    f"3. Gibt es unfreiwillige Abwertungen oder Grammatikfehler?\n\n"
                    f"ENTWURF:\n{json.dumps(draft_json, ensure_ascii=False)}\n"
                    f"Gib das geprüfte JSON im exakt gleichen Schema zurück."
                ),
            },
        ],
        privacy=privacy,
        prefer_frontier=prefer_frontier,
        temperature=0.1,
        max_tokens=4096,
    )
    hydrated = apply_local_pii_placeholders(final_template, pii_map)
    slug = f"{hr_type}-{slugify(last_name)}-{slugify(first_name)}"
    full_name = pii_map["{{VOLLER_NAME}}"]
    out = await create_hr_arbeitszeugnis_impl(
        filename_slug=slug,
        branch_key=branch.key,
        title=hydrated.get("title", doc_heading),
        intro_paragraph=hydrated.get("intro_paragraph", ""),
        duties_bullets=hydrated.get("duties_bullets") or [],
        evaluation_paragraphs=hydrated.get("evaluation_paragraphs") or [],
        closing_paragraph=hydrated.get("closing_paragraph", ""),
        employee_name=full_name,
    )
    return {**out, "provider": qa["provider"], "model": qa["model"], "pii_local_only": True}


async def _generate_stellenbeschreibung_doc(
    job: JobRecord,
    router: ModelRouter,
    sys_prompt: str,
    branch_key: str,
    position: str,
    key_duties: list[str],
    goals_and_profile: str,
    pii_map: dict[str, str],
    first_name: str,
    last_name: str,
    privacy: str = "public_ok",
    prefer_frontier: bool = True,
) -> dict[str, Any]:
    branch = get_branch(branch_key)
    append_log(job, "Pass 1: Strukturiere anonymisierte Stellenbeschreibung via Gemini...")
    prompt = (
        f"Erstelle eine moderne, rechts- und QMS-konforme Stellenbeschreibung für eine deutsche Apotheke.\n"
        f"Verwende für Personendaten AUSSCHLIESSLICH folgende Platzhalter:\n"
        f"- Stelleninhaber/in: {{{{ANREDE}}}} {{{{VOLLER_NAME}}}}\n"
        f"- Stellvertretung: {{{{STELLVERTRETUNG}}}}\n"
        f"- Standort: {{{{FILIALE_NAME}}}}, {{{{FILIALE_ADRESSE}}}}\n"
        f"- Position / Stellenbezeichnung: {position}\n"
        f"- Kernaufgaben (anonymisiert): {json.dumps(key_duties, ensure_ascii=False)}\n"
        f"- Weitere Ziele & Kompetenzprofil (anonymisiert): {goals_and_profile}\n\n"
        f"Antworte AUSSCHLIESSLICH mit validem JSON:\n"
        f"{{\n"
        f'  "title": "STELLENBESCHREIBUNG — {position}",\n'
        f'  "meta_card": {{\n'
        f'    "Stellenbezeichnung": "{position}",\n'
        f'    "Standort": "{{{{FILIALE_NAME}}}} ({{{{FILIALE_ADRESSE}}}})",\n'
        f'    "Stelleninhaber/in": "{{{{ANREDE}}}} {{{{VOLLER_NAME}}}}",\n'
        f'    "Unterstellte Mitarbeitende": "...",\n'
        f'    "Stellvertretung": "{{{{STELLVERTRETUNG}}}}"\n'
        f"  }},\n"
        f'  "sections": [\n'
        f'    {{"heading": "1. Stellenziele", "body": "", "bullets": ["..."]}},\n'
        f'    {{"heading": "2. Anforderungs- & Kompetenzprofil", "body": "", "bullets": ["..."]}},\n'
        f'    {{"heading": "3. Allgemeine & Pharmazeutische Aufgaben", "body": "", "bullets": ["..."]}},\n'
        f'    {{"heading": "4. Kundenbezogene Aufgaben & pDL", "body": "", "bullets": ["..."]}},\n'
        f'    {{"heading": "5. Führungs- & Unternehmensbezogene Aufgaben", "body": "", "bullets": ["..."]}}\n'
        f"  ]\n"
        f"}}"
    )
    draft_json, draft = await _chat_json(
        router,
        messages=[{"role": "system", "content": sys_prompt}, {"role": "user", "content": prompt}],
        privacy=privacy,
        prefer_frontier=prefer_frontier,
        temperature=0.2,
        max_tokens=4096,
    )
    append_log(job, f"Pass 2: QMS- & ApBetrO-Prüfung der Stellenbeschreibung ({draft['model']})...")
    final_template, qa = await _chat_json(
        router,
        messages=[
            {
                "role": "system",
                "content": "Du bist Apotheken-QMS-Prüfer und prüfst Stellenbeschreibungen auf Vollständigkeit nach ApBetrO (inkl. BTM, T-Rezepte, Rezeptur, pDL, Führung).",
            },
            {
                "role": "user",
                "content": (
                    f"Prüfe diesen Entwurf, behalte alle {{{{PLACEHOLDER}}}}-Tokens exakt bei und gib das finale JSON zurück:\n"
                    f"{json.dumps(draft_json, ensure_ascii=False)}"
                ),
            },
        ],
        privacy=privacy,
        prefer_frontier=prefer_frontier,
        temperature=0.1,
        max_tokens=4096,
    )
    hydrated = apply_local_pii_placeholders(final_template, pii_map)
    slug = f"stellenbeschreibung-{slugify(last_name)}-{slugify(first_name)}"
    full_name = pii_map["{{VOLLER_NAME}}"]
    out = await create_hr_stellenbeschreibung_impl(
        filename_slug=slug,
        branch_key=branch.key,
        title=hydrated.get("title", f"STELLENBESCHREIBUNG — {position}"),
        meta_card=hydrated.get("meta_card") or {},
        sections=hydrated.get("sections") or [],
        employee_name=full_name,
    )
    return {**out, "provider": qa["provider"], "model": qa["model"], "pii_local_only": True}


async def run_hr_doc_job(job: JobRecord, raw_params: dict[str, Any] | None = None) -> None:
    """Zero-PII Hybrid Pipeline for Arbeitsverträge, Arbeitszeugnisse & Stellenbeschreibungen."""
    job.status = "running"
    save_job(job)

    params = raw_params if raw_params is not None else job.params
    hr_type = params.get("hr_type", "arbeitsvertrag")
    branch_key = params.get("branch", "wertingen")
    position = params.get("position", "PTA (Pharmazeutisch-technische/r Assistent/in)")
    weekly_hours = str(params.get("weekly_hours", "40"))
    fixed_term = params.get("fixed_term", "unbefristet")
    tariff_mode = params.get("tariff_mode", "Orientierung am Bundesrahmentarifvertrag ADEXA/ADA")
    overall_grade = int(params.get("overall_grade", 1))
    key_duties = params.get("key_duties") or []
    raw_performance_notes = str(params.get("performance_notes") or "")
    local_pii = params.get("local_pii") or {}

    pii_map, first_name, last_name, salutation = _build_pii_map(local_pii, branch_key, weekly_hours)
    safe_position = scrub_hr_value_for_cloud(position, local_pii=local_pii)
    safe_fixed_term = scrub_hr_value_for_cloud(fixed_term, local_pii=local_pii)
    safe_tariff_mode = scrub_hr_value_for_cloud(tariff_mode, local_pii=local_pii)
    safe_key_duties = [
        scrub_hr_value_for_cloud(str(d).strip(), local_pii=local_pii)
        for d in key_duties
        if str(d).strip()
    ]
    safe_performance_notes = scrub_hr_value_for_cloud(raw_performance_notes, local_pii=local_pii)
    router = ModelRouter()

    try:
        agent, privacy, prefer_frontier = _resolve_agent_privacy(
            "hr_personal", params.get("privacy")
        )
        sys_prompt = (
            agent.system_prompt
            if agent
            else "Du bist deutscher Arbeitsrechts- & Apotheken-Personalexperte."
        )

        if hr_type == "arbeitsvertrag":
            result = await _generate_arbeitsvertrag_doc(
                job=job,
                router=router,
                sys_prompt=sys_prompt,
                branch_key=branch_key,
                position=safe_position,
                fixed_term=safe_fixed_term,
                tariff_mode=safe_tariff_mode,
                pii_map=pii_map,
                first_name=first_name,
                last_name=last_name,
                extra_duties_notes="; ".join(safe_key_duties[:6]),
                privacy=privacy,
                prefer_frontier=prefer_frontier,
            )
            append_log(job, f"Arbeitsvertrag in KI-Verwaltung erstellt: {result['docx_path']}")
        elif hr_type == "stellenbeschreibung":
            result = await _generate_stellenbeschreibung_doc(
                job=job,
                router=router,
                sys_prompt=sys_prompt,
                branch_key=branch_key,
                position=safe_position,
                key_duties=safe_key_duties,
                goals_and_profile=safe_performance_notes,
                pii_map=pii_map,
                first_name=first_name,
                last_name=last_name,
                privacy=privacy,
                prefer_frontier=prefer_frontier,
            )
            append_log(job, f"Stellenbeschreibung in KI-Verwaltung erstellt: {result['docx_path']}")
        else:
            result = await _generate_arbeitszeugnis_doc(
                job=job,
                router=router,
                sys_prompt=sys_prompt,
                branch_key=branch_key,
                hr_type=hr_type,
                position=safe_position,
                overall_grade=overall_grade,
                key_duties=safe_key_duties,
                performance_notes=safe_performance_notes,
                pii_map=pii_map,
                first_name=first_name,
                last_name=last_name,
                salutation=salutation,
                privacy=privacy,
                prefer_frontier=prefer_frontier,
            )
            append_log(job, f"Arbeitszeugnis in KI-Verwaltung erstellt: {result['docx_path']}")

        job.status = "completed"
        job.result = result
        save_job(job)
    except Exception as exc:
        logger.exception("HR doc job failed")
        job.status = "failed"
        job.error = str(exc)
        append_log(job, f"FEHLER: {exc}")


async def run_personal_inbox_job(job: JobRecord) -> None:
    """Automatic Zero-PII Personal-Inbox pipeline for files dropped into KI-Verwaltung/."""
    job.status = "running"
    save_job(job)

    nc_source_path = job.params["nc_source_path"]
    forced_mode = job.params.get("forced_mode", "auto")
    nc_hr = NextcloudClient(allow_verwaltung=True)
    router = ModelRouter()
    filename = PurePosixPath(nc_source_path).name

    try:
        ext = PurePosixPath(nc_source_path).suffix.lower()
        if ext in (".mp3", ".m4a", ".wav", ".ogg", ".webm"):
            append_log(job, f"Transkribiere Personal-Sprachnotiz lokal via Whisper: {nc_source_path}")
            audio_bytes = await nc_hr.download_bytes(nc_source_path)
            raw_text = await router.transcribe(audio_bytes, filename)
        else:
            append_log(job, f"Extrahiere Personal-Dokument lokal: {nc_source_path}")
            raw_text = await nc_hr.extract_text(nc_source_path, max_chars=24000)

        if not raw_text.strip():
            raise ValueError("Kein Text aus der hochgeladenen Datei extrahierbar.")

        append_log(job, "Stage 1 (Lokal Qwen 3.8-27B): Extrahiere PII, Filiale, Rolle & Aufgaben...")
        triage_prompt = (
            f"Analysiere folgendes internes Personal-/Stellen-Dokument LOKAL und extrahiere die Fakten als JSON.\n"
            f"Dateiname: {filename}\n\n"
            f"DOKUMENTTEXT:\n{raw_text[:16000]}\n\n"
            f"WICHTIG zu branch (Filiale):\n"
            f"- Wertingen / Martinus -> 'wertingen'\n"
            f"- Dillingen / Cosmas -> 'dillingen'\n"
            f"- Meitingen / Rathaus -> 'meitingen'\n"
            f"- Buttenwiesen -> 'buttenwiesen'\n"
            f"- Gundelfingen / Stadtapotheke -> 'gundelfingen'\n"
            f"- Altenmünster / MediPoint -> 'altenmuenster'\n\n"
            f"Antworte AUSSCHLIESSLICH mit validem JSON:\n"
            f"{{\n"
            f'  "first_name": "Vorname oder leer",\n'
            f'  "last_name": "Nachname oder leer",\n'
            f'  "salutation": "Frau | Herr",\n'
            f'  "birth_date": "",\n'
            f'  "address": "",\n'
            f'  "start_date": "",\n'
            f'  "end_date": "",\n'
            f'  "gross_salary_eur": "",\n'
            f'  "weekly_hours": "40",\n'
            f'  "deputy_name": "Name der Stellvertretung falls genannt, sonst leer",\n'
            f'  "other_person_names": ["Weitere genannte Personennamen z. B. Heim-/Kollegennamen"],\n'
            f'  "branch": "wertingen | dillingen | meitingen | buttenwiesen | gundelfingen | altenmuenster",\n'
            f'  "position": "Stellenbezeichnung (z. B. Filialleitung / Apothekerin / PTA)",\n'
            f'  "overall_grade": 1,\n'
            f'  "explicit_intent": "auto | arbeitszeugnis | zwischenzeugnis | arbeitsvertrag | stellenbeschreibung",\n'
            f'  "key_duties": ["Aufgabe 1", "Aufgabe 2", "..."],\n'
            f'  "goals_and_profile": "Kompakte Zusammenfassung der Stellenziele, Unterstellung, Fach- und Sozialkompetenzen"\n'
            f"}}"
        )
        triage_data, triage_reply = await _chat_json(
            router,
            messages=[
                {
                    "role": "system",
                    "content": "Du extrahierst strukturierte Personaldaten präzise auf Deutsch als JSON.",
                },
                {"role": "user", "content": triage_prompt},
            ],
            privacy="local_only",
            prefer_frontier=False,
            temperature=0.1,
            max_tokens=3072,
        )
        append_log(job, f"Stage 1 abgeschlossen via lokalem {triage_reply['model']}.")

        branch_key = (triage_data.get("branch") or "wertingen").lower().strip()
        position = (triage_data.get("position") or "Apotheken-Mitarbeiter/in").strip()
        salutation = (triage_data.get("salutation") or "Frau").strip()
        first_name = (triage_data.get("first_name") or "").strip()
        last_name = (triage_data.get("last_name") or "").strip()
        if not first_name and not last_name:
            # Fallback from filename stem
            stem_words = [w for w in PurePosixPath(filename).stem.split() if w.lower() not in ("stellenbeschreibung", "arbeitsvertrag", "arbeitszeugnis", "fr.", "hr.")]
            first_name = stem_words[0] if stem_words else "Mitarbeiter"
            last_name = stem_words[-1] if len(stem_words) > 1 else ""

        deputy_name = (triage_data.get("deputy_name") or "").strip()
        other_names = [str(x) for x in (triage_data.get("other_person_names") or []) if str(x).strip()]
        all_names_to_scrub = [
            f"{first_name} {last_name}".strip(),
            first_name,
            last_name,
            deputy_name,
            *other_names,
        ]

        local_pii = {
            "first_name": first_name,
            "last_name": last_name or "[Nachname]",
            "salutation": salutation,
            "birth_date": triage_data.get("birth_date") or "",
            "address": triage_data.get("address") or "",
            "start_date": triage_data.get("start_date") or "",
            "end_date": triage_data.get("end_date") or "",
            "gross_salary_eur": triage_data.get("gross_salary_eur") or "",
            "deputy_name": deputy_name or "[Stellvertretung]",
        }
        weekly_hours = str(triage_data.get("weekly_hours") or "40")
        pii_map, fn_clean, ln_clean, sal_clean = _build_pii_map(local_pii, branch_key, weekly_hours)

        # Stage 2: Deterministic name mining + comprehensive PII scrubbing BEFORE any Gemini call
        mined_names = mine_names_from_raw_text(raw_text, filename)
        extra_names = list({n for n in (*other_names, *mined_names) if n and len(n) >= 3})
        safe_position = scrub_hr_value_for_cloud(position, local_pii=local_pii, extra_names=extra_names)
        raw_duties = [str(d).strip() for d in (triage_data.get("key_duties") or []) if str(d).strip()]
        scrubbed_duties = [
            scrub_hr_value_for_cloud(d, local_pii=local_pii, extra_names=extra_names)
            for d in raw_duties
        ]
        scrubbed_profile = scrub_hr_value_for_cloud(
            str(triage_data.get("goals_and_profile") or ""),
            local_pii=local_pii,
            extra_names=extra_names,
        )

        explicit_intent = (triage_data.get("explicit_intent") or "auto").lower().strip()
        if forced_mode and forced_mode != "auto":
            targets = [forced_mode]
        elif explicit_intent in ("arbeitszeugnis", "zwischenzeugnis", "arbeitsvertrag"):
            targets = [explicit_intent]
        else:
            # Uploaded Stellenbeschreibung / general profile -> generate clean Stellenbeschreibung + Arbeitszeugnis + Arbeitsvertrag drafts
            targets = ["stellenbeschreibung", "arbeitszeugnis", "arbeitsvertrag"]

        agent, privacy, prefer_frontier = _resolve_agent_privacy("hr_personal")
        sys_prompt = agent.system_prompt if agent else "Du bist Apotheken-Personalexperte."
        overall_grade = int(triage_data.get("overall_grade") or 1)
        generated: dict[str, Any] = {}

        for target in targets:
            if target == "stellenbeschreibung":
                generated["stellenbeschreibung"] = await _generate_stellenbeschreibung_doc(
                    job=job,
                    router=router,
                    sys_prompt=sys_prompt,
                    branch_key=branch_key,
                    position=safe_position,
                    key_duties=scrubbed_duties,
                    goals_and_profile=scrubbed_profile,
                    pii_map=pii_map,
                    first_name=fn_clean,
                    last_name=ln_clean,
                    privacy=privacy,
                    prefer_frontier=prefer_frontier,
                )
            elif target in ("arbeitszeugnis", "zwischenzeugnis"):
                generated[target] = await _generate_arbeitszeugnis_doc(
                    job=job,
                    router=router,
                    sys_prompt=sys_prompt,
                    branch_key=branch_key,
                    hr_type=target,
                    position=safe_position,
                    overall_grade=overall_grade,
                    key_duties=scrubbed_duties,
                    performance_notes=scrubbed_profile,
                    pii_map=pii_map,
                    first_name=fn_clean,
                    last_name=ln_clean,
                    salutation=sal_clean,
                    privacy=privacy,
                    prefer_frontier=prefer_frontier,
                )
            elif target == "arbeitsvertrag":
                generated["arbeitsvertrag"] = await _generate_arbeitsvertrag_doc(
                    job=job,
                    router=router,
                    sys_prompt=sys_prompt,
                    branch_key=branch_key,
                    position=safe_position,
                    fixed_term="unbefristet",
                    tariff_mode="Orientierung am Bundesrahmentarifvertrag ADEXA/ADA",
                    pii_map=pii_map,
                    first_name=fn_clean,
                    last_name=ln_clean,
                    extra_duties_notes="; ".join(scrubbed_duties[:6]),
                    privacy=privacy,
                    prefer_frontier=prefer_frontier,
                )

        # Write processing summary report in _Verarbeitet
        date_prefix = dt.date.today().isoformat()
        report_slug = slugify(f"{ln_clean}-{fn_clean}")
        report_path = f"KI-Verwaltung/00_Personal-Inbox/_Verarbeitet/{date_prefix}_{report_slug}_Bericht.md"
        lines = [
            f"# Personal-Inbox Verarbeitung: {filename}",
            "",
            f"- **Eingangsdatei (archiviert):** `{nc_source_path}`",
            f"- **Erkannte Person (lokal verarbeitet):** {sal_clean} {fn_clean} {ln_clean}",
            f"- **Erkannte Filiale:** {get_branch(branch_key).title} (`{branch_key}`)",
            f"- **Position:** {position}",
            f"- **Datenschutz-Pipeline:** PII-Extraktion 100 % lokal (`Qwen3.8-27B`); Entwurf anonymisiert via Gemini; lokale Einsetzung auf `pve-agent`.",
            "",
            "## Erstellte Entwürfe in `KI-Verwaltung`",
        ]
        for kind, info in generated.items():
            lines.append(f"- **{kind}:** `{info['docx_path']}` ({info['bytes']} Bytes, `{info['model']}`)")
        await nc_hr.upload_markdown(report_path, "\n".join(lines) + "\n")

        job.status = "completed"
        job.result = {
            "source_archived": nc_source_path,
            "report_path": report_path,
            "branch": branch_key,
            "position": position,
            "generated": generated,
        }
        append_log(job, f"Personal-Inbox abgeschlossen! Bericht: {report_path}")
    except Exception as exc:
        logger.exception("Personal inbox job failed")
        job.status = "failed"
        job.error = str(exc)
        append_log(job, f"FEHLER: {exc}")
        try:
            err_path = f"KI-Verwaltung/00_Personal-Inbox/_Verarbeitet/{dt.date.today().isoformat()}_{slugify(filename)}_FEHLER.md"
            await nc_hr.upload_markdown(
                err_path,
                f"# Fehler bei Personal-Inbox Verarbeitung\n\n- Datei: `{nc_source_path}`\n- Fehler: `{exc}`\n",
            )
        except Exception:
            pass


async def run_agent_chat(
    agent_id: str,
    message: str,
    user_roles: list[str] | None = None,
) -> dict[str, Any]:
    agent = get_agent(agent_id)
    if agent is None:
        raise KeyError(f"Unbekannter Agent: {agent_id}")
    _, privacy, prefer_frontier = _resolve_agent_privacy(agent_id)

    roles = user_roles or ["Mitarbeiter"]
    hits = await brain_query_impl(question=message, user_roles=roles, top_k=5)
    context_block = "\n\n".join(
        f"[Quelle: {h['nc_path']} | Score: {h['score']}]\n"
        f"{redact_accidental_pii(h['excerpt']) if privacy == 'public_ok' else h['excerpt']}"
        for h in hits
    )
    safe_message = redact_accidental_pii(message) if privacy == "public_ok" else message
    gap_logged = False
    if not hits or max(h["score"] for h in hits) < 0.35:
        try:
            await nc_log_missing_knowledge_impl(
                question=message,
                asked_by_role=", ".join(roles),
                suggested_owner="Filialleitung / QMS",
            )
            gap_logged = True
        except Exception:
            pass

    router = ModelRouter()
    reply = await router.chat(
        messages=[
            {"role": "system", "content": agent.system_prompt},
            {
                "role": "user",
                "content": (
                    f"Benutzerrollen: {', '.join(roles)}\n\n"
                    f"RELEVANTE NEXTCLOUD-DOKUMENTE:\n"
                    f"{context_block or 'Keine passenden Einträge gefunden.'}\n\n"
                    f"FRAGE:\n{safe_message}"
                ),
            },
        ],
        privacy=privacy,
        prefer_frontier=prefer_frontier,
        temperature=0.25,
        max_tokens=2048,
    )
    return {
        "agent_id": agent.id,
        "provider": reply["provider"],
        "model": reply["model"],
        "answer": reply["text"],
        "sources": [{"nc_path": h["nc_path"], "score": h["score"]} for h in hits],
        "missing_knowledge_logged": gap_logged,
    }


async def document_new_agent_hook(agent: AgentDefinition) -> None:
    """Auto-Scribe post-registration hook: writes onboarding docs for any new assistant/process."""
    try:
        await nc_write_staged_sop_impl(
            slug=f"ki-assistent-{agent.id}",
            title=f"KI-Assistent: {agent.name} ({agent.field})",
            roles=agent.allowed_roles,
            category="onboarding",
            tldr_checklist=[
                f"Zuständig für: {agent.field}",
                f"Datenschutz-Modus: {agent.privacy}",
                f"Nutzbar durch: {', '.join(agent.allowed_roles)}",
                "Ergebnisse immer im zuständigen Staging-Ordner prüfen",
            ],
            detailed_guide_md=(
                f"### Wofür ist dieser Assistent da?\n{agent.description}\n\n"
                f"### Technische Einbindung\n"
                f"- **Agent-ID:** `{agent.id}`\n"
                f"- **MCP-Server:** {', '.join(agent.mcp_tools)}\n\n"
                f"### Kurzanleitung für neue Mitarbeitende\n"
                f"Stelle konkrete Fragen zum Themenfeld *{agent.field}* oder lege Entwürfe "
                f"im passenden `00_KI-Inbox`-Ordner ab.\n"
            ),
            ai_privacy="local_only",
            source_ref=f"agents/{agent.id}.yaml",
        )
    except Exception as exc:
        logger.warning("Auto-Scribe post-registration hook failed for %s: %s", agent.id, exc)


async def _append_workspace_approval_log(nc: NextcloudClient, new_rows: list[str]) -> None:
    if not new_rows:
        return
    log_path = "KI-Workspace/09_Freigegeben-zur-Ablage/_Freigabe-Protokoll.md"
    header = (
        "# Freigabe-Protokoll: KI-Workspace -> Riesinger-Handbuch & KI-Brain\n\n"
        "| Zeitpunkt | Quelle (Staging/Freigabe) | Auslöser | Veröffentlichtes Ziel |\n"
        "|---|---|---|---|\n"
    )
    try:
        existing = await nc.extract_text(log_path, max_chars=200000)
        if not existing.strip():
            existing = header
    except FileNotFoundError:
        existing = header
    if not existing.endswith("\n"):
        existing += "\n"
    await nc.upload_markdown(log_path, existing + "\n".join(new_rows) + "\n")


async def process_workspace_approvals(nc: NextcloudClient) -> None:
    """Detect approved SOPs/presentations/admin docs (via folder or 'Freigegeben' tag) and publish them."""
    candidates: list[tuple[Any, str]] = []
    approval_dir = "KI-Workspace/09_Freigegeben-zur-Ablage"
    try:
        for entry in await nc.propfind_list(approval_dir, depth=1):
            if (
                entry.is_dir
                or entry.name.startswith(".")
                or entry.name.startswith("_")
                or entry.name.endswith(".part")
                or ".ocTransferId" in entry.name
            ):
                continue
            candidates.append((entry, f"Ordner {approval_dir.split('/')[-1]}"))
    except Exception as exc:
        logger.debug("Workspace approval folder check failed: %s", exc)

    staging_dirs = (
        "KI-Workspace/01_KI-Review-Staging/SOP-Entwuerfe",
        "KI-Workspace/01_KI-Review-Staging/Praesentationen",
        "KI-Workspace/01_KI-Review-Staging/Admin-Dokumente",
    )
    for sdir in staging_dirs:
        try:
            for entry in await nc.propfind_list(sdir, depth=1):
                if (
                    entry.is_dir
                    or entry.name.startswith(".")
                    or entry.name.startswith("_")
                    or entry.name.endswith(".part")
                    or ".ocTransferId" in entry.name
                ):
                    continue
                if any(t.lower() == "freigegeben" for t in entry.tags):
                    candidates.append((entry, "Tag 'Freigegeben'"))
        except Exception as exc:
            logger.debug("Workspace staging tag check failed for %s: %s", sdir, exc)

    if not candidates:
        return

    # Process .pptx before any companion *_Quellen.md in the same batch
    candidates.sort(key=lambda pair: 0 if PurePosixPath(pair[0].name).suffix.lower() == ".pptx" else 1)

    handled_paths: set[str] = set()
    log_rows: list[str] = []
    ts_prefix = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    ts_human = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    for entry, trigger in candidates:
        if entry.rel_path in handled_paths:
            continue
        ext = PurePosixPath(entry.name).suffix.lower()
        archived_path = f"{approval_dir}/_Abgelegt/{ts_prefix}_{entry.name}"
        src_parent = str(PurePosixPath(entry.rel_path).parent)

        try:
            if ext == ".md":
                promoted = await nc_promote_sop_to_handbook_impl(entry.rel_path)
                await nc.move_file(entry.rel_path, archived_path)
                handled_paths.add(entry.rel_path)
                hb_dir = PurePosixPath(promoted["handbook_path"]).parent.as_posix()
                await brain_ingest_path_impl(
                    hb_dir,
                    roles=promoted.get("roles"),
                    domain=promoted.get("category", "handbuch"),
                )
                target_desc = promoted["handbook_path"]
                if promoted.get("collective_path"):
                    target_desc += f" + {promoted['collective_path']}"
                target_desc += " (RAG aktualisiert)"
                log_rows.append(f"| {ts_human} | `{entry.rel_path}` | {trigger} | `{target_desc}` |")
                logger.info("Workspace SOP approved (%s): %s -> %s", trigger, entry.rel_path, promoted["handbook_path"])

            elif ext == ".pptx":
                target_dir = "KI-Workspace/10_Riesinger-Handbuch/40_Wissen-und-Schulungen"
                dst_pptx = f"{target_dir}/{entry.name}"
                await nc.copy_file(entry.rel_path, dst_pptx)
                await nc.move_file(entry.rel_path, archived_path)
                handled_paths.add(entry.rel_path)

                companion_name = f"{PurePosixPath(entry.name).stem}_Quellen.md"
                companion_src = f"{src_parent}/{companion_name}" if src_parent and src_parent != "." else companion_name
                if await nc.exists(companion_src):
                    await nc.copy_file(companion_src, f"{target_dir}/{companion_name}")
                    await nc.move_file(companion_src, f"{approval_dir}/_Abgelegt/{ts_prefix}_{companion_name}")
                    handled_paths.add(companion_src)

                await brain_ingest_path_impl(target_dir, domain="wissen")
                log_rows.append(f"| {ts_human} | `{entry.rel_path}` | {trigger} | `{dst_pptx}` (RAG aktualisiert) |")
                logger.info("Workspace PPTX approved (%s): %s -> %s", trigger, entry.rel_path, dst_pptx)

            elif ext in (".docx", ".odt", ".pdf"):
                target_dir = "KI-Workspace/10_Riesinger-Handbuch/30_Verwaltung-und-Formulare"
                dst_doc = f"{target_dir}/{entry.name}"
                await nc.copy_file(entry.rel_path, dst_doc)
                await nc.move_file(entry.rel_path, archived_path)
                handled_paths.add(entry.rel_path)
                await brain_ingest_path_impl(target_dir, domain="verwaltung")
                log_rows.append(f"| {ts_human} | `{entry.rel_path}` | {trigger} | `{dst_doc}` (RAG aktualisiert) |")
                logger.info("Workspace Admin Doc approved (%s): %s -> %s", trigger, entry.rel_path, dst_doc)
        except Exception as exc:
            logger.exception("Workspace approval processing failed for %s", entry.rel_path)
            log_rows.append(f"| {ts_human} | `{entry.rel_path}` | {trigger} | FEHLER: `{exc}` |")

    await _append_workspace_approval_log(nc, log_rows)


async def inbox_watcher_loop(stop_event: asyncio.Event) -> None:
    """Poll KI-Workspace & KI-Verwaltung inboxes + workspace approvals every 20s."""
    from apotheken_ai.orchestrator.jobs import cleanup_and_scrub_jobs_on_disk, create_job

    inbox_routes = [
        ("KI-Workspace/00_KI-Inbox/Neue-Prozesse-und-Sprachnotizen", "scribe"),
        ("KI-Workspace/00_KI-Inbox/Research-und-Praesentationen", "presentation"),
        ("KI-Workspace/00_KI-Inbox/Admin-Aufgaben", "admin_doc"),
    ]
    hr_routes = [
        ("KI-Verwaltung/00_Personal-Inbox/Fuer-Arbeitszeugnis", "arbeitszeugnis"),
        ("KI-Verwaltung/00_Personal-Inbox/Fuer-Arbeitsvertrag", "arbeitsvertrag"),
        ("KI-Verwaltung/00_Personal-Inbox/Fuer-Stellenbeschreibung", "stellenbeschreibung"),
        ("KI-Verwaltung/00_Personal-Inbox", "auto"),
        ("KI-Verwaltung", "auto"),
    ]
    nc = NextcloudClient()
    nc_hr = NextcloudClient(allow_verwaltung=True)

    # Ensure HR intent, template, and approval subfolders exist
    for hr_dir in (
        "KI-Verwaltung/00_Personal-Inbox/Fuer-Arbeitszeugnis",
        "KI-Verwaltung/00_Personal-Inbox/Fuer-Arbeitsvertrag",
        "KI-Verwaltung/00_Personal-Inbox/Fuer-Stellenbeschreibung",
        "KI-Verwaltung/00_Personal-Inbox/_Verarbeitet",
        "KI-Verwaltung/03_Stellenbeschreibungen-Entwuerfe",
        "KI-Verwaltung/09_Freigegeben-zur-Ablage/_Abgelegt",
        "KI-Verwaltung/09_Freigegeben-zur-Ablage/_Manuell-Pruefen",
        "KI-Verwaltung/90_Vorlagen-und-Checklisten",
    ):
        try:
            await nc_hr.mkcol_p(hr_dir)
        except Exception as exc:
            logger.debug("HR mkcol_p %s: %s", hr_dir, exc)

    try:
        await nc.mkcol_p("KI-Workspace/09_Freigegeben-zur-Ablage/_Abgelegt")
    except Exception as exc:
        logger.debug("Workspace mkcol_p approval dir: %s", exc)

    last_cleanup = time.monotonic()

    while not stop_event.is_set():
        for folder, kind in inbox_routes:
            try:
                entries = await nc.propfind_list(folder, depth=1)
                for entry in entries:
                    if entry.is_dir or entry.name.startswith(".") or entry.name.startswith("_"):
                        continue
                    dst = f"{folder}/_Verarbeitet/{entry.name}"
                    if kind == "scribe":
                        job = create_job(
                            "scribe",
                            {"nc_source_path": dst, "title_hint": PurePosixPath(entry.name).stem},
                        )
                        await nc.move_file(entry.rel_path, dst)
                        asyncio.create_task(run_scribe_job(job))
                    elif kind == "admin_doc":
                        text = await nc.extract_text(entry.rel_path, max_chars=8000)
                        raw_payload = {
                            "doc_type": "mitarbeiter_aushang",
                            "title_hint": PurePosixPath(entry.name).stem,
                            "instructions": text,
                        }
                        job = create_job("admin_doc", dict(raw_payload))
                        await nc.move_file(entry.rel_path, dst)
                        asyncio.create_task(run_admin_doc_job(job, raw_params=raw_payload))
                    elif kind == "presentation":
                        text = await nc.extract_text(entry.rel_path, max_chars=4000)
                        job = create_job(
                            "presentation",
                            {
                                "topic": PurePosixPath(entry.name).stem.replace("-", " ").replace("_", " "),
                                "extra_notes": text,
                                "slide_count": 7,
                            },
                        )
                        await nc.move_file(entry.rel_path, dst)
                        asyncio.create_task(run_presentation_job(job))
            except Exception as exc:
                logger.debug("Inbox watcher check for %s: %s", folder, exc)

        for folder, forced_mode in hr_routes:
            try:
                entries = await nc_hr.propfind_list(folder, depth=1)
                for entry in entries:
                    if entry.is_dir or entry.name.startswith(".") or entry.name.startswith("_"):
                        continue
                    dst = f"KI-Verwaltung/00_Personal-Inbox/_Verarbeitet/{entry.name}"
                    job = create_job(
                        "personal_inbox",
                        {"nc_source_path": dst, "forced_mode": forced_mode},
                    )
                    await nc_hr.move_file(entry.rel_path, dst)
                    logger.info("Personal-Inbox file picked up: %s -> %s (mode=%s)", entry.rel_path, dst, forced_mode)
                    asyncio.create_task(run_personal_inbox_job(job))
            except Exception as exc:
                logger.debug("HR Inbox watcher check for %s: %s", folder, exc)

        await process_workspace_approvals(nc)

        if time.monotonic() - last_cleanup >= 1800.0:
            try:
                cleanup_and_scrub_jobs_on_disk()
            except Exception as exc:
                logger.debug("Periodic job retention cleanup failed: %s", exc)
            last_cleanup = time.monotonic()

        try:
            await asyncio.wait_for(stop_event.wait(), timeout=20.0)
        except asyncio.TimeoutError:
            continue


def get_registered_agent_ids() -> list[str]:
    return [a.id for a in list_agents()]
