from __future__ import annotations

import asyncio
import datetime as dt
import json
from pathlib import PurePosixPath
from typing import Any

from mcp.server.mcpserver import MCPServer

from apotheken_ai.clients.pool import get_hr_nc, get_router, get_staff_nc
from apotheken_ai.mcp_servers.mcp_nextcloud import slugify
from apotheken_ai.templates.corporate_docx import (
    render_arbeitsvertrag,
    render_arbeitszeugnis,
    render_din5008_letter,
    render_stellenbeschreibung,
)
from apotheken_ai.templates.master_pptx import fetch_brand_logo

mcp = MCPServer("mcp-admin-docs")

DOC_TYPE_LABELS = {
    "retax_einspruch": "Einspruch gegen Retaxation",
    "arzt_ruecksprache": "Pharmazeutische Arztrücksprache",
    "lieferanten_reklamation": "Lieferanten-Reklamation / Retoure",
    "besprechungsprotokoll": "Besprechungsprotokoll",
    "mitarbeiter_aushang": "Interner Aushang / Team-Information",
    "stellenanzeige": "Stellenanzeige (Entwurf)",
}

DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


async def create_din5008_docx_impl(
    doc_type: str,
    filename_slug: str,
    branch_key: str,
    recipient_lines: list[str],
    meta_fields: dict[str, str],
    subject: str,
    salutation: str,
    sections: list[dict[str, str]],
    closing: str = "Mit freundlichen Grüßen",
    signer_lines: list[str] | None = None,
    attachments: list[str] | None = None,
) -> dict[str, Any]:
    nc = get_staff_nc()
    logo = await fetch_brand_logo(nc)
    docx_bytes = await asyncio.to_thread(
        render_din5008_letter,
        branch_key=branch_key,
        recipient_lines=recipient_lines,
        meta_fields=meta_fields,
        subject=subject,
        salutation=salutation,
        sections=sections,
        closing=closing,
        signer_lines=signer_lines,
        attachments=attachments,
        logo_bytes=logo,
    )
    date_prefix = dt.date.today().isoformat()
    clean_slug = slugify(filename_slug or subject or doc_type)
    out_path = f"KI-Workspace/01_KI-Review-Staging/Admin-Dokumente/{date_prefix}_{clean_slug}.docx"
    await nc.upload_bytes(out_path, docx_bytes, content_type=DOCX_MIME)
    return {"docx_path": out_path, "bytes": len(docx_bytes)}


async def create_hr_arbeitsvertrag_impl(
    filename_slug: str,
    branch_key: str,
    title: str,
    employer_block: str,
    employee_block: str,
    clauses: list[dict[str, str]],
    employee_name: str = "",
) -> dict[str, Any]:
    nc_staff = get_staff_nc()
    nc_hr = get_hr_nc()
    logo = await fetch_brand_logo(nc_staff)
    docx_bytes = await asyncio.to_thread(
        render_arbeitsvertrag,
        branch_key=branch_key,
        title=title,
        employer_block=employer_block,
        employee_block=employee_block,
        clauses=clauses,
        logo_bytes=logo,
        employee_name=employee_name,
    )
    date_prefix = dt.date.today().isoformat()
    clean_slug = slugify(filename_slug or title)
    out_path = f"KI-Verwaltung/01_Arbeitsvertraege-Entwuerfe/{date_prefix}_{clean_slug}.docx"
    await nc_hr.upload_bytes(out_path, docx_bytes, content_type=DOCX_MIME)
    return {"docx_path": out_path, "bytes": len(docx_bytes), "compartment": "KI-Verwaltung"}


async def create_hr_arbeitszeugnis_impl(
    filename_slug: str,
    branch_key: str,
    title: str,
    intro_paragraph: str,
    duties_bullets: list[str],
    evaluation_paragraphs: list[str],
    closing_paragraph: str,
    employee_name: str = "",
) -> dict[str, Any]:
    nc_staff = get_staff_nc()
    nc_hr = get_hr_nc()
    logo = await fetch_brand_logo(nc_staff)
    docx_bytes = await asyncio.to_thread(
        render_arbeitszeugnis,
        branch_key=branch_key,
        title=title,
        intro_paragraph=intro_paragraph,
        duties_bullets=duties_bullets,
        evaluation_paragraphs=evaluation_paragraphs,
        closing_paragraph=closing_paragraph,
        logo_bytes=logo,
        employee_name=employee_name,
    )
    date_prefix = dt.date.today().isoformat()
    clean_slug = slugify(filename_slug or title)
    out_path = f"KI-Verwaltung/02_Arbeitszeugnisse-Entwuerfe/{date_prefix}_{clean_slug}.docx"
    await nc_hr.upload_bytes(out_path, docx_bytes, content_type=DOCX_MIME)
    return {"docx_path": out_path, "bytes": len(docx_bytes), "compartment": "KI-Verwaltung"}


async def create_hr_stellenbeschreibung_impl(
    filename_slug: str,
    branch_key: str,
    title: str,
    meta_card: dict[str, str],
    sections: list[dict[str, Any]],
    employee_name: str = "",
) -> dict[str, Any]:
    nc_staff = get_staff_nc()
    nc_hr = get_hr_nc()
    logo = await fetch_brand_logo(nc_staff)
    docx_bytes = await asyncio.to_thread(
        render_stellenbeschreibung,
        branch_key=branch_key,
        title=title,
        meta_card=meta_card,
        sections=sections,
        logo_bytes=logo,
        employee_name=employee_name,
    )
    date_prefix = dt.date.today().isoformat()
    clean_slug = slugify(filename_slug or title)
    out_path = f"KI-Verwaltung/03_Stellenbeschreibungen-Entwuerfe/{date_prefix}_{clean_slug}.docx"
    await nc_hr.upload_bytes(out_path, docx_bytes, content_type=DOCX_MIME)
    return {"docx_path": out_path, "bytes": len(docx_bytes), "compartment": "KI-Verwaltung"}


async def list_existing_qms_templates_impl() -> dict[str, list[str]]:
    nc = get_staff_nc()
    qms_files = await nc.walk_files("QMS_Fortbildungen/QMS-Formulare", max_files=100)
    pdl_files = await nc.walk_files("Riesinger-Apotheken/pDL_Informationen", max_files=100)
    return {
        "qms_formulare": [f.rel_path for f in qms_files],
        "pdl_informationen": [f.rel_path for f in pdl_files],
    }


async def transcribe_nextcloud_audio_impl(nc_audio_path: str) -> str:
    nc = get_staff_nc()
    router = get_router()
    audio_bytes = await nc.download_bytes(nc_audio_path)
    filename = PurePosixPath(nc_audio_path).name
    return await router.transcribe(audio_bytes, filename=filename)


@mcp.tool()
async def create_admin_docx(
    doc_type: str,
    filename_slug: str,
    title: str,
    metadata_fields_json: str,
    sections_json: str,
    branch_key: str = "wertingen",
    recipient_lines_json: str = "[]",
) -> dict[str, Any]:
    """Generate a DIN-5008 formatted .docx administrative document into Nextcloud Staging."""
    meta = json.loads(metadata_fields_json) if metadata_fields_json.strip() else {}
    sections = json.loads(sections_json) if sections_json.strip() else []
    rec = json.loads(recipient_lines_json) if recipient_lines_json.strip() else []
    return await create_din5008_docx_impl(
        doc_type=doc_type,
        filename_slug=filename_slug,
        branch_key=branch_key,
        recipient_lines=rec,
        meta_fields=meta,
        subject=title,
        salutation="Sehr geehrte Damen und Herren,",
        sections=sections,
    )


@mcp.tool()
async def draft_arbeitsvertrag(
    filename_slug: str,
    branch_key: str,
    title: str,
    employer_block: str,
    employee_block: str,
    clauses_json: str,
    employee_name: str = "",
) -> dict[str, Any]:
    """Save an employment contract draft (.docx) strictly into the isolated KI-Verwaltung compartment."""
    clauses = json.loads(clauses_json) if clauses_json.strip() else []
    return await create_hr_arbeitsvertrag_impl(
        filename_slug=filename_slug,
        branch_key=branch_key,
        title=title,
        employer_block=employer_block,
        employee_block=employee_block,
        clauses=clauses,
        employee_name=employee_name,
    )


@mcp.tool()
async def draft_arbeitszeugnis(
    filename_slug: str,
    branch_key: str,
    title: str,
    intro_paragraph: str,
    duties_bullets_json: str,
    evaluation_paragraphs_json: str,
    closing_paragraph: str,
    employee_name: str = "",
) -> dict[str, Any]:
    """Save a qualified reference letter (.docx) strictly into the isolated KI-Verwaltung compartment."""
    duties = json.loads(duties_bullets_json) if duties_bullets_json.strip() else []
    evals = json.loads(evaluation_paragraphs_json) if evaluation_paragraphs_json.strip() else []
    return await create_hr_arbeitszeugnis_impl(
        filename_slug=filename_slug,
        branch_key=branch_key,
        title=title,
        intro_paragraph=intro_paragraph,
        duties_bullets=duties,
        evaluation_paragraphs=evals,
        closing_paragraph=closing_paragraph,
        employee_name=employee_name,
    )


@mcp.tool()
async def draft_stellenbeschreibung(
    filename_slug: str,
    branch_key: str,
    title: str,
    meta_card_json: str,
    sections_json: str,
    employee_name: str = "",
) -> dict[str, Any]:
    """Save a job description draft (.docx) strictly into KI-Verwaltung/03_Stellenbeschreibungen-Entwuerfe."""
    meta_card = json.loads(meta_card_json) if meta_card_json.strip() else {}
    sections = json.loads(sections_json) if sections_json.strip() else []
    return await create_hr_stellenbeschreibung_impl(
        filename_slug=filename_slug,
        branch_key=branch_key,
        title=title,
        meta_card=meta_card,
        sections=sections,
        employee_name=employee_name,
    )


@mcp.tool()
async def list_existing_qms_templates() -> dict[str, list[str]]:
    """List official QMS and pDL form templates available in Nextcloud."""
    return await list_existing_qms_templates_impl()


@mcp.tool()
async def transcribe_nextcloud_audio(nc_audio_path: str) -> str:
    """Transcribe a German audio/voice memo stored in Nextcloud using local Whisper-Large-v3-Turbo."""
    return await transcribe_nextcloud_audio_impl(nc_audio_path)
