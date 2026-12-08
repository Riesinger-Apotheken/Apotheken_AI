from __future__ import annotations

import io
from typing import Literal

from PIL import Image
from pydantic import BaseModel, Field
from pptx import Presentation
from pptx.dml.color import RGBColor
from pptx.enum.shapes import MSO_SHAPE
from pptx.enum.text import PP_ALIGN, MSO_ANCHOR
from pptx.util import Inches, Pt

from apotheken_ai.clients.nextcloud import NextcloudClient

# Pharmacy-clean modern palette (deep apothecary teal, pharmacy red accent, slate ink)
COLOR_PRIMARY = RGBColor(0x0F, 0x4C, 0x5C)   # Deep teal
COLOR_ACCENT = RGBColor(0xC8, 0x1E, 0x32)    # Pharmacy red accent
COLOR_SOFT_BG = RGBColor(0xF4, 0xF7, 0xF8)   # Subtle off-white card fill
COLOR_CARD_BORDER = RGBColor(0xD5, 0xE0, 0xE5)
COLOR_TEXT = RGBColor(0x1E, 0x29, 0x3B)
COLOR_MUTED = RGBColor(0x64, 0x74, 0x8B)
COLOR_WHITE = RGBColor(0xFF, 0xFF, 0xFF)

FONT_FAMILY = "Calibri"
MASTER_TEMPLATE_PATH = "KI-Workspace/02_Master-Vorlagen/Riesinger-Master-16x9.pptx"


class SlideItem(BaseModel):
    layout: Literal["bullets", "two_column", "process_steps", "takeaway", "section"] = "bullets"
    title: str
    subtitle: str = ""
    bullets: list[str] = Field(default_factory=list)
    left_title: str = ""
    left_bullets: list[str] = Field(default_factory=list)
    right_title: str = ""
    right_bullets: list[str] = Field(default_factory=list)
    speaker_notes: str = ""


class PresentationSpec(BaseModel):
    title: str
    subtitle: str = "Riesinger Apotheken — Interne Fortbildung & Wissen"
    footer_label: str = "Riesinger Apotheken"
    slides: list[SlideItem]


def _extract_dominant_accent(logo_bytes: bytes | None) -> RGBColor | None:
    if not logo_bytes:
        return None
    try:
        img = Image.open(io.BytesIO(logo_bytes)).convert("RGBA").resize((48, 48))
        # Find the strongest non-white/non-black chromatic pixel cluster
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


def _add_rect(slide, left: float, top: float, width: float, height: float, fill: RGBColor, line: RGBColor | None = None):
    shape = slide.shapes.add_shape(
        MSO_SHAPE.RECTANGLE,
        Inches(left),
        Inches(top),
        Inches(width),
        Inches(height),
    )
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
):
    box = slide.shapes.add_textbox(Inches(left), Inches(top), Inches(width), Inches(height))
    tf = box.text_frame
    tf.word_wrap = True
    tf.vertical_anchor = MSO_ANCHOR.TOP
    p = tf.paragraphs[0]
    p.alignment = align
    run = p.add_run()
    run.text = text
    run.font.name = FONT_FAMILY
    run.font.size = Pt(font_size)
    run.font.bold = bold
    run.font.color.rgb = color
    return box


def _add_bullets_frame(
    slide,
    left: float,
    top: float,
    width: float,
    height: float,
    items: list[str],
    font_size: int = 18,
    color: RGBColor = COLOR_TEXT,
):
    box = slide.shapes.add_textbox(Inches(left), Inches(top), Inches(width), Inches(height))
    tf = box.text_frame
    tf.word_wrap = True
    for idx, item in enumerate(items):
        p = tf.paragraphs[0] if idx == 0 else tf.add_paragraph()
        p.space_after = Pt(10)
        p.line_spacing = 1.2
        run = p.add_run()
        run.text = f"•  {item}"
        run.font.name = FONT_FAMILY
        run.font.size = Pt(font_size)
        run.font.color.rgb = color
    return box


def _add_chrome(
    slide,
    slide_num: int,
    total_slides: int,
    accent: RGBColor,
    logo_bytes: bytes | None,
    footer_label: str,
) -> None:
    # Top slim accent bar
    _add_rect(slide, 0.0, 0.0, 13.333, 0.14, COLOR_PRIMARY)
    _add_rect(slide, 0.0, 0.14, 3.2, 0.05, accent)

    # Top-right brand logo
    if logo_bytes:
        try:
            slide.shapes.add_picture(
                io.BytesIO(logo_bytes),
                Inches(12.25),
                Inches(0.24),
                height=Inches(0.55),
            )
        except Exception:
            pass

    # Bottom footer bar
    _add_rect(slide, 0.55, 7.02, 12.23, 0.015, COLOR_CARD_BORDER)
    _add_text_box(
        slide, 0.55, 7.08, 8.0, 0.3,
        footer_label, font_size=10, color=COLOR_MUTED,
    )
    _add_text_box(
        slide, 11.2, 7.08, 1.58, 0.3,
        f"Folie {slide_num} / {total_slides}",
        font_size=10, color=COLOR_MUTED, align=PP_ALIGN.RIGHT,
    )


def render_branded_deck(spec: PresentationSpec, logo_bytes: bytes | None = None) -> bytes:
    """Render a complete 16:9 Riesinger-branded PowerPoint deck with speaker notes."""
    prs = Presentation()
    prs.slide_width = Inches(13.333)
    prs.slide_height = Inches(7.5)
    blank_layout = prs.slide_layouts[6]

    accent = _extract_dominant_accent(logo_bytes) or COLOR_ACCENT
    total_slides = 1 + len(spec.slides)

    # Slide 1: Cover Slide
    cover = prs.slides.add_slide(blank_layout)
    _add_rect(cover, 0.0, 0.0, 13.333, 7.5, COLOR_PRIMARY)
    _add_rect(cover, 0.0, 6.75, 13.333, 0.75, accent)
    if logo_bytes:
        try:
            cover.shapes.add_picture(
                io.BytesIO(logo_bytes),
                Inches(11.3),
                Inches(0.55),
                height=Inches(1.2),
            )
        except Exception:
            pass
    _add_text_box(
        cover, 0.9, 1.9, 10.6, 1.8,
        spec.title, font_size=40, bold=True, color=COLOR_WHITE,
    )
    _add_text_box(
        cover, 0.9, 4.1, 10.2, 1.1,
        spec.subtitle, font_size=20, color=RGBColor(0xE2, 0xE8, 0xF0),
    )
    _add_text_box(
        cover, 0.9, 6.92, 11.5, 0.4,
        spec.footer_label, font_size=13, bold=True, color=COLOR_WHITE,
    )
    cover.notes_slide.notes_text_frame.text = (
        f"Willkommen zur Präsentation: {spec.title}. {spec.subtitle}"
    )

    # Content Slides
    for idx, item in enumerate(spec.slides, start=2):
        slide = prs.slides.add_slide(blank_layout)

        if item.layout == "section":
            _add_rect(slide, 0.0, 0.0, 13.333, 7.5, COLOR_SOFT_BG)
            _add_rect(slide, 0.0, 0.0, 0.35, 7.5, accent)
            _add_text_box(
                slide, 1.1, 2.5, 11.2, 1.3,
                item.title, font_size=34, bold=True, color=COLOR_PRIMARY,
            )
            if item.subtitle:
                _add_text_box(
                    slide, 1.1, 3.9, 10.5, 1.0,
                    item.subtitle, font_size=20, color=COLOR_MUTED,
                )
            _add_chrome(slide, idx, total_slides, accent, logo_bytes, spec.footer_label)

        elif item.layout == "two_column":
            _add_chrome(slide, idx, total_slides, accent, logo_bytes, spec.footer_label)
            _add_text_box(slide, 0.6, 0.35, 11.2, 0.7, item.title, font_size=26, bold=True, color=COLOR_PRIMARY)
            if item.subtitle:
                _add_text_box(slide, 0.6, 0.98, 11.2, 0.4, item.subtitle, font_size=14, color=COLOR_MUTED)

            # Left & Right cards
            _add_rect(slide, 0.6, 1.55, 5.85, 5.15, COLOR_SOFT_BG, COLOR_CARD_BORDER)
            _add_rect(slide, 6.85, 1.55, 5.85, 5.15, COLOR_SOFT_BG, COLOR_CARD_BORDER)
            _add_text_box(
                slide, 0.85, 1.75, 5.35, 0.5,
                item.left_title or "Aspekt A", font_size=19, bold=True, color=accent,
            )
            _add_bullets_frame(slide, 0.85, 2.35, 5.35, 4.1, item.left_bullets or item.bullets[:4], font_size=16)
            _add_text_box(
                slide, 7.1, 1.75, 5.35, 0.5,
                item.right_title or "Aspekt B", font_size=19, bold=True, color=COLOR_PRIMARY,
            )
            _add_bullets_frame(slide, 7.1, 2.35, 5.35, 4.1, item.right_bullets or item.bullets[4:], font_size=16)

        elif item.layout == "process_steps":
            _add_chrome(slide, idx, total_slides, accent, logo_bytes, spec.footer_label)
            _add_text_box(slide, 0.6, 0.35, 11.2, 0.7, item.title, font_size=26, bold=True, color=COLOR_PRIMARY)
            if item.subtitle:
                _add_text_box(slide, 0.6, 0.98, 11.2, 0.4, item.subtitle, font_size=14, color=COLOR_MUTED)

            steps = item.bullets[:5] or ["Schritt 1", "Schritt 2", "Schritt 3"]
            n = len(steps)
            gap = 0.25
            total_w = 12.1
            card_w = (total_w - gap * (n - 1)) / n
            for s_idx, step_txt in enumerate(steps):
                x = 0.6 + s_idx * (card_w + gap)
                _add_rect(slide, x, 1.75, card_w, 4.8, COLOR_SOFT_BG, COLOR_CARD_BORDER)
                _add_rect(slide, x, 1.75, card_w, 0.58, COLOR_PRIMARY if s_idx % 2 == 0 else accent)
                _add_text_box(
                    slide, x + 0.12, 1.85, card_w - 0.24, 0.4,
                    f"Schritt {s_idx + 1}", font_size=16, bold=True, color=COLOR_WHITE, align=PP_ALIGN.CENTER,
                )
                _add_text_box(
                    slide, x + 0.16, 2.55, card_w - 0.32, 3.8,
                    step_txt, font_size=15, color=COLOR_TEXT,
                )

        elif item.layout == "takeaway":
            _add_chrome(slide, idx, total_slides, accent, logo_bytes, spec.footer_label)
            _add_text_box(slide, 0.6, 0.35, 11.2, 0.7, item.title, font_size=26, bold=True, color=COLOR_PRIMARY)
            _add_rect(slide, 0.6, 1.45, 12.1, 5.2, COLOR_PRIMARY)
            _add_rect(slide, 0.6, 1.45, 0.22, 5.2, accent)
            _add_bullets_frame(slide, 1.15, 1.85, 11.1, 4.5, item.bullets, font_size=20, color=COLOR_WHITE)

        else:  # default "bullets"
            _add_chrome(slide, idx, total_slides, accent, logo_bytes, spec.footer_label)
            _add_text_box(slide, 0.6, 0.35, 11.2, 0.7, item.title, font_size=26, bold=True, color=COLOR_PRIMARY)
            if item.subtitle:
                _add_text_box(slide, 0.6, 0.98, 11.2, 0.4, item.subtitle, font_size=15, color=COLOR_MUTED)
            _add_rect(slide, 0.6, 1.5, 12.1, 5.2, COLOR_SOFT_BG, COLOR_CARD_BORDER)
            _add_bullets_frame(slide, 0.95, 1.8, 11.4, 4.7, item.bullets, font_size=18)

        if item.speaker_notes:
            slide.notes_slide.notes_text_frame.text = item.speaker_notes

    buf = io.BytesIO()
    prs.save(buf)
    return buf.getvalue()


async def fetch_brand_logo(nc: NextcloudClient) -> bytes | None:
    for candidate in (
        "Marketing/Logos/RiesingerR.png",
        "Marketing/Logos/RiesingerR.jpg",
    ):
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
                layout="bullets",
                title="Inhaltsfolie (Standard-Aufzählung)",
                subtitle="Klar strukturiert für HV-Tisch, Labor und Team-Meetings",
                bullets=[
                    "Kernaussage 1: Prägnant formuliert (max. 1–2 Zeilen)",
                    "Kernaussage 2: Praxisbezug für Apotheker, PTA & PKA",
                    "Kernaussage 3: Direkter Verweis auf QMS / Nextcloud-SOP",
                ],
                speaker_notes="Sprechernotiz: Diese Folie dient als Vorlage für Standardinhalte.",
            ),
            SlideItem(
                layout="process_steps",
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
                layout="two_column",
                title="Zwei-Spalten-Vergleich",
                left_title="Do / Empfohlen",
                left_bullets=["Klare Checklisten nutzen", "Patienten verständlich beraten"],
                right_title="Don't / Stolperfallen",
                right_bullets=["Rückfragen ungeklärt lassen", "Dokumentation vergessen"],
                speaker_notes="Sprechernotiz: Typische Fehlerquellen direkt gegenüberstellen.",
            ),
            SlideItem(
                layout="takeaway",
                title="Merksätze für den Apothekenalltag",
                bullets=[
                    "Wichtigstes Learning für den Arbeitsalltag",
                    "Ansprechpartner & Link zur ausführlichen SOP im Riesinger-Handbuch",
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
