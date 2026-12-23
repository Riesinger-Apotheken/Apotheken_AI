from __future__ import annotations

import base64
import logging
import urllib.parse
from pathlib import PurePosixPath
from typing import Any

import httpx

from apotheken_ai.config import Settings, get_settings

logger = logging.getLogger(__name__)

SUPPORTED_PLATFORMS: tuple[str, ...] = (
    "instagram",
    "facebook",
    "google",
    "tiktok",
    "youtube",
)

_PLATFORM_REQUIRED_ENV: dict[str, tuple[str, ...]] = {
    "instagram": ("META_PAGE_ACCESS_TOKEN", "META_IG_USER_ID"),
    "facebook": ("META_PAGE_ACCESS_TOKEN", "META_FB_PAGE_ID"),
    "google": ("GOOGLE_GBP_ACCOUNT_ID", "GOOGLE_GBP_LOCATION_IDS", "GOOGLE_GBP_ACCESS_TOKEN"),
    "youtube": ("YOUTUBE_CLIENT_ID", "YOUTUBE_CLIENT_SECRET", "YOUTUBE_REFRESH_TOKEN"),
    "tiktok": ("TIKTOK_ACCESS_TOKEN",),
}


def build_nextcloud_web_url(nc_path: str, base_url: str | None = None) -> str:
    """Build a direct Nextcloud Files web link pointing to a managed folder or file's parent folder."""
    cfg_url = (base_url or get_settings().nextcloud_url or "https://nextcloud.apo-riesinger.de").rstrip("/")
    clean = str(nc_path or "").strip().strip("/")
    if not clean:
        return f"{cfg_url}/apps/files/files"
    p = PurePosixPath(clean)
    target_dir = p.parent.as_posix() if p.suffix else p.as_posix()
    if target_dir in ("", "."):
        target_dir = ""
    encoded_dir = urllib.parse.quote(f"/{target_dir}" if target_dir else "/", safe="/")
    return f"{cfg_url}/apps/files/files?dir={encoded_dir}"


def validate_managed_social_nc_path(nc_path: str, settings: Settings | None = None) -> str:
    """Strictly confine social operations/deletions to children inside Content-Pakete/ or 30_Social-Media-Archiv/."""
    raw = str(nc_path or "")
    if not raw.strip():
        raise PermissionError("Nextcloud-Pfad darf nicht leer sein.")
    if "\x00" in raw or "\\" in raw or any(ord(ch) < 32 for ch in raw):
        raise PermissionError("Ungültige Zeichen im Nextcloud-Pfad.")
    raw_parts = raw.strip().lstrip("/").split("/")
    if any(seg == ".." for seg in raw_parts):
        raise PermissionError(f"Path-Traversal verboten: {nc_path}")
    clean = PurePosixPath("/".join(seg for seg in raw_parts if seg and seg != ".")).as_posix()

    cfg = settings or get_settings()
    allowed_roots = (
        cfg.content_packs_nc_dir.strip().strip("/"),
        cfg.social_archive_nc_dir.strip().strip("/"),
    )
    for root in allowed_roots:
        prefix = f"{root}/"
        if clean.startswith(prefix) and len(clean) > len(prefix):
            return clean
    raise PermissionError(
        f"Pfad '{clean}' liegt außerhalb der erlaubten Social-Media-Ordner "
        f"({', '.join(allowed_roots)})."
    )


def get_platform_status(settings: Settings | None = None) -> dict[str, dict[str, Any]]:
    """Report configuration status for all 5 supported social publishing platforms."""
    cfg = settings or get_settings()
    has_webhook = bool((cfg.social_publish_webhook_url or "").strip())

    def _missing(platform: str) -> list[str]:
        checks: dict[str, list[tuple[str, str]]] = {
            "instagram": [
                ("META_PAGE_ACCESS_TOKEN", cfg.meta_page_access_token),
                ("META_IG_USER_ID", cfg.meta_ig_user_id),
            ],
            "facebook": [
                ("META_PAGE_ACCESS_TOKEN", cfg.meta_page_access_token),
                ("META_FB_PAGE_ID", cfg.meta_fb_page_id),
            ],
            "google": [
                ("GOOGLE_GBP_ACCOUNT_ID", cfg.google_gbp_account_id),
                ("GOOGLE_GBP_LOCATION_IDS", cfg.google_gbp_location_ids),
                ("GOOGLE_GBP_ACCESS_TOKEN", cfg.google_gbp_access_token),
            ],
            "youtube": [
                ("YOUTUBE_CLIENT_ID", cfg.youtube_client_id),
                ("YOUTUBE_CLIENT_SECRET", cfg.youtube_client_secret),
                ("YOUTUBE_REFRESH_TOKEN", cfg.youtube_refresh_token),
            ],
            "tiktok": [
                ("TIKTOK_ACCESS_TOKEN", cfg.tiktok_access_token),
            ],
        }
        return [name for name, val in checks[platform] if not (val or "").strip()]

    out: dict[str, dict[str, Any]] = {}
    for plat in SUPPORTED_PLATFORMS:
        missing = _missing(plat)
        if not missing:
            out[plat] = {"configured": True, "mode": "direct_api", "missing_env": []}
        elif has_webhook:
            out[plat] = {"configured": True, "mode": "webhook", "missing_env": missing}
        else:
            out[plat] = {"configured": False, "mode": "manual_only", "missing_env": missing}
    return out


async def _publish_via_webhook(
    platform: str,
    *,
    title: str,
    caption: str,
    media_bytes: bytes | None,
    media_filename: str,
    media_mime: str,
    article_url: str,
    nc_path: str,
    settings: Settings,
) -> dict[str, Any]:
    headers: dict[str, str] = {}
    tok = (settings.social_publish_webhook_token or "").strip()
    if tok:
        headers["Authorization"] = f"Bearer {tok}"
    payload = {
        "platform": platform,
        "title": title,
        "caption": caption,
        "article_url": article_url,
        "nc_path": nc_path,
        "media_filename": media_filename,
        "media_mime": media_mime,
        "media_b64": base64.b64encode(media_bytes).decode("ascii") if media_bytes else "",
    }
    async with httpx.AsyncClient(timeout=120.0) as client:
        resp = await client.post(settings.social_publish_webhook_url, json=payload, headers=headers)
        resp.raise_for_status()
        data = resp.json() if resp.content else {}
    return {
        "status": "published",
        "mode": "webhook",
        "platform": platform,
        "external_id": str(data.get("external_id") or data.get("id") or ""),
        "message": str(data.get("message") or f"Über Webhook an {platform} übergeben."),
    }


async def _publish_facebook(
    *,
    caption: str,
    media_bytes: bytes | None,
    media_filename: str,
    media_mime: str,
    article_url: str,
    settings: Settings,
) -> dict[str, Any]:
    ver = settings.meta_graph_api_version or "v21.0"
    page_id = settings.meta_fb_page_id.strip()
    token = settings.meta_page_access_token.strip()
    async with httpx.AsyncClient(timeout=120.0) as client:
        if media_bytes and media_mime.startswith("video/"):
            resp = await client.post(
                f"https://graph-video.facebook.com/{ver}/{page_id}/videos",
                data={"description": caption, "access_token": token},
                files={"source": (media_filename, media_bytes, media_mime)},
            )
        elif media_bytes and media_mime.startswith("image/"):
            resp = await client.post(
                f"https://graph.facebook.com/{ver}/{page_id}/photos",
                data={"caption": caption, "access_token": token},
                files={"source": (media_filename, media_bytes, media_mime)},
            )
        else:
            data = {"message": caption, "access_token": token}
            if article_url:
                data["link"] = article_url
            resp = await client.post(f"https://graph.facebook.com/{ver}/{page_id}/feed", data=data)
        resp.raise_for_status()
        body = resp.json()
    return {
        "status": "published",
        "mode": "direct_api",
        "platform": "facebook",
        "external_id": str(body.get("post_id") or body.get("id") or ""),
        "message": "Erfolgreich auf Facebook veröffentlicht.",
    }


async def _publish_google_gbp(
    *,
    title: str,
    caption: str,
    article_url: str,
    settings: Settings,
) -> dict[str, Any]:
    account = settings.google_gbp_account_id.strip()
    token = settings.google_gbp_access_token.strip()
    locations = [loc.strip() for loc in settings.google_gbp_location_ids.split(",") if loc.strip()]
    summary = (f"{title}\n\n{caption}".strip() if title else caption.strip())[:1500]
    post_body: dict[str, Any] = {
        "languageCode": "de",
        "summary": summary,
        "topicType": "STANDARD",
    }
    if article_url:
        post_body["callToAction"] = {"actionType": "LEARN_MORE", "url": article_url}

    external_ids: list[str] = []
    async with httpx.AsyncClient(timeout=60.0) as client:
        for loc in locations:
            url = f"https://mybusiness.googleapis.com/v4/accounts/{account}/locations/{loc}/localPosts"
            resp = await client.post(
                url,
                json=post_body,
                headers={"Authorization": f"Bearer {token}"},
            )
            resp.raise_for_status()
            external_ids.append(str(resp.json().get("name") or loc))
    return {
        "status": "published",
        "mode": "direct_api",
        "platform": "google",
        "external_id": ",".join(external_ids),
        "message": f"Erfolgreich für {len(external_ids)} Google-Standort(e) veröffentlicht.",
    }


async def _publish_youtube_short(
    *,
    title: str,
    caption: str,
    media_bytes: bytes | None,
    media_mime: str,
    settings: Settings,
) -> dict[str, Any]:
    if not media_bytes or not media_mime.startswith("video/"):
        return {
            "status": "error",
            "platform": "youtube",
            "message": "Für YouTube Shorts wird eine Video-Datei (.mp4) benötigt.",
        }
    async with httpx.AsyncClient(timeout=180.0) as client:
        tok_resp = await client.post(
            "https://oauth2.googleapis.com/token",
            data={
                "client_id": settings.youtube_client_id.strip(),
                "client_secret": settings.youtube_client_secret.strip(),
                "refresh_token": settings.youtube_refresh_token.strip(),
                "grant_type": "refresh_token",
            },
        )
        tok_resp.raise_for_status()
        access_token = str(tok_resp.json()["access_token"])

        meta = {
            "snippet": {
                "title": (title or "Riesinger Apotheken Tipp")[:95],
                "description": caption[:4800],
                "categoryId": "26",
            },
            "status": {"privacyStatus": "unlisted"},
        }
        init_resp = await client.post(
            "https://www.googleapis.com/upload/youtube/v3/videos?uploadType=resumable&part=snippet,status",
            json=meta,
            headers={
                "Authorization": f"Bearer {access_token}",
                "X-Upload-Content-Type": media_mime,
                "X-Upload-Content-Length": str(len(media_bytes)),
            },
        )
        init_resp.raise_for_status()
        upload_url = init_resp.headers["Location"]
        up_resp = await client.put(
            upload_url,
            content=media_bytes,
            headers={"Content-Type": media_mime},
        )
        up_resp.raise_for_status()
        body = up_resp.json()
    return {
        "status": "published",
        "mode": "direct_api",
        "platform": "youtube",
        "external_id": str(body.get("id") or ""),
        "message": "Als YouTube Short hochgeladen (unlisted zur finalen Prüfung).",
    }


async def _publish_tiktok(
    *,
    title: str,
    media_bytes: bytes | None,
    media_mime: str,
    settings: Settings,
) -> dict[str, Any]:
    if not media_bytes or not media_mime.startswith("video/"):
        return {
            "status": "error",
            "platform": "tiktok",
            "message": "Für TikTok wird eine Video-Datei (.mp4) benötigt.",
        }
    token = settings.tiktok_access_token.strip()
    size = len(media_bytes)
    async with httpx.AsyncClient(timeout=180.0) as client:
        init_resp = await client.post(
            "https://open.tiktokapis.com/v2/post/publish/video/init/",
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json; charset=UTF-8"},
            json={
                "post_info": {
                    "title": (title or "Riesinger Apotheken Tipp")[:150],
                    "privacy_level": "SELF_ONLY",
                },
                "source_info": {
                    "source": "FILE_UPLOAD",
                    "video_size": size,
                    "chunk_size": size,
                    "total_chunk_count": 1,
                },
            },
        )
        init_resp.raise_for_status()
        data = init_resp.json().get("data") or {}
        upload_url = str(data.get("upload_url") or "")
        publish_id = str(data.get("publish_id") or "")
        if not upload_url:
            raise RuntimeError("TikTok API lieferte keine upload_url.")
        put_resp = await client.put(
            upload_url,
            content=media_bytes,
            headers={
                "Content-Type": media_mime,
                "Content-Range": f"bytes 0-{size - 1}/{size}",
            },
        )
        put_resp.raise_for_status()
    return {
        "status": "published",
        "mode": "direct_api",
        "platform": "tiktok",
        "external_id": publish_id,
        "message": "Zu TikTok hochgeladen (Privat/Entwurf zur finalen Freigabe).",
    }


async def publish_to_platform(
    platform: str,
    *,
    title: str,
    caption: str,
    media_bytes: bytes | None,
    media_filename: str,
    media_mime: str,
    article_url: str,
    nc_path: str,
    settings: Settings | None = None,
) -> dict[str, Any]:
    plat = (platform or "").strip().lower()
    if plat not in SUPPORTED_PLATFORMS:
        raise ValueError(f"Unbekannte Plattform '{platform}'. Erlaubt: {', '.join(SUPPORTED_PLATFORMS)}")

    cfg = settings or get_settings()
    status_map = get_platform_status(cfg)
    pstat = status_map[plat]

    if pstat["mode"] == "manual_only":
        return {
            "status": "not_configured",
            "mode": "manual_only",
            "platform": plat,
            "missing_env": pstat["missing_env"],
            "message": (
                f"Direkt-Upload für {plat} ist noch nicht verbunden "
                f"(fehlende ENV-Variablen: {', '.join(pstat['missing_env'])} "
                "oder SOCIAL_PUBLISH_WEBHOOK_URL). Du kannst das Medium herunterladen, "
                "manuell posten und hier als 'Manuell veröffentlicht' archivieren."
            ),
        }

    if pstat["mode"] == "webhook":
        return await _publish_via_webhook(
            plat,
            title=title,
            caption=caption,
            media_bytes=media_bytes,
            media_filename=media_filename,
            media_mime=media_mime,
            article_url=article_url,
            nc_path=nc_path,
            settings=cfg,
        )

    if plat == "facebook":
        return await _publish_facebook(
            caption=caption,
            media_bytes=media_bytes,
            media_filename=media_filename,
            media_mime=media_mime,
            article_url=article_url,
            settings=cfg,
        )
    if plat == "google":
        return await _publish_google_gbp(
            title=title,
            caption=caption,
            article_url=article_url,
            settings=cfg,
        )
    if plat == "youtube":
        return await _publish_youtube_short(
            title=title,
            caption=caption,
            media_bytes=media_bytes,
            media_mime=media_mime,
            settings=cfg,
        )
    if plat == "tiktok":
        return await _publish_tiktok(
            title=title,
            media_bytes=media_bytes,
            media_mime=media_mime,
            settings=cfg,
        )
    # Instagram Graph API requires a publicly reachable HTTPS image_url/video_url.
    return {
        "status": "not_configured",
        "mode": "direct_api",
        "platform": "instagram",
        "missing_env": ["SOCIAL_PUBLISH_WEBHOOK_URL (für öffentliche Medien-URL)"],
        "message": (
            "Instagram Graph API benötigt eine öffentlich erreichbare Medien-URL. "
            "Bitte nutze die n8n-Webhook-Brücke (SOCIAL_PUBLISH_WEBHOOK_URL) oder archiviere "
            "den Beitrag als manuell veröffentlicht."
        ),
    }
