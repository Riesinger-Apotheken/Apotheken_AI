from __future__ import annotations

import json
import logging
import re
from typing import Any

import httpx
from openai import AsyncOpenAI

from apotheken_ai.config import Settings, get_settings

logger = logging.getLogger(__name__)

THINK_RE = re.compile(r"<think>.*?</think>", flags=re.DOTALL | re.IGNORECASE)


def strip_thinking(text: str) -> str:
    return THINK_RE.sub("", text or "").strip()


def extract_json_block(text: str) -> Any:
    """Parse JSON from an LLM reply, stripping <think> tags and markdown fences."""
    cleaned = strip_thinking(text)
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        match = re.search(r"(\{.*\}|\[.*\])", cleaned, flags=re.DOTALL)
        if not match:
            raise
        return json.loads(match.group(1))


class ModelRouter:
    """Routes AI requests between local Lemonade Server (privacy-locked) and Gemini."""

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()
        self.lemonade_client = AsyncOpenAI(
            base_url=self.settings.lemonade_base_url,
            api_key=self.settings.lemonade_api_key,
            timeout=600.0,
            max_retries=0,
        )
        self.gemini_client: AsyncOpenAI | None = (
            AsyncOpenAI(
                base_url=self.settings.gemini_base_url,
                api_key=self.settings.gemini_api_key,
                timeout=180.0,
            )
            if self.settings.gemini_api_key
            else None
        )

    def resolve_route(self, privacy: str = "local_only", prefer_frontier: bool = False, fast: bool = False) -> tuple[str, str]:
        """Return (provider, model_id). Strictly enforces local_only privacy."""
        if privacy == "local_only":
            model = self.settings.lemonade_fast_model if fast else self.settings.lemonade_chat_model
            return ("lemonade", model)

        if privacy == "public_ok" and prefer_frontier and self.gemini_client is not None:
            return ("gemini", self.settings.gemini_model)

        model = self.settings.lemonade_fast_model if fast else self.settings.lemonade_chat_model
        return ("lemonade", model)

    async def ping_lemonade(self) -> dict[str, Any]:
        health_url = self.settings.lemonade_base_url.rstrip("/").removesuffix("/v1") + "/api/v1/health"
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(health_url)
            resp.raise_for_status()
            return resp.json()

    async def chat(
        self,
        messages: list[dict[str, Any]],
        privacy: str = "local_only",
        prefer_frontier: bool = False,
        fast: bool = False,
        temperature: float = 0.3,
        max_tokens: int = 4096,
        enable_thinking: bool = False,
    ) -> dict[str, Any]:
        provider, model = self.resolve_route(privacy=privacy, prefer_frontier=prefer_frontier, fast=fast)
        client = self.gemini_client if provider == "gemini" else self.lemonade_client

        try:
            kwargs: dict[str, Any] = {}
            if provider == "lemonade":
                kwargs["extra_body"] = {"chat_template_kwargs": {"enable_thinking": enable_thinking}}
            resp = await client.chat.completions.create(
                model=model,
                messages=messages,
                temperature=temperature,
                max_tokens=max_tokens,
                **kwargs,
            )
            raw_text = resp.choices[0].message.content or ""
            return {
                "provider": provider,
                "model": model,
                "raw_text": raw_text,
                "text": strip_thinking(raw_text),
            }
        except Exception as exc:
            if provider == "gemini":
                logger.warning("Gemini call failed (%s); falling back to local Lemonade Qwen.", exc)
                fallback_model = self.settings.lemonade_chat_model
                resp = await self.lemonade_client.chat.completions.create(
                    model=fallback_model,
                    messages=messages,
                    temperature=temperature,
                    max_tokens=max_tokens,
                    extra_body={"chat_template_kwargs": {"enable_thinking": enable_thinking}},
                )
                raw_text = resp.choices[0].message.content or ""
                return {
                    "provider": "lemonade-fallback",
                    "model": fallback_model,
                    "raw_text": raw_text,
                    "text": strip_thinking(raw_text),
                }
            raise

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
                logger.warning("Embedding batch failed (%s); retrying individually with shorter chunks", exc)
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
