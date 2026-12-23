from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from apotheken_ai.config import Settings
from apotheken_ai.orchestrator.workflows.website_news import (
    draft_website_news_article,
    fetch_current_health_news_feeds,
)
from apotheken_ai.server import app

SAMPLE_RSS_XML = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
  <channel>
    <title>Test Gesundheit</title>
    <item>
      <title>STIKO empfiehlt neue Impfung im Herbst</title>
      <link>https://example.org/stiko-impfung</link>
      <description>&lt;p&gt;Aktuelle Empfehlung der STIKO zu Impfstoffen und Apothekenberatung.&lt;/p&gt;</description>
      <pubDate>Mon, 14 Dec 2026 08:00:00 +0100</pubDate>
    </item>
    <item>
      <title>STIKO empfiehlt neue Impfung im Herbst</title>
      <link>https://example.org/stiko-dup</link>
      <description>Doppelte Meldung</description>
      <pubDate>Mon, 14 Dec 2026 07:00:00 +0100</pubDate>
    </item>
  </channel>
</rss>"""

SAMPLE_ATOM_XML = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <title>Atom Feed</title>
  <entry>
    <title>Pollenflug beginnt früh: Tipps für Allergiker</title>
    <link href="https://example.org/pollenflug" />
    <summary>Wie Betroffene Heuschnupfen frühzeitig behandeln können.</summary>
    <updated>2026-12-14T09:00:00Z</updated>
  </entry>
</feed>"""


@pytest.mark.anyio
async def test_fetch_current_health_news_feeds_parses_rss_atom_and_deduplicates() -> None:
    call_idx = 0

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_idx
        call_idx += 1
        if call_idx == 1:
            return httpx.Response(200, text=SAMPLE_RSS_XML)
        if call_idx == 2:
            return httpx.Response(200, text=SAMPLE_ATOM_XML)
        return httpx.Response(500, text="Server Error")

    transport = httpx.MockTransport(_handler)
    async with httpx.AsyncClient(transport=transport) as client:
        items = await fetch_current_health_news_feeds(max_items=10, http_client=client)

    titles = [it["title"] for it in items]
    assert "STIKO empfiehlt neue Impfung im Herbst" in titles
    assert "Pollenflug beginnt früh: Tipps für Allergiker" in titles
    # Duplicate inside RSS was stripped
    assert titles.count("STIKO empfiehlt neue Impfung im Herbst") == 1
    assert all("<p>" not in it["summary"] for it in items)


@pytest.mark.anyio
async def test_draft_website_news_article_uses_local_only_kb_and_pubmed() -> None:
    fake_feeds = [
        {
            "title": "Neue Vitamin-D-Leitlinie für den Winter",
            "summary": "Worauf Apotheken bei Vitamin D hinweisen.",
            "url": "https://www.tagesschau.de/wissen/gesundheit/vitamin-d-test",
            "source": "Tagesschau Gesundheit",
            "published_at": "Mon, 14 Dec 2026 08:00:00 GMT",
        }
    ]
    fake_kb = [
        {
            "source_label": "Riesinger Eigenmarken-Wiki",
            "domain": "eigenmarke",
            "excerpt": "Riesinger Vitamin D3 K2 Öl unterstützt die tägliche Versorgung.",
        }
    ]
    fake_pubmed = [
        {
            "title": "Vitamin D supplementation review",
            "url": "https://europepmc.org/article/MED/999999",
            "snippet": "(J Clin Med, 2025) Review of daily vitamin D maintenance.",
            "source_type": "pubmed",
        }
    ]

    llm_payload = {
        "title": "Vitamin D im Winter richtig einnehmen",
        "slug": "vitamin-d-im-winter-richtig-einnehmen",
        "category": "Ernährung & Mikronährstoffe",
        "meta_description": "Wann Vitamin D im Winter sinnvoll ist, wie richtig dosiert wird und welche Rolle die Apothekenberatung in Wertingen und Dillingen spielt.",
        "summary": "Eine angepasste Vitamin-D-Versorgung kann in sonnenarmen Monaten sinnvoll sein. Lassen Sie Ihren Bedarf individuell in den Riesinger Apotheken prüfen.",
        "key_takeaways": [
            "Im Winter sinkt die körpereigene Vitamin-D-Bildung.",
            "Die passende Dosierung hängt vom individuellen Bedarf ab.",
            "Persönliche Beratung erhalten Sie in allen Riesinger Apotheken.",
        ],
        "body_markdown": "## Warum Vitamin D im Winter wichtig ist\n\nIn Deutschland reicht die Sonnenstrahlung von Oktober bis März oft nicht aus.\n\n## Beratung vor Ort\n\nUnser Team in Wertingen und Dillingen berät Sie gerne zu passenden Präparaten.",
        "faq_items": [
            {
                "question": "Wann sollte man Vitamin D einnehmen?",
                "answer": "Vitamin D ist fettlöslich und sollte idealerweise zu einer Mahlzeit eingenommen werden.",
            }
        ],
        "sources": [
            {
                "title": "Tagesschau Gesundheit",
                "url": "https://www.tagesschau.de/wissen/gesundheit/vitamin-d-test",
            },
            {"title": "Ungültige Quelle", "url": "javascript:alert(1)"},
        ],
        "keywords": ["Vitamin D", "Apotheke Wertingen", "Gesundheitsratgeber"],
    }

    fake_router = MagicMock()
    # First call returns malformed text to exercise the JSON repair path, second returns valid JSON
    fake_router.chat = AsyncMock(
        side_effect=[
            {"text": "Hier ist leider kein sauberes JSON"},
            {"text": json.dumps(llm_payload, ensure_ascii=False)},
        ]
    )

    with (
        patch(
            "apotheken_ai.orchestrator.workflows.website_news.fetch_current_health_news_feeds",
            AsyncMock(return_value=fake_feeds),
        ),
        patch(
            "apotheken_ai.orchestrator.workflows.website_news.query_website_public_kb",
            AsyncMock(return_value=fake_kb),
        ),
        patch(
            "apotheken_ai.orchestrator.workflows.website_news.search_pubmed_sanitized",
            AsyncMock(return_value=fake_pubmed),
        ),
        patch(
            "apotheken_ai.orchestrator.workflows.website_news.get_router",
            return_value=fake_router,
        ),
    ):
        result = await draft_website_news_article(
            existing_titles=["Ganz anderes Thema"],
            settings=Settings(orchestrator_api_key="admin", gemini_api_key=""),
        )

    assert result["title"] == "Vitamin D im Winter richtig einnehmen"
    assert result["slug"] == "vitamin-d-im-winter-richtig-einnehmen"
    assert result["category"] == "Ernährung & Mikronährstoffe"
    assert result["kb_hits"] == 1
    assert len(result["key_takeaways"]) == 3
    assert len(result["faq_items"]) == 1
    assert [s["url"] for s in result["sources"]] == [
        "https://www.tagesschau.de/wissen/gesundheit/vitamin-d-test"
    ]
    assert fake_router.chat.await_count == 2
    for call in fake_router.chat.await_args_list:
        assert call.kwargs["privacy"] == "local_only"
        assert call.kwargs["fast"] is True


@pytest.mark.anyio
async def test_draft_website_news_article_uses_gemini_grounding_when_enabled() -> None:
    fake_feeds = [
        {
            "title": "Neue Grippe-Impfempfehlung",
            "summary": "STIKO aktualisiert Hinweise.",
            "url": "https://www.tagesschau.de/wissen/gesundheit/grippe-test",
            "source": "Tagesschau Gesundheit",
            "published_at": "Mon, 14 Dec 2026 08:00:00 GMT",
        }
    ]
    llm_payload = {
        "title": "Grippe-Impfung: Das gilt aktuell",
        "slug": "grippe-impfung-aktuell",
        "category": "Gesundheit & Vorsorge",
        "meta_description": "Aktuelle Informationen zur Grippe-Impfung aus den Riesinger Apotheken.",
        "summary": "Kompakter Überblick.",
        "key_takeaways": ["Frühzeitig impfen"],
        "body_markdown": "## Grippe-Impfung\n\nWichtige Hinweise.",
        "faq_items": [],
        "sources": [],
        "keywords": ["Grippe", "Impfung"],
    }
    fake_router = MagicMock()
    fake_router.gemini_grounded_research = AsyncMock(
        return_value={
            "grounded": True,
            "model": "gemini-4-carbon",
            "text": "STIKO empfiehlt die jährliche Impfung ab Oktober.",
            "sources": [{"title": "RKI", "url": "https://www.rki.de/grippe"}],
        }
    )
    fake_router.chat = AsyncMock(
        return_value={"text": json.dumps(llm_payload), "provider": "gemini", "model": "gemini-4-carbon"}
    )

    with (
        patch(
            "apotheken_ai.orchestrator.workflows.website_news.fetch_current_health_news_feeds",
            AsyncMock(return_value=fake_feeds),
        ),
        patch(
            "apotheken_ai.orchestrator.workflows.website_news.query_website_public_kb",
            AsyncMock(return_value=[]),
        ),
        patch(
            "apotheken_ai.orchestrator.workflows.website_news.search_pubmed_sanitized",
            AsyncMock(return_value=[]),
        ),
        patch(
            "apotheken_ai.orchestrator.workflows.website_news.get_router",
            return_value=fake_router,
        ),
    ):
        result = await draft_website_news_article(
            prefer_cloud=True,
            settings=Settings(orchestrator_api_key="admin", gemini_api_key="test-key"),
        )

    assert result["provider_used"] == "gemini"
    assert result["model_used"] == "gemini-4-carbon"
    assert result["grounded"] is True
    assert any(s["url"] == "https://www.rki.de/grippe" for s in result["sources"])
    fake_router.gemini_grounded_research.assert_awaited_once()
    assert fake_router.chat.await_args.kwargs["privacy"] == "public_ok"
    assert fake_router.chat.await_args.kwargs["prefer_frontier"] is True


@pytest.mark.anyio
async def test_public_website_news_endpoint_token_isolation() -> None:
    cfg = Settings(
        orchestrator_api_key="secret-admin-key",
        orchestrator_website_api_key="public-website-token",
    )
    mocked_draft = {
        "title": "Testartikel",
        "slug": "testartikel",
        "category": "Gesundheit & Vorsorge",
        "meta_description": "Kurze Beschreibung.",
        "summary": "TL;DR",
        "key_takeaways": ["Punkt 1"],
        "body_markdown": "## Test\n\nText.",
        "faq_items": [],
        "sources": [],
        "keywords": "Apotheke",
        "reading_time_minutes": 2,
        "source_trend_title": "Testtrend",
        "kb_hits": 0,
    }

    with (
        patch("apotheken_ai.server.get_settings", return_value=cfg),
        patch(
            "apotheken_ai.server.draft_website_news_article",
            AsyncMock(return_value=mocked_draft),
        ) as mock_fn,
    ):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            ok_resp = await client.post(
                "/api/public/website-news/draft",
                headers={"Authorization": "Bearer public-website-token"},
                json={"topic_hint": "Allergie", "existing_titles": ["Alt"]},
            )
            assert ok_resp.status_code == 200
            assert ok_resp.json()["slug"] == "testartikel"
            mock_fn.assert_awaited_once_with(topic_hint="Allergie", existing_titles=["Alt"], prefer_cloud=None)

            # Website token must remain strictly blocked from internal endpoints
            blocked_jobs = await client.get(
                "/api/jobs",
                headers={"Authorization": "Bearer public-website-token"},
            )
            assert blocked_jobs.status_code == 403

            no_auth = await client.post("/api/public/website-news/draft", json={})
            assert no_auth.status_code == 401
