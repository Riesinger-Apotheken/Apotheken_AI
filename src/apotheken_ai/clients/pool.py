from __future__ import annotations

from apotheken_ai.clients.model_router import ModelRouter
from apotheken_ai.clients.nextcloud import NextcloudClient
from apotheken_ai.config import Settings, get_settings

_staff_nc: NextcloudClient | None = None
_hr_nc: NextcloudClient | None = None
_router: ModelRouter | None = None


async def init_pools(settings: Settings | None = None) -> None:
    """Initialize process-wide pooled Nextcloud and ModelRouter clients."""
    global _staff_nc, _hr_nc, _router
    await close_pools()
    cfg = settings or get_settings()
    _staff_nc = NextcloudClient(cfg, allow_verwaltung=False)
    _hr_nc = NextcloudClient(cfg, allow_verwaltung=True)
    _router = ModelRouter(cfg)


async def close_pools() -> None:
    """Cleanly close shared HTTPX/OpenAI connection pools on shutdown."""
    global _staff_nc, _hr_nc, _router
    if _staff_nc is not None:
        await _staff_nc.aclose()
        _staff_nc = None
    if _hr_nc is not None:
        await _hr_nc.aclose()
        _hr_nc = None
    if _router is not None:
        await _router.aclose()
        _router = None


def get_staff_nc() -> NextcloudClient:
    global _staff_nc
    if _staff_nc is None:
        _staff_nc = NextcloudClient(get_settings(), allow_verwaltung=False)
    return _staff_nc


def get_hr_nc() -> NextcloudClient:
    global _hr_nc
    if _hr_nc is None:
        _hr_nc = NextcloudClient(get_settings(), allow_verwaltung=True)
    return _hr_nc


def get_router() -> ModelRouter:
    global _router
    if _router is None:
        _router = ModelRouter(get_settings())
    return _router
