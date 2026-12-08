from __future__ import annotations

from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field

from apotheken_ai.config import get_settings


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


def _agents_dir() -> Path:
    d = get_settings().agents_dir
    d.mkdir(parents=True, exist_ok=True)
    return d


def list_agents() -> list[AgentDefinition]:
    out: list[AgentDefinition] = []
    for path in sorted(_agents_dir().glob("*.yaml")):
        with path.open("r", encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
        if "id" in data:
            out.append(AgentDefinition.model_validate(data))
    return out


def get_agent(agent_id: str) -> AgentDefinition | None:
    path = _agents_dir() / f"{agent_id}.yaml"
    if not path.exists():
        return None
    with path.open("r", encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    return AgentDefinition.model_validate(data)


def save_agent(agent: AgentDefinition) -> Path:
    path = _agents_dir() / f"{agent.id}.yaml"
    with path.open("w", encoding="utf-8") as f:
        yaml.safe_dump(agent.model_dump(), f, allow_unicode=True, sort_keys=False)
    return path
