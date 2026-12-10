from __future__ import annotations

import asyncio
import logging
from contextlib import AsyncExitStack, asynccontextmanager
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException, status
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import BaseModel, Field

from apotheken_ai.clients.model_router import ModelRouter
from apotheken_ai.clients.nextcloud import NextcloudClient
from apotheken_ai.config import get_settings
from apotheken_ai.mcp_servers.mcp_admin_docs import mcp as mcp_admin_docs
from apotheken_ai.mcp_servers.mcp_brain_rag import (
    brain_ingest_path_impl,
    ensure_collection,
    mcp as mcp_brain_rag,
)
from apotheken_ai.mcp_servers.mcp_nextcloud import mcp as mcp_nextcloud
from apotheken_ai.mcp_servers.mcp_presentations import mcp as mcp_presentations
from apotheken_ai.orchestrator.jobs import (
    cleanup_and_scrub_jobs_on_disk,
    create_job,
    list_jobs,
    load_job,
)
from apotheken_ai.orchestrator.registry import AgentDefinition, list_agents, save_agent
from apotheken_ai.orchestrator.workflows import (
    bootstrap_nextcloud_brain,
    document_new_agent_hook,
    inbox_watcher_loop,
    run_admin_doc_job,
    run_agent_chat,
    run_hr_doc_job,
    run_presentation_job,
    run_scribe_job,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger(__name__)


def verify_api_key(authorization: str | None = Header(default=None)) -> None:
    expected = get_settings().orchestrator_api_key
    if not expected:
        return
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Missing Bearer token")
    token = authorization.removeprefix("Bearer ").strip()
    if token != expected:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Invalid API token")


_mcp_security = TransportSecuritySettings(
    enable_dns_rebinding_protection=True,
    allowed_hosts=["127.0.0.1:*", "localhost:*", "10.0.30.10:*", "pve-agent:*"],
)
_mcp_servers = (mcp_nextcloud, mcp_brain_rag, mcp_presentations, mcp_admin_docs)
_mcp_apps = {
    "/mcp/nextcloud": mcp_nextcloud.streamable_http_app(
        stateless_http=True, transport_security=_mcp_security
    ),
    "/mcp/brain-rag": mcp_brain_rag.streamable_http_app(
        stateless_http=True, transport_security=_mcp_security
    ),
    "/mcp/presentations": mcp_presentations.streamable_http_app(
        stateless_http=True, transport_security=_mcp_security
    ),
    "/mcp/admin-docs": mcp_admin_docs.streamable_http_app(
        stateless_http=True, transport_security=_mcp_security
    ),
}


@asynccontextmanager
async def lifespan(app: FastAPI):
    try:
        cleanup_res = cleanup_and_scrub_jobs_on_disk()
        logger.info("Startup job retention/scrubbing: %s", cleanup_res)
    except Exception as exc:
        logger.warning("Startup job cleanup failed: %s", exc)
    stop_event = asyncio.Event()
    watcher_task = asyncio.create_task(inbox_watcher_loop(stop_event))
    async with AsyncExitStack() as stack:
        for srv in _mcp_servers:
            if hasattr(srv, "session_manager"):
                await stack.enter_async_context(srv.session_manager.run())
        try:
            yield
        finally:
            stop_event.set()
            watcher_task.cancel()
            try:
                await watcher_task
            except asyncio.CancelledError:
                pass


app = FastAPI(
    title="Riesinger Apotheken AI Orchestrator",
    version="0.1.0",
    lifespan=lifespan,
)


class PresentationJobRequest(BaseModel):
    topic: str
    audience: str = "Apotheker, PTA & PKA"
    slide_count: int = Field(default=8, ge=3, le=20)
    extra_notes: str = ""


class ScribeJobRequest(BaseModel):
    nc_source_path: str = ""
    raw_text: str = ""
    title_hint: str = ""
    category: str = "hv"
    roles: list[str] = Field(default_factory=lambda: ["Mitarbeiter", "Apotheker", "PTA", "PKA"])


class AdminDocJobRequest(BaseModel):
    doc_type: str = "retax_einspruch"
    branch: str = "wertingen"
    title_hint: str = ""
    instructions: str
    reference_nc_path: str = ""
    privacy: str | None = None


class HrDocJobRequest(BaseModel):
    hr_type: str = "arbeitsvertrag"  # "arbeitsvertrag" | "arbeitszeugnis" | "zwischenzeugnis" | "stellenbeschreibung"
    branch: str = "wertingen"
    position: str = "PTA (Pharmazeutisch-technische/r Assistent/in)"
    weekly_hours: str = "40"
    fixed_term: str = "unbefristet"
    tariff_mode: str = "Orientierung am Bundesrahmentarifvertrag ADEXA/ADA"
    overall_grade: int = Field(default=1, ge=1, le=4)
    key_duties: list[str] = Field(default_factory=list)
    performance_notes: str = ""
    local_pii: dict[str, str] = Field(default_factory=dict)
    privacy: str | None = None


class BootstrapRequest(BaseModel):
    force_master: bool = False


class IngestRequest(BaseModel):
    nc_path: str
    roles: list[str] = Field(default_factory=lambda: ["Mitarbeiter"])
    domain: str = "allgemein"
    default_status: str = "verified"
    max_files: int = 120


class ChatRequest(BaseModel):
    agent_id: str = "onboarding_buddy"
    message: str
    user_roles: list[str] = Field(default_factory=lambda: ["Mitarbeiter"])


@app.get("/health")
async def health() -> dict[str, Any]:
    router = ModelRouter()
    nc = NextcloudClient()
    lemonade_ok = False
    nextcloud_ok = False
    qdrant_ok = False
    lemonade_info: dict[str, Any] = {}

    try:
        lemonade_info = await router.ping_lemonade()
        lemonade_ok = lemonade_info.get("status") == "ok"
    except Exception as exc:
        lemonade_info = {"error": str(exc)}

    try:
        nextcloud_ok = await nc.ping()
    except Exception:
        nextcloud_ok = False

    try:
        q = await ensure_collection()
        await q.close()
        qdrant_ok = True
    except Exception:
        qdrant_ok = False

    overall = "ok" if (lemonade_ok and nextcloud_ok and qdrant_ok) else "degraded"
    return {
        "status": overall,
        "lemonade": "ok" if lemonade_ok else "error",
        "lemonade_models_loaded": lemonade_info.get("all_models_loaded", []),
        "nextcloud": "ok" if nextcloud_ok else "error",
        "qdrant": "ok" if qdrant_ok else "error",
        "gemini_configured": bool(get_settings().gemini_api_key),
        "agents": [a.id for a in list_agents()],
    }


@app.get("/api/agents", dependencies=[Depends(verify_api_key)])
async def api_list_agents() -> list[dict[str, Any]]:
    return [a.model_dump() for a in list_agents()]


@app.post("/api/agents/register", dependencies=[Depends(verify_api_key)])
async def api_register_agent(agent: AgentDefinition) -> dict[str, Any]:
    path = save_agent(agent)
    # Trigger Auto-Scribe Post-Creation Hook so onboarding docs are created automatically
    asyncio.create_task(document_new_agent_hook(agent))
    return {"registered": agent.id, "yaml_path": str(path), "auto_scribe_triggered": True}


@app.post("/api/bootstrap", dependencies=[Depends(verify_api_key)])
async def api_bootstrap(req: BootstrapRequest | None = None) -> dict[str, Any]:
    return await bootstrap_nextcloud_brain(force_master=bool(req and req.force_master))


@app.post("/api/rag/ingest", dependencies=[Depends(verify_api_key)])
async def api_rag_ingest(req: IngestRequest) -> dict[str, Any]:
    return await brain_ingest_path_impl(
        nc_path=req.nc_path,
        roles=req.roles,
        domain=req.domain,
        default_status=req.default_status,
        max_files=req.max_files,
    )


@app.post("/api/jobs/presentation", dependencies=[Depends(verify_api_key)])
async def api_start_presentation_job(req: PresentationJobRequest) -> dict[str, Any]:
    job = create_job("presentation", req.model_dump())
    asyncio.create_task(run_presentation_job(job))
    return {"job_id": job.job_id, "status": job.status}


@app.post("/api/jobs/scribe", dependencies=[Depends(verify_api_key)])
async def api_start_scribe_job(req: ScribeJobRequest) -> dict[str, Any]:
    raw_payload = req.model_dump()
    job = create_job("scribe", dict(raw_payload))
    asyncio.create_task(run_scribe_job(job, raw_params=raw_payload))
    return {"job_id": job.job_id, "status": job.status}


@app.post("/api/jobs/admin-doc", dependencies=[Depends(verify_api_key)])
async def api_start_admin_doc_job(req: AdminDocJobRequest) -> dict[str, Any]:
    raw_payload = req.model_dump()
    job = create_job("admin_doc", dict(raw_payload))
    asyncio.create_task(run_admin_doc_job(job, raw_params=raw_payload))
    return {"job_id": job.job_id, "status": job.status}


@app.post("/api/jobs/hr-doc", dependencies=[Depends(verify_api_key)])
async def api_start_hr_doc_job(req: HrDocJobRequest) -> dict[str, Any]:
    raw_payload = req.model_dump()
    job = create_job("hr_doc", dict(raw_payload))
    asyncio.create_task(run_hr_doc_job(job, raw_params=raw_payload))
    return {"job_id": job.job_id, "status": job.status}


@app.get("/api/jobs", dependencies=[Depends(verify_api_key)])
async def api_list_jobs(limit: int = 20) -> list[dict[str, Any]]:
    return [j.model_dump() for j in list_jobs(limit=limit)]


@app.get("/api/jobs/{job_id}", dependencies=[Depends(verify_api_key)])
async def api_get_job(job_id: str) -> dict[str, Any]:
    job = load_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail=f"Job not found: {job_id}")
    return job.model_dump()


@app.post("/api/chat", dependencies=[Depends(verify_api_key)])
async def api_chat(req: ChatRequest) -> dict[str, Any]:
    try:
        return await run_agent_chat(req.agent_id, req.message, req.user_roles)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


# Mount Streamable HTTP FastMCP servers
for _mount_path, _sub_app in _mcp_apps.items():
    app.mount(_mount_path, _sub_app)
