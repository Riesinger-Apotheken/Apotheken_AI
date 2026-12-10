from __future__ import annotations

import re
from typing import Any

PLACEHOLDER_TOKEN_RE = re.compile(r"\{\{[A-Z0-9_]+\}\}")

BRAND_AND_ROLE_ALLOWLIST: frozenset[str] = frozenset(
    {
        "riesinger",
        "martinus",
        "cosmas",
        "rathaus",
        "buttenwiesen",
        "gundelfingen",
        "wertingen",
        "dillingen",
        "meitingen",
        "altenmuenster",
        "altenmünster",
        "stadtapotheke",
        "medipoint",
        "apotheke",
        "apotheken",
        "apothekenleitung",
        "filialleitung",
        "geschaeftsfuehrung",
        "geschäftsführung",
        "apotheker",
        "apothekerin",
        "pta",
        "pka",
        "vorname",
        "nachname",
        "stellvertretung",
        "vertretung",
        "mitarbeiter",
        "mitarbeiterin",
        "arbeitnehmer",
        "arbeitnehmerin",
        "arbeitgeber",
        "elisabethenstift",
        "pflegedienst",
        "team",
        "personal",
        "verwaltung",
        "damen",
        "herren",
        "keine",
        "offen",
    }
)

# --- Compiled PII Patterns ---
EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
IBAN_RE = re.compile(r"\b[A-Z]{2}\d{2}(?:[ -]?[A-Z0-9]{4}){2,7}(?:[ -]?[A-Z0-9]{1,3})?\b")

LABELED_ID_RE = re.compile(
    r"\b(?:Rezept-?Nr\.?|Rezeptnummer|Rezept-?ID|E-?Rezept-?ID|Task-?ID|"
    r"Versicherten-?Nr\.?|Versichertennummer|KVNR|Kassen-?IK|IK-?Nr\.?|"
    r"BSNR|LANR|Arzt-?Nr\.?|Steuer-?ID|Steueridentifikationsnummer|IdNr\.?|"
    r"Sozialversicherungsnummer|SV-?Nr\.?|Rentenversicherungsnummer|RV-?Nr\.?|"
    r"Personal-?Nr\.?|Personalnummer)\s*[:#]?\s*[A-Z0-9][A-Z0-9 ./-]{2,36}[A-Z0-9]\b",
    flags=re.IGNORECASE,
)
KVNR_RE = re.compile(r"\b[A-Z]\d{9}\b")
SV_NR_RE = re.compile(r"\b\d{2}[ \t]?\d{6}[ \t]?[A-Z][ \t]?\d{3}\b")
STEUER_ID_RE = re.compile(r"\b(?:\d{2}[ \t]\d{3}[ \t]\d{3}[ \t]\d{3}|\d{11})\b")

BIRTH_DATE_RE = re.compile(
    r"(?:\b(?:geb\.?|geboren(?:[ \t]+am)?|Geburtsdatum)|\*)"
    r"[ \t]*[:\-]?[ \t]*(?:am[ \t]+)?"
    r"(?:\d{1,2}\.\d{1,2}\.\d{2,4}|\d{4}-\d{2}-\d{2}|"
    r"\d{1,2}\.[ \t]*(?:Januar|Februar|März|Maerz|April|Mai|Juni|Juli|August|September|Oktober|November|Dezember|"
    r"Jan\.|Feb\.|Mär\.|Apr\.|Jun\.|Jul\.|Aug\.|Sep\.|Okt\.|Nov\.|Dez\.)[ \t]+\d{2,4})",
    flags=re.IGNORECASE,
)

DATE_RE = re.compile(
    r"\b(?:\d{1,2}\.\d{1,2}\.\d{2,4}|\d{4}-\d{2}-\d{2}|"
    r"\d{1,2}\.[ \t]*(?:Januar|Februar|März|Maerz|April|Mai|Juni|Juli|August|September|Oktober|November|Dezember|"
    r"Jan\.|Feb\.|Mär\.|Apr\.|Jun\.|Jul\.|Aug\.|Sep\.|Okt\.|Nov\.|Dez\.)[ \t]+\d{2,4})\b"
)

PHONE_LABELED_RE = re.compile(
    r"\b(?:Tel\.?|Telefon|Mobil|Handy|Fax|Rufnummer)\s*[:\-]?\s*\+?\d[\d \t()/.-]{5,22}\d",
    flags=re.IGNORECASE,
)
PHONE_UNLABELED_RE = re.compile(
    r"(?<!\d)(?:"
    r"(?:\+|00)[1-9]\d{1,2}[ \t./-]*(?:\(\d+\)[ \t./-]*)?\d(?:[ \t./-]?\d){5,13}"
    r"|\(0\d{2,5}\)[ \t./-]*\d(?:[ \t./-]?\d){4,11}"
    r"|0(?:1[567]\d|[2-9]\d{1,4})(?:[ \t]+/[ \t]+|[ \t./-])\d(?:[ \t./-]?\d){3,11}"
    r")(?!\d)"
)

STREET_COMPOUND_RE = re.compile(
    r"\b[A-ZÄÖÜ][A-Za-zÄÖÜäöüß.-]{1,40}"
    r"(?:straße|strasse|str\.|weg|allee|platz|gasse|ring|damm|ufer|steig|pfad|chaussee|bogen|hof|anger|berg)"
    r"[ \t]+\d{1,4}[ \t]*[a-zA-Z]?(?:[ \t]*[-/][ \t]*\d{1,4}[ \t]*[a-zA-Z]?)?(?=\s|,|;|$)",
    flags=re.IGNORECASE,
)
STREET_MULTIWORD_RE = re.compile(
    r"\b(?:(?:Am|An[ \t]+der|Auf[ \t]+der|Im|In[ \t]+der)[ \t]+[A-ZÄÖÜ][A-Za-zÄÖÜäöüß-]{2,30}"
    r"|[A-ZÄÖÜ][A-Za-zÄÖÜäöüß-]{2,25}[ \t]+(?:Straße|Strasse|Str\.|Weg|Allee|Platz|Gasse|Ring|Damm|Ufer|Hof|Anger))"
    r"[ \t]+\d{1,4}[ \t]*[a-zA-Z]?(?=\s|,|;|$)",
)
PLZ_ORT_RE = re.compile(
    r"\b\d{5}[ \t]+(?!IE\b|Einheiten\b|Stück\b|Euro\b|EUR\b|mg\b|ml\b|g\b|kg\b|Schritte\b|"
    r"Patienten\b|Kunden\b|Prozent\b|Punkte\b|Minuten\b|Stunden\b|Tage\b|Monate\b|Jahre\b)"
    r"[A-ZÄÖÜ][A-Za-zÄÖÜäöüß.-]+(?:[ \t]+[A-ZÄÖÜ][A-Za-zÄÖÜäöüß.-]+){0,2}\b"
)

SALARY_CONTEXT_RE = re.compile(
    r"(?:\b(?:Bruttogehalt|Nettogehalt|Monatsgehalt|Jahresgehalt|Grundgehalt|Gehalt|"
    r"Vergütung|Bruttovergütung|Monatslohn|Stundenlohn|Entgelt|Zulage|Prämie|Bonus|Sonderzahlung)"
    r"(?:[ \t]*[:=]|(?:[ \t]+(?:von|in Höhe von|i\.?\s*H\.?\s*v\.?|beträgt))?)[ \t]*\d[\d.,]*(?:[ \t]*(?:€|EUR|Euro|%))?"
    r"|\b\d[\d.,]*[ \t]*(?:€|EUR|Euro)[ \t]*(?:brutto|netto|/[ \t]*(?:Monat|Mon\.?|Std\.?|Stunde|Jahr)|monatlich|jährlich|pro[ \t]+(?:Monat|Stunde|Jahr))\b)",
    flags=re.IGNORECASE,
)
STRICT_HR_CURRENCY_RE = re.compile(
    r"(?:\b\d[\d.,]*[ \t]*(?:€|EUR|Euro)\b|(?:€|EUR)[ \t]*\d[\d.,]*\b|\b(?:brutto|netto)[ \t]+\d[\d.,]{2,}\b)",
    flags=re.IGNORECASE,
)

HONORIFIC_NAME_RE = re.compile(
    r"\b(?:Frau|Herrn?|Fr\.|Hr\.|Familie)[ \t]+"
    r"(?!Damen\b|Herren\b|Kolleg|Mitarbeit|Kund|Patient|Arzt|Ärzt|Doktor|Apotheker)"
    r"(?:(?:Dr\.|Prof\.|med\.|rer\.|nat\.|pharm\.|Mag\.)[ \t]+)*"
    r"[A-ZÄÖÜ][a-zäöüß-]{1,30}"
    r"(?:[ \t]+(?!und\b|oder\b|ist\b|hat\b|wird\b|war\b|in\b|aus\b|von\b|für\b|mit\b|ab\b|seit\b|als\b|am\b|im\b|bei\b|Team\b|Abteilung\b)[A-ZÄÖÜ][a-zäöüß-]{1,30}){0,2}"
    r"(?:s|es|'[sS]|’[sS])?(?:-[A-Za-zÄÖÜäöüß]+)?",
)
TITLE_NAME_RE = re.compile(
    r"\b(?:Prof\.|Dr\.)(?:[ \t]+(?:med\.|rer\.[ \t]+nat\.|pharm\.|habil\.))*[ \t]+"
    r"[A-ZÄÖÜ][a-zäöüß-]{1,30}"
    r"(?:[ \t]+(?!und\b|oder\b|ist\b|hat\b|wird\b|war\b|in\b|aus\b|von\b|für\b|mit\b|ab\b|seit\b|als\b|am\b|im\b|bei\b)[A-ZÄÖÜ][a-zäöüß-]{1,30}){0,2}"
    r"(?:s|es|'[sS]|’[sS])?(?:-[A-Za-zÄÖÜäöüß]+)?",
)
LABELED_PERSON_RE = re.compile(
    r"(\b(?:Stelleninhaber(?:/in|in)?|Stellvertretung|Vertretung(?:[ \t]+durch)?|"
    r"Mitarbeiter(?:/in|in)?|Arbeitnehmer(?:/in|in)?|Patient(?:in)?|"
    r"Vorname|Nachname|Vorgesetzte(?:r)?|Ansprechpartner(?:/in|in)?)[ \t]*[:\-][ \t]*)"
    r"(?!(?:Keine|Keiner|Offen|Apothekenleitung|Filialleitung|Geschäftsführung|Team|N\.N\.)\b)"
    r"(?:(?:Frau|Herrn?|Dr\.|Prof\.|med\.|pharm\.)[ \t]+)*"
    r"[A-ZÄÖÜ][A-Za-zÄÖÜäöüß-]+(?:[ \t]+[A-ZÄÖÜ][A-Za-zÄÖÜäöüß-]+){0,3}",
    flags=re.IGNORECASE,
)

COMPOUND_SUFFIXES = (
    "vertretung|team|stelle|abteilung|gruppe|nachfolge|übergabe|uebergabe|"
    "urlaub|dienst|schicht|plan|akte|vertrag|zeugnis"
)

GENITIVE_APOSTROPHE_NAME_RE = re.compile(r"\b([A-ZÄÖÜ][a-zäöüß]{2,25})(?:'s|’s)\b")
PRENOMINAL_GENITIVE_NAME_RE = re.compile(
    r"(\b(?:von|für|durch|mit|bei|an|zu|seitens|über|unter|gegenüber|nach)[ \t]+|[.:;!?][ \t]+|^)"
    r"([A-ZÄÖÜ][a-zäöüß-]{2,25}s)(?=[ \t]+[A-ZÄÖÜ][a-zäöüß-]+)"
)
GENITIVE_NON_NAME_WORDS: frozenset[str] = frozenset(
    {
        "besonders",
        "anders",
        "mittels",
        "zwecks",
        "mangels",
        "seitens",
        "namens",
        "bereits",
        "etwas",
        "nichts",
        "vieles",
        "alles",
        "einiges",
        "manches",
        "jedes",
        "welches",
        "solches",
        "dieses",
        "jenes",
        "unseres",
        "eures",
        "ihres",
        "seines",
        "meines",
        "deines",
        "keines",
        "eines",
        "monats",
        "jahres",
        "tages",
        "hauses",
        "falls",
        "teils",
        "orts",
        "standorts",
        "betriebs",
        "geschäfts",
        "geschaefts",
        "personals",
        "teams",
        "rechts",
        "links",
        "mitarbeiters",
        "arbeitgebers",
        "arbeitnehmers",
        "apothekers",
        "leiters",
        "stellvertreters",
        "partners",
        "kunden",
        "montags",
        "dienstags",
        "mittwochs",
        "donnerstags",
        "freitags",
        "samstags",
        "sonntags",
        "nachts",
        "morgens",
        "abends",
    }
)


def _replace_prenominal_genitive(match: re.Match[str]) -> str:
    prefix, word = match.group(1), match.group(2)
    low = word.lower()
    stem = low[:-1]
    if (
        low in BRAND_AND_ROLE_ALLOWLIST
        or stem in BRAND_AND_ROLE_ALLOWLIST
        or low in GENITIVE_NON_NAME_WORDS
        or low.endswith(("is", "us", "as", "ss", "es"))
    ):
        return match.group(0)
    return f"{prefix}[PERSON-ENTFERNT]"


def _shield_placeholders(text: str) -> tuple[str, list[str]]:
    tokens: list[str] = []

    def _repl(match: re.Match[str]) -> str:
        idx = len(tokens)
        tokens.append(match.group(0))
        return f"\x00PH_{idx}\x00"

    return PLACEHOLDER_TOKEN_RE.sub(_repl, text or ""), tokens


def _restore_placeholders(text: str, tokens: list[str]) -> str:
    out = text
    for idx, tok in enumerate(tokens):
        out = out.replace(f"\x00PH_{idx}\x00", tok)
    return out


def expand_german_name_variants(token: str) -> list[str]:
    """Generate German umlaut <-> ASCII digraph spelling variants for robust matching."""
    base = (token or "").strip()
    if not base:
        return []
    variants = {base}
    umlaut_to_ascii = base.replace("ä", "ae").replace("ö", "oe").replace("ü", "ue").replace("ß", "ss")
    umlaut_to_ascii = umlaut_to_ascii.replace("Ä", "Ae").replace("Ö", "Oe").replace("Ü", "Ue")
    ascii_to_umlaut = (
        base.replace("ae", "ä")
        .replace("oe", "ö")
        .replace("ue", "ü")
        .replace("ss", "ß")
        .replace("Ae", "Ä")
        .replace("Oe", "Ö")
        .replace("Ue", "Ü")
    )
    variants.add(umlaut_to_ascii)
    variants.add(ascii_to_umlaut)
    return sorted((v for v in variants if len(v) >= 3), key=len, reverse=True)


def redact_accidental_pii(text: str, *, strict_hr: bool = False) -> str:
    """Scrub emails, IBANs, IDs, phones, dates, addresses, salaries, and person names."""
    if not text:
        return ""
    out, placeholders = _shield_placeholders(text)

    out = EMAIL_RE.sub("[E-MAIL-ENTFERNT]", out)
    out = IBAN_RE.sub("[IBAN-ENTFERNT]", out)
    out = LABELED_ID_RE.sub("[KENNNUMMER-ENTFERNT]", out)
    out = KVNR_RE.sub("[VERSICHERTEN-NR-ENTFERNT]", out)
    out = SV_NR_RE.sub("[SV-NR-ENTFERNT]", out)
    out = STEUER_ID_RE.sub("[STEUER-ID-ENTFERNT]", out)

    out = BIRTH_DATE_RE.sub("[GEBURTSDATUM-ENTFERNT]", out)
    out = DATE_RE.sub("[DATUM-ENTFERNT]", out)

    out = PHONE_LABELED_RE.sub("[TELEFON-ENTFERNT]", out)
    out = PHONE_UNLABELED_RE.sub("[TELEFON-ENTFERNT]", out)

    out = STREET_COMPOUND_RE.sub("[ADRESSE-ENTFERNT]", out)
    out = STREET_MULTIWORD_RE.sub("[ADRESSE-ENTFERNT]", out)
    out = PLZ_ORT_RE.sub("[PLZ-ORT-ENTFERNT]", out)

    out = SALARY_CONTEXT_RE.sub("[GEHALT-ENTFERNT]", out)
    if strict_hr:
        out = STRICT_HR_CURRENCY_RE.sub("[VERGUETUNG-ENTFERNT]", out)

    out = LABELED_PERSON_RE.sub(r"\1[PERSON-ENTFERNT]", out)
    out = HONORIFIC_NAME_RE.sub("[PERSON-ENTFERNT]", out)
    out = TITLE_NAME_RE.sub("[PERSON-ENTFERNT]", out)
    if strict_hr:
        out = GENITIVE_APOSTROPHE_NAME_RE.sub("[PERSON-ENTFERNT]", out)
        out = PRENOMINAL_GENITIVE_NAME_RE.sub(_replace_prenominal_genitive, out)

    return _restore_placeholders(out, placeholders)


def scrub_names_morphology_aware(
    text: str,
    names: list[str],
    replacement: str = "{{VOLLER_NAME}}",
) -> str:
    """Scrub full names, single name tokens, genitives (-s/'s), hyphenated and German compounds."""
    if not text:
        return ""
    out, placeholders = _shield_placeholders(text)

    multi_phrases: list[str] = []
    single_tokens: list[str] = []

    for raw_name in names:
        clean = (raw_name or "").strip()
        if not clean or "[" in clean or "]" in clean or "{" in clean or "}" in clean:
            continue
        parts = [p.strip(",.;:()[]{}") for p in re.split(r"\s+", clean) if p.strip(",.;:()[]{}")]
        if len(parts) >= 2:
            multi_phrases.append(" ".join(parts))
            if len(parts) == 2:
                multi_phrases.append(f"{parts[1]}, {parts[0]}")
                multi_phrases.append(f"{parts[1]} {parts[0]}")
        for p in parts:
            if len(p) >= 3 and p.lower() not in BRAND_AND_ROLE_ALLOWLIST:
                single_tokens.extend(expand_german_name_variants(p))

    for phrase in sorted(set(multi_phrases), key=len, reverse=True):
        # Allow optional genitive or hyphenated suffix on the trailing name token
        parts = [re.escape(p) for p in phrase.split()]
        pat = (
            r"(?<![A-Za-zÄÖÜäöüß])"
            + r"[ \t]+".join(parts)
            + r"(?:s|es|'[sS]|’[sS])?(?:-[A-Za-zÄÖÜäöüß]+)?(?![A-Za-zÄÖÜäöüß])"
        )
        out = re.sub(pat, replacement, out, flags=re.IGNORECASE)

    for tok in sorted(set(single_tokens), key=len, reverse=True):
        esc = re.escape(tok)
        # Standalone, inflected genitive/plural (-s/-es/-n/'s), or hyphenated left side (Müller-Team)
        pat_main = (
            rf"(?<![A-Za-zÄÖÜäöüß]){esc}"
            rf"(?:s|es|n|'[sS]|’[sS])?(?:-[A-Za-zÄÖÜäöüß]+)?(?![A-Za-zÄÖÜäöüß])"
        )
        out = re.sub(pat_main, replacement, out, flags=re.IGNORECASE)

        # Hyphenated right side (e.g. Dr.-Müller or Team-Müller)
        pat_right = rf"(?<=[A-Za-zÄÖÜäöüß]-){esc}(?:s|'[sS]|’[sS])?(?![A-Za-zÄÖÜäöüß])"
        out = re.sub(pat_right, replacement, out, flags=re.IGNORECASE)

        # Unhyphenated German compounds like Müllervertretung / Bergerteam
        if len(tok) >= 4:
            pat_comp = rf"(?<![A-Za-zÄÖÜäöüß]){esc}s?(?:{COMPOUND_SUFFIXES})(?![A-Za-zÄÖÜäöüß])"
            out = re.sub(pat_comp, replacement, out, flags=re.IGNORECASE)

    return _restore_placeholders(out, placeholders)


def mine_names_from_raw_text(raw_text: str, filename: str = "") -> list[str]:
    """Deterministically extract person names mentioned in HR source docs & filenames."""
    found: list[str] = []
    text = raw_text or ""

    for m in HONORIFIC_NAME_RE.finditer(text):
        phrase = m.group(0).strip()
        stripped = re.sub(
            r"^(?:Frau|Herrn?|Fr\.|Hr\.|Familie|Dr\.|Prof\.|med\.|rer\.|nat\.|pharm\.|Mag\.)[ \t]+",
            "",
            phrase,
            flags=re.IGNORECASE,
        ).strip()
        stripped = re.sub(r"(?:'[sS]|’[sS])$", "", stripped)
        if stripped:
            found.append(stripped)

    for m in TITLE_NAME_RE.finditer(text):
        phrase = m.group(0).strip()
        stripped = re.sub(
            r"^(?:Prof\.|Dr\.|med\.|rer\.|nat\.|pharm\.|habil\.)[ \t]+",
            "",
            phrase,
            flags=re.IGNORECASE,
        ).strip()
        if stripped:
            found.append(stripped)

    for m in LABELED_PERSON_RE.finditer(text):
        full = m.group(0)
        val = full[len(m.group(1)) :].strip()
        val = re.sub(
            r"^(?:Frau|Herrn?|Dr\.|Prof\.|med\.|pharm\.)[ \t]+",
            "",
            val,
            flags=re.IGNORECASE,
        ).strip()
        if val:
            found.append(val)

    if filename:
        stem = filename.rsplit(".", 1)[0]
        skip_words = BRAND_AND_ROLE_ALLOWLIST | {
            "stellenbeschreibung",
            "arbeitsvertrag",
            "arbeitszeugnis",
            "zwischenzeugnis",
            "zeugnis",
            "entwurf",
            "neu",
            "alt",
            "final",
        }
        for part in re.split(r"[^A-Za-zÄÖÜäöüß]+", stem):
            if len(part) >= 3 and part.lower() not in skip_words and not part.isdigit():
                found.append(part)

    # Preserve order while deduplicating
    seen: set[str] = set()
    unique: list[str] = []
    for item in found:
        clean = item.strip()
        if clean and clean.lower() not in seen:
            seen.add(clean.lower())
            unique.append(clean)
    return unique


def _is_concrete_value(val: Any) -> bool:
    s = str(val or "").strip()
    return bool(s) and "[" not in s and "]" not in s and "{" not in s and "}" not in s


def scrub_hr_value_for_cloud(
    text: str,
    *,
    local_pii: dict[str, Any],
    extra_names: list[str] | None = None,
) -> str:
    """Comprehensively scrub an HR string before any cloud Gemini drafting/auditing call."""
    if not text:
        return ""
    out = str(text)

    literal_replacements = [
        ("birth_date", "{{GEBURTSDATUM}}"),
        ("start_date", "{{EINTRITTSDATUM}}"),
        ("end_date", "{{AUSTRITTSDATUM}}"),
        ("gross_salary_eur", "{{BRUTTOGEHALT}}"),
    ]
    for key, token in literal_replacements:
        val = str(local_pii.get(key) or "").strip()
        if _is_concrete_value(val):
            out = out.replace(val, token)

    addr = str(local_pii.get("address") or "").strip()
    if _is_concrete_value(addr):
        out = out.replace(addr, "{{ADRESSE}}")
        for seg in re.split(r"[,;\n]+", addr):
            seg_clean = seg.strip()
            if len(seg_clean) >= 4 and seg_clean.lower() not in BRAND_AND_ROLE_ALLOWLIST:
                out = out.replace(seg_clean, "{{ADRESSE}}")

    deputy = str(local_pii.get("deputy_name") or "").strip()
    if _is_concrete_value(deputy):
        out = scrub_names_morphology_aware(out, [deputy], replacement="{{STELLVERTRETUNG}}")

    first_name = str(local_pii.get("first_name") or "").strip()
    last_name = str(local_pii.get("last_name") or "").strip()
    emp_names: list[str] = []
    if _is_concrete_value(first_name) and _is_concrete_value(last_name):
        emp_names.append(f"{first_name} {last_name}")
    if _is_concrete_value(first_name):
        emp_names.append(first_name)
    if _is_concrete_value(last_name):
        emp_names.append(last_name)
    if emp_names:
        out = scrub_names_morphology_aware(out, emp_names, replacement="{{VOLLER_NAME}}")

    if extra_names:
        out = scrub_names_morphology_aware(out, list(extra_names), replacement="[PERSON-ENTFERNT]")

    return redact_accidental_pii(out, strict_hr=True)
