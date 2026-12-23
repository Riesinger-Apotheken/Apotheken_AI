from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, TypeVar

import yaml
from pydantic import BaseModel, ValidationError

from apotheken_ai.clients.model_router import ModelRouter, extract_json_block
from apotheken_ai.orchestrator.registry import AgentDefinition, get_agent

logger = logging.getLogger(__name__)
T = TypeVar("T", bound=BaseModel)


def resolve_agent_privacy(
    agent_id: str, requested_privacy: str | None = None
) -> tuple[AgentDefinition | None, str, bool]:
    """Fail closed to local_only unless the registered agent explicitly allows public_ok."""
    agent = get_agent(agent_id)
    if agent is None:
        return None, "local_only", False
    if agent.privacy != "public_ok" or requested_privacy == "local_only":
        return agent, "local_only", False
    return agent, "public_ok", bool(agent.prefer_frontier)


def _find_domain_rules_path() -> Path | None:
    for cand in (
        Path("prompts") / "domain_rules.yaml",
        Path(__file__).resolve().parents[4] / "prompts" / "domain_rules.yaml",
    ):
        if cand.exists():
            return cand
    return None


def load_applicable_domain_rules(context_text: str, doc_type: str = "") -> str:
    """Load only topic/doc-type prompt rules matching this specific request."""
    path = _find_domain_rules_path()
    if path is None:
        return ""
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except Exception as exc:
        logger.warning("Failed to load domain_rules.yaml: %s", exc)
        return ""

    low_ctx = (context_text or "").lower()
    low_type = (doc_type or "").lower().strip()
    matched: list[str] = []
    for _, rule in data.items():
        if not isinstance(rule, dict):
            continue
        doc_types = [str(x).lower() for x in (rule.get("doc_types") or [])]
        keywords = [str(k).lower() for k in (rule.get("keywords") or [])]
        hit = (low_type and low_type in doc_types) or any(kw in low_ctx for kw in keywords)
        if hit and rule.get("guidance"):
            matched.append(str(rule["guidance"]).strip())
    return "\n\n".join(matched)


async def chat_validated_json(
    router: ModelRouter,
    messages: list[dict[str, Any]],
    *,
    schema: type[T],
    privacy: str,
    prefer_frontier: bool,
    temperature: float = 0.2,
    max_tokens: int = 4096,
    fallback_meta: dict[str, Any] | None = None,
    fast: bool = False,
    enable_thinking: bool | None = None,
) -> tuple[T, dict[str, Any]]:
    """Call router.chat, parse JSON, and validate against a strict Pydantic model (with 1 repair pass)."""
    reply = await router.chat(
        messages=messages,
        privacy=privacy,
        prefer_frontier=prefer_frontier,
        temperature=temperature,
        max_tokens=max_tokens,
        response_format_json=True,
        fast=fast,
        enable_thinking=enable_thinking,
    )

    def _parse_and_validate(raw_text: str) -> T:
        obj = extract_json_block(raw_text)
        if isinstance(obj, list) and fallback_meta and "slides" in schema.model_fields:
            obj = {**fallback_meta, "slides": obj}
        return schema.model_validate(obj)

    try:
        return _parse_and_validate(reply["text"]), reply
    except (json.JSONDecodeError, ValidationError) as err:
        logger.warning("LLM JSON/Schema check failed (%s); running 1 auto-repair pass.", err)
        schema_hint = json.dumps(schema.model_json_schema(), ensure_ascii=False)[:4000]
        repair_reply = await router.chat(
            messages=[
                {
                    "role": "system",
                    "content": (
                        "Du bist ein JSON-Schema-Reparaturwerkzeug. Gib ausschließlich ein einziges "
                        "valides JSON-Objekt zurück, das exakt dem Zielschema entspricht."
                    ),
                },
                {
                    "role": "user",
                    "content": (
                        f"Die folgende Ausgabe hat einen JSON- oder Schemafehler:\n{err}\n\n"
                        f"ZIELSCHEMA:\n{schema_hint}\n\n"
                        f"FEHLERHAFTE AUSGABE:\n{reply['text'][:18000]}"
                    ),
                },
            ],
            privacy=privacy,
            prefer_frontier=prefer_frontier,
            temperature=0.0,
            max_tokens=max_tokens,
            response_format_json=True,
            fast=fast,
            enable_thinking=enable_thinking,
        )
        return _parse_and_validate(repair_reply["text"]), repair_reply
