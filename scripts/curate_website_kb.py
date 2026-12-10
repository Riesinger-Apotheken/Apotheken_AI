#!/usr/bin/env python3
"""Curate and copy customer-safe knowledge from Nextcloud into KI-Workspace/20_Website-Bot-Wissen/.

- Reads `.Collectives/Arzneimittel-Wiki` (read-only), skips Archiv/empty/308B stub templates,
  strips broken `.attachments.*` image links, adds clean title headers, and uploads to
  `KI-Workspace/20_Website-Bot-Wissen/01_Eigenmarken-und-PharmaWiki/`.
- Copies an explicit allowlist of vetted customer-safe handouts from
  `Riesinger-Apotheken/Fortbildungen` (no pricing margin sheets, no B2B decks, no HR/exam docs,
  no videos) to `KI-Workspace/20_Website-Bot-Wissen/02_Fortbildungen-Freigegeben/`.
- Writes `KI-Workspace/20_Website-Bot-Wissen/03_Lieferzeiten-und-FAQ/grosshandel-lieferzeiten.md`.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import PurePosixPath

from apotheken_ai.clients.nextcloud import NextcloudClient
from apotheken_ai.config import get_settings
from apotheken_ai.orchestrator.workflows.website_bot import (
    is_meaningful_wiki_markdown,
    sanitize_wiki_markdown,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s: %(message)s")
logger = logging.getLogger("curate_website_kb")

VETTED_FORTBILDUNGEN_PREFIXES = (
    "Riesinger-Apotheken/Fortbildungen/Blutuntersuchung/Infos/",
)

VETTED_FORTBILDUNGEN_FILES = frozenset(
    {
        "Riesinger-Apotheken/Fortbildungen/Genanalyse/Genanalyse-Zusammenfassung.pdf",
        "Riesinger-Apotheken/Fortbildungen/Genanalyse/30072025_Vortrag_Webinar_Endkundenvortrag.pdf",
        "Riesinger-Apotheken/Fortbildungen/mikronaehrstoff raeuber.docx",
        "Riesinger-Apotheken/Fortbildungen/Der_Darm_2024.pdf",
        "Riesinger-Apotheken/Fortbildungen/Omnibiotic Vortrag Handout 20-01-25.pdf",
        "Riesinger-Apotheken/Fortbildungen/Basica.docx",
        "Riesinger-Apotheken/Fortbildungen/Teamschulung_Allergie_Herbst_2025.pdf",
        "Riesinger-Apotheken/Fortbildungen/Die_Schilddruese.pdf",
        "Riesinger-Apotheken/Fortbildungen/Die_Schilddruesenmedikamente_Interaktionen_Schlenk_2023.pdf",
        "Riesinger-Apotheken/Fortbildungen/Gicht.pdf",
        "Riesinger-Apotheken/Fortbildungen/Das_Herz.pdf",
        "Riesinger-Apotheken/Fortbildungen/Babys_erstes_Jahr.pdf",
        "Riesinger-Apotheken/Fortbildungen/Babyhautpflege.pdf",
        "Riesinger-Apotheken/Fortbildungen/Bandagen.pdf",
        "Riesinger-Apotheken/Fortbildungen/Skript Pari Schulung.docx",
        "Riesinger-Apotheken/Fortbildungen/Schüßlersalze 1-12.pptx",
    }
)

ALLOWED_HANDOUT_EXTS = {".md", ".pdf", ".docx", ".odt", ".pptx"}

DELIVERY_FAQ_MARKDOWN = """---
category: wissen
status: verified
---
# Großhandels-Bestellzeiten, Lieferzeiten & Abholung (Riesinger Apotheken)

Diese Übersicht beschreibt die regulären Bestellschlusszeiten (Cutoffs) für Arzneimittel und Apothekenprodukte, die nicht unmittelbar an Lager sind, sondern über den pharmazeutischen Großhandel bestellt werden.

## Standard-Großhandels-Cutoffs (Montag bis Freitag)
- **Bestellung bis 12:45 Uhr:** voraussichtlich ab **ca. 15:30 Uhr** am selben Tag abholbereit.
- **Bestellung bis 15:45 Uhr:** voraussichtlich ab **ca. 18:00 Uhr** am selben Tag abholbereit.
- **Bestellung bis 18:50 Uhr:** **über Nacht**, am **nächsten Werktag morgens** abholbereit.

> Hinweis: Da unsere Filialen mit mehreren unterschiedlichen Großhändlern zusammenarbeiten, können die genauen Minuten-Cutoffs je nach Standort, Öffnungszeit und Großhandelsverfügbarkeit leicht variieren. Im Zweifel hilft unser Team vor Ort direkt weiter.

## Besondere Lieferhinweise
- **Lagerware:** Artikel mit Status „Auf Lager / sofort lieferbar“ können während der Öffnungszeiten direkt abgeholt oder über den Online-Shop reserviert werden.
- **Filial-Verbund & Botendienst:** Ist ein Artikel in einer Filiale vergriffen, kann er oft kurzfristig über unseren Botendienst oder eine Nachbarfiliale (Wertingen, Buttenwiesen, Dillingen, Gundelfingen, Meitingen) bereitgestellt werden.
- **Hausgemachte Defekturen:** Herstellungsapotheke und Abholung vor Ort i. d. R. zeitnah; bei Umlagerung zwischen Filialen erfolgt die Bereitstellung jeweils am **Dienstagmittag** bzw. **Freitagmittag** (sofern am Vortag bis 18:00 Uhr bestellt).
- **Wochenende / Notdienst:** Samstag nach Mittag bzw. am Sonntag greifen die jeweiligen Filialöffnungszeiten und der nächste Werktags-Lauf; in dringenden Fällen übernimmt die diensthabende Notdienst-Apotheke.
"""


def _is_vetted_fortbildung(rel_path: str) -> bool:
    ext = PurePosixPath(rel_path).suffix.lower()
    if ext not in ALLOWED_HANDOUT_EXTS:
        return False
    if rel_path in VETTED_FORTBILDUNGEN_FILES:
        return True
    if any(rel_path.startswith(pref) for pref in VETTED_FORTBILDUNGEN_PREFIXES):
        name_low = PurePosixPath(rel_path).name.lower()
        # Exclude internal invitation / device manual scans
        if name_low.startswith(("einladung", "skm_", "easyreader")):
            return False
        return True
    return False


async def curate_all() -> dict[str, int]:
    settings = get_settings()
    nc = NextcloudClient(settings, allow_verwaltung=False)
    root = settings.website_kb_nc_path.strip().strip("/")
    dir_wiki = f"{root}/01_Eigenmarken-und-PharmaWiki"
    dir_fort = f"{root}/02_Fortbildungen-Freigegeben"
    dir_faq = f"{root}/03_Lieferzeiten-und-FAQ"

    for d in (dir_wiki, dir_fort, dir_faq):
        await nc.mkcol_p(d)

    # 1. Delivery & Wholesale FAQ
    await nc.upload_markdown(f"{dir_faq}/grosshandel-lieferzeiten.md", DELIVERY_FAQ_MARKDOWN)
    logger.info("Uploaded grosshandel-lieferzeiten.md")

    # 2. Clean & copy Arzneimittel-Wiki (including Eigenmarken)
    wiki_files = await nc.walk_files(".Collectives/Arzneimittel-Wiki", max_files=600)
    wiki_copied = 0
    wiki_skipped_stub = 0
    for entry in wiki_files:
        rel_sub = entry.rel_path.removeprefix(".Collectives/Arzneimittel-Wiki/").lstrip("/")
        if (
            not rel_sub
            or rel_sub.lower().startswith(("archiv/", ".attachments"))
            or ".attachments" in rel_sub.lower()
            or entry.name.lower() == "readme.md"
            or not entry.name.lower().endswith(".md")
        ):
            continue
        if int(entry.size or 0) <= 0:
            wiki_skipped_stub += 1
            continue

        raw_bytes = await nc.download_bytes(entry.rel_path)
        raw_text = raw_bytes.decode("utf-8", errors="replace")
        if not is_meaningful_wiki_markdown(raw_text):
            wiki_skipped_stub += 1
            continue

        clean_body = sanitize_wiki_markdown(raw_text)
        stem = PurePosixPath(entry.name).stem
        is_eigen = rel_sub.lower().startswith("eigenmarken/")
        parts = PurePosixPath(rel_sub).parts
        sub_topic = " / ".join(parts[:-1]) if len(parts) > 1 else "Allgemein"
        prefix = "Riesinger Eigenmarke" if is_eigen else "Arzneimittel-Wiki"
        doc_md = (
            "---\n"
            f"category: {'eigenmarke' if is_eigen else 'pharmawiki'}\n"
            "status: verified\n"
            "---\n"
            f"# {stem}\n\n"
            f"**Kategorie:** {prefix} ({sub_topic})\n\n"
            f"{clean_body}\n"
        )
        target_path = f"{dir_wiki}/{rel_sub}"
        await nc.upload_markdown(target_path, doc_md)
        wiki_copied += 1

    logger.info("Arzneimittel-Wiki curated: copied=%d, skipped_stubs=%d", wiki_copied, wiki_skipped_stub)

    # 3. Copy vetted Fortbildungen (customer-safe allowlist only)
    fort_files = await nc.walk_files("Riesinger-Apotheken/Fortbildungen", max_files=300)
    fort_copied = 0
    for entry in fort_files:
        if not _is_vetted_fortbildung(entry.rel_path):
            continue
        rel_sub = entry.rel_path.removeprefix("Riesinger-Apotheken/Fortbildungen/").lstrip("/")
        target_path = f"{dir_fort}/{rel_sub}"
        await nc.copy_file(entry.rel_path, target_path)
        fort_copied += 1

    logger.info("Fortbildungen curated: copied=%d", fort_copied)
    await nc.aclose()
    return {
        "wiki_copied": wiki_copied,
        "wiki_skipped_stub": wiki_skipped_stub,
        "fortbildungen_copied": fort_copied,
    }


if __name__ == "__main__":
    result = asyncio.run(curate_all())
    print("Curation complete:", result)
