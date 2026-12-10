from __future__ import annotations

import asyncio
import io
import re
import struct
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
OC_NS = {"d": "DAV:", "oc": "http://owncloud.org/ns"}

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
    ".Collectives/Riesinger-Handbuch/",
    "Collectives/Riesinger-Handbuch/",
    "Kollektive/Riesinger-Handbuch/",
)

WRITABLE_HR_ONLY_PREFIXES = ("KI-Verwaltung/",)


@dataclass
class NCEntry:
    href: str
    rel_path: str
    name: str
    is_dir: bool
    size: int = 0
    last_modified: str = ""
    content_type: str = ""
    file_id: str = ""
    tags: tuple[str, ...] = ()


class NextcloudClient:
    """Pooled async WebDAV client enforcing strict staff vs HR Nextcloud compartments."""

    def __init__(self, settings: Settings | None = None, allow_verwaltung: bool = False) -> None:
        self.settings = settings or get_settings()
        self.allow_verwaltung = allow_verwaltung
        self.base_url = self.settings.nextcloud_url.rstrip("/")
        if allow_verwaltung and self.settings.nextcloud_hr_password:
            self.user = self.settings.nextcloud_hr_user
            password = self.settings.nextcloud_hr_password
        else:
            self.user = self.settings.nextcloud_user
            password = self.settings.nextcloud_password
        self.dav_prefix = f"/remote.php/dav/files/{urllib.parse.quote(self.user)}"
        self.auth = httpx.BasicAuth(self.user, password)
        self._http: httpx.AsyncClient | None = None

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
        if self.allow_verwaltung:
            if first_seg and first_seg != "ki-verwaltung":
                raise PermissionError(
                    f"Access denied by HR isolation guardrail: HR client cannot access '{norm}'."
                )
        elif first_seg in FORBIDDEN_STAFF_ONLY:
            raise PermissionError(
                f"Access denied by HR compartment guardrail: '{norm}' requires allow_verwaltung=True."
            )
        return norm

    def _assert_writable(self, norm_path: str) -> None:
        allowed = WRITABLE_HR_ONLY_PREFIXES if self.allow_verwaltung else WRITABLE_STAFF_PREFIXES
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

    def _get_http(self) -> httpx.AsyncClient:
        if self._http is None or self._http.is_closed:
            self._http = httpx.AsyncClient(
                auth=self.auth,
                timeout=120.0,
                follow_redirects=True,
                limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
            )
        return self._http

    async def aclose(self) -> None:
        if self._http is not None and not self._http.is_closed:
            await self._http.aclose()
            self._http = None

    async def ping(self) -> bool:
        client = self._get_http()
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
            '<d:propfind xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns"><d:prop>'
            "<d:resourcetype/><d:getcontentlength/><d:getlastmodified/><d:getcontenttype/>"
            "<oc:fileid/><oc:tags/>"
            "</d:prop></d:propfind>"
        )
        client = self._get_http()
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
            fid_el = prop.find("oc:fileid", OC_NS)
            tags_el = prop.find("oc:tags", OC_NS)
            tags = (
                tuple(
                    t.text.strip()
                    for t in tags_el.findall("oc:tag", OC_NS)
                    if t.text and t.text.strip()
                )
                if tags_el is not None
                else ()
            )
            entries.append(
                NCEntry(
                    href=href_el.text,
                    rel_path=rel,
                    name=PurePosixPath(rel).name,
                    is_dir=is_dir,
                    size=int(size_el.text) if size_el is not None and size_el.text else 0,
                    last_modified=mod_el.text if mod_el is not None and mod_el.text else "",
                    content_type=ct_el.text if ct_el is not None and ct_el.text else "",
                    file_id=fid_el.text.strip() if fid_el is not None and fid_el.text else "",
                    tags=tags,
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
                if item.name.startswith(".") or item.name in (
                    "_Verarbeitet",
                    "_Abgelegt",
                    "_Manuell-Pruefen",
                ):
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
        client = self._get_http()
        resp = await client.request(
            "PROPFIND",
            self._dav_url(norm, is_dir=False),
            headers={"Depth": "0"},
        )
        return resp.status_code in (200, 207)

    async def download_bytes(self, rel_path: str) -> bytes:
        norm = self._normalize_rel(rel_path)
        client = self._get_http()
        resp = await client.get(self._dav_url(norm, is_dir=False))
        if resp.status_code == 404:
            raise FileNotFoundError(f"Nextcloud file not found: {norm}")
        resp.raise_for_status()
        return resp.content

    async def extract_text(self, rel_path: str, max_chars: int = 80000) -> str:
        norm = self._normalize_rel(rel_path)
        raw = await self.download_bytes(norm)
        ext = PurePosixPath(norm).suffix.lower()
        text = await asyncio.to_thread(extract_text_from_bytes, raw, ext)
        if len(text) > max_chars:
            return text[:max_chars] + "\n\n[... gekürzt wegen Länge ...]"
        return text

    async def mkcol_p(self, rel_dir: str) -> None:
        norm = self._normalize_rel(rel_dir)
        self._assert_writable(norm)
        parts = norm.split("/")
        client = self._get_http()
        for i in range(1, len(parts) + 1):
            sub = "/".join(parts[:i])
            if sub.lower() == ".collectives":
                continue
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
        client = self._get_http()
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
        client = self._get_http()
        resp = await client.request(
            "MOVE",
            self._dav_url(src_norm, is_dir=False),
            headers={"Destination": self._dav_url(dst_norm, is_dir=False), "Overwrite": "T"},
        )
        resp.raise_for_status()
        return dst_norm

    async def copy_file(self, src_rel_path: str, dst_rel_path: str) -> str:
        src_norm = self._normalize_rel(src_rel_path)
        dst_norm = self._normalize_rel(dst_rel_path)
        self._assert_writable(dst_norm)
        parent = str(PurePosixPath(dst_norm).parent)
        if parent and parent != ".":
            await self.mkcol_p(parent)
        client = self._get_http()
        resp = await client.request(
            "COPY",
            self._dav_url(src_norm, is_dir=False),
            headers={"Destination": self._dav_url(dst_norm, is_dir=False), "Overwrite": "T"},
        )
        resp.raise_for_status()
        return dst_norm

    async def delete_file(self, rel_path: str) -> None:
        norm = self._normalize_rel(rel_path)
        self._assert_writable(norm)
        client = self._get_http()
        resp = await client.request("DELETE", self._dav_url(norm, is_dir=False))
        if resp.status_code not in (200, 204, 404):
            resp.raise_for_status()


def _parse_ole_streams(data: bytes) -> dict[str, bytes]:
    """Read OLE2 / MS-CFB streams from legacy binary Office files (.doc)."""
    if data[:8] != b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":
        raise ValueError("Keine gültige OLE2-Datei")
    sec_shift = struct.unpack_from("<H", data, 30)[0]
    mini_shift = struct.unpack_from("<H", data, 32)[0]
    sec_size = 1 << sec_shift
    mini_size = 1 << mini_shift
    num_fat = struct.unpack_from("<I", data, 44)[0]
    dir_start = struct.unpack_from("<I", data, 48)[0]
    mini_cutoff = struct.unpack_from("<I", data, 56)[0]
    minifat_start = struct.unpack_from("<I", data, 60)[0]
    num_minifat = struct.unpack_from("<I", data, 64)[0]
    difat_start = struct.unpack_from("<I", data, 68)[0]
    num_difat = struct.unpack_from("<I", data, 72)[0]

    def sec_offset(sid: int) -> int:
        return (sid + 1) * sec_size

    difat = list(struct.unpack_from("<109I", data, 76))
    cur = difat_start
    for _ in range(num_difat):
        if cur >= 0xFFFFFFFE:
            break
        off = sec_offset(cur)
        entries = struct.unpack_from(f"<{sec_size // 4}I", data, off)
        difat.extend(entries[:-1])
        cur = entries[-1]
    difat = [x for x in difat if x < 0xFFFFFFFE][:num_fat]

    fat: list[int] = []
    for fsid in difat:
        off = sec_offset(fsid)
        fat.extend(struct.unpack_from(f"<{sec_size // 4}I", data, off))

    def read_chain(start_sid: int) -> bytes:
        out = bytearray()
        sid = start_sid
        seen: set[int] = set()
        while sid < 0xFFFFFFFE and sid not in seen and sid < len(fat):
            seen.add(sid)
            off = sec_offset(sid)
            out.extend(data[off : off + sec_size])
            sid = fat[sid]
        return bytes(out)

    dir_bytes = read_chain(dir_start)
    minifat_bytes = (
        read_chain(minifat_start) if num_minifat and minifat_start < 0xFFFFFFFE else b""
    )
    minifat = (
        list(struct.unpack_from(f"<{len(minifat_bytes) // 4}I", minifat_bytes))
        if minifat_bytes
        else []
    )

    dir_entries: list[tuple[str, int, int, int]] = []
    for off in range(0, len(dir_bytes), 128):
        chunk = dir_bytes[off : off + 128]
        if len(chunk) < 128:
            break
        name_len = struct.unpack_from("<H", chunk, 64)[0]
        obj_type = chunk[66]
        if obj_type == 0 or name_len < 2:
            continue
        name = chunk[: name_len - 2].decode("utf-16le", errors="ignore")
        start_sid = struct.unpack_from("<I", chunk, 116)[0]
        size = struct.unpack_from("<I", chunk, 120)[0]
        dir_entries.append((name, obj_type, start_sid, size))

    mini_stream = b""
    for _, obj_type, start_sid, size in dir_entries:
        if obj_type == 5:
            mini_stream = read_chain(start_sid)[:size]
            break

    def read_mini_chain(start_sid: int, size: int) -> bytes:
        out = bytearray()
        sid = start_sid
        seen: set[int] = set()
        while sid < 0xFFFFFFFE and sid not in seen and len(out) < size:
            seen.add(sid)
            off = sid * mini_size
            out.extend(mini_stream[off : off + mini_size])
            sid = minifat[sid] if sid < len(minifat) else 0xFFFFFFFE
        return bytes(out[:size])

    streams: dict[str, bytes] = {}
    for name, obj_type, start_sid, size in dir_entries:
        if obj_type == 2:
            if size < mini_cutoff and mini_stream:
                streams[name] = read_mini_chain(start_sid, size)
            else:
                streams[name] = read_chain(start_sid)[:size]
    return streams


def extract_word97_doc_text(raw: bytes) -> str:
    """Extract clean text from Word 97-2003 (.doc) via FIB/CLX piece table, with fallback."""
    try:
        streams = _parse_ole_streams(raw)
        wdoc = streams["WordDocument"]
        flags = struct.unpack_from("<H", wdoc, 0x000A)[0]
        tbl_name = "1Table" if (flags & 0x0200) else "0Table"
        tbl = streams[tbl_name]
        fc_clx, lcb_clx = struct.unpack_from("<II", wdoc, 0x01A2)
        clx = tbl[fc_clx : fc_clx + lcb_clx]
        pos = 0
        while pos < len(clx) and clx[pos] == 0x01:
            cb = struct.unpack_from("<H", clx, pos + 1)[0]
            pos += 3 + cb
        if pos >= len(clx) or clx[pos] != 0x02:
            raise ValueError("Missing Pcdt in CLX")
        lcb = struct.unpack_from("<I", clx, pos + 1)[0]
        plc = clx[pos + 5 : pos + 5 + lcb]
        n = (lcb - 4) // 12
        cps = [struct.unpack_from("<I", plc, i * 4)[0] for i in range(n + 1)]
        pieces: list[str] = []
        pcd_base = (n + 1) * 4
        for i in range(n):
            fc_raw = struct.unpack_from("<I", plc, pcd_base + i * 8 + 2)[0]
            is_ansi = bool(fc_raw & 0x40000000)
            fc = fc_raw & 0x3FFFFFFF
            char_count = cps[i + 1] - cps[i]
            if is_ansi:
                byte_off = fc // 2
                pieces.append(wdoc[byte_off : byte_off + char_count].decode("cp1252", errors="replace"))
            else:
                pieces.append(wdoc[fc : fc + char_count * 2].decode("utf-16le", errors="replace"))
        txt = "".join(pieces)
        for ch in ("\r", "\x07", "\x0b"):
            txt = txt.replace(ch, "\n")
        cleaned = "\n".join(
            line.strip()
            for line in txt.splitlines()
            if line.strip()
            and not line.strip().startswith("EMBED ")
            and "\x13" not in line
            and "\x15" not in line
        )
        if cleaned:
            return cleaned
    except Exception:
        pass

    # Fallback: UTF-16LE / CP1252 printable runs (e.g., RTF-in-.doc or unusual Word docs)
    if raw.lstrip().startswith(b"{\\rtf"):
        text = re.sub(r"\\[a-z]+\d* ?|[{}]", "", raw.decode("cp1252", errors="ignore"))
        return "\n".join(line.strip() for line in text.splitlines() if line.strip())

    runs = [
        m.group(0).decode("utf-16le", errors="ignore").replace("\r", "\n")
        for m in re.finditer(rb"(?:[^\x00-\x08\x0b\x0c\x0e-\x1f]\x00){8,}", raw)
    ]
    noise = ("Normal.dot", "WW8Num", "Microsoft", "WordDocument", "Root Entry", "Times New Roman")
    filtered = [r.strip() for r in runs if not any(n in r for n in noise) and len(r.strip()) > 10]
    if filtered:
        return "\n".join(filtered)
    raise ValueError("Text aus .doc-Datei konnte nicht extrahiert werden.")


def extract_text_from_bytes(raw: bytes, ext: str) -> str:
    """Extract clean plain text from .md, .txt, .doc, .docx, .odt, .pdf, .pptx."""
    if ext in (".md", ".txt", ".csv", ".yaml", ".yml", ".json"):
        for enc in ("utf-8", "cp1252", "latin-1"):
            try:
                return raw.decode(enc)
            except UnicodeDecodeError:
                continue
        return raw.decode("utf-8", errors="replace")

    if ext == ".doc":
        return extract_word97_doc_text(raw)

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
