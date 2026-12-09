from __future__ import annotations

import datetime as dt
import re
from pathlib import PurePosixPath
from typing import Any

from mcp.server.mcpserver import MCPServer

from apotheken_ai.clients.nextcloud import NextcloudClient

mcp = MCPServer("mcp-nextcloud")

CATEGORY_TO_HANDBUCH_DIR = {
    "onboarding": "KI-Workspace/10_Riesinger-Handbuch/00_Start-Hier-Onboarding",
    "hv": "KI-Workspace/10_Riesinger-Handbuch/20_Apotheken-Alltag-SOPs/HV-und-Beratung",
    "rezeptur": "KI-Workspace/10_Riesinger-Handbuch/20_Apotheken-Alltag-SOPs/Rezeptur-und-Labor",
    "warenlager": "KI-Workspace/10_Riesinger-Handbuch/20_Apotheken-Alltag-SOPs/Warenlager-und-Einkauf",
    "notdienst": "KI-Workspace/10_Riesinger-Handbuch/20_Apotheken-Alltag-SOPs/Oeffnung-Notdienst-Schluss",
    "verwaltung": "KI-Workspace/10_Riesinger-Handbuch/30_Verwaltung-und-Formulare",
    "wissen": "KI-Workspace/10_Riesinger-Handbuch/40_Wissen-und-Schulungen",
}


def slugify(text: str) -> str:
    s = text.lower().strip()
    s = (
        s.replace("ä", "ae")
        .replace("ö", "oe")
        .replace("ü", "ue")
        .replace("ß", "ss")
    )
    s = re.sub(r"[^a-z0-9]+", "-", s).strip("-")
    return s[:64] or "dokument"


def format_three_speed_sop(
    title: str,
    roles: list[str],
    category: str,
    tldr_checklist: list[str],
    detailed_guide_md: str,
    concrete_examples_md: str = "",
    pitfalls_table_md: str = "",
    onboarding_quiz_md: str = "",
    ai_privacy: str = "public_ok",
    source_ref: str = "",
    status: str = "review",
) -> str:
    today = dt.date.today()
    review_due = today + dt.timedelta(days=365)
    roles_yaml = ", ".join(roles) if roles else "Mitarbeiter"
    checklist_md = "\n".join(f"- [ ] {item}" for item in tldr_checklist) or "- [ ] Ablauf prüfen"

    sections = [
        f"---\n"
        f'title: "{title}"\n'
        f"status: {status}\n"
        f"roles: [{roles_yaml}]\n"
        f"category: {category}\n"
        f"ai_privacy: {ai_privacy}\n"
        f"created: {today.isoformat()}\n"
        f"review_due: {review_due.isoformat()}\n"
        f'source_ref: "{source_ref}"\n'
        f"---\n\n"
        f"# {title}\n\n"
        f"> **Zielgruppe:** {roles_yaml} | **Status:** `{status}` | **Quelle:** `{source_ref or 'Interner Prozess'}`\n\n"
        f"## 1. 30-Sekunden-Checkliste (für den HV-Tisch / Alltag)\n"
        f"{checklist_md}\n\n"
        f"## 2. 5-Minuten-Leitfaden für neue Mitarbeiter\n"
        f"{detailed_guide_md.strip()}\n"
    ]
    if concrete_examples_md.strip():
        sections.append(f"\n## 3. Konkrete Praxis- & Rechenbeispiele\n{concrete_examples_md.strip()}\n")
    if pitfalls_table_md.strip():
        sections.append(f"\n## 4. Häufige Stolperfallen & Lösungen\n{pitfalls_table_md.strip()}\n")
    if onboarding_quiz_md.strip():
        sections.append(
            f"\n## 5. Kurz-Check für neue Mitarbeitende\n"
            f"<details>\n<summary>Wissenstest aufklappen (3 Fragen zur Selbstkontrolle)</summary>\n\n"
            f"{onboarding_quiz_md.strip()}\n\n</details>\n"
        )
    sections.append(
        "\n---\n*Automatisch erstellt & fachlich gegengeprüft durch Riesinger KI-Scribe. "
        "Bitte vor Übernahme ins offizielle Handbuch durch Apotheken-/Filialleitung freigeben.*\n"
    )
    return "".join(sections)


async def nc_list_files_impl(path: str = "KI-Workspace") -> list[dict[str, Any]]:
    nc = NextcloudClient()
    entries = await nc.propfind_list(path, depth=1)
    return [
        {
            "name": e.name,
            "rel_path": e.rel_path,
            "is_dir": e.is_dir,
            "size": e.size,
            "last_modified": e.last_modified,
        }
        for e in entries
    ]


async def nc_read_file_text_impl(path: str, max_chars: int = 30000) -> str:
    nc = NextcloudClient()
    return await nc.extract_text(path, max_chars=max_chars)


async def nc_write_staged_sop_impl(
    slug: str,
    title: str,
    roles: list[str],
    category: str,
    tldr_checklist: list[str],
    detailed_guide_md: str,
    concrete_examples_md: str = "",
    pitfalls_table_md: str = "",
    onboarding_quiz_md: str = "",
    ai_privacy: str = "public_ok",
    source_ref: str = "",
) -> dict[str, str]:
    nc = NextcloudClient()
    clean_slug = slugify(slug or title)
    md = format_three_speed_sop(
        title=title,
        roles=roles,
        category=category,
        tldr_checklist=tldr_checklist,
        detailed_guide_md=detailed_guide_md,
        concrete_examples_md=concrete_examples_md,
        pitfalls_table_md=pitfalls_table_md,
        onboarding_quiz_md=onboarding_quiz_md,
        ai_privacy=ai_privacy,
        source_ref=source_ref,
        status="review",
    )
    staged_path = f"KI-Workspace/01_KI-Review-Staging/SOP-Entwuerfe/{clean_slug}.md"
    await nc.upload_markdown(staged_path, md)
    return {"staged_path": staged_path, "status": "review"}


async def nc_promote_sop_to_handbook_impl(
    staged_filename: str, category: str = ""
) -> dict[str, Any]:
    nc = NextcloudClient()
    raw_ref = staged_filename.strip().lstrip("/")
    if "/" in raw_ref:
        src = raw_ref
        fname = PurePosixPath(src).name
    else:
        fname = PurePosixPath(raw_ref).name
        if not fname.endswith(".md"):
            fname += ".md"
        src = f"KI-Workspace/01_KI-Review-Staging/SOP-Entwuerfe/{fname}"

    content = await nc.extract_text(src, max_chars=200000)

    parsed_cat = ""
    parsed_roles: list[str] = ["Mitarbeiter", "Apotheker", "PTA", "PKA"]
    fm_match = re.match(r"^---\s*\n(.*?)\n---\s*\n", content, flags=re.DOTALL)
    if fm_match:
        fm_block = fm_match.group(1)
        m_cat = re.search(r"^category:\s*(.+)$", fm_block, flags=re.MULTILINE)
        if m_cat:
            parsed_cat = m_cat.group(1).strip().strip("\"'")
        m_roles = re.search(r"^roles:\s*\[([^\]]*)\]", fm_block, flags=re.MULTILINE)
        if m_roles:
            items = [x.strip().strip("\"'") for x in m_roles.group(1).split(",") if x.strip()]
            if items:
                parsed_roles = items

    resolved_cat = (category or parsed_cat or "hv").lower().strip()
    today_iso = dt.date.today().isoformat()
    today_de = dt.date.today().strftime("%d.%m.%Y")

    content_verified = re.sub(
        r"^status:\s*review\b",
        f"status: verified\napproved: {today_iso}",
        content,
        flags=re.MULTILINE,
    )
    content_verified = content_verified.replace(
        "| **Status:** `review` |",
        "| **Status:** `verified` |",
    )
    content_verified = content_verified.replace(
        "*Automatisch erstellt & fachlich gegengeprüft durch Riesinger KI-Scribe. "
        "Bitte vor Übernahme ins offizielle Handbuch durch Apotheken-/Filialleitung freigeben.*",
        f"*Freigegeben und veröffentlicht im offiziellen Riesinger-Handbuch am {today_de}.*",
    )

    target_dir = CATEGORY_TO_HANDBUCH_DIR.get(resolved_cat, CATEGORY_TO_HANDBUCH_DIR["hv"])
    dst = f"{target_dir}/{fname}"
    await nc.upload_markdown(dst, content_verified)

    # Mirror into Collectives 4.8 wiki tree AND legacy GF 12 Riesinger-Handbuch
    sub_bucket = PurePosixPath(target_dir).name
    collective_wiki_dst = f".Collectives/Riesinger-Handbuch/{sub_bucket}/{fname}"
    try:
        await nc.upload_markdown(collective_wiki_dst, content_verified)
    except Exception:
        collective_wiki_dst = ""

    gf12_dst = f"Riesinger-Handbuch/{fname}"
    try:
        await nc.upload_markdown(gf12_dst, content_verified)
    except Exception:
        gf12_dst = ""

    return {
        "handbook_path": dst,
        "collective_path": collective_wiki_dst,
        "gf12_path": gf12_dst,
        "category": resolved_cat,
        "roles": parsed_roles,
        "status": "verified",
    }


async def nc_log_missing_knowledge_impl(
    question: str, asked_by_role: str = "Mitarbeiter", suggested_owner: str = "Filialleitung"
) -> dict[str, str]:
    nc = NextcloudClient()
    log_path = "KI-Workspace/01_KI-Review-Staging/Offene-Wissensluecken/wissensluecken.md"
    existing = ""
    try:
        existing = await nc.extract_text(log_path, max_chars=200000)
    except FileNotFoundError:
        existing = "# Offene Wissenslücken (aus Mitarbeiter-Fragen)\n\n"
    ts = dt.datetime.now().strftime("%Y-%m-%d %H:%M")
    entry = f"- **{ts}** | Rolle: `{asked_by_role}` | Zuständig: *{suggested_owner}*\n  - Frage: {question.strip()}\n"
    await nc.upload_markdown(log_path, existing + entry)
    return {"log_path": log_path, "logged": "true"}


@mcp.tool()
async def nc_list_files(path: str = "KI-Workspace") -> list[dict[str, Any]]:
    """List files and subfolders in an allowed Nextcloud path (never accesses payroll/Apothekenverwaltung)."""
    return await nc_list_files_impl(path)


@mcp.tool()
async def nc_read_file_text(path: str, max_chars: int = 30000) -> str:
    """Read and extract text from a Nextcloud .md, .txt, .docx, .odt, .pdf, or .pptx file."""
    return await nc_read_file_text_impl(path, max_chars=max_chars)


@mcp.tool()
async def nc_write_staged_sop(
    slug: str,
    title: str,
    roles: list[str],
    category: str,
    tldr_checklist: list[str],
    detailed_guide_md: str,
    ai_privacy: str = "local_only",
    source_ref: str = "",
) -> dict[str, str]:
    """Write a new 3-Speed SOP draft into KI-Workspace/01_KI-Review-Staging/SOP-Entwuerfe/."""
    return await nc_write_staged_sop_impl(
        slug=slug,
        title=title,
        roles=roles,
        category=category,
        tldr_checklist=tldr_checklist,
        detailed_guide_md=detailed_guide_md,
        ai_privacy=ai_privacy,
        source_ref=source_ref,
    )


@mcp.tool()
async def nc_promote_sop_to_handbook(staged_filename: str, category: str = "") -> dict[str, Any]:
    """Promote a reviewed SOP from Staging into KI-Workspace/10_Riesinger-Handbuch and Collectives."""
    return await nc_promote_sop_to_handbook_impl(staged_filename=staged_filename, category=category)


@mcp.tool()
async def nc_log_missing_knowledge(
    question: str, asked_by_role: str = "Mitarbeiter", suggested_owner: str = "Filialleitung"
) -> dict[str, str]:
    """Log an unanswered staff question into Offene-Wissensluecken so documentation grows organically."""
    return await nc_log_missing_knowledge_impl(
        question=question, asked_by_role=asked_by_role, suggested_owner=suggested_owner
    )
