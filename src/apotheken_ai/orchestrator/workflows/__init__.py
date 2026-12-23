from __future__ import annotations

from apotheken_ai.orchestrator.registry import list_agents
from apotheken_ai.orchestrator.workflows.admin_docs import run_admin_doc_job
from apotheken_ai.orchestrator.workflows.chat import run_agent_chat
from apotheken_ai.orchestrator.workflows.content_pack import (
    generate_content_pack_for_article,
    run_content_pack_job,
)
from apotheken_ai.orchestrator.workflows.hr import (
    _scrub_names,
    run_hr_doc_job,
    run_personal_inbox_job,
)
from apotheken_ai.orchestrator.workflows.presentations import run_presentation_job
from apotheken_ai.orchestrator.workflows.scribe import (
    bootstrap_nextcloud_brain,
    document_new_agent_hook,
    run_scribe_job,
)
from apotheken_ai.orchestrator.workflows.watcher import (
    inbox_watcher_loop,
    process_workspace_approvals,
    run_watcher_tick,
)
from apotheken_ai.orchestrator.workflows.website_bot import (
    run_website_pharmacist_chat,
    stream_website_pharmacist_chat,
    sync_website_public_kb,
)
from apotheken_ai.orchestrator.workflows.website_news import (
    draft_website_news_article,
)


def get_registered_agent_ids() -> list[str]:
    return [a.id for a in list_agents()]


__all__ = [
    "_scrub_names",
    "bootstrap_nextcloud_brain",
    "document_new_agent_hook",
    "draft_website_news_article",
    "generate_content_pack_for_article",
    "get_registered_agent_ids",
    "inbox_watcher_loop",
    "process_workspace_approvals",
    "run_admin_doc_job",
    "run_agent_chat",
    "run_content_pack_job",
    "run_hr_doc_job",
    "run_personal_inbox_job",
    "run_presentation_job",
    "run_scribe_job",
    "run_watcher_tick",
    "run_website_pharmacist_chat",
    "stream_website_pharmacist_chat",
    "sync_website_public_kb",
]
