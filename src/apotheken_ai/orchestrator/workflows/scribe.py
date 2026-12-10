from __future__ import annotations

import json
import logging
from pathlib import PurePosixPath
from typing import Any

from apotheken_ai.clients.pool import get_router, get_staff_nc
from apotheken_ai.mcp_servers.mcp_nextcloud import nc_write_staged_sop_impl, slugify
from apotheken_ai.orchestrator.jobs import JobRecord, append_log, save_job
from apotheken_ai.orchestrator.registry import AgentDefinition
from apotheken_ai.orchestrator.workflows.common import (
    chat_validated_json,
    load_applicable_domain_rules,
    resolve_agent_privacy,
)
from apotheken_ai.orchestrator.workflows.schemas import SopDraft
from apotheken_ai.privacy import redact_accidental_pii
from apotheken_ai.templates.corporate_docx import format_branches_markdown_bullets
from apotheken_ai.templates.master_pptx import ensure_master_template

logger = logging.getLogger(__name__)


async def bootstrap_nextcloud_brain(force_master: bool = False) -> dict[str, Any]:
    """Seed branded Master PPTX template and initial onboarding hub pages (all 6 branches)."""
    nc = get_staff_nc()
    master_path = await ensure_master_template(nc, force=force_master)
    branches_md = format_branches_markdown_bullets()

    onboarding_pages = {
        "KI-Workspace/10_Riesinger-Handbuch/00_Start-Hier-Onboarding/Willkommen-Ueberblick.md": (
            "# Willkommen bei den Riesinger Apotheken\n\n"
            "Schön, dass du im Team bist! Dieses Handbuch wächst automatisch mit jedem neuen Prozess.\n\n"
            "## Unsere Standorte\n"
            f"{branches_md}\n\n"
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

    nc = get_staff_nc()
    router = get_router()
    agent, privacy, prefer_frontier = resolve_agent_privacy("auto_scribe", params.get("privacy"))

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
        domain_rules = load_applicable_domain_rules(f"{safe_title_hint}\n{safe_source_text[:2500]}")
        domain_block = f"\n{domain_rules}\n" if domain_rules else ""

        author_prompt = (
            f"Verwandle folgenden internen QMS-/Prozess-Text in eine erstklassige, einsteigerfreundliche "
            f"SOP für das Riesinger-Apotheken-Handbuch.\n"
            f"Titel-Hinweis: {safe_title_hint or nc_source_path or 'Neuer Prozess'}\n"
            f"Kategorie: {category}\n"
            f"Zielrollen: {', '.join(roles)}\n\n"
            f"QUELLTEXT:\n{safe_source_text}\n\n"
            f"ANFORDERUNGEN:\n"
            f"1. Bewahre jede Zahlen-, Grenz- und Benennungsregel EXAKT wie im Quelltext.{domain_block}\n"
            f"2. Ergänze 2–3 konkrete Rechen-/Praxisbeispiele.\n"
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
        draft_model, draft_reply = await chat_validated_json(
            router,
            messages=[
                {"role": "system", "content": agent.system_prompt if agent else "Du bist Auto-Scribe."},
                {"role": "user", "content": author_prompt},
            ],
            schema=SopDraft,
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
            f"SOP-ENTWURF JSON:\n{json.dumps(draft_model.model_dump(), ensure_ascii=False)}\n\n"
            f"Gib das geprüfte, korrigierte JSON im exakt gleichen Schema zurück."
        )
        parsed, final_reply = await chat_validated_json(
            router,
            messages=[
                {
                    "role": "system",
                    "content": "Du bist ein pingeliger Apotheken-QMS-Prüfer. Dein Fokus liegt auf Fehlerfreiheit bei Zahlen, Rabattlogik und Prozessregeln.",
                },
                {"role": "user", "content": qa_prompt},
            ],
            schema=SopDraft,
            privacy=privacy,
            prefer_frontier=prefer_frontier,
            temperature=0.1,
            max_tokens=4096,
        )

        out = await nc_write_staged_sop_impl(
            slug=parsed.slug or slugify(title_hint or "sop-entwurf"),
            title=parsed.title or title_hint or "Prozess-SOP",
            roles=parsed.roles or roles,
            category=category,
            tldr_checklist=parsed.tldr_checklist,
            detailed_guide_md=parsed.detailed_guide_md,
            concrete_examples_md=parsed.concrete_examples_md,
            pitfalls_table_md=parsed.pitfalls_table_md,
            onboarding_quiz_md=parsed.onboarding_quiz_md,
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
