from __future__ import annotations

import datetime as dt
import io
from dataclasses import dataclass
from typing import Any

from docx import Document as DocxDocument
from docx.enum.table import WD_TABLE_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement, parse_xml
from docx.oxml.ns import nsdecls, qn
from docx.shared import Cm, Pt, RGBColor

COLOR_PRIMARY = RGBColor(0x0F, 0x4C, 0x5C)
COLOR_ACCENT = RGBColor(0xC8, 0x1E, 0x32)
COLOR_TEXT = RGBColor(0x1E, 0x29, 0x3B)
COLOR_MUTED = RGBColor(0x64, 0x74, 0x8B)
FONT_FAMILY = "Calibri"


@dataclass(frozen=True)
class BranchInfo:
    key: str
    title: str
    street: str
    zip_code: str
    city: str
    phone: str
    email: str


RIESINGER_BRANCHES: dict[str, BranchInfo] = {
    "wertingen": BranchInfo(
        key="wertingen",
        title="Martinus-Apotheke Wertingen",
        street="Hauptstr. 3",
        zip_code="86637",
        city="Wertingen",
        phone="08272 / 2481",
        email="personal.martinus@apo-riesinger.de",
    ),
    "dillingen": BranchInfo(
        key="dillingen",
        title="Cosmas-Apotheke Dillingen",
        street="Große Allee 28 A",
        zip_code="89407",
        city="Dillingen",
        phone="09071 / 50070",
        email="personal.cosmas@apo-riesinger.de",
    ),
    "meitingen": BranchInfo(
        key="meitingen",
        title="Rathaus-Apotheke Meitingen",
        street="Schloßstr. 3",
        zip_code="86405",
        city="Meitingen",
        phone="08271 / 1815",
        email="personal.rathaus@apo-riesinger.de",
    ),
    "buttenwiesen": BranchInfo(
        key="buttenwiesen",
        title="Apotheke Buttenwiesen",
        street="Hauptstr. 4",
        zip_code="86647",
        city="Buttenwiesen",
        phone="08274 / 268",
        email="info@apotheke-buttenwiesen.de",
    ),
    "gundelfingen": BranchInfo(
        key="gundelfingen",
        title="Stadtapotheke Gundelfingen",
        street="Professor-Bamann-Str. 13",
        zip_code="89423",
        city="Gundelfingen",
        phone="09073 / 7817",
        email="info@stadtapotheke-gundelfingen.de",
    ),
    "altenmuenster": BranchInfo(
        key="altenmuenster",
        title="MediPoint Altenmünster",
        street="Hauptstr. 7",
        zip_code="86450",
        city="Altenmünster",
        phone="08295 / 1294",
        email="altenmuenster@apo-riesinger.de",
    ),
}


def get_branch(branch_key: str) -> BranchInfo:
    return RIESINGER_BRANCHES.get((branch_key or "wertingen").lower().strip(), RIESINGER_BRANCHES["wertingen"])


def format_branches_footer() -> str:
    """Single source of truth for all pharmacy locations in footers and slides."""
    cities = " · ".join(dict.fromkeys(b.city for b in RIESINGER_BRANCHES.values()))
    return f"Riesinger Apotheken  ·  {cities}"


def format_branches_markdown_bullets() -> str:
    """Render Markdown bullet list of all pharmacy branches directly from RIESINGER_BRANCHES."""
    return "\n".join(f"- {b.title} ({b.city})" for b in RIESINGER_BRANCHES.values())


def apply_local_pii_placeholders(data: Any, pii_map: dict[str, str]) -> Any:
    """Recursively substitute {{PLACEHOLDER}} (and single-brace fallback) tokens strictly locally."""
    if isinstance(data, str):
        out = data
        for token, val in pii_map.items():
            out = out.replace(token, val)
            if token.startswith("{{") and token.endswith("}}"):
                out = out.replace(token[1:-1], val)
        return out
    if isinstance(data, list):
        return [apply_local_pii_placeholders(item, pii_map) for item in data]
    if isinstance(data, dict):
        return {k: apply_local_pii_placeholders(v, pii_map) for k, v in data.items()}
    return data


def _remove_table_borders(table) -> None:
    tbl_pr = table._tbl.tblPr
    borders = parse_xml(
        f'<w:tblBorders {nsdecls("w")}>'
        '<w:top w:val="none"/><w:left w:val="none"/><w:bottom w:val="none"/>'
        '<w:right w:val="none"/><w:insideH w:val="none"/><w:insideV w:val="none"/>'
        "</w:tblBorders>"
    )
    tbl_pr.append(borders)


def _shade_cell(cell, hex_color: str) -> None:
    shading = parse_xml(f'<w:shd {nsdecls("w")} w:fill="{hex_color}"/>')
    cell._tc.get_or_add_tcPr().append(shading)


def _add_bottom_border(paragraph, color_hex: str = "0F4C5C", sz: str = "12") -> None:
    p_pr = paragraph._p.get_or_add_pPr()
    p_bdr = OxmlElement("w:pBdr")
    bottom = OxmlElement("w:bottom")
    bottom.set(qn("w:val"), "single")
    bottom.set(qn("w:sz"), sz)
    bottom.set(qn("w:space"), "4")
    bottom.set(qn("w:color"), color_hex)
    p_bdr.append(bottom)
    p_pr.append(p_bdr)


def _set_hr_metadata(
    doc: DocxDocument, title: str, employee_name: str = "", hr_doc_type: str = ""
) -> None:
    """Attach structured employee and document-type metadata to DOCX core properties."""
    doc.core_properties.title = title
    clean_emp = (employee_name or "").strip()
    clean_type = (hr_doc_type or "").strip()
    if clean_emp or clean_type:
        doc.core_properties.keywords = f"hr_employee={clean_emp};hr_doc_type={clean_type}"


def _configure_base_doc(branch: BranchInfo, logo_bytes: bytes | None, doc_label: str) -> DocxDocument:
    doc = DocxDocument()
    sec = doc.sections[0]
    sec.page_width = Cm(21.0)
    sec.page_height = Cm(29.7)
    sec.top_margin = Cm(1.8)
    sec.bottom_margin = Cm(1.8)
    sec.left_margin = Cm(2.4)
    sec.right_margin = Cm(2.0)

    normal = doc.styles["Normal"]
    normal.font.name = FONT_FAMILY
    normal.font.size = Pt(10.5)
    normal.font.color.rgb = COLOR_TEXT

    # Corporate header table (borderless)
    hdr_tbl = doc.add_table(rows=1, cols=2)
    hdr_tbl.alignment = WD_TABLE_ALIGNMENT.CENTER
    _remove_table_borders(hdr_tbl)
    c_left, c_right = hdr_tbl.rows[0].cells
    c_left.width = Cm(11.6)
    c_right.width = Cm(5.0)

    p_brand = c_left.paragraphs[0]
    r1 = p_brand.add_run(f"RIESINGER APOTHEKEN\n")
    r1.font.size = Pt(12)
    r1.font.bold = True
    r1.font.color.rgb = COLOR_PRIMARY
    r2 = p_brand.add_run(f"{branch.title} · {branch.street} · {branch.zip_code} {branch.city}\n")
    r2.font.size = Pt(8.5)
    r2.font.color.rgb = COLOR_MUTED
    r3 = p_brand.add_run(f"Tel. {branch.phone} · {branch.email} · {doc_label}")
    r3.font.size = Pt(8.5)
    r3.font.color.rgb = COLOR_MUTED

    p_logo = c_right.paragraphs[0]
    p_logo.alignment = WD_ALIGN_PARAGRAPH.RIGHT
    if logo_bytes:
        try:
            p_logo.add_run().add_picture(io.BytesIO(logo_bytes), height=Cm(1.35))
        except Exception:
            pass

    rule_p = doc.add_paragraph()
    rule_p.paragraph_format.space_before = Pt(2)
    rule_p.paragraph_format.space_after = Pt(10)
    _add_bottom_border(rule_p, "0F4C5C", "10")

    # Page footer
    footer = sec.footer
    fp = footer.paragraphs[0]
    fp.alignment = WD_ALIGN_PARAGRAPH.CENTER
    fr = fp.add_run(
        f"Riesinger Apotheken · {branch.title} · {branch.street}, {branch.zip_code} {branch.city} · "
        f"KI-Entwurf zur fachlichen Prüfung"
    )
    fr.font.size = Pt(8)
    fr.font.color.rgb = COLOR_MUTED
    return doc


def render_din5008_letter(
    branch_key: str,
    recipient_lines: list[str],
    meta_fields: dict[str, str],
    subject: str,
    salutation: str,
    sections: list[dict[str, str]],
    closing: str = "Mit freundlichen Grüßen",
    signer_lines: list[str] | None = None,
    attachments: list[str] | None = None,
    logo_bytes: bytes | None = None,
) -> bytes:
    branch = get_branch(branch_key)
    doc = _configure_base_doc(branch, logo_bytes, "Geschäftskorrespondenz")

    # DIN 5008 2-column address + metadata block
    top_tbl = doc.add_table(rows=1, cols=2)
    _remove_table_borders(top_tbl)
    c_addr, c_meta = top_tbl.rows[0].cells
    c_addr.width = Cm(9.5)
    c_meta.width = Cm(7.1)

    p_ret = c_addr.paragraphs[0]
    r_ret = p_ret.add_run(f"{branch.title} · {branch.street} · {branch.zip_code} {branch.city}")
    r_ret.font.size = Pt(7.5)
    r_ret.font.underline = True
    r_ret.font.color.rgb = COLOR_MUTED

    p_rec = c_addr.add_paragraph()
    p_rec.paragraph_format.space_before = Pt(6)
    p_rec.paragraph_format.line_spacing = 1.15
    rec_text = "\n".join(line.strip() for line in recipient_lines if line.strip()) or "[Empfänger / Krankenkasse / Arztpraxis]"
    r_rec = p_rec.add_run(rec_text)
    r_rec.font.size = Pt(10.5)

    p_meta = c_meta.paragraphs[0]
    p_meta.alignment = WD_ALIGN_PARAGRAPH.LEFT
    p_meta.paragraph_format.line_spacing = 1.25
    meta_items = dict(meta_fields)
    meta_items.setdefault("Datum", dt.date.today().strftime("%d.%m.%Y"))
    meta_items.setdefault("Standort", branch.title)
    for k, v in meta_items.items():
        rk = p_meta.add_run(f"{k}: ")
        rk.font.size = Pt(9)
        rk.font.bold = True
        rk.font.color.rgb = COLOR_PRIMARY
        rv = p_meta.add_run(f"{v}\n")
        rv.font.size = Pt(9)

    p_subj = doc.add_paragraph()
    p_subj.paragraph_format.space_before = Pt(18)
    p_subj.paragraph_format.space_after = Pt(10)
    r_subj = p_subj.add_run(subject)
    r_subj.font.size = Pt(12.5)
    r_subj.font.bold = True
    r_subj.font.color.rgb = COLOR_PRIMARY

    p_sal = doc.add_paragraph(salutation)
    p_sal.paragraph_format.space_after = Pt(8)

    for sec in sections:
        heading = (sec.get("heading") or "").strip()
        body = (sec.get("body") or "").strip()
        if heading:
            ph = doc.add_paragraph()
            ph.paragraph_format.space_before = Pt(10)
            ph.paragraph_format.space_after = Pt(4)
            rh = ph.add_run(heading)
            rh.font.size = Pt(11)
            rh.font.bold = True
            rh.font.color.rgb = COLOR_PRIMARY
        if body:
            for para in body.split("\n\n"):
                p = doc.add_paragraph(para.strip())
                p.paragraph_format.space_after = Pt(6)
                p.paragraph_format.line_spacing = 1.15

    p_close = doc.add_paragraph(closing)
    p_close.paragraph_format.space_before = Pt(14)
    p_close.paragraph_format.space_after = Pt(22)

    s_lines = signer_lines or ["[Unterschrift Filialleitung / Apothekenleitung]", branch.title]
    p_sig = doc.add_paragraph("\n".join(s_lines))
    p_sig.paragraph_format.space_after = Pt(10)

    if attachments:
        pa_h = doc.add_paragraph()
        pa_h.paragraph_format.space_before = Pt(8)
        ra = pa_h.add_run("Anlagen:")
        ra.font.bold = True
        ra.font.size = Pt(9.5)
        ra.font.color.rgb = COLOR_PRIMARY
        for att in attachments:
            p_att = doc.add_paragraph(f"•  {att}")
            p_att.paragraph_format.space_after = Pt(2)
            for r in p_att.runs:
                r.font.size = Pt(9.5)

    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def render_arbeitsvertrag(
    branch_key: str,
    title: str,
    employer_block: str,
    employee_block: str,
    clauses: list[dict[str, str]],
    logo_bytes: bytes | None = None,
    employee_name: str = "",
) -> bytes:
    branch = get_branch(branch_key)
    doc = _configure_base_doc(branch, logo_bytes, "Personalabteilung (Vertraulich)")
    _set_hr_metadata(doc, title, employee_name=employee_name, hr_doc_type="Arbeitsvertrag")

    p_title = doc.add_paragraph()
    p_title.alignment = WD_ALIGN_PARAGRAPH.CENTER
    p_title.paragraph_format.space_before = Pt(6)
    p_title.paragraph_format.space_after = Pt(12)
    rt = p_title.add_run(title.upper())
    rt.font.size = Pt(15)
    rt.font.bold = True
    rt.font.color.rgb = COLOR_PRIMARY

    # Party comparison card
    party_tbl = doc.add_table(rows=1, cols=2)
    _remove_table_borders(party_tbl)
    c1, c2 = party_tbl.rows[0].cells
    c1.width = Cm(8.1)
    c2.width = Cm(8.5)
    _shade_cell(c1, "F4F7F8")
    _shade_cell(c2, "F4F7F8")

    p1 = c1.paragraphs[0]
    r1h = p1.add_run("Arbeitgeber:\n")
    r1h.font.bold = True
    r1h.font.size = Pt(9.5)
    r1h.font.color.rgb = COLOR_PRIMARY
    r1b = p1.add_run(employer_block)
    r1b.font.size = Pt(9.5)

    p2 = c2.paragraphs[0]
    r2h = p2.add_run("Arbeitnehmer/in:\n")
    r2h.font.bold = True
    r2h.font.size = Pt(9.5)
    r2h.font.color.rgb = COLOR_PRIMARY
    r2b = p2.add_run(employee_block)
    r2b.font.size = Pt(9.5)

    p_intro = doc.add_paragraph("wird nachfolgender Arbeitsvertrag geschlossen:")
    p_intro.paragraph_format.space_before = Pt(10)
    p_intro.paragraph_format.space_after = Pt(8)

    for cl in clauses:
        heading = (cl.get("heading") or "").strip()
        body = (cl.get("body") or "").strip()
        if heading:
            ph = doc.add_paragraph()
            ph.paragraph_format.space_before = Pt(8)
            ph.paragraph_format.space_after = Pt(3)
            rh = ph.add_run(heading)
            rh.font.size = Pt(11)
            rh.font.bold = True
            rh.font.color.rgb = COLOR_PRIMARY
        if body:
            for para in body.split("\n\n"):
                p = doc.add_paragraph(para.strip())
                p.paragraph_format.space_after = Pt(4)
                p.paragraph_format.line_spacing = 1.15

    # Signature table
    p_place = doc.add_paragraph(f"\n{branch.city}, den {dt.date.today().strftime('%d.%m.%Y')}")
    p_place.paragraph_format.space_before = Pt(14)
    p_place.paragraph_format.space_after = Pt(24)

    sig_tbl = doc.add_table(rows=1, cols=2)
    _remove_table_borders(sig_tbl)
    sc1, sc2 = sig_tbl.rows[0].cells
    sc1.width = Cm(8.3)
    sc2.width = Cm(8.3)
    sc1.paragraphs[0].add_run("_____________________________________\nArbeitgeber (Riesinger Apotheken)").font.size = Pt(9.5)
    sc2.paragraphs[0].add_run("_____________________________________\nArbeitnehmer/in").font.size = Pt(9.5)

    p_warn = doc.add_paragraph(
        "\nHinweis: Dieser Vertragsentwurf ersetzt keine individuelle arbeitsrechtliche Prüfung "
        "(z. B. aktuelle Tarifverträge ADEXA / ADA und Nachweisgesetz)."
    )
    for r in p_warn.runs:
        r.font.size = Pt(8.5)
        r.font.color.rgb = COLOR_MUTED

    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def render_arbeitszeugnis(
    branch_key: str,
    title: str,
    intro_paragraph: str,
    duties_bullets: list[str],
    evaluation_paragraphs: list[str],
    closing_paragraph: str,
    logo_bytes: bytes | None = None,
    employee_name: str = "",
) -> bytes:
    branch = get_branch(branch_key)
    doc = _configure_base_doc(branch, logo_bytes, "Personalabteilung (Vertraulich)")
    hr_type = "Zwischenzeugnis" if "zwischen" in title.lower() else "Arbeitszeugnis"
    _set_hr_metadata(doc, title, employee_name=employee_name, hr_doc_type=hr_type)

    p_title = doc.add_paragraph()
    p_title.alignment = WD_ALIGN_PARAGRAPH.CENTER
    p_title.paragraph_format.space_before = Pt(10)
    p_title.paragraph_format.space_after = Pt(14)
    rt = p_title.add_run(title.upper())
    rt.font.size = Pt(15)
    rt.font.bold = True
    rt.font.color.rgb = COLOR_PRIMARY

    p_intro = doc.add_paragraph(intro_paragraph)
    p_intro.paragraph_format.space_after = Pt(8)
    p_intro.paragraph_format.line_spacing = 1.18

    if duties_bullets:
        ph = doc.add_paragraph()
        ph.paragraph_format.space_before = Pt(6)
        ph.paragraph_format.space_after = Pt(4)
        rh = ph.add_run("Der Aufgabenbereich umfasste insbesondere:")
        rh.font.bold = True
        rh.font.color.rgb = COLOR_PRIMARY
        for item in duties_bullets:
            pb = doc.add_paragraph(f"•  {item}")
            pb.paragraph_format.left_indent = Cm(0.5)
            pb.paragraph_format.space_after = Pt(3)

    for para in evaluation_paragraphs:
        if para.strip():
            pe = doc.add_paragraph(para.strip())
            pe.paragraph_format.space_before = Pt(6)
            pe.paragraph_format.space_after = Pt(6)
            pe.paragraph_format.line_spacing = 1.18

    p_close = doc.add_paragraph(closing_paragraph)
    p_close.paragraph_format.space_before = Pt(8)
    p_close.paragraph_format.space_after = Pt(18)
    p_close.paragraph_format.line_spacing = 1.18

    p_sig = doc.add_paragraph(
        f"{branch.city}, den {dt.date.today().strftime('%d.%m.%Y')}\n\n\n"
        f"_____________________________________\n"
        f"Apothekenleitung · Riesinger Apotheken ({branch.title})"
    )
    for r in p_sig.runs:
        r.font.size = Pt(10)

    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def render_stellenbeschreibung(
    branch_key: str,
    title: str,
    meta_card: dict[str, str],
    sections: list[dict[str, Any]],
    logo_bytes: bytes | None = None,
    employee_name: str = "",
) -> bytes:
    """Render a structured corporate job description (.docx) for KI-Verwaltung."""
    branch = get_branch(branch_key)
    doc = _configure_base_doc(branch, logo_bytes, "Personalabteilung (Vertraulich)")
    _set_hr_metadata(doc, title, employee_name=employee_name, hr_doc_type="Stellenbeschreibung")

    p_title = doc.add_paragraph()
    p_title.alignment = WD_ALIGN_PARAGRAPH.CENTER
    p_title.paragraph_format.space_before = Pt(6)
    p_title.paragraph_format.space_after = Pt(12)
    rt = p_title.add_run(title.upper())
    rt.font.size = Pt(15)
    rt.font.bold = True
    rt.font.color.rgb = COLOR_PRIMARY

    if meta_card:
        tbl = doc.add_table(rows=len(meta_card), cols=2)
        _remove_table_borders(tbl)
        for idx, (k, v) in enumerate(meta_card.items()):
            c0, c1 = tbl.rows[idx].cells
            c0.width = Cm(6.0)
            c1.width = Cm(10.6)
            _shade_cell(c0, "E8F2F4" if idx % 2 == 0 else "F4F7F8")
            _shade_cell(c1, "F4F7F8" if idx % 2 == 0 else "FFFFFF")
            r0 = c0.paragraphs[0].add_run(str(k))
            r0.font.bold = True
            r0.font.size = Pt(9.5)
            r0.font.color.rgb = COLOR_PRIMARY
            r1 = c1.paragraphs[0].add_run(str(v))
            r1.font.size = Pt(9.5)

    doc.add_paragraph()
    for sec in sections:
        heading = (sec.get("heading") or "").strip()
        body = (sec.get("body") or "").strip()
        bullets = sec.get("bullets") or []
        if heading:
            ph = doc.add_paragraph()
            ph.paragraph_format.space_before = Pt(9)
            ph.paragraph_format.space_after = Pt(4)
            rh = ph.add_run(heading)
            rh.font.size = Pt(11.5)
            rh.font.bold = True
            rh.font.color.rgb = COLOR_PRIMARY
        if body:
            for para in body.split("\n\n"):
                p = doc.add_paragraph(para.strip())
                p.paragraph_format.space_after = Pt(4)
                p.paragraph_format.line_spacing = 1.15
        for item in bullets:
            pb = doc.add_paragraph(f"•  {str(item).strip()}")
            pb.paragraph_format.left_indent = Cm(0.5)
            pb.paragraph_format.space_after = Pt(2.5)

    p_adapt = doc.add_paragraph(
        "\nÄnderungsvorbehalt: Die Riesinger Apotheken behalten sich vor, diese Stellenbeschreibung "
        "im Rahmen des Direktionsrechts an aktuelle gesetzliche und betriebliche Erfordernisse anzupassen."
    )
    p_adapt.paragraph_format.space_before = Pt(10)
    for r in p_adapt.runs:
        r.font.size = Pt(9)
        r.font.color.rgb = COLOR_MUTED

    p_place = doc.add_paragraph(f"\n{branch.city}, den {dt.date.today().strftime('%d.%m.%Y')}")
    p_place.paragraph_format.space_before = Pt(10)
    p_place.paragraph_format.space_after = Pt(22)

    sig_tbl = doc.add_table(rows=1, cols=2)
    _remove_table_borders(sig_tbl)
    sc1, sc2 = sig_tbl.rows[0].cells
    sc1.width = Cm(8.3)
    sc2.width = Cm(8.3)
    sc1.paragraphs[0].add_run("_____________________________________\nStelleninhaber/in").font.size = Pt(9.5)
    sc2.paragraphs[0].add_run("_____________________________________\nApothekenleitung / Geschäftsführung").font.size = Pt(9.5)

    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()
