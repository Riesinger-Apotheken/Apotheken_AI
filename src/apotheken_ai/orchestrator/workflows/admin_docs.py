from __future__ import annotations

import datetime as dt
import json
import logging
from typing import Any

from apotheken_ai.clients.pool import get_router, get_staff_nc
from apotheken_ai.mcp_servers.mcp_admin_docs import create_din5008_docx_impl
from apotheken_ai.mcp_servers.mcp_brain_rag import brain_query_impl
from apotheken_ai.mcp_servers.mcp_nextcloud import slugify
from apotheken_ai.orchestrator.jobs import JobRecord, append_log, save_job
from apotheken_ai.orchestrator.workflows.common import (
    chat_validated_json,
    load_applicable_domain_rules,
    resolve_agent_privacy,
)
from apotheken_ai.orchestrator.workflows.schemas import Din5008LetterDraft
from apotheken_ai.privacy import redact_accidental_pii
from apotheken_ai.templates.corporate_docx import get_branch

logger = logging.getLogger(__name__)


async def run_admin_doc_job(job: JobRecord, raw_params: dict[str, Any] | None = None) -> None:
    """Draft a DIN 5008 pharmacy letter strictly honoring admin_backoffice.yaml privacy ceiling."""
    job.status = "running"
    save_job(job)

    params = raw_params if raw_params is not None else job.params
    doc_type = params.get("doc_type", "retax_einspruch")
    branch_key = params.get("branch", "wertingen")
    instructions = params.get("instructions", "")
    title_hint = params.get("title_hint", "")
    reference_nc_path = params.get("reference_nc_path", "")

    agent, privacy, prefer_frontier = resolve_agent_privacy(
        "admin_backoffice", params.get("privacy")
    )
    router = get_router()
    nc = get_staff_nc()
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
            rag_ctx = "\n".join(f"- [{h['nc_path']}]: {h['excerpt'][:450]}" for h in rag_hits)

        domain_rules = load_applicable_domain_rules(
            f"{doc_type}\n{safe_title}\n{safe_instr[:1500]}", doc_type=doc_type
        )
        domain_block = f"\n{domain_rules}\n" if domain_rules else ""

        prompt = (
            f"Erstelle einen rechtssicheren, professionellen deutschen DIN-5008-Geschäftsbrief-Entwurf.\n"
            f"Absender-Filiale: {branch.title}, {branch.street}, {branch.zip_code} {branch.city}\n"
            f"Dokumenttyp: {doc_type}\n"
            f"Titel-Hinweis: {safe_title}\n"
            f"Auftrag / Sachverhalt:\n{safe_instr}\n\n"
            f"INTERNE QMS-REFERENZ:\n{safe_ref or 'Keine'}\n\n"
            f"WEITERE INTERNE HINWEISE:\n{rag_ctx or 'Keine'}\n\n"
            f"FACHLICHE VORGABEN:\n"
            f"- Verwende klare, höflich-bestimmte Geschäftssprache und markiere fehlende Einzelfalldaten sauber mit [Platzhalter]."
            f"{domain_block}\n\n"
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
        draft_model, draft_reply = await chat_validated_json(
            router,
            messages=[
                {"role": "system", "content": sys_p1},
                {"role": "user", "content": prompt},
            ],
            schema=Din5008LetterDraft,
            privacy=privacy,
            prefer_frontier=prefer_frontier,
            temperature=0.2,
            max_tokens=4096,
        )

        append_log(job, f"Pass 2: Juristische & QMS-Endkontrolle ({draft_reply['model']})...")
        parsed, qa_reply = await chat_validated_json(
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
                        f"{json.dumps(draft_model.model_dump(), ensure_ascii=False)}\n"
                        f"Gib das finale JSON im gleichen Schema zurück."
                    ),
                },
            ],
            schema=Din5008LetterDraft,
            privacy=privacy,
            prefer_frontier=prefer_frontier,
            temperature=0.1,
            max_tokens=4096,
        )

        out = await create_din5008_docx_impl(
            doc_type=doc_type,
            filename_slug=parsed.filename_slug or slugify(title_hint or doc_type),
            branch_key=branch.key,
            recipient_lines=parsed.recipient_lines,
            meta_fields=parsed.meta_fields,
            subject=parsed.subject or title_hint or doc_type,
            salutation=parsed.salutation or "Sehr geehrte Damen und Herren,",
            sections=[s.model_dump() for s in parsed.sections],
            attachments=parsed.attachments,
        )
        job.status = "completed"
        job.result = {**out, "provider": qa_reply["provider"], "model": qa_reply["model"]}
        append_log(job, f"DIN-5008-Dokument erstellt: {out['docx_path']}")
    except Exception as exc:
        logger.exception("Admin doc job failed")
        job.status = "failed"
        job.error = str(exc)
        append_log(job, f"FEHLER: {exc}")
