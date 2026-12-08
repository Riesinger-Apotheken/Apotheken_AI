from __future__ import annotations

import datetime as dt
import io
import json
from pathlib import PurePosixPath
from typing import Any

from docx import Document as DocxDocument
from docx.shared import Inches, Pt, RGBColor
from mcp.server.mcpserver import MCPServer

from apotheken_ai.clients.model_router import ModelRouter
from apotheken_ai.clients.nextcloud import NextcloudClient
from apotheken_ai.mcp_servers.mcp_nextcloud import slugify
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


def render_admin_docx_bytes(
    doc_type: str,
    title: str,
    metadata_fields: dict[str, str],
    sections: list[dict[str, str]],
    logo_bytes: bytes | None = None,
) -> bytes:
    doc = DocxDocument()
    for sec in doc.sections:
        sec.top_margin = Inches(0.8)
        sec.bottom_margin = Inches(0.8)
        sec.left_margin = Inches(0.9)
        sec.right_margin = Inches(0.9)

    if logo_bytes:
        try:
            p_logo = doc.add_paragraph()
            p_logo.add_run().add_picture(io.BytesIO(logo_bytes), height=Inches(0.55))
        except Exception:
            pass

    type_label = DOC_TYPE_LABELS.get(doc_type, doc_type.replace("_", " ").title())
    p_cat = doc.add_paragraph()
    r_cat = p_cat.add_run(f"Riesinger Apotheken  |  {type_label}")
    r_cat.font.size = Pt(10)
    r_cat.font.bold = True
    r_cat.font.color.rgb = RGBColor(0x0F, 0x4C, 0x5C)

    h = doc.add_heading(title, level=1)
    for run in h.runs:
        run.font.color.rgb = RGBColor(0x1E, 0x29, 0x3B)

    if metadata_fields:
        table = doc.add_table(rows=len(metadata_fields), cols=2)
        table.style = "Table Grid"
        for idx, (k, v) in enumerate(metadata_fields.items()):
            row = table.rows[idx]
            row.cells[0].text = str(k)
            row.cells[1].text = str(v)

    doc.add_paragraph()
    for sec in sections:
        heading = sec.get("heading", "").strip()
        body = sec.get("body", "").strip()
        if heading:
            doc.add_heading(heading, level=2)
        if body:
            for para in body.split("\n\n"):
                p = doc.add_paragraph(para.strip())
                p.paragraph_format.space_after = Pt(6)

    p_foot = doc.add_paragraph()
    r_foot = p_foot.add_run(
        f"\nErstellt am {dt.date.today().isoformat()} (KI-Entwurf — vor Versand/Freigabe fachlich prüfen)"
    )
    r_foot.font.size = Pt(9)
    r_foot.font.color.rgb = RGBColor(0x64, 0x74, 0x8B)

    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


async def create_admin_docx_impl(
    doc_type: str,
    filename_slug: str,
    title: str,
    metadata_fields: dict[str, str],
    sections: list[dict[str, str]],
) -> dict[str, Any]:
    nc = NextcloudClient()
    logo = await fetch_brand_logo(nc)
    docx_bytes = render_admin_docx_bytes(
        doc_type=doc_type,
        title=title,
        metadata_fields=metadata_fields,
        sections=sections,
        logo_bytes=logo,
    )
    date_prefix = dt.date.today().isoformat()
    clean_slug = slugify(filename_slug or title)
    out_path = f"KI-Workspace/01_KI-Review-Staging/Admin-Dokumente/{date_prefix}_{clean_slug}.docx"
    await nc.upload_bytes(
        out_path,
        docx_bytes,
        content_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    )
    return {"docx_path": out_path, "bytes": len(docx_bytes)}


async def list_existing_qms_templates_impl() -> dict[str, list[str]]:
    nc = NextcloudClient()
    qms_files = await nc.walk_files("QMS_Fortbildungen/QMS-Formulare", max_files=100)
    pdl_files = await nc.walk_files("Riesinger-Apotheken/pDL_Informationen", max_files=100)
    return {
        "qms_formulare": [f.rel_path for f in qms_files],
        "pdl_informationen": [f.rel_path for f in pdl_files],
    }


async def transcribe_nextcloud_audio_impl(nc_audio_path: str) -> str:
    nc = NextcloudClient()
    router = ModelRouter()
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
) -> dict[str, Any]:
    """Generate a formatted .docx administrative document into Nextcloud Staging (ready for EuroOffice)."""
    meta = json.loads(metadata_fields_json) if metadata_fields_json.strip() else {}
    sections = json.loads(sections_json) if sections_json.strip() else []
    return await create_admin_docx_impl(
        doc_type=doc_type,
        filename_slug=filename_slug,
        title=title,
        metadata_fields=meta,
        sections=sections,
    )


@mcp.tool()
async def list_existing_qms_templates() -> dict[str, list[str]]:
    """List official QMS and pDL form templates available in Nextcloud."""
    return await list_existing_qms_templates_impl()


@mcp.tool()
async def transcribe_nextcloud_audio(nc_audio_path: str) -> str:
    """Transcribe a German audio/voice memo stored in Nextcloud using local Whisper-Large-v3-Turbo."""
    return await transcribe_nextcloud_audio_impl(nc_audio_path)
