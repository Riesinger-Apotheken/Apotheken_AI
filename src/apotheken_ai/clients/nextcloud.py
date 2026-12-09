from __future__ import annotations

import io
import urllib.parse
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass
from pathlib import PurePosixPath

import httpx
from docx import Document as DocxDocument
from pptx import Presentation
from pypdf import PdfReader

from apotheken_ai.config import Settings, get_settings

DAV_NS = {"d": "DAV:"}

FORBIDDEN_ALWAYS = (
    "apothekenverwaltung",
    "martinus",
    "cosmas",
    "rathaus",
    "buttenwiesen",
    "gundelfingen",
)

FORBIDDEN_STAFF_ONLY = ("ki-verwaltung",)

WRITABLE_STAFF_PREFIXES = (
    "KI-Workspace/",
    "Riesinger-Handbuch/",
    "Collectives/Riesinger-Handbuch/",
    "Kollektive/Riesinger-Handbuch/",
)

WRITABLE_VERWALTUNG_PREFIXES = WRITABLE_STAFF_PREFIXES + ("KI-Verwaltung/",)


@dataclass
class NCEntry:
    href: str
    rel_path: str
    name: str
    is_dir: bool
    size: int = 0
    last_modified: str = ""
    content_type: str = ""


class NextcloudClient:
    """Async WebDAV client for Nextcloud with code-enforced isolation guardrails."""

    def __init__(self, settings: Settings | None = None, allow_verwaltung: bool = False) -> None:
        self.settings = settings or get_settings()
        self.allow_verwaltung = allow_verwaltung
        self.base_url = self.settings.nextcloud_url.rstrip("/")
        self.user = self.settings.nextcloud_user
        self.dav_prefix = f"/remote.php/dav/files/{urllib.parse.quote(self.user)}"
        self.auth = httpx.BasicAuth(self.user, self.settings.nextcloud_password)

    def _normalize_rel(self, rel_path: str) -> str:
        cleaned = rel_path.strip().lstrip("/")
        # Prevent path traversal
        parts = []
        for part in PurePosixPath(cleaned).parts:
            if part in ("", "."):
                continue
            if part == "..":
                raise PermissionError(f"Path traversal forbidden: {rel_path}")
            parts.append(part)
        norm = "/".join(parts)
        first_seg = parts[0].lower() if parts else ""
        if first_seg in FORBIDDEN_ALWAYS:
            raise PermissionError(
                f"Access denied by security guardrail: '{norm}' is outside permitted Brain scope."
            )
        if not self.allow_verwaltung and first_seg in FORBIDDEN_STAFF_ONLY:
            raise PermissionError(
                f"Access denied by HR compartment guardrail: '{norm}' requires allow_verwaltung=True."
            )
        return norm

    def _assert_writable(self, norm_path: str) -> None:
        allowed = WRITABLE_VERWALTUNG_PREFIXES if self.allow_verwaltung else WRITABLE_STAFF_PREFIXES
        if not any(norm_path == p.rstrip("/") or norm_path.startswith(p) for p in allowed):
            raise PermissionError(
                f"Write denied by security guardrail: '{norm_path}' is read-only. "
                f"Writes are restricted to {allowed}."
            )

    def _dav_url(self, norm_path: str, is_dir: bool = False) -> str:
        encoded = "/".join(urllib.parse.quote(seg, safe="") for seg in norm_path.split("/") if seg)
        suffix = f"/{encoded}" if encoded else ""
        if is_dir and not suffix.endswith("/"):
            suffix += "/"
        return f"{self.base_url}{self.dav_prefix}{suffix}"

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(auth=self.auth, timeout=120.0, follow_redirects=True)

    async def ping(self) -> bool:
        async with self._client() as client:
            resp = await client.request(
                "PROPFIND",
                self._dav_url("", is_dir=True),
                headers={"Depth": "0"},
            )
            return resp.status_code in (200, 207)

    async def propfind_list(self, rel_path: str = "", depth: int = 1) -> list[NCEntry]:
        norm = self._normalize_rel(rel_path)
        url = self._dav_url(norm, is_dir=True)
        body = (
            '<?xml version="1.0"?>'
            '<d:propfind xmlns:d="DAV:"><d:prop>'
            "<d:resourcetype/><d:getcontentlength/><d:getlastmodified/><d:getcontenttype/>"
            "</d:prop></d:propfind>"
        )
        async with self._client() as client:
            resp = await client.request(
                "PROPFIND",
                url,
                headers={"Depth": str(depth), "Content-Type": "application/xml"},
                content=body,
            )
            if resp.status_code == 404:
                raise FileNotFoundError(f"Nextcloud path not found: {norm}")
            resp.raise_for_status()

        root = ET.fromstring(resp.text)
        entries: list[NCEntry] = []
        base_href_norm = urllib.parse.unquote(self.dav_prefix + (f"/{norm}" if norm else "")).rstrip("/")
        for response_el in root.findall("d:response", DAV_NS):
            href_el = response_el.find("d:href", DAV_NS)
            if href_el is None or not href_el.text:
                continue
            href_decoded = urllib.parse.unquote(href_el.text).rstrip("/")
            if href_decoded == base_href_norm:
                continue
            rel = href_decoded
            if rel.startswith(self.dav_prefix):
                rel = rel[len(self.dav_prefix) :]
            rel = rel.lstrip("/")
            if not rel:
                continue

            propstat = response_el.find("d:propstat", DAV_NS)
            if propstat is None:
                continue
            prop = propstat.find("d:prop", DAV_NS)
            if prop is None:
                continue
            rt = prop.find("d:resourcetype", DAV_NS)
            is_dir = rt is not None and rt.find("d:collection", DAV_NS) is not None
            size_el = prop.find("d:getcontentlength", DAV_NS)
            mod_el = prop.find("d:getlastmodified", DAV_NS)
            ct_el = prop.find("d:getcontenttype", DAV_NS)
            entries.append(
                NCEntry(
                    href=href_el.text,
                    rel_path=rel,
                    name=PurePosixPath(rel).name,
                    is_dir=is_dir,
                    size=int(size_el.text) if size_el is not None and size_el.text else 0,
                    last_modified=mod_el.text if mod_el is not None and mod_el.text else "",
                    content_type=ct_el.text if ct_el is not None and ct_el.text else "",
                )
            )
        return entries

    async def walk_files(self, rel_path: str, max_files: int = 500) -> list[NCEntry]:
        """Recursively list files under a Nextcloud directory."""
        results: list[NCEntry] = []
        queue = [self._normalize_rel(rel_path)]
        while queue and len(results) < max_files:
            current = queue.pop(0)
            try:
                items = await self.propfind_list(current, depth=1)
            except FileNotFoundError:
                continue
            for item in items:
                if item.name.startswith(".") or item.name == "_Verarbeitet":
                    continue
                if item.is_dir:
                    queue.append(item.rel_path)
                else:
                    results.append(item)
                    if len(results) >= max_files:
                        break
        return results

    async def exists(self, rel_path: str) -> bool:
        norm = self._normalize_rel(rel_path)
        async with self._client() as client:
            resp = await client.request(
                "PROPFIND",
                self._dav_url(norm, is_dir=False),
                headers={"Depth": "0"},
            )
            return resp.status_code in (200, 207)

    async def download_bytes(self, rel_path: str) -> bytes:
        norm = self._normalize_rel(rel_path)
        async with self._client() as client:
            resp = await client.get(self._dav_url(norm, is_dir=False))
            if resp.status_code == 404:
                raise FileNotFoundError(f"Nextcloud file not found: {norm}")
            resp.raise_for_status()
            return resp.content

    async def extract_text(self, rel_path: str, max_chars: int = 80000) -> str:
        norm = self._normalize_rel(rel_path)
        raw = await self.download_bytes(norm)
        ext = PurePosixPath(norm).suffix.lower()
        text = extract_text_from_bytes(raw, ext)
        if len(text) > max_chars:
            return text[:max_chars] + "\n\n[... gekürzt wegen Länge ...]"
        return text

    async def mkcol_p(self, rel_dir: str) -> None:
        norm = self._normalize_rel(rel_dir)
        self._assert_writable(norm)
        parts = norm.split("/")
        async with self._client() as client:
            for i in range(1, len(parts) + 1):
                sub = "/".join(parts[:i])
                resp = await client.request("MKCOL", self._dav_url(sub, is_dir=True))
                if resp.status_code not in (201, 405, 301, 302):
                    resp.raise_for_status()

    async def upload_bytes(
        self, rel_path: str, data: bytes, content_type: str = "application/octet-stream"
    ) -> str:
        norm = self._normalize_rel(rel_path)
        self._assert_writable(norm)
        parent = str(PurePosixPath(norm).parent)
        if parent and parent != ".":
            await self.mkcol_p(parent)
        async with self._client() as client:
            resp = await client.put(
                self._dav_url(norm, is_dir=False),
                content=data,
                headers={"Content-Type": content_type},
            )
            resp.raise_for_status()
        return norm

    async def upload_markdown(self, rel_path: str, text: str) -> str:
        return await self.upload_bytes(
            rel_path,
            text.encode("utf-8"),
            content_type="text/markdown; charset=utf-8",
        )

    async def move_file(self, src_rel_path: str, dst_rel_path: str) -> str:
        src_norm = self._normalize_rel(src_rel_path)
        dst_norm = self._normalize_rel(dst_rel_path)
        self._assert_writable(src_norm)
        self._assert_writable(dst_norm)
        parent = str(PurePosixPath(dst_norm).parent)
        if parent and parent != ".":
            await self.mkcol_p(parent)
        async with self._client() as client:
            resp = await client.request(
                "MOVE",
                self._dav_url(src_norm, is_dir=False),
                headers={"Destination": self._dav_url(dst_norm, is_dir=False), "Overwrite": "T"},
            )
            resp.raise_for_status()
        return dst_norm


def extract_text_from_bytes(raw: bytes, ext: str) -> str:
    """Extract clean plain text from .md, .txt, .docx, .odt, .pdf, .pptx."""
    if ext in (".md", ".txt", ".csv", ".yaml", ".yml", ".json"):
        for enc in ("utf-8", "cp1252", "latin-1"):
            try:
                return raw.decode(enc)
            except UnicodeDecodeError:
                continue
        return raw.decode("utf-8", errors="replace")

    if ext == ".docx":
        doc = DocxDocument(io.BytesIO(raw))
        parts = [p.text.strip() for p in doc.paragraphs if p.text.strip()]
        for table in doc.tables:
            for row in table.rows:
                row_txt = " | ".join(c.text.strip().replace("\n", " ") for c in row.cells)
                if row_txt.strip(" |"):
                    parts.append(row_txt)
        return "\n".join(parts)

    if ext == ".odt":
        with zipfile.ZipFile(io.BytesIO(raw)) as zf:
            xml_bytes = zf.read("content.xml")
        root = ET.fromstring(xml_bytes)
        lines: list[str] = []
        for el in root.iter():
            tag = el.tag.split("}")[-1]
            if tag in ("p", "h", "list-item"):
                txt = "".join(el.itertext()).strip()
                if txt:
                    lines.append(txt)
        return "\n".join(lines)

    if ext == ".pdf":
        reader = PdfReader(io.BytesIO(raw))
        pages = []
        for idx, page in enumerate(reader.pages, start=1):
            t = (page.extract_text() or "").strip()
            if t:
                pages.append(f"--- Seite {idx} ---\n{t}")
        return "\n\n".join(pages)

    if ext == ".pptx":
        prs = Presentation(io.BytesIO(raw))
        slides_txt = []
        for idx, slide in enumerate(prs.slides, start=1):
            items = []
            for shape in slide.shapes:
                if shape.has_text_frame:
                    t = shape.text_frame.text.strip()
                    if t:
                        items.append(t)
                elif shape.has_table:
                    for row in shape.table.rows:
                        r_txt = " | ".join(c.text.strip().replace("\n", " ") for c in row.cells)
                        if r_txt.strip(" |"):
                            items.append(r_txt)
            if slide.has_notes_slide and slide.notes_slide.notes_text_frame:
                notes = slide.notes_slide.notes_text_frame.text.strip()
                if notes:
                    items.append(f"[Notizen]: {notes}")
            if items:
                slides_txt.append(f"--- Folie {idx} ---\n" + "\n".join(items))
        return "\n\n".join(slides_txt)

    raise ValueError(f"Nicht unterstütztes Dateiformat für Textextraktion: {ext}")
