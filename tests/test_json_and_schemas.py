from __future__ import annotations

import json
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from apotheken_ai.clients.model_router import (
    ModelRouter,
    _should_cooldown_gemini_error,
    extract_json_block,
)
from apotheken_ai.config import Settings
from apotheken_ai.orchestrator.workflows.common import (
    chat_validated_json,
    load_applicable_domain_rules,
)
from apotheken_ai.orchestrator.workflows.schemas import (
    Din5008LetterDraft,
    PersonalTriage,
    SopDraft,
)


def test_extract_json_block_handles_inner_markdown_fences_and_thinking() -> None:
    raw = (
        "<think>kurze Überlegung\n```json\n{\"ignored\": true}\n```\n</think>\n"
        + json.dumps(
            {
                "title": "Test SOP",
                "tldr_checklist": ["Schritt 1"],
                "detailed_guide_md": "Beispiel-Code:\n```text\nADG -> F4\n```\nEnde.",
            },
            ensure_ascii=False,
        )
    )
    parsed = extract_json_block(raw)
    assert parsed["title"] == "Test SOP"
    assert "ADG -> F4" in parsed["detailed_guide_md"]

    fenced = 'Hier ist die Antwort:\n```json\n{"subject": "Betreff", "sections": [{"heading": "A", "body": "B"}]}\n```'
    parsed_fenced = extract_json_block(fenced)
    assert parsed_fenced["subject"] == "Betreff"


@pytest.mark.anyio
async def test_chat_validated_json_triggers_auto_repair_on_schema_error() -> None:
    router = ModelRouter(Settings(gemini_api_key=""))
    bad_schema_reply = json.dumps({"title": "Nur Titel", "tldr_checklist": [], "detailed_guide_md": "Text"})
    repaired_reply = json.dumps(
        {
            "title": "PHM Abrechnung",
            "slug": "phm-abrechnung",
            "roles": ["PKA"],
            "tldr_checklist": ["Warenwert prüfen"],
            "detailed_guide_md": "Schritt 1",
        }
    )
    router.chat = AsyncMock(  # type: ignore[method-assign]
        side_effect=[
            {"provider": "lemonade", "model": "Qwen3.8", "raw_text": bad_schema_reply, "text": bad_schema_reply},
            {"provider": "lemonade", "model": "Qwen3.8", "raw_text": repaired_reply, "text": repaired_reply},
        ]
    )

    model, meta = await chat_validated_json(
        router,
        messages=[{"role": "user", "content": "Erstelle SOP"}],
        schema=SopDraft,
        privacy="local_only",
        prefer_frontier=False,
    )
    assert isinstance(model, SopDraft)
    assert model.tldr_checklist == ["Warenwert prüfen"]
    assert router.chat.await_count == 2
    assert meta["provider"] == "lemonade"

    # PersonalTriage coerces numeric weekly_hours and bounds overall_grade
    triage = PersonalTriage(weekly_hours=32, overall_grade=9)  # type: ignore[arg-type]
    assert triage.weekly_hours == "32"
    assert triage.overall_grade == 4

    # Din5008LetterDraft requires at least 1 section
    with pytest.raises(Exception):
        Din5008LetterDraft(subject="Ohne Abschnitt", sections=[])


def test_should_cooldown_gemini_error_only_on_404_429_503_and_domain_rules_conditional() -> None:
    class StatusExc(Exception):
        def __init__(self, status_code: int) -> None:
            self.status_code = status_code

    assert _should_cooldown_gemini_error(StatusExc(429)) is True
    assert _should_cooldown_gemini_error(StatusExc(503)) is True
    assert _should_cooldown_gemini_error(StatusExc(404)) is True
    assert _should_cooldown_gemini_error(StatusExc(400)) is False
    assert _should_cooldown_gemini_error(httpx.ReadTimeout("timed out")) is False

    # Conditional domain rules only inject matching topic rules
    assert "42 €" in load_applicable_domain_rules("Pflegehilfsmittel PHM Abrechnung")
    assert "Blutdruck" not in load_applicable_domain_rules("Pflegehilfsmittel PHM Abrechnung")
    assert "§ 129 SGB V" in load_applicable_domain_rules("Einspruch Kasse", doc_type="retax_einspruch")
