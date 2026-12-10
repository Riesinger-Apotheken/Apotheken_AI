from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from apotheken_ai.clients.nextcloud import NCEntry
from apotheken_ai.config import Settings
from apotheken_ai.mcp_servers.mcp_brain_rag import brain_ingest_path_impl, brain_query_impl
from apotheken_ai.orchestrator.workflows.watcher import (
    HR_ROUTES,
    process_workspace_approvals,
    run_watcher_tick,
)


@pytest.mark.anyio
async def test_workspace_watcher_recursive_presentation_briefing_and_stability(tmp_path: Path) -> None:
    cfg = Settings(data_dir=tmp_path)
    nc = MagicMock()
    nc_hr = MagicMock()

    # 1. Root KI-Verwaltung must NOT be watched
    assert all(path != "KI-Verwaltung" for path, _ in HR_ROUTES)

    # 2. Approval: recursive Praesentationen/<sub_dir>/<deck>.pptx + *_Quellen_und_Briefing.md
    ppt_entry = NCEntry(
        href="/dav/deck.pptx",
        rel_path="KI-Workspace/01_KI-Review-Staging/Praesentationen/2026-12-10_pdl/2026-12-10_pdl.pptx",
        name="2026-12-10_pdl.pptx",
        is_dir=False,
        size=4096,
        tags=("Freigegeben",),
    )

    async def fake_walk(path: str, max_files: int = 200):
        if path == "KI-Workspace/01_KI-Review-Staging/Praesentationen":
            return [ppt_entry]
        return []

    nc.walk_files = AsyncMock(side_effect=fake_walk)
    nc.exists = AsyncMock(
        side_effect=lambda p: p.endswith("2026-12-10_pdl_Quellen_und_Briefing.md")
    )
    nc.copy_file = AsyncMock(return_value="ok")
    nc.move_file = AsyncMock(return_value="ok")
    nc.extract_text = AsyncMock(return_value="")
    nc.upload_markdown = AsyncMock(return_value="ok")

    with patch("apotheken_ai.orchestrator.workflows.watcher.brain_ingest_path_impl", new=AsyncMock(return_value={"indexed_files": 1})):
        await process_workspace_approvals(nc)

    copied = [(call.args[0], call.args[1]) for call in nc.copy_file.call_args_list]
    assert (
        "KI-Workspace/01_KI-Review-Staging/Praesentationen/2026-12-10_pdl/2026-12-10_pdl.pptx",
        "KI-Workspace/10_Riesinger-Handbuch/40_Wissen-und-Schulungen/2026-12-10_pdl.pptx",
    ) in copied
    assert (
        "KI-Workspace/01_KI-Review-Staging/Praesentationen/2026-12-10_pdl/2026-12-10_pdl_Quellen_und_Briefing.md",
        "KI-Workspace/10_Riesinger-Handbuch/40_Wissen-und-Schulungen/2026-12-10_pdl_Quellen_und_Briefing.md",
    ) in copied

    # 3. Stability & .part filtering in inbox watcher
    part_file = NCEntry(
        href="/part",
        rel_path="KI-Workspace/00_KI-Inbox/Neue-Prozesse-und-Sprachnotizen/upload.md.part",
        name="upload.md.part",
        is_dir=False,
        size=100,
        last_modified="t0",
    )
    ready_file_v1 = NCEntry(
        href="/ready",
        rel_path="KI-Workspace/00_KI-Inbox/Neue-Prozesse-und-Sprachnotizen/notiz.md",
        name="notiz.md",
        is_dir=False,
        size=120,
        last_modified="Wed, 10 Dec 2026 01:00:00 GMT",
    )
    nc.propfind_list = AsyncMock(
        side_effect=lambda folder, depth=1: [part_file, ready_file_v1]
        if folder == "KI-Workspace/00_KI-Inbox/Neue-Prozesse-und-Sprachnotizen"
        else []
    )
    nc.walk_files = AsyncMock(return_value=[])
    nc_hr.propfind_list = AsyncMock(return_value=[])
    nc.move_file.reset_mock()

    seen: dict[str, tuple[int, str]] = {}
    with (
        patch("apotheken_ai.orchestrator.jobs.get_settings", return_value=cfg),
        patch(
            "apotheken_ai.orchestrator.workflows.watcher.asyncio.create_task",
            side_effect=lambda coro: (coro.close(), MagicMock())[1],
        ) as mock_task,
    ):
        # First poll sees file for the first time -> must NOT move yet
        spawned_1 = await run_watcher_tick(nc, nc_hr, seen, require_stable_poll=True)
        assert spawned_1 == []
        nc.move_file.assert_not_called()

        # Second poll sees identical size/mtime -> moves into timestamped _Verarbeitet/
        spawned_2 = await run_watcher_tick(nc, nc_hr, seen, require_stable_poll=True)
        assert len(spawned_2) == 1
        src_arg, dst_arg = nc.move_file.call_args.args
        assert src_arg == ready_file_v1.rel_path
        assert "/_Verarbeitet/" in dst_arg and dst_arg.endswith("_notiz.md")
        mock_task.assert_called_once()


@pytest.mark.anyio
async def test_rag_delete_before_upsert_prunes_deleted_and_computes_rerank_score() -> None:
    cfg = Settings(qdrant_collection="riesinger_brain", lemonade_embed_dim=768)
    fake_qdrant = AsyncMock()
    fake_qdrant.scroll = AsyncMock(
        return_value=(
            [
                MagicMock(payload={"nc_path": "KI-Workspace/10_Riesinger-Handbuch/HV/keep.md"}),
                MagicMock(payload={"nc_path": "KI-Workspace/10_Riesinger-Handbuch/HV/deleted.md"}),
            ],
            None,
        )
    )
    fake_qdrant.query_points = AsyncMock(
        return_value=MagicMock(
            points=[
                MagicMock(
                    score=0.62,
                    payload={"nc_path": "KI-Workspace/10_Riesinger-Handbuch/HV/keep.md", "filename": "keep.md", "domain": "hv", "text": "Regel 42 EUR"},
                )
            ]
        )
    )

    fake_nc = MagicMock()
    keep_entry = NCEntry(
        href="/keep.md",
        rel_path="KI-Workspace/10_Riesinger-Handbuch/HV/keep.md",
        name="keep.md",
        is_dir=False,
        size=100,
    )
    fake_nc.walk_files = AsyncMock(return_value=[keep_entry])
    fake_nc.download_bytes = AsyncMock(return_value=b"# Ablauf\n\nKassenhoechstbetrag 42 EUR im Monat genau beachten.")

    fake_router = MagicMock()
    fake_router.embed = AsyncMock(return_value=[[0.1] * 768])
    fake_router.rerank_with_scores = AsyncMock(return_value=[(0, 2.0)])

    with (
        patch("apotheken_ai.mcp_servers.mcp_brain_rag.get_settings", return_value=cfg),
        patch("apotheken_ai.mcp_servers.mcp_brain_rag.get_staff_nc", return_value=fake_nc),
        patch("apotheken_ai.mcp_servers.mcp_brain_rag.get_router", return_value=fake_router),
        patch("apotheken_ai.mcp_servers.mcp_brain_rag.ensure_collection", new=AsyncMock(return_value=fake_qdrant)),
    ):
        ingest_res = await brain_ingest_path_impl("KI-Workspace/10_Riesinger-Handbuch/HV")
        assert ingest_res["indexed_files"] == 1
        assert ingest_res["pruned_files"] == 1
        # Delete was called twice: once before upsert (keep.md), once for stale deleted.md
        assert fake_qdrant.delete.await_count == 2
        assert fake_qdrant.upsert.await_count == 1

        hits = await brain_query_impl("Pflegehilfsmittel 42 EUR", user_roles=["PKA"])
        assert len(hits) == 1
        assert hits[0]["vector_score"] == 0.62
        assert hits[0]["rerank_logit"] == 2.0
        # sigmoid(2.0) ~= 0.8808
        assert hits[0]["rerank_score"] == pytest.approx(0.8808, abs=1e-3)
        assert hits[0]["score"] == hits[0]["rerank_score"]
