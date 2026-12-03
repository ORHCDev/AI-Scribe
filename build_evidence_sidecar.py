"""
Build the ``evidence_metadata.json`` sidecar used by the evidence workflow.

Usage:
    export ANTHROPIC_API_KEY=sk-ant-...
    python build_evidence_sidecar.py

    python build_evidence_sidecar.py \
        --evidence-dir src/FreeScribe.client/chatbot/evidence \
        --output src/FreeScribe.client/chatbot/evidence/evidence_metadata.json
"""

import argparse
import base64
import fnmatch
import json
import logging
import os
import re
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

try:
    from pypdf import PdfReader
    PYPDF_AVAILABLE = True
except ImportError:
    PYPDF_AVAILABLE = False

try:
    import yaml
    YAML_AVAILABLE = True
except ImportError:
    YAML_AVAILABLE = False


REPO_ROOT = Path(__file__).resolve().parent
CLIENT_ROOT = REPO_ROOT / "src" / "FreeScribe.client"
CONFIG_PATH = CLIENT_ROOT / "configs" / "config.yaml"
DEFAULT_EVIDENCE_DIR = CLIENT_ROOT / "chatbot" / "evidence"

SIDECAR_FILENAME = "evidence_metadata.json"
DEFAULT_MODEL = os.environ.get("ANTHROPIC_MODEL", "claude-sonnet-5-5")
DEFAULT_MAX_CHARS = 120_000
MIN_TEXT_CHARS = 300
MAX_PDF_BYTES = 20 * 1024 * 1024
MAX_PDF_PAGES = 100

# Guideline extraction. Recommendations are the core content of a guideline, so
# they are extracted from the entire document (not a head/tail digest), without
# an item cap, and at a larger per-item length than study recommendations.
GUIDELINE_TYPE = "clinical_guideline"
GUIDELINE_RECOMMENDATION_ITEM_CHARS = 1_200
GUIDELINE_CHUNK_OVERLAP_CHARS = 1_500
GUIDELINE_RECOMMENDATION_MAX_TOKENS = 8_000
MIN_SPLIT_CHARS = 2_000

TYPE_LABELS = {
    "randomized_controlled_trial": "RCT",
    "clinical_guideline": "guideline",
    "meta_analysis": "meta-analysis",
    "systematic_review": "systematic review",
    "observational_study": "observational study",
    "review": "review",
    "other": "other",
}

COMMON_SYSTEM_PROMPT = """\
You are a careful medical evidence librarian. You read clinical guidelines,
randomized controlled trials, meta-analyses and reviews and extract one specific
group of metadata fields at a time.

Use ONLY information explicitly stated in the supplied document. Never invent,
infer, or fill in values from general medical knowledge. If a value is absent,
return null for a single value or [] for a list. Quote exact titles, journals,
numbers and effect sizes. Keep summaries and findings concise and faithful to
the document. Always call the tool requested in the user message.

For clinical practice guidelines, recommendations are the primary content. When
asked to extract recommendations, return EVERY recommendation present in the
supplied text, including its section/topic and class/level of evidence when the
document states them. Never cap, merge away or summarize the recommendation
list.
"""


@dataclass(frozen=True)
class Component:
    """One focused Claude extraction task and its tool schema."""

    key: str
    tool_name: str
    description: str
    schema: dict
    instructions: str
    max_tokens: int = 900


IDENTITY_SCHEMA = {
    "type": "object",
    "properties": {
        "title": {
            "type": ["string", "null"],
            "description": "Full document title as printed, or null.",
        },
        "document_type": {
            "type": "string",
            "enum": list(TYPE_LABELS),
            "description": "Best-fitting document type.",
        },
        "year": {
            "type": ["integer", "null"],
            "description": "Four-digit publication year, or null.",
        },
        "journal": {
            "type": ["string", "null"],
            "description": "Journal or publication venue, or null.",
        },
        "organization": {
            "type": ["string", "null"],
            "description": "Issuing society or body (e.g. ACC, AHA, ESC), or null.",
        },
        "authors": {
            "type": ["string", "null"],
            "description": "First author et al. or a short author list, or null.",
        },
        "study_design": {
            "type": ["string", "null"],
            "description": "e.g. double-blind RCT, meta-analysis of RCTs, or null.",
        },
    },
    "required": [
        "title", "document_type", "year", "journal", "organization",
        "authors", "study_design",
    ],
    "additionalProperties": False,
}

STUDY_DETAILS_SCHEMA = {
    "type": "object",
    "properties": {
        "population_summary": {
            "type": ["string", "null"],
            "description": "Population studied or targeted, concise, or null.",
        },
        "sample_size": {
            "type": ["integer", "null"],
            "description": "Total participants, or null when not stated.",
        },
        "intervention": {
            "type": ["string", "null"],
            "description": "Main intervention/exposure evaluated, or null.",
        },
        "comparator": {
            "type": ["string", "null"],
            "description": "Control/comparator, or null.",
        },
        "primary_outcome": {
            "type": ["string", "null"],
            "description": "Primary outcome or main clinical question, or null.",
        },
    },
    "required": [
        "population_summary", "sample_size", "intervention", "comparator",
        "primary_outcome",
    ],
    "additionalProperties": False,
}

SUMMARY_SCHEMA = {
    "type": "object",
    "properties": {
        "summary": {
            "type": ["string", "null"],
            "description": "Two to four faithful sentences, or null.",
        },
        "key_findings": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Up to six concise findings, with effect sizes if stated.",
        },
        "tags": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Up to ten lowercase clinical keywords.",
        },
    },
    "required": ["summary", "key_findings", "tags"],
    "additionalProperties": False,
}

RECOMMENDATIONS_SCHEMA = {
    "type": "object",
    "properties": {
        "recommendations": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Up to six concise recommendations stated in the text.",
        },
    },
    "required": ["recommendations"],
    "additionalProperties": False,
}

GUIDELINE_OVERVIEW_SCHEMA = {
    "type": "object",
    "properties": {
        "summary": {
            "type": ["string", "null"],
            "description": "Four to six faithful sentences on purpose and conclusions.",
        },
        "scope": {
            "type": ["string", "null"],
            "description": "Clinical topics and decisions the guideline covers, or null.",
        },
        "target_population": {
            "type": ["string", "null"],
            "description": "Patients or population the guideline applies to, or null.",
        },
        "main_clinical_question": {
            "type": ["string", "null"],
            "description": "Main clinical questions or objective, or null.",
        },
        "methodology": {
            "type": ["string", "null"],
            "description": "Evidence review, grading or consensus process described, or null.",
        },
        "key_messages": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Up to twelve key messages or overarching recommendations.",
        },
        "tags": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Up to twelve lowercase clinical keywords.",
        },
    },
    "required": [
        "summary", "scope", "target_population", "main_clinical_question",
        "methodology", "key_messages", "tags",
    ],
    "additionalProperties": False,
}

GUIDELINE_RECOMMENDATIONS_SCHEMA = {
    "type": "object",
    "properties": {
        "recommendations": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Every recommendation in the supplied text, without omission.",
        },
    },
    "required": ["recommendations"],
    "additionalProperties": False,
}


IDENTITY_COMPONENT = Component(
    key="identity",
    tool_name="extract_identity",
    description="Extract the document's bibliographic identity and type.",
    schema=IDENTITY_SCHEMA,
    instructions="""\
Call extract_identity and extract this document's bibliographic identity.

- title: the full title printed on the document.
- document_type: choose the single best enum value. Use
  clinical_guideline for clinical practice guidelines, consensus statements
  and guidance documents that issue recommendations.
- year: the publication year, or null.
- journal: the journal or publication venue, or null.
- organization: the issuing society/body (e.g. ACC, AHA, ESC, CCS), or null.
- authors: first author et al. or a short author list, or null.
- study_design: the design as stated (e.g. double-blind RCT, meta-analysis
  of RCTs, clinical practice guideline), or null.

Use only the document text above. Do not guess from the filename.""",
    max_tokens=700,
)

STUDY_DETAILS_COMPONENT = Component(
    key="study_details",
    tool_name="extract_study_details",
    description="Extract population, sample size, intervention, comparator and outcome.",
    schema=STUDY_DETAILS_SCHEMA,
    instructions="""\
Call extract_study_details and extract the clinical scope of this document.

- population_summary: the population studied, in one concise phrase.
- sample_size: the total number of participants, or null.
- intervention: the main intervention, exposure, or treatment evaluated.
- comparator: the control, usual care, placebo, or comparator, or null.
- primary_outcome: the primary outcome or main clinical question, or null.

Use null when the document does not state a field. Do not infer numbers.""",
    max_tokens=700,
)

STUDY_SUMMARY_COMPONENT = Component(
    key="summary",
    tool_name="extract_summary",
    description="Extract a summary, key findings and retrieval tags.",
    schema=SUMMARY_SCHEMA,
    instructions="""\
Call extract_summary and summarize this document faithfully.

- summary: two to four sentences describing the document's purpose and main
  conclusion.
- key_findings: up to six concise findings. Include effect sizes (RR, HR, OR,
  absolute/relative risk change, NNT, confidence intervals, p-values) when the
  document states them. Do not invent numbers.
- tags: up to ten lowercase clinical keywords or topics useful for retrieval
  (e.g. "heart failure", "sglt2 inhibitor", "atrial fibrillation").

Use only the document text above.""",
    max_tokens=1100,
)

STUDY_RECOMMENDATIONS_COMPONENT = Component(
    key="recommendations",
    tool_name="extract_recommendations",
    description="Extract actionable recommendations stated in the document.",
    schema=RECOMMENDATIONS_SCHEMA,
    instructions="""\
Call extract_recommendations and extract actionable clinical recommendations
that are explicitly stated in this document.

- recommendations: up to six concise, self-contained recommendations. Include
  the class/level/strength of recommendation when stated.
- For a single trial or observational study that contains no explicit
  recommendations, return [] rather than inventing clinical advice.
- Do not turn background facts into recommendations.

Use only the document text above.""",
    max_tokens=900,
)

GUIDELINE_OVERVIEW_COMPONENT = Component(
    key="guideline_overview",
    tool_name="extract_guideline_overview",
    description="Extract a guideline's scope, population, methods and key messages.",
    schema=GUIDELINE_OVERVIEW_SCHEMA,
    instructions="""\
Call extract_guideline_overview and describe this clinical practice guideline.

- summary: four to six sentences on the guideline's purpose, scope and main
  conclusions.
- scope: the clinical topics, conditions and management decisions covered.
- target_population: the patients or population the guideline applies to.
- main_clinical_question: the main clinical questions or objective.
- methodology: how the evidence was reviewed and recommendations were graded
  or agreed (e.g. GRADE, ESC class/level system), or null.
- key_messages: up to twelve key messages or overarching recommendations the
  guideline itself highlights.
- tags: up to twelve lowercase clinical keywords or topics.

Use only the document text above.""",
    max_tokens=2_200,
)

GUIDELINE_RECOMMENDATIONS_COMPONENT = Component(
    key="guideline_recommendations",
    tool_name="extract_guideline_recommendations",
    description=(
        "Extract every recommendation stated in one portion of a clinical "
        "practice guideline."
    ),
    schema=GUIDELINE_RECOMMENDATIONS_SCHEMA,
    instructions="""\
Call extract_guideline_recommendations and extract EVERY recommendation that is
explicitly stated in the supplied portion of this clinical practice guideline.

- Return all recommendations in this portion. Do not cap the list, do not keep
  only the "most important" items, and do not merge separate recommendations.
- Each item must be a self-contained recommendation. When the document states
  them, include the section/topic and the class/level/strength of
  recommendation (e.g. "Class I, Level A").
- Preserve exact wording where practical; only apply light compression.
- Include recommendations from text, tables, boxes and key-message lists.
- Do not include background facts, definitions, epidemiology or trial results
  unless they are part of an explicit recommendation.
- If this portion contains no recommendations, return an empty list.

Use only the supplied text.""",
    max_tokens=GUIDELINE_RECOMMENDATION_MAX_TOKENS,
)

STUDY_COMPONENTS = (
    STUDY_DETAILS_COMPONENT,
    STUDY_SUMMARY_COMPONENT,
    STUDY_RECOMMENDATIONS_COMPONENT,
)
GUIDELINE_COMPONENTS = (GUIDELINE_OVERVIEW_COMPONENT,)


def _configured_evidence_dir() -> Path | None:
    """The Evidence.directory from the client config.yaml, if set.

    Relative paths are resolved from the client root, matching how the client
    resolves the configured evidence directory at runtime. Returns None when
    the config or key is absent, so the default folder is used.
    """
    if not YAML_AVAILABLE:
        logging.warning(
            "PyYAML is not installed, so %s was not read; using the default "
            "evidence folder.", CONFIG_PATH,
        )
        return None
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            config = yaml.safe_load(f) or {}
    except FileNotFoundError:
        return None
    except Exception as exc:
        logging.warning("Could not read %s: %s", CONFIG_PATH, exc)
        return None

    evidence = config.get("Evidence") if isinstance(config, dict) else None
    if not isinstance(evidence, dict):
        return None
    directory = evidence.get("directory")
    if not isinstance(directory, str) or not directory.strip():
        return None
    path = Path(os.path.expanduser(directory.strip()))
    if not path.is_absolute():
        path = CLIENT_ROOT / path
    return path


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Generate the evidence_metadata.json sidecar with Claude.",
    )
    parser.add_argument(
        "--evidence-dir",
        type=Path,
        default=None,
        help=(
            "Folder containing the evidence PDFs. Defaults to Evidence.directory "
            "from configs/config.yaml, or chatbot/evidence when unset."
        ),
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Sidecar output path (default: <evidence-dir>/evidence_metadata.json).",
    )
    parser.add_argument(
        "--model",
        default=DEFAULT_MODEL,
        help=f"Anthropic model id (default: {DEFAULT_MODEL}).",
    )
    parser.add_argument(
        "--max-chars",
        type=int,
        default=DEFAULT_MAX_CHARS,
        help=(
            "Maximum text characters sent per extraction call. Also the chunk "
            f"size used to cover whole guidelines (default: {DEFAULT_MAX_CHARS})."
        ),
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Re-process PDFs that already have a record in the output.",
    )
    parser.add_argument(
        "--only",
        action="append",
        default=[],
        metavar="PATTERN",
        help="Only process filenames matching this substring or glob (repeatable).",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Process at most N new PDFs.",
    )
    parser.add_argument(
        "--no-cache",
        action="store_true",
        help="Disable Anthropic prompt caching across component calls.",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Enable debug logging.",
    )
    return parser.parse_args(argv)


def _normalize_text(text: str) -> str:
    """Collapses PDF whitespace and joins words hyphenated across lines."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"(\w)-\n(\w)", r"\1\2", text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _extract_pdf_text(path: Path) -> str:
    """Returns the normalized text layer of a PDF."""
    if not PYPDF_AVAILABLE:
        raise RuntimeError(
            "pypdf is required to read PDFs. Install it with: pip install pypdf"
        )
    reader = PdfReader(str(path))
    pages: list[str] = []
    for page in reader.pages:
        try:
            pages.append(page.extract_text() or "")
        except Exception as exc:
            logging.debug("Could not extract a page from %s: %s", path.name, exc)
            pages.append("")
    return _normalize_text("\n\n".join(pages))


def _pdf_page_count(path: Path) -> int:
    """Returns a PDF's page count, or 0 when it cannot be read."""
    if not PYPDF_AVAILABLE:
        return 0
    try:
        return len(PdfReader(str(path)).pages)
    except Exception:
        return 0


def _trim_references(text: str) -> str:
    """Drops a trailing reference list so the text budget goes to content."""
    lines = text.split("\n")
    for index in range(len(lines) - 1, len(lines) // 2, -1):
        heading = re.sub(
            r"^\d+(\.\d+)*\.?\s*", "", lines[index].strip()
        ).strip().rstrip(":").casefold()
        if heading in {"references", "bibliography"}:
            return "\n".join(lines[:index]).rstrip()
    return text


def _document_digest(text: str, max_chars: int) -> str:
    """Front-and-back digest of a long document, within the char budget."""
    text = _trim_references(text)
    if max_chars <= 0 or len(text) <= max_chars:
        return text
    head_chars = int(max_chars * 0.7)
    tail_chars = max_chars - head_chars
    return (
        text[:head_chars]
        + "\n\n[... middle of document omitted ...]\n\n"
        + text[-tail_chars:]
    )


def _chunk_text(
    text: str, chunk_chars: int, overlap_chars: int
) -> list[str]:
    """Splits text into overlapping chunks at natural boundaries.

    Guideline recommendations can appear anywhere in a long document, so the
    whole text is covered rather than a head/tail digest. Chunks overlap a
    little so a recommendation split across a boundary is still seen whole.
    """
    text = _trim_references(text)
    if not text.strip():
        return []
    if chunk_chars <= 0 or len(text) <= chunk_chars:
        return [text]

    chunks: list[str] = []
    start = 0
    length = len(text)
    while start < length:
        end = min(start + chunk_chars, length)
        if end < length:
            window = text[start:end]
            split = max(
                window.rfind("\n\n"),
                window.rfind("\n"),
                window.rfind(". "),
                window.rfind("; "),
                window.rfind(" "),
            )
            if split >= int(chunk_chars * 0.5):
                end = start + split + 1
        chunk = text[start:end].strip()
        if chunk:
            chunks.append(chunk)
        if end >= length:
            break
        step = end - start
        overlap = min(max(0, overlap_chars), max(0, step // 4))
        start = end - overlap
    return chunks


def _split_text_in_half(text: str) -> tuple[str, str]:
    """Splits a chunk into two near-equal parts at a natural boundary."""
    if len(text) < 2:
        return text, ""
    middle = len(text) // 2
    split = max(
        text.rfind("\n\n", 0, middle),
        text.rfind("\n", 0, middle),
        text.rfind(". ", 0, middle),
    )
    if split < middle // 2:
        split = middle
    return text[: split + 1], text[split + 1 :]


def _text_document_block(text: str, use_cache: bool) -> dict:
    """Builds a text content block for Claude."""
    block = {"type": "text", "text": f"<document>\n{text}\n</document>"}
    if use_cache:
        block["cache_control"] = {"type": "ephemeral"}
    return block


def _build_document_block(
    path: Path, max_chars: int, use_cache: bool, text: str | None = None
) -> dict:
    """Builds the Anthropic content block for one PDF.

    Uses a text digest when the PDF has a text layer. Scanned PDFs that fit
    Anthropic's PDF limits are sent as a native document block instead.
    """
    if text is None:
        try:
            text = _extract_pdf_text(path)
        except Exception as exc:
            logging.debug("Text extraction failed for %s: %s", path.name, exc)
            text = ""

    if len(text) >= MIN_TEXT_CHARS:
        return _text_document_block(
            _document_digest(text, max_chars), use_cache
        )

    size = path.stat().st_size
    pages = _pdf_page_count(path)
    if size > MAX_PDF_BYTES or (pages and pages > MAX_PDF_PAGES):
        raise RuntimeError(
            f"{path.name} has no usable text layer and is too large for "
            f"Anthropic's PDF input ({size} bytes, {pages} pages)."
        )
    data = base64.b64encode(path.read_bytes()).decode("ascii")
    return {
        "type": "document",
        "source": {
            "type": "base64",
            "media_type": "application/pdf",
            "data": data,
        },
    }


def _tool_definitions(components: tuple[Component, ...]) -> list[dict]:
    """The tool definitions for the components used in one extraction call."""
    return [
        {
            "name": component.tool_name,
            "description": component.description,
            "input_schema": component.schema,
        }
        for component in components
    ]


def _call_component(
    client,
    model: str,
    component: Component,
    document_block: dict,
    tools: list[dict],
) -> tuple[dict, str | None]:
    """Runs one focused extraction call and returns (tool input, stop reason)."""
    response = client.messages.create(
        model=model,
        max_tokens=component.max_tokens,
        system=COMMON_SYSTEM_PROMPT,
        tools=tools,
        tool_choice={"type": "tool", "name": component.tool_name},
        messages=[
            {
                "role": "user",
                "content": [
                    document_block,
                    {"type": "text", "text": component.instructions},
                ],
            }
        ],
    )
    for block in response.content:
        if (
            getattr(block, "type", None) == "tool_use"
            and getattr(block, "name", None) == component.tool_name
        ):
            return dict(block.input), getattr(response, "stop_reason", None)
    raise RuntimeError(
        f"Claude did not call {component.tool_name}; "
        f"response blocks: {[getattr(b, 'type', type(b).__name__) for b in response.content]}"
    )


def _clean_text(value, limit: int = 600) -> str | None:
    """Single-line, length-limited text; None for empty values."""
    if value is None:
        return None
    text = " ".join(str(value).split()).strip()
    if not text:
        return None
    if len(text) > limit:
        text = text[: max(0, limit - 3)].rstrip(" ,;:.-") + "..."
    return text


def _clean_int(value, low: int = 1, high: int = 10_000_000) -> int | None:
    """A bounded integer, or None when the value is not usable."""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = int(float(str(value).replace(",", "").strip()))
    except (TypeError, ValueError):
        return None
    return number if low <= number <= high else None


def _clean_year(value) -> int | None:
    """A plausible four-digit publication year, or None."""
    year = _clean_int(value, low=1900, high=2100)
    return year


def _clean_list(
    value, limit: int | None, item_limit: int
) -> list[str]:
    """Normalized, de-duplicated, length-limited list of strings.

    ``limit`` may be None for lists that must not be capped (guideline
    recommendations).
    """
    if not isinstance(value, (list, tuple)):
        return []
    items: list[str] = []
    seen: set[str] = set()
    for raw in value:
        text = _clean_text(raw, item_limit)
        if not text:
            continue
        key = " ".join(text.casefold().split())
        if key in seen:
            continue
        seen.add(key)
        items.append(text)
        if limit is not None and len(items) >= limit:
            break
    return items


_GUIDELINE_NAME_HINTS = ("guideline", "guidelines", "consensus statement")
_GUIDELINE_TEXT_HINTS = (
    "class of recommendation",
    "level of evidence",
    "guidelines for the management",
)


def _looks_like_guideline(name: str, text: str) -> bool:
    """Fallback classification when the identity call is unavailable."""
    low_name = name.casefold()
    if any(hint in low_name for hint in _GUIDELINE_NAME_HINTS):
        return True
    low_text = text[:20_000].casefold()
    return any(hint in low_text for hint in _GUIDELINE_TEXT_HINTS)


def _assemble_record(
    path: Path, components: dict[str, dict], is_guideline: bool
) -> dict:
    """Combines Claude's component outputs into one sidecar record."""
    identity = components.get("identity") or {}
    doc_type = str(identity.get("document_type") or "").strip()
    record = {
        "file": path.name,
        "aliases": [path.name, path.stem],
        "title": _clean_text(identity.get("title"), 300) or path.stem,
        "type": (
            "guideline" if is_guideline
            else TYPE_LABELS.get(doc_type, "other")
        ),
        "year": _clean_year(identity.get("year")),
        "journal": _clean_text(identity.get("journal"), 200),
        "organization": _clean_text(identity.get("organization"), 200),
        "authors": _clean_text(identity.get("authors"), 300),
        "study_design": _clean_text(identity.get("study_design"), 200),
    }

    if is_guideline:
        overview = components.get("guideline_overview") or {}
        recs = components.get("guideline_recommendations") or {}
        recommendations = _clean_list(
            recs.get("recommendations"),
            None,
            GUIDELINE_RECOMMENDATION_ITEM_CHARS,
        )
        record.update({
            "scope": _clean_text(overview.get("scope"), 800),
            "target_population": _clean_text(
                overview.get("target_population"), 600),
            "recommendation_methodology": _clean_text(
                overview.get("methodology"), 600),
            "population_summary": _clean_text(
                overview.get("target_population"), 600),
            "intervention": _clean_text(overview.get("scope"), 600),
            "primary_outcome": _clean_text(
                overview.get("main_clinical_question"), 500),
            "summary": _clean_text(overview.get("summary"), 1800),
            "key_findings": _clean_list(
                overview.get("key_messages"), 12, 400),
            "recommendation_count": len(recommendations),
            "recommendations": recommendations,
            "tags": [
                tag.casefold()
                for tag in _clean_list(overview.get("tags"), 12, 60)
            ],
        })
        if not record["study_design"]:
            record["study_design"] = "clinical practice guideline"
    else:
        details = components.get("study_details") or {}
        summary = components.get("summary") or {}
        recs = components.get("recommendations") or {}
        record.update({
            "sample_size": _clean_int(details.get("sample_size")),
            "population_summary": _clean_text(
                details.get("population_summary"), 400),
            "intervention": _clean_text(details.get("intervention"), 300),
            "comparator": _clean_text(details.get("comparator"), 300),
            "primary_outcome": _clean_text(
                details.get("primary_outcome"), 300),
            "summary": _clean_text(summary.get("summary"), 1200),
            "key_findings": _clean_list(
                summary.get("key_findings"), 6, 300),
            "recommendations": _clean_list(
                recs.get("recommendations"), 6, 300),
            "tags": [
                tag.casefold()
                for tag in _clean_list(summary.get("tags"), 10, 60)
            ],
        })

    return {
        key: value
        for key, value in record.items()
        if value not in (None, "", []) or key in ("file", "title")
    }


def _extract_recommendations_from_chunk(
    client, model: str, text: str
) -> list[str]:
    """Extracts every recommendation from one guideline text portion.

    When Claude's output is cut off at the token limit, the portion is split
    and re-processed so recommendations near the end are not lost.
    """
    block = _text_document_block(text, use_cache=False)
    try:
        result, stop_reason = _call_component(
            client,
            model,
            GUIDELINE_RECOMMENDATIONS_COMPONENT,
            block,
            _tool_definitions((GUIDELINE_RECOMMENDATIONS_COMPONENT,)),
        )
    except Exception as exc:
        if len(text) >= MIN_SPLIT_CHARS:
            logging.warning(
                "    extraction failed (%s); splitting a %d-character portion",
                exc, len(text),
            )
            left, right = _split_text_in_half(text)
            if right:
                return (
                    _extract_recommendations_from_chunk(client, model, left)
                    + _extract_recommendations_from_chunk(client, model, right)
                )
        raise

    items = _clean_list(
        result.get("recommendations"),
        None,
        GUIDELINE_RECOMMENDATION_ITEM_CHARS,
    )
    if stop_reason == "max_tokens" and len(text) >= MIN_SPLIT_CHARS:
        left, right = _split_text_in_half(text)
        if right:
            logging.info(
                "    output truncated; splitting a %d-character portion",
                len(text),
            )
            items = (
                _extract_recommendations_from_chunk(client, model, left)
                + _extract_recommendations_from_chunk(client, model, right)
            )
    return items


def _process_study_document(
    path: Path,
    components: dict[str, dict],
    client,
    model: str,
    document_block: dict,
) -> None:
    """Runs the focus components used for trials, reviews and other documents."""
    for component in STUDY_COMPONENTS:
        try:
            result, _ = _call_component(
                client,
                model,
                component,
                document_block,
                _tool_definitions((component,)),
            )
            components[component.key] = result
            logging.debug("  %s: %s", component.key, result)
        except Exception as exc:
            logging.warning(
                "  %s failed for %s: %s", component.key, path.name, exc
            )


def _process_guideline_document(
    path: Path,
    components: dict[str, dict],
    client,
    model: str,
    max_chars: int,
    use_cache: bool,
    text: str,
    document_block: dict,
) -> None:
    """Runs guideline-specific extraction across the whole document text."""
    try:
        result, _ = _call_component(
            client,
            model,
            GUIDELINE_OVERVIEW_COMPONENT,
            document_block,
            _tool_definitions((GUIDELINE_OVERVIEW_COMPONENT,)),
        )
        components[GUIDELINE_OVERVIEW_COMPONENT.key] = result
        logging.debug("  %s: %s", GUIDELINE_OVERVIEW_COMPONENT.key, result)
    except Exception as exc:
        logging.warning(
            "  %s failed for %s: %s",
            GUIDELINE_OVERVIEW_COMPONENT.key, path.name, exc,
        )

    try:
        if len(text) >= MIN_TEXT_CHARS:
            chunks = _chunk_text(
                text, max_chars, GUIDELINE_CHUNK_OVERLAP_CHARS)
            logging.info(
                "  %s: extracting recommendations from %d text chunk(s)",
                path.name, len(chunks),
            )
            recommendations: list[str] = []
            for index, chunk in enumerate(chunks, 1):
                logging.info(
                    "    chunk %d/%d (%d characters)",
                    index, len(chunks), len(chunk),
                )
                try:
                    recommendations.extend(
                        _extract_recommendations_from_chunk(
                            client, model, chunk)
                    )
                except Exception as exc:
                    logging.warning(
                        "    chunk %d/%d failed for %s: %s",
                        index, len(chunks), path.name, exc,
                    )
        else:
            # Scanned PDF without a text layer: let Claude read the PDF block
            # directly. This is limited by Anthropic's PDF page/byte limits.
            result, _ = _call_component(
                client,
                model,
                GUIDELINE_RECOMMENDATIONS_COMPONENT,
                document_block,
                _tool_definitions((GUIDELINE_RECOMMENDATIONS_COMPONENT,)),
            )
            recommendations = _clean_list(
                result.get("recommendations"),
                None,
                GUIDELINE_RECOMMENDATION_ITEM_CHARS,
            )
        components[GUIDELINE_RECOMMENDATIONS_COMPONENT.key] = {
            "recommendations": recommendations,
        }
        logging.info(
            "  %s: extracted %d recommendation(s)",
            path.name, len(recommendations),
        )
    except Exception as exc:
        logging.warning(
            "  %s failed for %s: %s",
            GUIDELINE_RECOMMENDATIONS_COMPONENT.key, path.name, exc,
        )


def _process_pdf(
    path: Path,
    client,
    model: str,
    max_chars: int,
    use_cache: bool,
) -> dict:
    """Runs the type-appropriate components for one PDF and assembles its record."""
    logging.info("Processing %s", path.name)
    text = ""
    try:
        text = _extract_pdf_text(path)
    except Exception as exc:
        logging.debug("Text extraction failed for %s: %s", path.name, exc)
    document_block = _build_document_block(
        path, max_chars, use_cache, text)

    components: dict[str, dict] = {}
    identity: dict = {}
    try:
        identity, _ = _call_component(
            client,
            model,
            IDENTITY_COMPONENT,
            document_block,
            _tool_definitions((IDENTITY_COMPONENT,)),
        )
        components[IDENTITY_COMPONENT.key] = identity
        logging.debug("  %s: %s", IDENTITY_COMPONENT.key, identity)
    except Exception as exc:
        logging.warning(
            "  %s failed for %s: %s", IDENTITY_COMPONENT.key, path.name, exc
        )

    doc_type = str(identity.get("document_type") or "").strip()
    if doc_type == GUIDELINE_TYPE:
        is_guideline = True
    elif doc_type in ("", "other"):
        is_guideline = _looks_like_guideline(path.name, text)
    else:
        is_guideline = False

    if is_guideline:
        _process_guideline_document(
            path, components, client, model, max_chars, use_cache,
            text, document_block,
        )
    else:
        _process_study_document(
            path, components, client, model, document_block)

    if not components:
        raise RuntimeError(f"All component calls failed for {path.name}")
    return _assemble_record(path, components, is_guideline)


def _load_existing_records(output: Path) -> dict[str, dict]:
    """Reads existing sidecar records keyed by PDF filename."""
    if not output.is_file():
        return {}
    try:
        raw = json.loads(output.read_text(encoding="utf-8"))
    except Exception as exc:
        logging.warning("Could not read existing sidecar %s: %s", output, exc)
        return {}

    if isinstance(raw, list):
        records = raw
    elif isinstance(raw, dict):
        records = raw.get("documents") or raw.get("studies") or []
        if isinstance(records, dict):
            records = [
                {**meta, "file": name}
                for name, meta in records.items()
                if isinstance(meta, dict)
            ]
    else:
        records = []

    existing: dict[str, dict] = {}
    for record in records:
        if isinstance(record, dict):
            name = record.get("file") or record.get("filename")
            if name:
                existing[str(name)] = record
    return existing


def _write_output(output: Path, records: dict[str, dict], model: str) -> None:
    """Atomically writes the sidecar with records sorted by filename."""
    output.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": 1,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "model": model,
        "documents": sorted(
            records.values(), key=lambda r: str(r.get("file", "")).lower()
        ),
    }
    tmp = output.with_name(output.name + ".tmp")
    tmp.write_text(
        json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    os.replace(tmp, output)


def _matches(name: str, patterns: list[str]) -> bool:
    """True when the filename matches any substring or glob pattern."""
    if not patterns:
        return True
    low = name.casefold()
    for pattern in patterns:
        wanted = pattern.casefold()
        if fnmatch.fnmatch(low, wanted) or wanted in low:
            return True
    return False


def _make_client():
    """Creates the Anthropic client, with a clear error when unavailable."""
    try:
        import anthropic
    except ImportError as exc:
        raise SystemExit(
            "The Anthropic SDK is not installed. Run: pip install anthropic"
        ) from exc
    if not os.environ.get("ANTHROPIC_API_KEY"):
        raise SystemExit(
            "Set ANTHROPIC_API_KEY in your environment before running this script."
        )
    return anthropic.Anthropic(max_retries=5)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)s %(message)s",
    )

    evidence_dir: Path = (
        args.evidence_dir or _configured_evidence_dir() or DEFAULT_EVIDENCE_DIR
    )
    output: Path = args.output or (evidence_dir / SIDECAR_FILENAME)
    if not evidence_dir.is_dir():
        logging.error("Evidence folder not found: %s", evidence_dir)
        return 2

    pdfs = sorted(
        (
            path
            for path in evidence_dir.iterdir()
            if path.is_file()
            and path.suffix.casefold() == ".pdf"
            and _matches(path.name, args.only)
        ),
        key=lambda path: path.name.casefold(),
    )
    if not pdfs:
        logging.error("No matching PDFs found in %s", evidence_dir)
        return 2

    existing = _load_existing_records(output)
    pending = [
        path
        for path in pdfs
        if args.force or path.name not in existing
    ]
    if args.limit is not None:
        pending = pending[: max(0, args.limit)]

    logging.info(
        "Found %d PDF(s); %d already in the sidecar; %d to process.",
        len(pdfs), len(pdfs) - len(pending), len(pending),
    )
    if not pending:
        return 0

    client = _make_client()
    records = dict(existing)
    failures: list[str] = []

    for index, path in enumerate(pending, 1):
        logging.info("[%d/%d] %s", index, len(pending), path.name)
        try:
            record = _process_pdf(
                path,
                client,
                args.model,
                args.max_chars,
                not args.no_cache,
            )
            records[path.name] = record
            _write_output(output, records, args.model)
        except Exception as exc:
            logging.error("Failed to process %s: %s", path.name, exc)
            failures.append(path.name)

    logging.info(
        "Wrote %d record(s) to %s", len(records), output
    )
    if failures:
        logging.warning(
            "%d PDF(s) failed and were not written: %s",
            len(failures), ", ".join(failures),
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
