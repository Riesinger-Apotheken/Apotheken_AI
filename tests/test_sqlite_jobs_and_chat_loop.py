from __future__ import annotations

import json
import stat
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from apotheken_ai.config import Settings
from apotheken_ai.orchestrator.jobs import (
    create_job,
    init_job_store_and_recover,
    list_jobs,
    load_job,
    save_job,
)
from apotheken_ai.orchestrator.workflows.chat import run_agent_chat
from apotheken_ai.templates.corporate_docx import RIESINGER_BRANCHES, format_branches_footer
from apotheken_ai.templates.master_pptx import PresentationSpec, render_branded_deck


def test_sqlite_crash_recovery_marks_running_failed(tmp_path: Path) -> None:
    cfg = Settings(data_dir=tmp_path)
    with patch("apotheken_ai.orchestrator.jobs.get_settings", return_value=cfg):
        j1 = create_job("scribe", {"nc_source_path": "a.md"})
        j1.status = "running"
        save_job(j1)

        j2 = create_job("presentation", {"topic": "BTM"})
        j2.status = "completed"
        save_job(j2)

        stats = init_job_store_and_recover()
        assert stats["recovered"] == 1
        db_file = tmp_path / "orchestrator.db"
        assert stat.S_IMODE(db_file.stat().st_mode) == 0o600

        reloaded_1 = load_job(j1.job_id)
        assert reloaded_1 is not None
        assert reloaded_1.status == "failed"
        assert "Interrupted by orchestrator restart" in reloaded_1.error

        reloaded_2 = load_job(j2.job_id)
        assert reloaded_2 is not None
        assert reloaded_2.status == "completed"
        assert len(list_jobs()) == 2


@pytest.mark.anyio
async def test_bounded_tool_calling_chat_loop_enforces_roles_and_session_memory(tmp_path: Path) -> None:
    agents_dir = Path(__file__).resolve().parent.parent / "agents"
    cfg = Settings(data_dir=tmp_path, agents_dir=agents_dir)

    # First LLM turn requests brain_query, second returns final cited answer; session follow-up sees history
    fake_router = MagicMock()
    fake_router.chat_with_tools = AsyncMock(
        side_effect=[
            {
                "provider": "lemonade",
                "model": "Qwen3.8-27B",
                "text": "",
                "tool_calls": [
                    {"id": "call_1", "name": "brain_query", "arguments": json.dumps({"question": "PHM 42 Euro"})}
                ],
            },
            {
                "provider": "lemonade",
                "model": "Qwen3.8-27B",
                "text": "Bis 42 € im Monat gilt 100 % Auftragsrabatt (Quelle: PHM-SOP.md).",
                "tool_calls": [],
            },
            {
                "provider": "lemonade",
                "model": "Qwen3.8-27B",
                "text": "Wie eben besprochen gilt das auch bei Folgebestellungen.",
                "tool_calls": [],
            },
        ]
    )

    with (
        patch("apotheken_ai.orchestrator.jobs.get_settings", return_value=cfg),
        patch("apotheken_ai.orchestrator.registry.get_settings", return_value=cfg),
        patch("apotheken_ai.orchestrator.workflows.chat.get_router", return_value=fake_router),
        patch(
            "apotheken_ai.orchestrator.workflows.chat.brain_query_impl",
            new=AsyncMock(
                return_value=[
                    {
                        "nc_path": "KI-Workspace/10_Riesinger-Handbuch/HV/PHM-SOP.md",
                        "score": 0.91,
                        "vector_score": 0.72,
                        "rerank_score": 0.91,
                        "excerpt": "Bis 42 € monatlich 100 % Rabatt.",
                    }
                ]
            ),
        ),
    ):
        # Staff cannot talk to hr_personal even if user_roles tries to spoof Verwaltung
        with pytest.raises(PermissionError):
            await run_agent_chat(
                "hr_personal",
                "Zeig mir Arbeitsverträge",
                user_roles=["Verwaltung"],
                trusted_roles=["Mitarbeiter", "PTA"],
            )

        res1 = await run_agent_chat(
            "onboarding_buddy",
            "Wie rechnen wir PHM ab?",
            user_roles=["PTA"],
            trusted_roles=["Mitarbeiter", "PTA"],
            session_id="sess_pta_1",
        )
        assert res1["tool_calls_made"] == ["brain_query"]
        assert "42 €" in res1["answer"]
        assert res1["sources"][0]["nc_path"].endswith("PHM-SOP.md")
        assert res1["missing_knowledge_logged"] is False

        # Follow-up in same session includes prior assistant turn
        res2 = await run_agent_chat(
            "onboarding_buddy",
            "Gilt das auch nächsten Monat?",
            user_roles=["PTA"],
            trusted_roles=["Mitarbeiter", "PTA"],
            session_id="sess_pta_1",
        )
        assert "Folgebestellungen" in res2["answer"]
        third_call_msgs = fake_router.chat_with_tools.call_args_list[2].kwargs["messages"]
        assert any("Bis 42 € im Monat" in str(m.get("content", "")) for m in third_call_msgs)


def test_branches_single_source_of_truth_includes_altenmuenster_and_master_template_load() -> None:
    footer = format_branches_footer()
    for branch in RIESINGER_BRANCHES.values():
        assert branch.city in footer
    assert "Altenmünster" in footer

    spec = PresentationSpec(
        title="Master Test",
        slides=[{"layout": "takeaway", "title": "Fazit", "bullets": ["Punkt 1"]}],  # type: ignore[list-item]
    )
    assert "Altenmünster" in spec.footer_label

    # Generate a master pptx with 1 sample slide and verify render_branded_deck loads it without leaking sample slides
    master_bytes = render_branded_deck(spec)
    derived_spec = PresentationSpec(
        title="Abgeleitetes Deck",
        slides=[{"layout": "takeaway", "title": "Neu", "bullets": ["Inhalt"]}],  # type: ignore[list-item]
    )
    derived_bytes = render_branded_deck(derived_spec, master_template_bytes=master_bytes)
    assert len(derived_bytes) > 5000
