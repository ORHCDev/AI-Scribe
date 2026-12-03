"""
Curated evidence sidecar: a searchable library built from the single-file
``evidence_metadata.json`` in the evidence library folder.

Each curated record (a summarized guideline or RCT) is synthesized into an
``RCTStudy`` whose sections are the record's fields — the summary as the
abstract, the design details as methods, the key findings as results, the
recommendations as conclusions, and any leftover fields as other — and then
chunked and BM25-indexed with the exact same machinery the PDF library uses
(``chatbot.rct_library``). The evidence workflow's agentic search tools
therefore run unchanged over the sidecar: they are handed the library built
here instead of the PDF one when the "Use Evidence Sidecar" setting is on,
and the study PDFs are never read.

The shared instance is rebuilt automatically when the sidecar file's mtime
changes, so edits to the sidecar take effect on the next chat without
restarting the app.
"""

import hashlib
import json
import logging
import os
import threading

from chatbot.rct_library import RCTLibrary, RCTStudy, get_rct_library


# Optional single-file sidecar with curated details about the guidelines and
# RCTs in the evidence folder (read from the library directory).
SIDECAR_FILENAME = "evidence_metadata.json"

# Sidecar sections that hold the actual records, plus the keys that identify
# the file a record describes.
_SIDECAR_LIST_KEYS = (
    "studies", "documents", "entries", "guidelines", "rcts", "trials",
)
_SIDECAR_FILE_KEYS = ("file", "filename", "pdf", "path", "document", "study")

# Record fields rendered into the synthesized "methods" section, in order.
_METHODS_FIELDS = (
    ("Population", ("population_summary", "population")),
    ("Intervention", ("intervention",)),
    ("Comparator", ("comparator", "control")),
    ("Primary outcome", ("primary_outcome", "primary outcome")),
)

# Record fields consumed directly by _record_to_study (everything else is
# rendered into the "other" section so no curated detail is dropped).
_MAPPED_KEYS = frozenset(
    _SIDECAR_FILE_KEYS
    + _SIDECAR_LIST_KEYS
    + ("aliases", "title", "type", "document_type", "kind", "year",
       "publication_year", "journal", "authors", "study_design",
       "sample_size", "n", "population_summary", "population", "summary",
       "description", "intervention", "comparator", "control",
       "primary_outcome", "key_findings", "findings", "results",
       "recommendations", "tags")
)


def _clean(value) -> str:
    """Collapses a scalar to a single-line string ('' for None)."""
    return " ".join(str(value).split()).strip() if value is not None else ""


def _first_value(*values):
    """The first value that is neither None nor an empty string/list/dict."""
    for value in values:
        if value is None:
            continue
        if isinstance(value, str) and not value.strip():
            continue
        if isinstance(value, (list, tuple, dict)) and not value:
            continue
        return value
    return None


def _as_list(value) -> list[str]:
    """Normalizes a scalar or list into a list of non-empty strings."""
    if value is None:
        return []
    if isinstance(value, str):
        return [value.strip()] if value.strip() else []
    if isinstance(value, (list, tuple, set)):
        return [_clean(v) for v in value if _clean(v)]
    return [_clean(value)] if _clean(value) else []


def _stringify(value) -> str:
    """Any scalar/list/dict record field as a single-line string."""
    if isinstance(value, (list, tuple, set)):
        return "; ".join(_clean(v) for v in value if _clean(v))
    if isinstance(value, dict):
        return _clean(json.dumps(value, ensure_ascii=False, default=str))
    return _clean(value)


def _sidecar_mapping_records(mapping: dict) -> list[dict]:
    """Turns a ``{filename: details}`` object into a list of records."""
    records = []
    for name, meta in mapping.items():
        if not isinstance(meta, dict):
            continue
        record = dict(meta)
        record.setdefault("file", name)
        records.append(record)
    return records


def _sidecar_records(raw) -> list[dict]:
    """Extracts metadata records from the sidecar JSON.

    Accepted shapes:
        * a list of records;
        * an object with a list/object under "studies", "documents",
          "guidelines", "rcts", "trials" or "entries";
        * a plain object mapping filenames to their records.
    """
    if isinstance(raw, list):
        return [r for r in raw if isinstance(r, dict)]

    if not isinstance(raw, dict):
        return []

    records: list[dict] = []
    for key in _SIDECAR_LIST_KEYS:
        value = raw.get(key)
        if isinstance(value, list):
            records.extend(r for r in value if isinstance(r, dict))
        elif isinstance(value, dict):
            records.extend(_sidecar_mapping_records(value))
    if records:
        return records

    return _sidecar_mapping_records(raw)


def _record_filename(record: dict) -> str:
    """The record's source file name, or its title when it has none."""
    file_name = _clean(_first_value(
        *(record.get(key) for key in _SIDECAR_FILE_KEYS)))
    if file_name:
        return os.path.basename(file_name)
    return _clean(record.get("title")) or "untitled-record"


def _record_tags(record: dict) -> list[str]:
    """The record's type, tags and aliases, de-duplicated case-insensitively.

    Aliases are kept as tags so ``RCTLibrary.match_study`` (which matches on
    filename, title, journal and tags) can find a record by any of the names
    the curator listed.
    """
    tags: list[str] = []
    seen: set[str] = set()

    def add(value: str):
        key = value.lower()
        if value and key not in seen:
            seen.add(key)
            tags.append(value)

    add(_clean(_first_value(
        record.get("type"), record.get("document_type"),
        record.get("kind"))).lower())
    for tag in _as_list(record.get("tags")):
        add(tag)
    for alias in _as_list(record.get("aliases")):
        add(alias)
    return tags


def _record_sections(record: dict) -> dict[str, list[str]]:
    """Maps one record's curated fields onto canonical study sections.

    summary/description -> abstract; population/intervention/comparator/
    primary outcome -> methods; key findings -> results; recommendations ->
    conclusions; every other field -> other (so nothing curated is lost).
    """
    sections: dict[str, list[str]] = {}

    summary = _clean(_first_value(record.get("summary"),
                                  record.get("description")))
    if summary:
        sections["abstract"] = [summary]

    method_bits = []
    for label, keys in _METHODS_FIELDS:
        value = _clean(_first_value(*(record.get(key) for key in keys)))
        if value:
            method_bits.append(f"{label}: {value}")
    if method_bits:
        sections["methods"] = method_bits

    findings = _as_list(_first_value(
        record.get("key_findings"), record.get("findings"),
        record.get("results")))
    if findings:
        sections["results"] = findings

    recommendations = _as_list(record.get("recommendations"))
    if recommendations:
        sections["conclusions"] = recommendations

    other_bits = []
    for key, value in record.items():
        if key in _MAPPED_KEYS:
            continue
        text = _stringify(value)
        if text:
            other_bits.append(f"{key.replace('_', ' ')}: {text}")
    if other_bits:
        sections["other"] = other_bits

    return sections


def _record_to_study(record: dict, path: str,
                     library: RCTLibrary) -> RCTStudy:
    """Synthesizes one curated record into an RCTStudy."""
    filename = _record_filename(record)
    study = RCTStudy(
        filename=filename,
        path=path,
        file_hash=hashlib.sha256(
            json.dumps(record, sort_keys=True, ensure_ascii=False,
                       default=str).encode("utf-8")).hexdigest(),
        title=_clean(record.get("title")) or os.path.splitext(filename)[0],
        journal=_clean(record.get("journal")) or None,
        authors=_clean(record.get("authors")) or None,
        year=_first_value(record.get("publication_year"), record.get("year")),
        study_design=_clean(record.get("study_design")) or _clean(
            _first_value(record.get("type"), record.get("document_type"),
                         record.get("kind"))) or None,
        population_summary=_clean(_first_value(
            record.get("population_summary"), record.get("population"))) or None,
        sample_size=_first_value(record.get("sample_size"), record.get("n")),
        n_pages=0,
        tags=_record_tags(record),
    )

    sections = _record_sections(record)
    paragraphs = [
        (section, 0, paragraph)
        for section, paras in sections.items()
        for paragraph in paras
    ]
    library._fill_sections(study, paragraphs)
    library._fill_chunks(study, paragraphs)
    return study


def _sidecar_candidates(library_dir: str | None = None) -> list[str]:
    """Where the sidecar file may live: the evidence folder, then here."""
    evidence_dir = library_dir or get_rct_library().library_dir
    return [
        os.path.join(evidence_dir, SIDECAR_FILENAME),
        os.path.join(os.path.dirname(os.path.abspath(__file__)),
                     SIDECAR_FILENAME),
    ]


def find_sidecar_file(library_dir: str | None = None) -> str | None:
    """The first existing sidecar file path, or None."""
    return next((p for p in _sidecar_candidates(library_dir) if os.path.isfile(p)), None)


def build_sidecar_library(path: str) -> RCTLibrary:
    """Builds an RCTLibrary over one sidecar file's curated records.

    The records become RCTStudy objects (one per guideline/RCT) chunked and
    BM25-indexed exactly like ingested PDFs, so the evidence tools search
    and read them the same way they do the full texts.

    Args:
        path: Path to the ``evidence_metadata.json`` file.

    Returns:
        A loaded RCTLibrary whose studies are the sidecar records. The
        library may have zero studies when the file holds no usable records.

    Raises:
        OSError, json.JSONDecodeError: When the file cannot be read/parsed.
    """
    with open(path, "r", encoding="utf-8") as f:
        raw = json.load(f)

    library = RCTLibrary(library_dir=os.path.dirname(path) or ".",
                         ocr_fallback=False, source="sidecar")
    studies: list[RCTStudy] = []
    seen: set[str] = set()
    for record in _sidecar_records(raw):
        study = _record_to_study(record, path, library)
        if study.file_hash in seen:
            continue
        seen.add(study.file_hash)
        studies.append(study)

    # Deterministic order (sorted filenames) keeps chunk ids stable.
    studies.sort(key=lambda s: s.filename.lower())
    library.studies = studies
    library._rebuild_index()
    library._loaded = True
    return library


# Shared instance, rebuilt when the sidecar file changes on disk (mtime).
_SIDECAR_LOCK = threading.Lock()
_SIDECAR_CACHE: dict[str, str | float | RCTLibrary | None] = {}


def get_sidecar_library(library_dir: str | None = None) -> RCTLibrary | None:
    """Returns the shared sidecar library, or None when there is none.

    Reads the file's mtime on every call and rebuilds the library when it
    changed, so editing the sidecar takes effect on the next chat without
    restarting the app. A missing or unreadable file returns None after a
    warning, so callers can tell the user to add the file or turn the
    setting off.

    Args:
        library_dir: Optional evidence directory to look in for the sidecar
            file first (the configured evidence directory).
    """
    path = find_sidecar_file(library_dir)
    if path is None:
        logging.getLogger(__name__).warning(
            "No evidence sidecar file found: looked for '%s' in: %s",
            SIDECAR_FILENAME, ", ".join(_sidecar_candidates(library_dir)))
        return None
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return None

    if (_SIDECAR_CACHE.get("path") == path
            and _SIDECAR_CACHE.get("mtime") == mtime):
        return _SIDECAR_CACHE.get("library")

    with _SIDECAR_LOCK:
        if (_SIDECAR_CACHE.get("path") == path
                and _SIDECAR_CACHE.get("mtime") == mtime):
            return _SIDECAR_CACHE.get("library")
        try:
            library = build_sidecar_library(path)
        except Exception as e:
            logging.getLogger(__name__).warning(
                "Could not read evidence sidecar %s: %s", path, e)
            return None
        _SIDECAR_CACHE.update(path=path, mtime=mtime, library=library)
        logging.getLogger(__name__).info(
            "Loaded evidence sidecar %s (%d record(s), %d chunks)", path,
            len(library.studies), len(library.chunks))
        return library
