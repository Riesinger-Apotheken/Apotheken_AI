from __future__ import annotations

import logging
import re
import uuid
from pathlib import PurePosixPath
from typing import Any

from mcp.server.mcpserver import MCPServer
from qdrant_client import AsyncQdrantClient, models

from apotheken_ai.clients.model_router import ModelRouter
from apotheken_ai.clients.nextcloud import NextcloudClient, extract_text_from_bytes
from apotheken_ai.config import Settings, get_settings

logger = logging.getLogger(__name__)
mcp = MCPServer("mcp-brain-rag")

SUPPORTED_RAG_EXTS = {".md", ".txt", ".doc", ".docx", ".odt", ".pdf", ".pptx"}
FRONTMATTER_RE = re.compile(r"^---\s*\n(.*?)\n---\s*\n", flags=re.DOTALL)


def _chunk_text(text: str, chunk_size: int = 700, overlap: int = 120) -> list[str]:
    clean = re.sub(r"\n{3,}", "\n\n", text.strip())
    if not clean:
        return []
    chunks: list[str] = []
    start = 0
    while start < len(clean):
        end = min(len(clean), start + chunk_size)
        if end < len(clean):
            nl = clean.rfind("\n", start + chunk_size // 2, end)
            if nl > start:
                end = nl
        piece = clean[start:end].strip()
        if piece:
            chunks.append(piece)
        if end >= len(clean):
            break
        start = max(end - overlap, start + 1)
    return chunks


def _deterministic_point_id(nc_path: str, chunk_idx: int) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"riesinger-nc://{nc_path}#chunk-{chunk_idx}"))


def _parse_frontmatter(text: str) -> dict[str, Any]:
    m = FRONTMATTER_RE.match(text)
    if not m:
        return {}
    meta: dict[str, Any] = {}
    for line in m.group(1).splitlines():
        if ":" not in line:
            continue
        k, v = line.split(":", 1)
        k = k.strip()
        v = v.strip().strip('"').strip("'")
        if v.startswith("[") and v.endswith("]"):
            meta[k] = [x.strip().strip('"').strip("'") for x in v[1:-1].split(",") if x.strip()]
        else:
            meta[k] = v
    return meta


async def ensure_collection(settings: Settings | None = None) -> AsyncQdrantClient:
    cfg = settings or get_settings()
    client = AsyncQdrantClient(url=cfg.qdrant_url)
    exists = await client.collection_exists(cfg.qdrant_collection)
    if not exists:
        await client.create_collection(
            collection_name=cfg.qdrant_collection,
            vectors_config=models.VectorParams(
                size=cfg.lemonade_embed_dim,
                distance=models.Distance.COSINE,
            ),
        )
        for field_name in ("roles", "status", "domain", "nc_path"):
            await client.create_payload_index(
                collection_name=cfg.qdrant_collection,
                field_name=field_name,
                field_schema=models.PayloadSchemaType.KEYWORD,
            )
    return client


async def brain_ingest_path_impl(
    nc_path: str,
    roles: list[str] | None = None,
    domain: str = "allgemein",
    default_status: str = "verified",
    max_files: int = 120,
) -> dict[str, Any]:
    settings = get_settings()
    nc = NextcloudClient(settings)
    router = ModelRouter(settings)
    qdrant = await ensure_collection(settings)
    base_roles = roles or ["Mitarbeiter"]

    try:
        files = await nc.walk_files(nc_path, max_files=max_files)
        if not files and await nc.exists(nc_path):
            # Single file path
            entries = await nc.propfind_list(str(PurePosixPath(nc_path).parent), depth=1)
            files = [e for e in entries if e.rel_path == nc_path and not e.is_dir]

        indexed_files = 0
        indexed_chunks = 0
        skipped: list[str] = []

        for entry in files:
            ext = PurePosixPath(entry.rel_path).suffix.lower()
            if ext not in SUPPORTED_RAG_EXTS:
                continue
            try:
                raw = await nc.download_bytes(entry.rel_path)
                text = extract_text_from_bytes(raw, ext)
            except Exception as exc:
                skipped.append(f"{entry.rel_path}: {exc}")
                continue

            if len(text.strip()) < 30:
                continue

            fm = _parse_frontmatter(text) if ext == ".md" else {}
            doc_roles = fm.get("roles") or base_roles
            if isinstance(doc_roles, str):
                doc_roles = [doc_roles]
            doc_status = fm.get("status") or default_status
            doc_domain = fm.get("category") or domain

            chunks = _chunk_text(text)
            if not chunks:
                continue

            try:
                vectors = await router.embed(chunks)
            except Exception as exc:
                skipped.append(f"{entry.rel_path}: embed error: {exc}")
                continue
            points = [
                models.PointStruct(
                    id=_deterministic_point_id(entry.rel_path, idx),
                    vector=vec,
                    payload={
                        "nc_path": entry.rel_path,
                        "filename": entry.name,
                        "roles": doc_roles,
                        "status": doc_status,
                        "domain": doc_domain,
                        "chunk_idx": idx,
                        "text": chunk,
                    },
                )
                for idx, (chunk, vec) in enumerate(zip(chunks, vectors))
            ]
            await qdrant.upsert(collection_name=settings.qdrant_collection, points=points)
            indexed_files += 1
            indexed_chunks += len(points)

        return {
            "nc_path": nc_path,
            "indexed_files": indexed_files,
            "indexed_chunks": indexed_chunks,
            "skipped": skipped[:10],
        }
    finally:
        await qdrant.close()


async def brain_query_impl(
    question: str,
    user_roles: list[str] | None = None,
    domain: str = "",
    status: str = "verified",
    top_k: int = 5,
) -> list[dict[str, Any]]:
    settings = get_settings()
    router = ModelRouter(settings)
    qdrant = await ensure_collection(settings)
    allowed_roles = list(set((user_roles or []) + ["alle", "Mitarbeiter"]))

    try:
        qvec = (await router.embed([question]))[0]
        must_filters: list[models.Condition] = [
            models.FieldCondition(key="roles", match=models.MatchAny(any=allowed_roles)),
        ]
        if status:
            must_filters.append(
                models.FieldCondition(key="status", match=models.MatchValue(value=status))
            )
        if domain:
            must_filters.append(
                models.FieldCondition(key="domain", match=models.MatchValue(value=domain))
            )

        res = await qdrant.query_points(
            collection_name=settings.qdrant_collection,
            query=qvec,
            query_filter=models.Filter(must=must_filters),
            limit=max(12, top_k * 3),
            with_payload=True,
        )
        hits = res.points or []
        if not hits:
            return []

        docs = [h.payload.get("text", "") for h in hits]
        top_indices = await router.rerank(question, docs, top_n=top_k)

        out: list[dict[str, Any]] = []
        for idx in top_indices:
            if 0 <= idx < len(hits):
                p = hits[idx].payload or {}
                out.append(
                    {
                        "nc_path": p.get("nc_path", ""),
                        "filename": p.get("filename", ""),
                        "domain": p.get("domain", ""),
                        "score": round(float(hits[idx].score), 4),
                        "excerpt": p.get("text", ""),
                    }
                )
        return out
    finally:
        await qdrant.close()


@mcp.tool()
async def brain_ingest_path(
    nc_path: str,
    roles: list[str] | None = None,
    domain: str = "allgemein",
    default_status: str = "verified",
) -> dict[str, Any]:
    """Index files from a Nextcloud folder into the local Qdrant Brain using Lemonade embeddings."""
    return await brain_ingest_path_impl(
        nc_path=nc_path,
        roles=roles,
        domain=domain,
        default_status=default_status,
    )


@mcp.tool()
async def brain_query(
    question: str,
    user_roles: list[str] | None = None,
    domain: str = "",
    top_k: int = 5,
) -> list[dict[str, Any]]:
    """Query the Nextcloud Brain with role-based access filtering and BGE reranking."""
    return await brain_query_impl(
        question=question,
        user_roles=user_roles,
        domain=domain,
        top_k=top_k,
    )
