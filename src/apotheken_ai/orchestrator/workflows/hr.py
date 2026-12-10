from __future__ import annotations

import datetime as dt
import json
import logging
from pathlib import PurePosixPath
from typing import Any

from apotheken_ai.clients.model_router import ModelRouter
from apotheken_ai.clients.pool import get_hr_nc, get_router
from apotheken_ai.mcp_servers.mcp_admin_docs import (
    create_hr_arbeitsvertrag_impl,
    create_hr_arbeitszeugnis_impl,
    create_hr_stellenbeschreibung_impl,
)
from apotheken_ai.mcp_servers.mcp_nextcloud import slugify
from apotheken_ai.orchestrator.jobs import JobRecord, append_log, save_job
from apotheken_ai.orchestrator.workflows.common import (
    chat_validated_json,
    resolve_agent_privacy,
)
from apotheken_ai.orchestrator.workflows.schemas import (
    ArbeitsvertragDraft,
    ArbeitszeugnisDraft,
    PersonalTriage,
    StellenbeschreibungDraft,
)
from apotheken_ai.privacy import (
    mine_names_from_raw_text,
    scrub_hr_value_for_cloud,
    scrub_names_morphology_aware,
)
from apotheken_ai.templates.corporate_docx import apply_local_pii_placeholders, get_branch

logger = logging.getLogger(__name__)


def _build_pii_map(
    local_pii: dict[str, Any], branch_key: str, weekly_hours: str
) -> tuple[dict[str, str], str, str, str]:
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
    append_log(job, "Pass 1: Erstelle anonymisiertes Arbeitsvertrags-Template...")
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
    draft_model, draft = await chat_validated_json(
        router,
        messages=[{"role": "system", "content": sys_prompt}, {"role": "user", "content": prompt}],
        schema=ArbeitsvertragDraft,
        privacy=privacy,
        prefer_frontier=prefer_frontier,
        temperature=0.15,
        max_tokens=6144,
    )

    append_log(job, f"Pass 2: Arbeitsrechtliche Prüfung (NachweisG, § 203 StGB, BGB) via {draft['model']}...")
    final_model, qa = await chat_validated_json(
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
                    f"{draft_model.model_dump_json()}\n"
                    f"Gib das geprüfte JSON im exakt gleichen Schema zurück."
                ),
            },
        ],
        schema=ArbeitsvertragDraft,
        privacy=privacy,
        prefer_frontier=prefer_frontier,
        temperature=0.1,
        max_tokens=6144,
    )
    hydrated = apply_local_pii_placeholders(final_model.model_dump(), pii_map)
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
        f"Leistungsbeurteilung (Fachwissen, Arbeitsweise, Belastbarkeit, Arbeitserfolg, Verhalten gegenüber "
        f"Apothekenleitung, Team und Patienten/Ärzten) -> Gesamtnote -> Schlussformel.\n\n"
        f"Antworte AUSSCHLIESSLICH mit validem JSON:\n"
        f"{{\n"
        f'  "title": "{doc_heading}",\n'
        f'  "intro_paragraph": "...",\n'
        f'  "duties_bullets": ["Aufgabe 1", "Aufgabe 2", "Aufgabe 3", "Aufgabe 4"],\n'
        f'  "evaluation_paragraphs": ["Fachkompetenz & Arbeitsweise...", "Belastbarkeit & Gesamtleistung...", "Verhalten & Zusammenarbeit..."],\n'
        f'  "closing_paragraph": "..."\n'
        f"}}"
    )
    draft_model, draft = await chat_validated_json(
        router,
        messages=[{"role": "system", "content": sys_prompt}, {"role": "user", "content": prompt}],
        schema=ArbeitszeugnisDraft,
        privacy=privacy,
        prefer_frontier=prefer_frontier,
        temperature=0.2,
        max_tokens=4096,
    )

    append_log(job, f"Pass 2: Zeugnissprache- & Notenkonsistenz-Audit ({draft['model']})...")
    final_model, qa = await chat_validated_json(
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
                    f"ENTWURF:\n{draft_model.model_dump_json()}\n"
                    f"Gib das geprüfte JSON im exakt gleichen Schema zurück."
                ),
            },
        ],
        schema=ArbeitszeugnisDraft,
        privacy=privacy,
        prefer_frontier=prefer_frontier,
        temperature=0.1,
        max_tokens=4096,
    )
    hydrated = apply_local_pii_placeholders(final_model.model_dump(), pii_map)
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
    append_log(job, "Pass 1: Strukturiere anonymisierte Stellenbeschreibung...")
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
    import json  # local import kept minimal; below uses pydantic json

    draft_model, draft = await chat_validated_json(
        router,
        messages=[{"role": "system", "content": sys_prompt}, {"role": "user", "content": prompt}],
        schema=StellenbeschreibungDraft,
        privacy=privacy,
        prefer_frontier=prefer_frontier,
        temperature=0.2,
        max_tokens=4096,
    )
    append_log(job, f"Pass 2: QMS- & ApBetrO-Prüfung der Stellenbeschreibung ({draft['model']})...")
    final_model, qa = await chat_validated_json(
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
                    f"{draft_model.model_dump_json()}"
                ),
            },
        ],
        schema=StellenbeschreibungDraft,
        privacy=privacy,
        prefer_frontier=prefer_frontier,
        temperature=0.1,
        max_tokens=4096,
    )
    hydrated = apply_local_pii_placeholders(final_model.model_dump(), pii_map)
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
    router = get_router()

    try:
        agent, privacy, prefer_frontier = resolve_agent_privacy(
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
    """Automatic Zero-PII Personal-Inbox pipeline for files dropped into KI-Verwaltung/00_Personal-Inbox/."""
    job.status = "running"
    save_job(job)

    nc_source_path = job.params["nc_source_path"]
    forced_mode = job.params.get("forced_mode", "auto")
    nc_hr = get_hr_nc()
    router = get_router()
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
            f'  "other_person_names": ["Weitere genannte Personennamen"],\n'
            f'  "branch": "wertingen | dillingen | meitingen | buttenwiesen | gundelfingen | altenmuenster",\n'
            f'  "position": "Stellenbezeichnung",\n'
            f'  "overall_grade": 1,\n'
            f'  "explicit_intent": "auto | arbeitszeugnis | zwischenzeugnis | arbeitsvertrag | stellenbeschreibung",\n'
            f'  "key_duties": ["Aufgabe 1", "Aufgabe 2"],\n'
            f'  "goals_and_profile": "Kompakte Zusammenfassung der Stellenziele, Fach- und Sozialkompetenzen"\n'
            f"}}"
        )
        triage_data, triage_reply = await chat_validated_json(
            router,
            messages=[
                {
                    "role": "system",
                    "content": "Du extrahierst strukturierte Personaldaten präzise auf Deutsch als JSON.",
                },
                {"role": "user", "content": triage_prompt},
            ],
            schema=PersonalTriage,
            privacy="local_only",
            prefer_frontier=False,
            temperature=0.1,
            max_tokens=3072,
        )
        append_log(job, f"Stage 1 abgeschlossen via lokalem {triage_reply['model']}.")

        branch_key = (triage_data.branch or "wertingen").lower().strip()
        position = (triage_data.position or "Apotheken-Mitarbeiter/in").strip()
        salutation = (triage_data.salutation or "Frau").strip()
        first_name = (triage_data.first_name or "").strip()
        last_name = (triage_data.last_name or "").strip()
        if not first_name and not last_name:
            stem_words = [
                w
                for w in PurePosixPath(filename).stem.split()
                if w.lower()
                not in ("stellenbeschreibung", "arbeitsvertrag", "arbeitszeugnis", "fr.", "hr.")
            ]
            first_name = stem_words[0] if stem_words else "Mitarbeiter"
            last_name = stem_words[-1] if len(stem_words) > 1 else ""

        deputy_name = (triage_data.deputy_name or "").strip()
        other_names = [str(x) for x in triage_data.other_person_names if str(x).strip()]

        local_pii = {
            "first_name": first_name,
            "last_name": last_name or "[Nachname]",
            "salutation": salutation,
            "birth_date": triage_data.birth_date,
            "address": triage_data.address,
            "start_date": triage_data.start_date,
            "end_date": triage_data.end_date,
            "gross_salary_eur": triage_data.gross_salary_eur,
            "deputy_name": deputy_name or "[Stellvertretung]",
        }
        weekly_hours = str(triage_data.weekly_hours or "40")
        pii_map, fn_clean, ln_clean, sal_clean = _build_pii_map(local_pii, branch_key, weekly_hours)

        mined_names = mine_names_from_raw_text(raw_text, filename)
        extra_names = list({n for n in (*other_names, *mined_names) if n and len(n) >= 3})
        safe_position = scrub_hr_value_for_cloud(position, local_pii=local_pii, extra_names=extra_names)
        scrubbed_duties = [
            scrub_hr_value_for_cloud(str(d).strip(), local_pii=local_pii, extra_names=extra_names)
            for d in triage_data.key_duties
            if str(d).strip()
        ]
        scrubbed_profile = scrub_hr_value_for_cloud(
            triage_data.goals_and_profile,
            local_pii=local_pii,
            extra_names=extra_names,
        )

        explicit_intent = (triage_data.explicit_intent or "auto").lower().strip()
        if forced_mode and forced_mode != "auto":
            targets = [forced_mode]
        elif explicit_intent in ("arbeitszeugnis", "zwischenzeugnis", "arbeitsvertrag"):
            targets = [explicit_intent]
        else:
            targets = ["stellenbeschreibung", "arbeitszeugnis", "arbeitsvertrag"]

        agent, privacy, prefer_frontier = resolve_agent_privacy("hr_personal")
        sys_prompt = agent.system_prompt if agent else "Du bist Apotheken-Personalexperte."
        overall_grade = triage_data.overall_grade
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
            f"- **Datenschutz-Pipeline:** PII-Extraktion 100 % lokal (`Qwen3.8-27B`); Entwurf anonymisiert via Cloud; lokale Einsetzung auf `pve-agent`.",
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
