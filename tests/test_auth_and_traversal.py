from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from apotheken_ai.config import Settings
from apotheken_ai.orchestrator.jobs import JobRecord, load_job, validate_job_id, validate_session_id
from apotheken_ai.orchestrator.registry import AgentDefinition, get_agent, save_agent, validate_agent_id
from apotheken_ai.server import app


def _load_filer_module():
    path = Path(__file__).resolve().parent.parent / "scripts" / "nc_hr_approval_filer.py"
    spec = importlib.util.spec_from_file_location("nc_hr_approval_filer", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_path_traversal_rejected_across_registry_jobs_and_hr_filer(tmp_path: Path) -> None:
    for bad_id in ("../etc/passwd", "foo/bar", "a.b", "", "TOO_UPPERCASE", "agent space"):
        with pytest.raises(ValueError):
            validate_agent_id(bad_id)
        with pytest.raises(ValueError):
            get_agent(bad_id)
        with pytest.raises(ValueError):
            AgentDefinition(id=bad_id, name="X", field="F", system_prompt="S")

    cfg = Settings(agents_dir=tmp_path / "agents", data_dir=tmp_path)
    with patch("apotheken_ai.orchestrator.registry.get_settings", return_value=cfg):
        valid_agent = AgentDefinition(id="valid_agent-1", name="Test", field="HV", system_prompt="Sys")
        saved = save_agent(valid_agent)
        assert saved.parent == (tmp_path / "agents").resolve()

    for bad_job_id in ("../secret", "123", "zzzzzzzzzzzz", "abc123def456/../../x"):
        with pytest.raises(ValueError):
            validate_job_id(bad_job_id)
        with pytest.raises(ValueError):
            load_job(bad_job_id)
        with pytest.raises(ValueError):
            JobRecord(
                job_id=bad_job_id,
                job_type="scribe",
                created_at="2026-01-01T00:00:00Z",
                updated_at="2026-01-01T00:00:00Z",
            )

    with pytest.raises(ValueError):
        validate_session_id("../evil")

    filer = _load_filer_module()
    for bad_name in ("../../etc/passwd", "Max/Mustermann", "Max\\Mustermann", ".hidden", "Max\x00Mustermann", "Max .."):
        assert not filer.is_valid_person_name(bad_name)
        with pytest.raises(ValueError):
            filer.assert_safe_personal_dir(bad_name)

    assert filer.is_valid_person_name("Mareike Berger")
    assert filer.assert_safe_personal_dir("Mareike Berger") == "Mareike Berger"


@pytest.mark.anyio
async def test_asgi_bearer_auth_protects_api_and_mcp_and_fails_closed(tmp_path: Path) -> None:
    transport = httpx.ASGITransport(app=app)

    # 1. Empty ORCHESTRATOR_API_KEY must fail closed with 503 on protected routes
    empty_cfg = Settings(orchestrator_api_key="", data_dir=tmp_path, agents_dir=tmp_path / "agents")
    with (
        patch("apotheken_ai.server.get_settings", return_value=empty_cfg),
        patch("apotheken_ai.clients.pool.get_staff_nc") as mock_nc,
        patch("apotheken_ai.clients.pool.get_router") as mock_router,
    ):
        mock_nc.return_value.ping = AsyncMock(return_value=True)
        mock_router.return_value.ping_lemonade = AsyncMock(return_value={"status": "ok"})
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8088") as client:
            r_unauth_api = await client.get("/api/agents")
            assert r_unauth_api.status_code == 503
            r_unauth_mcp = await client.post("/mcp/nextcloud/mcp", json={})
            assert r_unauth_mcp.status_code == 503

    # 2. Configured keys: /health public, /api/* & /mcp/* protected, staff token blocked on /api/jobs/hr-doc
    active_cfg = Settings(
        orchestrator_api_key="admin-secret-token",
        orchestrator_staff_api_key="staff-secret-token",
        data_dir=tmp_path,
        agents_dir=Path(__file__).resolve().parent.parent / "agents",
    )
    with (
        patch("apotheken_ai.server.get_settings", return_value=active_cfg),
        patch("apotheken_ai.orchestrator.registry.get_settings", return_value=active_cfg),
        patch("apotheken_ai.server.get_staff_nc") as mock_nc,
        patch("apotheken_ai.server.get_router") as mock_router,
        patch("apotheken_ai.server.ensure_collection", new=AsyncMock(return_value=AsyncMock(close=AsyncMock()))),
    ):
        mock_nc.return_value.ping = AsyncMock(return_value=True)
        mock_router.return_value.ping_lemonade = AsyncMock(return_value={"status": "ok", "all_models_loaded": []})
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8088") as client:
            r_health = await client.get("/health")
            assert r_health.status_code == 200

            assert (await client.get("/api/agents")).status_code == 401
            assert (await client.post("/mcp/nextcloud/mcp", json={})).status_code == 401
            assert (
                await client.get("/api/agents", headers={"Authorization": "Bearer wrong"})
            ).status_code == 403

            r_staff_agents = await client.get(
                "/api/agents", headers={"Authorization": "Bearer staff-secret-token"}
            )
            assert r_staff_agents.status_code == 200

            # Staff token cannot call HR job creation or hr_personal chat
            r_staff_hr = await client.post(
                "/api/jobs/hr-doc",
                headers={"Authorization": "Bearer staff-secret-token"},
                json={"position": "PTA"},
            )
            assert r_staff_hr.status_code == 403

            r_staff_hr_chat = await client.post(
                "/api/chat",
                headers={"Authorization": "Bearer staff-secret-token"},
                json={"agent_id": "hr_personal", "message": "Test", "user_roles": ["Verwaltung"]},
            )
            assert r_staff_hr_chat.status_code == 403
