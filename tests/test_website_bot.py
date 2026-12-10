from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from apotheken_ai.clients.research import ResearchSource
from apotheken_ai.config import Settings
from apotheken_ai.orchestrator.workflows.website_bot import (
    BERLIN_TZ,
    _strip_raw_tool_calls,
    compute_delivery_guidance,
    is_meaningful_wiki_markdown,
    run_website_pharmacist_chat,
    sanitize_wiki_markdown,
    search_medication_stock,
    search_pubmed_sanitized,
    stream_website_pharmacist_chat,
)
from apotheken_ai.server import app


def test_wiki_markdown_stub_filter_and_attachment_sanitization() -> None:
    empty_stub = """#### AM-Name:

#### Wirkstoff/ -stärke:

-

#### Indikation:

-
"""
    assert is_meaningful_wiki_markdown(empty_stub) is False

    real_doc = """![Riesinger Schlaf Gut.png](.attachments.2937005/Riesinger%20Schlaf%20Gut.png)

### Empfohlene Dosierung:
Melatonin 1 mg, Passionsblumenkraut 80 mg, Magnesium 166 mg. Ideal bei Einschlafstörungen und Jetlag.
"""
    assert is_meaningful_wiki_markdown(real_doc) is True
    cleaned = sanitize_wiki_markdown(real_doc)
    assert ".attachments" not in cleaned
    assert "Melatonin 1 mg" in cleaned


def test_compute_delivery_guidance_cutoffs_and_weekend() -> None:
    morning = dt.datetime(2026, 12, 10, 10, 30, tzinfo=BERLIN_TZ)  # Thu
    assert "12:45" in compute_delivery_guidance("wertingen", now=morning)["next_expected_pickup"]
    assert "15:30" in compute_delivery_guidance("wertingen", now=morning)["next_expected_pickup"]

    afternoon = dt.datetime(2026, 12, 10, 14, 0, tzinfo=BERLIN_TZ)  # Thu
    assert "15:45" in compute_delivery_guidance("buttenwiesen", now=afternoon)["next_expected_pickup"]
    assert "18:00" in compute_delivery_guidance("buttenwiesen", now=afternoon)["next_expected_pickup"]

    evening = dt.datetime(2026, 12, 10, 17, 15, tzinfo=BERLIN_TZ)  # Thu
    assert "18:50" in compute_delivery_guidance("dillingen", now=evening)["next_expected_pickup"]
    assert "über Nacht" in compute_delivery_guidance("dillingen", now=evening)["next_expected_pickup"]

    late = dt.datetime(2026, 12, 10, 20, 0, tzinfo=BERLIN_TZ)  # Thu
    assert "vorbei" in compute_delivery_guidance("meitingen", now=late)["next_expected_pickup"]

    saturday = dt.datetime(2026, 12, 12, 11, 0, tzinfo=BERLIN_TZ)  # Sat
    assert "Notdienst" in compute_delivery_guidance("gundelfingen", now=saturday)["next_expected_pickup"]


@pytest.mark.anyio
async def test_search_pubmed_sanitized_redacts_pii_before_external_query() -> None:
    captured_queries: list[str] = []

    async def fake_epmc(query: str, max_results: int = 5):
        captured_queries.append(query)
        return [
            ResearchSource(
                title="Magnesium glycinate absorption study",
                url="https://europepmc.org/article/MED/123456",
                snippet="(J Nutr, 2024) Improved bioavailability...",
                source_type="europepmc",
            )
        ]

    with patch("apotheken_ai.orchestrator.workflows.website_bot.search_europepmc", side_effect=fake_epmc):
        results = await search_pubmed_sanitized("Max Mustermann max@example.com Tel: 08272 12345 Magnesium glycinate")

    assert len(results) == 1
    assert "max@example.com" not in captured_queries[0]
    assert "08272 12345" not in captured_queries[0]
    assert "Magnesium glycinate" in captured_queries[0]
    assert results[0]["source_type"] == "pubmed"


@pytest.mark.anyio
async def test_search_medication_stock_parses_medi_now_and_fallback_branches() -> None:
    html_primary_empty = "<html><body><p>Keine Treffer</p></body></html>"
    html_sibling_hit = """
    <html><body>
      <article>
        <div class="product-box__title">Riesinger Magnesium 10-fach</div>
        <ul class="product-box__meta-list"><li>60 St</li><li>PZN: 12345678</li></ul>
        <span class="product-box__price">14,95 €</span>
        <span class="font-bold">sofort lieferbar</span>
      </article>
    </body></html>
    """

    def handler(request: httpx.Request) -> httpx.Response:
        if "martinus-apotheke-wertingen" in str(request.url):
            return httpx.Response(200, text=html_primary_empty)
        return httpx.Response(200, text=html_sibling_hit)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        res = await search_medication_stock("Magnesium", location_slug="wertingen", http_client=client)

    assert res["products"] == []
    assert len(res["other_branch_hits"]) == 2
    assert res["other_branch_hits"][0]["pzn"] == "12345678"
    assert res["other_branch_hits"][0]["availability"] == "Auf Lager"
    assert res["other_branch_hits"][0]["price"] == "14,95 €"


@pytest.mark.anyio
async def test_website_public_token_is_strictly_isolated(tmp_path: Path) -> None:
    cfg = Settings(
        orchestrator_api_key="admin-secret",
        orchestrator_website_api_key="website-public-secret",
        data_dir=tmp_path,
        agents_dir=Path(__file__).resolve().parent.parent / "agents",
    )
    transport = httpx.ASGITransport(app=app)
    with (
        patch("apotheken_ai.server.get_settings", return_value=cfg),
        patch(
            "apotheken_ai.server.run_website_pharmacist_chat",
            new=AsyncMock(return_value={"reply": "Hallo!", "products": [], "sources": [], "handoff": None}),
        ),
    ):
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8088") as client:
            # Public token works ONLY on POST /api/public/website-chat
            ok = await client.post(
                "/api/public/website-chat",
                headers={"Authorization": "Bearer website-public-secret"},
                json={"message": "Was hilft beim Einschlafen?", "location_slug": "wertingen"},
            )
            assert ok.status_code == 200
            assert ok.json()["reply"] == "Hallo!"

            # Public token is blocked on all internal endpoints
            for method, path, body in (
                ("GET", "/api/agents", None),
                ("POST", "/api/chat", {"agent_id": "onboarding_buddy", "message": "Hi"}),
                ("POST", "/api/public/website-kb/sync", {}),
                ("POST", "/mcp/nextcloud/mcp", {}),
                ("GET", "/api/jobs", None),
            ):
                r = await client.request(
                    method,
                    path,
                    headers={"Authorization": "Bearer website-public-secret"},
                    json=body,
                )
                assert r.status_code == 403, f"Expected 403 on {method} {path}, got {r.status_code}"


@pytest.mark.anyio
async def test_search_medication_stock_parses_detail_page_and_sofort_verfuegbar() -> None:
    detail_html = """
    <html>
      <head>
        <title>ELACVITAL Melatonin Spray 30 ml - Medi Now</title>
        <script type="application/ld+json">
        {"@context":"https://schema.org/","@type":"Product","productID":"20596791","name":"ELACVITAL Melatonin Spray","offers":{"@type":"Offer","price":"7.99"}}
        </script>
      </head>
      <body>
        <h1>ELACVITAL Melatonin Spray</h1>
        <span class="font-bold">sofort verfügbar</span>
      </body>
    </html>
    """

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=detail_html)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        res = await search_medication_stock("ELAC Melatonin Spray", location_slug="buttenwiesen", http_client=client)

    assert len(res["products"]) == 1
    prod = res["products"][0]
    assert prod["name"] == "ELACVITAL Melatonin Spray"
    assert prod["pzn"] == "20596791"
    assert prod["price"] == "7,99 €"
    assert prod["size"] == "30 ml"
    assert prod["in_stock"] is True
    assert prod["availability"] == "Auf Lager"
    assert prod["shop_url"] == "https://www.medi-now.de/apotheke-buttenwiesen/20596791"


def test_strip_raw_tool_calls_removes_xml_fragments() -> None:
    leaked = "Hier eine Übersicht.<tool_call><function=search_public_knowledge></function></tool_call>"
    assert _strip_raw_tool_calls(leaked) == "Hier eine Übersicht."
    unclosed = "Vorabtext <tool_call><function=foo>"
    assert _strip_raw_tool_calls(unclosed) == "Vorabtext"


@pytest.mark.anyio
async def test_run_website_pharmacist_chat_tool_loop_enforces_local_only(tmp_path: Path) -> None:
    cfg = Settings(
        agents_dir=Path(__file__).resolve().parent.parent / "agents",
        data_dir=tmp_path,
    )

    async def fake_stream(**kwargs):
        assert kwargs["privacy"] == "local_only"
        assert kwargs["fast"] is True
        yield {"type": "thinking", "delta": "Prüfe Schlaf Gut und Rückfrage."}
        yield {"type": "token", "delta": "Hierzu empfehle ich Ihnen unsere Eigenmarke "}
        yield {"type": "token", "delta": "sowie eine kurze Rücksprache mit unserem Team."}
        yield {
            "type": "done",
            "text": "Hierzu empfehle ich Ihnen unsere Eigenmarke sowie eine kurze Rücksprache mit unserem Team.",
            "thinking": "Prüfe Schlaf Gut und Rückfrage.",
            "model": "Qwen3.8-27B",
        }

    fake_router = MagicMock()
    fake_router.chat_with_tools = AsyncMock(
        side_effect=[
            {
                "text": "",
                "model": "Qwen3.8-27B",
                "tool_calls": [
                    {
                        "id": "tc1",
                        "name": "search_public_knowledge",
                        "arguments": json.dumps({"question": "Riesinger Schlaf Gut"}),
                    },
                    {
                        "id": "tc2",
                        "name": "offer_staff_handoff",
                        "arguments": json.dumps({"reason": "Rückfrage", "suggested_question": "Melatonin mit Blutdruckmedikament?"}),
                    },
                ],
            },
            {
                "text": "",
                "model": "Qwen3.8-27B",
                "tool_calls": [],
            },
        ]
    )
    fake_router.stream_lemonade_chat = fake_stream

    with (
        patch("apotheken_ai.orchestrator.registry.get_settings", return_value=cfg),
        patch("apotheken_ai.orchestrator.workflows.website_bot.get_router", return_value=fake_router),
        patch(
            "apotheken_ai.orchestrator.workflows.website_bot.query_website_public_kb",
            new=AsyncMock(
                return_value=[
                    {
                        "source_label": "Eigenmarken-Wiki: Riesinger Schlaf Gut",
                        "source_type": "knowledge_base",
                        "domain": "eigenmarke",
                        "score": 0.91,
                        "excerpt": "Melatonin 1 mg pro Kapsel.",
                    }
                ]
            ),
        ),
    ):
        events = [
            ev
            async for ev in stream_website_pharmacist_chat(
                "Hilft Schlaf Gut auch mit meinen Medikamenten?",
                location_slug="wertingen",
                settings=cfg,
            )
        ]

    types = [e["type"] for e in events]
    assert "status" in types
    assert "thinking" in types
    assert "token" in types
    assert types[-1] == "done"
    res = events[-1]
    assert "Eigenmarke" in res["reply"]
    assert "Prüfe Schlaf Gut" in res["thinking"]
    assert res["handoff"] is not None
    assert res["handoff"]["recommended"] is True
    assert res["sources"][0]["title"] == "Eigenmarken-Wiki: Riesinger Schlaf Gut"
    assert fake_router.chat_with_tools.call_args_list[0].kwargs["privacy"] == "local_only"
    assert fake_router.chat_with_tools.call_args_list[0].kwargs["fast"] is True


@pytest.mark.anyio
async def test_website_public_stream_endpoint_allows_public_token(tmp_path: Path) -> None:
    cfg = Settings(
        orchestrator_api_key="admin-secret",
        orchestrator_website_api_key="website-public-secret",
        data_dir=tmp_path,
        agents_dir=Path(__file__).resolve().parent.parent / "agents",
    )

    async def fake_stream(*args, **kwargs):
        yield {"type": "status", "label": "Analysiere Ihre Frage…"}
        yield {"type": "thinking", "delta": "Kurzer Gedanke"}
        yield {"type": "token", "delta": "Antworttext"}
        yield {
            "type": "done",
            "reply": "Antworttext",
            "thinking": "Kurzer Gedanke",
            "products": [],
            "sources": [],
            "handoff": None,
            "branch_slug": "wertingen",
            "branch_title": "Martinus-Apotheke Wertingen",
            "model": "Qwen3.8-27B",
        }

    transport = httpx.ASGITransport(app=app)
    with (
        patch("apotheken_ai.server.get_settings", return_value=cfg),
        patch("apotheken_ai.server.stream_website_pharmacist_chat", side_effect=fake_stream),
    ):
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8088") as client:
            resp = await client.post(
                "/api/public/website-chat/stream",
                headers={"Authorization": "Bearer website-public-secret"},
                json={"message": "Was hilft beim Einschlafen?", "location_slug": "wertingen"},
            )
            assert resp.status_code == 200
            assert "text/event-stream" in resp.headers.get("content-type", "")
            assert '"type": "thinking"' in resp.text
            assert '"type": "done"' in resp.text
