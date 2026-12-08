from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
from pathlib import PurePosixPath
from typing import Any

from apotheken_ai.clients.model_router import ModelRouter, extract_json_block
from apotheken_ai.clients.nextcloud import NextcloudClient
from apotheken_ai.clients.research import gather_topic_sources
from apotheken_ai.mcp_servers.mcp_admin_docs import create_admin_docx_impl
from apotheken_ai.mcp_servers.mcp_brain_rag import brain_ingest_path_impl, brain_query_impl
from apotheken_ai.mcp_servers.mcp_nextcloud import (
    nc_log_missing_knowledge_impl,
    nc_write_staged_sop_impl,
    slugify,
)
from apotheken_ai.mcp_servers.mcp_presentations import build_presentation_deck_impl
from apotheken_ai.orchestrator.jobs import JobRecord, append_log, save_job
from apotheken_ai.orchestrator.registry import AgentDefinition, get_agent, list_agents
from apotheken_ai.templates.master_pptx import ensure_master_template

logger = logging.getLogger(__name__)


async def bootstrap_nextcloud_brain() -> dict[str, Any]:
    """Seed branded Master PPTX template and initial onboarding hub pages."""
    nc = NextcloudClient()
    master_path = await ensure_master_template(nc, force=False)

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
            "> **Datenschutz:** Lohn-, Personal- und vertrauliche Verwaltungsdaten (`Apothekenverwaltung`) "
            "sind technisch komplett vom KI-System getrennt.\n"
        ),
    }

    written: list[str] = []
    for path, content in onboarding_pages.items():
        if not await nc.exists(path):
            await nc.upload_markdown(path, content)
            written.append(path)
        # Also mirror into Collective Riesinger-Handbuch so Collectives UI shows it immediately
        coll_path = f"Riesinger-Handbuch/{PurePosixPath(path).name}"
        if not await nc.exists(coll_path):
            try:
                await nc.upload_markdown(coll_path, content)
            except Exception:
                pass

    return {"master_template": master_path, "onboarding_pages_created": written}


async def run_presentation_job(job: JobRecord) -> None:
    """Unattended research + branded 16:9 PowerPoint deck + source briefing pipeline."""
    job.status = "running"
    save_job(job)

    topic = job.params["topic"]
    audience = job.params.get("audience", "Apotheker, PTA & PKA")
    slide_count = int(job.params.get("slide_count", 8))
    extra_notes = job.params.get("extra_notes", "")

    agent = get_agent("deep_research_presenter")
    privacy = agent.privacy if agent else "public_ok"
    prefer_frontier = agent.prefer_frontier if agent else True
    router = ModelRouter()

    try:
        append_log(job, f"Starte Literatur- und Web-Recherche zu: {topic}")
        sources = await gather_topic_sources(topic)
        append_log(job, f"{len(sources)} externe Quellen gefunden (EuropePMC/Wikipedia).")

        # Check internal Brain RAG (safe, verified only)
        rag_hits = await brain_query_impl(
            question=topic, user_roles=["Apotheker", "PTA", "PKA"], top_k=4
        )
        append_log(job, f"{len(rag_hits)} interne Nextcloud-Kontexttreffer geladen.")

        ext_ctx = "\n\n".join(
            f"- [{s.source_type}] **{s.title}** ({s.url})\n  {s.snippet}"
            for s in sources
        ) or "Keine externen Treffer; fundiertes pharmazeutisches Fachwissen anwenden."

        int_ctx = "\n\n".join(
            f"- [{h['nc_path']}]: {h['excerpt'][:500]}"
            for h in rag_hits
        ) or "Keine spezifischen internen Dokumente vorhanden."

        prompt = (
            f"Erstelle ein vollständiges Schulungs- und Präsentationskonzept auf Deutsch.\n"
            f"Thema: {topic}\n"
            f"Zielgruppe: {audience}\n"
            f"Gewünschte Inhaltsfolien (ohne Titelfolie): {slide_count}\n"
            f"Zusatzhinweise: {extra_notes or 'Keine'}\n\n"
            f"EXTERNE QUELLEN:\n{ext_ctx}\n\n"
            f"INTERNES APOTHEKENWISSEN:\n{int_ctx}\n\n"
            f"Antworte AUSSCHLIESSLICH mit validem JSON im folgenden Schema:\n"
            f"{{\n"
            f'  "title": "Präsentationstitel",\n'
            f'  "subtitle": "Untertitel mit Zielgruppe",\n'
            f'  "executive_summary": "Kurzzusammenfassung (3-5 Sätze)",\n'
            f'  "slides": [\n'
            f'    {{\n'
            f'      "layout": "bullets | two_column | process_steps | takeaway | section",\n'
            f'      "title": "Folientitel",\n'
            f'      "subtitle": "Kurzer Kontext",\n'
            f'      "bullets": ["Punkt 1 (max 15 Wörter)", "Punkt 2", "Punkt 3"],\n'
            f'      "left_title": "Optional bei two_column",\n'
            f'      "left_bullets": [],\n'
            f'      "right_title": "Optional bei two_column",\n'
            f'      "right_bullets": [],\n'
            f'      "speaker_notes": "Ausführliche Sprechernotizen für den Vortragenden (3-5 Sätze)."\n'
            f"    }}\n"
            f"  ]\n"
            f"}}"
        )

        append_log(job, "Synthetisiere Folienstruktur und Sprechernotizen via KI-Router...")
        reply = await router.chat(
            messages=[
                {
                    "role": "system",
                    "content": (
                        agent.system_prompt
                        if agent
                        else "Du bist ein pharmazeutischer Fortbildungs- und Präsentationsexperte."
                    ),
                },
                {"role": "user", "content": prompt},
            ],
            privacy=privacy,
            prefer_frontier=prefer_frontier,
            temperature=0.25,
            max_tokens=4096,
        )
        append_log(job, f"Modell-Antwort erhalten ({reply['provider']} / {reply['model']}).")

        deck_json = extract_json_block(reply["text"])
        slides = deck_json.get("slides", [])
        if not slides:
            raise ValueError("LLM lieferte leeres Folien-Array.")

        sources_md = (
            f"# Quellen & Briefing: {deck_json.get('title', topic)}\n\n"
            f"**Zielgruppe:** {audience}  \n"
            f"**Erstellt durch:** {reply['provider']} (`{reply['model']}`)  \n"
            f"**Datum:** {dt.date.today().isoformat()}\n\n"
            f"## Zusammenfassung\n{deck_json.get('executive_summary', '')}\n\n"
            f"## Externe Recherche-Quellen\n{ext_ctx}\n\n"
            f"## Verknüpftes internes Apothekenwissen\n{int_ctx}\n"
        )

        append_log(job, f"Rendere gebrandete PowerPoint-Datei ({len(slides) + 1} Folien)...")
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
            "provider": reply["provider"],
            "model": reply["model"],
        }
        append_log(job, f"Fertig! Abgelegt unter: {out['pptx_path']}")
    except Exception as exc:
        logger.exception("Presentation job failed")
        job.status = "failed"
        job.error = str(exc)
        append_log(job, f"FEHLER: {exc}")


async def run_scribe_job(job: JobRecord) -> None:
    """Convert an existing QMS file, rough note, audio memo, or new workflow into a 3-Speed SOP."""
    job.status = "running"
    save_job(job)

    nc_source_path = job.params.get("nc_source_path", "")
    raw_text = job.params.get("raw_text", "")
    title_hint = job.params.get("title_hint", "")
    category = job.params.get("category", "hv")
    roles = job.params.get("roles") or ["Mitarbeiter", "Apotheker", "PTA", "PKA"]

    nc = NextcloudClient()
    router = ModelRouter()
    agent = get_agent("auto_scribe")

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

        prompt = (
            f"Verwandle folgenden Prozess-/QMS-Inhalt in eine klare, einsteigerfreundliche 3-Speed-SOP "
            f"für das Riesinger-Apotheken-Handbuch.\n"
            f"Titel-Hinweis: {title_hint or nc_source_path or 'Neuer Prozess'}\n"
            f"Kategorie: {category}\n"
            f"Zielrollen: {', '.join(roles)}\n\n"
            f"QUELLTEXT:\n{raw_text[:18000]}\n\n"
            f"Antworte AUSSCHLIESSLICH mit validem JSON:\n"
            f"{{\n"
            f'  "title": "Verständlicher SOP-Titel",\n'
            f'  "slug": "kurzer-dateiname-ohne-umlaute",\n'
            f'  "roles": ["Mitarbeiter", "PTA"],\n'
            f'  "tldr_checklist": ["Schritt 1...", "Schritt 2...", "Schritt 3...", "Schritt 4..."],\n'
            f'  "detailed_guide_md": "### Warum machen wir das?\\n...\\n\\n### Schritt-für-Schritt-Ablauf\\n...\\n\\n### Häufige Stolperfallen & Ansprechpartner\\n..."\n'
            f"}}"
        )

        append_log(job, "Erstelle 3-Speed-SOP mit lokalem Qwen 3.8 - 27B...")
        reply = await router.chat(
            messages=[
                {"role": "system", "content": agent.system_prompt if agent else "Du bist Auto-Scribe."},
                {"role": "user", "content": prompt},
            ],
            privacy="local_only",
            temperature=0.2,
            max_tokens=3072,
        )
        parsed = extract_json_block(reply["text"])
        out = await nc_write_staged_sop_impl(
            slug=parsed.get("slug") or slugify(title_hint or "sop-entwurf"),
            title=parsed.get("title") or title_hint or "Prozess-SOP",
            roles=parsed.get("roles") or roles,
            category=category,
            tldr_checklist=parsed.get("tldr_checklist") or [],
            detailed_guide_md=parsed.get("detailed_guide_md") or "",
            ai_privacy="local_only",
            source_ref=source_label,
        )
        job.status = "completed"
        job.result = {**out, "model": reply["model"]}
        append_log(job, f"SOP-Entwurf gespeichert: {out['staged_path']}")
    except Exception as exc:
        logger.exception("Scribe job failed")
        job.status = "failed"
        job.error = str(exc)
        append_log(job, f"FEHLER: {exc}")


async def run_admin_doc_job(job: JobRecord) -> None:
    """Draft an administrative pharmacy .docx document into Nextcloud Staging."""
    job.status = "running"
    save_job(job)

    doc_type = job.params.get("doc_type", "retax_einspruch")
    instructions = job.params.get("instructions", "")
    title_hint = job.params.get("title_hint", "")
    reference_nc_path = job.params.get("reference_nc_path", "")

    router = ModelRouter()
    nc = NextcloudClient()
    agent = get_agent("admin_backoffice")

    try:
        ref_context = ""
        if reference_nc_path:
            append_log(job, f"Lese Referenzvorlage aus Nextcloud: {reference_nc_path}")
            ref_context = await nc.extract_text(reference_nc_path, max_chars=12000)

        rag_hits = await brain_query_impl(
            question=f"{doc_type} {title_hint} {instructions[:200]}",
            user_roles=["Mitarbeiter", "Apotheker", "Verwaltung"],
            top_k=3,
        )
        rag_ctx = "\n".join(f"- [{h['nc_path']}]: {h['excerpt'][:400]}" for h in rag_hits)

        prompt = (
            f"Erstelle einen professionellen deutschen Dokument-Entwurf für die Apothekenverwaltung.\n"
            f"Dokumenttyp: {doc_type}\n"
            f"Titel-Hinweis: {title_hint}\n"
            f"Auftrag / Stichpunkte:\n{instructions}\n\n"
            f"INTERNE REFERENZVORLAGE:\n{ref_context or 'Keine'}\n\n"
            f"WEITERE QMS-HINWEISE:\n{rag_ctx or 'Keine'}\n\n"
            f"Antworte AUSSCHLIESSLICH mit validem JSON:\n"
            f"{{\n"
            f'  "title": "Dokumenttitel",\n'
            f'  "filename_slug": "kurzer-dateiname",\n'
            f'  "metadata_fields": {{"Betreff": "...", "Apotheke": "Riesinger Apotheken", "Datum": "{dt.date.today().isoformat()}"}},\n'
            f'  "sections": [\n'
            f'    {{"heading": "Sachverhalt / Ausgangslage", "body": "..."}},\n'
            f'    {{"heading": "Begründung / Maßnahmen", "body": "..."}},\n'
            f'    {{"heading": "Nächste Schritte / Anlagen", "body": "..."}}\n'
            f"  ]\n"
            f"}}"
        )

        append_log(job, "Generiere Verwaltungsdokument mit lokalem Qwen 3.8 - 27B...")
        reply = await router.chat(
            messages=[
                {"role": "system", "content": agent.system_prompt if agent else "Du bist Admin-Assistent."},
                {"role": "user", "content": prompt},
            ],
            privacy="local_only",
            temperature=0.2,
            max_tokens=3072,
        )
        parsed = extract_json_block(reply["text"])
        out = await create_admin_docx_impl(
            doc_type=doc_type,
            filename_slug=parsed.get("filename_slug") or slugify(title_hint or doc_type),
            title=parsed.get("title") or title_hint or doc_type,
            metadata_fields=parsed.get("metadata_fields") or {},
            sections=parsed.get("sections") or [],
        )
        job.status = "completed"
        job.result = {**out, "model": reply["model"]}
        append_log(job, f"Admin-Dokument erstellt: {out['docx_path']}")
    except Exception as exc:
        logger.exception("Admin doc job failed")
        job.status = "failed"
        job.error = str(exc)
        append_log(job, f"FEHLER: {exc}")


async def run_agent_chat(
    agent_id: str,
    message: str,
    user_roles: list[str] | None = None,
) -> dict[str, Any]:
    agent = get_agent(agent_id)
    if agent is None:
        raise KeyError(f"Unbekannter Agent: {agent_id}")

    roles = user_roles or ["Mitarbeiter"]
    hits = await brain_query_impl(question=message, user_roles=roles, top_k=5)
    context_block = "\n\n".join(
        f"[Quelle: {h['nc_path']} | Score: {h['score']}]\n{h['excerpt']}"
        for h in hits
    )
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
                    f"FRAGE:\n{message}"
                ),
            },
        ],
        privacy=agent.privacy,
        prefer_frontier=agent.prefer_frontier,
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
        summary = (
            f"Neuer KI-Assistent / Workflow eingerichtet:\n"
            f"- ID: {agent.id}\n"
            f"- Name: {agent.name}\n"
            f"- Fachgebiet: {agent.field}\n"
            f"- Beschreibung: {agent.description}\n"
            f"- Datenschutz-Stufe: {agent.privacy}\n"
            f"- Berechtigte Rollen: {', '.join(agent.allowed_roles)}\n"
            f"- MCP-Werkzeuge: {', '.join(agent.mcp_tools)}\n"
            f"- Systemauftrag:\n{agent.system_prompt}\n"
        )
        await nc_write_staged_sop_impl(
            slug=f"ki-assistent-{agent.id}",
            title=f"KI-Assistent: {agent.name} ({agent.field})",
            roles=agent.allowed_roles,
            category="onboarding",
            tldr_checklist=[
                f"Zuständig für: {agent.field}",
                f"Datenschutz-Modus: {agent.privacy}",
                f"Nutzbar durch: {', '.join(agent.allowed_roles)}",
                "Ergebnisse immer in KI-Workspace/01_KI-Review-Staging prüfen",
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


async def inbox_watcher_loop(stop_event: asyncio.Event) -> None:
    """Poll KI-Workspace/00_KI-Inbox/* every 60s and dispatch dropped files cleanly."""
    from apotheken_ai.orchestrator.jobs import create_job

    inbox_routes = [
        ("KI-Workspace/00_KI-Inbox/Neue-Prozesse-und-Sprachnotizen", "scribe"),
        ("KI-Workspace/00_KI-Inbox/Research-und-Praesentationen", "presentation"),
        ("KI-Workspace/00_KI-Inbox/Admin-Aufgaben", "admin_doc"),
    ]
    nc = NextcloudClient()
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
                        job = create_job(
                            "admin_doc",
                            {
                                "doc_type": "mitarbeiter_aushang",
                                "title_hint": PurePosixPath(entry.name).stem,
                                "instructions": text,
                            },
                        )
                        await nc.move_file(entry.rel_path, dst)
                        asyncio.create_task(run_admin_doc_job(job))
                    elif kind == "presentation":
                        text = await nc.extract_text(entry.rel_path, max_chars=4000)
                        job = create_job(
                            "presentation",
                            {
                                "topic": PurePosixPath(entry.name).stem.replace("-", " ").replace("_", " "),
                                "extra_notes": text,
                                "slide_count": 8,
                            },
                        )
                        await nc.move_file(entry.rel_path, dst)
                        asyncio.create_task(run_presentation_job(job))
            except Exception as exc:
                logger.debug("Inbox watcher check for %s: %s", folder, exc)

        try:
            await asyncio.wait_for(stop_event.wait(), timeout=60.0)
        except asyncio.TimeoutError:
            continue


def get_registered_agent_ids() -> list[str]:
    return [a.id for a in list_agents()]
