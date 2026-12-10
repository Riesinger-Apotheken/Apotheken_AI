from __future__ import annotations

import re
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, field_validator

from apotheken_ai.config import get_settings

AGENT_ID_RE = re.compile(r"^[a-z0-9_-]{1,64}$")


def validate_agent_id(agent_id: str) -> str:
    clean = (agent_id or "").strip()
    if not AGENT_ID_RE.match(clean):
        raise ValueError(f"Invalid agent_id '{agent_id}': must match ^[a-z0-9_-]{{1,64}}$")
    return clean


class AgentDefinition(BaseModel):
    id: str
    name: str
    field: str
    description: str = ""
    privacy: Literal["local_only", "public_ok"] = "local_only"
    prefer_frontier: bool = False
    allowed_roles: list[str] = Field(default_factory=lambda: ["Mitarbeiter"])
    mcp_tools: list[str] = Field(default_factory=lambda: ["mcp-brain-rag", "mcp-nextcloud"])
    system_prompt: str

    @field_validator("id")
    @classmethod
    def _validate_id(cls, value: str) -> str:
        return validate_agent_id(value)


def _agents_dir() -> Path:
    d = get_settings().agents_dir
    d.mkdir(parents=True, exist_ok=True)
    return d


def _safe_agent_path(agent_id: str) -> Path:
    clean_id = validate_agent_id(agent_id)
    base = _agents_dir().resolve()
    target = (base / f"{clean_id}.yaml").resolve()
    if target.parent != base:
        raise ValueError(f"Unsafe agent path resolution for '{agent_id}'")
    return target


def list_agents() -> list[AgentDefinition]:
    out: list[AgentDefinition] = []
    for path in sorted(_agents_dir().glob("*.yaml")):
        with path.open("r", encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
        if "id" in data:
            out.append(AgentDefinition.model_validate(data))
    return out


def get_agent(agent_id: str) -> AgentDefinition | None:
    path = _safe_agent_path(agent_id)
    if not path.exists():
        return None
    with path.open("r", encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    return AgentDefinition.model_validate(data)


def save_agent(agent: AgentDefinition) -> Path:
    path = _safe_agent_path(agent.id)
    with path.open("w", encoding="utf-8") as f:
        yaml.safe_dump(agent.model_dump(), f, allow_unicode=True, sort_keys=False)
    return path
