from __future__ import annotations

import base64
import datetime as dt
import io
import logging
import math
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from docx import Document as DocxDocument
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.shared import Cm, Pt, RGBColor as DocxRGB
from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageFont

from apotheken_ai.clients.nextcloud import NextcloudClient
from apotheken_ai.orchestrator.workflows.content_pack_schemas import (
    FacebookPackSpec,
    GoogleBusinessPostSpec,
    InstagramPackSpec,
    NewsArticleInput,
    ShortScene,
    ShortVideoSpec,
    StaffTrainingScriptSpec,
)
from apotheken_ai.templates.corporate_docx import (
    RIESINGER_BRANCHES,
    format_branches_footer,
)
from apotheken_ai.templates.master_pptx import (
    PresentationSpec,
    SlideItem,
    render_branded_deck,
)

logger = logging.getLogger(__name__)

# Brand palette matching Riesinger corporate templates
HEX_PRIMARY = (15, 76, 92)          # #0F4C5C Deep apothecary teal
HEX_PRIMARY_DARK = (8, 47, 58)      # #082F3A Executive dark teal
HEX_PRIMARY_MID = (24, 106, 126)    # #186A7E Mid teal accent
HEX_ACCENT = (200, 30, 50)          # #C81E32 Pharmacy red
HEX_TEAL_TINT = (232, 242, 244)     # #E8F2F4 Soft teal tint
HEX_SOFT_BG = (246, 248, 250)       # #F6F8FA Clean light card
HEX_BORDER = (207, 220, 226)        # #CFDCE2 Subtle card border
HEX_TEXT = (30, 41, 59)             # #1E293B Dark slate text
HEX_MUTED = (100, 116, 139)         # #64748B Muted slate
HEX_WHITE = (255, 255, 255)
HEX_GOLD_SOFT = (254, 243, 199)     # #FEF3C7 Soft warning tint

BRAND_LOGO_CANDIDATES = (
    "Marketing/Logos/RiesingerR.png",
    "Marketing/Logos/RiesingerR.jpg",
)
BRAND_BG_CANDIDATES = ("Marketing/Logos/Hintergrund.png",)
VOICE_SAMPLE_CANDIDATES = (
    "sebastian_stimme.wav",
    "sebastian_stimme.mp3",
    "sebastian_stimme.m4a",
    "sebastian_stimme.ogg",
    "sebastian_stimme.flac",
)

_FONT_REGULAR_PATHS = (
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
)
_FONT_BOLD_PATHS = (
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
)
_FONT_ITALIC_PATHS = (
    "/usr/share/fonts/truetype/liberation/LiberationSans-Italic.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Oblique.ttf",
)

VOICE_RECORDING_SCRIPT_MD = """# Stimmprobe für Riesinger Shorts (Voice Cloning via Lemonade OpenMOSS-TTS)

## Ablageort in Nextcloud
Speichere die fertige Aufnahme einfach unter genau diesem Pfad ab:

`KI-Workspace/02_Master-Vorlagen/Stimmprobe/sebastian_stimme.wav`

*(Unterstützt werden `.wav`, `.mp3`, `.m4a`, `.ogg`, `.flac` — die Pipeline wandelt sie automatisch per `ffmpeg` in sauberes 24 kHz Mono-PCM-WAV um. Sobald eine Datei dort liegt, nutzt jedes neue Short-Video automatisch deine Stimme statt der synthetischen Standardstimme!)*

---

## Aufnahme-Tipps (für bestmöglichen Klon in 25–30 Sekunden)
- **Dauer:** ideal **20 bis 30 Sekunden** am Stück (nicht länger als nötig, ohne lange Pausen).
- **Raum:** ruhiger Raum ohne Hall (z. B. kleines Büro, geschlossenes Fenster, Vorhang/Regal im Hintergrund).
- **Mikrofon:** Handy (Sprachmemos / Diktiergerät) ca. **15–20 cm** leicht seitlich vor dem Mund — kein Headset-Rauschen, keine Musik im Hintergrund.
- **Stimmführung:** ruhig, freundlich, klar artikuliert — exakt so, wie du einen Patienten am HV-Tisch beraten würdest.
- **Versprecher:** einfach kurz neu starten, damit die Probe makellos ist.

---

## Genau dieser Text (laut & entspannt vorlesen, ~25 Sekunden)

> Hallo und herzlich willkommen bei den Riesinger Apotheken in Wertingen, Dillingen, Gundelfingen, Meitingen, Buttenwiesen und Altenmünster.
> Viele Patientinnen und Patienten fragen uns täglich: Worauf sollte ich bei Vitamin D, Allergien oder meinem E-Rezept wirklich achten?
> Unser Tipp aus der Praxis: Nehmen Sie sich eine Minute Zeit für fundierte Fakten – wir beraten Sie gerne persönlich vor Ort.
> Und denken Sie daran: Bei anhaltenden Beschwerden hilft Ihnen Ihr Arzt oder unser pharmazeutisches Team zuverlässig weiter.

---

## Warum genau diese Sätze?
- Deckt alle wichtigen **deutschen Vokale & Umlaute** (`ä, ö, ü, ß, ei, eu, au`) sowie Zischlaute (`sch, ch, z`) ab.
- Enthält echte **Apotheken- und Ortsnamen** (`Wertingen, Dillingen, Gundelfingen, Meitingen, Buttenwiesen, Altenmünster, Vitamin D, E-Rezept`).
- Hat eine natürliche Mischung aus **Begrüßung, Frage, Praxis-Tipp und seriösem Abschluss** — dadurch klingt die geklonte Stimme bei Hooks, Fakten und CTAs besonders lebendig.
"""

CONTENT_SCAFFOLD_DOCS: dict[str, str] = {
    "01_Instagram_Karussell_Scaffold.md": """# Master-Scaffold: Instagram-Karussell (1080×1350, 4:5 Hochformat)

**Zweck:** Feste, reproduzierbare Struktur für jedes neue Website-News-Thema. Die KI füllt nur kurze Text-Slots (JSON); Design, Logo (`Marketing/Logos/RiesingerR.png`), Farben (`#0F4C5C` / `#C81E32`) und Zeilenumbrüche werden deterministisch per Pillow gerendert.

## Folienstruktur (genau 5 Slides)
1. **Cover (`instagram_slide_01_cover.png`)**: Themen-Badge + starker Hook (max. 65 Zeichen) + 1 Satz Nutzen.
2. **Fakt (`instagram_slide_02_fact.png`)**: Headline + 3 knappe Kernaussagen.
3. **Praxis-Tipp (`instagram_slide_03_tip.png`)**: Headline + 3 konkrete Alltagstipps.
4. **Sicherheit / Arzt (`instagram_slide_04_check.png`)**: Wann ärztlicher Rat wichtig ist (HWG-konform).
5. **CTA (`instagram_slide_05_cta.png`)**: „Persönlich für Sie da“ + Verweis auf `riesinger24.de` + 6 Standorte.

## Compliance (HWG / YMYL)
- Keine Heilversprechen, keine Diagnosen, keine erfundenen Zahlen/PZNs.
- Max. 8–10 Wörter pro Headline, max. 12 Wörter pro Bullet.
""",
    "02_Facebook_Post_Scaffold.md": """# Master-Scaffold: Facebook-Beitrag & Link-Karte (1200×630)

**Zweck:** Ruhiger, vertrauenswürdiger Informationspost für lokale Patienten & Familien (30–75 Jahre) inkl. gebrandeter OpenGraph-Vorschaukarte (`facebook_card.png`).

## Struktur
- **Link-Karte (`facebook_card.png`)**: Kicker (`RIESINGER RATGEBER`), Headline (max. 75 Zeichen), 3 kompakte Highlights, Riesinger-Logo & 6 Standorte.
- **Post-Text**: 110–170 Wörter, klare Absätze, max. 2–3 dezente Emojis, Aufruf zur persönlichen Beratung.
- **Erster Kommentar**: Direkter Link zum vollständigen Artikel auf `riesinger24.de/news/...` (bessere organische Reichweite).
""",
    "03_Short_Video_Scaffold.md": """# Master-Scaffold: Hochformat-Short (1080×1920, Reels / Shorts)

**Zweck:** Deterministisch gerendertes 35–50-Sekunden-Video (`short_video.mp4`, H.264 + AAC, 30 fps) mit Voiceover (`OpenMOSS-TTS` / Stimmklon oder `kokoro-german`-Fallback), normalisiertem Ton (`-16 LUFS`) und eingebrannten Untertiteln (`.ass` + `.srt`).

## 5-Szenen-Aufbau (Safe Zones beachtet!)
- Oben `180 px`, unten `420 px` und rechts `120 px` bleiben frei für Plattform-Buttons.
1. **Hook** (ca. 6 s) — direkte Alltagsfrage
2. **Fakt** (ca. 10 s) — wichtigster Hintergrund
3. **Apotheken-Tipp** (ca. 10 s) — konkreter Praxistipp
4. **Sicherheit** (ca. 8 s) — Grenze der Selbstmedikation
5. **CTA** (ca. 7 s) — Riesinger Apotheken & `riesinger24.de`

## TTS-Regeln
- Keine Emojis oder Sonderzeichen im `spoken_text`.
- Abkürzungen ausgeschrieben (`zum Beispiel`, `Internationale Einheiten`, `Mikrogramm`).
""",
    "04_Mitarbeiter_Schulung_Scaffold.md": """# Master-Scaffold: Interne 10-Minuten-Mitarbeiterschulung

**Zweck:** Sofort einsetzbares Morgen-Briefing für Apotheker, PTA & PKA, sobald ein neuer Website-Ratgeber entsteht. Erzeugt automatisch:
- `mitarbeiter_schulung_skript.md` (Moderationsleitfaden, HV-Dialoge, Red Flags, Kurz-Quiz — mit `Freigegeben`-Tag direkt ins Riesinger-Handbuch & RAG!)
- `mitarbeiter_schulung_handout.docx` (druckbares DIN-A4-Handout für das HV-Team)
- `mitarbeiter_schulung_folien.pptx` (kompaktes 16:9-Team-Deck im Riesinger-Design)
""",
    "05_Stimmprobe_Aufnahmetext.md": VOICE_RECORDING_SCRIPT_MD,
    "06_Google_Unternehmensprofil_Scaffold.md": """# Master-Scaffold: Google Unternehmensprofil (1200×900, 4:3)

**Zweck:** Sachlicher Local Post für alle 6 Riesinger Standorte (Wertingen, Dillingen, Gundelfingen, Meitingen, Buttenwiesen, Medipoint Altenmünster) inkl. gebrandeter 4:3-Grafik (`google_card.png`) und `MEHR ERFAHREN`-Link zum Ratgeber.

## Regeln
- 80–140 Wörter, ruhig & lokal nützlich, ohne Hashtag-Flut.
- Hinweis auf persönliche Beratung vor Ort und ärztliche Abklärung bei anhaltenden Beschwerden.
""",
}


def _find_font_path(candidates: tuple[str, ...]) -> str | None:
    for p in candidates:
        if Path(p).exists():
            return p
    return None


def _load_font(size: int, *, bold: bool = False, italic: bool = False) -> ImageFont.ImageFont | ImageFont.FreeTypeFont:
    cands = _FONT_BOLD_PATHS if bold else (_FONT_ITALIC_PATHS if italic else _FONT_REGULAR_PATHS)
    fp = _find_font_path(cands) or _find_font_path(_FONT_REGULAR_PATHS)
    if fp:
        return ImageFont.truetype(fp, size=size)
    return ImageFont.load_default()


def _text_width(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.ImageFont | ImageFont.FreeTypeFont) -> float:
    bbox = draw.textbbox((0, 0), text, font=font)
    return float(bbox[2] - bbox[0])


def _wrap_text(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.ImageFont | ImageFont.FreeTypeFont,
    max_width: int,
) -> list[str]:
    words = (text or "").split()
    if not words:
        return []
    lines: list[str] = []
    current = ""
    for word in words:
        candidate = word if not current else f"{current} {word}"
        if _text_width(draw, candidate, font) <= max_width:
            current = candidate
        else:
            if current:
                lines.append(current)
            if _text_width(draw, word, font) <= max_width:
                current = word
            else:
                # Hard-break exceptionally long single tokens
                buf = ""
                for ch in word:
                    if buf and _text_width(draw, buf + ch, font) > max_width:
                        lines.append(buf)
                        buf = ch
                    else:
                        buf += ch
                current = buf
    if current:
        lines.append(current)
    return lines


def _fit_text_block(
    draw: ImageDraw.ImageDraw,
    text: str,
    *,
    max_width: int,
    max_height: int,
    start_size: int,
    min_size: int,
    bold: bool = False,
    italic: bool = False,
    line_spacing: float = 1.24,
) -> tuple[ImageFont.ImageFont | ImageFont.FreeTypeFont, list[str], int]:
    for sz in range(start_size, min_size - 1, -2):
        font = _load_font(sz, bold=bold, italic=italic)
        lines = _wrap_text(draw, text, font, max_width)
        line_h = int(sz * line_spacing)
        total_h = len(lines) * line_h
        if total_h <= max_height:
            return font, lines, line_h
    font = _load_font(min_size, bold=bold, italic=italic)
    lines = _wrap_text(draw, text, font, max_width)
    line_h = int(min_size * line_spacing)
    max_lines = max(1, max_height // max(1, line_h))
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        lines[-1] = lines[-1].rstrip(" .,-;:") + "…"
    return font, lines, line_h


def _make_canvas(
    width: int,
    height: int,
    *,
    dark: bool,
    bg_bytes: bytes | None,
) -> Image.Image:
    base_color = HEX_PRIMARY_DARK if dark else HEX_SOFT_BG
    canvas = Image.new("RGBA", (width, height), (*base_color, 255))

    if bg_bytes:
        try:
            bg = Image.open(io.BytesIO(bg_bytes)).convert("RGBA")
            scale = max(width / bg.width, height / bg.height)
            nw, nh = max(1, int(bg.width * scale)), max(1, int(bg.height * scale))
            bg = bg.resize((nw, nh), Image.Resampling.LANCZOS)
            left = (nw - width) // 2
            top = (nh - height) // 2
            bg = bg.crop((left, top, left + width, top + height))
            bg = bg.filter(ImageFilter.GaussianBlur(radius=20))
            if dark:
                bg = ImageEnhance.Brightness(bg).enhance(0.28)
                overlay = Image.new("RGBA", (width, height), (*HEX_PRIMARY_DARK, 236))
            else:
                bg = ImageEnhance.Brightness(bg).enhance(1.06)
                overlay = Image.new("RGBA", (width, height), (246, 249, 251, 244))
            canvas = Image.alpha_composite(bg, overlay)
        except Exception as exc:
            logger.debug("Brand background fallback: %s", exc)

    # Subtle decorative geometric rings for clean modern pharmacy branding
    decor = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    dd = ImageDraw.Draw(decor)
    if dark:
        dd.ellipse(
            (width - 420, -180, width + 220, 460),
            fill=(*HEX_PRIMARY_MID, 65),
        )
        dd.ellipse(
            (-240, height - 360, 320, height + 200),
            fill=(*HEX_ACCENT, 45),
        )
    else:
        dd.ellipse(
            (width - 360, -160, width + 180, 380),
            fill=(*HEX_TEAL_TINT, 190),
        )
        dd.ellipse(
            (-220, height - 260, 260, height + 220),
            fill=(*HEX_TEAL_TINT, 140),
        )
    return Image.alpha_composite(canvas, decor)


def _paste_logo_badge(
    canvas: Image.Image,
    logo_bytes: bytes | None,
    *,
    x: int,
    y: int,
    size: int,
    with_backing: bool = True,
) -> None:
    if not logo_bytes:
        return
    try:
        logo = Image.open(io.BytesIO(logo_bytes)).convert("RGBA")
        if with_backing:
            badge = Image.new("RGBA", (size, size), (0, 0, 0, 0))
            bd = ImageDraw.Draw(badge)
            bd.rounded_rectangle((0, 0, size - 1, size - 1), radius=int(size * 0.22), fill=(255, 255, 255, 250))
            inner = int(size * 0.78)
            logo_fit = logo.copy()
            logo_fit.thumbnail((inner, inner), Image.Resampling.LANCZOS)
            ox = (size - logo_fit.width) // 2
            oy = (size - logo_fit.height) // 2
            badge.alpha_composite(logo_fit, (ox, oy))
            canvas.alpha_composite(badge, (x, y))
        else:
            logo_fit = logo.copy()
            logo_fit.thumbnail((size, size), Image.Resampling.LANCZOS)
            canvas.alpha_composite(logo_fit, (x, y))
    except Exception as exc:
        logger.debug("Logo paste skipped: %s", exc)


def _draw_pill(
    draw: ImageDraw.ImageDraw,
    *,
    x: int,
    y: int,
    text: str,
    fill: tuple[int, int, int],
    text_color: tuple[int, int, int],
    font_size: int = 24,
    pad_x: int = 24,
    pad_y: int = 12,
) -> int:
    font = _load_font(font_size, bold=True)
    bbox = draw.textbbox((0, 0), text, font=font)
    tw = bbox[2] - bbox[0]
    th = bbox[3] - bbox[1]
    w = tw + pad_x * 2
    h = th + pad_y * 2
    draw.rounded_rectangle((x, y, x + w, y + h), radius=h // 2, fill=fill)
    draw.text((x + pad_x, y + pad_y - bbox[1]), text, font=font, fill=text_color)
    return h


def _draw_bullets(
    draw: ImageDraw.ImageDraw,
    items: list[str],
    *,
    x: int,
    y: int,
    width: int,
    max_bottom: int,
    start_size: int = 34,
    min_size: int = 24,
    text_color: tuple[int, int, int] = HEX_TEXT,
    dot_color: tuple[int, int, int] = HEX_ACCENT,
    gap_y: int = 28,
) -> int:
    clean = [it.strip() for it in items if it and it.strip()]
    if not clean:
        return y
    avail_h = max(80, max_bottom - y)
    # Pick largest font that fits all bullets cleanly
    chosen_size = min_size
    chosen_wrapped: list[list[str]] = []
    chosen_lh = int(min_size * 1.28)
    for sz in range(start_size, min_size - 1, -2):
        f = _load_font(sz, bold=False)
        lh = int(sz * 1.28)
        wrapped = [_wrap_text(draw, it, f, width - 54) for it in clean]
        total_h = sum(len(w) * lh for w in wrapped) + gap_y * max(0, len(wrapped) - 1)
        if total_h <= avail_h:
            chosen_size = sz
            chosen_wrapped = wrapped
            chosen_lh = lh
            break
    if not chosen_wrapped:
        f = _load_font(min_size, bold=False)
        chosen_wrapped = [_wrap_text(draw, it, f, width - 54)[:3] for it in clean]
        chosen_lh = int(min_size * 1.25)

    font = _load_font(chosen_size, bold=False)
    cur_y = y
    for lines in chosen_wrapped:
        if cur_y + chosen_lh > max_bottom:
            break
        dot_r = max(7, chosen_size // 4)
        cy = cur_y + chosen_lh // 2
        draw.ellipse((x, cy - dot_r, x + dot_r * 2, cy + dot_r), fill=dot_color)
        for line in lines:
            if cur_y + chosen_lh > max_bottom:
                break
            draw.text((x + dot_r * 2 + 22, cur_y), line, font=font, fill=text_color)
            cur_y += chosen_lh
        cur_y += gap_y
    return cur_y


def _branches_short_line() -> str:
    return " · ".join(dict.fromkeys(b.city.split(" ")[0] for b in RIESINGER_BRANCHES.values()))


def render_instagram_carousel_pngs(
    spec: InstagramPackSpec,
    *,
    logo_bytes: bytes | None = None,
    bg_bytes: bytes | None = None,
) -> list[tuple[str, bytes]]:
    """Render 1080x1350 branded Instagram carousel PNG slides."""
    W, H = 1080, 1350
    total = len(spec.slides)
    outputs: list[tuple[str, bytes]] = []

    for idx, slide in enumerate(spec.slides, start=1):
        is_dark = slide.slide_type in ("cover", "cta")
        canvas = _make_canvas(W, H, dark=is_dark, bg_bytes=bg_bytes)
        draw = ImageDraw.Draw(canvas)

        # Top stripe
        draw.rectangle((0, 0, W, 18), fill=HEX_ACCENT if is_dark else HEX_PRIMARY)
        draw.rectangle((0, 0, 320, 18), fill=HEX_PRIMARY_MID if is_dark else HEX_ACCENT)

        # Logo top-right
        _paste_logo_badge(canvas, logo_bytes, x=W - 188, y=56, size=116, with_backing=True)

        # Top-left badge pill
        pill_fill = HEX_ACCENT if is_dark else HEX_TEAL_TINT
        pill_fg = HEX_WHITE if is_dark else HEX_PRIMARY
        pill_h = _draw_pill(
            draw, x=72, y=72, text=slide.badge or "APOTHEKEN-TIPP", fill=pill_fill, text_color=pill_fg, font_size=24
        )

        # Brand label
        brand_font = _load_font(22, bold=True)
        draw.text(
            (72, 72 + pill_h + 18),
            "RIESINGER APOTHEKEN",
            font=brand_font,
            fill=(203, 213, 225) if is_dark else HEX_MUTED,
        )

        if slide.slide_type == "cover":
            hl_font, hl_lines, hl_lh = _fit_text_block(
                draw, slide.headline, max_width=W - 144, max_height=460, start_size=74, min_size=46, bold=True, line_spacing=1.18
            )
            cur_y = 330
            for ln in hl_lines:
                draw.text((72, cur_y), ln, font=hl_font, fill=HEX_WHITE)
                cur_y += hl_lh
            draw.rounded_rectangle((72, cur_y + 22, 232, cur_y + 34), radius=6, fill=HEX_ACCENT)
            if slide.subtext:
                sf, s_lines, s_lh = _fit_text_block(
                    draw, slide.subtext, max_width=W - 144, max_height=220, start_size=36, min_size=26, line_spacing=1.3
                )
                sy = cur_y + 70
                for ln in s_lines:
                    draw.text((72, sy), ln, font=sf, fill=(226, 232, 240))
                    sy += s_lh
            # Swipe hint
            _draw_pill(
                draw, x=72, y=H - 220, text="WEITERWISCHEN  →", fill=HEX_WHITE, text_color=HEX_PRIMARY_DARK, font_size=24, pad_x=28, pad_y=14
            )
        elif slide.slide_type == "cta":
            hl_font, hl_lines, hl_lh = _fit_text_block(
                draw, slide.headline, max_width=W - 144, max_height=310, start_size=68, min_size=44, bold=True, line_spacing=1.18
            )
            cur_y = 300
            for ln in hl_lines:
                draw.text((72, cur_y), ln, font=hl_font, fill=HEX_WHITE)
                cur_y += hl_lh
            if slide.subtext:
                sf, s_lines, s_lh = _fit_text_block(
                    draw, slide.subtext, max_width=W - 144, max_height=180, start_size=36, min_size=26, line_spacing=1.28
                )
                cur_y += 28
                for ln in s_lines:
                    draw.text((72, cur_y), ln, font=sf, fill=(226, 232, 240))
                    cur_y += s_lh
            if slide.bullets:
                card_top = max(cur_y + 40, 680)
                draw.rounded_rectangle((72, card_top, W - 72, H - 190), radius=34, fill=(15, 76, 92, 235), outline=(103, 162, 178, 255), width=2)
                _draw_bullets(
                    draw,
                    slide.bullets,
                    x=116,
                    y=card_top + 48,
                    width=W - 232,
                    max_bottom=H - 230,
                    start_size=33,
                    min_size=24,
                    text_color=HEX_WHITE,
                    dot_color=HEX_ACCENT,
                )
            _draw_pill(
                draw, x=72, y=H - 160, text="RIESINGER24.DE/NEWS", fill=HEX_ACCENT, text_color=HEX_WHITE, font_size=26, pad_x=30, pad_y=14
            )
        else:
            # Content card slides (fact, tip, check)
            dot_col = HEX_ACCENT if slide.slide_type == "check" else HEX_PRIMARY
            hl_font, hl_lines, hl_lh = _fit_text_block(
                draw, slide.headline, max_width=W - 144, max_height=240, start_size=56, min_size=38, bold=True, line_spacing=1.18
            )
            cur_y = 250
            for ln in hl_lines:
                draw.text((72, cur_y), ln, font=hl_font, fill=HEX_PRIMARY_DARK)
                cur_y += hl_lh
            card_top = max(cur_y + 38, 430)
            draw.rounded_rectangle(
                (64, card_top, W - 64, H - 160),
                radius=36,
                fill=HEX_WHITE,
                outline=HEX_BORDER,
                width=3,
            )
            draw.rounded_rectangle((64, card_top, W - 64, card_top + 16), radius=8, fill=dot_col)
            body_y = card_top + 66
            if slide.subtext:
                sf, s_lines, s_lh = _fit_text_block(
                    draw, slide.subtext, max_width=W - 208, max_height=130, start_size=30, min_size=22, italic=True
                )
                for ln in s_lines:
                    draw.text((104, body_y), ln, font=sf, fill=HEX_MUTED)
                    body_y += s_lh
                body_y += 26
            _draw_bullets(
                draw,
                slide.bullets or ([slide.subtext] if slide.subtext else [slide.headline]),
                x=104,
                y=body_y,
                width=W - 208,
                max_bottom=H - 210,
                start_size=36,
                min_size=24,
                text_color=HEX_TEXT,
                dot_color=dot_col,
                gap_y=36,
            )

        # Footer line + pagination dots
        fy = H - 86
        draw.line((72, fy - 22, W - 72, fy - 22), fill=(71, 108, 120) if is_dark else HEX_BORDER, width=2)
        ft_font = _load_font(20, bold=False)
        draw.text(
            (72, fy),
            _branches_short_line(),
            font=ft_font,
            fill=(203, 213, 225) if is_dark else HEX_MUTED,
        )
        pg_font = _load_font(22, bold=True)
        pg_txt = f"{idx} / {total}"
        pg_w = _text_width(draw, pg_txt, pg_font)
        draw.text((W - 72 - pg_w, fy - 2), pg_txt, font=pg_font, fill=HEX_WHITE if is_dark else HEX_PRIMARY)

        buf = io.BytesIO()
        canvas.convert("RGB").save(buf, format="PNG", optimize=True)
        fname = f"instagram_slide_{idx:02d}_{slide.slide_type}.png"
        outputs.append((fname, buf.getvalue()))
    return outputs


def render_facebook_card_png(
    spec: FacebookPackSpec,
    *,
    logo_bytes: bytes | None = None,
    bg_bytes: bytes | None = None,
) -> bytes:
    """Render 1200x630 branded Facebook link preview card."""
    W, H = 1200, 630
    canvas = _make_canvas(W, H, dark=True, bg_bytes=bg_bytes)
    draw = ImageDraw.Draw(canvas)

    draw.rectangle((0, 0, 22, H), fill=HEX_ACCENT)
    _paste_logo_badge(canvas, logo_bytes, x=W - 180, y=42, size=128, with_backing=True)
    _draw_pill(draw, x=68, y=48, text=spec.card_kicker or "RIESINGER RATGEBER", fill=HEX_ACCENT, text_color=HEX_WHITE, font_size=22, pad_x=22, pad_y=10)

    hl_font, hl_lines, hl_lh = _fit_text_block(
        draw, spec.card_headline, max_width=W - 290, max_height=210, start_size=48, min_size=32, bold=True, line_spacing=1.18
    )
    cy = 132
    for ln in hl_lines:
        draw.text((68, cy), ln, font=hl_font, fill=HEX_WHITE)
        cy += hl_lh

    # Highlights panel
    panel_top = max(cy + 26, 305)
    draw.rounded_rectangle(
        (68, panel_top, W - 68, H - 84),
        radius=26,
        fill=(255, 255, 255, 245),
    )
    _draw_bullets(
        draw,
        spec.card_highlights,
        x=102,
        y=panel_top + 32,
        width=W - 204,
        max_bottom=H - 104,
        start_size=28,
        min_size=20,
        text_color=HEX_PRIMARY_DARK,
        dot_color=HEX_ACCENT,
        gap_y=18,
    )

    # Bottom footer
    ft_font = _load_font(20, bold=True)
    draw.text((68, H - 56), f"riesinger24.de  ·  {_branches_short_line()}", font=ft_font, fill=(226, 232, 240))

    buf = io.BytesIO()
    canvas.convert("RGB").save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def render_short_scene_pngs(
    spec: ShortVideoSpec,
    *,
    logo_bytes: bytes | None = None,
    bg_bytes: bytes | None = None,
) -> list[tuple[str, bytes]]:
    """Render 1080x1920 vertical Short scene plates respecting Reels/Shorts UI safe zones."""
    W, H = 1080, 1920
    # Safe content box (top >= 180, bottom <= 1480 so subtitles sit cleanly around y=1470-1640, right <= 950)
    LEFT = 72
    RIGHT = 960
    CW = RIGHT - LEFT
    outputs: list[tuple[str, bytes]] = []
    total = len(spec.scenes)

    for idx, scene in enumerate(spec.scenes, start=1):
        is_dark = scene.scene_type in ("hook", "cta")
        canvas = _make_canvas(W, H, dark=is_dark, bg_bytes=bg_bytes)
        draw = ImageDraw.Draw(canvas)

        # Progress bar top
        draw.rectangle((0, 0, W, 16), fill=(255, 255, 255, 40) if is_dark else HEX_BORDER)
        draw.rectangle((0, 0, int(W * (idx / max(1, total))), 16), fill=HEX_ACCENT)

        # Safe header (y=190)
        _paste_logo_badge(canvas, logo_bytes, x=RIGHT - 118, y=184, size=112, with_backing=True)
        _draw_pill(
            draw,
            x=LEFT,
            y=200,
            text=scene.badge or f"SZENE {idx}",
            fill=HEX_ACCENT if is_dark else HEX_PRIMARY,
            text_color=HEX_WHITE,
            font_size=26,
            pad_x=28,
            pad_y=12,
        )
        draw.text(
            (LEFT, 282),
            "RIESINGER APOTHEKEN",
            font=_load_font(22, bold=True),
            fill=(203, 213, 225) if is_dark else HEX_MUTED,
        )

        # Title
        hl_font, hl_lines, hl_lh = _fit_text_block(
            draw,
            scene.on_screen_title,
            max_width=CW,
            max_height=340,
            start_size=68,
            min_size=44,
            bold=True,
            line_spacing=1.18,
        )
        cur_y = 390
        for ln in hl_lines:
            draw.text((LEFT, cur_y), ln, font=hl_font, fill=HEX_WHITE if is_dark else HEX_PRIMARY_DARK)
            cur_y += hl_lh
        draw.rounded_rectangle((LEFT, cur_y + 24, LEFT + 180, cur_y + 38), radius=7, fill=HEX_ACCENT)

        if scene.on_screen_bullets:
            card_top = max(cur_y + 84, 720)
            card_bottom = 1360
            fill_col = (15, 76, 92, 232) if is_dark else HEX_WHITE
            border_col = (103, 162, 178, 255) if is_dark else HEX_BORDER
            draw.rounded_rectangle((LEFT, card_top, RIGHT, card_bottom), radius=36, fill=fill_col, outline=border_col, width=3)
            _draw_bullets(
                draw,
                scene.on_screen_bullets,
                x=LEFT + 44,
                y=card_top + 60,
                width=CW - 88,
                max_bottom=card_bottom - 44,
                start_size=40,
                min_size=28,
                text_color=HEX_WHITE if is_dark else HEX_TEXT,
                dot_color=HEX_ACCENT,
                gap_y=40,
            )

        # Subtle bottom brand line below subtitle safe zone
        draw.text(
            (LEFT, 1730),
            "riesinger24.de  ·  Persönliche Beratung vor Ort",
            font=_load_font(22, bold=True),
            fill=(203, 213, 225) if is_dark else HEX_MUTED,
        )

        buf = io.BytesIO()
        canvas.convert("RGB").save(buf, format="PNG", optimize=True)
        outputs.append((f"short_scene_{idx:02d}_{scene.scene_type}.png", buf.getvalue()))
    return outputs


def convert_audio_to_reference_wav_b64(raw_bytes: bytes, ext: str = ".wav", max_seconds: int = 22) -> str:
    """Normalize uploaded voice sample to clean 24 kHz mono PCM WAV and return base64."""
    suffix = ext if ext.startswith(".") else f".{ext}"
    with tempfile.TemporaryDirectory() as tmp:
        src = Path(tmp) / f"input{suffix}"
        dst = Path(tmp) / "ref_24k.wav"
        src.write_bytes(raw_bytes)
        cmd = [
            "ffmpeg",
            "-y",
            "-i",
            str(src),
            "-t",
            str(max_seconds),
            "-af",
            "highpass=f=80,loudnorm=I=-16:TP=-1.5:LRA=11",
            "-ar",
            "24000",
            "-ac",
            "1",
            "-c:a",
            "pcm_s16le",
            str(dst),
        ]
        subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=60)
        return base64.b64encode(dst.read_bytes()).decode("ascii")


def _probe_audio_duration(path: Path) -> float:
    try:
        out = subprocess.check_output(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                str(path),
            ],
            text=True,
            timeout=15,
        ).strip()
        return max(0.5, float(out))
    except Exception:
        return 4.0


def _fmt_srt_time(seconds: float) -> str:
    ms = int(round(max(0.0, seconds) * 1000))
    h, ms = divmod(ms, 3_600_000)
    m, ms = divmod(ms, 60_000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def _fmt_ass_time(seconds: float) -> str:
    cs = int(round(max(0.0, seconds) * 100))
    h, cs = divmod(cs, 360_000)
    m, cs = divmod(cs, 6_000)
    s, cs = divmod(cs, 100)
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


def _chunk_caption_lines(text: str, max_chars: int = 44) -> list[str]:
    words = (text or "").split()
    chunks: list[str] = []
    cur = ""
    for w in words:
        cand = w if not cur else f"{cur} {w}"
        if len(cand) <= max_chars:
            cur = cand
        else:
            if cur:
                chunks.append(cur)
            cur = w
    if cur:
        chunks.append(cur)
    return chunks or [""]


def build_subtitles(
    scenes: list[ShortScene],
    scene_durations: list[float],
    *,
    pause_sec: float = 0.35,
) -> tuple[str, str]:
    """Generate synchronized SRT and styled ASS subtitles placed inside Shorts safe zone."""
    srt_entries: list[str] = []
    ass_events: list[str] = []
    cue_idx = 1
    cursor = 0.0

    for scene, dur in zip(scenes, scene_durations):
        speak_dur = max(0.8, dur - pause_sec)
        chunks = _chunk_caption_lines(scene.spoken_text, max_chars=42)
        total_chars = max(1, sum(len(c) for c in chunks))
        local_t = cursor
        for chunk in chunks:
            c_dur = max(0.6, speak_dur * (len(chunk) / total_chars))
            end_t = min(cursor + speak_dur, local_t + c_dur)
            srt_entries.append(
                f"{cue_idx}\n{_fmt_srt_time(local_t)} --> {_fmt_srt_time(end_t)}\n{chunk}\n"
            )
            ass_txt = chunk.replace("{", "").replace("}", "").replace("\n", "\\N")
            ass_events.append(
                f"Dialogue: 0,{_fmt_ass_time(local_t)},{_fmt_ass_time(end_t)},Default,,0,0,0,,{ass_txt}"
            )
            cue_idx += 1
            local_t = end_t
        cursor += dur

    ass_header = (
        "[Script Info]\n"
        "ScriptType: v4.00+\n"
        "PlayResX: 1080\n"
        "PlayResY: 1920\n"
        "WrapStyle: 2\n"
        "ScaledBorderAndShadow: yes\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
        "Alignment, MarginL, MarginR, MarginV, Encoding\n"
        "Style: Default,Liberation Sans,46,&H00FFFFFF,&H000000FF,&H003A2F08,&H993A2F08,"
        "-1,0,0,0,100,100,0,0,3,14,0,2,90,140,300,1\n\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    )
    return "\n".join(srt_entries), ass_header + "\n".join(ass_events) + "\n"


def compose_short_video(
    scene_pngs: list[tuple[str, bytes]],
    scene_wavs: list[bytes | None],
    scenes: list[ShortScene],
    *,
    fps: int = 30,
    pause_sec: float = 0.35,
) -> dict[str, Any]:
    """Compose a 1080x1920 H.264 + AAC Short MP4 with normalized voiceover and burned ASS captions."""
    with tempfile.TemporaryDirectory() as tmp:
        td = Path(tmp)
        png_paths: list[Path] = []
        audio_seg_paths: list[Path] = []
        durations: list[float] = []
        has_any_audio = any(w and len(w) > 1000 for w in scene_wavs)

        for idx, ((fname, pbytes), wbytes) in enumerate(zip(scene_pngs, scene_wavs), start=1):
            pp = td / fname
            pp.write_bytes(pbytes)
            png_paths.append(pp)

            seg_wav = td / f"seg_{idx:02d}.wav"
            if wbytes and len(wbytes) > 1000:
                raw_wav = td / f"raw_{idx:02d}.wav"
                raw_wav.write_bytes(wbytes)
                raw_dur = _probe_audio_duration(raw_wav)
                total_dur = raw_dur + pause_sec
                subprocess.run(
                    [
                        "ffmpeg", "-y", "-i", str(raw_wav),
                        "-af", f"apad=pad_dur={pause_sec}",
                        "-ar", "24000", "-ac", "1", "-c:a", "pcm_s16le",
                        str(seg_wav),
                    ],
                    check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=60,
                )
            else:
                total_dur = 4.2
                subprocess.run(
                    [
                        "ffmpeg", "-y", "-f", "lavfi", "-i", "anullsrc=r=24000:cl=mono",
                        "-t", f"{total_dur:.3f}", "-c:a", "pcm_s16le", str(seg_wav),
                    ],
                    check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=30,
                )
            audio_seg_paths.append(seg_wav)
            durations.append(total_dur)

        # Concatenate audio + loudnorm
        audio_list = td / "audio_concat.txt"
        audio_list.write_text("\n".join(f"file '{p}'" for p in audio_seg_paths) + "\n", encoding="utf-8")
        voiceover_path = td / "short_voiceover.wav"
        norm_filter = "loudnorm=I=-16:TP=-1.5:LRA=11" if has_any_audio else "anull"
        subprocess.run(
            [
                "ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(audio_list),
                "-af", norm_filter, "-ar", "48000", "-ac", "1", "-c:a", "pcm_s16le",
                str(voiceover_path),
            ],
            check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=90,
        )

        # Build subtitles
        srt_text, ass_text = build_subtitles(scenes, durations, pause_sec=pause_sec)
        ass_path = td / "short_subtitles.ass"
        ass_path.write_text(ass_text, encoding="utf-8")

        # Concat image stream with exact durations matching audio segments
        video_list = td / "video_concat.txt"
        vlines: list[str] = []
        for pp, dur in zip(png_paths, durations):
            vlines.append(f"file '{pp}'")
            vlines.append(f"duration {dur:.3f}")
        vlines.append(f"file '{png_paths[-1]}'")
        video_list.write_text("\n".join(vlines) + "\n", encoding="utf-8")

        out_mp4 = td / "short_video.mp4"
        total_duration = sum(durations)
        subprocess.run(
            [
                "ffmpeg", "-y",
                "-f", "concat", "-safe", "0", "-i", str(video_list),
                "-i", str(voiceover_path),
                "-vf", f"scale=1080:1920,format=yuv420p,ass={ass_path}",
                "-r", str(fps),
                "-t", f"{total_duration:.3f}",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "22", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-b:a", "192k", "-ar", "48000",
                "-movflags", "+faststart",
                "-shortest",
                str(out_mp4),
            ],
            check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=180,
        )

        return {
            "mp4_bytes": out_mp4.read_bytes(),
            "voiceover_bytes": voiceover_path.read_bytes(),
            "srt_text": srt_text,
            "ass_text": ass_text,
            "duration_seconds": round(total_duration, 2),
            "scene_durations": [round(d, 2) for d in durations],
            "has_audio": has_any_audio,
        }


def render_instagram_post_markdown(article: NewsArticleInput, spec: InstagramPackSpec, slide_files: list[str]) -> str:
    tags = " ".join(spec.hashtags)
    alts = "\n".join(
        f"- **{fname}:** {alt}"
        for fname, alt in zip(slide_files, spec.alt_texts)
    )
    return (
        f"# Instagram-Karussell: {article.title}\n\n"
        f"**Quelle:** {article.article_url or f'https://riesinger24.de/news/{article.slug}'}  \n"
        f"**Format:** 1080×1350 (4:5 Karussell, {len(slide_files)} Slides)  \n"
        f"**Status:** Entwurf — vor Veröffentlichung fachlich & HWG-seitig prüfen.\n\n"
        f"## Dateien\n" + "\n".join(f"- `{f}`" for f in slide_files) + "\n\n"
        f"## Caption (zum Kopieren)\n\n{spec.caption}\n\n{tags}\n\n"
        f"## Alt-Texte (Barrierefreiheit)\n{alts or '- (bitte kurz ergänzen)'}\n"
    )


def render_facebook_post_markdown(article: NewsArticleInput, spec: FacebookPackSpec) -> str:
    tags = " ".join(spec.hashtags)
    return (
        f"# Facebook-Beitrag: {article.title}\n\n"
        f"**Quelle:** {article.article_url or f'https://riesinger24.de/news/{article.slug}'}  \n"
        f"**Bild:** `facebook_card.png` (1200×630 px)  \n"
        f"**Status:** Entwurf — vor Veröffentlichung fachlich & HWG-seitig prüfen.\n\n"
        f"## Post-Text (zum Kopieren)\n\n{spec.post_text}\n\n{tags}\n\n"
        f"## Erster Kommentar (für bessere Reichweite)\n\n{spec.first_comment}\n"
    )


def render_google_card_png(
    spec: GoogleBusinessPostSpec,
    *,
    logo_bytes: bytes | None = None,
    bg_bytes: bytes | None = None,
) -> bytes:
    """Render 1200x900 branded Google Business Profile (4:3) update card."""
    W, H = 1200, 900
    canvas = _make_canvas(W, H, dark=True, bg_bytes=bg_bytes)
    draw = ImageDraw.Draw(canvas)

    draw.rectangle((0, 0, W, 18), fill=HEX_ACCENT)
    draw.rectangle((0, 0, 360, 18), fill=HEX_PRIMARY_MID)
    _paste_logo_badge(canvas, logo_bytes, x=W - 188, y=48, size=128, with_backing=True)
    _draw_pill(
        draw,
        x=68,
        y=62,
        text=spec.card_kicker or "RIESINGER APOTHEKEN",
        fill=HEX_ACCENT,
        text_color=HEX_WHITE,
        font_size=24,
        pad_x=24,
        pad_y=11,
    )

    hl_font, hl_lines, hl_lh = _fit_text_block(
        draw,
        spec.card_headline,
        max_width=W - 290,
        max_height=260,
        start_size=56,
        min_size=36,
        bold=True,
        line_spacing=1.18,
    )
    cy = 156
    for ln in hl_lines:
        draw.text((68, cy), ln, font=hl_font, fill=HEX_WHITE)
        cy += hl_lh

    panel_top = max(cy + 34, 380)
    draw.rounded_rectangle(
        (68, panel_top, W - 68, H - 150),
        radius=30,
        fill=(255, 255, 255, 246),
    )
    excerpt = (spec.summary or "").strip()
    if len(excerpt) > 320:
        excerpt = excerpt[:316].rsplit(" ", 1)[0].rstrip(" ,.;:") + "…"
    sf, s_lines, s_lh = _fit_text_block(
        draw,
        excerpt or spec.card_headline,
        max_width=W - 216,
        max_height=H - panel_top - 220,
        start_size=32,
        min_size=22,
        line_spacing=1.32,
    )
    sy = panel_top + 48
    for ln in s_lines:
        draw.text((108, sy), ln, font=sf, fill=HEX_PRIMARY_DARK)
        sy += s_lh

    _draw_pill(
        draw,
        x=68,
        y=H - 118,
        text=spec.cta_label or "MEHR ERFAHREN",
        fill=HEX_ACCENT,
        text_color=HEX_WHITE,
        font_size=24,
        pad_x=28,
        pad_y=12,
    )
    ft_font = _load_font(22, bold=True)
    draw.text(
        (360, H - 98),
        f"riesinger24.de  ·  {_branches_short_line()}",
        font=ft_font,
        fill=(226, 232, 240),
    )

    buf = io.BytesIO()
    canvas.convert("RGB").save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def render_google_post_markdown(article: NewsArticleInput, spec: GoogleBusinessPostSpec) -> str:
    cta_url = spec.cta_url or article.article_url or f"https://riesinger24.de/news/{article.slug}"
    return (
        f"# Google-Unternehmensprofil-Beitrag: {article.title}\n\n"
        f"**Quelle:** {cta_url}  \n"
        f"**Bild:** `google_card.png` (1200×900 px, 4:3)  \n"
        f"**CTA-Button:** `{spec.cta_label}` → {cta_url}  \n"
        f"**Status:** Entwurf — vor Veröffentlichung fachlich & HWG-seitig prüfen.\n\n"
        f"## Beitragstext (zum Kopieren / Direkt-Upload)\n\n{spec.summary}\n"
    )


def render_short_script_markdown(
    article: NewsArticleInput,
    spec: ShortVideoSpec,
    *,
    tts_model: str,
    voice_mode: str,
    duration_seconds: float,
    scene_durations: list[float],
    renderer: str = "local-ffmpeg",
) -> str:
    tags = " ".join(spec.hashtags)
    rows = []
    for idx, (sc, dur) in enumerate(zip(spec.scenes, scene_durations), start=1):
        bullets = "; ".join(sc.on_screen_bullets) if sc.on_screen_bullets else "—"
        rows.append(
            f"| {idx} | {sc.scene_type} | {dur:.1f} s | {sc.on_screen_title} | {bullets} | {sc.spoken_text} |"
        )
    return (
        f"# Short-Video-Skript (Reels / Shorts): {spec.video_title}\n\n"
        f"**Artikel:** {article.title}  \n"
        f"**Datei:** `short_video.mp4` (1080×1920, H.264/AAC, {duration_seconds:.1f} s, Renderer: `{renderer}`)  \n"
        f"**Voiceover:** `short_voiceover.wav` (`{tts_model}`, Modus: `{voice_mode}`)  \n"
        f"**Untertitel:** `short_subtitles.srt`  \n"
        f"**Status:** Entwurf — vor Veröffentlichung fachlich prüfen.\n\n"
        f"## Szenenplan\n\n"
        f"| # | Typ | Dauer | On-Screen-Titel | Stichpunkte | Sprechertext |\n"
        f"|---|---|---|---|---|---|\n"
        + "\n".join(rows)
        + f"\n\n## Beschreibung & Hashtags\n\n{spec.description}\n\n{tags}\n"
    )


def render_staff_training_markdown(article: NewsArticleInput, spec: StaffTrainingScriptSpec) -> str:
    """Render training script Markdown with YAML frontmatter compatible with handbook promotion."""
    roles_yaml = ", ".join(spec.target_roles)
    today = dt.date.today().isoformat()
    obj_md = "\n".join(f"- {x}" for x in spec.learning_objectives)
    facts_md = "\n".join(f"- {x}" for x in spec.key_facts)
    rf_md = "\n".join(f"- {x}" for x in spec.red_flags_arztverweis)

    dialogues_md = ""
    for idx, d in enumerate(spec.hv_dialogues, start=1):
        dialogues_md += (
            f"### Beispiel {idx}: {d.situation}\n"
            f"- **Kundenfrage:** „{d.customer_question}“\n"
            f"- **Empfohlene Antwort:** {d.recommended_answer}\n"
            f"- **Rückfrage:** {d.follow_up_question or '—'}\n\n"
        )

    script_md = ""
    for sec in spec.moderator_script_sections:
        pts = "\n".join(f"  - {p}" for p in sec.talking_points)
        cue = f"\n  - *Moderationshinweis:* {sec.speaker_cue}" if sec.speaker_cue else ""
        script_md += f"### {sec.heading} ({sec.duration_hint})\n{pts}{cue}\n\n"

    quiz_md = ""
    for idx, q in enumerate(spec.quiz_questions, start=1):
        opts = "\n".join(f"  - {o}" for o in q.options)
        quiz_md += (
            f"**{idx}. {q.question}**\n{opts}\n"
            f"  - *Lösung:* **{q.correct_answer}** — {q.explanation}\n\n"
        )

    return (
        f"---\n"
        f"title: \"{spec.title.replace(chr(34), chr(39))}\"\n"
        f"category: wissen\n"
        f"roles: [{roles_yaml}]\n"
        f"date: {today}\n"
        f"source_article: {article.article_url or f'https://riesinger24.de/news/{article.slug}'}\n"
        f"status: draft\n"
        f"---\n\n"
        f"# {spec.title}\n\n"
        f"*{spec.subtitle}*  \n"
        f"**Dauer:** ca. {spec.duration_minutes} Minuten | **Zielgruppe:** {', '.join(spec.target_roles)}  \n"
        f"**Basisartikel:** {article.title} ({article.article_url or f'https://riesinger24.de/news/{article.slug}'})\n\n"
        f"## Lernziele\n{obj_md}\n\n"
        f"## Pharmazeutische Kernaussagen\n{facts_md}\n\n"
        f"## Moderationsleitfaden ({spec.duration_minutes} Min.)\n\n{script_md}"
        f"## Beratungsdialoge für den HV-Tisch\n\n{dialogues_md}"
        f"## Red Flags / Grenzen der Selbstmedikation (Arztverweis)\n{rf_md}\n\n"
        f"## Kurz-Quiz fürs Team\n\n{quiz_md}"
        f"---\n"
        f"*Hinweis zur Freigabe: Sobald diese Datei mit dem Nextcloud-Tag `Freigegeben` versehen wird, "
        f"übernimmt der Watcher sie automatisch ins Riesinger-Handbuch & ins Qdrant-Wissensgedächtnis.*\n"
    )


def render_staff_training_docx(article: NewsArticleInput, spec: StaffTrainingScriptSpec, logo_bytes: bytes | None = None) -> bytes:
    """Render a clean branded DIN-A4 handout (.docx) for team morning huddles."""
    doc = DocxDocument()
    for sec in doc.sections:
        sec.top_margin = Cm(1.8)
        sec.bottom_margin = Cm(1.6)
        sec.left_margin = Cm(1.8)
        sec.right_margin = Cm(1.8)

    # Header with logo & title
    if logo_bytes:
        try:
            p_logo = doc.add_paragraph()
            p_logo.alignment = WD_ALIGN_PARAGRAPH.RIGHT
            p_logo.add_run().add_picture(io.BytesIO(logo_bytes), height=Cm(1.4))
        except Exception:
            pass

    p_kicker = doc.add_paragraph()
    rk = p_kicker.add_run(f"RIESINGER AKADEMIE  ·  {spec.duration_minutes}-MINUTEN-TEAM-BRIEFING")
    rk.bold = True
    rk.font.size = Pt(9)
    rk.font.color.rgb = DocxRGB(*HEX_ACCENT)

    h1 = doc.add_paragraph()
    rh = h1.add_run(spec.title)
    rh.bold = True
    rh.font.size = Pt(18)
    rh.font.color.rgb = DocxRGB(*HEX_PRIMARY)

    p_sub = doc.add_paragraph(f"{spec.subtitle}\nZielgruppe: {', '.join(spec.target_roles)}  |  Artikel: {article.article_url or f'https://riesinger24.de/news/{article.slug}'}")
    p_sub.runs[0].font.size = Pt(10)
    p_sub.runs[0].font.color.rgb = DocxRGB(*HEX_MUTED)

    def _add_sec(title: str) -> None:
        p = doc.add_paragraph()
        p.paragraph_format.space_before = Pt(12)
        p.paragraph_format.space_after = Pt(4)
        r = p.add_run(title)
        r.bold = True
        r.font.size = Pt(13)
        r.font.color.rgb = DocxRGB(*HEX_PRIMARY_DARK)

    _add_sec("1. Lernziele & Kernaussagen")
    for item in spec.learning_objectives + spec.key_facts:
        bp = doc.add_paragraph(item, style="List Bullet")
        bp.paragraph_format.space_after = Pt(2)
        for run in bp.runs:
            run.font.size = Pt(10)

    _add_sec("2. Ablauf & Moderationsleitfaden")
    tbl = doc.add_table(rows=1, cols=3)
    tbl.style = "Table Grid"
    for c_i, label in enumerate(("Abschnitt", "Dauer", "Kernpunkte & Cue")):
        cell = tbl.rows[0].cells[c_i]
        cell.text = label
        for r in cell.paragraphs[0].runs:
            r.bold = True
            r.font.size = Pt(9.5)
    for sec_item in spec.moderator_script_sections:
        row = tbl.add_row().cells
        row[0].text = sec_item.heading
        row[1].text = sec_item.duration_hint
        details = "; ".join(sec_item.talking_points)
        if sec_item.speaker_cue:
            details += f"\nCue: {sec_item.speaker_cue}"
        row[2].text = details
        for c in row:
            for r in c.paragraphs[0].runs:
                r.font.size = Pt(9.5)

    _add_sec("3. Praxisdialoge für den HV-Tisch")
    for idx, d in enumerate(spec.hv_dialogues, start=1):
        p = doc.add_paragraph()
        p.paragraph_format.space_after = Pt(6)
        r0 = p.add_run(f"Situation {idx}: {d.situation}\n")
        r0.bold = True
        r0.font.size = Pt(10)
        p.add_run(f"Frage: „{d.customer_question}“\n").font.size = Pt(9.5)
        p.add_run(f"Antwort: {d.recommended_answer}\n").font.size = Pt(9.5)
        if d.follow_up_question:
            p.add_run(f"Rückfrage: {d.follow_up_question}").font.size = Pt(9.5)

    _add_sec("4. Red Flags / Grenzen der Selbstmedikation")
    for rf in spec.red_flags_arztverweis:
        bp = doc.add_paragraph(rf, style="List Bullet")
        bp.paragraph_format.space_after = Pt(2)
        for run in bp.runs:
            run.font.size = Pt(10)
            run.font.color.rgb = DocxRGB(*HEX_ACCENT)

    _add_sec("5. Kurz-Quiz fürs Team")
    for idx, q in enumerate(spec.quiz_questions, start=1):
        pq = doc.add_paragraph()
        rq = pq.add_run(f"{idx}. {q.question}")
        rq.bold = True
        rq.font.size = Pt(10)
        for opt in q.options:
            po = doc.add_paragraph(opt, style="List Bullet")
            po.paragraph_format.space_after = Pt(1)
            for run in po.runs:
                run.font.size = Pt(9.5)
        pa = doc.add_paragraph(f"Lösung: {q.correct_answer} — {q.explanation}")
        pa.runs[0].italic = True
        pa.runs[0].font.size = Pt(9)

    footer_p = doc.sections[0].footer.paragraphs[0]
    footer_p.text = format_branches_footer()
    footer_p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    if footer_p.runs:
        footer_p.runs[0].font.size = Pt(8)
        footer_p.runs[0].font.color.rgb = DocxRGB(*HEX_MUTED)

    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def render_staff_training_pptx(
    article: NewsArticleInput,
    spec: StaffTrainingScriptSpec,
    *,
    logo_bytes: bytes | None = None,
    master_template_bytes: bytes | None = None,
) -> bytes:
    """Render a compact 16:9 Riesinger briefing deck reusing master_pptx.py."""
    dialogue_rows = [
        [d.situation[:45], d.customer_question[:70], d.recommended_answer[:120]]
        for d in spec.hv_dialogues[:4]
    ]
    slides: list[SlideItem] = [
        SlideItem(
            layout="callout_bullets",
            category_tag="Einstieg",
            title=spec.title,
            subtitle=f"{spec.duration_minutes}-Minuten-Team-Briefing · {', '.join(spec.target_roles)}",
            bullets=spec.key_facts[:4] or spec.learning_objectives[:4],
            callout_title="Lernziele",
            callout_bullets=spec.learning_objectives[:3],
            speaker_notes=spec.moderator_script_sections[0].speaker_cue if spec.moderator_script_sections else "",
        ),
        SlideItem(
            layout="table",
            category_tag="HV-Praxis",
            title="Typische Kundenfragen sicher beantworten",
            subtitle="Einheitliche Kommunikation an allen 6 Standorten",
            table_headers=["Situation", "Kundenfrage", "Empfohlene Antwort"],
            table_rows=dialogue_rows or [["Beratung", article.title, "Siehe Website-Ratgeber & QMS"]],
            speaker_notes="Beispiele kurz laut vorlesen und Rückfragen im Team sammeln.",
        ),
        SlideItem(
            layout="two_column",
            category_tag="Sicherheit",
            title="Beratungstipps vs. Arztverweis (Red Flags)",
            left_title="Sicher am HV-Tisch beraten",
            left_bullets=spec.key_facts[:4],
            right_title="Red Flags — ärztlich abklären",
            right_bullets=spec.red_flags_arztverweis[:4] or ["Anhaltende oder unklare Beschwerden."],
            speaker_notes="Grenzen der Selbstmedikation strikt einhalten (HWG/YMYL).",
        ),
        SlideItem(
            layout="process_steps",
            category_tag="Ablauf",
            title=f"So läuft unser {spec.duration_minutes}-Minuten-Briefing ab",
            bullets=[
                f"{s.heading} ({s.duration_hint})" for s in spec.moderator_script_sections[:4]
            ],
            callout_bullets=[f"Vollständiger Ratgeber: {article.article_url or f'https://riesinger24.de/news/{article.slug}'}"],
            speaker_notes="Kompakt im Morgen-Meeting durchführen.",
        ),
        SlideItem(
            layout="takeaway",
            category_tag="Kurz-Quiz & Fazit",
            title="Check fürs Tagesgeschäft",
            bullets=[
                f"Frage {i}: {q.question} -> {q.correct_answer}"
                for i, q in enumerate(spec.quiz_questions[:3], start=1)
            ]
            or ["Wichtigstes Learning heute aktiv in der HV-Beratung anwenden."],
            speaker_notes="Kurz-Quiz gemeinsam lösen und auf Handout verweisen.",
        ),
    ]
    deck_spec = PresentationSpec(
        title=spec.title,
        subtitle=spec.subtitle,
        slides=slides,
    )
    return render_branded_deck(deck_spec, logo_bytes=logo_bytes, master_template_bytes=master_template_bytes)


async def fetch_brand_assets(nc: NextcloudClient) -> tuple[bytes | None, bytes | None]:
    """Fetch official Riesinger logo and subtle background from Nextcloud Marketing/."""
    logo_bytes: bytes | None = None
    bg_bytes: bytes | None = None
    for cand in BRAND_LOGO_CANDIDATES:
        try:
            logo_bytes = await nc.download_bytes(cand)
            break
        except Exception:
            continue
    for cand in BRAND_BG_CANDIDATES:
        try:
            bg_bytes = await nc.download_bytes(cand)
            break
        except Exception:
            continue
    return logo_bytes, bg_bytes


async def fetch_voice_reference_wav_b64(
    nc: NextcloudClient,
    voice_dir: str,
    *,
    media_renderer: Any | None = None,
) -> tuple[str | None, str]:
    """Look for Sebastian's uploaded voice sample in Nextcloud and normalize it for OpenMOSS cloning."""
    clean_dir = voice_dir.strip().strip("/")
    for fname in VOICE_SAMPLE_CANDIDATES:
        path = f"{clean_dir}/{fname}"
        try:
            if await nc.exists(path):
                raw = await nc.download_bytes(path)
                if len(raw) > 2000:
                    ext = Path(fname).suffix.lower() or ".wav"
                    if media_renderer is not None and media_renderer.is_configured():
                        try:
                            ref_b64 = await media_renderer.normalize_voice_sample(raw, fname)
                            return ref_b64, path
                        except Exception as exc:
                            logger.warning("Remote voice normalization failed (%s); falling back locally.", exc)
                    ref_b64 = convert_audio_to_reference_wav_b64(raw, ext=ext)
                    return ref_b64, path
        except Exception as exc:
            logger.warning("Failed loading voice sample '%s': %s", path, exc)
    return None, ""


async def ensure_content_scaffolds_in_nextcloud(
    nc: NextcloudClient,
    scaffolds_dir: str,
    voice_dir: str,
    *,
    force: bool = False,
) -> dict[str, Any]:
    """Bootstrap deterministic content scaffolds and voice-sample recording guide into Nextcloud."""
    clean_scaffolds = scaffolds_dir.strip().strip("/")
    clean_voice = voice_dir.strip().strip("/")
    await nc.mkcol_p(clean_scaffolds)
    await nc.mkcol_p(clean_voice)

    uploaded: list[str] = []
    skipped: list[str] = []
    for fname, content in CONTENT_SCAFFOLD_DOCS.items():
        path = f"{clean_scaffolds}/{fname}"
        if not force and await nc.exists(path):
            skipped.append(path)
            continue
        await nc.upload_markdown(path, content)
        uploaded.append(path)

    # Also mirror the recording guide right inside Stimmprobe/ for convenience
    voice_guide = f"{clean_voice}/BITTE_LESEN_Aufnahmetext.md"
    if force or not await nc.exists(voice_guide):
        await nc.upload_markdown(voice_guide, VOICE_RECORDING_SCRIPT_MD)
        uploaded.append(voice_guide)
    else:
        skipped.append(voice_guide)

    return {
        "scaffolds_dir": clean_scaffolds,
        "voice_dir": clean_voice,
        "uploaded": uploaded,
        "skipped": skipped,
    }
