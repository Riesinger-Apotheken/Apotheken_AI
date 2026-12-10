from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import re
import urllib.parse
import uuid
from collections.abc import AsyncIterator
from pathlib import Path, PurePosixPath
from typing import Any
from zoneinfo import ZoneInfo

import httpx
from bs4 import BeautifulSoup
from qdrant_client import AsyncQdrantClient, models

from apotheken_ai.clients.nextcloud import extract_text_from_bytes
from apotheken_ai.clients.pool import get_router, get_staff_nc
from apotheken_ai.clients.research import ResearchSource, search_europepmc
from apotheken_ai.config import Settings, get_settings
from apotheken_ai.mcp_servers.mcp_brain_rag import (
    SUPPORTED_RAG_EXTS,
    _chunk_text,
    _delete_points_for_nc_path,
    _parse_frontmatter,
    _prune_stale_paths_in_qdrant,
    _sigmoid,
)
from apotheken_ai.orchestrator.registry import get_agent
from apotheken_ai.privacy import redact_accidental_pii

logger = logging.getLogger(__name__)

BERLIN_TZ = ZoneInfo("Europe/Berlin")

SHOP_URLS: dict[str, str] = {
    "buttenwiesen": "https://www.medi-now.de/apotheke-buttenwiesen",
    "dillingen": "https://www.medi-now.de/cosmas-apotheke-dillingen",
    "gundelfingen": "https://www.medi-now.de/stadt-apotheke-gundelfingen",
    "meitingen": "https://www.medi-now.de/rathaus-apotheke-meitingen",
    "wertingen": "https://www.medi-now.de/martinus-apotheke-wertingen",
    "altenmuenster": "https://www.medi-now.de/martinus-apotheke-wertingen",
}

BRANCH_TITLES: dict[str, str] = {
    "buttenwiesen": "Apotheke Buttenwiesen",
    "dillingen": "Cosmas-Apotheke Dillingen",
    "gundelfingen": "Stadtapotheke Gundelfingen",
    "meitingen": "Rathaus-Apotheke Meitingen",
    "wertingen": "Martinus-Apotheke Wertingen",
    "altenmuenster": "Medipoint Altenmünster (betreut durch Wertingen)",
}

ATTACHMENT_RE = re.compile(r"!\[[^\]]*\]\([^)]*\.attachments[^)]*\)\s*", flags=re.IGNORECASE)
STUB_HEADING_RE = re.compile(r"^#{1,6}\s+[^\n]+:\s*$", flags=re.MULTILINE)
STUB_BULLET_RE = re.compile(r"^[-*]\s*$", flags=re.MULTILINE)

_WEBSITE_FILE_SNAPSHOTS: dict[str, tuple[int, str]] = {}
_SNAPSHOTS_LOADED: bool = False
_CACHED_RAG_CONTEXT: str = ""
_LAST_RAG_SYNC_TS: float = 0.0
_SYNC_LOCK = asyncio.Lock()


def _snapshot_file_path(cfg: Settings) -> Path | None:
    if not cfg.data_dir:
        return None
    return Path(cfg.data_dir) / "website_kb_snapshots.json"


def _load_website_snapshots(cfg: Settings) -> None:
    global _SNAPSHOTS_LOADED
    _SNAPSHOTS_LOADED = True
    snap_path = _snapshot_file_path(cfg)
    if snap_path is None or not snap_path.is_file():
        return
    try:
        raw = json.loads(snap_path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            for k, v in raw.items():
                if isinstance(v, list) and len(v) == 2:
                    _WEBSITE_FILE_SNAPSHOTS[str(k)] = (int(v[0]), str(v[1]))
    except Exception as exc:
        logger.debug("Ignoring unreadable website KB snapshot cache: %s", exc)


def _save_website_snapshots(cfg: Settings) -> None:
    snap_path = _snapshot_file_path(cfg)
    if snap_path is None:
        return
    try:
        snap_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {k: [v[0], v[1]] for k, v in _WEBSITE_FILE_SNAPSHOTS.items()}
        snap_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    except Exception as exc:
        logger.debug("Could not persist website KB snapshot cache: %s", exc)

RAW_TOOL_CALL_RE = re.compile(
    r"(?:<think>.*?</think>|<tool_call>.*?</tool_call>|<tool_call>.*$|<function=[^>]*>.*?</function>)",
    flags=re.DOTALL | re.IGNORECASE,
)


def _strip_raw_tool_calls(text: str) -> str:
    """Strip any leaked <think>, <tool_call>, or <function=...> XML fragments from text."""
    cleaned = RAW_TOOL_CALL_RE.sub("", text or "")
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def sanitize_wiki_markdown(raw_text: str) -> str:
    """Strip broken Nextcloud .attachments image links and normalize whitespace."""
    cleaned = ATTACHMENT_RE.sub("", raw_text or "")
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def is_meaningful_wiki_markdown(raw_text: str) -> bool:
    """Return True if markdown contains real content rather than an empty wiki template stub."""
    stripped = sanitize_wiki_markdown(raw_text)
    if not stripped:
        return False
    without_template_chrome = STUB_HEADING_RE.sub("", stripped)
    without_template_chrome = STUB_BULLET_RE.sub("", without_template_chrome)
    compact = re.sub(r"\s+", " ", without_template_chrome).strip()
    return len(compact) >= 60


def _normalize_location_slug(location_slug: str | None) -> str:
    slug = (location_slug or "wertingen").strip().lower()
    if slug in SHOP_URLS:
        return slug
    return "wertingen"


def _deterministic_website_point_id(source_key: str, chunk_idx: int) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"riesinger-website-kb://{source_key}#chunk-{chunk_idx}"))


def _format_source_label(nc_path: str, filename: str, category: str) -> str:
    if nc_path.startswith("website://"):
        return f"Riesinger Website ({filename or 'Allgemein'})"
    low_path = nc_path.lower()
    stem = PurePosixPath(filename or nc_path).stem
    if "eigenmarken" in low_path:
        return f"Eigenmarken-Wiki: {stem}"
    if "01_eigenmarken-und-pharmawiki" in low_path:
        return f"Pharma-Wiki: {stem}"
    if "02_fortbildungen-freigegeben" in low_path:
        return f"Fachwissen: {stem}"
    if "03_lieferzeiten" in low_path:
        return f"Service-Info: {stem}"
    return f"Apotheken-Wissen: {stem or category}"


async def ensure_website_collection(settings: Settings | None = None) -> AsyncQdrantClient:
    """Ensure the isolated public website Qdrant collection exists."""
    cfg = settings or get_settings()
    client = AsyncQdrantClient(url=cfg.qdrant_url)
    exists = await client.collection_exists(cfg.website_qdrant_collection)
    if not exists:
        await client.create_collection(
            collection_name=cfg.website_qdrant_collection,
            vectors_config=models.VectorParams(
                size=cfg.lemonade_embed_dim,
                distance=models.Distance.COSINE,
            ),
        )
        for field_name in ("domain", "nc_path"):
            await client.create_payload_index(
                collection_name=cfg.website_qdrant_collection,
                field_name=field_name,
                field_schema=models.PayloadSchemaType.KEYWORD,
            )
    return client


def _split_rag_sections(markdown: str) -> list[tuple[str, str]]:
    """Split website rag-context.md by level-2 headings into (title, section_text) pairs."""
    sections: list[tuple[str, str]] = []
    cur_title = "Allgemein"
    cur_lines: list[str] = []
    for line in (markdown or "").splitlines():
        if line.startswith("## "):
            body = "\n".join(cur_lines).strip()
            if len(body) >= 40:
                sections.append((cur_title, body))
            cur_title = line[3:].strip()
            cur_lines = [line]
        else:
            cur_lines.append(line)
    tail = "\n".join(cur_lines).strip()
    if len(tail) >= 40:
        sections.append((cur_title, tail))
    return sections


async def _upsert_source_chunks(
    qdrant: AsyncQdrantClient,
    collection_name: str,
    *,
    source_key: str,
    filename: str,
    domain: str,
    text: str,
) -> int:
    router = get_router()
    chunks = _chunk_text(text)
    if not chunks:
        await _delete_points_for_nc_path(qdrant, collection_name, source_key)
        return 0
    vectors = await router.embed(chunks)
    await _delete_points_for_nc_path(qdrant, collection_name, source_key)
    points = [
        models.PointStruct(
            id=_deterministic_website_point_id(source_key, idx),
            vector=vec,
            payload={
                "nc_path": source_key,
                "filename": filename,
                "domain": domain,
                "chunk_idx": idx,
                "text": chunk,
            },
        )
        for idx, (chunk, vec) in enumerate(zip(chunks, vectors))
    ]
    await qdrant.upsert(collection_name=collection_name, points=points)
    return len(points)


async def sync_website_public_kb(
    *,
    force_rag_refresh: bool = False,
    force_reindex_all: bool = False,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """Incrementally sync KI-Workspace/20_Website-Bot-Wissen and public rag-context.md into isolated Qdrant."""
    async with _SYNC_LOCK:
        global _CACHED_RAG_CONTEXT, _LAST_RAG_SYNC_TS
        cfg = settings or get_settings()
        if not _SNAPSHOTS_LOADED and not force_reindex_all:
            _load_website_snapshots(cfg)
        nc = get_staff_nc()
        qdrant = await ensure_website_collection(cfg)
        collection_name = cfg.website_qdrant_collection
        kb_prefix = cfg.website_kb_nc_path.strip().strip("/")

        indexed_files = 0
        indexed_chunks = 0
        pruned_files = 0
        rag_sections_indexed = 0
        skipped: list[str] = []

        try:
            files = await nc.walk_files(kb_prefix, max_files=600)
            present_paths: set[str] = set()

            for entry in files:
                ext = PurePosixPath(entry.rel_path).suffix.lower()
                if ext not in SUPPORTED_RAG_EXTS:
                    continue
                present_paths.add(entry.rel_path)

                snap = (int(entry.size or 0), str(entry.last_modified or ""))
                if not force_reindex_all and _WEBSITE_FILE_SNAPSHOTS.get(entry.rel_path) == snap:
                    continue

                try:
                    raw = await nc.download_bytes(entry.rel_path)
                    text = await asyncio.to_thread(extract_text_from_bytes, raw, ext)
                except Exception as exc:
                    skipped.append(f"{entry.rel_path}: {exc}")
                    continue

                if ext == ".md":
                    if not is_meaningful_wiki_markdown(text):
                        await _delete_points_for_nc_path(qdrant, collection_name, entry.rel_path)
                        _WEBSITE_FILE_SNAPSHOTS[entry.rel_path] = snap
                        continue
                    fm = _parse_frontmatter(text)
                    domain = str(fm.get("category") or "wissen")
                    clean_text = sanitize_wiki_markdown(text)
                else:
                    if len(text.strip()) < 40:
                        await _delete_points_for_nc_path(qdrant, collection_name, entry.rel_path)
                        _WEBSITE_FILE_SNAPSHOTS[entry.rel_path] = snap
                        continue
                    domain = "fortbildung" if "fortbildung" in entry.rel_path.lower() else "wissen"
                    clean_text = text.strip()

                try:
                    chunk_count = await _upsert_source_chunks(
                        qdrant,
                        collection_name,
                        source_key=entry.rel_path,
                        filename=entry.name,
                        domain=domain,
                        text=clean_text,
                    )
                    _WEBSITE_FILE_SNAPSHOTS[entry.rel_path] = snap
                    if chunk_count > 0:
                        indexed_files += 1
                        indexed_chunks += chunk_count
                except Exception as exc:
                    skipped.append(f"{entry.rel_path}: embed error: {exc}")

            if len(files) < 600:
                pruned_files = await _prune_stale_paths_in_qdrant(
                    qdrant, collection_name, kb_prefix, present_paths
                )
                for tracked in list(_WEBSITE_FILE_SNAPSHOTS):
                    if tracked not in present_paths:
                        _WEBSITE_FILE_SNAPSHOTS.pop(tracked, None)

            now_mono = asyncio.get_running_loop().time()
            if cfg.website_rag_context_url and (force_rag_refresh or (now_mono - _LAST_RAG_SYNC_TS) >= 1800.0):
                try:
                    async with httpx.AsyncClient(timeout=20.0, follow_redirects=True) as client:
                        resp = await client.get(cfg.website_rag_context_url)
                        if resp.status_code == 200 and len(resp.text) > 100:
                            _CACHED_RAG_CONTEXT = resp.text
                            _LAST_RAG_SYNC_TS = now_mono
                            sections = _split_rag_sections(resp.text)
                            section_keys: set[str] = set()
                            for idx, (sec_title, sec_body) in enumerate(sections):
                                slug = re.sub(r"[^a-z0-9]+", "-", sec_title.lower()).strip("-") or f"sec-{idx}"
                                skey = f"website://rag-context.md#{slug}"
                                section_keys.add(skey)
                                cnt = await _upsert_source_chunks(
                                    qdrant,
                                    collection_name,
                                    source_key=skey,
                                    filename=sec_title,
                                    domain="website",
                                    text=sec_body,
                                )
                                rag_sections_indexed += 1 if cnt else 0
                            await _prune_stale_paths_in_qdrant(
                                qdrant, collection_name, "website://", section_keys
                            )
                except Exception as exc:
                    skipped.append(f"website_rag: {exc}")

            snap_path = _snapshot_file_path(cfg)
            if indexed_files > 0 or pruned_files > 0 or (snap_path is not None and not snap_path.exists()):
                _save_website_snapshots(cfg)

            return {
                "collection": collection_name,
                "nc_path": kb_prefix,
                "indexed_files": indexed_files,
                "indexed_chunks": indexed_chunks,
                "pruned_files": pruned_files,
                "rag_sections_indexed": rag_sections_indexed,
                "skipped": skipped[:10],
            }
        finally:
            await qdrant.close()


async def query_website_public_kb(
    question: str,
    category: str = "",
    top_k: int = 5,
    settings: Settings | None = None,
) -> list[dict[str, Any]]:
    """Query the isolated public website Qdrant collection with BGE reranking."""
    cfg = settings or get_settings()
    router = get_router()
    qdrant = await ensure_website_collection(cfg)
    try:
        qvec = (await router.embed([question]))[0]
        query_filter = (
            models.Filter(
                must=[models.FieldCondition(key="domain", match=models.MatchValue(value=category))]
            )
            if category
            else None
        )
        res = await qdrant.query_points(
            collection_name=cfg.website_qdrant_collection,
            query=qvec,
            query_filter=query_filter,
            limit=max(12, top_k * 3),
            with_payload=True,
        )
        hits = res.points or []
        if category and len(hits) < 2:
            unfiltered = await qdrant.query_points(
                collection_name=cfg.website_qdrant_collection,
                query=qvec,
                query_filter=None,
                limit=max(12, top_k * 3),
                with_payload=True,
            )
            seen_ids = {h.id for h in hits}
            for pt in unfiltered.points or []:
                if pt.id not in seen_ids:
                    hits.append(pt)
                    seen_ids.add(pt.id)
        if not hits:
            return []

        docs = [h.payload.get("text", "") for h in hits]
        scored = await router.rerank_with_scores(question, docs, top_n=top_k)
        out: list[dict[str, Any]] = []
        for idx, logit in scored:
            if 0 <= idx < len(hits):
                p = hits[idx].payload or {}
                nc_path = str(p.get("nc_path", ""))
                filename = str(p.get("filename", ""))
                domain = str(p.get("domain", ""))
                vec_score = round(float(hits[idx].score), 4)
                rerank_score = round(_sigmoid(logit), 4) if logit is not None else None
                out.append(
                    {
                        "source_label": _format_source_label(nc_path, filename, domain),
                        "source_type": "website" if nc_path.startswith("website://") else "knowledge_base",
                        "domain": domain,
                        "score": rerank_score if rerank_score is not None else vec_score,
                        "excerpt": str(p.get("text", "")),
                    }
                )
        if len(out) > 1 and float(out[0].get("score", 0.0)) >= 0.50:
            filtered = [item for item in out if float(item.get("score", 0.0)) >= 0.25]
            if filtered:
                out = filtered
        return out
    finally:
        await qdrant.close()


def compute_delivery_guidance(
    location_slug: str = "wertingen",
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    """Compute realistic wholesale pickup guidance based on current Berlin time and branch."""
    slug = _normalize_location_slug(location_slug)
    branch_title = BRANCH_TITLES.get(slug, slug.capitalize())
    current = now.astimezone(BERLIN_TZ) if now is not None else dt.datetime.now(BERLIN_TZ)
    weekday = current.weekday()  # 0=Mon .. 6=Sun
    hhmm = current.hour * 60 + current.minute

    if weekday < 5:  # Mon-Fri
        if hhmm <= 12 * 60 + 45:
            next_window = (
                f"Bei Bestellung heute bis 12:45 Uhr voraussichtlich ab ca. 15:30 Uhr in {branch_title} abholbereit "
                "(sofern beim Großhandel verfügbar)."
            )
        elif hhmm <= 15 * 60 + 45:
            next_window = (
                f"Bei Bestellung heute bis 15:45 Uhr voraussichtlich ab ca. 18:00 Uhr in {branch_title} abholbereit "
                "(je nach Öffnungszeit und Großhandelsverfügbarkeit)."
            )
        elif hhmm <= 18 * 60 + 50:
            next_window = (
                f"Bei Bestellung heute bis 18:50 Uhr über Nacht am nächsten Werktag morgens in {branch_title} abholbereit."
            )
        else:
            next_window = (
                f"Der heutige letzte Großhandels-Bestellschluss (18:50 Uhr) ist bereits vorbei; "
                f"die nächste Lieferung erfolgt regulär mit dem nächsten Werktags-Lauf für {branch_title}."
            )
    elif weekday == 5:  # Saturday
        next_window = (
            f"Am Wochenende erfolgt die nächste reguläre Großhandels-Lieferung für {branch_title} am nächsten Werktag (Montag); "
            "dringende Akutversorgung übernimmt die diensthabende Notdienst-Apotheke."
        )
    else:  # Sunday
        next_window = (
            f"Sonntags findet kein regulärer Großhandels-Lauf statt. Bestellungen werden am Montag im nächsten Lauf "
            f"(Standard: bis 12:45 Uhr → ca. 15:30 Uhr) für {branch_title} bearbeitet."
        )

    return {
        "branch_slug": slug,
        "branch_title": branch_title,
        "current_time_berlin": current.strftime("%A, %d.%m.%Y %H:%M Uhr"),
        "next_expected_pickup": next_window,
        "standard_cutoffs": [
            "Bis 12:45 Uhr bestellt → ca. 15:30 Uhr am selben Tag abholbereit",
            "Bis 15:45 Uhr bestellt → ca. 18:00 Uhr am selben Tag abholbereit",
            "Bis 18:50 Uhr bestellt → über Nacht am nächsten Werktag morgens abholbereit",
        ],
        "note": (
            "Richtwerte für verfügbare Großhandels-Artikel; je nach Filiale, individuellem Großhändler und Öffnungszeiten "
            "kann die genaue Abholzeit leicht abweichen. Direktimport-/Rezeptur- oder Herstellerartikel haben längere Lieferzeiten."
        ),
    }


def _extract_branch_hours_snippet(rag_text: str, branch_title: str) -> str:
    if not rag_text:
        return ""
    city_hint = branch_title.split()[-1].lower()
    lines = rag_text.splitlines()
    for idx, line in enumerate(lines):
        if line.startswith("### ") and city_hint in line.lower():
            return "\n".join(lines[idx : idx + 10]).strip()
    return ""


async def get_delivery_and_branch_info(
    location_slug: str = "wertingen",
    topic: str = "all",
    *,
    now: dt.datetime | None = None,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """Return wholesale delivery cutoffs plus live website hours/Notdienst context."""
    global _CACHED_RAG_CONTEXT
    cfg = settings or get_settings()
    info = compute_delivery_guidance(location_slug, now=now)

    if not _CACHED_RAG_CONTEXT and cfg.website_rag_context_url:
        try:
            async with httpx.AsyncClient(timeout=10.0, follow_redirects=True) as client:
                r = await client.get(cfg.website_rag_context_url)
                if r.status_code == 200:
                    _CACHED_RAG_CONTEXT = r.text
        except Exception as exc:
            logger.debug("Lazy RAG context fetch skipped: %s", exc)

    hours_snippet = _extract_branch_hours_snippet(_CACHED_RAG_CONTEXT, info["branch_title"])
    if hours_snippet:
        info["branch_hours"] = hours_snippet
    info["topic"] = topic
    info["notdienst_url"] = "https://riesinger24.de/notdienst"
    return info


def _normalize_medi_now_price(raw_price: str) -> str:
    clean = re.sub(r"\s+", " ", (raw_price or "").replace("\xa0", " ")).strip()
    if not clean:
        return ""
    m = re.search(r"(\d+(?:[.,]\d{1,2})?)", clean)
    if m:
        num = m.group(1).replace(".", ",")
        if "," not in num:
            num = f"{num},00"
        return f"{num} €"
    return clean.split("€")[0].strip() + " €" if "€" in clean else clean


def _parse_medi_now_detail_page(
    soup: BeautifulSoup,
    final_url: str,
    branch_slug: str,
    fallback_url: str,
) -> list[dict[str, Any]]:
    """Parse a Medi-Now single-product detail page after a 302 exact-match redirect."""
    title = ""
    pzn = ""
    price = ""
    shop_url = final_url or fallback_url

    for sc in soup.select('script[type="application/ld+json"]'):
        try:
            data = json.loads(sc.get_text(strip=True) or "{}")
        except Exception:
            continue
        candidates = data if isinstance(data, list) else [data]
        for obj in candidates:
            if not isinstance(obj, dict) or obj.get("@type") != "Product":
                continue
            title = str(obj.get("name") or "").strip()
            pzn = str(obj.get("productID") or obj.get("sku") or "").strip()
            offers = obj.get("offers")
            if isinstance(offers, list) and offers:
                offers = offers[0]
            if isinstance(offers, dict) and offers.get("price") is not None:
                price = _normalize_medi_now_price(str(offers["price"]))
            if obj.get("url"):
                shop_url = str(obj["url"])
            break
        if title:
            break

    if not title:
        h1 = soup.select_one("h1")
        title = re.sub(r"\s+", " ", h1.get_text(" ", strip=True)) if h1 else ""
    if not title:
        return []

    if not pzn:
        m_pzn = re.search(r"/(\d{7,8})(?:[/?#]|$)", shop_url)
        if m_pzn:
            pzn = m_pzn.group(1)

    if not price:
        price_el = soup.select_one(".hl-2.text-primary, .text-primary")
        if price_el:
            price = _normalize_medi_now_price(price_el.get_text(" ", strip=True))

    avail_raw = ""
    for span in soup.select("span.font-bold"):
        txt = re.sub(r"\s+", " ", span.get_text(" ", strip=True))
        if any(k in txt.lower() for k in ("verfügbar", "lieferbar", "bestellbar")):
            avail_raw = txt
            break
    low_avail = avail_raw.lower()
    in_stock = "sofort lieferbar" in low_avail or "sofort verfügbar" in low_avail
    availability = (
        "Auf Lager"
        if in_stock
        else ("Bestellbar" if "bestellbar" in low_avail else avail_raw or "Auf Anfrage")
    )

    size = ""
    title_text = soup.title.get_text(" ", strip=True) if soup.title else ""
    m_size = re.search(r"\b(\d+(?:[.,]\d+)?\s*(?:Stück|St|ml|g|Kapseln|Tabletten|Gummies|Sprühstöße))\b", title_text, re.I)
    if m_size:
        size = m_size.group(1)
    else:
        for td in soup.select("td"):
            td_txt = td.get_text(" ", strip=True)
            if re.fullmatch(r"\d+(?:[.,]\d+)?\s*(?:Stück|St|ml|g|Kapseln|Tabletten|Gummies)", td_txt, re.I):
                size = td_txt
                break

    base_url = SHOP_URLS.get(branch_slug, SHOP_URLS["wertingen"])
    if pzn and not shop_url.endswith(pzn):
        shop_url = f"{base_url}/{pzn}"

    return [
        {
            "name": title,
            "pzn": pzn,
            "price": price,
            "size": size,
            "availability": availability,
            "in_stock": in_stock,
            "branch_slug": branch_slug,
            "branch_title": BRANCH_TITLES.get(branch_slug, branch_slug.capitalize()),
            "shop_url": shop_url,
        }
    ]


async def _fetch_medi_now_branch(
    client: httpx.AsyncClient,
    query: str,
    branch_slug: str,
) -> list[dict[str, Any]]:
    base_url = SHOP_URLS.get(branch_slug, SHOP_URLS["wertingen"])
    encoded = urllib.parse.quote_plus(query.strip())
    url = f"{base_url}/search/result.html?term={encoded}"
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
        )
    }
    resp = await client.get(url, headers=headers)
    if resp.status_code != 200:
        return []

    soup = BeautifulSoup(resp.text, "html.parser")
    articles = soup.select("article")
    if not articles:
        return _parse_medi_now_detail_page(soup, str(resp.url), branch_slug, url)

    products: list[dict[str, Any]] = []
    seen_pzns: set[str] = set()
    for art in articles:
        title_el = art.select_one(".product-box__title")
        title = title_el.get_text(strip=True) if title_el else ""
        if not title:
            continue
        pzn = ""
        size = ""
        meta_list = art.select(".product-box__meta-list li")
        if len(meta_list) >= 2:
            size = meta_list[0].get_text(strip=True)
            pzn_text = meta_list[1].get_text(strip=True)
            if "PZN:" in pzn_text:
                pzn = pzn_text.replace("PZN:", "").replace("•", "").strip()
        if pzn and pzn in seen_pzns:
            continue
        if pzn:
            seen_pzns.add(pzn)

        price_el = art.select_one(".product-box__price")
        raw_price = price_el.get_text(strip=True) if price_el else ""
        price = _normalize_medi_now_price(raw_price)

        avail_el = art.select_one(".font-bold")
        avail_raw = re.sub(r"\s+", " ", avail_el.get_text(" ", strip=True)) if avail_el else ""
        low_avail = avail_raw.lower()
        in_stock = "sofort lieferbar" in low_avail or "sofort verfügbar" in low_avail
        availability = (
            "Auf Lager"
            if in_stock
            else ("Bestellbar" if "bestellbar" in low_avail else avail_raw or "Auf Anfrage")
        )
        shop_url = f"{base_url}/{pzn}" if pzn else url

        products.append(
            {
                "name": title,
                "pzn": pzn,
                "price": price,
                "size": size,
                "availability": availability,
                "in_stock": in_stock,
                "branch_slug": branch_slug,
                "branch_title": BRANCH_TITLES.get(branch_slug, branch_slug.capitalize()),
                "shop_url": shop_url,
            }
        )
        if len(products) >= 6:
            break
    return products


async def search_medication_stock(
    query: str,
    location_slug: str = "wertingen",
    check_other_branches: bool = True,
    *,
    http_client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """Query live Medi-Now availability & pricing for a product in the selected branch."""
    slug = _normalize_location_slug(location_slug)
    clean_query = (query or "").strip()
    if not clean_query:
        return {"query": "", "branch_slug": slug, "products": [], "other_branch_hits": []}

    owned_client = http_client is None
    client = http_client or httpx.AsyncClient(timeout=12.0, follow_redirects=True)
    try:
        primary = await _fetch_medi_now_branch(client, clean_query, slug)
        other_hits: list[dict[str, Any]] = []
        if check_other_branches and not any(p.get("in_stock") for p in primary):
            siblings = [s for s in ("wertingen", "buttenwiesen", "dillingen", "gundelfingen", "meitingen") if s != slug][:2]
            sib_results = await asyncio.gather(
                *(_fetch_medi_now_branch(client, clean_query, sib) for sib in siblings),
                return_exceptions=True,
            )
            for sib_res in sib_results:
                if isinstance(sib_res, Exception) or not sib_res:
                    continue
                other_hits.extend([p for p in sib_res if p.get("in_stock")][:2])
                if len(other_hits) >= 2:
                    break

        return {
            "query": clean_query,
            "branch_slug": slug,
            "branch_title": BRANCH_TITLES.get(slug, slug.capitalize()),
            "products": primary,
            "other_branch_hits": other_hits,
        }
    except Exception as exc:
        logger.warning("Medi-Now search failed for %s (%s): %s", clean_query, slug, exc)
        return {"query": clean_query, "branch_slug": slug, "products": [], "other_branch_hits": [], "error": str(exc)}
    finally:
        if owned_client:
            await client.aclose()


async def search_pubmed_sanitized(query: str, max_results: int = 4) -> list[dict[str, str]]:
    """Strip any accidental PII before querying EuropePMC/PubMed literature."""
    redacted = redact_accidental_pii(query or "")
    # Remove placeholder tokens (English and German redaction tags) before sending to public scientific search
    clean_query = re.sub(r"\[(?:REDACTED_[A-Z0-9_]+|[A-ZÄÖÜ0-9-]+-ENTFERNT)\]", " ", redacted)
    clean_query = re.sub(r"\s+", " ", clean_query).strip()
    if len(clean_query) < 2:
        return []

    hits: list[ResearchSource] = await search_europepmc(clean_query, max_results=max_results)
    return [
        {
            "title": h.title,
            "url": h.url,
            "snippet": h.snippet,
            "source_type": "pubmed",
        }
        for h in hits
    ]


_WEBSITE_BOT_TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "search_public_knowledge",
            "description": (
                "Durchsucht Eigenmarken-Wiki, Pharma-Wiki, freigegebene Fortbildungen und Website-Leistungen/Vorträge."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "question": {"type": "string", "description": "Konkrete Suchfrage auf Deutsch"},
                },
                "required": ["question"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_medication_stock",
            "description": (
                "Prüft Live-Verfügbarkeit, PZN, Preis und Shop-Link eines Arzneimittels/Produkts in der gewählten Filiale."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Produktname, Wirkstoff oder PZN"},
                    "check_other_branches": {
                        "type": "boolean",
                        "description": "Bei Nichtverfügbarkeit andere Riesinger-Filialen mitprüfen",
                    },
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_delivery_and_branch_info",
            "description": (
                "Liefert Großhandels-Bestell-/Lieferzeiten (mit aktueller Uhrzeit), Öffnungszeiten und Notdienst-Infos."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "topic": {"type": "string", "description": "delivery, hours oder notdienst"},
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_pubmed",
            "description": (
                "Durchsucht medizinische Fachliteratur (PubMed/EuropePMC) anhand anonymer wissenschaftlicher Begriffe."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Anonyme medizinische/pharmazeutische Suchanfrage"},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "offer_staff_handoff",
            "description": (
                "Aktiviert das Übergabe-Formular im Chat, damit der Kunde seine Frage inkl. Telefonnummer oder E-Mail an einen Mitarbeiter senden kann."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "reason": {"type": "string", "description": "Kurzer Grund für die Mitarbeiter-Rückfrage"},
                    "suggested_question": {
                        "type": "string",
                        "description": "Zusammengefasste Frage des Kunden für das Apotheken-Team",
                    },
                },
                "required": ["reason", "suggested_question"],
            },
        },
    },
]


def _tool_status_label(fn_name: str, args: dict[str, Any], branch_title: str) -> str:
    if fn_name == "search_public_knowledge":
        q = str(args.get("question") or "").strip()
        short_q = (q[:42] + "…") if len(q) > 45 else q
        return f"Durchsuche Eigenmarken- & Pharma-Wiki nach „{short_q}“" if short_q else "Durchsuche Eigenmarken- & Pharma-Wiki…"
    if fn_name == "search_medication_stock":
        q = str(args.get("query") or "").strip()
        short_q = (q[:35] + "…") if len(q) > 38 else q
        return f"Prüfe Live-Verfügbarkeit für „{short_q}“ ({branch_title})" if short_q else f"Prüfe Live-Verfügbarkeit ({branch_title})"
    if fn_name == "get_delivery_and_branch_info":
        return f"Prüfe Großhandels-Lieferzeiten & Öffnungszeiten ({branch_title})"
    if fn_name == "search_pubmed":
        q = str(args.get("query") or "").strip()
        short_q = (q[:38] + "…") if len(q) > 41 else q
        return f"Recherchiere Studien auf PubMed zu „{short_q}“" if short_q else "Recherchiere Fachstudien auf PubMed…"
    if fn_name == "offer_staff_handoff":
        return f"Bereite Übergabe-Formular für {branch_title} vor"
    return f"Führe Tool {fn_name} aus"


async def stream_website_pharmacist_chat(
    message: str,
    *,
    history: list[dict[str, str]] | None = None,
    location_slug: str = "wertingen",
    settings: Settings | None = None,
) -> AsyncIterator[dict[str, Any]]:
    """Run privacy-locked local_only Online-Apotheker chat, yielding status/thinking/token/done events."""
    cfg = settings or get_settings()
    agent = get_agent("website_pharmacist")
    if agent is None:
        raise KeyError("Unbekannter Agent: website_pharmacist")

    slug = _normalize_location_slug(location_slug)
    branch_title = BRANCH_TITLES.get(slug, slug.capitalize())
    router = get_router()

    user_msg = (message or "").strip()
    history_turns = [
        {"role": t["role"], "content": t.get("content", "")}
        for t in (history or [])[-10:]
        if t.get("role") in ("user", "assistant") and (t.get("content") or "").strip()
    ]

    now_str = dt.datetime.now(BERLIN_TZ).strftime("%A, %d.%m.%Y %H:%M Uhr")
    system_prompt = (
        f"{agent.system_prompt.strip()}\n\n"
        f"AKTIVER STANDORT DES KUNDEN: {branch_title} (slug: {slug})\n"
        f"AKTUELLE ORTSZEIT: {now_str}\n"
        "Nutze bei Produkt-, Wissens-, Lieferzeit- oder Literaturfragen gezielt deine Tools, bevor du antwortest."
    )

    convo: list[dict[str, Any]] = [
        {"role": "system", "content": system_prompt},
        *history_turns,
        {"role": "user", "content": user_msg},
    ]

    yield {"type": "status", "label": "Analysiere Ihre Frage…"}

    collected_products: list[dict[str, Any]] = []
    seen_product_keys: set[tuple[str, str]] = set()
    collected_sources: list[dict[str, str]] = []
    seen_source_keys: set[tuple[str, str]] = set()
    handoff_payload: dict[str, Any] | None = None
    last_reply: dict[str, Any] = {}
    tools_were_called = False
    raw_tool_leak = False

    async def _exec_tool(fn_name: str, args: dict[str, Any]) -> Any:
        nonlocal handoff_payload
        if fn_name == "search_public_knowledge":
            hits = await query_website_public_kb(
                question=str(args.get("question") or user_msg),
                category=str(args.get("category") or ""),
                top_k=4,
                settings=cfg,
            )
            for h in hits:
                key = (str(h.get("source_label", "")), "")
                if key[0] and key not in seen_source_keys:
                    seen_source_keys.add(key)
                    collected_sources.append(
                        {
                            "title": str(h["source_label"]),
                            "url": "",
                            "source_type": str(h.get("source_type", "knowledge_base")),
                        }
                    )
            return hits
        if fn_name == "search_medication_stock":
            stock = await search_medication_stock(
                query=str(args.get("query") or ""),
                location_slug=slug,
                check_other_branches=bool(args.get("check_other_branches", True)),
            )
            for p in (stock.get("products") or []) + (stock.get("other_branch_hits") or []):
                pkey = (str(p.get("name", "")), str(p.get("pzn", "")))
                if pkey not in seen_product_keys:
                    seen_product_keys.add(pkey)
                    collected_products.append(p)
            return stock
        if fn_name == "get_delivery_and_branch_info":
            return await get_delivery_and_branch_info(
                location_slug=slug,
                topic=str(args.get("topic") or "all"),
                settings=cfg,
            )
        if fn_name == "search_pubmed":
            pm_hits = await search_pubmed_sanitized(str(args.get("query") or ""))
            for pm in pm_hits:
                key = (pm["title"], pm["url"])
                if key not in seen_source_keys:
                    seen_source_keys.add(key)
                    collected_sources.append(
                        {
                            "title": pm["title"],
                            "url": pm["url"],
                            "source_type": "pubmed",
                        }
                    )
            return pm_hits
        if fn_name == "offer_staff_handoff":
            handoff_payload = {
                "recommended": True,
                "reason": str(args.get("reason") or "Persönliche Rücksprache mit unserem Apothekenteam"),
                "suggested_question": str(args.get("suggested_question") or user_msg),
                "branch_slug": slug,
                "branch_title": branch_title,
            }
            snap_path = _snapshot_file_path(cfg)
            if indexed_files > 0 or pruned_files > 0 or (snap_path is not None and not snap_path.exists()):
                _save_website_snapshots(cfg)

            return {"status": "handoff_form_enabled", "branch_title": branch_title}
        return {"error": f"Unbekanntes Tool: {fn_name}"}

    for _round_idx in range(2):
        last_reply = await router.chat_with_tools(
            messages=convo,
            tools=_WEBSITE_BOT_TOOLS,
            privacy="local_only",
            prefer_frontier=False,
            fast=True,
            temperature=0.2,
            max_tokens=512,
            enable_thinking=False,
        )
        raw_round_text = (last_reply.get("raw_text") or last_reply.get("text") or "").strip()
        if "<tool_call" in raw_round_text.lower() or "<function=" in raw_round_text.lower():
            raw_tool_leak = True

        tool_calls = last_reply.get("tool_calls") or []
        if not tool_calls:
            break

        tools_were_called = True
        assistant_msg: dict[str, Any] = {
            "role": "assistant",
            "content": _strip_raw_tool_calls(last_reply.get("text") or ""),
            "tool_calls": [
                {
                    "id": tc["id"],
                    "type": "function",
                    "function": {"name": tc["name"], "arguments": tc["arguments"]},
                }
                for tc in tool_calls
            ],
        }
        convo.append(assistant_msg)

        parsed_calls: list[tuple[dict[str, Any], dict[str, Any]]] = []
        stock_count = 0
        for tc in tool_calls:
            try:
                args = json.loads(tc["arguments"]) if isinstance(tc["arguments"], str) else {}
            except Exception:
                args = {}
            if tc["name"] == "search_medication_stock":
                stock_count += 1
                if stock_count > 3:
                    continue
            parsed_calls.append((tc, args))
            yield {"type": "status", "label": _tool_status_label(tc["name"], args, branch_title)}

        results = await asyncio.gather(
            *(_exec_tool(tc["name"], args) for tc, args in parsed_calls),
            return_exceptions=True,
        )
        for (tc, _args), res in zip(parsed_calls, results):
            payload = {"error": str(res)} if isinstance(res, Exception) else res
            convo.append(
                {
                    "role": "tool",
                    "tool_call_id": tc["id"],
                    "content": json.dumps(payload, ensure_ascii=False)[:4500],
                }
            )

    # Sort products: in-stock primary branch first
    collected_products.sort(
        key=lambda p: (
            0 if (p.get("branch_slug") == slug and p.get("in_stock")) else (1 if p.get("in_stock") else 2)
        )
    )

    direct_clean = _strip_raw_tool_calls(last_reply.get("text") or "")
    final_thinking = ""
    final_model = str(last_reply.get("model") or "")

    if not tools_were_called and not raw_tool_leak and direct_clean:
        reply_text = direct_clean
        yield {"type": "token", "delta": reply_text}
    else:
        yield {"type": "status", "label": "Werte Ergebnisse aus & formuliere Antwort…"}
        synth_messages = [
            *convo,
            {
                "role": "user",
                "content": (
                    "Alle Recherchen liegen nun vollständig vor. Denke auf Deutsch sehr kurz nach "
                    "(maximal 3 knappe Stichpunkte) und formuliere dann eine freundliche, verständliche, "
                    "kompakte Antwort auf Deutsch (ca. 150–250 Wörter) mit konkreter Erklärung der passenden "
                    "Eigenmarken/Präparate, Wirkstoffe und Anwendungshinweise. Rufe keine Tools mehr auf und "
                    "gib keine XML- oder Funktions-Tags aus."
                ),
            },
        ]
        streamed_text_parts: list[str] = []
        streamed_think_parts: list[str] = []
        reply_text = ""

        # Stream synthesis with thinking enabled; retry once without thinking if budget exhausted before tokens
        for use_thinking, max_tok in ((True, 2400), (False, 1200)):
            streamed_text_parts.clear()
            suppress_raw_xml = False
            async for ev in router.stream_lemonade_chat(
                messages=synth_messages,
                privacy="local_only",
                fast=True,
                temperature=0.25,
                max_tokens=max_tok,
                enable_thinking=use_thinking,
            ):
                ev_type = ev.get("type")
                if use_thinking and ev_type == "thinking" and ev.get("delta"):
                    streamed_think_parts.append(ev["delta"])
                    yield {"type": "thinking", "delta": ev["delta"]}
                elif ev_type == "token" and ev.get("delta"):
                    delta_str = str(ev["delta"])
                    streamed_text_parts.append(delta_str)
                    if not suppress_raw_xml:
                        if "<tool_call" in delta_str.lower() or "<function=" in delta_str.lower():
                            suppress_raw_xml = True
                            before_tag = _strip_raw_tool_calls(delta_str)
                            if before_tag:
                                yield {"type": "token", "delta": before_tag}
                        else:
                            yield {"type": "token", "delta": delta_str}
                elif ev_type == "done":
                    final_model = str(ev.get("model") or final_model)
                    if use_thinking and ev.get("thinking"):
                        final_thinking = str(ev["thinking"])

            if use_thinking and not final_thinking:
                final_thinking = "".join(streamed_think_parts).strip()
            reply_text = _strip_raw_tool_calls("".join(streamed_text_parts))
            if reply_text:
                break

    if not reply_text:
        reply_text = (
            f"Ich konnte dazu leider keine abschließende Auskunft finden. "
            f"Gerne leite ich Ihre Frage an unser Team der {branch_title} weiter – "
            "hinterlassen Sie dafür einfach Ihre E-Mail-Adresse oder Telefonnummer."
        )
        if handoff_payload is None:
            handoff_payload = {
                "recommended": True,
                "reason": "Rückfrage an das Apothekenteam",
                "suggested_question": user_msg,
                "branch_slug": slug,
                "branch_title": branch_title,
            }

    yield {
        "type": "done",
        "reply": reply_text,
        "thinking": final_thinking,
        "products": collected_products[:6],
        "sources": collected_sources[:6],
        "handoff": handoff_payload,
        "branch_slug": slug,
        "branch_title": branch_title,
        "model": final_model,
    }


async def run_website_pharmacist_chat(
    message: str,
    *,
    history: list[dict[str, str]] | None = None,
    location_slug: str = "wertingen",
    settings: Settings | None = None,
) -> dict[str, Any]:
    """Run the privacy-locked local_only Online-Apotheker chat loop and return final response dict."""
    final_result: dict[str, Any] = {}
    async for ev in stream_website_pharmacist_chat(
        message,
        history=history,
        location_slug=location_slug,
        settings=settings,
    ):
        if ev.get("type") == "done":
            final_result = {k: v for k, v in ev.items() if k != "type"}
    return final_result
