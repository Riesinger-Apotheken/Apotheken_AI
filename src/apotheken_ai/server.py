from __future__ import annotations

import asyncio
import hmac
import json
import logging
from contextlib import AsyncExitStack, asynccontextmanager
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import StreamingResponse
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import BaseModel, Field
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from apotheken_ai.clients.pool import close_pools, get_router, get_staff_nc, init_pools
from apotheken_ai.config import Settings, get_settings
from apotheken_ai.mcp_servers.mcp_admin_docs import mcp as mcp_admin_docs
from apotheken_ai.mcp_servers.mcp_brain_rag import (
    brain_ingest_path_impl,
    ensure_collection,
    mcp as mcp_brain_rag,
)
from apotheken_ai.mcp_servers.mcp_nextcloud import mcp as mcp_nextcloud
from apotheken_ai.mcp_servers.mcp_presentations import mcp as mcp_presentations
from apotheken_ai.orchestrator.jobs import (
    create_job,
    init_job_store_and_recover,
    list_jobs,
    load_job,
)
from apotheken_ai.orchestrator.registry import AgentDefinition, list_agents, save_agent
from apotheken_ai.orchestrator.workflows import (
    bootstrap_nextcloud_brain,
    document_new_agent_hook,
    draft_website_news_article,
    inbox_watcher_loop,
    run_admin_doc_job,
    run_agent_chat,
    run_hr_doc_job,
    run_presentation_job,
    run_scribe_job,
    run_website_pharmacist_chat,
    stream_website_pharmacist_chat,
    sync_website_public_kb,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger(__name__)

ADMIN_DEFAULT_ROLES = [
    "Mitarbeiter",
    "Apotheker",
    "PTA",
    "PKA",
    "Verwaltung",
    "KI-Personal-Leitung",
]
STAFF_DEFAULT_ROLES = ["Mitarbeiter", "Apotheker", "PTA", "PKA"]


def _resolve_bearer_roles(token: str, settings: Settings) -> list[str] | None:
    admin_key = (settings.orchestrator_api_key or "").strip()
    if admin_key and hmac.compare_digest(token, admin_key):
        return list(ADMIN_DEFAULT_ROLES)

    staff_key = (settings.orchestrator_staff_api_key or "").strip()
    if staff_key and hmac.compare_digest(token, staff_key):
        return list(STAFF_DEFAULT_ROLES)

    raw_custom = (settings.orchestrator_role_tokens_json or "").strip()
    if raw_custom:
        try:
            mapping = json.loads(raw_custom)
            if isinstance(mapping, dict):
                for tok_candidate, roles in mapping.items():
                    if tok_candidate and hmac.compare_digest(token, str(tok_candidate)):
                        if isinstance(roles, list):
                            return [str(r) for r in roles if str(r).strip()]
        except json.JSONDecodeError:
            logger.warning("Invalid ORCHESTRATOR_ROLE_TOKENS_JSON configuration")
    return None


class BearerAuthMiddleware:
    """Pure ASGI Bearer auth protecting all /api/* and /mcp/* routes (leaving only GET /health public)."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        method = (scope.get("method") or "GET").upper()
        if path == "/health" and method == "GET":
            await self.app(scope, receive, send)
            return

        settings = get_settings()
        if not (settings.orchestrator_api_key or "").strip():
            resp = JSONResponse(
                {"detail": "Server misconfigured: ORCHESTRATOR_API_KEY must not be empty"},
                status_code=503,
            )
            await resp(scope, receive, send)
            return

        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
        auth = headers.get("authorization", "")
        if not auth.startswith("Bearer "):
            resp = JSONResponse(
                {"detail": "Missing Bearer token"},
                status_code=401,
                headers={"WWW-Authenticate": "Bearer"},
            )
            await resp(scope, receive, send)
            return

        token = auth.removeprefix("Bearer ").strip()
        website_key = (settings.orchestrator_website_api_key or "").strip()
        if website_key and hmac.compare_digest(token, website_key):
            if (
                path
                not in (
                    "/api/public/website-chat",
                    "/api/public/website-chat/stream",
                    "/api/public/website-news/draft",
                )
                or method != "POST"
            ):
                resp = JSONResponse(
                    {
                        "detail": (
                            "Website public token is restricted to POST /api/public/website-chat, "
                            "/api/public/website-chat/stream, and /api/public/website-news/draft"
                        )
                    },
                    status_code=403,
                )
                await resp(scope, receive, send)
                return
            scope.setdefault("state", {})["trusted_roles"] = ["PublicWebsite"]
            await self.app(scope, receive, send)
            return

        trusted_roles = _resolve_bearer_roles(token, settings)
        if trusted_roles is None:
            resp = JSONResponse({"detail": "Invalid API token"}, status_code=403)
            await resp(scope, receive, send)
            return

        if path.startswith("/api/jobs/hr-doc") and not (
            {"Verwaltung", "KI-Personal-Leitung"} & set(trusted_roles)
        ):
            resp = JSONResponse(
                {"detail": "HR endpoints require Verwaltung or KI-Personal-Leitung role"},
                status_code=403,
            )
            await resp(scope, receive, send)
            return

        scope.setdefault("state", {})["trusted_roles"] = trusted_roles
        await self.app(scope, receive, send)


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
    settings = get_settings()
    if not (settings.orchestrator_api_key or "").strip():
        raise RuntimeError("Refusing to start orchestrator: ORCHESTRATOR_API_KEY is empty.")

    try:
        recovery = init_job_store_and_recover()
        logger.info("Startup SQLite job store recovery/cleanup: %s", recovery)
    except Exception as exc:
        logger.warning("Startup job recovery failed: %s", exc)

    await init_pools(settings)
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
            await close_pools()


fastapi_app = FastAPI(
    title="Riesinger Apotheken AI Orchestrator",
    version="0.2.0",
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
    hr_type: str = "arbeitsvertrag"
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
    session_id: str = ""


class WebsiteChatTurn(BaseModel):
    role: str = Field(pattern="^(user|assistant)$")
    content: str = Field(min_length=1, max_length=2500)


class WebsiteChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=2000)
    history: list[WebsiteChatTurn] = Field(default_factory=list, max_length=12)
    location_slug: str = "wertingen"


class WebsiteNewsDraftRequest(BaseModel):
    topic_hint: str = Field(default="", max_length=300)
    existing_titles: list[str] = Field(default_factory=list, max_length=50)


@fastapi_app.get("/health")
async def health() -> dict[str, Any]:
    router = get_router()
    nc = get_staff_nc()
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


@fastapi_app.get("/api/agents")
async def api_list_agents() -> list[dict[str, Any]]:
    return [a.model_dump() for a in list_agents()]


@fastapi_app.post("/api/agents/register")
async def api_register_agent(agent: AgentDefinition) -> dict[str, Any]:
    path = save_agent(agent)
    asyncio.create_task(document_new_agent_hook(agent))
    return {"registered": agent.id, "yaml_path": str(path), "auto_scribe_triggered": True}


@fastapi_app.post("/api/bootstrap")
async def api_bootstrap(req: BootstrapRequest | None = None) -> dict[str, Any]:
    return await bootstrap_nextcloud_brain(force_master=bool(req and req.force_master))


@fastapi_app.post("/api/rag/ingest")
async def api_rag_ingest(req: IngestRequest) -> dict[str, Any]:
    return await brain_ingest_path_impl(
        nc_path=req.nc_path,
        roles=req.roles,
        domain=req.domain,
        default_status=req.default_status,
        max_files=req.max_files,
    )


@fastapi_app.post("/api/jobs/presentation")
async def api_start_presentation_job(req: PresentationJobRequest) -> dict[str, Any]:
    job = create_job("presentation", req.model_dump())
    asyncio.create_task(run_presentation_job(job))
    return {"job_id": job.job_id, "status": job.status}


@fastapi_app.post("/api/jobs/scribe")
async def api_start_scribe_job(req: ScribeJobRequest) -> dict[str, Any]:
    raw_payload = req.model_dump()
    job = create_job("scribe", dict(raw_payload))
    asyncio.create_task(run_scribe_job(job, raw_params=raw_payload))
    return {"job_id": job.job_id, "status": job.status}


@fastapi_app.post("/api/jobs/admin-doc")
async def api_start_admin_doc_job(req: AdminDocJobRequest) -> dict[str, Any]:
    raw_payload = req.model_dump()
    job = create_job("admin_doc", dict(raw_payload))
    asyncio.create_task(run_admin_doc_job(job, raw_params=raw_payload))
    return {"job_id": job.job_id, "status": job.status}


@fastapi_app.post("/api/jobs/hr-doc")
async def api_start_hr_doc_job(req: HrDocJobRequest) -> dict[str, Any]:
    raw_payload = req.model_dump()
    job = create_job("hr_doc", dict(raw_payload))
    asyncio.create_task(run_hr_doc_job(job, raw_params=raw_payload))
    return {"job_id": job.job_id, "status": job.status}


@fastapi_app.get("/api/jobs")
async def api_list_jobs(limit: int = 20) -> list[dict[str, Any]]:
    return [j.model_dump() for j in list_jobs(limit=limit)]


@fastapi_app.get("/api/jobs/{job_id}")
async def api_get_job(job_id: str) -> dict[str, Any]:
    try:
        job = load_job(job_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@fastapi_app.post("/api/public/website-chat")
async def api_public_website_chat(req: WebsiteChatRequest) -> dict[str, Any]:
    try:
        return await run_website_pharmacist_chat(
            req.message,
            history=[t.model_dump() for t in req.history],
            location_slug=req.location_slug,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("Public website chat failed: %s", exc)
        raise HTTPException(status_code=500, detail="Website chat error") from exc


@fastapi_app.post("/api/public/website-chat/stream")
async def api_public_website_chat_stream(req: WebsiteChatRequest) -> StreamingResponse:
    async def event_generator():
        try:
            async for event in stream_website_pharmacist_chat(
                req.message,
                history=[t.model_dump() for t in req.history],
                location_slug=req.location_slug,
            ):
                yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
        except Exception as exc:
            logger.exception("Public website chat stream failed: %s", exc)
            err_event = {"type": "error", "detail": "Website chat stream error"}
            yield f"data: {json.dumps(err_event, ensure_ascii=False)}\n\n"

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@fastapi_app.post("/api/public/website-kb/sync")
async def api_public_website_kb_sync(
    request: Request,
    force_reindex_all: bool = False,
) -> dict[str, Any]:
    trusted_roles = getattr(request.state, "trusted_roles", [])
    if "Mitarbeiter" not in trusted_roles:
        raise HTTPException(status_code=403, detail="Admin/Staff token required")
    return await sync_website_public_kb(
        force_rag_refresh=True,
        force_reindex_all=force_reindex_all,
    )
    if job is None:
        raise HTTPException(status_code=404, detail=f"Job not found: {job_id}")
    return job.model_dump()


@fastapi_app.post("/api/chat")
async def api_chat(req: ChatRequest, request: Request) -> dict[str, Any]:
    trusted_roles = getattr(request.state, "trusted_roles", None)
    try:
        return await run_agent_chat(
            req.agent_id,
            req.message,
            req.user_roles,
            trusted_roles=trusted_roles,
            session_id=req.session_id,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@fastapi_app.post("/api/public/website-chat")
async def api_public_website_chat(req: WebsiteChatRequest) -> dict[str, Any]:
    try:
        return await run_website_pharmacist_chat(
            req.message,
            history=[t.model_dump() for t in req.history],
            location_slug=req.location_slug,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("Public website chat failed: %s", exc)
        raise HTTPException(status_code=500, detail="Website chat error") from exc


@fastapi_app.post("/api/public/website-chat/stream")
async def api_public_website_chat_stream(req: WebsiteChatRequest) -> StreamingResponse:
    async def event_generator():
        try:
            async for event in stream_website_pharmacist_chat(
                req.message,
                history=[t.model_dump() for t in req.history],
                location_slug=req.location_slug,
            ):
                yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
        except Exception as exc:
            logger.exception("Public website chat stream failed: %s", exc)
            err_event = {"type": "error", "detail": "Website chat stream error"}
            yield f"data: {json.dumps(err_event, ensure_ascii=False)}\n\n"

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@fastapi_app.post("/api/public/website-kb/sync")
async def api_public_website_kb_sync(
    request: Request,
    force_reindex_all: bool = False,
) -> dict[str, Any]:
    trusted_roles = getattr(request.state, "trusted_roles", [])
    if "Mitarbeiter" not in trusted_roles:
        raise HTTPException(status_code=403, detail="Admin/Staff token required")
    return await sync_website_public_kb(
        force_rag_refresh=True,
        force_reindex_all=force_reindex_all,
    )


@fastapi_app.post("/api/public/website-news/draft")
async def api_public_website_news_draft(req: WebsiteNewsDraftRequest) -> dict[str, Any]:
    try:
        return await draft_website_news_article(
            topic_hint=req.topic_hint,
            existing_titles=req.existing_titles,
        )
    except Exception as exc:
        logger.exception("Public website news drafting failed: %s", exc)
        raise HTTPException(status_code=500, detail="Website news drafting error") from exc


for _mount_path, _sub_app in _mcp_apps.items():
    fastapi_app.mount(_mount_path, _sub_app)

app: ASGIApp = BearerAuthMiddleware(fastapi_app)
