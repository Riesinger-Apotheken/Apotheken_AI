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
    compute_delivery_guidance,
    is_meaningful_wiki_markdown,
    run_website_pharmacist_chat,
    sanitize_wiki_markdown,
    search_medication_stock,
    search_pubmed_sanitized,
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
async def test_run_website_pharmacist_chat_tool_loop_enforces_local_only(tmp_path: Path) -> None:
    cfg = Settings(
        agents_dir=Path(__file__).resolve().parent.parent / "agents",
        data_dir=tmp_path,
    )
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
                "text": "Hierzu empfehle ich Ihnen unsere Eigenmarke sowie eine kurze Rücksprache mit unserem Team.",
                "model": "Qwen3.8-27B",
                "tool_calls": [],
            },
        ]
    )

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
        res = await run_website_pharmacist_chat(
            "Hilft Schlaf Gut auch mit meinen Medikamenten?",
            location_slug="wertingen",
            settings=cfg,
        )

    assert "Eigenmarke" in res["reply"]
    assert res["handoff"] is not None
    assert res["handoff"]["recommended"] is True
    assert res["sources"][0]["title"] == "Eigenmarken-Wiki: Riesinger Schlaf Gut"
    assert fake_router.chat_with_tools.call_args_list[0].kwargs["privacy"] == "local_only"
