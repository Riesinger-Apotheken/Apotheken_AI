from __future__ import annotations

import datetime as dt
import json
from typing import Any

from mcp.server.mcpserver import MCPServer

from apotheken_ai.clients.nextcloud import NextcloudClient
from apotheken_ai.mcp_servers.mcp_nextcloud import slugify
from apotheken_ai.templates.master_pptx import (
    PresentationSpec,
    SlideItem,
    ensure_master_template,
    fetch_brand_logo,
    render_branded_deck,
)

mcp = MCPServer("mcp-presentations")


async def build_presentation_deck_impl(
    topic_slug: str,
    title: str,
    subtitle: str,
    slides: list[dict[str, Any]],
    sources_markdown: str = "",
) -> dict[str, Any]:
    nc = NextcloudClient()
    await ensure_master_template(nc)
    logo_bytes = await fetch_brand_logo(nc)

    slide_models = [SlideItem.model_validate(s) for s in slides]
    spec = PresentationSpec(title=title, subtitle=subtitle, slides=slide_models)
    pptx_bytes = render_branded_deck(spec, logo_bytes=logo_bytes)

    date_prefix = dt.date.today().isoformat()
    clean_slug = slugify(topic_slug or title)
    base_dir = f"KI-Workspace/01_KI-Review-Staging/Praesentationen/{date_prefix}_{clean_slug}"
    pptx_path = f"{base_dir}/{date_prefix}_{clean_slug}.pptx"
    brief_path = f"{base_dir}/{date_prefix}_{clean_slug}_Quellen_und_Briefing.md"

    await nc.upload_bytes(
        pptx_path,
        pptx_bytes,
        content_type="application/vnd.openxmlformats-officedocument.presentationml.presentation",
    )
    if sources_markdown.strip():
        await nc.upload_markdown(brief_path, sources_markdown)

    return {
        "pptx_path": pptx_path,
        "brief_path": brief_path if sources_markdown.strip() else "",
        "slide_count": 1 + len(slide_models),
        "bytes": len(pptx_bytes),
    }


@mcp.tool()
async def build_presentation_deck(
    topic_slug: str,
    title: str,
    subtitle: str,
    slides_json: str,
    sources_markdown: str = "",
) -> dict[str, Any]:
    """Render a branded 16:9 Riesinger PowerPoint (.pptx) + sources briefing into Nextcloud Staging."""
    slides = json.loads(slides_json)
    return await build_presentation_deck_impl(
        topic_slug=topic_slug,
        title=title,
        subtitle=subtitle,
        slides=slides,
        sources_markdown=sources_markdown,
    )
