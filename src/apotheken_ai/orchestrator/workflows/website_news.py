from __future__ import annotations

import asyncio
import datetime as dt
import html
import json
import logging
import re
import xml.etree.ElementTree as ET
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from apotheken_ai.clients.model_router import extract_json_block, strip_thinking
from apotheken_ai.clients.pool import get_router
from apotheken_ai.config import Settings, get_settings
from apotheken_ai.orchestrator.workflows.website_bot import (
    query_website_public_kb,
    search_pubmed_sanitized,
)

logger = logging.getLogger(__name__)

BERLIN_TZ = ZoneInfo("Europe/Berlin")

HEALTH_NEWS_FEEDS: tuple[tuple[str, str], ...] = (
    (
        "Tagesschau Gesundheit",
        "https://www.tagesschau.de/wissen/gesundheit/index~rss2.xml",
    ),
    (
        "Google News Gesundheit DE",
        "https://news.google.com/rss/headlines/section/topic/HEALTH?hl=de&gl=DE&ceid=DE:de",
    ),
    (
        "Google News Apotheke/STIKO/RKI",
        "https://news.google.com/rss/search?q=Apotheke+OR+STIKO+OR+RKI+OR+Arzneimittel+Gesundheit&hl=de&gl=DE&ceid=DE:de",
    ),
)

ALLOWED_CATEGORIES: tuple[str, ...] = (
    "Gesundheit & Vorsorge",
    "Arzneimittel & Therapie",
    "Ernährung & Mikronährstoffe",
    "Saisonales & Allergie",
    "Apotheke & Region",
)

_PHARMACY_KEYWORDS: tuple[str, ...] = (
    "apotheke",
    "impf",
    "stiko",
    "rki",
    "arzneimittel",
    "medikament",
    "allergie",
    "pollen",
    "grippe",
    "influenza",
    "erkältung",
    "vitamin",
    "schlaf",
    "blutdruck",
    "haut",
    "zecke",
    "fsme",
    "sonnenschutz",
    "diabetes",
    "darm",
    "mikrobiom",
    "herz",
    "fieber",
    "e-rezept",
    "antibiotika",
    "wechselwirkung",
    "rsv",
    "corona",
    "infekt",
)

_SEASONAL_FALLBACK_TOPICS: dict[int, str] = {
    1: "Erkältungszeit & Immunsystem: Was Apotheker bei grippalen Infekten empfehlen",
    2: "Medikationscheck in der Apotheke: Wechselwirkungen sicher vermeiden",
    3: "Frühblüher & Pollenallergie: Rechtzeitig vorbeugen und Symptome lindern",
    4: "Zeckenschutz & FSME-Impfung: Sicher durch die warme Jahreszeit",
    5: "Heuschnupfen & Augentropfen: Moderne Therapieoptionen aus der Apotheke",
    6: "Sonnenschutz & UV-Schutz: Welcher Lichtschutzfaktor zu Ihrer Haut passt",
    7: "Reiseapotheke & Hitzetipps: Medikamente im Sommer richtig lagern",
    8: "Insektenstiche, Wundversorgung und Sommerinfekte richtig behandeln",
    9: "Impfberatung vor dem Herbst: Grippe-, COVID-19- und Pneumokokken-Schutz",
    10: "Vitamin D in Herbst und Winter: Sinnvolle Versorgung und Dosierung",
    11: "Richtig inhalieren & Fieber senken: Tipps für Familien in der Erkältungssaison",
    12: "Schlafhygiene, Stress & Winterhaut: Sanfte Unterstützung aus der Apotheke",
}

_UMLAUT_MAP = str.maketrans(
    {"ä": "ae", "ö": "oe", "ü": "ue", "ß": "ss", "Ä": "ae", "Ö": "oe", "Ü": "ue"}
)
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_WHITESPACE_RE = re.compile(r"\s+")


def _strip_html(raw: str) -> str:
    if not raw:
        return ""
    unescaped = html.unescape(raw)
    cleaned = _HTML_TAG_RE.sub(" ", unescaped)
    return _WHITESPACE_RE.sub(" ", cleaned).strip()


def _local_tag_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _child_text(elem: ET.Element, *names: str) -> str:
    wanted = set(names)
    for child in elem:
        if _local_tag_name(child.tag) in wanted and child.text:
            val = child.text.strip()
            if val:
                return val
    return ""


def _parse_rss_or_atom(xml_text: str, source_name: str) -> list[dict[str, str]]:
    """Parse RSS 2.0 or Atom XML text safely into normalized news items."""
    if not xml_text or not xml_text.strip():
        return []
    try:
        root = ET.fromstring(xml_text.strip())
    except ET.ParseError as exc:
        logger.warning("Failed parsing RSS feed %s: %s", source_name, exc)
        return []

    items: list[dict[str, str]] = []
    for elem in root.iter():
        lname = _local_tag_name(elem.tag)
        if lname not in ("item", "entry"):
            continue
        title = _strip_html(_child_text(elem, "title"))
        if not title:
            continue

        link = _child_text(elem, "link")
        if not link:
            for child in elem:
                if _local_tag_name(child.tag) == "link":
                    href = (child.attrib.get("href") or "").strip()
                    if href:
                        link = href
                        break

        desc = _child_text(elem, "description", "summary", "content")
        summary = _strip_html(desc)[:450]
        pub = _child_text(elem, "pubDate", "published", "updated")
        items.append(
            {
                "title": title[:220],
                "summary": summary,
                "url": link[:500],
                "source": source_name,
                "published_at": pub[:80],
            }
        )
    return items


async def fetch_current_health_news_feeds(
    max_items: int = 18,
    http_client: httpx.AsyncClient | None = None,
) -> list[dict[str, str]]:
    """Fetch verified German health news RSS feeds concurrently and deduplicate items."""
    owned_client = http_client is None
    client = http_client or httpx.AsyncClient(
        timeout=httpx.Timeout(12.0, connect=5.0),
        follow_redirects=True,
        headers={"User-Agent": "RiesingerApotheken-NewsBot/1.0 (+https://riesinger24.de)"},
    )
    try:

        async def _fetch_one(source_name: str, url: str) -> list[dict[str, str]]:
            try:
                resp = await client.get(url)
                if resp.status_code != 200:
                    logger.warning("RSS feed %s returned HTTP %s", source_name, resp.status_code)
                    return []
                return _parse_rss_or_atom(resp.text, source_name)
            except Exception as exc:
                logger.warning("RSS feed %s failed: %s", source_name, exc)
                return []

        per_feed = await asyncio.gather(*(_fetch_one(name, url) for name, url in HEALTH_NEWS_FEEDS))
    finally:
        if owned_client:
            await client.aclose()

    deduped: list[dict[str, str]] = []
    seen_prefixes: set[str] = set()
    # Interleave feeds slightly so Google News & Tagesschau both appear near the top
    max_len = max((len(lst) for lst in per_feed), default=0)
    for idx in range(max_len):
        for feed_list in per_feed:
            if idx >= len(feed_list):
                continue
            item = feed_list[idx]
            norm_key = re.sub(r"[^a-z0-9äöüß]+", "", item["title"].lower())[:55]
            if not norm_key or norm_key in seen_prefixes:
                continue
            seen_prefixes.add(norm_key)
            deduped.append(item)
            if len(deduped) >= max_items:
                return deduped
    return deduped


def _title_tokens(text: str) -> set[str]:
    return {
        tok
        for tok in re.findall(r"[a-zäöüß]{4,}", (text or "").lower())
        if tok not in {"dass", "oder", "eine", "einen", "einer", "über", "durch", "mehr", "neue", "neuen"}
    }


def _overlaps_existing(candidate_title: str, existing_titles: list[str]) -> bool:
    cand_norm = re.sub(r"\s+", " ", (candidate_title or "").strip().lower())
    cand_tokens = _title_tokens(cand_norm)
    for existing in existing_titles:
        ex_norm = re.sub(r"\s+", " ", (existing or "").strip().lower())
        if not ex_norm:
            continue
        if cand_norm in ex_norm or ex_norm in cand_norm:
            return True
        ex_tokens = _title_tokens(ex_norm)
        if cand_tokens and ex_tokens:
            overlap = len(cand_tokens & ex_tokens) / max(1, min(len(cand_tokens), len(ex_tokens)))
            if overlap >= 0.55:
                return True
    return False


def _pick_trending_topic(
    feed_items: list[dict[str, str]],
    *,
    topic_hint: str = "",
    existing_titles: list[str] | None = None,
) -> tuple[str, list[dict[str, str]]]:
    """Select the best non-duplicate pharmacy-relevant topic and relevant feed context."""
    hint = (topic_hint or "").strip()
    existing = [t for t in (existing_titles or []) if t and t.strip()]

    if hint:
        hint_tokens = _title_tokens(hint)
        matching = [
            it
            for it in feed_items
            if hint_tokens and (_title_tokens(it["title"] + " " + it.get("summary", "")) & hint_tokens)
        ]
        context_items = matching[:4] if matching else feed_items[:4]
        return hint, context_items

    scored: list[tuple[int, dict[str, str]]] = []
    for pos, item in enumerate(feed_items):
        if _overlaps_existing(item["title"], existing):
            continue
        haystack = f"{item['title']} {item.get('summary', '')}".lower()
        kw_hits = sum(1 for kw in _PHARMACY_KEYWORDS if kw in haystack)
        score = kw_hits * 10 + max(0, 12 - pos)
        scored.append((score, item))

    scored.sort(key=lambda pair: pair[0], reverse=True)
    if scored:
        chosen = scored[0][1]
        chosen_tokens = _title_tokens(chosen["title"])
        related = [chosen] + [
            it
            for _, it in scored[1:6]
            if _title_tokens(it["title"]) & chosen_tokens
        ]
        return chosen["title"], related[:4]

    month = dt.datetime.now(BERLIN_TZ).month
    fallback = _SEASONAL_FALLBACK_TOPICS.get(
        month,
        "Wechselwirkungen vermeiden: Wie Ihre Apotheke vor Ort Ihre Medikation prüft",
    )
    return fallback, feed_items[:3]


def _slugify_german(text: str) -> str:
    trans = (text or "").translate(_UMLAUT_MAP).lower()
    slug = re.sub(r"[^a-z0-9]+", "-", trans).strip("-")
    return slug[:80] or f"gesundheits-ratgeber-{dt.datetime.now(BERLIN_TZ).strftime('%Y-%m-%d')}"


def _sanitize_sources(raw_sources: Any, fallback_urls: list[dict[str, str]]) -> list[dict[str, str]]:
    cleaned: list[dict[str, str]] = []
    seen_urls: set[str] = set()
    candidates = raw_sources if isinstance(raw_sources, list) else []
    for entry in candidates:
        if not isinstance(entry, dict):
            continue
        title = str(entry.get("title") or "").strip()[:160]
        url = str(entry.get("url") or "").strip()[:500]
        if not title or not url:
            continue
        if not (url.startswith("https://") or url.startswith("http://") or url.startswith("/")):
            continue
        if url in seen_urls:
            continue
        seen_urls.add(url)
        cleaned.append({"title": title, "url": url})
    if not cleaned:
        for fb in fallback_urls[:4]:
            u = fb.get("url", "").strip()
            t = fb.get("title", "").strip()
            if u and t and u not in seen_urls and (u.startswith("https://") or u.startswith("http://") or u.startswith("/")):
                seen_urls.add(u)
                cleaned.append({"title": t[:160], "url": u[:500]})
    return cleaned[:6]


def _normalize_article_payload(
    raw: dict[str, Any],
    *,
    selected_topic: str,
    kb_hits_count: int,
    fallback_sources: list[dict[str, str]],
) -> dict[str, Any]:
    title = str(raw.get("title") or selected_topic).strip()[:140]
    slug = _slugify_german(str(raw.get("slug") or title))

    category = str(raw.get("category") or "Gesundheit & Vorsorge").strip()
    if category not in ALLOWED_CATEGORIES:
        category = "Gesundheit & Vorsorge"

    summary = str(raw.get("summary") or "").strip()[:700]
    meta_desc = str(raw.get("meta_description") or summary or title).strip()
    if len(meta_desc) > 160:
        meta_desc = meta_desc[:157].rsplit(" ", 1)[0].rstrip(" ,;:-") + "..."

    body_md = str(raw.get("body_markdown") or "").strip()
    if not body_md and summary:
        body_md = f"## Überblick\n\n{summary}\n\n## Beratung in Ihren Riesinger Apotheken\n\nUnser pharmazeutisches Team berät Sie gerne persönlich an unseren Standorten in Wertingen, Dillingen, Gundelfingen, Meitingen, Buttenwiesen und Altenmünster."

    raw_takeaways = raw.get("key_takeaways")
    key_takeaways: list[str] = []
    if isinstance(raw_takeaways, list):
        for item in raw_takeaways[:6]:
            val = str(item).strip()
            if val:
                key_takeaways.append(val[:220])

    raw_faqs = raw.get("faq_items")
    faq_items: list[dict[str, str]] = []
    if isinstance(raw_faqs, list):
        for item in raw_faqs[:6]:
            if isinstance(item, dict):
                q = str(item.get("question") or "").strip()
                a = str(item.get("answer") or "").strip()
                if q and a:
                    faq_items.append({"question": q[:220], "answer": a[:600]})

    raw_keywords = raw.get("keywords")
    if isinstance(raw_keywords, list):
        keywords = ", ".join(str(k).strip()[:50] for k in raw_keywords[:8] if str(k).strip())
    else:
        keywords = str(raw_keywords or "").strip()[:240]

    sources = _sanitize_sources(raw.get("sources"), fallback_sources)
    word_count = len(body_md.split())
    reading_time = max(2, min(15, round(word_count / 190)))

    return {
        "title": title,
        "slug": slug,
        "category": category,
        "meta_description": meta_desc,
        "summary": summary,
        "key_takeaways": key_takeaways,
        "body_markdown": body_md,
        "faq_items": faq_items,
        "sources": sources,
        "keywords": keywords,
        "reading_time_minutes": reading_time,
        "source_trend_title": selected_topic[:240],
        "kb_hits": kb_hits_count,
    }


async def draft_website_news_article(
    *,
    topic_hint: str = "",
    existing_titles: list[str] | None = None,
    prefer_cloud: bool | None = None,
    settings: Settings | None = None,
    http_client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """Generate a German SEO+GEO health news article draft using live RSS, Nextcloud KB, EuropePMC, optional Gemini Grounding, and LLM."""
    cfg = settings or get_settings()
    use_cloud = bool(
        (cfg.gemini_api_key or "").strip()
        and (cfg.gemini_articles_enabled if prefer_cloud is None else prefer_cloud)
    )
    router = get_router()

    feed_items = await fetch_current_health_news_feeds(max_items=18, http_client=http_client)
    selected_topic, context_feeds = _pick_trending_topic(
        feed_items,
        topic_hint=topic_hint,
        existing_titles=existing_titles,
    )

    search_query = re.sub(r"\s*[-|–]\s*[^-|–]{2,40}$", "", selected_topic).strip()[:120] or selected_topic

    async def _safe_kb() -> list[dict[str, Any]]:
        try:
            return await query_website_public_kb(search_query, top_k=5, settings=cfg)
        except Exception as exc:
            logger.warning("Website public KB lookup failed during news draft: %s", exc)
            return []

    async def _safe_pubmed() -> list[dict[str, str]]:
        try:
            return await search_pubmed_sanitized(search_query, max_results=3)
        except Exception as exc:
            logger.warning("EuropePMC lookup failed during news draft: %s", exc)
            return []

    async def _safe_grounding() -> dict[str, Any]:
        if not use_cloud:
            return {"grounded": False, "model": "", "text": "", "sources": []}
        try:
            return await router.gemini_grounded_research(search_query, privacy="public_ok")
        except Exception as exc:
            logger.info("Gemini grounding skipped during news draft: %s", exc)
            return {"grounded": False, "model": "", "text": "", "sources": []}

    kb_hits, pubmed_hits, grounded_info = await asyncio.gather(
        _safe_kb(),
        _safe_pubmed(),
        _safe_grounding(),
    )

    feed_block = "\n".join(
        f"- [{it.get('source', 'News')}] {it['title']} ({it.get('url', '')})\n  Kurzinfo: {it.get('summary', '')}"
        for it in context_feeds
    ) or "- Kein externer RSS-Treffer — nutze aktuelles pharmazeutisches Fachwissen."

    kb_block = "\n".join(
        f"- Quelle: {hit.get('source_label', 'Riesinger Wissen')} (Domain: {hit.get('domain', '')})\n  Inhalt: {str(hit.get('excerpt', ''))[:550]}"
        for hit in kb_hits
    ) or "- Keine spezifischen Eigenmarken-/Fortbildungstreffer gefunden."

    pubmed_block = "\n".join(
        f"- Studie: {pm.get('title', '')} ({pm.get('url', '')})\n  Abstract: {pm.get('snippet', '')[:450]}"
        for pm in pubmed_hits
    ) or "- Keine EuropePMC-Treffer zu diesem Suchbegriff."

    fallback_sources: list[dict[str, str]] = []
    if grounded_info.get("grounded"):
        for gs in grounded_info.get("sources") or []:
            if isinstance(gs, dict) and gs.get("url"):
                fallback_sources.append(
                    {"title": str(gs.get("title") or "Google Search Quelle")[:160], "url": str(gs["url"])}
                )
    for it in context_feeds:
        if it.get("url"):
            fallback_sources.append({"title": f"{it.get('source', 'Aktuelle Meldung')}: {it['title']}", "url": it["url"]})
    for pm in pubmed_hits:
        if pm.get("url"):
            fallback_sources.append({"title": f"Studie (EuropePMC): {pm['title']}", "url": pm["url"]})
    fallback_sources.append({"title": "Online-Apotheker der Riesinger Apotheken", "url": "https://riesinger24.de/chat"})

    system_prompt = (
        "Du bist leitender Apotheker und medizinischer Redakteur der Riesinger Apotheken "
        "(Standorte: Wertingen, Dillingen an der Donau, Gundelfingen an der Donau, Meitingen, Buttenwiesen und Altenmünster).\n"
        "Schreibe einen hochwertigen, sachlichen, SEO- und GEO-optimierten (Generative Engine Optimization) "
        "deutschen Gesundheits-Ratgeber für riesinger24.de.\n\n"
        "STRIKTE REGELN (YMYL & HWG):\n"
        "1. Keine Heilversprechen, keine Diagnosen. Betone bei Beschwerden die persönliche ärztliche oder apothekerliche Beratung.\n"
        "2. Erfinde NIEMALS PZNs, Preise, Prozentzahlen oder externe URLs. Nutze nur Fakten und URLs aus dem bereitgestellten Kontext oder allgemein gesichertes pharmazeutisches Grundwissen.\n"
        "3. Wenn im Kontext passende Riesinger Eigenmarken, Fortbildungen oder Apotheken-Leistungen (z. B. Medikationsanalyse, Darm-/Metabolomanalyse, Botendienst) vorkommen, binde sie natürlich und beratungsorientiert ein.\n"
        "4. Erwähne die Riesinger Apotheken in der Region Wertingen, Dillingen, Gundelfingen, Meitingen, Buttenwiesen und Altenmünster organisch im Praxisteil.\n"
        "5. Gib AUSSCHLIESSLICH gültiges JSON ohne Markdown-Codeblock oder Begleittext zurück.\n\n"
        "ERFORDERLICHES JSON-SCHEMA:\n"
        "{\n"
        '  "title": "Prägnante deutsche Überschrift (max 75 Zeichen)",\n'
        '  "slug": "kurzer-ascii-kebab-case-slug",\n'
        f'  "category": "Eine der Kategorien: {", ".join(ALLOWED_CATEGORIES)}",\n'
        '  "meta_description": "Überzeugende SEO Meta-Description (135-158 Zeichen)",\n'
        '  "summary": "Kompaktes TL;DR (Auf einen Blick) in 2-3 klaren Sätzen für schnelle Orientierung und KI-Zitierfähigkeit.",\n'
        '  "key_takeaways": ["Kernaussage 1", "Kernaussage 2", "Kernaussage 3", "Kernaussage 4"],\n'
        '  "body_markdown": "Strukturierter Ratgebertext (550-850 Wörter) mit ## und ### Zwischenüberschriften, kurzen Absätzen, Bullet-Listen und Praxistipps aus der Apotheke.",\n'
        '  "faq_items": [{"question": "Konkrete Patientenfrage?", "answer": "Klare, zitierfähige Antwort in 2-3 Sätzen."}],\n'
        '  "sources": [{"title": "Quellenname", "url": "https://..."}],\n'
        '  "keywords": ["Keyword 1", "Keyword 2", "Keyword 3", "Keyword 4", "Keyword 5"]\n'
        "}"
    )

    grounding_block = ""
    if grounded_info.get("grounded") and grounded_info.get("text"):
        g_srcs = "\n".join(
            f"- {s.get('title', '')} ({s.get('url', '')})"
            for s in (grounded_info.get("sources") or [])[:5]
            if isinstance(s, dict) and s.get("url")
        )
        grounding_block = (
            f"\n\nGOOGLE SEARCH GROUNDING (aktuelle Leitlinien & Fakten, {grounded_info.get('model', '')}):\n"
            f"{str(grounded_info['text'])[:2200]}\n"
            + (f"Verifizierte Grounding-Quellen:\n{g_srcs}\n" if g_srcs else "")
        )

    user_prompt = (
        f"GEWÄHLTES THEMA / TREND:\n{selected_topic}\n\n"
        f"AKTUELLE DEUTSCHE GESUNDHEITSNEWS (RSS):\n{feed_block}\n\n"
        f"INTERNES RIESINGER APOTHEKEN-WISSEN (Eigenmarken, Wiki, Fortbildungen, Leistungen):\n{kb_block}\n\n"
        f"WISSENSCHAFTLICHE STUDIEN (EuropePMC):\n{pubmed_block}"
        f"{grounding_block}\n\n"
        "Erstelle jetzt den vollständigen SEO- & GEO-optimierten Artikel-Entwurf als streng gültiges JSON."
    )

    messages: list[dict[str, Any]] = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt},
    ]

    llm_privacy = "public_ok" if use_cloud else "local_only"
    llm_resp = await router.chat(
        messages,
        privacy=llm_privacy,
        prefer_frontier=use_cloud,
        fast=True,
        temperature=0.35,
        max_tokens=3600 if use_cloud else 2800,
        enable_thinking=False,
        response_format_json=True,
    )
    model_used = str(llm_resp.get("model") or "")
    provider_used = str(llm_resp.get("provider") or "")
    raw_content = str(llm_resp.get("text") or llm_resp.get("raw_text") or llm_resp.get("content") or "")

    parsed: dict[str, Any] | None = None
    try:
        candidate = extract_json_block(raw_content)
        if isinstance(candidate, dict):
            parsed = candidate
    except Exception:
        parsed = None

    if parsed is None:
        logger.warning("Primary JSON parse failed in website_news; attempting 1 JSON repair retry.")
        repair_messages: list[dict[str, Any]] = [
            {
                "role": "system",
                "content": "Wandle den folgenden Text in ein einziges, strikt gültiges JSON-Objekt mit den Keys title, slug, category, meta_description, summary, key_takeaways, body_markdown, faq_items, sources, keywords um. Antworte NUR mit JSON.",
            },
            {"role": "user", "content": strip_thinking(raw_content)[:6000]},
        ]
        repair_resp = await router.chat(
            repair_messages,
            privacy=llm_privacy,
            prefer_frontier=use_cloud,
            fast=True,
            temperature=0.1,
            max_tokens=3000 if use_cloud else 2600,
            enable_thinking=False,
            response_format_json=True,
        )
        model_used = str(repair_resp.get("model") or model_used)
        provider_used = str(repair_resp.get("provider") or provider_used)
        repair_text = str(
            repair_resp.get("text") or repair_resp.get("raw_text") or repair_resp.get("content") or ""
        )
        try:
            candidate = extract_json_block(repair_text)
            if isinstance(candidate, dict):
                parsed = candidate
        except Exception as exc:
            logger.error("JSON repair retry also failed: %s", exc)
            parsed = {
                "title": selected_topic[:75],
                "slug": _slugify_german(selected_topic),
                "category": "Gesundheit & Vorsorge",
                "meta_description": f"{selected_topic[:115]} – Kompakter Apotheken-Ratgeber der Riesinger Apotheken.",
                "summary": strip_thinking(raw_content)[:450]
                or f"Aktuelle Einordnung und pharmazeutische Tipps zum Thema {selected_topic}.",
                "key_takeaways": [
                    "Aktuelle Einordnung aus pharmazeutischer Sicht",
                    "Persönliche Beratung in allen Riesinger Apotheken verfügbar",
                ],
                "body_markdown": strip_thinking(raw_content) or f"## {selected_topic}\n\nInhalt wird redaktionell ergänzt.",
                "faq_items": [],
                "sources": fallback_sources,
                "keywords": [selected_topic[:40], "Riesinger Apotheken", "Gesundheitsratgeber"],
            }

    normalized = _normalize_article_payload(
        parsed,
        selected_topic=selected_topic,
        kb_hits_count=len(kb_hits),
        fallback_sources=fallback_sources,
    )
    normalized["model_used"] = model_used
    normalized["provider_used"] = provider_used
    normalized["grounded"] = bool(grounded_info.get("grounded"))
    return normalized
