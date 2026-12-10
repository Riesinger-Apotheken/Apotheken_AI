#!/usr/bin/env python3
"""Deterministic, non-AI Human-in-the-Loop HR approval filer for Nextcloud (pve-intern).

Detects approved HR documents in Group Folder 13 (KI-Verwaltung) via:
1. Drag & Drop into KI-Verwaltung/09_Freigegeben-zur-Ablage/
2. Nextcloud System-Tag 'Freigegeben' on files in:
   - 01_Arbeitsvertraege-Entwuerfe/
   - 02_Arbeitszeugnisse-Entwuerfe/
   - 03_Stellenbeschreibungen-Entwuerfe/
   - 09_Freigegeben-zur-Ablage/

Files them non-destructively into GF 1 (Apothekenverwaltung/Personal/<Employee>/)
using Docker CLI + Postgres queries without granting any AI agent access to GF 1.
"""

from __future__ import annotations

import argparse
import datetime as dt
import io
import json
import re
import subprocess
import sys
import time
import unicodedata
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any

NC_CONTAINER = "nextcloud-aio-nextcloud"
DB_CONTAINER = "nextcloud-aio-database"
DB_USER = "oc_nextcloud"
DB_NAME = "nextcloud_database"

GF1_PERSONAL_ROOT = "/mnt/ncdata/__groupfolders/1/Personal"
GF13_BASE = "/mnt/ncdata/__groupfolders/13"
GF13_APPROVAL_REL = "files/09_Freigegeben-zur-Ablage"
GF13_ARCHIVED_REL = "files/09_Freigegeben-zur-Ablage/_Abgelegt"
GF13_MANUAL_REL = "files/09_Freigegeben-zur-Ablage/_Manuell-Pruefen"
GF13_LOG_REL = "files/09_Freigegeben-zur-Ablage/_Ablage-Protokoll.md"

IGNORED_PERSONAL_DIRS = {
    "ausfahrer",
    "bilder",
    "hospitationsvertraege",
    "konzept",
}

GENERIC_NAME_STOPWORDS = {
    "arbeitnehmer",
    "arbeitnehmerin",
    "arbeitgeber",
    "apotheke",
    "apotheken",
    "riesinger",
    "damen",
    "herren",
    "mitarbeiter",
    "mitarbeiterin",
    "unbekannt",
    "vorname",
    "nachname",
    "stelleninhaber",
    "stelleninhaberin",
    "filialleitung",
    "apotheker",
    "apothekerin",
    "pta",
    "pka",
}

DOC_KIND_LABELS = {
    "stellenbeschreibung": "Stellenbeschreibung",
    "arbeitsvertrag": "Arbeitsvertrag",
    "arbeitszeugnis": "Arbeitszeugnis",
    "zwischenzeugnis": "Zwischenzeugnis",
}


@dataclass
class CandidateFile:
    rel_path: str  # e.g. files/03_Stellenbeschreibungen-Entwuerfe/foo.docx
    name: str
    trigger: str
    file_id: str | None = None
    tag_id: str | None = None


def _run(cmd: list[str], stdin_data: bytes | str | None = None, text: bool = True) -> bytes | str:
    res = subprocess.run(
        cmd,
        input=stdin_data,
        capture_output=True,
        text=text,
        check=True,
    )
    return res.stdout


def _nc_php(code: str, stdin_obj: Any = None) -> str:
    payload = json.dumps(stdin_obj, ensure_ascii=False) if stdin_obj is not None else None
    out = _run(
        ["docker", "exec", "-i", "--user", "www-data", NC_CONTAINER, "php", "-r", code],
        stdin_data=payload,
        text=True,
    )
    assert isinstance(out, str)
    return out


def _nc_read_bytes(abs_path: str) -> bytes:
    out = _run(
        ["docker", "exec", "--user", "www-data", NC_CONTAINER, "cat", abs_path],
        text=False,
    )
    assert isinstance(out, bytes)
    return out


def _psql_query(sql: str) -> list[list[str]]:
    out = _run(
        [
            "docker",
            "exec",
            DB_CONTAINER,
            "psql",
            "-U",
            DB_USER,
            "-d",
            DB_NAME,
            "-AtF",
            "\t",
            "-c",
            sql,
        ],
        text=True,
    )
    assert isinstance(out, str)
    rows: list[list[str]] = []
    for line in out.splitlines():
        if line.strip():
            rows.append(line.split("\t"))
    return rows


def normalize_tokens(text: str) -> list[str]:
    s = (text or "").strip().lower()
    s = (
        s.replace("ä", "ae")
        .replace("ö", "oe")
        .replace("ü", "ue")
        .replace("ß", "ss")
    )
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode("ascii")
    return [tok for tok in re.split(r"[^a-z0-9]+", s) if tok]


def is_valid_person_name(name: str) -> bool:
    clean = (name or "").strip()
    if not clean:
        return False
    if any(ch in clean for ch in ("/", "\\", "[", "]", "{", "}")):
        return False
    if ".." in clean or clean.startswith("."):
        return False
    if any(ord(c) < 32 or ord(c) == 127 for c in clean):
        return False
    tokens = normalize_tokens(clean)
    if len(tokens) < 2 or len(tokens) > 5:
        return False
    if any(t in GENERIC_NAME_STOPWORDS for t in tokens):
        return False
    return all(len(t) >= 2 and any(c.isalpha() for c in t) for t in tokens)


def assert_safe_personal_dir(target_folder: str) -> str:
    clean = (target_folder or "").strip()
    if not is_valid_person_name(clean):
        raise ValueError(f"Unsafe target employee folder name rejected: {target_folder!r}")
    dest_path = PurePosixPath(f"{GF1_PERSONAL_ROOT}/{clean}")
    if dest_path.parent != PurePosixPath(GF1_PERSONAL_ROOT):
        raise ValueError(f"Target folder escapes Personal root: {target_folder!r}")
    return clean


def list_gf1_personal_dirs() -> list[str]:
    php_code = r"""
$root = "/mnt/ncdata/__groupfolders/1/Personal";
$dirs = [];
if (is_dir($root)) {
    foreach (scandir($root) as $e) {
        if ($e === "." || $e === "..") continue;
        if (is_dir($root . "/" . $e)) $dirs[] = $e;
    }
}
echo json_encode($dirs, JSON_UNESCAPED_UNICODE);
"""
    raw = _nc_php(php_code)
    return json.loads(raw or "[]")


def list_gf13_approval_folder_files(min_age_seconds: int = 3) -> list[dict[str, Any]]:
    php_code = r"""
$cfg = json_decode(stream_get_contents(STDIN), true);
$dir = $cfg["dir"];
$cutoff = time() - (int)$cfg["min_age"];
$out = [];
if (is_dir($dir)) {
    foreach (scandir($dir) as $e) {
        if ($e === "." || $e === "..") continue;
        if (str_starts_with($e, ".") || str_starts_with($e, "_")) continue;
        if (str_ends_with($e, ".part") || str_contains($e, ".ocTransferId")) continue;
        $full = $dir . "/" . $e;
        if (!is_file($full)) continue;
        $mtime = filemtime($full);
        if ($mtime === false || $mtime > $cutoff) continue;
        $out[] = ["name" => $e, "mtime" => $mtime, "size" => filesize($full)];
    }
}
echo json_encode($out, JSON_UNESCAPED_UNICODE);
"""
    raw = _nc_php(php_code, {"dir": f"{GF13_BASE}/{GF13_APPROVAL_REL}", "min_age": min_age_seconds})
    return json.loads(raw or "[]")


def query_gf13_tagged_files() -> list[tuple[str, str, str]]:
    sql = """
    SELECT CAST(fc.fileid AS VARCHAR), fc.path, CAST(t.id AS VARCHAR)
    FROM oc_filecache fc
    JOIN oc_storages s ON fc.storage = s.numeric_id
    JOIN oc_systemtag_object_mapping m
      ON m.objecttype = 'files' AND m.objectid = CAST(fc.fileid AS VARCHAR)
    JOIN oc_systemtag t ON t.id = m.systemtagid
    WHERE s.id = 'local::/mnt/ncdata/__groupfolders/13/'
      AND LOWER(t.name) = 'freigegeben'
      AND (
        fc.path LIKE 'files/01_Arbeitsvertraege-Entwuerfe/%'
        OR fc.path LIKE 'files/02_Arbeitszeugnisse-Entwuerfe/%'
        OR fc.path LIKE 'files/03_Stellenbeschreibungen-Entwuerfe/%'
        OR fc.path LIKE 'files/09_Freigegeben-zur-Ablage/%'
      )
      AND fc.path NOT LIKE '%/_Abgelegt/%'
      AND fc.path NOT LIKE '%/_Manuell-Pruefen/%';
    """
    rows = _psql_query(sql)
    results: list[tuple[str, str, str]] = []
    for r in rows:
        if len(r) >= 3:
            name = PurePosixPath(r[1]).name
            if name.startswith(".") or name.startswith("_") or name.endswith(".part") or ".ocTransferId" in name:
                continue
            results.append((r[0], r[1], r[2]))
    return results


def extract_hr_hints_from_bytes(filename: str, rel_path: str, raw: bytes) -> tuple[str | None, str | None, str | None]:
    """Return (employee_name, doc_kind, date_prefix) deterministically."""
    ext = PurePosixPath(filename).suffix.lower()
    employee_name: str | None = None
    doc_kind: str | None = None
    date_prefix: str | None = None

    # 1. Filename pattern check
    m_fn = re.match(
        r"^(?:(\d{4}-\d{2}-\d{2})_)?(stellenbeschreibung|arbeitsvertrag|arbeitszeugnis|zwischenzeugnis)[-_]([a-z0-9-]+)\.\w+$",
        filename,
        flags=re.IGNORECASE,
    )
    fn_slug_name: str | None = None
    if m_fn:
        date_prefix = m_fn.group(1)
        doc_kind = DOC_KIND_LABELS.get(m_fn.group(2).lower())
        slug_parts = [p for p in m_fn.group(3).split("-") if p and not p.isdigit()]
        if len(slug_parts) >= 2:
            # Our generated slug format is <last>-<first>, e.g. berger-mareike
            fn_slug_name = f"{slug_parts[-1].capitalize()} {' '.join(p.capitalize() for p in slug_parts[:-1])}"

    if not doc_kind:
        low_path = rel_path.lower()
        if "arbeitsvertrag" in low_path:
            doc_kind = "Arbeitsvertrag"
        elif "zwischenzeugnis" in low_path:
            doc_kind = "Zwischenzeugnis"
        elif "arbeitszeugnis" in low_path:
            doc_kind = "Arbeitszeugnis"
        elif "stellenbeschreibung" in low_path:
            doc_kind = "Stellenbeschreibung"

    # 2. Parse DOCX core properties and body text if applicable
    if ext == ".docx" and raw:
        try:
            with zipfile.ZipFile(io.BytesIO(raw)) as zf:
                if "docProps/core.xml" in zf.namelist():
                    core_xml = ET.fromstring(zf.read("docProps/core.xml"))
                    for el in core_xml.iter():
                        tag = el.tag.split("}")[-1]
                        if tag == "keywords" and el.text:
                            for part in el.text.split(";"):
                                if "=" in part:
                                    k, v = part.split("=", 1)
                                    k = k.strip().lower()
                                    v = v.strip()
                                    if k == "hr_employee" and is_valid_person_name(v) and not employee_name:
                                        employee_name = v
                                    elif k == "hr_doc_type" and v and not doc_kind:
                                        doc_kind = v

                if "word/document.xml" in zf.namelist() and (not employee_name or not doc_kind):
                    doc_xml = ET.fromstring(zf.read("word/document.xml"))
                    # Inspect table cells first (Stelleninhaber/in card)
                    paragraphs: list[str] = []
                    for el in doc_xml.iter():
                        tag = el.tag.split("}")[-1]
                        if tag == "tr":
                            cells = []
                            for tc in el:
                                if tc.tag.split("}")[-1] == "tc":
                                    txt = "".join(t.text or "" for t in tc.iter() if t.tag.split("}")[-1] == "t").strip()
                                    cells.append(txt)
                            if len(cells) >= 2 and "stelleninhaber" in cells[0].lower():
                                cleaned_cell = re.sub(r"^(?:Frau|Herrn?)\s+", "", cells[1].strip(), flags=re.IGNORECASE)
                                if is_valid_person_name(cleaned_cell) and not employee_name:
                                    employee_name = cleaned_cell
                        elif tag == "p":
                            ptxt = "".join(t.text or "" for t in el.iter() if t.tag.split("}")[-1] == "t").strip()
                            if ptxt:
                                paragraphs.append(ptxt)

                    full_txt = "\n".join(paragraphs)
                    if not employee_name:
                        for match in re.finditer(
                            r"\b(?:Frau|Herrn?)\s+([A-ZÄÖÜ][a-zäöüß-]+(?:\s+[A-ZÄÖÜ][a-zäöüß-]+){1,3})",
                            full_txt,
                        ):
                            cand = match.group(1).strip()
                            if is_valid_person_name(cand):
                                employee_name = cand
                                break
        except Exception:
            pass

    if not employee_name and fn_slug_name and is_valid_person_name(fn_slug_name):
        employee_name = fn_slug_name

    return employee_name, doc_kind, date_prefix


def resolve_target_personal_folder(employee_name: str, existing_dirs: list[str]) -> tuple[str, bool]:
    """Match employee_name to an existing GF 1/Personal/<Folder> or return new First Last folder."""
    cand_tokens = set(normalize_tokens(employee_name))
    candidates_indexed: list[tuple[str, set[str]]] = []
    for d in existing_dirs:
        if d.lower() in IGNORED_PERSONAL_DIRS:
            continue
        dtoks = set(normalize_tokens(d))
        if dtoks:
            candidates_indexed.append((d, dtoks))

    # 1. Exact unordered token set match (handles 'Greck Sandra' and umlauts)
    for d, dtoks in candidates_indexed:
        if dtoks == cand_tokens:
            return d, False

    # 2. Careful superset fallback without '+' shared folders
    if len(cand_tokens) >= 2:
        for d, dtoks in candidates_indexed:
            if "+" in d:
                continue
            if dtoks.issuperset(cand_tokens) and len(dtoks) <= len(cand_tokens) + 1:
                return d, False

    # 3. Create clean new folder name
    return employee_name.strip(), True


def build_destination_filename(
    orig_name: str,
    employee_folder: str,
    doc_kind: str | None,
    date_prefix: str | None,
) -> str:
    ext = PurePosixPath(orig_name).suffix
    if doc_kind and date_prefix:
        emp_slug = re.sub(r"\s+", "-", employee_folder.strip())
        return f"{date_prefix}_{doc_kind}_{emp_slug}{ext}"
    return orig_name


def file_to_gf1_and_archive(
    cand: CandidateFile,
    target_folder: str,
    target_filename: str,
    dry_run: bool = False,
) -> dict[str, Any]:
    safe_folder = assert_safe_personal_dir(target_folder)
    ts_prefix = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    ts_human = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    src_abs = f"{GF13_BASE}/{cand.rel_path}"
    dest_dir_abs = f"{GF1_PERSONAL_ROOT}/{safe_folder}"
    archived_abs = f"{GF13_BASE}/{GF13_ARCHIVED_REL}/{ts_prefix}_{cand.name}"
    log_abs = f"{GF13_BASE}/{GF13_LOG_REL}"

    if dry_run:
        return {
            "dry_run": True,
            "source": cand.rel_path,
            "trigger": cand.trigger,
            "target_dir": dest_dir_abs,
            "target_filename": target_filename,
            "archived_to": archived_abs,
        }

    php_code = r"""
$cfg = json_decode(stream_get_contents(STDIN), true);
$src = $cfg["src"];
$destDir = $cfg["dest_dir"];
if (dirname($destDir) !== "/mnt/ncdata/__groupfolders/1/Personal") {
    throw new RuntimeException("Path traversal blocked for dest_dir: " . $destDir);
}
$baseName = $cfg["dest_name"];
$archived = $cfg["archived"];
$logFile = $cfg["log_file"];
$tsHuman = $cfg["ts_human"];
$srcRel = $cfg["src_rel"];
$trigger = $cfg["trigger"];

if (!is_file($src)) {
    throw new RuntimeException("Source missing: " . $src);
}
if (!is_dir($destDir) && !mkdir($destDir, 0770, true) && !is_dir($destDir)) {
    throw new RuntimeException("Failed mkdir: " . $destDir);
}
$archParent = dirname($archived);
if (!is_dir($archParent) && !mkdir($archParent, 0770, true) && !is_dir($archParent)) {
    throw new RuntimeException("Failed archParent mkdir: " . $archParent);
}

$pi = pathinfo($baseName);
$stem = $pi["filename"];
$ext = isset($pi["extension"]) && $pi["extension"] !== "" ? "." . $pi["extension"] : "";
$finalName = $baseName;
$v = 2;
while (file_exists($destDir . "/" . $finalName)) {
    $finalName = $stem . "_v" . $v . $ext;
    $v++;
}
$destAbs = $destDir . "/" . $finalName;

if (!copy($src, $destAbs)) {
    throw new RuntimeException("Failed copy to " . $destAbs);
}
if (!rename($src, $archived)) {
    throw new RuntimeException("Failed move to " . $archived);
}

$row = sprintf("| %s | `%s` | %s | `Apothekenverwaltung/Personal/%s/%s` |\n",
    $tsHuman, $srcRel, $trigger, basename($destDir), $finalName);
if (!is_file($logFile)) {
    $hdr = "# Ablage-Protokoll: KI-Verwaltung -> Apothekenverwaltung/Personal\n\n"
         . "| Zeitpunkt | Quelle (Entwurf) | Auslöser | Ziel in Apothekenverwaltung |\n"
         . "|---|---|---|---|\n";
    file_put_contents($logFile, $hdr . $row);
} else {
    file_put_contents($logFile, $row, FILE_APPEND);
}
echo json_encode(["dest_abs" => $destAbs, "final_name" => $finalName], JSON_UNESCAPED_UNICODE);
"""
    raw_res = _nc_php(
        php_code,
        {
            "src": src_abs,
            "dest_dir": dest_dir_abs,
            "dest_name": target_filename,
            "archived": archived_abs,
            "log_file": log_abs,
            "ts_human": ts_human,
            "src_rel": cand.rel_path,
            "trigger": cand.trigger,
        },
    )
    info = json.loads(raw_res)

    if cand.file_id and cand.tag_id:
        _psql_query(
            f"DELETE FROM oc_systemtag_object_mapping "
            f"WHERE objecttype='files' AND objectid='{int(cand.file_id)}' AND systemtagid={int(cand.tag_id)};"
        )

    _run(["docker", "exec", "--user", "www-data", NC_CONTAINER, "php", "occ", "groupfolders:scan", "1", f"--path=/Personal/{target_folder}"])
    _run(["docker", "exec", "--user", "www-data", NC_CONTAINER, "php", "occ", "groupfolders:scan", "13"])
    return {
        "dry_run": False,
        "source": cand.rel_path,
        "trigger": cand.trigger,
        "target_file": info["dest_abs"],
        "archived_to": archived_abs,
    }


def quarantine_unresolvable(cand: CandidateFile, reason: str, dry_run: bool = False) -> dict[str, Any]:
    ts_prefix = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    ts_human = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    src_abs = f"{GF13_BASE}/{cand.rel_path}"
    manual_abs = f"{GF13_BASE}/{GF13_MANUAL_REL}/{ts_prefix}_{cand.name}"
    log_abs = f"{GF13_BASE}/{GF13_LOG_REL}"

    if dry_run:
        return {"dry_run": True, "quarantined": cand.rel_path, "reason": reason}

    php_code = r"""
$cfg = json_decode(stream_get_contents(STDIN), true);
$parent = dirname($cfg["manual"]);
if (!is_dir($parent)) mkdir($parent, 0770, true);
if (is_file($cfg["src"])) {
    rename($cfg["src"], $cfg["manual"]);
}
$row = sprintf("| %s | `%s` | %s | MANUELL PRÜFEN: %s (`%s`) |\n",
    $cfg["ts_human"], $cfg["src_rel"], $cfg["trigger"], $cfg["reason"], $cfg["manual"]);
file_put_contents($cfg["log_file"], $row, FILE_APPEND);
"""
    _nc_php(
        php_code,
        {
            "src": src_abs,
            "manual": manual_abs,
            "log_file": log_abs,
            "ts_human": ts_human,
            "src_rel": cand.rel_path,
            "trigger": cand.trigger,
            "reason": reason,
        },
    )
    if cand.file_id and cand.tag_id:
        _psql_query(
            f"DELETE FROM oc_systemtag_object_mapping "
            f"WHERE objecttype='files' AND objectid='{int(cand.file_id)}' AND systemtagid={int(cand.tag_id)};"
        )
    _run(["docker", "exec", "--user", "www-data", NC_CONTAINER, "php", "occ", "groupfolders:scan", "13"])
    return {"dry_run": False, "quarantined": manual_abs, "reason": reason}


def process_once(dry_run: bool = False, test_file: str | None = None) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    candidates: dict[str, CandidateFile] = {}

    if test_file:
        norm_rel = test_file.strip().lstrip("/")
        candidates[norm_rel] = CandidateFile(
            rel_path=norm_rel,
            name=PurePosixPath(norm_rel).name,
            trigger="CLI --test-file",
        )
    else:
        for fid, rel_path, tid in query_gf13_tagged_files():
            candidates[rel_path] = CandidateFile(
                rel_path=rel_path,
                name=PurePosixPath(rel_path).name,
                trigger="Tag 'Freigegeben'",
                file_id=fid,
                tag_id=tid,
            )
        for item in list_gf13_approval_folder_files():
            rel_path = f"{GF13_APPROVAL_REL}/{item['name']}"
            if rel_path in candidates:
                candidates[rel_path].trigger = "Ordner 09_Freigegeben-zur-Ablage + Tag 'Freigegeben'"
            else:
                candidates[rel_path] = CandidateFile(
                    rel_path=rel_path,
                    name=item["name"],
                    trigger="Ordner 09_Freigegeben-zur-Ablage",
                )

    if not candidates:
        return results

    existing_dirs = list_gf1_personal_dirs()
    for rel_path, cand in candidates.items():
        try:
            raw = _nc_read_bytes(f"{GF13_BASE}/{rel_path}")
            emp_name, doc_kind, date_prefix = extract_hr_hints_from_bytes(cand.name, rel_path, raw)
            if not emp_name or not is_valid_person_name(emp_name):
                res = quarantine_unresolvable(
                    cand,
                    reason="Kein eindeutiger Mitarbeitername erkannt",
                    dry_run=dry_run,
                )
                results.append(res)
                continue

            target_folder, is_new = resolve_target_personal_folder(emp_name, existing_dirs)
            if is_new and target_folder not in existing_dirs:
                existing_dirs.append(target_folder)
            dest_name = build_destination_filename(cand.name, target_folder, doc_kind, date_prefix)
            res = file_to_gf1_and_archive(cand, target_folder, dest_name, dry_run=dry_run)
            res["resolved_employee"] = emp_name
            res["folder_exists_already"] = not is_new
            results.append(res)
        except Exception as exc:
            results.append({"error": str(exc), "source": rel_path})
    return results


def main() -> int:
    parser = argparse.ArgumentParser(description="Deterministic HR approval filer for Nextcloud")
    parser.add_argument("--dry-run", action="store_true", help="Do not modify files or database")
    parser.add_argument("--test-file", help="Inspect/process a single file path under GF 13")
    parser.add_argument("--loop-seconds", type=int, default=0, help="Poll repeatedly for N seconds")
    args = parser.parse_args()

    if args.loop_seconds > 0 and not args.test_file:
        deadline = time.monotonic() + args.loop_seconds
        while True:
            res = process_once(dry_run=args.dry_run)
            if res:
                print(json.dumps({"ts": dt.datetime.now().isoformat(), "processed": res}, ensure_ascii=False), flush=True)
            remaining = deadline - time.monotonic()
            if remaining <= 1:
                break
            time.sleep(min(15.0, remaining))
    else:
        res = process_once(dry_run=args.dry_run, test_file=args.test_file)
        print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
