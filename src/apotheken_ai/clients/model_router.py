from __future__ import annotations

import json
import logging
import re
import time
from typing import Any

import httpx
from openai import AsyncOpenAI

from apotheken_ai.config import Settings, get_settings
from apotheken_ai.privacy import redact_accidental_pii

logger = logging.getLogger(__name__)

THINK_RE = re.compile(r"<think>.*?</think>", flags=re.DOTALL | re.IGNORECASE)
_GEMINI_COOLDOWN_UNTIL: dict[str, float] = {}


def strip_thinking(text: str) -> str:
    return THINK_RE.sub("", text or "").strip()


def extract_json_block(text: str) -> Any:
    """Parse the first valid JSON object/array from an LLM reply."""
    cleaned = strip_thinking(text)
    fence_match = re.search(r"```(?:json)?\s*(.*?)\s*```", cleaned, flags=re.DOTALL | re.IGNORECASE)
    if fence_match:
        cleaned = fence_match.group(1).strip()
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        decoder = json.JSONDecoder()
        for idx, ch in enumerate(cleaned):
            if ch in ("{", "["):
                try:
                    obj, _ = decoder.raw_decode(cleaned, idx)
                    return obj
                except json.JSONDecodeError:
                    continue
        raise


class ModelRouter:
    """Routes AI requests between local Lemonade Server (privacy-locked) and Gemini cascade."""

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()
        self.lemonade_client = AsyncOpenAI(
            base_url=self.settings.lemonade_base_url,
            api_key=self.settings.lemonade_api_key,
            timeout=600.0,
            max_retries=0,
        )
        self.gemini_key = (self.settings.gemini_api_key or "").strip().strip('"').strip("'")
        self.gemini_client: AsyncOpenAI | None = (
            AsyncOpenAI(
                base_url=self.settings.gemini_base_url,
                api_key=self.gemini_key,
                timeout=45.0,
                max_retries=0,
            )
            if self.gemini_key
            else None
        )

    def gemini_cascade(self) -> list[str]:
        candidates = [self.settings.gemini_model, *self.settings.gemini_fallback_models]
        seen: list[str] = []
        for m in candidates:
            if m and m not in seen:
                seen.append(m)
        return seen

    def resolve_route(
        self, privacy: str = "local_only", prefer_frontier: bool = False, fast: bool = False
    ) -> tuple[str, str]:
        """Return (provider, model_id). Strictly enforces local_only privacy."""
        if privacy == "local_only":
            model = self.settings.lemonade_fast_model if fast else self.settings.lemonade_chat_model
            return ("lemonade", model)

        if privacy == "public_ok" and prefer_frontier and self.gemini_client is not None:
            return ("gemini", self.settings.gemini_model)

        model = self.settings.lemonade_fast_model if fast else self.settings.lemonade_chat_model
        return ("lemonade", model)

    async def ping_lemonade(self) -> dict[str, Any]:
        health_url = (
            self.settings.lemonade_base_url.rstrip("/").removesuffix("/v1") + "/api/v1/health"
        )
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(health_url)
            resp.raise_for_status()
            return resp.json()

    async def _call_lemonade(
        self,
        model: str,
        messages: list[dict[str, Any]],
        temperature: float,
        max_tokens: int,
        enable_thinking: bool,
        provider_label: str = "lemonade",
    ) -> dict[str, Any]:
        resp = await self.lemonade_client.chat.completions.create(
            model=model,
            messages=messages,
            temperature=temperature,
            max_tokens=max_tokens,
            extra_body={"chat_template_kwargs": {"enable_thinking": enable_thinking}},
        )
        raw_text = resp.choices[0].message.content or ""
        return {
            "provider": provider_label,
            "model": model,
            "raw_text": raw_text,
            "text": strip_thinking(raw_text),
        }

    async def chat(
        self,
        messages: list[dict[str, Any]],
        privacy: str = "local_only",
        prefer_frontier: bool = False,
        fast: bool = False,
        temperature: float = 0.3,
        max_tokens: int = 4096,
        enable_thinking: bool = False,
        response_format_json: bool = False,
    ) -> dict[str, Any]:
        provider, model = self.resolve_route(
            privacy=privacy, prefer_frontier=prefer_frontier, fast=fast
        )

        if provider == "gemini" and self.gemini_client is not None:
            if privacy != "public_ok":
                raise PermissionError(f"Cloud Gemini call denied for privacy='{privacy}'")
            outbound_messages = [
                {**m, "content": redact_accidental_pii(m["content"])}
                if isinstance(m.get("content"), str)
                else m
                for m in messages
            ]
            last_err: Exception | None = None
            now = time.monotonic()
            active_models = [
                m for m in self.gemini_cascade() if _GEMINI_COOLDOWN_UNTIL.get(m, 0.0) <= now
            ] or self.gemini_cascade()
            for gem_model in active_models:
                try:
                    kwargs: dict[str, Any] = {}
                    if response_format_json:
                        kwargs["response_format"] = {"type": "json_object"}
                    resp = await self.gemini_client.chat.completions.create(
                        model=gem_model,
                        messages=outbound_messages,
                        temperature=temperature,
                        max_tokens=max_tokens,
                        **kwargs,
                    )
                    raw_text = resp.choices[0].message.content or ""
                    return {
                        "provider": "gemini",
                        "model": gem_model,
                        "raw_text": raw_text,
                        "text": strip_thinking(raw_text),
                    }
                except Exception as exc:
                    last_err = exc
                    _GEMINI_COOLDOWN_UNTIL[gem_model] = time.monotonic() + 600.0
                    logger.warning(
                        "Gemini model %s unavailable (%s); cooling down 10m and trying next in cascade.",
                        gem_model,
                        str(exc)[:180],
                    )
                    continue

            logger.warning(
                "All Gemini cascade models failed (%s); falling back to local Lemonade Qwen.",
                last_err,
            )
            return await self._call_lemonade(
                model=self.settings.lemonade_chat_model,
                messages=messages,
                temperature=temperature,
                max_tokens=max_tokens,
                enable_thinking=enable_thinking,
                provider_label="lemonade-fallback",
            )

        return await self._call_lemonade(
            model=model,
            messages=messages,
            temperature=temperature,
            max_tokens=max_tokens,
            enable_thinking=enable_thinking,
            provider_label="lemonade",
        )

    async def gemini_grounded_research(self, query: str, privacy: str = "local_only") -> dict[str, Any]:
        """Try native Gemini Google Search Grounding; blocked unless privacy=='public_ok'."""
        if privacy != "public_ok" or not self.gemini_key:
            return {"grounded": False, "model": "", "text": "", "sources": []}

        safe_query = redact_accidental_pii(query)
        async with httpx.AsyncClient(timeout=45.0) as client:
            for gem_model in self.gemini_cascade():
                url = (
                    f"https://generativelanguage.googleapis.com/v1beta/models/"
                    f"{gem_model}:generateContent?key={self.gemini_key}"
                )
                payload = {
                    "contents": [
                        {
                            "parts": [
                                {
                                    "text": (
                                        f"Recherchiere faktenbasiert und detailliert auf Deutsch für eine "
                                        f"Apotheken-Fortbildung (ABDA/BAK-Leitlinien, aktuelle Studien, "
                                        f"rechtliche Rahmenbedingungen in Deutschland):\n{safe_query}"
                                    )
                                }
                            ]
                        }
                    ],
                    "tools": [{"google_search": {}}],
                }
                try:
                    resp = await client.post(url, json=payload)
                    if resp.status_code != 200:
                        logger.info(
                            "Gemini grounded search on %s returned HTTP %s; skipping.",
                            gem_model,
                            resp.status_code,
                        )
                        continue
                    data = resp.json()
                    cand = (data.get("candidates") or [{}])[0]
                    parts = cand.get("content", {}).get("parts", [])
                    text = "\n".join(p.get("text", "") for p in parts if p.get("text")).strip()
                    chunks = cand.get("groundingMetadata", {}).get("groundingChunks", [])
                    sources = [
                        {
                            "title": ch.get("web", {}).get("title", ""),
                            "url": ch.get("web", {}).get("uri", ""),
                        }
                        for ch in chunks
                        if ch.get("web", {}).get("uri")
                    ]
                    if text:
                        return {
                            "grounded": True,
                            "model": gem_model,
                            "text": text,
                            "sources": sources,
                        }
                except Exception as exc:
                    logger.info("Grounded search exception on %s: %s", gem_model, exc)
                    continue

        return {"grounded": False, "model": "", "text": "", "sources": []}

    async def embed(self, texts: list[str], batch_size: int = 16) -> list[list[float]]:
        vectors: list[list[float]] = []
        for i in range(0, len(texts), batch_size):
            batch = [t[:1000] for t in texts[i : i + batch_size]]
            try:
                resp = await self.lemonade_client.embeddings.create(
                    model=self.settings.lemonade_embed_model,
                    input=batch,
                )
                for item in sorted(resp.data, key=lambda x: x.index):
                    vectors.append(item.embedding)
            except Exception as exc:
                logger.warning(
                    "Embedding batch failed (%s); retrying individually with shorter chunks", exc
                )
                for t in batch:
                    resp = await self.lemonade_client.embeddings.create(
                        model=self.settings.lemonade_embed_model,
                        input=[t[:550]],
                    )
                    vectors.append(resp.data[0].embedding)
        return vectors

    async def rerank(self, query: str, documents: list[str], top_n: int = 5) -> list[int]:
        """Return indices of top_n documents using Lemonade reranker, with fallback."""
        if not documents:
            return []
        rerank_url = self.settings.lemonade_base_url.rstrip("/") + "/rerank"
        try:
            async with httpx.AsyncClient(timeout=60.0) as client:
                resp = await client.post(
                    rerank_url,
                    headers={"Authorization": f"Bearer {self.settings.lemonade_api_key}"},
                    json={
                        "model": self.settings.lemonade_rerank_model,
                        "query": query,
                        "documents": documents,
                        "top_n": min(top_n, len(documents)),
                    },
                )
                if resp.status_code == 200:
                    data = resp.json()
                    results = data.get("results") or data.get("data") or []
                    indices = [int(r["index"]) for r in results if "index" in r]
                    if indices:
                        return indices[:top_n]
        except Exception as exc:
            logger.debug("Rerank fallback to vector order: %s", exc)
        return list(range(min(top_n, len(documents))))

    async def transcribe(self, audio_bytes: bytes, filename: str = "audio.mp3") -> str:
        resp = await self.lemonade_client.audio.transcriptions.create(
            model=self.settings.lemonade_whisper_model,
            file=(filename, audio_bytes),
            language="de",
        )
        return getattr(resp, "text", str(resp))
