from __future__ import annotations

import asyncio
import datetime as dt
import logging
import time
from pathlib import PurePosixPath
from typing import Any

from apotheken_ai.clients.nextcloud import NextcloudClient
from apotheken_ai.clients.pool import get_hr_nc, get_staff_nc
from apotheken_ai.mcp_servers.mcp_brain_rag import brain_ingest_path_impl
from apotheken_ai.mcp_servers.mcp_nextcloud import nc_promote_sop_to_handbook_impl
from apotheken_ai.orchestrator.jobs import cleanup_expired_jobs, create_job
from apotheken_ai.orchestrator.workflows.admin_docs import run_admin_doc_job
from apotheken_ai.orchestrator.workflows.hr import run_personal_inbox_job
from apotheken_ai.orchestrator.workflows.presentations import run_presentation_job
from apotheken_ai.orchestrator.workflows.scribe import run_scribe_job

logger = logging.getLogger(__name__)

INBOX_ROUTES = (
    ("KI-Workspace/00_KI-Inbox/Neue-Prozesse-und-Sprachnotizen", "scribe"),
    ("KI-Workspace/00_KI-Inbox/Research-und-Praesentationen", "presentation"),
    ("KI-Workspace/00_KI-Inbox/Admin-Aufgaben", "admin_doc"),
)

# Dedicated subfolders only — bare KI-Verwaltung/ root is intentionally NOT watched
HR_ROUTES = (
    ("KI-Verwaltung/00_Personal-Inbox/Fuer-Arbeitszeugnis", "arbeitszeugnis"),
    ("KI-Verwaltung/00_Personal-Inbox/Fuer-Arbeitsvertrag", "arbeitsvertrag"),
    ("KI-Verwaltung/00_Personal-Inbox/Fuer-Stellenbeschreibung", "stellenbeschreibung"),
    ("KI-Verwaltung/00_Personal-Inbox", "auto"),
)


def _is_ignored_entry_name(name: str, rel_path: str = "") -> bool:
    if name.startswith(".") or name.startswith("_") or name.endswith(".part") or ".ocTransferId" in name:
        return True
    if any(seg in ("_Abgelegt", "_Manuell-Pruefen", "_Verarbeitet") for seg in PurePosixPath(rel_path).parts):
        return True
    return False


async def _append_workspace_approval_log(nc: NextcloudClient, new_rows: list[str]) -> None:
    if not new_rows:
        return
    log_path = "KI-Workspace/09_Freigegeben-zur-Ablage/_Freigabe-Protokoll.md"
    header = (
        "# Freigabe-Protokoll: KI-Workspace -> Riesinger-Handbuch & KI-Brain\n\n"
        "| Zeitpunkt | Quelle (Staging/Freigabe) | Auslöser | Veröffentlichtes Ziel |\n"
        "|---|---|---|---|\n"
    )
    try:
        existing = await nc.extract_text(log_path, max_chars=200000)
        if not existing.strip():
            existing = header
    except FileNotFoundError:
        existing = header
    if not existing.endswith("\n"):
        existing += "\n"
    await nc.upload_markdown(log_path, existing + "\n".join(new_rows) + "\n")


async def process_workspace_approvals(nc: NextcloudClient) -> None:
    """Detect approved SOPs/presentations/admin docs (recursively) and publish them to Handbuch + RAG."""
    candidates: list[tuple[Any, str]] = []
    approval_dir = "KI-Workspace/09_Freigegeben-zur-Ablage"
    try:
        for entry in await nc.walk_files(approval_dir, max_files=200):
            if _is_ignored_entry_name(entry.name, entry.rel_path):
                continue
            candidates.append((entry, "Ordner 09_Freigegeben-zur-Ablage"))
    except Exception as exc:
        logger.debug("Workspace approval folder walk failed: %s", exc)

    staging_dirs = (
        "KI-Workspace/01_KI-Review-Staging/SOP-Entwuerfe",
        "KI-Workspace/01_KI-Review-Staging/Praesentationen",
        "KI-Workspace/01_KI-Review-Staging/Admin-Dokumente",
        "KI-Workspace/01_KI-Review-Staging/Content-Pakete",
    )
    for sdir in staging_dirs:
        try:
            for entry in await nc.walk_files(sdir, max_files=200):
                if _is_ignored_entry_name(entry.name, entry.rel_path):
                    continue
                if any(t.lower() == "freigegeben" for t in entry.tags):
                    candidates.append((entry, "Tag 'Freigegeben'"))
        except Exception as exc:
            logger.debug("Workspace staging walk failed for %s: %s", sdir, exc)

    if not candidates:
        return

    # Process .pptx before companion *_Quellen*.md files in the same batch
    candidates.sort(key=lambda pair: 0 if PurePosixPath(pair[0].name).suffix.lower() == ".pptx" else 1)

    handled_paths: set[str] = set()
    log_rows: list[str] = []
    ts_prefix = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    ts_human = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    for entry, trigger in candidates:
        if entry.rel_path in handled_paths:
            continue
        ext = PurePosixPath(entry.name).suffix.lower()
        archived_path = f"{approval_dir}/_Abgelegt/{ts_prefix}_{entry.name}"
        src_parent = str(PurePosixPath(entry.rel_path).parent)

        try:
            if ext == ".md":
                promoted = await nc_promote_sop_to_handbook_impl(entry.rel_path)
                await nc.move_file(entry.rel_path, archived_path)
                handled_paths.add(entry.rel_path)
                hb_dir = PurePosixPath(promoted["handbook_path"]).parent.as_posix()
                await brain_ingest_path_impl(
                    hb_dir,
                    roles=promoted.get("roles"),
                    domain=promoted.get("category", "handbuch"),
                )
                target_desc = promoted["handbook_path"]
                if promoted.get("collective_path"):
                    target_desc += f" + {promoted['collective_path']}"
                target_desc += " (RAG aktualisiert)"
                log_rows.append(f"| {ts_human} | `{entry.rel_path}` | {trigger} | `{target_desc}` |")
                logger.info("Workspace SOP approved (%s): %s -> %s", trigger, entry.rel_path, promoted["handbook_path"])

            elif ext == ".pptx":
                target_dir = "KI-Workspace/10_Riesinger-Handbuch/40_Wissen-und-Schulungen"
                dst_pptx = f"{target_dir}/{entry.name}"
                await nc.copy_file(entry.rel_path, dst_pptx)
                await nc.move_file(entry.rel_path, archived_path)
                handled_paths.add(entry.rel_path)

                stem = PurePosixPath(entry.name).stem
                for companion_name in (f"{stem}_Quellen_und_Briefing.md", f"{stem}_Quellen.md"):
                    companion_src = (
                        f"{src_parent}/{companion_name}"
                        if src_parent and src_parent != "."
                        else companion_name
                    )
                    if await nc.exists(companion_src):
                        await nc.copy_file(companion_src, f"{target_dir}/{companion_name}")
                        await nc.move_file(companion_src, f"{approval_dir}/_Abgelegt/{ts_prefix}_{companion_name}")
                        handled_paths.add(companion_src)

                await brain_ingest_path_impl(target_dir, domain="wissen")
                log_rows.append(f"| {ts_human} | `{entry.rel_path}` | {trigger} | `{dst_pptx}` (RAG aktualisiert) |")
                logger.info("Workspace PPTX approved (%s): %s -> %s", trigger, entry.rel_path, dst_pptx)

            elif ext in (".docx", ".odt", ".pdf"):
                target_dir = "KI-Workspace/10_Riesinger-Handbuch/30_Verwaltung-und-Formulare"
                dst_doc = f"{target_dir}/{entry.name}"
                await nc.copy_file(entry.rel_path, dst_doc)
                await nc.move_file(entry.rel_path, archived_path)
                handled_paths.add(entry.rel_path)
                await brain_ingest_path_impl(target_dir, domain="verwaltung")
                log_rows.append(f"| {ts_human} | `{entry.rel_path}` | {trigger} | `{dst_doc}` (RAG aktualisiert) |")
                logger.info("Workspace Admin Doc approved (%s): %s -> %s", trigger, entry.rel_path, dst_doc)
        except Exception as exc:
            logger.exception("Workspace approval processing failed for %s", entry.rel_path)
            log_rows.append(f"| {ts_human} | `{entry.rel_path}` | {trigger} | FEHLER: `{exc}` |")

    await _append_workspace_approval_log(nc, log_rows)


def _is_stable_entry(
    entry: Any,
    seen_snapshots: dict[str, tuple[int, str]],
    active_keys: set[str],
    require_stable_poll: bool,
) -> bool:
    """Ensure uploaded files are complete (non-empty and unchanged across two polls)."""
    if entry.is_dir or _is_ignored_entry_name(entry.name, entry.rel_path):
        return False
    if int(entry.size or 0) <= 0:
        return False
    snap = (int(entry.size), str(entry.last_modified or ""))
    active_keys.add(entry.rel_path)
    if not require_stable_poll:
        return True
    prev = seen_snapshots.get(entry.rel_path)
    seen_snapshots[entry.rel_path] = snap
    return prev is not None and prev == snap


async def run_watcher_tick(
    nc: NextcloudClient,
    nc_hr: NextcloudClient,
    seen_snapshots: dict[str, tuple[int, str]],
    *,
    require_stable_poll: bool = True,
) -> list[str]:
    """Run one inbox + approval poll cycle; returns list of spawned job_ids."""
    spawned: list[str] = []
    active_keys: set[str] = set()
    ts_prefix = dt.datetime.now().strftime("%Y%m%d_%H%M%S")

    for folder, kind in INBOX_ROUTES:
        try:
            entries = await nc.propfind_list(folder, depth=1)
            for entry in entries:
                if not _is_stable_entry(entry, seen_snapshots, active_keys, require_stable_poll):
                    continue
                dst = f"{folder}/_Verarbeitet/{ts_prefix}_{entry.name}"
                if kind == "scribe":
                    job = create_job(
                        "scribe",
                        {"nc_source_path": dst, "title_hint": PurePosixPath(entry.name).stem},
                    )
                    await nc.move_file(entry.rel_path, dst)
                    asyncio.create_task(run_scribe_job(job))
                    spawned.append(job.job_id)
                elif kind == "admin_doc":
                    text = await nc.extract_text(entry.rel_path, max_chars=8000)
                    raw_payload = {
                        "doc_type": "mitarbeiter_aushang",
                        "title_hint": PurePosixPath(entry.name).stem,
                        "instructions": text,
                    }
                    job = create_job("admin_doc", dict(raw_payload))
                    await nc.move_file(entry.rel_path, dst)
                    asyncio.create_task(run_admin_doc_job(job, raw_params=raw_payload))
                    spawned.append(job.job_id)
                elif kind == "presentation":
                    text = await nc.extract_text(entry.rel_path, max_chars=4000)
                    job = create_job(
                        "presentation",
                        {
                            "topic": PurePosixPath(entry.name).stem.replace("-", " ").replace("_", " "),
                            "extra_notes": text,
                            "slide_count": 7,
                        },
                    )
                    await nc.move_file(entry.rel_path, dst)
                    asyncio.create_task(run_presentation_job(job))
                    spawned.append(job.job_id)
                seen_snapshots.pop(entry.rel_path, None)
        except Exception as exc:
            logger.debug("Inbox watcher check for %s: %s", folder, exc)

    for folder, forced_mode in HR_ROUTES:
        try:
            entries = await nc_hr.propfind_list(folder, depth=1)
            for entry in entries:
                if not _is_stable_entry(entry, seen_snapshots, active_keys, require_stable_poll):
                    continue
                dst = f"KI-Verwaltung/00_Personal-Inbox/_Verarbeitet/{ts_prefix}_{entry.name}"
                job = create_job(
                    "personal_inbox",
                    {"nc_source_path": dst, "forced_mode": forced_mode},
                )
                await nc_hr.move_file(entry.rel_path, dst)
                seen_snapshots.pop(entry.rel_path, None)
                logger.info("Personal-Inbox file picked up: %s -> %s (mode=%s)", entry.rel_path, dst, forced_mode)
                asyncio.create_task(run_personal_inbox_job(job))
                spawned.append(job.job_id)
        except Exception as exc:
            logger.debug("HR Inbox watcher check for %s: %s", folder, exc)

    for stale_key in list(seen_snapshots):
        if stale_key not in active_keys:
            seen_snapshots.pop(stale_key, None)

    await process_workspace_approvals(nc)
    return spawned


async def inbox_watcher_loop(stop_event: asyncio.Event) -> None:
    """Poll KI-Workspace & KI-Verwaltung inboxes + workspace approvals every 20s."""
    nc = get_staff_nc()
    nc_hr = get_hr_nc()

    for hr_dir in (
        "KI-Verwaltung/00_Personal-Inbox/Fuer-Arbeitszeugnis",
        "KI-Verwaltung/00_Personal-Inbox/Fuer-Arbeitsvertrag",
        "KI-Verwaltung/00_Personal-Inbox/Fuer-Stellenbeschreibung",
        "KI-Verwaltung/00_Personal-Inbox/_Verarbeitet",
        "KI-Verwaltung/03_Stellenbeschreibungen-Entwuerfe",
        "KI-Verwaltung/09_Freigegeben-zur-Ablage/_Abgelegt",
        "KI-Verwaltung/09_Freigegeben-zur-Ablage/_Manuell-Pruefen",
        "KI-Verwaltung/90_Vorlagen-und-Checklisten",
    ):
        try:
            await nc_hr.mkcol_p(hr_dir)
        except Exception as exc:
            logger.debug("HR mkcol_p %s: %s", hr_dir, exc)

    try:
        await nc.mkcol_p("KI-Workspace/09_Freigegeben-zur-Ablage/_Abgelegt")
    except Exception as exc:
        logger.debug("Workspace mkcol_p approval dir: %s", exc)

    from apotheken_ai.config import get_settings
    from apotheken_ai.mcp_servers.mcp_content_studio import ensure_content_scaffolds_impl
    from apotheken_ai.orchestrator.workflows.website_bot import sync_website_public_kb

    cfg = get_settings()
    for studio_dir in (
        cfg.content_packs_nc_dir,
        cfg.content_scaffolds_nc_path,
        cfg.voice_sample_nc_path,
        cfg.social_archive_nc_dir,
    ):
        try:
            await nc.mkcol_p(studio_dir)
        except Exception as exc:
            logger.debug("Workspace mkcol_p content studio dir %s: %s", studio_dir, exc)
    try:
        await ensure_content_scaffolds_impl(force=False)
    except Exception as exc:
        logger.debug("Content scaffold bootstrap skipped: %s", exc)

    website_root = cfg.website_kb_nc_path.strip().strip("/")
    for sub in (
        f"{website_root}/01_Eigenmarken-und-PharmaWiki",
        f"{website_root}/02_Fortbildungen-Freigegeben",
        f"{website_root}/03_Lieferzeiten-und-FAQ",
    ):
        try:
            await nc.mkcol_p(sub)
        except Exception as exc:
            logger.debug("Workspace mkcol_p website KB dir %s: %s", sub, exc)

    seen_snapshots: dict[str, tuple[int, str]] = {}
    last_cleanup = time.monotonic()
    last_website_sync = 0.0

    while not stop_event.is_set():
        await run_watcher_tick(nc, nc_hr, seen_snapshots, require_stable_poll=True)

        now_mono = time.monotonic()
        if (now_mono - last_website_sync) >= 60.0:
            try:
                await sync_website_public_kb(force_rag_refresh=False)
            except Exception as exc:
                logger.warning("Periodic website public KB sync failed: %s", exc)
            last_website_sync = now_mono

        if (now_mono - last_cleanup) >= 1800.0:
            try:
                cleanup_expired_jobs()
            except Exception as exc:
                logger.debug("Periodic job retention cleanup failed: %s", exc)
            last_cleanup = now_mono

        try:
            await asyncio.wait_for(stop_event.wait(), timeout=20.0)
        except asyncio.TimeoutError:
            continue
