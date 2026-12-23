from __future__ import annotations

import asyncio
import base64
import io
import json
import logging
import re
import time
import wave
from collections.abc import AsyncIterator
from typing import Any

import httpx
from openai import APITimeoutError, AsyncOpenAI

from apotheken_ai.config import Settings, get_settings
from apotheken_ai.privacy import redact_accidental_pii

logger = logging.getLogger(__name__)

THINK_RE = re.compile(r"<think>.*?</think>", flags=re.DOTALL | re.IGNORECASE)
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")
_URL_RE = re.compile(r"https?://\S+")
_GEMINI_COOLDOWN_UNTIL: dict[str, float] = {}


def normalize_german_tts_text(text: str) -> str:
    """Clean Markdown/URLs and expand common German pharmacy abbreviations for natural TTS."""
    s = (text or "").replace("\r\n", "\n")
    s = _MD_LINK_RE.sub(r"\1", s)
    s = _URL_RE.sub("", s)
    s = re.sub(r"[*_`#>~|]", "", s)
    replacements = [
        (r"\bz\.\s*B\.", "zum Beispiel"),
        (r"\bbzw\.", "beziehungsweise"),
        (r"\bca\.", "circa"),
        (r"\bu\.\s*a\.", "unter anderem"),
        (r"\bd\.\s*h\.", "das heißt"),
        (r"\bggf\.", "gegebenenfalls"),
        (r"\bincl\.|\binkl\.", "inklusive"),
        (r"\bmax\.", "maximal"),
        (r"\bmin\.", "mindestens"),
        (r"\bNr\.", "Nummer"),
        (r"\bI\.\s*E\.", "Internationale Einheiten"),
        (r"\beGK\b", "elektronische Gesundheitskarte"),
        (r"\bPZN\b", "Pharmazentralnummer"),
        (r"\bOTC\b", "rezeptfreie Arzneimittel"),
        (r"\bHV\b", "Handverkauf"),
        (r"\bFAQ\b", "häufige Fragen"),
        (r"µg", " Mikrogramm"),
        (r"μg", " Mikrogramm"),
        (r"\bmg\b", "Milligramm"),
        (r"\bml\b", "Milliliter"),
        (r"%", " Prozent"),
        (r"&", " und "),
    ]
    for pat, repl in replacements:
        s = re.sub(pat, repl, s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def strip_thinking(text: str) -> str:
    return THINK_RE.sub("", text or "").strip()


def _decode_json_or_raw(text: str) -> Any:
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        decoder = json.JSONDecoder()
        for idx, ch in enumerate(text):
            if ch in ("{", "["):
                try:
                    obj, _ = decoder.raw_decode(text, idx)
                    return obj
                except json.JSONDecodeError:
                    continue
        raise


def extract_json_block(text: str) -> Any:
    """Parse JSON from an LLM reply without breaking on Markdown fences inside string values."""
    cleaned = strip_thinking(text)
    try:
        return _decode_json_or_raw(cleaned)
    except json.JSONDecodeError:
        fence_match = re.search(r"```(?:json)?\s*(.*)\s*```", cleaned, flags=re.DOTALL | re.IGNORECASE)
        if fence_match:
            inner = fence_match.group(1).strip()
            return _decode_json_or_raw(inner)
        raise


def _should_cooldown_gemini_error(exc: Exception) -> bool:
    """Cool down Gemini model on quota/billing/unavailability/missing-model errors (403/404/429/503/529)."""
    if isinstance(exc, (httpx.TimeoutException, APITimeoutError, TimeoutError)):
        return False
    status_code = getattr(exc, "status_code", None)
    if status_code is not None:
        return int(status_code) in (403, 404, 429, 503, 529)
    msg = str(exc).upper()
    return any(
        tok in msg
        for tok in ("429", "503", "404", "403", "RESOURCE_EXHAUSTED", "BILLING", "PERMISSION_DENIED")
    )


class ModelRouter:
    """Pooled router between local Lemonade Server (privacy-locked) and Gemini cascade."""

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
                timeout=self.settings.gemini_timeout_seconds,
                max_retries=0,
            )
            if self.gemini_key
            else None
        )
        self._http: httpx.AsyncClient | None = None
        self._local_sem = asyncio.Semaphore(max(1, int(self.settings.local_llm_concurrency)))
        self._cloud_sem = asyncio.Semaphore(max(1, int(self.settings.cloud_llm_concurrency)))

    def _get_http(self) -> httpx.AsyncClient:
        if self._http is None or self._http.is_closed:
            self._http = httpx.AsyncClient(
                timeout=60.0,
                limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
            )
        return self._http

    async def aclose(self) -> None:
        if self._http is not None and not self._http.is_closed:
            await self._http.aclose()
            self._http = None
        await self.lemonade_client.close()
        if self.gemini_client is not None:
            await self.gemini_client.close()

    def gemini_cascade(self) -> list[str]:
        candidates = [self.settings.gemini_model, *self.settings.gemini_fallback_models]
        seen: list[str] = []
        for m in candidates:
            if m and m not in seen:
                seen.append(m)
        return seen

    def gemini_status(self) -> dict[str, Any]:
        """Return compact readiness summary of prepared Google Gemini text & media models."""
        now = time.monotonic()
        cooling = sorted(m for m, until in _GEMINI_COOLDOWN_UNTIL.items() if until > now)
        return {
            "configured": bool(self.gemini_key),
            "text_model": self.settings.gemini_model,
            "image_model": self.settings.gemini_image_model,
            "tts_model": self.settings.gemini_tts_model,
            "veo_model": self.settings.gemini_veo_model,
            "articles_enabled": bool(self.settings.gemini_articles_enabled),
            "content_studio_enabled": bool(self.settings.gemini_content_studio_enabled),
            "ai_visuals_enabled": bool(self.settings.gemini_enable_ai_visuals),
            "cloud_tts_enabled": bool(self.settings.gemini_enable_cloud_tts),
            "veo_broll_enabled": bool(self.settings.gemini_enable_veo_broll),
            "models_on_cooldown": cooling,
        }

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
        client = self._get_http()
        resp = await client.get(health_url, timeout=10.0)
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
        tools: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        kwargs: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "extra_body": {"chat_template_kwargs": {"enable_thinking": enable_thinking}},
        }
        if tools:
            kwargs["tools"] = tools
            kwargs["tool_choice"] = "auto"

        async with self._local_sem:
            resp = await self.lemonade_client.chat.completions.create(**kwargs)
        msg = resp.choices[0].message
        raw_text = msg.content or ""
        tool_calls = [
            {
                "id": tc.id,
                "name": tc.function.name,
                "arguments": tc.function.arguments or "{}",
            }
            for tc in (getattr(msg, "tool_calls", None) or [])
        ]
        return {
            "provider": provider_label,
            "model": model,
            "raw_text": raw_text,
            "text": strip_thinking(raw_text),
            "tool_calls": tool_calls,
        }

    async def _call_gemini(
        self,
        messages: list[dict[str, Any]],
        privacy: str,
        temperature: float,
        max_tokens: int,
        response_format_json: bool = False,
        tools: list[dict[str, Any]] | None = None,
    ) -> tuple[dict[str, Any] | None, Exception | None]:
        if privacy != "public_ok":
            raise PermissionError(f"Cloud Gemini call denied for privacy='{privacy}'")
        assert self.gemini_client is not None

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
                if tools:
                    kwargs["tools"] = tools
                    kwargs["tool_choice"] = "auto"

                async with self._cloud_sem:
                    resp = await self.gemini_client.chat.completions.create(
                        model=gem_model,
                        messages=outbound_messages,
                        temperature=temperature,
                        max_tokens=max_tokens,
                        **kwargs,
                    )
                msg = resp.choices[0].message
                raw_text = msg.content or ""
                tool_calls = [
                    {
                        "id": tc.id,
                        "name": tc.function.name,
                        "arguments": tc.function.arguments or "{}",
                    }
                    for tc in (getattr(msg, "tool_calls", None) or [])
                ]
                return (
                    {
                        "provider": "gemini",
                        "model": gem_model,
                        "raw_text": raw_text,
                        "text": strip_thinking(raw_text),
                        "tool_calls": tool_calls,
                    },
                    None,
                )
            except Exception as exc:
                last_err = exc
                if _should_cooldown_gemini_error(exc):
                    _GEMINI_COOLDOWN_UNTIL[gem_model] = time.monotonic() + 600.0
                    logger.warning(
                        "Gemini model %s unavailable (%s); cooling down 10m and trying next in cascade.",
                        gem_model,
                        str(exc)[:180],
                    )
                else:
                    logger.warning(
                        "Gemini model %s transient/request error (%s); trying next without cooldown.",
                        gem_model,
                        str(exc)[:180],
                    )
                continue

        return None, last_err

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
            result, last_err = await self._call_gemini(
                messages=messages,
                privacy=privacy,
                temperature=temperature,
                max_tokens=max_tokens,
                response_format_json=response_format_json,
            )
            if result is not None:
                return result

            logger.warning(
                "All Gemini cascade models failed (%s); falling back to local Lemonade Qwen.",
                last_err,
            )
            fallback_model = self.settings.lemonade_fast_model if fast else self.settings.lemonade_chat_model
            return await self._call_lemonade(
                model=fallback_model,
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

    async def chat_with_tools(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        privacy: str = "local_only",
        prefer_frontier: bool = False,
        fast: bool = False,
        temperature: float = 0.2,
        max_tokens: int = 2048,
        enable_thinking: bool = False,
    ) -> dict[str, Any]:
        """Run a single OpenAI-compatible tool-calling completion respecting privacy routing."""
        provider, model = self.resolve_route(
            privacy=privacy, prefer_frontier=prefer_frontier, fast=fast
        )
        if provider == "gemini" and self.gemini_client is not None:
            result, last_err = await self._call_gemini(
                messages=messages,
                privacy=privacy,
                temperature=temperature,
                max_tokens=max_tokens,
                tools=tools or None,
            )
            if result is not None:
                return result
            logger.warning("Gemini tool chat failed (%s); falling back to Lemonade.", last_err)
            fallback_model = self.settings.lemonade_fast_model if fast else self.settings.lemonade_chat_model
            return await self._call_lemonade(
                model=fallback_model,
                messages=messages,
                temperature=temperature,
                max_tokens=max_tokens,
                enable_thinking=enable_thinking,
                provider_label="lemonade-fallback",
                tools=tools or None,
            )

        return await self._call_lemonade(
            model=model,
            messages=messages,
            temperature=temperature,
            max_tokens=max_tokens,
            enable_thinking=enable_thinking,
            provider_label="lemonade",
            tools=tools or None,
        )

    async def stream_lemonade_chat(
        self,
        *,
        messages: list[dict[str, Any]],
        privacy: str = "local_only",
        fast: bool = False,
        temperature: float = 0.25,
        max_tokens: int = 1600,
        enable_thinking: bool = True,
    ) -> AsyncIterator[dict[str, Any]]:
        """Stream thinking and answer tokens strictly from local Lemonade Server."""
        if privacy != "local_only":
            raise PermissionError(f"stream_lemonade_chat requires privacy='local_only', got {privacy!r}")
        _, model = self.resolve_route(privacy="local_only", fast=fast)
        thinking_parts: list[str] = []
        content_parts: list[str] = []
        in_think_tag = False
        tag_buf = ""

        async with self._local_sem:
            stream = await self.lemonade_client.chat.completions.create(
                model=model,
                messages=messages,
                temperature=temperature,
                max_tokens=max_tokens,
                stream=True,
                extra_body={"chat_template_kwargs": {"enable_thinking": enable_thinking}},
            )
            async for chunk in stream:
                choices = getattr(chunk, "choices", None) or []
                if not choices:
                    continue
                delta = choices[0].delta
                extra = getattr(delta, "model_extra", None) or {}
                rc = (
                    getattr(delta, "reasoning_content", None)
                    or getattr(delta, "reasoning", None)
                    or extra.get("reasoning_content")
                    or extra.get("reasoning")
                    or ""
                )
                if rc:
                    thinking_parts.append(rc)
                    yield {"type": "thinking", "delta": rc}

                ct = getattr(delta, "content", None) or ""
                if not ct:
                    continue

                # Handle inline <think>...</think> tags if a model emits them inside content
                tag_buf += ct
                while tag_buf:
                    if in_think_tag:
                        end_idx = tag_buf.find("</think>")
                        if end_idx != -1:
                            t_piece = tag_buf[:end_idx]
                            if t_piece:
                                thinking_parts.append(t_piece)
                                yield {"type": "thinking", "delta": t_piece}
                            tag_buf = tag_buf[end_idx + 8 :]
                            in_think_tag = False
                        elif tag_buf.endswith(("<", "</", "</t", "</th", "</thi", "</thin", "</think")):
                            break
                        else:
                            thinking_parts.append(tag_buf)
                            yield {"type": "thinking", "delta": tag_buf}
                            tag_buf = ""
                    else:
                        start_idx = tag_buf.find("<think>")
                        if start_idx != -1:
                            c_piece = tag_buf[:start_idx]
                            if c_piece:
                                content_parts.append(c_piece)
                                yield {"type": "token", "delta": c_piece}
                            tag_buf = tag_buf[start_idx + 7 :]
                            in_think_tag = True
                        elif tag_buf.endswith(("<", "<t", "<th", "<thi", "<thin", "<think")):
                            break
                        else:
                            content_parts.append(tag_buf)
                            yield {"type": "token", "delta": tag_buf}
                            tag_buf = ""

        if tag_buf:
            if in_think_tag:
                thinking_parts.append(tag_buf)
                yield {"type": "thinking", "delta": tag_buf}
            else:
                content_parts.append(tag_buf)
                yield {"type": "token", "delta": tag_buf}

        yield {
            "type": "done",
            "text": "".join(content_parts).strip(),
            "thinking": "".join(thinking_parts).strip(),
            "model": model,
        }

    async def gemini_grounded_research(self, query: str, privacy: str = "local_only") -> dict[str, Any]:
        """Try native Gemini Google Search Grounding; blocked unless privacy=='public_ok'."""
        if privacy != "public_ok" or not self.gemini_key:
            return {"grounded": False, "model": "", "text": "", "sources": []}

    async def generate_gemini_image(
        self,
        prompt: str,
        *,
        aspect_ratio: str = "9:16",
        privacy: str = "public_ok",
    ) -> tuple[bytes, str]:
        """Generate an editorial image via paid Gemini native image models (strictly public_ok)."""
        if privacy != "public_ok":
            raise PermissionError(f"Cloud Gemini image call denied for privacy='{privacy}'")
        if not self.gemini_key:
            raise RuntimeError("GEMINI_API_KEY is not configured")

        safe_prompt = redact_accidental_pii(prompt)
        candidates = list(
            dict.fromkeys([self.settings.gemini_image_model, *self.settings.gemini_image_fallback_models])
        )
        now = time.monotonic()
        active_models = [m for m in candidates if m and _GEMINI_COOLDOWN_UNTIL.get(m, 0.0) <= now] or [
            m for m in candidates if m
        ]
        headers = {"x-goog-api-key": self.gemini_key, "Content-Type": "application/json"}
        client = self._get_http()
        last_err: Exception | None = None

        for gem_model in active_models:
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{gem_model}:generateContent"
            for include_cfg in (True, False):
                gen_cfg: dict[str, Any] = {"responseModalities": ["IMAGE"]}
                if include_cfg and aspect_ratio:
                    gen_cfg["imageConfig"] = {"aspectRatio": aspect_ratio}
                payload = {"contents": [{"parts": [{"text": safe_prompt}]}], "generationConfig": gen_cfg}
                try:
                    async with self._cloud_sem:
                        resp = await client.post(url, json=payload, headers=headers, timeout=90.0)
                    if resp.status_code == 400 and include_cfg:
                        continue
                    if resp.status_code != 200:
                        msg = resp.text[:240]
                        if resp.status_code in (403, 404, 429, 503, 529) or "BILLING" in msg.upper():
                            _GEMINI_COOLDOWN_UNTIL[gem_model] = time.monotonic() + 600.0
                        last_err = RuntimeError(f"Gemini image {gem_model} HTTP {resp.status_code}: {msg}")
                        logger.warning("%s", last_err)
                        break
                    data = resp.json()
                    for cand in data.get("candidates") or []:
                        for part in cand.get("content", {}).get("parts") or []:
                            inline = part.get("inlineData") or part.get("inline_data")
                            if isinstance(inline, dict) and inline.get("data"):
                                return base64.b64decode(inline["data"]), gem_model
                    last_err = RuntimeError(f"Gemini image {gem_model} returned no inlineData image")
                    break
                except Exception as exc:
                    last_err = exc
                    if _should_cooldown_gemini_error(exc):
                        _GEMINI_COOLDOWN_UNTIL[gem_model] = time.monotonic() + 600.0
                    logger.warning("Gemini image %s failed: %s", gem_model, str(exc)[:180])
                    break
        raise RuntimeError(f"All Gemini image models failed: {last_err}")

    async def generate_gemini_tts_wav(
        self,
        text: str,
        *,
        voice_name: str = "",
        privacy: str = "public_ok",
    ) -> tuple[bytes, str]:
        """Synthesize natural German speech via Gemini Cloud TTS and always return a valid RIFF WAV."""
        if privacy != "public_ok":
            raise PermissionError(f"Cloud Gemini TTS call denied for privacy='{privacy}'")
        if not self.gemini_key:
            raise RuntimeError("GEMINI_API_KEY is not configured")

        clean_text = normalize_german_tts_text(redact_accidental_pii(text))
        if not clean_text:
            raise ValueError("TTS input text is empty after normalization.")

        candidates = list(
            dict.fromkeys([self.settings.gemini_tts_model, *self.settings.gemini_tts_fallback_models])
        )
        now = time.monotonic()
        active_models = [m for m in candidates if m and _GEMINI_COOLDOWN_UNTIL.get(m, 0.0) <= now] or [
            m for m in candidates if m
        ]
        chosen_voice = (voice_name or self.settings.gemini_tts_voice or "Charon").strip()
        headers = {"x-goog-api-key": self.gemini_key, "Content-Type": "application/json"}
        client = self._get_http()
        last_err: Exception | None = None

        for gem_model in active_models:
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{gem_model}:generateContent"
            payload = {
                "contents": [{"parts": [{"text": clean_text}]}],
                "generationConfig": {
                    "responseModalities": ["AUDIO"],
                    "speechConfig": {
                        "voiceConfig": {"prebuiltVoiceConfig": {"voiceName": chosen_voice}}
                    },
                },
            }
            try:
                async with self._cloud_sem:
                    resp = await client.post(url, json=payload, headers=headers, timeout=90.0)
                if resp.status_code != 200:
                    msg = resp.text[:240]
                    if resp.status_code in (403, 404, 429, 503, 529) or "BILLING" in msg.upper():
                        _GEMINI_COOLDOWN_UNTIL[gem_model] = time.monotonic() + 600.0
                    last_err = RuntimeError(f"Gemini TTS {gem_model} HTTP {resp.status_code}: {msg}")
                    logger.warning("%s", last_err)
                    continue
                data = resp.json()
                for cand in data.get("candidates") or []:
                    for part in cand.get("content", {}).get("parts") or []:
                        inline = part.get("inlineData") or part.get("inline_data")
                        if isinstance(inline, dict) and inline.get("data"):
                            raw_audio = base64.b64decode(inline["data"])
                            if not raw_audio.startswith(b"RIFF"):
                                buf = io.BytesIO()
                                with wave.open(buf, "wb") as wf:
                                    wf.setnchannels(1)
                                    wf.setsampwidth(2)
                                    wf.setframerate(24000)
                                    wf.writeframes(raw_audio)
                                raw_audio = buf.getvalue()
                            return raw_audio, gem_model
                last_err = RuntimeError(f"Gemini TTS {gem_model} returned no inlineData audio")
            except Exception as exc:
                last_err = exc
                if _should_cooldown_gemini_error(exc):
                    _GEMINI_COOLDOWN_UNTIL[gem_model] = time.monotonic() + 600.0
                logger.warning("Gemini TTS %s failed: %s", gem_model, str(exc)[:180])
        raise RuntimeError(f"All Gemini TTS models failed: {last_err}")

    async def generate_veo_video_clip(
        self,
        prompt: str,
        *,
        aspect_ratio: str = "9:16",
        duration_seconds: int = 8,
        privacy: str = "public_ok",
        poll_interval_seconds: float = 8.0,
        poll_timeout_seconds: float = 240.0,
    ) -> tuple[bytes, str]:
        """Generate a vertical B-Roll clip via Google Veo predictLongRunning LRO (opt-in, public_ok)."""
        if privacy != "public_ok":
            raise PermissionError(f"Cloud Veo video call denied for privacy='{privacy}'")
        if not self.gemini_key:
            raise RuntimeError("GEMINI_API_KEY is not configured")

        safe_prompt = redact_accidental_pii(prompt)
        candidates = list(
            dict.fromkeys([self.settings.gemini_veo_model, *self.settings.gemini_veo_fallback_models])
        )
        now = time.monotonic()
        active_models = [m for m in candidates if m and _GEMINI_COOLDOWN_UNTIL.get(m, 0.0) <= now] or [
            m for m in candidates if m
        ]
        headers = {"x-goog-api-key": self.gemini_key, "Content-Type": "application/json"}
        client = self._get_http()
        last_err: Exception | None = None

        for veo_model in active_models:
            start_url = f"https://generativelanguage.googleapis.com/v1beta/models/{veo_model}:predictLongRunning"
            payload = {
                "instances": [{"prompt": safe_prompt}],
                "parameters": {
                    "aspectRatio": aspect_ratio,
                    "durationSeconds": duration_seconds,
                    "sampleCount": 1,
                },
            }
            try:
                async with self._cloud_sem:
                    resp = await client.post(start_url, json=payload, headers=headers, timeout=60.0)
                if resp.status_code != 200:
                    msg = resp.text[:240]
                    if resp.status_code in (403, 404, 429, 503, 529) or "BILLING" in msg.upper():
                        _GEMINI_COOLDOWN_UNTIL[veo_model] = time.monotonic() + 600.0
                    last_err = RuntimeError(f"Veo {veo_model} HTTP {resp.status_code}: {msg}")
                    logger.warning("%s", last_err)
                    continue
                op_name = str(resp.json().get("name") or "").strip().lstrip("/")
                if not op_name:
                    last_err = RuntimeError(f"Veo {veo_model} returned no operation name")
                    continue

                poll_url = f"https://generativelanguage.googleapis.com/v1beta/{op_name}"
                deadline = time.monotonic() + poll_timeout_seconds
                while time.monotonic() < deadline:
                    poll_resp = await client.get(poll_url, headers={"x-goog-api-key": self.gemini_key}, timeout=30.0)
                    poll_resp.raise_for_status()
                    pdata = poll_resp.json()
                    if pdata.get("done"):
                        if pdata.get("error"):
                            raise RuntimeError(f"Veo LRO error: {pdata['error']}")
                        samples = (
                            pdata.get("response", {})
                            .get("generateVideoResponse", {})
                            .get("generatedSamples")
                            or []
                        )
                        if not samples:
                            raise RuntimeError(f"Veo {veo_model} returned no generatedSamples")
                        vid = samples[0].get("video") or {}
                        if vid.get("bytesBase64Encoded"):
                            return base64.b64decode(vid["bytesBase64Encoded"]), veo_model
                        if vid.get("uri"):
                            dl = await client.get(
                                str(vid["uri"]),
                                headers={"x-goog-api-key": self.gemini_key},
                                follow_redirects=True,
                                timeout=120.0,
                            )
                            dl.raise_for_status()
                            return dl.content, veo_model
                        raise RuntimeError(f"Veo {veo_model} sample missing uri/bytesBase64Encoded")
                    await asyncio.sleep(poll_interval_seconds)
                raise TimeoutError(f"Veo {veo_model} LRO timed out after {poll_timeout_seconds}s")
            except Exception as exc:
                last_err = exc
                if _should_cooldown_gemini_error(exc):
                    _GEMINI_COOLDOWN_UNTIL[veo_model] = time.monotonic() + 600.0
                logger.warning("Veo %s failed: %s", veo_model, str(exc)[:180])
        raise RuntimeError(f"All Veo video models failed: {last_err}")

        safe_query = redact_accidental_pii(query)
        client = self._get_http()
        for gem_model in self.gemini_cascade():
            url = (
                f"https://generativelanguage.googleapis.com/v1beta/models/"
                f"{gem_model}:generateContent"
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
            headers = {
                "x-goog-api-key": self.gemini_key,
                "Content-Type": "application/json",
            }
            try:
                async with self._cloud_sem:
                    resp = await client.post(url, json=payload, headers=headers, timeout=60.0)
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

    async def generate_gemini_image(
        self,
        prompt: str,
        *,
        aspect_ratio: str = "9:16",
        privacy: str = "public_ok",
    ) -> tuple[bytes, str]:
        """Generate an editorial image via paid Gemini native image models (strictly public_ok)."""
        if privacy != "public_ok":
            raise PermissionError(f"Cloud Gemini image call denied for privacy='{privacy}'")
        if not self.gemini_key:
            raise RuntimeError("GEMINI_API_KEY is not configured")

        safe_prompt = redact_accidental_pii(prompt)
        candidates = list(
            dict.fromkeys([self.settings.gemini_image_model, *self.settings.gemini_image_fallback_models])
        )
        now = time.monotonic()
        active_models = [m for m in candidates if m and _GEMINI_COOLDOWN_UNTIL.get(m, 0.0) <= now] or [
            m for m in candidates if m
        ]
        headers = {"x-goog-api-key": self.gemini_key, "Content-Type": "application/json"}
        client = self._get_http()
        last_err: Exception | None = None

        for gem_model in active_models:
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{gem_model}:generateContent"
            for include_cfg in (True, False):
                gen_cfg: dict[str, Any] = {"responseModalities": ["IMAGE"]}
                if include_cfg and aspect_ratio:
                    gen_cfg["imageConfig"] = {"aspectRatio": aspect_ratio}
                payload = {"contents": [{"parts": [{"text": safe_prompt}]}], "generationConfig": gen_cfg}
                try:
                    async with self._cloud_sem:
                        resp = await client.post(url, json=payload, headers=headers, timeout=90.0)
                    if resp.status_code == 400 and include_cfg:
                        continue
                    if resp.status_code != 200:
                        msg = resp.text[:240]
                        if resp.status_code in (403, 404, 429, 503, 529) or "BILLING" in msg.upper():
                            _GEMINI_COOLDOWN_UNTIL[gem_model] = time.monotonic() + 600.0
                        last_err = RuntimeError(f"Gemini image {gem_model} HTTP {resp.status_code}: {msg}")
                        logger.warning("%s", last_err)
                        break
                    data = resp.json()
                    for cand in data.get("candidates") or []:
                        for part in cand.get("content", {}).get("parts") or []:
                            inline = part.get("inlineData") or part.get("inline_data")
                            if isinstance(inline, dict) and inline.get("data"):
                                return base64.b64decode(inline["data"]), gem_model
                    last_err = RuntimeError(f"Gemini image {gem_model} returned no inlineData image")
                    break
                except Exception as exc:
                    last_err = exc
                    if _should_cooldown_gemini_error(exc):
                        _GEMINI_COOLDOWN_UNTIL[gem_model] = time.monotonic() + 600.0
                    logger.warning("Gemini image %s failed: %s", gem_model, str(exc)[:180])
                    break
        raise RuntimeError(f"All Gemini image models failed: {last_err}")

    async def generate_gemini_tts_wav(
        self,
        text: str,
        *,
        voice_name: str = "",
        privacy: str = "public_ok",
    ) -> tuple[bytes, str]:
        """Synthesize natural German speech via Gemini Cloud TTS and always return a valid RIFF WAV."""
        if privacy != "public_ok":
            raise PermissionError(f"Cloud Gemini TTS call denied for privacy='{privacy}'")
        if not self.gemini_key:
            raise RuntimeError("GEMINI_API_KEY is not configured")

        clean_text = normalize_german_tts_text(redact_accidental_pii(text))
        if not clean_text:
            raise ValueError("TTS input text is empty after normalization.")

        candidates = list(
            dict.fromkeys([self.settings.gemini_tts_model, *self.settings.gemini_tts_fallback_models])
        )
        now = time.monotonic()
        active_models = [m for m in candidates if m and _GEMINI_COOLDOWN_UNTIL.get(m, 0.0) <= now] or [
            m for m in candidates if m
        ]
        chosen_voice = (voice_name or self.settings.gemini_tts_voice or "Charon").strip()
        headers = {"x-goog-api-key": self.gemini_key, "Content-Type": "application/json"}
        client = self._get_http()
        last_err: Exception | None = None

        for gem_model in active_models:
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{gem_model}:generateContent"
            payload = {
                "contents": [{"parts": [{"text": clean_text}]}],
                "generationConfig": {
                    "responseModalities": ["AUDIO"],
                    "speechConfig": {
                        "voiceConfig": {"prebuiltVoiceConfig": {"voiceName": chosen_voice}}
                    },
                },
            }
            try:
                async with self._cloud_sem:
                    resp = await client.post(url, json=payload, headers=headers, timeout=90.0)
                if resp.status_code != 200:
                    msg = resp.text[:240]
                    if resp.status_code in (403, 404, 429, 503, 529) or "BILLING" in msg.upper():
                        _GEMINI_COOLDOWN_UNTIL[gem_model] = time.monotonic() + 600.0
                    last_err = RuntimeError(f"Gemini TTS {gem_model} HTTP {resp.status_code}: {msg}")
                    logger.warning("%s", last_err)
                    continue
                data = resp.json()
                for cand in data.get("candidates") or []:
                    for part in cand.get("content", {}).get("parts") or []:
                        inline = part.get("inlineData") or part.get("inline_data")
                        if isinstance(inline, dict) and inline.get("data"):
                            raw_audio = base64.b64decode(inline["data"])
                            if not raw_audio.startswith(b"RIFF"):
                                buf = io.BytesIO()
                                with wave.open(buf, "wb") as wf:
                                    wf.setnchannels(1)
                                    wf.setsampwidth(2)
                                    wf.setframerate(24000)
                                    wf.writeframes(raw_audio)
                                raw_audio = buf.getvalue()
                            return raw_audio, gem_model
                last_err = RuntimeError(f"Gemini TTS {gem_model} returned no inlineData audio")
            except Exception as exc:
                last_err = exc
                if _should_cooldown_gemini_error(exc):
                    _GEMINI_COOLDOWN_UNTIL[gem_model] = time.monotonic() + 600.0
                logger.warning("Gemini TTS %s failed: %s", gem_model, str(exc)[:180])
        raise RuntimeError(f"All Gemini TTS models failed: {last_err}")

    async def generate_veo_video_clip(
        self,
        prompt: str,
        *,
        aspect_ratio: str = "9:16",
        duration_seconds: int = 8,
        privacy: str = "public_ok",
        poll_interval_seconds: float = 8.0,
        poll_timeout_seconds: float = 240.0,
    ) -> tuple[bytes, str]:
        """Generate a vertical B-Roll clip via Google Veo predictLongRunning LRO (opt-in, public_ok)."""
        if privacy != "public_ok":
            raise PermissionError(f"Cloud Veo video call denied for privacy='{privacy}'")
        if not self.gemini_key:
            raise RuntimeError("GEMINI_API_KEY is not configured")

        safe_prompt = redact_accidental_pii(prompt)
        candidates = list(
            dict.fromkeys([self.settings.gemini_veo_model, *self.settings.gemini_veo_fallback_models])
        )
        now = time.monotonic()
        active_models = [m for m in candidates if m and _GEMINI_COOLDOWN_UNTIL.get(m, 0.0) <= now] or [
            m for m in candidates if m
        ]
        headers = {"x-goog-api-key": self.gemini_key, "Content-Type": "application/json"}
        client = self._get_http()
        last_err: Exception | None = None

        for veo_model in active_models:
            start_url = f"https://generativelanguage.googleapis.com/v1beta/models/{veo_model}:predictLongRunning"
            payload = {
                "instances": [{"prompt": safe_prompt}],
                "parameters": {
                    "aspectRatio": aspect_ratio,
                    "durationSeconds": duration_seconds,
                    "sampleCount": 1,
                },
            }
            try:
                async with self._cloud_sem:
                    resp = await client.post(start_url, json=payload, headers=headers, timeout=60.0)
                if resp.status_code != 200:
                    msg = resp.text[:240]
                    if resp.status_code in (403, 404, 429, 503, 529) or "BILLING" in msg.upper():
                        _GEMINI_COOLDOWN_UNTIL[veo_model] = time.monotonic() + 600.0
                    last_err = RuntimeError(f"Veo {veo_model} HTTP {resp.status_code}: {msg}")
                    logger.warning("%s", last_err)
                    continue
                op_name = str(resp.json().get("name") or "").strip().lstrip("/")
                if not op_name:
                    last_err = RuntimeError(f"Veo {veo_model} returned no operation name")
                    continue

                poll_url = f"https://generativelanguage.googleapis.com/v1beta/{op_name}"
                deadline = time.monotonic() + poll_timeout_seconds
                while time.monotonic() < deadline:
                    poll_resp = await client.get(poll_url, headers={"x-goog-api-key": self.gemini_key}, timeout=30.0)
                    poll_resp.raise_for_status()
                    pdata = poll_resp.json()
                    if pdata.get("done"):
                        if pdata.get("error"):
                            raise RuntimeError(f"Veo LRO error: {pdata['error']}")
                        samples = (
                            pdata.get("response", {})
                            .get("generateVideoResponse", {})
                            .get("generatedSamples")
                            or []
                        )
                        if not samples:
                            raise RuntimeError(f"Veo {veo_model} returned no generatedSamples")
                        vid = samples[0].get("video") or {}
                        if vid.get("bytesBase64Encoded"):
                            return base64.b64decode(vid["bytesBase64Encoded"]), veo_model
                        if vid.get("uri"):
                            dl = await client.get(
                                str(vid["uri"]),
                                headers={"x-goog-api-key": self.gemini_key},
                                follow_redirects=True,
                                timeout=120.0,
                            )
                            dl.raise_for_status()
                            return dl.content, veo_model
                        raise RuntimeError(f"Veo {veo_model} sample missing uri/bytesBase64Encoded")
                    await asyncio.sleep(poll_interval_seconds)
                raise TimeoutError(f"Veo {veo_model} LRO timed out after {poll_timeout_seconds}s")
            except Exception as exc:
                last_err = exc
                if _should_cooldown_gemini_error(exc):
                    _GEMINI_COOLDOWN_UNTIL[veo_model] = time.monotonic() + 600.0
                logger.warning("Veo %s failed: %s", veo_model, str(exc)[:180])
        raise RuntimeError(f"All Veo video models failed: {last_err}")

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

    async def rerank_with_scores(
        self, query: str, documents: list[str], top_n: int = 5
    ) -> list[tuple[int, float | None]]:
        """Return [(index, relevance_logit)] from Lemonade BGE reranker, falling back to vector order."""
        if not documents:
            return []
        rerank_url = self.settings.lemonade_base_url.rstrip("/") + "/rerank"
        client = self._get_http()
        try:
            resp = await client.post(
                rerank_url,
                headers={"Authorization": f"Bearer {self.settings.lemonade_api_key}"},
                json={
                    "model": self.settings.lemonade_rerank_model,
                    "query": query,
                    "documents": documents,
                    "top_n": min(top_n, len(documents)),
                },
                timeout=60.0,
            )
            if resp.status_code == 200:
                data = resp.json()
                results = data.get("results") or data.get("data") or []
                scored: list[tuple[int, float | None]] = []
                for r in results:
                    if "index" in r:
                        raw_sc = r.get("relevance_score", r.get("score"))
                        scored.append(
                            (int(r["index"]), float(raw_sc) if raw_sc is not None else None)
                        )
                if scored:
                    return scored[:top_n]
        except Exception as exc:
            logger.debug("Rerank fallback to vector order: %s", exc)
        return [(idx, None) for idx in range(min(top_n, len(documents)))]

    async def rerank(self, query: str, documents: list[str], top_n: int = 5) -> list[int]:
        """Return indices of top_n documents using Lemonade reranker, with fallback."""
        return [idx for idx, _ in await self.rerank_with_scores(query, documents, top_n=top_n)]

    async def transcribe(self, audio_bytes: bytes, filename: str = "audio.mp3") -> str:
        resp = await self.lemonade_client.audio.transcriptions.create(
            model=self.settings.lemonade_whisper_model,
            file=(filename, audio_bytes),
            language="de",
        )
        return getattr(resp, "text", str(resp))

    async def synthesize_speech(
        self,
        text: str,
        *,
        reference_wav_b64: str | None = None,
        voice_design_description: str = "",
        model: str | None = None,
        speed: float = 1.0,
    ) -> tuple[bytes, str]:
        """Synthesize German WAV audio via Lemonade OpenMOSS-TTS (with voice cloning) or kokoro-german fallback."""
        clean_text = normalize_german_tts_text(text)
        if not clean_text:
            raise ValueError("TTS input text is empty after normalization.")

        lemonade_root = self.settings.lemonade_base_url.rstrip("/").removesuffix("/v1")
        speech_url = f"{lemonade_root}/api/v1/audio/speech"
        headers = {
            "Authorization": f"Bearer {self.settings.lemonade_api_key}",
            "Content-Type": "application/json",
        }
        client = self._get_http()
        primary_model = model or self.settings.lemonade_tts_model
        fallback_model = self.settings.lemonade_tts_fallback_model

        attempts: list[tuple[str, dict[str, Any]]] = []
        primary_payload: dict[str, Any] = {
            "model": primary_model,
            "input": clean_text,
            "response_format": "wav",
            "speed": max(0.75, min(1.3, float(speed))),
        }
        if reference_wav_b64:
            primary_payload["reference_wav_b64"] = reference_wav_b64
        elif voice_design_description.strip():
            primary_payload["voice_design_description"] = voice_design_description.strip()
        attempts.append((primary_model, primary_payload))

        if fallback_model and fallback_model != primary_model:
            attempts.append(
                (
                    fallback_model,
                    {
                        "model": fallback_model,
                        "input": clean_text,
                        "voice": "martin" if "german" in fallback_model.lower() else "shimmer",
                        "response_format": "wav",
                        "speed": max(0.75, min(1.3, float(speed))),
                    },
                )
            )

        last_err: Exception | None = None
        for mod_name, payload in attempts:
            try:
                resp = await client.post(
                    speech_url,
                    headers=headers,
                    json=payload,
                    timeout=180.0,
                )
                if resp.status_code == 200 and len(resp.content) > 1000:
                    return resp.content, mod_name
                last_err = RuntimeError(
                    f"TTS '{mod_name}' returned HTTP {resp.status_code} ({len(resp.content)} bytes): "
                    f"{resp.text[:240]}"
                )
                logger.warning("%s", last_err)
            except Exception as exc:
                last_err = exc
                logger.warning("TTS '%s' failed: %s", mod_name, exc)

        raise RuntimeError(f"All Lemonade TTS models failed: {last_err}")
