# Builds the guideline / RCT index (RAG/guideline_index/) from the PDFs in chatbot/evidence/, the folder
# evidence_search reads too (guidelines and RCT papers together). Run from src/FreeScribe.client:
#     python -m chatbot.RAG.ingest_guidelines [--pdf-dir DIR [DIR ...]] [--out DIR] [--dry-run]
# --dry-run extracts and chunks only (no embedding model needed) and prints stats.

import argparse
import hashlib
import json
import re
from collections import Counter
from pathlib import Path

import pymupdf as fitz

from chatbot.RAG.guideline_index import CHUNKS_FILE, DEFAULT_INDEX_DIR, EMBEDDINGS_FILE, context_text

# The same folder evidence_search (rct_library) reads: guideline and RCT PDFs together
DEFAULT_PDF_DIR = Path(__file__).resolve().parents[1] / "evidence"
MODEL_NAME = "abhinand/MedEmbed-base-v0.1"

# Display names for known files; anything else falls back to the filename.
KNOWN_SOURCES = {
    "2026_ACC_AHA_Dyslipidemia": "2026 ACC/AHA Guideline on the Management of Dyslipidemia",
    "2021_ESC_CVD_Prevention": "2021 ESC Guidelines on Cardiovascular Disease Prevention",
    "2019_ACC_AHA_Primary_Prevention": "2019 ACC/AHA Guideline on the Primary Prevention of Cardiovascular Disease",
    "2023_AHA_ACC_Chronic_Coronary_Disease": "2023 AHA/ACC Guideline for the Management of Chronic Coronary Disease",
}

HEADING_RE = re.compile(r"^(\d{1,2}(?:\.\d{1,2}){0,3})\.?\s+([A-Z][^\n]{2,80})$")
AUTHOR_RE = re.compile(r"\b[A-Z][a-zA-Z'\-]+ [A-Z]{1,3}[,.]")       # "Arnett DK,"
CITATION_RE = re.compile(r"\b(?:19|20)\d{2};\s?\d+(?:\(\d+\))?:")  # "2019;140:"
WS_RE = re.compile(r"[ \t]+")
# End-of-document reference list: "REFERENCES" (AHA/ACC) or "14. References" (ESC) as a heading, i.e. alone or
# followed by the first reference ("References 1. ACCF/AHA Task Force ..."). Not the 2025 AHA/ACC table note
# "References that support the recommendations are summarized ...", which follows every recommendation table.
REFERENCES_START_RE = re.compile(
    r"(?:^|\s)(?:(?:\d{1,2}\.\s*)?(?:REFERENCES|References)(?=\s*$|\s+1\.\s)|PRESIDENTS AND STAFF(?=\s|$))"
)
SINGLE_REF_RE = re.compile(r"^S?\d{1,3}(?:[.-]\d{1,3})*\.\s+[A-Z][a-zA-Z'\-]+ [A-Z]{1,3}[,.]")

# Journal page numbers. 2019/2023 Circulation PDFs embed e-page labels; the ESC copy has no
# printed numbers but its 111 pages are exactly Eur Heart J 42:3227-3337; the 2026 JACC
# file is the in-press version without journal pagination, so its own page numbers are used.
PAGE_OFFSETS = {"2021_ESC_CVD_Prevention": 3226}
IN_PRESS = {"2026_ACC_AHA_Dyslipidemia"}

# "What's new" / "Top 10 take-home" summary pages: their tables are often mis-extracted
# (COR column shifted), so chunks there are tagged kind="summary" and ranked lower.
SUMMARY_PAGE_RE = re.compile(
    r"N/A\s*COR|Top 10 Take-Home|TOP 10 TAKE-HOME|New or revised|What is new|version\s+Class"
)

# ACC/AHA recommendation rows: "<COR> <LOE> <n>. <text>", e.g. "2b B-R 1. In patients with CCD, ..."
AHA_COR = r"(?:3: ?No Benefit|3: ?Harm|III: ?No Benefit|III: ?Harm|2a|2b|IIa|IIb|1|I)"
AHA_LOE = r"(?:B-NR|B-R|C-LD|C-EO|A)[*†‡]*(?:\s+(?:B-NR|B-R|C-LD|C-EO)[*†‡]*)*"
AHA_REC_RE = re.compile(rf"(?<![\w.:])(?P<cor>{AHA_COR})\s+(?P<loe>{AHA_LOE})\s+(?P<num>\d{{1,2}})\.\s+(?=[A-Z])")
AHA_REC_STOP_RE = re.compile(
    r"\s(?:Synopsis|Recommendation-Specific Supportive Text|Cost Value Statement|Continued COR LOE|"
    r"continued in the next column|COR LOE|Value Statement|References that support)\b"
    # 2025 AHA/ACC rows run straight into the supportive text: a sentence end with its citation numbers,
    # then a new sentence (" ... (Table 4).1,2 Although ...")
    r"|(?<=[.)])\d[\d,–\-]*\s+(?=[A-Z*])"
    # a figure / table caption that the PDF text puts right after the row ("FIGURE 18 Adults With ...")
    r"|\s(?=(?:FIGURE|TABLE)\s+\d+\b|Figure\s+\d+\.\s+[A-Z]|Table\s+\d+\.\s+[A-Z])"
)
# ACC/AHA recommendations are nearly always one sentence: a row longer than this is cut at its first sentence end.
AHA_ONE_SENTENCE_OVER = 600


def _first_sentence(text: str) -> str:
    """Text up to the first sentence end (period + citation marks, then a capital), skipping abbreviations
    such as "U.S." or "vs."."""
    for m in re.finditer(r"\.[\d,–\-*†‡]*\s+(?=[A-Z])", text):
        before = text[max(0, m.start() - 4): m.start()]
        if re.search(r"(?:\b[A-Z]|\bvs|\beg|\bie|\bal|\bFig|\bNo)$", before):
            continue
        return text[: m.end()].strip()
    return text
# ESC recommendation rows end with the class and level: "... is recommended.495 I B"
ESC_REC_END_RE = re.compile(r"(?<=[.\d)])[a-d]?\s*(?P<cor>IIa|IIb|III|I)\s(?P<loe>[ABC])(?=\s|$)")
ESC_TABLE_HEAD_RE = re.compile(r"(?:Recommendations?\s+)?Class\s?a?\s*Level\s?b?")
# An ESC "row" that holds a section number (4.6.3.2.1.) or a "... are shown in ..." sentence is narrative text
# that ran into the next row's class/level, not a recommendation.
ESC_NARRATIVE_RE = re.compile(r"(?:^|\s)\d+(?:\.\d+){2,}\.?\s+[A-Z]|\bare shown in\b")

# Older ACC/AHA guidelines (about 2014 and before): a "Class I" / "Class IIa" / "Class III: Harm" heading, then
# numbered recommendations, each ending "(Level of Evidence: B)".
OLD_LOE_RE = re.compile(r"\(\s*Level of Evidence:?\s*(?P<loe>[ABC])\s*\)")
OLD_CLASS_RE = re.compile(r"(?:^|\s)Class\s+(?P<cor>IIa|IIb|III|I)(?::\s*(?P<qual>No Benefit|Harm))?\s+(?=\d{1,2}\.\s+[A-Z])")
ITEM_RE = re.compile(r"(?:^|\s)\d{1,2}\.\s+(?=[A-Z])")

# CCS and other GRADE guidelines: numbered "We recommend / We suggest ..." items ending
# "(Strong Recommendation; High-Quality Evidence)".
GRADE_RE = re.compile(
    r"\(\s*(?P<strength>Strong|Conditional|Weak)\s+Recommendations?\s*[;,]\s*"
    r"(?P<quality>High|Moderate|Low|Very[\s-]*Low)[\s-]*Quality\s+(?:of\s+)?Evidence\s*\)",
    re.IGNORECASE,
)
GRADE_HEAD_RE = re.compile(r"(?:^|\s)RECOMMENDATIONS?\s")
GRADE_VERB_RE = re.compile(r"\bWe\s+(?:strongly\s+)?(?:recommend|suggest)", re.IGNORECASE)
# Wording every graded recommendation has; a "row" without it is a figure legend or table that was caught.
REC_VERB_RE = re.compile(
    r"recommend|\bshould\b|reasonable|considered|indicated|useful|beneficial|effective|preferred|harmful"
    r"|\bmay be\b|\bcan be\b|appropriate|warranted|advised|encouraged|\bmust\b|\bnot\b|\bavoid", re.IGNORECASE)
MAX_REC_CHARS = 700
# Reference numbers after a recommendation's last sentence, with an optional footnote mark: ".495", ".*1–23",
# "(see Table 10)91,92,162", ".S2.1-1–S2.1-14". Only after a bracket or after a period that follows a non-digit,
# so a number such as "2.5" at the end is kept.
TRAILING_CITATION_RE = re.compile(
    r"(?:(?<=\D\.)|(?<=\)))\s*[*†‡]?\s*[a-d]?\s*(?:S?\d{1,4}(?:\.\d{1,3})*(?:[-–]S?\d{1,4}(?:\.\d{1,3})*)?\s*[,–-]?\s*)+$")


def _last_sentences(body: str, limit: int = MAX_REC_CHARS) -> str:
    """For a row that caught a figure legend or table before the recommendation (two-column PDFs): keep the
    recommendation sentences just before the grade, from the first sentence start inside the last `limit`
    characters."""
    if len(body) <= limit:
        return body
    tail = body[-limit:]
    cut = re.search(r"[.)]\d*[,\d–\-]*\s+(?=[A-Z])", tail)
    return tail[cut.end():] if cut else tail


def _is_heading(block: str) -> re.Match | None:
    """Section headings like '4.2.1 Statin Therapy'; not numbered recommendations or table rows."""
    m = HEADING_RE.match(block)
    if not m:
        return None
    title = m.group(2)
    if title.endswith((".", ",", ";", ":", "-")) or re.search(r"[a-z]\d|\d$", title):
        return None
    # COR/LOE table cells ("1 B-NR", "2a C-LD") and other codes are not headings.
    if not re.search(r"[A-Za-z]{4,}", title):
        return None
    if "." not in m.group(1) and not (title.isupper() or len(title.split()) <= 3):
        return None
    return m


def _fix_symbols(text: str, doc_text: str) -> str:
    """Some ACC/AHA PDFs map the ≥ / ≤ glyphs to '$' / '#'. Only remap when the
    document clearly uses that encoding (more '$<digit>' than real '≥')."""
    if len(re.findall(r"\$\d", doc_text)) > doc_text.count("≥"):
        text = re.sub(r"\$(?=\d)", "≥", text)
    if doc_text.count("≤") == 0:
        text = re.sub(r"#(?=\d)", "≤", text)
    # ESC encodes ≥ / ≤ as ">_" / "<_".
    text = text.replace(">_", "≥").replace("<_", "≤")
    # ESC writes doses as "2 X 2 g/day" (2 × 2 g); the LLM misread it as "2-2 g/day".
    text = re.sub(r"(?<=\d) X (?=\d)", " × ", text)
    text = re.sub(r"\b(\d) (\d) g/day", r"\1 × \2 g/day", text)  # same dose with the × glyph dropped
    return text


def _is_noise(block: str) -> bool:
    """Reference lists and author disclosure (relationships-with-industry) tables."""
    if SINGLE_REF_RE.match(block):
        return True
    if len(CITATION_RE.findall(block)) >= 2:
        return True
    if len(AUTHOR_RE.findall(block)) >= 6:
        return True
    if block.count("None") >= 5:
        return True
    # Keyword lists ("◼ aspirin ◼ statins ...") and tables of contents (dot leaders).
    if block.count("◼") >= 4 or block.count("�") >= 8 or re.search(r"(?:\.\s?){8,}", block):
        return True
    return False


def _source_meta(pdf: Path) -> tuple[str, int | None]:
    stem = pdf.stem
    return KNOWN_SOURCES.get(stem, stem.replace("_", " ")), _filename_year(stem)


YEAR_RE = re.compile(r"(19[5-9]\d|20[0-4]\d)(?!\d)")
# Where a journal article states its own year on the first pages (not years of the papers it cites)
PUBLISHED_YEAR_RE = re.compile(
    r"(?:©|\(c\)|Copyright|Published(?: online)?|Accepted|Received|Circulation\.?|Hypertension\.?|"
    r"J Am Coll Cardiol\.?|JACC|Eur Heart J\.?|European Heart Journal|Can J Cardiol\.?|N Engl J Med|Lancet)"
    r"\D{0,40}?((?:19|20)\d{2})(?!\d)", re.IGNORECASE)


def _filename_year(stem: str) -> int | None:
    """First 19xx/20xx year in the filename ("12006_Lipid" -> 2006, "jones-et-al-2025-..." -> 2025)."""
    m = YEAR_RE.search(stem)
    return int(m.group(1)) if m else None


def _doc_year(pdf: Path, head_text: str = "") -> int | None:
    """Publication year: from the filename, else the latest year the first pages give next to a copyright /
    journal / published line, else the most common year on those pages."""
    year = _filename_year(pdf.stem)
    if year:
        return year
    stated = [int(y) for y in PUBLISHED_YEAR_RE.findall(head_text or "") if 1950 <= int(y) <= 2049]
    if stated:
        return max(stated)
    years = [int(y) for y in YEAR_RE.findall(head_text or "")]
    return Counter(years).most_common(1)[0][0] if years else None


RCT_FILE_RE = re.compile(r"^RCT\b", re.IGNORECASE)
# Words in a filename that mark a guideline-type document (guideline, consensus, statement, society name, ...)
GUIDELINE_NAME_RE = re.compile(
    r"guideline|statement|consensus|focused.?update|update|pathway|position|expert|definition|recommendation"
    r"|\b(?:acc|aha|accf|esc|ccs|chep|esh|hrs|ase|scai|hfsa|canadian)\b"
    r"|(?:acc|aha|esc|ccs)(?=[^a-z]|$)|(?<=[^a-z])(?:acc|aha|esc|ccs)",
    re.IGNORECASE,
)
# Phrases on a document's first pages: guideline-type documents name their writing committee / task force and
# their recommendation classes; research papers describe randomization and patients assigned to arms.
GUIDELINE_TEXT_RE = re.compile(
    r"practice guideline|guidelines? (?:for|on)|task force|writing (?:committee|group)|class of recommendation"
    r"|level of evidence|scientific statement|consensus (?:statement|document)|expert consensus|position (?:paper|statement)"
    r"|(?:strong|conditional|weak) recommendation|quality evidence|\bGRADE\b",
    re.IGNORECASE,
)
STUDY_TEXT_RE = re.compile(r"randomly assigned|were randomi[sz]ed|placebo|trial registration|clinicaltrials\.gov",
                           re.IGNORECASE)
SIDECAR_STUDY = {"rct", "trial", "study", "randomized controlled trial", "cohort", "meta-analysis"}
SIDECAR_GUIDELINE = {"guideline", "consensus", "statement", "scientific statement", "position paper", "pathway"}


def _sidecar_type(pdf: Path) -> str | None:
    """"study" / "guideline" from a <pdf name>.json sidecar ("doc_type" or "study_design"), if there is one."""
    sidecar = pdf.with_suffix(".json")
    if not sidecar.is_file():
        return None
    try:
        meta = json.loads(sidecar.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    value = str(meta.get("doc_type") or meta.get("study_design") or "").strip().lower()
    if value in SIDECAR_STUDY:
        return "study"
    if value in SIDECAR_GUIDELINE:
        return "guideline"
    return None


def _doc_type(pdf: Path, recommendations: int = 0, head_text: str = "") -> str:
    """"study" for a trial or other research paper, "guideline" for guidelines, consensus documents and
    scientific statements. In order:
    1. "RCT <trial> for <condition> <year>.pdf" (how the clinic names trial papers) -> study
    2. a sidecar <pdf name>.json with "doc_type" or "study_design" (rct, trial, guideline, ...) decides
    3. recommendation rows were extracted -> guideline
    4. the filename names a guideline-type document or a guideline society (ESC, ACC, AHA, CCS, ...) -> guideline
    5. the first pages read like a guideline (task force, writing committee, level of evidence, ...) more than
       like a trial (randomly assigned, placebo, ...) -> guideline
    6. anything else (e.g. "01 - REDUCE-IT NEJM.pdf", "1nejmoa1600176.pdf") -> study
    A sidecar fixes any file these rules get wrong: {"doc_type": "guideline"} or {"doc_type": "rct"}."""
    if RCT_FILE_RE.match(pdf.stem):
        return "study"
    sidecar = _sidecar_type(pdf)
    if sidecar:
        return sidecar
    if recommendations:
        return "guideline"
    if GUIDELINE_NAME_RE.search(pdf.stem):
        return "guideline"
    return _type_from_text(head_text)


def _type_from_text(text: str) -> str:
    """"guideline" when the text has more guideline phrases than trial phrases (and at least 2), else "study"."""
    guideline = len(GUIDELINE_TEXT_RE.findall(text or ""))
    study = len(STUDY_TEXT_RE.findall(text or ""))
    return "guideline" if guideline >= 2 and guideline > study else "study"


def _head_text(pdf: Path, pages: int = 3) -> str:
    """Text of the first pages, for _doc_type."""
    try:
        with fitz.open(pdf) as doc:
            return " ".join(doc[i].get_text() for i in range(min(pages, len(doc))))
    except Exception:
        return ""


def _page_blocks(page) -> list[str]:
    blocks = []
    for b in page.get_text("blocks"):
        if b[6] != 0:  # skip image blocks
            continue
        raw = re.sub(r"[\u2000-\u200b\u00a0]", " ", b[4].replace("\u00ad", ""))  # unicode spaces
        raw = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", raw)                  # control chars
        text = WS_RE.sub(" ", raw).strip()
        # re-join words hyphenated across line breaks, then flatten line breaks
        text = re.sub(r"(\w)-\n(\w)", r"\1\2", text)
        text = re.sub(r"\s*\n\s*", " ", text).strip()
        if text:
            blocks.append(text)
    return blocks


def _page_labels(pdf: Path, doc) -> list[str]:
    """Journal page number for every PDF page (see PAGE_OFFSETS / IN_PRESS)."""
    stem = pdf.stem
    if stem in PAGE_OFFSETS:
        return [str(PAGE_OFFSETS[stem] + i) for i in range(1, len(doc) + 1)]
    labels = []
    for i, page in enumerate(doc, start=1):
        raw = page.get_label() or ""
        # pymupdf returns UTF-16 escapes such as "<FEFF0065>596" for "e596"
        label = re.sub(r"<FEFF([0-9A-Fa-f]{4})>", lambda m: chr(int(m.group(1), 16)), raw).lstrip("\ufeff")
        labels.append(label or str(i))
    if stem in IN_PRESS:
        labels = [f"{l} (in-press article page)" for l in labels]
    return labels


def _trim_to_sentence(text: str) -> str:
    """Drop trailing table sub-headings: keep text up to the last sentence end (+ citation digits)."""
    m = list(re.finditer(r"\.(?:[\d,\-–*†‡]+)?(?=\s|$)", text))
    return text[: m[-1].end()].strip() if m else text.strip()


def _recommendations(stream: str, spans: list[tuple]) -> list[dict]:
    """Splits the cleaned document text into one record per guideline recommendation.

    Every detector runs on every document (no choice by filename), and each one only takes text that carries
    an explicit grade in that guideline family's own format, so an informal "is recommended" sentence in the
    discussion is never taken for a recommendation:
      ACC/AHA table rows   "2b B-R 1. In patients with CCD, ..."
      ESC table rows       "... may be considered.85 IIb A"        (only in documents with ESC "Class Level" tables)
      older ACC/AHA        "Class I 1. ... (Level of Evidence: C)"
      CCS / GRADE          "1. We recommend ... (Strong Recommendation; High-Quality Evidence)."
    """
    def meta_at(pos):
        cur = spans[0]
        for sp in spans:
            if sp[0] > pos:
                break
            cur = sp
        return cur  # (start, page_no, section, summary)

    def add(pos, cor, loe, label, body, loose_layout=True):
        # loose_layout: a format whose rows can catch a figure legend or table (old ACC/AHA, CCS); ACC/AHA
        # table rows are reliable, so they are kept whole and not checked for recommendation wording
        body = re.sub(r"\s+", " ", body).strip()
        if loose_layout:
            body = _last_sentences(body)
        _, page, section, summary = meta_at(pos)
        body = TRAILING_CITATION_RE.sub("", body)
        if summary or len(body) < 40 or (loose_layout and not REC_VERB_RE.search(body)):
            return
        recs.append({"page": page, "section": section, "cor": cor, "loe": loe,
                     "text": f"Recommendation ({label}): {body}"})

    recs = []

    # ACC/AHA table rows (2017 and later)
    starts = list(AHA_REC_RE.finditer(stream))
    for i, m in enumerate(starts):
        end = starts[i + 1].start() if i + 1 < len(starts) else len(stream)
        body = stream[m.end(): min(end, m.end() + 1200)]
        stop = AHA_REC_STOP_RE.search(body)
        if stop:
            body = body[: stop.start()]
        cor = re.sub(r"\s+", " ", m.group("cor"))
        loe = re.sub(r"\s+", " ", m.group("loe"))
        body = _trim_to_sentence(body)
        if len(body) > AHA_ONE_SENTENCE_OVER:
            body = _first_sentence(body)
        add(m.start(), cor, loe, f"COR {cor}, LOE {loe}", body, loose_layout=False)

    # ESC table rows
    if len(ESC_TABLE_HEAD_RE.findall(stream)) >= 2:
        prev = 0
        for m in ESC_REC_END_RE.finditer(stream):
            body = stream[prev: m.start()]
            prev = m.end()
            head = list(ESC_TABLE_HEAD_RE.finditer(body))
            if head:
                body = body[head[-1].end():]
            if len(body) > 700:  # narrative before the table: keep the last sentences only
                body = body[-700:]
                cut = re.search(r"[.)]\d*\s+(?=[A-Z])", body)
                body = body[cut.end():] if cut else body
            body = re.sub(r"^(?:New|Revised)\s+", "", body.strip())
            if ESC_NARRATIVE_RE.search(body) or not re.search(r"recommended|considered|should|may be|not", body):
                continue
            add(m.start(), m.group("cor"), m.group("loe"), f"Class {m.group('cor')}, Level {m.group('loe')}", body,
                loose_layout=False)

    # Older ACC/AHA: "Class I" heading, numbered items ending "(Level of Evidence: B)"
    prev, current = 0, None
    for m in OLD_LOE_RE.finditer(stream):
        segment = stream[prev: m.start()]
        prev = m.end()
        heads = list(OLD_CLASS_RE.finditer(segment))
        if heads:
            current = heads[-1].group("cor") + (f": {heads[-1].group('qual')}" if heads[-1].group("qual") else "")
            segment = segment[heads[-1].end():]
        elif len(segment) > 1500:
            current = None  # far from the last class heading: another section, class unknown
        items = list(ITEM_RE.finditer(segment))
        if current is None or not items:
            continue
        loe = m.group("loe")
        add(m.start(), current, loe, f"Class {current}, Level of Evidence {loe}", segment[items[-1].end():])

    # CCS / GRADE: "We recommend ... (Strong Recommendation; High-Quality Evidence)"
    prev = 0
    for m in GRADE_RE.finditer(stream):
        segment = stream[prev: m.start()]
        prev = m.end()
        marks = [x.end() for x in (list(ITEM_RE.finditer(segment))[-1:] + list(GRADE_HEAD_RE.finditer(segment))[-1:])]
        if marks:
            body = segment[max(marks):]
        else:
            verbs = list(GRADE_VERB_RE.finditer(segment))
            body = segment[verbs[-1].start():] if verbs else ""
        if not GRADE_VERB_RE.search(body) or len(body) > 1500:
            continue
        # Start at the sentence that holds "We recommend / we suggest": drops a figure legend caught before the
        # item, keeps a lead-in such as "For individuals with ..., we suggest ..."
        verb = GRADE_VERB_RE.search(body).start()
        start = max(body.rfind(". ", 0, verb), body.rfind("; ", 0, verb))
        body = body[start + 2:] if start != -1 else body
        strength = m.group("strength").capitalize()
        quality = re.sub(r"[\s-]+", " ", m.group("quality")).capitalize()
        add(m.start(), strength, quality, f"{strength} recommendation, {quality}-quality evidence", body)
    return recs


def _repeated_lines(pages: list[list[str]], min_share: float = 0.3) -> set[str]:
    """Blocks that recur on many pages are running headers/footers (journal name, DOI, download stamps)."""
    counts = Counter()
    for blocks in pages:
        for b in set(blocks):
            if len(b) < 200:
                counts[re.sub(r"\d+", "#", b)] += 1
    threshold = max(3, int(len(pages) * min_share))
    return {k for k, v in counts.items() if v >= threshold}


def extract_chunks(pdf: Path, max_chars: int = 1200, overlap_chars: int = 200) -> list[dict]:
    source, year = _source_meta(pdf)
    doc = fitz.open(pdf)
    pages = [_page_blocks(p) for p in doc]
    labels = _page_labels(pdf, doc)
    summary_pages = {i for i, b in enumerate(pages, start=1) if SUMMARY_PAGE_RE.search(" ".join(b))}
    noise = _repeated_lines(pages)
    doc_text = " ".join(" ".join(b) for b in pages)

    chunks: list[dict] = []
    section = ""
    stop = False
    stream = ""              # whole cleaned document, for recommendation extraction
    spans: list[tuple] = []  # (offset in stream, page, section, summary page?)
    for page_no, blocks in enumerate(pages, start=1):
        if stop:
            break
        buf = ""
        meta = dict(labels=labels, summary=page_no in summary_pages)
        for block in blocks:
            if re.sub(r"\d+", "#", block) in noise or len(block) < 3 or _is_noise(block):
                continue
            # Everything after the final reference-list heading is references/appendices.
            ref = REFERENCES_START_RE.search(block)
            if ref and page_no > len(pages) * 0.4:
                block = block[: ref.start()].strip()
                stop = True
                if not block:
                    break
            block = _fix_symbols(block, doc_text)
            m = _is_heading(block)
            if m:
                section = f"{m.group(1)} {m.group(2)}".strip()
            spans.append((len(stream), page_no, section, page_no in summary_pages))
            if stream.endswith("-") and block[:1].islower() and stream[-2:-1].isalpha():
                stream = stream[:-1] + block
            else:
                stream = f"{stream} {block}" if stream else block
            if buf and len(buf) + len(block) + 1 > max_chars:
                chunks.append(_chunk(source, year, page_no, section, buf, pdf, **meta))
                buf = buf[-overlap_chars:].split(" ", 1)[-1] if overlap_chars else ""
            if buf.endswith("-") and block[:1].islower() and buf[-2:-1].isalpha():
                buf = buf[:-1] + block  # word hyphenated across a line break
            else:
                buf = f"{buf} {block}".strip() if buf else block
            if stop:
                break
        # Chunks never cross pages, so every chunk cites exactly one page.
        if buf:
            chunks.append(_chunk(source, year, page_no, section, buf, pdf, **meta))
    doc.close()
    chunks = [c for c in chunks if len(c["text"]) >= 80]
    seen = set()
    for r in _recommendations(stream, spans):
        if r["text"] in seen:
            continue
        seen.add(r["text"])
        chunks.append({"source": source, "year": year, "page": r["page"],
                       "page_label": labels[r["page"] - 1], "section": r["section"],
                       "file": pdf.name, "kind": "recommendation", "cor": r["cor"], "loe": r["loe"],
                       "text": r["text"]})
    return chunks


def _chunk(source, year, page, section, text, pdf, labels=None, summary=False) -> dict:
    return {
        "source": source,
        "year": year,
        "page": page,                       # PDF page (internal)
        "page_label": labels[page - 1] if labels else str(page),  # journal page, for citations
        "section": section,
        "file": pdf.name,
        "kind": "summary" if summary else "text",
        "text": text,
    }


def _content_keys(pdf: Path, head_text: str) -> list[str]:
    """Keys that are equal for two copies of the same document: the file's bytes, and (for a copy saved again
    with different bytes) the text of its first pages, when there is enough of it to be distinctive."""
    keys = ["file:" + hashlib.sha256(pdf.read_bytes()).hexdigest()]
    text = re.sub(r"\s+", " ", head_text or "").strip().lower()
    if len(text) >= 1000:
        keys.append("text:" + hashlib.sha256(text.encode("utf-8")).hexdigest())
    return keys


def unique_pdfs(pdfs: list[Path]) -> tuple[list[tuple[Path, str]], list[tuple[Path, Path]]]:
    """([(pdf, first-pages text)] without duplicates, [(skipped duplicate, the copy kept)]). The first copy in
    `pdfs` order is kept."""
    kept, skipped, seen = [], [], {}
    for pdf in pdfs:
        head = _head_text(pdf)
        keys = _content_keys(pdf, head)
        first = next((seen[k] for k in keys if k in seen), None)
        if first is not None:
            skipped.append((pdf, first))
            continue
        for k in keys:
            seen[k] = pdf
        kept.append((pdf, head))
    return kept, skipped


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--pdf-dir", nargs="+", default=[str(DEFAULT_PDF_DIR)],
                    help="one or more folders of PDFs (default: chatbot/evidence)")
    ap.add_argument("--out", default=str(DEFAULT_INDEX_DIR))
    ap.add_argument("--max-chars", type=int, default=1200)
    ap.add_argument("--dry-run", action="store_true", help="chunk only, no embeddings")
    args = ap.parse_args()

    pdfs = sorted({p.resolve() for d in args.pdf_dir for p in Path(d).glob("*.pdf")}, key=lambda p: p.name.lower())
    if not pdfs:
        raise SystemExit(f"No PDFs in {', '.join(args.pdf_dir)}")

    unique, duplicates = unique_pdfs(pdfs)
    for dup, kept in duplicates:
        print(f"Skipping {dup.name}: same document as {kept.name}")

    all_chunks: list[dict] = []
    for pdf, head in unique:
        chunks = extract_chunks(pdf, max_chars=args.max_chars)
        pages = {c["page"] for c in chunks}
        kinds = Counter(c["kind"] for c in chunks)
        doc_type = _doc_type(pdf, kinds.get("recommendation", 0), head)
        year = _doc_year(pdf, head)
        for c in chunks:
            c["doc_type"] = doc_type
            c["year"] = year
        print(f"{pdf.name} [{doc_type}, {year or 'year ?'}]: {len(chunks)} chunks from {len(pages)} pages {dict(kinds)}")
        all_chunks.extend(chunks)

    if args.dry_run:
        recs = [c for c in all_chunks if c["kind"] == "recommendation"]
        for c in recs[:: max(1, len(recs) // 8)]:
            print(f"\n--- {c['source'][:12]} p.{c['page_label']} [{c['section'][:40]}]\n{c['text'][:300]}")
        return

    import numpy as np
    from sentence_transformers import SentenceTransformer

    model = SentenceTransformer(MODEL_NAME)
    texts = [context_text(c) for c in all_chunks]
    emb = model.encode(texts, batch_size=16, normalize_embeddings=True, show_progress_bar=True)

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    np.save(out / EMBEDDINGS_FILE, np.asarray(emb, dtype=np.float32))
    with open(out / CHUNKS_FILE, "w", encoding="utf-8") as f:
        for c in all_chunks:
            f.write(json.dumps(c, ensure_ascii=False) + "\n")
    print(f"Wrote {len(all_chunks)} chunks from {len(unique)} PDFs to {out} ({len(duplicates)} duplicate PDFs skipped)")


if __name__ == "__main__":
    main()
