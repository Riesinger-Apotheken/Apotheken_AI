from __future__ import annotations

import asyncio
import base64
import datetime as dt
import logging
import mimetypes
import re
from pathlib import PurePosixPath
from typing import Any

from mcp.server.mcpserver import MCPServer

from apotheken_ai.clients.pool import get_router, get_staff_nc
from apotheken_ai.clients.social_publishers import (
    SUPPORTED_PLATFORMS,
    build_nextcloud_web_url,
    get_platform_status,
    publish_to_platform,
    validate_managed_social_nc_path,
)
from apotheken_ai.config import get_settings
from apotheken_ai.mcp_servers.mcp_nextcloud import slugify

logger = logging.getLogger(__name__)
mcp = MCPServer("mcp-social-publisher")

MAX_UPLOAD_BYTES = 50 * 1024 * 1024
ALLOWED_CHANNELS = (
    "instagram",
    "facebook",
    "google",
    "tiktok",
    "youtube",
    "short_video",
    "staff_training",
    "custom",
)
ALLOWED_UPLOAD_EXTENSIONS = {
    ".png",
    ".jpg",
    ".jpeg",
    ".webp",
    ".gif",
    ".mp4",
    ".mov",
    ".webm",
    ".m4v",
    ".wav",
    ".mp3",
    ".m4a",
    ".md",
    ".txt",
    ".pdf",
    ".docx",
    ".pptx",
}


def _safe_filename(filename: str) -> str:
    raw = str(filename or "").strip()
    if not raw or "\x00" in raw or "/" in raw or "\\" in raw or ".." in raw:
        raise ValueError(f"Ungültiger Dateiname: {filename}")
    p = PurePosixPath(raw)
    ext = p.suffix.lower()
    if ext not in ALLOWED_UPLOAD_EXTENSIONS:
        raise ValueError(
            f"Dateityp '{ext or '(ohne Endung)'}' nicht erlaubt. "
            f"Erlaubt: {', '.join(sorted(ALLOWED_UPLOAD_EXTENSIONS))}"
        )
    stem = re.sub(r"[^a-zA-Z0-9._-]+", "-", p.stem).strip(".-_")[:72] or "upload"
    return f"{stem}{ext}"


def _archive_dir_for(slug: str, channel: str) -> str:
    cfg = get_settings()
    now = dt.date.today()
    clean_slug = slugify(slug or "beitrag")[:64]
    clean_channel = str(channel or "custom").strip().lower()
    if clean_channel not in ALLOWED_CHANNELS:
        clean_channel = "custom"
    root = cfg.social_archive_nc_dir.strip().strip("/")
    return f"{root}/{now.year:04d}/{now.month:02d}/{clean_slug}/{clean_channel}"


async def social_publisher_status_impl() -> dict[str, Any]:
    cfg = get_settings()
    return {
        "platforms": get_platform_status(cfg),
        "gemini": get_router().gemini_status(),
        "archive_root": cfg.social_archive_nc_dir.strip().strip("/"),
        "content_packs_root": cfg.content_packs_nc_dir.strip().strip("/"),
    }


async def social_upload_custom_asset_impl(
    slug: str,
    channel: str,
    filename: str,
    content_b64: str,
    *,
    title: str = "",
    caption: str = "",
    content_type: str = "",
) -> dict[str, Any]:
    safe_name = _safe_filename(filename)
    try:
        raw = base64.b64decode(content_b64, validate=True)
    except Exception as exc:
        raise ValueError(f"Ungültige Base64-Daten: {exc}") from exc
    if not raw:
        raise ValueError("Hochgeladene Datei ist leer.")
    if len(raw) > MAX_UPLOAD_BYTES:
        raise ValueError(f"Datei zu groß ({len(raw)} Bytes, max. {MAX_UPLOAD_BYTES} Bytes).")

    nc = get_staff_nc()
    ts = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    folder = _archive_dir_for(slug, channel)
    nc_path = f"{folder}/{ts}_{safe_name}"
    guessed_ct = content_type.strip() or mimetypes.guess_type(safe_name)[0] or "application/octet-stream"
    await nc.upload_bytes(nc_path, raw, content_type=guessed_ct)

    companion_md_path = ""
    if title.strip() or caption.strip():
        companion_md_path = f"{folder}/{ts}_{PurePosixPath(safe_name).stem}.md"
        md_body = (
            f"# {title.strip() or safe_name}\n\n"
            f"**Kanal:** `{channel}`  \n"
            f"**Datei:** `{ts}_{safe_name}`  \n"
            f"**Quelle:** Eigener Upload über Admin-Panel\n\n"
            f"## Text / Caption\n\n{caption.strip() or '—'}\n"
        )
        await nc.upload_markdown(companion_md_path, md_body)

    return {
        "nc_path": nc_path,
        "nc_web_url": build_nextcloud_web_url(nc_path),
        "companion_md_path": companion_md_path,
        "size_bytes": len(raw),
        "content_type": guessed_ct,
        "filename": f"{ts}_{safe_name}",
    }


async def social_archive_asset_impl(
    nc_path: str,
    *,
    slug: str,
    platform: str,
) -> dict[str, Any]:
    cfg = get_settings()
    norm = validate_managed_social_nc_path(nc_path, cfg)
    archive_prefix = f"{cfg.social_archive_nc_dir.strip().strip('/')}/"
    if norm.startswith(archive_prefix):
        return {
            "archived_nc_path": norm,
            "archived_nc_web_url": build_nextcloud_web_url(norm, cfg.nextcloud_url),
            "already_archived": True,
        }

    nc = get_staff_nc()
    dst_dir = _archive_dir_for(slug, platform)
    p = PurePosixPath(norm)
    ts = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    if p.suffix:
        dst_path = f"{dst_dir}/{ts}_{p.name}"
        await nc.copy_file(norm, dst_path)
        return {
            "archived_nc_path": dst_path,
            "archived_nc_web_url": build_nextcloud_web_url(dst_path, cfg.nextcloud_url),
            "already_archived": False,
        }

    # Folder archive: copy immediate files inside folder into archive destination
    entries = await nc.propfind_list(norm, depth=1)
    copied: list[str] = []
    for entry in entries:
        if entry.is_dir:
            continue
        dst_file = f"{dst_dir}/{entry.name}"
        await nc.copy_file(entry.rel_path, dst_file)
        copied.append(dst_file)
    return {
        "archived_nc_path": dst_dir,
        "archived_nc_web_url": build_nextcloud_web_url(dst_dir, cfg.nextcloud_url),
        "copied_files": copied,
        "already_archived": False,
    }


async def social_publish_asset_impl(
    platform: str,
    nc_path: str,
    *,
    slug: str,
    title: str = "",
    caption: str = "",
    article_url: str = "",
    mark_manual: bool = False,
) -> dict[str, Any]:
    plat = str(platform or "").strip().lower()
    if plat not in SUPPORTED_PLATFORMS:
        raise ValueError(f"Unbekannte Plattform '{platform}'. Erlaubt: {', '.join(SUPPORTED_PLATFORMS)}")

    cfg = get_settings()
    norm = validate_managed_social_nc_path(nc_path, cfg)

    if mark_manual:
        arch = await social_archive_asset_impl(norm, slug=slug, platform=plat)
        return {
            "status": "published_manual",
            "mode": "manual",
            "platform": plat,
            "external_id": "",
            "message": f"Als manuell auf {plat} veröffentlicht markiert und in Nextcloud archiviert.",
            **arch,
        }

    nc = get_staff_nc()
    p = PurePosixPath(norm)
    media_bytes: bytes | None = None
    media_filename = p.name if p.suffix else ""
    media_mime = mimetypes.guess_type(media_filename)[0] or "application/octet-stream"
    if p.suffix:
        media_bytes = await nc.download_bytes(norm)

    res = await publish_to_platform(
        plat,
        title=title,
        caption=caption,
        media_bytes=media_bytes,
        media_filename=media_filename,
        media_mime=media_mime,
        article_url=article_url,
        nc_path=norm,
        settings=cfg,
    )
    if res.get("status") == "published":
        arch = await social_archive_asset_impl(norm, slug=slug, platform=plat)
        res.update(arch)
    return res


async def social_delete_asset_impl(nc_path: str) -> dict[str, Any]:
    cfg = get_settings()
    norm = validate_managed_social_nc_path(nc_path, cfg)
    nc = get_staff_nc()
    await nc.delete_file(norm)
    return {"deleted": True, "nc_path": norm}


async def social_verify_assets_impl(nc_paths: list[str]) -> dict[str, Any]:
    """Check which managed Nextcloud social paths still exist (invalid/unmanaged paths report False)."""
    cfg = get_settings()
    nc = get_staff_nc()
    unique_paths: list[str] = []
    seen: set[str] = set()
    for raw in nc_paths or []:
        s = str(raw or "").strip()
        if s and s not in seen:
            seen.add(s)
            unique_paths.append(s)
        if len(unique_paths) >= 100:
            break

    async def _check_one(raw_path: str) -> tuple[str, bool]:
        try:
            norm = validate_managed_social_nc_path(raw_path, cfg)
        except PermissionError:
            return raw_path, False
        try:
            return raw_path, bool(await nc.exists(norm))
        except Exception as exc:
            logger.debug("Nextcloud exists check failed for '%s': %s", norm, exc)
            return raw_path, False

    results = await asyncio.gather(*(_check_one(p) for p in unique_paths))
    return {"exists": dict(results), "checked": len(results)}


@mcp.tool()
async def social_publisher_status() -> dict[str, Any]:
    """Check which social publishing platforms (Instagram, Facebook, Google, TikTok, YouTube) are configured."""
    return await social_publisher_status_impl()


@mcp.tool()
async def social_upload_custom_asset(
    slug: str,
    channel: str,
    filename: str,
    content_b64: str,
    title: str = "",
    caption: str = "",
    content_type: str = "",
) -> dict[str, Any]:
    """Upload a custom social-media asset directly to Nextcloud archive and return its link."""
    return await social_upload_custom_asset_impl(
        slug=slug,
        channel=channel,
        filename=filename,
        content_b64=content_b64,
        title=title,
        caption=caption,
        content_type=content_type,
    )


@mcp.tool()
async def social_archive_asset(nc_path: str, slug: str, platform: str) -> dict[str, Any]:
    """Copy a managed Content-Paket asset into Nextcloud 30_Social-Media-Archiv."""
    return await social_archive_asset_impl(nc_path, slug=slug, platform=platform)


@mcp.tool()
async def social_publish_asset(
    platform: str,
    nc_path: str,
    slug: str,
    title: str = "",
    caption: str = "",
    article_url: str = "",
    mark_manual: bool = False,
) -> dict[str, Any]:
    """Publish a Nextcloud social asset to Instagram, Facebook, Google, TikTok, or YouTube (or archive manually)."""
    return await social_publish_asset_impl(
        platform=platform,
        nc_path=nc_path,
        slug=slug,
        title=title,
        caption=caption,
        article_url=article_url,
        mark_manual=mark_manual,
    )


@mcp.tool()
async def social_delete_asset(nc_path: str) -> dict[str, Any]:
    """Delete a managed social-media file or folder strictly inside Content-Pakete/ or 30_Social-Media-Archiv/."""
    return await social_delete_asset_impl(nc_path)


@mcp.tool()
async def social_verify_assets(nc_paths: list[str]) -> dict[str, Any]:
    """Verify which managed Nextcloud social-media paths still exist."""
    return await social_verify_assets_impl(nc_paths)
