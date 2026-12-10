from __future__ import annotations

import io
import re
from typing import Literal

from PIL import Image
from pydantic import BaseModel, Field
from pptx import Presentation
from pptx.dml.color import RGBColor
from pptx.enum.shapes import MSO_SHAPE
from pptx.enum.text import MSO_ANCHOR, PP_ALIGN
from pptx.util import Inches, Pt

from apotheken_ai.clients.nextcloud import NextcloudClient
from apotheken_ai.templates.corporate_docx import format_branches_footer

# Pharmacy-clean executive palette
COLOR_PRIMARY = RGBColor(0x0F, 0x4C, 0x5C)       # Deep apothecary teal
COLOR_PRIMARY_DARK = RGBColor(0x08, 0x2F, 0x3A)  # Executive dark teal
COLOR_ACCENT = RGBColor(0xC8, 0x1E, 0x32)        # Pharmacy red accent
COLOR_TEAL_TINT = RGBColor(0xE8, 0xF2, 0xF4)     # Subtle teal callout tint
COLOR_SOFT_BG = RGBColor(0xF6, 0xF8, 0xFA)       # Clean light card fill
COLOR_ZEBRA = RGBColor(0xEE, 0xF4, 0xF6)         # Table zebra row
COLOR_CARD_BORDER = RGBColor(0xCF, 0xDC, 0xE2)
COLOR_TEXT = RGBColor(0x1E, 0x29, 0x3B)
COLOR_MUTED = RGBColor(0x64, 0x74, 0x8B)
COLOR_WHITE = RGBColor(0xFF, 0xFF, 0xFF)

FONT_FAMILY = "Calibri"
MASTER_TEMPLATE_PATH = "KI-Workspace/02_Master-Vorlagen/Riesinger-Master-16x9.pptx"


class SlideItem(BaseModel):
    layout: Literal[
        "callout_bullets",
        "hero_cards",
        "process_steps",
        "table",
        "two_column",
        "takeaway",
        "section",
        "bullets",
    ] = "callout_bullets"
    category_tag: str = "Riesinger Fortbildung"
    title: str
    subtitle: str = ""
    bullets: list[str] = Field(default_factory=list)
    callout_title: str = "Praxis-Tipp & Merke"
    callout_bullets: list[str] = Field(default_factory=list)
    cards: list[dict[str, str]] = Field(default_factory=list)
    table_headers: list[str] = Field(default_factory=list)
    table_rows: list[list[str]] = Field(default_factory=list)
    left_title: str = ""
    left_bullets: list[str] = Field(default_factory=list)
    right_title: str = ""
    right_bullets: list[str] = Field(default_factory=list)
    speaker_notes: str = ""


class PresentationSpec(BaseModel):
    title: str
    subtitle: str = "Riesinger Apotheken — Interne Fortbildung & Wissen"
    footer_label: str = Field(default_factory=format_branches_footer)
    slides: list[SlideItem]


def _extract_dominant_accent(logo_bytes: bytes | None) -> RGBColor | None:
    if not logo_bytes:
        return None
    try:
        img = Image.open(io.BytesIO(logo_bytes)).convert("RGBA").resize((48, 48))
        best_rgb = None
        best_score = -1
        for r, g, b, a in img.getdata():
            if a < 128:
                continue
            chroma = max(r, g, b) - min(r, g, b)
            lum = 0.299 * r + 0.587 * g + 0.114 * b
            if chroma > 60 and 35 < lum < 215 and chroma > best_score:
                best_score = chroma
                best_rgb = (r, g, b)
        if best_rgb:
            return RGBColor(*best_rgb)
    except Exception:
        return None
    return None


def _add_rect(
    slide,
    left: float,
    top: float,
    width: float,
    height: float,
    fill: RGBColor,
    line: RGBColor | None = None,
    rounded: bool = False,
):
    shape_type = MSO_SHAPE.ROUNDED_RECTANGLE if rounded else MSO_SHAPE.RECTANGLE
    shape = slide.shapes.add_shape(
        shape_type,
        Inches(left),
        Inches(top),
        Inches(width),
        Inches(height),
    )
    if rounded and shape.adjustments:
        shape.adjustments[0] = 0.04
    shape.fill.solid()
    shape.fill.fore_color.rgb = fill
    if line is None:
        shape.line.fill.background()
    else:
        shape.line.color.rgb = line
        shape.line.width = Pt(1)
    return shape


def _add_text_box(
    slide,
    left: float,
    top: float,
    width: float,
    height: float,
    text: str,
    font_size: int = 18,
    bold: bool = False,
    color: RGBColor = COLOR_TEXT,
    align: PP_ALIGN = PP_ALIGN.LEFT,
    anchor: MSO_ANCHOR = MSO_ANCHOR.TOP,
):
    box = slide.shapes.add_textbox(Inches(left), Inches(top), Inches(width), Inches(height))
    tf = box.text_frame
    tf.word_wrap = True
    tf.vertical_anchor = anchor
    p = tf.paragraphs[0]
    p.alignment = align
    run = p.add_run()
    run.text = text
    run.font.name = FONT_FAMILY
    run.font.size = Pt(font_size)
    run.font.bold = bold
    run.font.color.rgb = color
    return box


def _clean_md_bold(text: str) -> str:
    return re.sub(r"\*\*(.+?)\*\*", r"\1", text).strip()


def _add_bullets_frame(
    slide,
    left: float,
    top: float,
    width: float,
    height: float,
    items: list[str],
    font_size: int = 16,
    color: RGBColor = COLOR_TEXT,
    lead_color: RGBColor = COLOR_PRIMARY,
):
    box = slide.shapes.add_textbox(Inches(left), Inches(top), Inches(width), Inches(height))
    tf = box.text_frame
    tf.word_wrap = True
    for idx, raw_item in enumerate(items):
        item = _clean_md_bold(str(raw_item))
        p = tf.paragraphs[0] if idx == 0 else tf.add_paragraph()
        p.space_after = Pt(10)
        p.line_spacing = 1.2

        # Bold lead-in before ":" when short enough to act as a scannable label
        colon_pos = item.find(":")
        if 2 <= colon_pos <= 48:
            lead = item[: colon_pos + 1]
            rest = item[colon_pos + 1 :]
            r0 = p.add_run()
            r0.text = "▸  "
            r0.font.name = FONT_FAMILY
            r0.font.size = Pt(font_size)
            r0.font.bold = True
            r0.font.color.rgb = COLOR_ACCENT if color != COLOR_WHITE else COLOR_WHITE

            r1 = p.add_run()
            r1.text = lead
            r1.font.name = FONT_FAMILY
            r1.font.size = Pt(font_size)
            r1.font.bold = True
            r1.font.color.rgb = lead_color if color != COLOR_WHITE else COLOR_WHITE

            r2 = p.add_run()
            r2.text = rest
            r2.font.name = FONT_FAMILY
            r2.font.size = Pt(font_size)
            r2.font.color.rgb = color
        else:
            r0 = p.add_run()
            r0.text = f"▸  {item}"
            r0.font.name = FONT_FAMILY
            r0.font.size = Pt(font_size)
            r0.font.color.rgb = color
    return box


def _add_chrome(
    slide,
    slide_num: int,
    total_slides: int,
    accent: RGBColor,
    logo_bytes: bytes | None,
    footer_label: str,
    category_tag: str = "",
) -> None:
    # Subtle top header bar
    _add_rect(slide, 0.0, 0.0, 13.333, 0.11, COLOR_PRIMARY)
    _add_rect(slide, 0.0, 0.11, 3.4, 0.04, accent)

    # Category pill badge top-left
    if category_tag:
        _add_rect(slide, 0.6, 0.24, 2.8, 0.27, COLOR_TEAL_TINT, rounded=True)
        _add_text_box(
            slide, 0.65, 0.25, 2.7, 0.25,
            category_tag.upper(), font_size=9, bold=True, color=COLOR_PRIMARY,
            align=PP_ALIGN.CENTER, anchor=MSO_ANCHOR.MIDDLE,
        )

    # Top-right brand logo
    if logo_bytes:
        try:
            slide.shapes.add_picture(
                io.BytesIO(logo_bytes),
                Inches(12.25),
                Inches(0.22),
                height=Inches(0.55),
            )
        except Exception:
            pass

    # Bottom footer + progress bar
    _add_rect(slide, 0.6, 7.03, 12.13, 0.02, COLOR_CARD_BORDER)
    progress_w = max(0.4, 12.13 * (slide_num / max(1, total_slides)))
    _add_rect(slide, 0.6, 7.03, progress_w, 0.025, accent)

    _add_text_box(
        slide, 0.6, 7.09, 9.6, 0.28,
        footer_label, font_size=9, color=COLOR_MUTED,
    )
    _add_text_box(
        slide, 11.1, 7.09, 1.63, 0.28,
        f"Folie {slide_num} / {total_slides}",
        font_size=9, bold=True, color=COLOR_MUTED, align=PP_ALIGN.RIGHT,
    )


def _add_header_titles(slide, title: str, subtitle: str) -> None:
    _add_text_box(slide, 0.6, 0.54, 11.3, 0.56, title, font_size=24, bold=True, color=COLOR_PRIMARY)
    if subtitle:
        _add_text_box(slide, 0.6, 1.08, 11.4, 0.36, subtitle, font_size=13, color=COLOR_MUTED)


def _load_presentation_base(master_template_bytes: bytes | None) -> Presentation:
    """Load Riesinger Master 16:9 .pptx theme while clearing sample template slides."""
    if master_template_bytes:
        try:
            prs = Presentation(io.BytesIO(master_template_bytes))
            for idx in range(len(prs.slides) - 1, -1, -1):
                r_id = prs.slides._sldIdLst[idx].rId
                prs.part.drop_rel(r_id)
                del prs.slides._sldIdLst[idx]
            return prs
        except Exception:
            pass
    prs = Presentation()
    prs.slide_width = Inches(13.333)
    prs.slide_height = Inches(7.5)
    return prs


def render_branded_deck(
    spec: PresentationSpec,
    logo_bytes: bytes | None = None,
    master_template_bytes: bytes | None = None,
) -> bytes:
    """Render an executive 16:9 Riesinger-branded PowerPoint deck with rich visual layouts."""
    prs = _load_presentation_base(master_template_bytes)
    prs.slide_width = Inches(13.333)
    prs.slide_height = Inches(7.5)
    blank_layout = prs.slide_layouts[6] if len(prs.slide_layouts) > 6 else prs.slide_layouts[-1]

    accent = _extract_dominant_accent(logo_bytes) or COLOR_ACCENT
    total_slides = 1 + len(spec.slides)

    # Slide 1: Executive Cover
    cover = prs.slides.add_slide(blank_layout)
    _add_rect(cover, 0.0, 0.0, 13.333, 7.5, COLOR_PRIMARY_DARK)
    _add_rect(cover, 0.0, 0.0, 0.32, 7.5, accent)
    _add_rect(cover, 0.85, 1.35, 2.6, 0.34, accent, rounded=True)
    _add_text_box(
        cover, 0.85, 1.37, 2.6, 0.3,
        "RIESINGER AKADEMIE", font_size=10, bold=True, color=COLOR_WHITE,
        align=PP_ALIGN.CENTER, anchor=MSO_ANCHOR.MIDDLE,
    )
    if logo_bytes:
        try:
            cover.shapes.add_picture(
                io.BytesIO(logo_bytes),
                Inches(11.2),
                Inches(0.55),
                height=Inches(1.25),
            )
        except Exception:
            pass
    _add_text_box(
        cover, 0.85, 2.0, 10.6, 1.9,
        spec.title, font_size=38, bold=True, color=COLOR_WHITE,
    )
    _add_text_box(
        cover, 0.85, 4.15, 10.3, 1.1,
        spec.subtitle, font_size=19, color=RGBColor(0xCB, 0xD5, 0xE1),
    )
    _add_rect(cover, 0.85, 6.45, 11.6, 0.02, RGBColor(0x33, 0x66, 0x75))
    _add_text_box(
        cover, 0.85, 6.62, 11.6, 0.4,
        spec.footer_label, font_size=11, bold=True, color=RGBColor(0xE2, 0xE8, 0xF0),
    )
    cover.notes_slide.notes_text_frame.text = (
        f"Willkommen zur Schulung: {spec.title}. {spec.subtitle}"
    )

    for idx, item in enumerate(spec.slides, start=2):
        slide = prs.slides.add_slide(blank_layout)

        if item.layout == "section":
            _add_rect(slide, 0.0, 0.0, 13.333, 7.5, COLOR_SOFT_BG)
            _add_rect(slide, 0.0, 0.0, 0.32, 7.5, accent)
            _add_chrome(
                slide, idx, total_slides, accent, logo_bytes, spec.footer_label, item.category_tag
            )
            _add_text_box(
                slide, 0.9, 1.0, 11.0, 0.85,
                item.title, font_size=30, bold=True, color=COLOR_PRIMARY,
            )
            if item.subtitle:
                _add_text_box(
                    slide, 0.9, 1.85, 11.0, 0.55,
                    item.subtitle, font_size=16, color=COLOR_MUTED,
                )
            # Never leave a section slide empty if bullets/cards exist
            agenda_items = item.bullets or [c.get("title", "") for c in item.cards if c.get("title")]
            if agenda_items:
                n = min(len(agenda_items), 4)
                gap = 0.25
                w = (11.5 - gap * (n - 1)) / n
                for a_i, txt in enumerate(agenda_items[:4]):
                    x = 0.9 + a_i * (w + gap)
                    _add_rect(slide, x, 2.8, w, 3.4, COLOR_WHITE, COLOR_CARD_BORDER, rounded=True)
                    _add_rect(slide, x, 2.8, w, 0.45, COLOR_PRIMARY if a_i % 2 == 0 else accent)
                    _add_text_box(
                        slide, x + 0.15, 2.85, w - 0.3, 0.35,
                        f"0{a_i + 1}", font_size=15, bold=True, color=COLOR_WHITE,
                    )
                    _add_text_box(
                        slide, x + 0.18, 3.45, w - 0.36, 2.5,
                        _clean_md_bold(txt), font_size=15, color=COLOR_TEXT,
                    )

        elif item.layout == "hero_cards":
            _add_chrome(
                slide, idx, total_slides, accent, logo_bytes, spec.footer_label, item.category_tag
            )
            _add_header_titles(slide, item.title, item.subtitle)
            cards = item.cards[:4]
            if not cards:
                cards = [
                    {"badge": f"0{i+1}", "title": b.split(":")[0][:40], "body": b}
                    for i, b in enumerate(item.bullets[:4])
                ]
            if not cards:
                cards = [{"badge": "01", "title": item.title, "body": item.subtitle}]
            n = len(cards)
            gap = 0.25
            card_w = (12.13 - gap * (n - 1)) / n
            for c_idx, card in enumerate(cards):
                x = 0.6 + c_idx * (card_w + gap)
                _add_rect(slide, x, 1.65, card_w, 5.05, COLOR_SOFT_BG, COLOR_CARD_BORDER, rounded=True)
                header_col = COLOR_PRIMARY if c_idx % 2 == 0 else accent
                _add_rect(slide, x, 1.65, card_w, 0.56, header_col)
                badge = card.get("badge") or f"0{c_idx + 1}"
                _add_text_box(
                    slide, x + 0.18, 1.72, card_w - 0.36, 0.42,
                    f"{badge}  ·  {card.get('title', '')}"[:48],
                    font_size=14, bold=True, color=COLOR_WHITE, anchor=MSO_ANCHOR.MIDDLE,
                )
                _add_text_box(
                    slide, x + 0.2, 2.4, card_w - 0.4, 4.1,
                    _clean_md_bold(card.get("body", "")),
                    font_size=14, color=COLOR_TEXT,
                )

        elif item.layout == "table":
            _add_chrome(
                slide, idx, total_slides, accent, logo_bytes, spec.footer_label, item.category_tag
            )
            _add_header_titles(slide, item.title, item.subtitle)
            headers = item.table_headers or ["Kriterium", "Vorgabe / Detail", "Hinweis"]
            rows = item.table_rows or [
                [b.split(":")[0], b.split(":", 1)[1].strip() if ":" in b else b, ""]
                for b in item.bullets[:6]
            ]
            if rows:
                n_rows = 1 + min(len(rows), 7)
                n_cols = len(headers)
                tbl_shape = slide.shapes.add_table(
                    n_rows, n_cols, Inches(0.6), Inches(1.62), Inches(12.13), Inches(5.0)
                )
                tbl = tbl_shape.table
                # Header row
                for c_idx, h_text in enumerate(headers):
                    cell = tbl.cell(0, c_idx)
                    cell.fill.solid()
                    cell.fill.fore_color.rgb = COLOR_PRIMARY
                    cell.vertical_anchor = MSO_ANCHOR.MIDDLE
                    p = cell.text_frame.paragraphs[0]
                    r = p.add_run()
                    r.text = str(h_text)
                    r.font.name = FONT_FAMILY
                    r.font.size = Pt(14)
                    r.font.bold = True
                    r.font.color.rgb = COLOR_WHITE
                # Data rows
                for r_idx, row_vals in enumerate(rows[:7], start=1):
                    bg = COLOR_WHITE if r_idx % 2 == 1 else COLOR_ZEBRA
                    for c_idx in range(n_cols):
                        val = str(row_vals[c_idx]) if c_idx < len(row_vals) else ""
                        cell = tbl.cell(r_idx, c_idx)
                        cell.fill.solid()
                        cell.fill.fore_color.rgb = bg
                        cell.vertical_anchor = MSO_ANCHOR.MIDDLE
                        p = cell.text_frame.paragraphs[0]
                        r = p.add_run()
                        r.text = _clean_md_bold(val)
                        r.font.name = FONT_FAMILY
                        r.font.size = Pt(13)
                        r.font.bold = c_idx == 0
                        r.font.color.rgb = COLOR_PRIMARY if c_idx == 0 else COLOR_TEXT

        elif item.layout == "two_column":
            _add_chrome(
                slide, idx, total_slides, accent, logo_bytes, spec.footer_label, item.category_tag
            )
            _add_header_titles(slide, item.title, item.subtitle)
            card_lines = [
                f"{c.get('title', '').strip()}: {c.get('body', '').strip()}".strip(": ")
                for c in item.cards
                if c.get("title") or c.get("body")
            ]
            pool = item.bullets or card_lines
            mid = max(1, (len(pool) + 1) // 2)
            left_items = item.left_bullets or pool[:mid]
            right_items = item.right_bullets or pool[mid:] or item.callout_bullets
            _add_rect(slide, 0.6, 1.62, 5.85, 5.1, COLOR_SOFT_BG, COLOR_CARD_BORDER, rounded=True)
            _add_rect(slide, 6.88, 1.62, 5.85, 5.1, COLOR_SOFT_BG, COLOR_CARD_BORDER, rounded=True)
            _add_rect(slide, 0.6, 1.62, 5.85, 0.5, COLOR_PRIMARY)
            _add_rect(slide, 6.88, 1.62, 5.85, 0.5, accent)
            _add_text_box(
                slide, 0.85, 1.67, 5.35, 0.4,
                item.left_title or "Praxis-Standard", font_size=16, bold=True, color=COLOR_WHITE,
                anchor=MSO_ANCHOR.MIDDLE,
            )
            _add_bullets_frame(slide, 0.85, 2.3, 5.35, 4.2, left_items, font_size=15)
            _add_text_box(
                slide, 7.13, 1.67, 5.35, 0.4,
                item.right_title or "Wichtige Hinweise / Stolperfallen", font_size=16, bold=True,
                color=COLOR_WHITE, anchor=MSO_ANCHOR.MIDDLE,
            )
            _add_bullets_frame(slide, 7.13, 2.3, 5.35, 4.2, right_items, font_size=15)

        elif item.layout == "process_steps":
            _add_chrome(
                slide, idx, total_slides, accent, logo_bytes, spec.footer_label, item.category_tag
            )
            _add_header_titles(slide, item.title, item.subtitle)
            card_steps = [
                f"{c.get('title', '').strip()}: {c.get('body', '').strip()}".strip(": ")
                for c in item.cards
                if c.get("title") or c.get("body")
            ]
            steps = (item.bullets or card_steps)[:5] or ["Vorbereitung", "Durchführung", "Dokumentation"]
            n = len(steps)
            gap = 0.22
            card_w = (12.13 - gap * (n - 1)) / n
            for s_idx, step_txt in enumerate(steps):
                x = 0.6 + s_idx * (card_w + gap)
                _add_rect(slide, x, 1.68, card_w, 4.25, COLOR_SOFT_BG, COLOR_CARD_BORDER, rounded=True)
                _add_rect(slide, x, 1.68, card_w, 0.56, COLOR_PRIMARY if s_idx % 2 == 0 else accent)
                _add_text_box(
                    slide, x + 0.12, 1.74, card_w - 0.24, 0.44,
                    f"Schritt {s_idx + 1}", font_size=15, bold=True, color=COLOR_WHITE,
                    align=PP_ALIGN.CENTER, anchor=MSO_ANCHOR.MIDDLE,
                )
                _add_text_box(
                    slide, x + 0.16, 2.4, card_w - 0.32, 3.35,
                    _clean_md_bold(step_txt), font_size=14, color=COLOR_TEXT,
                )
            # Bottom summary callout strip
            tip_txt = (
                item.callout_bullets[0]
                if item.callout_bullets
                else "Qualitätssicherung: Alle Schritte vollständig im System und auf dem Formular dokumentieren."
            )
            _add_rect(slide, 0.6, 6.1, 12.13, 0.68, COLOR_TEAL_TINT, COLOR_CARD_BORDER, rounded=True)
            _add_text_box(
                slide, 0.85, 6.18, 11.6, 0.52,
                f"Merke: {_clean_md_bold(tip_txt)}", font_size=13, bold=True, color=COLOR_PRIMARY,
                anchor=MSO_ANCHOR.MIDDLE,
            )

        elif item.layout == "takeaway":
            _add_chrome(
                slide, idx, total_slides, accent, logo_bytes, spec.footer_label, item.category_tag
            )
            _add_header_titles(slide, item.title, item.subtitle)
            takeaway_items = item.bullets or [
                f"{c.get('title', '').strip()}: {c.get('body', '').strip()}".strip(": ")
                for c in item.cards
                if c.get("title") or c.get("body")
            ] or item.callout_bullets or [item.subtitle or item.title]
            _add_rect(slide, 0.6, 1.6, 12.13, 5.15, COLOR_PRIMARY_DARK, rounded=True)
            _add_rect(slide, 0.6, 1.6, 0.24, 5.15, accent)
            _add_bullets_frame(
                slide, 1.15, 1.95, 11.1, 4.5, takeaway_items, font_size=18, color=COLOR_WHITE
            )

        else:  # "callout_bullets" (and legacy "bullets" upgraded to split layout if callout exists)
            _add_chrome(
                slide, idx, total_slides, accent, logo_bytes, spec.footer_label, item.category_tag
            )
            _add_header_titles(slide, item.title, item.subtitle)
            has_callout = bool(item.callout_bullets) or item.layout == "callout_bullets"
            if has_callout:
                _add_rect(slide, 0.6, 1.62, 7.8, 5.12, COLOR_SOFT_BG, COLOR_CARD_BORDER, rounded=True)
                _add_bullets_frame(slide, 0.88, 1.88, 7.25, 4.6, item.bullets, font_size=16)

                _add_rect(slide, 8.65, 1.62, 4.08, 5.12, COLOR_TEAL_TINT, COLOR_PRIMARY, rounded=True)
                _add_rect(slide, 8.65, 1.62, 4.08, 0.52, accent)
                _add_text_box(
                    slide, 8.85, 1.67, 3.68, 0.42,
                    item.callout_title or "Praxis-Tipp", font_size=15, bold=True, color=COLOR_WHITE,
                    anchor=MSO_ANCHOR.MIDDLE,
                )
                side_items = item.callout_bullets or [
                    "Dokumentation direkt nach Vorgang abschließen.",
                    "Bei Unsicherheit kurz Rücksprache mit Apotheker/in halten.",
                ]
                _add_bullets_frame(
                    slide, 8.85, 2.32, 3.68, 4.2, side_items, font_size=14, lead_color=COLOR_ACCENT
                )
            else:
                _add_rect(slide, 0.6, 1.62, 12.13, 5.12, COLOR_SOFT_BG, COLOR_CARD_BORDER, rounded=True)
                _add_bullets_frame(slide, 0.92, 1.9, 11.5, 4.6, item.bullets, font_size=17)

        if item.speaker_notes:
            slide.notes_slide.notes_text_frame.text = item.speaker_notes

    buf = io.BytesIO()
    prs.save(buf)
    return buf.getvalue()


async def fetch_brand_logo(nc: NextcloudClient) -> bytes | None:
    for candidate in ("Marketing/Logos/RiesingerR.png", "Marketing/Logos/RiesingerR.jpg"):
        try:
            return await nc.download_bytes(candidate)
        except Exception:
            continue
    return None


async def ensure_master_template(nc: NextcloudClient, force: bool = False) -> str:
    """Create and upload Riesinger-Master-16x9.pptx if missing (or when force=True)."""
    if not force and await nc.exists(MASTER_TEMPLATE_PATH):
        return MASTER_TEMPLATE_PATH

    logo_bytes = await fetch_brand_logo(nc)
    spec = PresentationSpec(
        title="Riesinger Apotheken — Master-Vorlage 16:9",
        subtitle="Standardisiertes Design für Fortbildungen, pDL-Schulungen & Team-Briefings",
        slides=[
            SlideItem(
                layout="callout_bullets",
                category_tag="Standard-Layout",
                title="Inhaltsfolie mit Praxis-Sidebar",
                subtitle="Klar strukturiert für HV-Tisch, Labor und Team-Meetings",
                bullets=[
                    "Kernaussage 1: Prägnant formuliert (max. 1–2 Zeilen)",
                    "Kernaussage 2: Praxisbezug für Apotheker, PTA & PKA",
                    "Kernaussage 3: Direkter Verweis auf QMS / Nextcloud-SOP",
                ],
                callout_title="Merksatz",
                callout_bullets=["Kurzcheck für das Tagesgeschäft.", "Zuständigkeiten eindeutig festhalten."],
                speaker_notes="Sprechernotiz: Diese Folie dient als Vorlage für Standardinhalte.",
            ),
            SlideItem(
                layout="process_steps",
                category_tag="Workflow",
                title="Prozess-Folie (Schritt-für-Schritt-Ablauf)",
                subtitle="Ideal für neue Abläufe, pDL-Workflows und Einarbeitung",
                bullets=[
                    "Vorbereitung & Check am HV-Tisch",
                    "Durchführung & Dokumentation",
                    "Qualitätskontrolle & Abschluss",
                ],
                speaker_notes="Sprechernotiz: Prozessschritte kurz und handlungsorientiert vorstellen.",
            ),
            SlideItem(
                layout="table",
                category_tag="Übersicht",
                title="Tabellen-Layout für Grenzwerte & Rollen",
                table_headers=["Bereich", "Zuständig", "Vorgabe"],
                table_rows=[
                    ["Beratung", "Apotheker / PTA", "Nach QMS-Checkliste"],
                    ["Abrechnung", "PKA / PTA", "Beleg elektronisch erfassen"],
                ],
                speaker_notes="Sprechernotiz: Tabellarische Übersicht für schnelle Orientierung.",
            ),
            SlideItem(
                layout="takeaway",
                category_tag="Fazit",
                title="Merksätze für den Apothekenalltag",
                bullets=[
                    "Wichtigstes Learning: Direkt im Team umsetzen",
                    "Ansprechpartner: Link zur ausführlichen SOP im Riesinger-Handbuch",
                ],
                speaker_notes="Sprechernotiz: Zusammenfassung und offene Fragen im Team klären.",
            ),
        ],
    )
    pptx_bytes = render_branded_deck(spec, logo_bytes=logo_bytes)
    await nc.upload_bytes(
        MASTER_TEMPLATE_PATH,
        pptx_bytes,
        content_type="application/vnd.openxmlformats-officedocument.presentationml.presentation",
    )
    return MASTER_TEMPLATE_PATH
