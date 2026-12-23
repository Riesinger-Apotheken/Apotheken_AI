from __future__ import annotations

import base64
from typing import Any

import httpx

from apotheken_ai.config import Settings, get_settings


class MediaRendererClient:
    """HTTP client for the HyperFrames + FFmpeg Docker service running on pve-intern."""

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()

    @property
    def base_url(self) -> str:
        return (self.settings.media_renderer_url or "").strip().rstrip("/")

    @property
    def api_key(self) -> str:
        return (self.settings.media_renderer_api_key or "").strip()

    def is_configured(self) -> bool:
        return bool(self.base_url and self.api_key)

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.api_key}"}

    async def ping(self) -> dict[str, Any]:
        if not self.base_url:
            return {"status": "unconfigured"}
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.get(f"{self.base_url}/health")
            resp.raise_for_status()
            data = resp.json()
            return data if isinstance(data, dict) else {"status": "ok"}

    async def normalize_voice_sample(
        self,
        raw_bytes: bytes,
        filename: str,
        *,
        max_seconds: int = 22,
    ) -> str:
        if not self.is_configured():
            raise RuntimeError("MEDIA_RENDERER_URL / MEDIA_RENDERER_API_KEY not configured")
        payload = {
            "audio_b64": base64.b64encode(raw_bytes).decode("ascii"),
            "filename": filename,
            "max_seconds": max_seconds,
        }
        timeout = httpx.Timeout(90.0, connect=5.0)
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.post(
                f"{self.base_url}/render/audio-normalize",
                json=payload,
                headers=self._headers(),
            )
            resp.raise_for_status()
            data = resp.json()
        wav_b64 = str(data.get("wav_b64") or "").strip()
        if not wav_b64:
            raise RuntimeError("Media renderer returned empty wav_b64")
        return wav_b64

    async def render_hyperframes_short(
        self,
        *,
        title: str,
        scenes: list[dict[str, Any]],
        logo_bytes: bytes | None = None,
        bg_bytes: bytes | None = None,
        fps: int = 30,
    ) -> dict[str, Any]:
        if not self.is_configured():
            raise RuntimeError("MEDIA_RENDERER_URL / MEDIA_RENDERER_API_KEY not configured")
        payload: dict[str, Any] = {
            "title": title,
            "scenes": scenes,
            "logo_b64": base64.b64encode(logo_bytes).decode("ascii") if logo_bytes else "",
            "bg_b64": base64.b64encode(bg_bytes).decode("ascii") if bg_bytes else "",
            "fps": fps,
        }
        timeout = httpx.Timeout(300.0, connect=5.0)
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.post(
                f"{self.base_url}/render/hyperframes-short",
                json=payload,
                headers=self._headers(),
            )
            resp.raise_for_status()
            data = resp.json()
        return {
            "mp4_bytes": base64.b64decode(data["mp4_b64"]),
            "voiceover_bytes": base64.b64decode(data["voiceover_b64"]),
            "srt_text": str(data.get("srt_text") or ""),
            "ass_text": "",
            "duration_seconds": float(data.get("duration_seconds") or 0.0),
            "scene_durations": [float(x) for x in data.get("scene_durations") or []],
            "has_audio": bool(data.get("has_audio")),
            "renderer": str(data.get("renderer") or "hyperframes"),
            "hyperframes_error": str(data.get("hyperframes_error") or ""),
        }
