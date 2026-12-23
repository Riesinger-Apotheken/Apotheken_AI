from __future__ import annotations

import json
import logging
from typing import Any

from apotheken_ai.clients.pool import get_router
from apotheken_ai.clients.research import gather_topic_sources
from apotheken_ai.mcp_servers.mcp_admin_docs import list_existing_qms_templates_impl
from apotheken_ai.mcp_servers.mcp_brain_rag import brain_query_impl
from apotheken_ai.mcp_servers.mcp_nextcloud import (
    nc_list_files_impl,
    nc_log_missing_knowledge_impl,
    nc_read_file_text_impl,
)
from apotheken_ai.orchestrator.jobs import load_chat_session, save_chat_session
from apotheken_ai.orchestrator.registry import get_agent
from apotheken_ai.orchestrator.workflows.common import resolve_agent_privacy
from apotheken_ai.privacy import redact_accidental_pii

logger = logging.getLogger(__name__)

_TOOL_SCHEMAS: dict[str, dict[str, Any]] = {
    "brain_query": {
        "type": "function",
        "function": {
            "name": "brain_query",
            "description": "Durchsucht das interne Riesinger-Apotheken-Handbuch & QMS (Qdrant + BGE-Reranker).",
            "parameters": {
                "type": "object",
                "properties": {
                    "question": {"type": "string", "description": "Konkrete Suchfrage auf Deutsch"},
                    "domain": {"type": "string", "description": "Optionaler Bereich (hv, pdl, qms, einkauf, handbuch)"},
                },
                "required": ["question"],
            },
        },
    },
    "nc_list_files": {
        "type": "function",
        "function": {
            "name": "nc_list_files",
            "description": "Listet Dateien und Unterordner in einem erlaubten Nextcloud-Ordner auf.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Nextcloud-Pfad (Standard: KI-Workspace)"},
                },
                "required": [],
            },
        },
    },
    "nc_read_file_text": {
        "type": "function",
        "function": {
            "name": "nc_read_file_text",
            "description": "Liest den vollständigen Text einer Nextcloud-Datei (.md, .docx, .odt, .pdf, .pptx).",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Exakter Nextcloud-Dateipfad"},
                },
                "required": ["path"],
            },
        },
    },
    "nc_log_missing_knowledge": {
        "type": "function",
        "function": {
            "name": "nc_log_missing_knowledge",
            "description": "Protokolliert eine unbeantwortete Frage im Wissenslücken-Log.",
            "parameters": {
                "type": "object",
                "properties": {
                    "question": {"type": "string", "description": "Die fehlende Themenfrage"},
                    "suggested_owner": {"type": "string", "description": "Zuständige Person/Rolle"},
                },
                "required": ["question"],
            },
        },
    },
    "list_existing_qms_templates": {
        "type": "function",
        "function": {
            "name": "list_existing_qms_templates",
            "description": "Listet vorhandene QMS-Formulare und pDL-Vorlagen in Nextcloud auf.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    "search_medical_literature": {
        "type": "function",
        "function": {
            "name": "search_medical_literature",
            "description": "Sucht externe pharmazeutische Literatur (EuropePMC & Wikipedia DE) für anonyme Fachthemen.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Anonymisierter pharmazeutischer Suchbegriff"},
                },
                "required": ["query"],
            },
        },
    },
    "ensure_content_scaffolds": {
        "type": "function",
        "function": {
            "name": "ensure_content_scaffolds",
            "description": "Legt fehlende Content-Scaffolds (Instagram, Facebook, Short, Schulung, Stimmprobe) in Nextcloud an.",
            "parameters": {
                "type": "object",
                "properties": {
                    "force": {"type": "boolean", "description": "Vorhandene Vorlagen überschreiben (Standard: false)"},
                },
                "required": [],
            },
        },
    },
}


def _build_agent_tools(mcp_tools: list[str], privacy: str) -> list[dict[str, Any]]:
    names: list[str] = []
    if "mcp-brain-rag" in mcp_tools:
        names.append("brain_query")
    if "mcp-nextcloud" in mcp_tools:
        names.extend(["nc_list_files", "nc_read_file_text", "nc_log_missing_knowledge"])
    if "mcp-admin-docs" in mcp_tools:
        names.append("list_existing_qms_templates")
    if "mcp-content-studio" in mcp_tools:
        names.append("ensure_content_scaffolds")
    if "mcp-research" in mcp_tools and privacy == "public_ok":
        names.append("search_medical_literature")
    return [_TOOL_SCHEMAS[n] for n in names if n in _TOOL_SCHEMAS]


async def run_agent_chat(
    agent_id: str,
    message: str,
    user_roles: list[str] | None = None,
    *,
    trusted_roles: list[str] | None = None,
    session_id: str = "",
) -> dict[str, Any]:
    """Bounded tool-calling chat loop enforcing agent.allowed_roles, trusted auth roles, and session history."""
    agent = get_agent(agent_id)
    if agent is None:
        raise KeyError(f"Unbekannter Agent: {agent_id}")

    if trusted_roles is not None:
        trusted_set = set(trusted_roles)
        requested = [r for r in (user_roles or []) if r in trusted_set]
        effective_roles = requested or list(trusted_roles)
    else:
        effective_roles = list(user_roles or ["Mitarbeiter"])

    if not (set(effective_roles) & set(agent.allowed_roles)):
        raise PermissionError(
            f"Zugriff verweigert: Agent '{agent.id}' erfordert eine der Rollen {agent.allowed_roles} "
            f"(effektive Rollen: {effective_roles})."
        )

    _, privacy, prefer_frontier = resolve_agent_privacy(agent.id)
    tools = _build_agent_tools(agent.mcp_tools, privacy)

    history = load_chat_session(session_id, agent.id) if session_id.strip() else []
    safe_user_msg = redact_accidental_pii(message) if privacy == "public_ok" else message
    tool_instruction = (
        "\n\nNutze bei Bedarf die bereitgestellten Werkzeuge (z. B. brain_query oder nc_read_file_text), "
        "bevor du antwortest, und zitiere immer die konkreten Nextcloud-Quellenpfade."
        if tools
        else ""
    )

    convo: list[dict[str, Any]] = [
        {"role": "system", "content": agent.system_prompt.strip() + tool_instruction},
        *history,
        {
            "role": "user",
            "content": f"[Rollen: {', '.join(effective_roles)}]\n{safe_user_msg}",
        },
    ]

    router = get_router()
    collected_sources: dict[str, dict[str, Any]] = {}
    tool_calls_made: list[str] = []
    gap_logged = False
    rag_queried = False
    max_rag_score = 0.0
    final_reply: dict[str, Any] = {"provider": "lemonade", "model": "", "text": ""}

    for _step in range(4):
        reply = await router.chat_with_tools(
            messages=convo,
            tools=tools,
            privacy=privacy,
            prefer_frontier=prefer_frontier,
            temperature=0.2,
            max_tokens=2048,
        )
        final_reply = reply
        calls = reply.get("tool_calls") or []
        if not calls:
            break

        convo.append(
            {
                "role": "assistant",
                "content": reply.get("text") or "",
                "tool_calls": [
                    {
                        "id": tc["id"],
                        "type": "function",
                        "function": {"name": tc["name"], "arguments": tc["arguments"]},
                    }
                    for tc in calls
                ],
            }
        )

        for tc in calls:
            fn_name = tc["name"]
            tool_calls_made.append(fn_name)
            try:
                args = json.loads(tc["arguments"] or "{}")
                if not isinstance(args, dict):
                    args = {}
            except json.JSONDecodeError:
                args = {}

            tool_out: Any
            try:
                if fn_name == "brain_query":
                    rag_queried = True
                    hits = await brain_query_impl(
                        question=str(args.get("question") or message),
                        user_roles=effective_roles,
                        domain=str(args.get("domain") or ""),
                        top_k=5,
                    )
                    for h in hits:
                        max_rag_score = max(max_rag_score, float(h.get("score") or 0.0))
                        prev = collected_sources.get(h["nc_path"])
                        if prev is None or h["score"] > prev["score"]:
                            collected_sources[h["nc_path"]] = {
                                "nc_path": h["nc_path"],
                                "score": h["score"],
                                "vector_score": h.get("vector_score"),
                                "rerank_score": h.get("rerank_score"),
                            }
                    tool_out = hits
                elif fn_name == "nc_list_files":
                    tool_out = await nc_list_files_impl(str(args.get("path") or "KI-Workspace"))
                elif fn_name == "nc_read_file_text":
                    tool_out = await nc_read_file_text_impl(
                        str(args.get("path") or ""),
                        max_chars=12000,
                    )
                elif fn_name == "nc_log_missing_knowledge":
                    gap_logged = True
                    tool_out = await nc_log_missing_knowledge_impl(
                        question=str(args.get("question") or message),
                        asked_by_role=", ".join(effective_roles),
                        suggested_owner=str(args.get("suggested_owner") or "Filialleitung"),
                    )
                elif fn_name == "list_existing_qms_templates":
                    tool_out = await list_existing_qms_templates_impl()
                elif fn_name == "ensure_content_scaffolds":
                    from apotheken_ai.mcp_servers.mcp_content_studio import ensure_content_scaffolds_impl

                    tool_out = await ensure_content_scaffolds_impl(force=bool(args.get("force", False)))
                elif fn_name == "search_medical_literature" and privacy == "public_ok":
                    q = redact_accidental_pii(str(args.get("query") or message))
                    src = await gather_topic_sources(q)
                    tool_out = [
                        {"title": s.title, "url": s.url, "snippet": s.snippet, "source": s.source_type}
                        for s in src
                    ]
                else:
                    tool_out = {"error": f"Tool '{fn_name}' is not allowed for this agent."}
            except Exception as exc:
                tool_out = {"error": str(exc)}

            serialized = (
                tool_out if isinstance(tool_out, str) else json.dumps(tool_out, ensure_ascii=False)
            )
            if privacy == "public_ok":
                serialized = redact_accidental_pii(serialized)
            convo.append(
                {
                    "role": "tool",
                    "tool_call_id": tc["id"],
                    "content": serialized[:16000],
                }
            )
    else:
        # Bounded loop reached max tool turns -> ask for final synthesized answer with no tools
        final_reply = await router.chat(
            messages=convo,
            privacy=privacy,
            prefer_frontier=prefer_frontier,
            temperature=0.2,
            max_tokens=2048,
        )

    # Automatic missing-knowledge audit only when RAG had no useful hit AND no file was read to answer
    if (
        rag_queried
        and not gap_logged
        and "nc_read_file_text" not in tool_calls_made
        and (not collected_sources or max_rag_score < 0.02)
    ):
        try:
            await nc_log_missing_knowledge_impl(
                question=message,
                asked_by_role=", ".join(effective_roles),
                suggested_owner="Filialleitung / QMS",
            )
            gap_logged = True
        except Exception:
            pass

    answer_text = final_reply.get("text") or ""
    if session_id.strip() and answer_text:
        new_history = [
            *history,
            {"role": "user", "content": message},
            {"role": "assistant", "content": answer_text},
        ]
        try:
            save_chat_session(session_id.strip(), agent.id, new_history)
        except Exception as exc:
            logger.debug("Chat session save skipped: %s", exc)

    return {
        "agent_id": agent.id,
        "provider": final_reply.get("provider", ""),
        "model": final_reply.get("model", ""),
        "answer": answer_text,
        "sources": sorted(collected_sources.values(), key=lambda x: x["score"], reverse=True),
        "tool_calls_made": tool_calls_made,
        "session_id": session_id.strip() or None,
        "missing_knowledge_logged": gap_logged,
    }
