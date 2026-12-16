# Builds the guideline / RCT index (RAG/guideline_index/) from the PDFs in chatbot/evidence/, the folder
# evidence_search reads too (guidelines and RCT papers together). Run from src/FreeScribe.client:
#     python -m chatbot.RAG.ingest_guidelines [--pdf-dir DIR [DIR ...]] [--out DIR] [--dry-run]
# --dry-run extracts and chunks only (no embedding model needed) and prints stats.

import argparse
import difflib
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
# Blocks kept on the page where the reference list starts: CCS guidelines print recommendation boxes beside the
# first references (2020 CCS AF recommendations 125-129 and 2017 CCS perioperative 27-29 were on that page)
REC_BOX_BLOCK_RE = re.compile(
    r"^(?:RECOMMENDATIONS?$|Values and preferences\b|Practical tip\b)|\bWe\s+(?:strongly\s+)?(?:recommend|suggest)\b"
    r"|\(\s*(?:Strong|Conditional|Weak)\s+Recommenda", re.IGNORECASE)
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
# Text that ran into a row from around the table: its footnotes ("aClass of recommendation. bLevel of evidence."),
# a "Continued" table title, or another table's title
# the table legend, not a row; a row with a "Continued" or "Recommendations for ..." heading in front is kept
# (the heading is taken off or, when a table already gave the row, the copy is dropped by _overlaps)
# wording every ESC recommendation row has: "is recommended / should be considered / may be considered / is not
# recommended", and "is indicated" (most Class I rows of older ESC guidelines) or, in diagnostic-criteria rows,
# "is confirmed / is highly probable"
ESC_ROW_VERB_RE = re.compile(r"recommended|considered|should|may be|\bnot\b|indicated|confirmed|probable|must\b")
ESC_NOT_A_ROW_RE = re.compile(r"Class of recommendation|Level of evidence")

# Older ACC/AHA guidelines (about 2014 and before): a "Class I" / "Class IIa" / "Class III: Harm" heading, then
# numbered recommendations, each ending "(Level of Evidence: B)".
OLD_LOE_RE = re.compile(r"\(\s*Level of Evidence:?\s*(?P<loe>[ABC])\s*\)")
OLD_CLASS_RE = re.compile(r"(?:^|\s)Class\s+(?P<cor>IIa|IIb|III|I)(?::\s*(?P<qual>No Benefit|Harm))?\s+(?=\d{1,2}\.\s+[A-Z])")
ITEM_RE = re.compile(r"(?:^|\s)\d{1,2}\.\s+(?=[A-Z])")

# CCS and other GRADE guidelines: numbered "We recommend / We suggest ..." items ending
# "(Strong Recommendation; High-Quality Evidence)".
GRADE_RE = re.compile(
    r"\(\s*(?P<strength>Strong|Conditional|Weak)\s+Recommenda-?\s*tions?\s*[;,]\s*"  # "Recommenda- tion" (line break)
    r"(?P<quality>High|Moderate|Low|Very[\s-]*Low)[\s-]*Quality\s+(?:of\s+)?Evidence\s*\)",
    re.IGNORECASE,
)
GRADE_HEAD_RE = re.compile(r"(?:^|\s)RECOMMENDATIONS?\s")
# Lettered sub-items of one graded recommendation: "we recommend use of: a. GLP-1RA ... (Strong ...), b. SGLT2i ..."
GRADE_SUBITEM_RE = re.compile(r"^\W*(?P<letter>[b-h])\.\s+(?P<item>.+)$", re.DOTALL)
GRADE_STEM_RE = re.compile(r"^(?P<stem>.+?:)\s*a\.\s+", re.DOTALL)
# CCS items run past 99 (2020 CCS AF: 129 recommendations)
GRADE_ITEM_RE = re.compile(r"(?:^|\s)\d{1,3}\.\s+(?=[A-Z])")
GRADE_VERB_RE = re.compile(r"\bWe\s+(?:strongly\s+)?(?:recommend|suggest)", re.IGNORECASE)
# KDIGO: "Recommendation 1.2.2.1: We recommend ... (1C)." and "Practice Point 1.2.2.2: ..." (ungraded advice,
# indexed as recommendations too). Each is printed twice (summary at the front, then in its chapter): the chapter's
# copy is kept.
# (a run-in heading may come first: "Dietary approaches. Practice Point 3.14.4: ...")
KDIGO_ITEM_RE = re.compile(
    r"^(?:[A-Z][A-Za-z ]{0,40}\.\s+)?(?P<kind>Recommendation|Practice Point)\s+(?P<id>\d+(?:\.\d+){1,4}):\s+")
# the grade ends the sentence, or comes before a list: "... an SGLT2i for the following (1A): - T2D and eGFR ..."
KDIGO_GRADE_RE = re.compile(r"\s*\(\s*(?P<strength>[12])\s*(?P<quality>[A-D])\s*\)")
# ADA Standards of Care: recommendation boxes of numbered items ("10.1 Blood pressure should be ..."), each
# sentence group ending in an evidence grade (A, B, C, E) at the end of its line. Read by layout: in the text
# stream a grade cannot be told from a sentence that starts with "A". An item's lines share its first line's left
# edge (indented in the box); the discussion around the box does not. Only these sections are read (the rest is
# not cardiology): 2 diagnosis and classification, 6 glycemic goals and hypoglycemia, 8 obesity, 9 pharmacologic
# therapy, 10 cardiovascular disease and risk management, 11 chronic kidney disease.
ADA_SECTIONS = {2, 6, 8, 9, 10, 11}
ADA_DOC_RE = re.compile(r"Standards\s+of\s+Care\s+in\s+Diabetes", re.IGNORECASE)
ADA_LINE_NUM_RE = re.compile(r"^(?P<num>(?P<sec>\d{1,2})\.\d{1,2}[a-z]?)\s+(?=[A-Z])")
# Each grade is a text span of its own (the letter alone), marked "\x00A\x00" while an item is read. A grade before
# a capital, a number or the item's end closes a sentence group; one before a lowercase word is inside a sentence
# ("... benefit A or a GLP-1 RA with ... B is recommended").
ADA_GRADES = {"A", "B", "C", "E"}
ADA_GRADE_END_RE = re.compile(r"\x00([ABCE])\x00\s*(?=[^a-z\s]|$)")
ADA_GRADE_MARK_RE = re.compile(r"\x00([ABCE])\x00")
# Diabetes Canada: "1. All individuals with diabetes should ... including: a. A1C <=7.0% ... [Grade C, Level 3
# (28,29)] b. ..." - numbered items, often with lettered (and roman) sub-items, each with its own grade
DC_GRADE_RE = re.compile(r"\[\s*Grade\s+(?P<grade>[A-D])\s*,\s*(?P<level>Level\s+\d[ABC]?|Consensus)[^\]]*\]")
DC_ITEM_RE = re.compile(r"(?:^|\s)(?P<num>\d{1,2})\.\s+(?=[A-Z])")
DC_SUB_RE = re.compile(r"(?:^|\s)(?P<mark>[a-h]|i{1,3}|iv|vi{0,3}|ix)\.\s+(?=[A-Z\d<>≤≥])")
# Wording every graded recommendation has; a "row" without it is a figure legend or table that was caught.
REC_VERB_RE = re.compile(
    r"recommend|suggest|\bshould\b|reasonable|considered|indicated|useful|beneficial|effective|preferred|harmful"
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
    # KDIGO and the 2021 chest pain guideline print some ≥ as "‡" ("ACR ‡30 mg/g", "(‡70%)"); the footnote mark
    # "‡" follows a word, never a space or bracket before a number. "£" for ≤ only where no real ≤ is printed,
    # since "£" before a number can be a price.
    text = re.sub(r"(?<=[\s(])‡\s?(?=\d)", "≥", text)
    if "≤" not in doc_text:
        text = re.sub(r"(?<=[\s(])£\s?(?=\d)", "≤", text)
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


def _recommendations(stream: str, spans: list[tuple], skip: frozenset = frozenset(),
                     esc_tables: bool = False) -> list[dict]:
    """Splits the cleaned document text into one record per guideline recommendation.

    Every detector runs on every document (no choice by filename), and each one only takes text that carries
    an explicit grade in that guideline family's own format, so an informal "is recommended" sentence in the
    discussion is never taken for a recommendation:
      ACC/AHA table rows   "2b B-R 1. In patients with CCD, ..."
      ESC table rows       "... may be considered.85 IIb A"        (only in documents with ESC "Class Level" tables)
      older ACC/AHA        "Class I 1. ... (Level of Evidence: C)"
      CCS / GRADE          "1. We recommend ... (Strong Recommendation; High-Quality Evidence)."
    `skip` names the families ("aha", "esc") whose rows were already read from the PDF's tables
    (_table_recommendations), so they are not read a second time from the text. `esc_tables`: the document has
    ESC "Class Level" table headers (they can be missing from `stream`, which drops lines repeated on many pages).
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
        # table rows (not loose_layout) can be short: "Routine use of UFH is recommended."
        if summary or len(body) < (40 if loose_layout else 20) or (loose_layout and not REC_VERB_RE.search(body)):
            return
        recs.append({"page": page, "section": section, "cor": cor, "loe": loe,
                     "text": f"Recommendation ({label}): {_clean_rec_text(body)}"})

    recs = []

    # ACC/AHA table rows (2017 and later)
    starts = [] if "aha" in skip else list(AHA_REC_RE.finditer(stream))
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
    if "esc" not in skip and (esc_tables or len(ESC_TABLE_HEAD_RE.findall(stream)) >= 2):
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
            body = re.sub(r"^(?:Continued\s+)?(?:New|Revised)?\s*", "", body.strip())
            if (ESC_NARRATIVE_RE.search(body) or ESC_NOT_A_ROW_RE.search(body)
                    or not ESC_ROW_VERB_RE.search(body)):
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
    prev, stem = 0, ""
    for m in GRADE_RE.finditer(stream):
        segment = stream[prev: m.start()]
        prev = m.end()
        strength = m.group("strength").capitalize()
        quality = re.sub(r"[\s-]+", " ", m.group("quality")).capitalize()
        label = f"{strength} recommendation, {quality}-quality evidence"
        # "b. SGLT2i to reduce ..." right after item a.'s grade: the stem ("In adults with T2D ..., we recommend
        # use of:") is in item a., so the sub-item gets it back
        sub = GRADE_SUBITEM_RE.match(segment)
        if stem and sub and len(segment) < 800:
            add(m.start(), strength, quality, label, f"{stem} {sub.group('item').strip()}")
            continue
        stem = ""
        marks = [x.end() for x in (list(GRADE_ITEM_RE.finditer(segment))[-1:]
                                   + list(GRADE_HEAD_RE.finditer(segment))[-1:])]
        if marks:
            body = segment[max(marks):]
        else:  # from a little before the verb, so a lead-in ("In patients with ..., we recommend") is kept below
            verbs = list(GRADE_VERB_RE.finditer(segment))
            body = segment[max(0, verbs[-1].start() - 400):] if verbs else ""
        if not GRADE_VERB_RE.search(body) or len(body) > 1500:
            continue
        # Start at the sentence that holds "We recommend / we suggest": drops a figure legend caught before the
        # item, keeps a lead-in such as "For individuals with ..., we suggest ..."
        verb = GRADE_VERB_RE.search(body).start()
        start = max(body.rfind(". ", 0, verb), body.rfind("; ", 0, verb))
        body = body[start + 2:] if start != -1 else body
        has_stem = GRADE_STEM_RE.match(re.sub(r"\s+", " ", body).strip())
        if has_stem:
            stem = has_stem.group("stem")
        add(m.start(), strength, quality, label, body)

    _kdigo_recommendations(stream, spans, meta_at, recs)
    _dc_recommendations(stream, meta_at, recs)
    return recs


def _rec(meta, cor: str, loe: str, label: str, body: str) -> dict | None:
    """A recommendation record (as _recommendations makes them), or None for summary pages and fragments."""
    _, page, section, summary = meta
    body = TRAILING_CITATION_RE.sub("", re.sub(r"\s+", " ", body).strip()).strip()
    if summary or len(body) < 20:
        return None
    return {"page": page, "section": section, "cor": cor, "loe": loe,
            "text": f"Recommendation ({label}): {_clean_rec_text(body)}"}


def _kdigo_recommendations(stream: str, spans: list[tuple], meta_at, recs: list[dict]) -> None:
    """KDIGO recommendations and practice points, one block each (a block that does not end a sentence is joined
    with the next one). The last copy of each number is kept: the summary list comes before the chapters."""
    found = {}
    bounds = [sp[0] for sp in spans] + [len(stream)]
    for i, start in enumerate(bounds[:-1]):
        block = stream[start: bounds[i + 1]].strip()
        m = KDIGO_ITEM_RE.match(block)
        if not m:
            continue
        body = block[m.end():]
        j = i + 1
        while j < len(bounds) - 1 and not re.search(r"[.)]\s*$", body) and j <= i + 3:
            nxt = stream[bounds[j]: bounds[j + 1]].strip()
            if KDIGO_ITEM_RE.match(nxt):
                break
            body = _join(body, nxt)
            j += 1
        if m.group("kind") == "Recommendation":
            g = KDIGO_GRADE_RE.search(body)
            if not g:
                continue
            body = (body[: g.start()] + body[g.end():]).strip()
            cor, loe = g.group("strength"), g.group("quality")
            label = f"KDIGO {m.group('id')}, grade {cor}{loe}"
        else:
            cor, loe, label = "Practice Point", "", f"KDIGO Practice Point {m.group('id')}"
        rec = _rec(meta_at(start), cor, loe, label, body)
        if rec:
            found[(m.group("kind"), m.group("id"))] = rec
    recs.extend(found.values())


def _ada_line_join(cur: str, text: str, vocab: Counter) -> str:
    """Two lines of an item joined: a word broken at the line end ("func-" + "tion", soft hyphen or not) is put
    back together when the document uses it whole; a real hyphen ("decision-" + "making") is kept."""
    if cur.endswith("\xad"):
        return cur[:-1] + text
    if cur.endswith("-") and text[:1].isdigit():  # "GLP-" + "1 RA"
        return cur + text
    broken = re.search(r"([A-Za-z]+)-$", cur)
    if broken and text[:1].islower():
        word = broken.group(1) + re.match(r"[a-z]*", text).group(0)
        return (cur[:-1] if vocab.get(word.lower()) else cur) + text
    return f"{cur} {text}".strip()


def _ada_recommendations(doc, skip_pages: set[int], vocab: Counter) -> list[dict]:
    """ADA Standards of Care recommendations in ADA_SECTIONS, read from the page layout: one record per graded
    sentence group ("ADA 10.1, grade A"), with its page and section. An item that runs on at the top of the next
    column is followed there; one that runs on to the next page is cut, and its ungraded tail left out. Grades
    inside a sentence ("... benefit A or a GLP-1 RA ... B is recommended") are taken out of the text and named in
    the label. The last copy of each item is kept."""
    head = " ".join(doc[i].get_text("text") for i in range(min(3, len(doc))))
    if not ADA_DOC_RE.search(head):
        return []
    sections = {}
    for _, title, page in doc.get_toc():
        t = re.match(r"(\d{1,2})\.\s+(.+?)(?::\s*Standards of Care.*)?$", title)
        if t and int(t.group(1)) in ADA_SECTIONS:
            sections[t.group(1)] = f"{t.group(1)}. {t.group(2)}"
    found = {}
    for page_no, page in enumerate(doc, start=1):
        if page_no in skip_pages:
            continue
        lines = []
        for b in page.get_text("dict")["blocks"]:
            for ln in b.get("lines", []):
                text = "".join(f"\x00{sp['text'].strip()}\x00 " if sp["text"].strip() in ADA_GRADES else sp["text"]
                               for sp in ln["spans"]).strip()
                if text:
                    lines.append((ln["bbox"][0], ln["bbox"][1], text))
        i = 0
        while i < len(lines):
            left, top, first = lines[i]
            m = ADA_LINE_NUM_RE.match(first)
            if not m or int(m.group("sec")) not in ADA_SECTIONS:
                i += 1
                continue
            item, j = [first[m.end():]], i + 1
            while j < len(lines) and not ADA_LINE_NUM_RE.match(lines[j][2]):
                x, y, text = lines[j]
                if abs(x - left) < 3 or ADA_GRADE_MARK_RE.fullmatch(text):  # same column, or a grade on its own
                    pass
                elif x > left + 50 and y < top - 100 and not item[-1].endswith("\x00"):
                    left = x  # the item runs on at the top of the next column
                else:
                    break
                item.append(text)
                top = y
                j += 1
            full = ""
            for line in item:
                full = _ada_line_join(full, line, vocab)
            parts = ADA_GRADE_END_RE.split(full)  # text, grade, text, grade, ..., tail
            groups = [(parts[n], [parts[n + 1]]) for n in range(0, len(parts) - 1, 2)] + [(parts[-1], [])]
            for k, (text, end_grade) in enumerate(groups):
                grades = ADA_GRADE_MARK_RE.findall(text) + end_grade
                body = re.sub(r"\s+", " ", ADA_GRADE_MARK_RE.sub("", text)).strip()
                if not grades or len(body) < 20:  # a tail with no grade: cut at a page break
                    continue
                grade = "/".join(dict.fromkeys(grades))
                found[(m.group("num"), k)] = {
                    "page": page_no, "cor": grade, "loe": grade,
                    "section": sections.get(m.group("sec"), f"Section {m.group('sec')}"),
                    "text": f"Recommendation (ADA {m.group('num')}, grade {grade}): {body}"}
            i = j
    return list(found.values())


def _dc_recommendations(stream: str, meta_at, recs: list[dict]) -> None:
    """Diabetes Canada recommendations: each graded item or sub-item, with the stem of its numbered item (and of
    its lettered item, for roman sub-items) put back in front, so each record reads as a whole sentence."""
    prev, stem, substem, last = 0, "", "", ""
    for m in DC_GRADE_RE.finditer(stream):
        segment = re.sub(r"\s+", " ", stream[prev: m.start()]).strip()
        prev = m.end()
        items = list(DC_ITEM_RE.finditer(segment))
        if items and len(segment) - items[-1].end() < 900:
            body = segment[items[-1].end():]
            stem = substem = ""
            head = re.match(r"^(?P<stem>.+?:)\s*a\.\s+(?P<rest>.+)$", body)
            if head:
                stem, body = head.group("stem"), head.group("rest")
        else:
            subs = list(DC_SUB_RE.finditer(segment))
            sub = subs[-1] if subs else None  # the last sub-item: earlier ones in the segment had no grade
            if sub and stem:
                body = segment[sub.end():]
                if re.fullmatch(r"i{1,3}|iv|vi{0,3}|ix", sub.group("mark")) is None:
                    substem = ""
            elif stem and len(segment) < 300:
                body = f"{last} {segment}"  # a second grade inside one item ("... [Grade C] and diastolic ...")
            else:
                stem = substem = ""
                continue
        # "c. Age <40 years and 1 of the following: i. Diabetes duration ..." - the lettered item is a stem too
        lettered = re.match(r"^(?P<stem>.+?:)\s*i\.\s+(?P<rest>.+)$", body)
        if lettered:
            substem, body = lettered.group("stem"), lettered.group("rest")
        last = body
        text = " ".join(x for x in (stem, substem, body) if x)
        grade, level = m.group("grade"), m.group("level")
        rec = _rec(meta_at(m.start()), grade, level, f"Grade {grade}, {level}", text)
        if rec and REC_VERB_RE.search(text) or rec and stem:
            recs.append(rec)


# ── Recommendation tables, read by layout ─────────────────────────────────────────────────────────────────────
# ACC/AHA ("COR | LOE | Recommendations") and ESC ("Recommendations | Class | Level") recommendation tables are
# read with PyMuPDF's table finder, cell by cell, so a row's grade stays with its text whatever order the PDF
# stores the text in, and rows without a number ("I B-NR A detailed history ...") are read too.
TABLE_COR_RE = re.compile(r"^(?:I|IIa|IIb|III(?::\s*(?:No Benefit|Harm))?|1|2a|2b|3(?::\s*(?:No Benefit|Harm))?)$")
TABLE_LOE_CODE = r"(?:A|B|C|B-R|B-NR|C-LD|C-EO)"
TABLE_LOE_RE = re.compile(rf"^{TABLE_LOE_CODE}(?:\s*(?:,|/|and)?\s*{TABLE_LOE_CODE})*$")
# Pages worth running the table finder on
TABLE_PAGE_RE = re.compile(r"\bCOR\b\s*\n?\s*\bLOE\b|\bClass[a-d*†‡]?\s+Level[a-d*†‡]?\b")
TABLE_PAGE_AHA_RE = re.compile(r"\bCOR\b\s*\bLOE\b")
COR_HEAD_RE = re.compile(r"^(?:cor|class[a-d*†‡]?)$")
LOE_HEAD_RE = re.compile(r"^(?:loe|level[a-d*†‡]?)$")
SUPPLEMENT_RE = re.compile(r"^See Online Data Supplements?\b", re.IGNORECASE)
TITLE_TAIL_RE = re.compile(r"\s*(?:Referenced studies that support|References that support).*$", re.IGNORECASE)
CONTINUED_RE = re.compile(r"\s*\(?\bContinued\b\)?\s*", re.IGNORECASE)
TITLE_ABOVE_RE = re.compile(r"(?:Recommendation Table \d+\s*[—–-]\s*)?(Recommendations? (?:for|on|regarding|in)\b.+)$",
                            re.DOTALL)
JUNK_ROW_RE = re.compile(r"^(?:Recommendations?|COR LOE Recommendations?|©.*|\(?Continued\)?)$", re.IGNORECASE)
REC_NUMBER_RE = re.compile(r"^(\d{1,2})\.\s+(?=\S)")
# ACC/AHA 2019+ put each table's supportive text after the table, numbered like its rows
SUPPORTIVE_RE = re.compile(r"Recommendation-Specific Supportive Text")
SUPPORTIVE_END_RE = re.compile(
    r"\sRecommendation-Specific Supportive Text|\sSynopsis\b|\sRecommendations? for [A-Z]|\sReferences? that support"
    r"|\s\d{1,2}\.\d{1,2}(?:\.\d{1,2}){0,2}\.?\s+[A-Z][a-z]|\s(?:FIGURE|TABLE)\s+\d+\b|\s(?:Figure|Table)\s+\d+\.\s+[A-Z]")
SUPPORTIVE_MAX_CHARS = 15000
# Headings that recur under every ACC/AHA recommendation table: kept although they repeat on many pages (the
# running header/footer filter would drop them), because they mark where each table's supportive text starts
KEEP_HEADING_RE = re.compile(r"^(?:Recommendation-Specific Supportive Text|Synopsis)\b")
SUPPORTIVE_ITEM_RE = re.compile(r"(?:^|\s)(\d{1,2})\.\s+(?=[A-Z])")


def _cell(text) -> str:
    """One table cell as a single line: soft hyphens and line breaks removed, words split across lines joined."""
    if not text:
        return ""
    t = re.sub("\xad\\s*\n\\s*", "", str(text))  # soft hyphen at a line break: "set\xad\nting" -> "setting"
    t = t.replace("\xad", "").replace("\x02", "–")  # some ESC PDFs encode the en dash as \x02
    t = re.sub(r"[ -​ ]", " ", t)
    t = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", t)
    t = re.sub(r"([a-z])-\n([a-z])", r"\1\2", t)
    t = re.sub(r"\s*\n\s*", " ", t)
    return WS_RE.sub(" ", t).strip()


def _grade(cell: str) -> str:
    g = re.sub(r"[*†‡\s]+$", "", cell or "").strip()
    # a journal's "ACCEPTED MANUSCRIPT" watermark runs down the page and leaves single letters in the cells:
    # "C A" or "A A A" in a LOE cell; the grade is the last letter
    if re.fullmatch(r"(?:[ABC]\s+)+[ABC]", g):
        g = g.split()[-1]
    return g


# watermark letters in front of a numbered recommendation: "E T 1. Weight loss is recommended ..."
WATERMARK_LEAD_RE = re.compile(r"^(?:[A-Z]\s+){1,3}(?=\d{1,2}\.\s)")


def _zone(head_row: list[str] | None, col: int) -> list[int]:
    """The grade column and the empty-headed columns after it: a row's grade can sit one column off when the
    header cell spans two columns (['COR', '', 'LOE', '', 'Recommendations'])."""
    if not head_row:
        return [col]
    cols = [col]
    for j in range(col + 1, len(head_row)):
        if head_row[j]:
            break
        cols.append(j)
    return cols


def _join(a: str, b: str) -> str:
    if a.endswith("-") and b[:1].islower() and a[-2:-1].isalpha():
        return a[:-1] + b
    return f"{a} {b}".strip()


def _ends_sentence(text: str) -> bool:
    t = TRAILING_CITATION_RE.sub("", text or "").rstrip()
    return t.endswith((".", ".)", ")", "]", "?"))


def _grade_columns(rows: list[list[str]]) -> tuple[int, int, int, str] | None:
    """(header row, COR column, LOE column, "aha" | "esc") of a recommendation table, or None."""
    for i, row in enumerate(rows[:6]):
        low = [c.lower() for c in row]
        cor = next((j for j, c in enumerate(low) if COR_HEAD_RE.match(c)), None)
        loe = next((j for j, c in enumerate(low) if LOE_HEAD_RE.match(c)), None)
        if cor is not None and loe is not None and cor != loe:
            return i, cor, loe, "aha" if low[cor] == "cor" else "esc"
    return None


def _split_numbered(text: str) -> dict[int, str]:
    """{1: "...", 2: "..."} for text numbered 1., 2., 3. in order ({} when it does not start at 1)."""
    marks, want = [], 1
    for m in SUPPORTIVE_ITEM_RE.finditer(text):
        if int(m.group(1)) == want:
            marks.append((want, m.start(1), m.end()))
            want += 1
    if not marks:
        return {}
    out = {}
    for k, (n, _, body_start) in enumerate(marks):
        end = marks[k + 1][1] if k + 1 < len(marks) else len(text)
        out[n] = text[body_start:end].strip()
    return out


def _continued_columns(rows: list[list[str]], state: dict) -> tuple[int, int, int, str] | None:
    """Columns of a table without a header row that continues the last recommendation table (same number of
    columns, and its grade columns hold grades): (-1, COR column, LOE column, family), or None."""
    last = state.get("cols")
    if not last or not rows or len(rows[0]) != last[4]:
        return None
    _, cor, loe, family, _ = last
    graded = sum(1 for r in rows if TABLE_COR_RE.match(_grade(r[cor])) and TABLE_LOE_RE.match(_grade(r[loe])))
    return (-1, cor, loe, family) if graded else None


# reference numbers (and a footnote letter) at the end of a table row: "stenosis >50%.c 68–71", "stenosis382–389"
ROW_REFS_RE = re.compile(r"(?:(?<=[a-z])|(?<=[.)%\]])\s?[a-d]?\s?)\d{2,4}(?:\s?[–,-]\s?\d{1,4})*\s*[_,]?\s*$")


def _strip_refs(text: str) -> str:
    return ROW_REFS_RE.sub("", text).rstrip(" ,_")


# the next table's title read into the end of a row: "... should be consideredd Recommendations for treatment
# decisions during follow-up", "... Section 6. Recommendations for cardiomyopathies"
TITLE_GLUE_RE = re.compile(r"\s(?:[IV]{1,3}[ab]?\s[ABC]\s)?(?:Section \d+\.\s*)?(?:Recommendation Table \d+\s*[—–-]\s*)?"
                           r"Recommendations? (?:for|on|in|according)\b")
# a page break inside a row: "... sinus or IIa C Continued junctional bradycardia ..."
PAGE_BREAK_GRADE_RE = re.compile(r"\s(?:I|IIa|IIb|III)\s[ABC]\s+Continued\s")


def _clean_rec_text(body: str) -> str:
    body = PAGE_BREAK_GRADE_RE.sub(" ", body)
    glue = [m for m in TITLE_GLUE_RE.finditer(body) if m.start() > 40]
    if glue and ESC_ROW_VERB_RE.search(body[: glue[-1].start()]) and not re.search(r"\bas follows|following:?$", body[: glue[-1].start()]):
        body = body[: glue[-1].start()].rstrip(" ,;")
    return body


def _doc_vocab(doc) -> Counter:
    """How often each word occurs in the document's page text (ligatures "fi" / "fl" are read correctly there)."""
    vocab = Counter()
    for page in doc:
        for w in page.get_text("words"):
            for part in re.split(r"[-–/]", w[4].lower().strip(".,;:()[]")):
                if part.isalpha():
                    vocab[part] += 1
    return vocab


def _repair_words(text: str, vocab: Counter) -> str:
    """Words split at a ligature or a soft hyphen: "fbi rinolytic" -> "fibrinolytic", "Anti-infal mmatory" ->
    "Anti-inflammatory", "recom mended" -> "recommended". Two tokens are joined when their letters make (in that
    order, or for a ligature in another order) a word that occurs in the document clearly more often than the rarer
    of the two pieces ("recommended" x100 vs "recom" x1; but "into" x30 vs "in" / "to" x5000 stays two words)."""
    if not vocab or " " not in text:
        return text
    anagrams = getattr(vocab, "_anagrams", None)
    toks = text.split(" ")
    out, i = [], 0
    while i < len(toks):
        a = toks[i]
        b = toks[i + 1] if i + 1 < len(toks) else ""
        head, _, a_last = a.rpartition("-") if "-" in a[1:] else ("", "", a)
        al = a_last.lower()
        m = re.match(r"([A-Za-z]+)(.*)$", b)
        if al.isalpha() and m and len(al) + len(m.group(1)) >= 7:
            bl, rest = m.group(1).lower(), m.group(2)
            joined = al + bl
            word = joined if vocab.get(joined, 0) >= 2 else None
            if word is None:
                if anagrams is None:
                    anagrams = {}
                    for w, n in vocab.items():
                        if len(w) >= 7:
                            k = "".join(sorted(w))
                            if n > vocab.get(anagrams.get(k, ""), 0):
                                anagrams[k] = w
                    try:
                        vocab._anagrams = anagrams
                    except AttributeError:
                        pass
                w = anagrams.get("".join(sorted(joined)))
                word = w if w and w[0] == joined[0] and vocab[w] >= 2 else None
            if word and vocab[word] > 2 * min(vocab.get(al, 0), vocab.get(bl, 0)):
                word = word.capitalize() if a_last[:1].isupper() else word
                out.append(f"{head}-{word}{rest}" if head else word + rest)
                i += 2
                continue
        out.append(a)
        i += 1
    return " ".join(out)


def _dual_grade_columns(rows: list[list[str]]):
    """A table with a Class / Level pair per treatment ("CABG: Class Level | PCI: Class Level"):
    (header row, [(treatment, class column, level column), ...]) or None."""
    for i, row in enumerate(rows[:7]):
        low = [c.lower() for c in row]
        cors = [j for j, c in enumerate(low) if COR_HEAD_RE.match(c)]
        loes = [j for j, c in enumerate(low) if LOE_HEAD_RE.match(c)]
        if len(cors) < 2 or len(cors) != len(loes) or i == 0:
            continue
        above = next((r for r in reversed(rows[:i]) if any(r)), [])  # the labels row, above any empty row
        pairs = []
        for c, l in zip(cors, loes):
            label = next((above[j] for j in range(c, l + 1) if j < len(above) and above[j]), "")
            if not label:
                return None
            pairs.append((label, c, l))
        return i, pairs
    return None


def _dual_rows_to_recs(rows: list[list[str]], dual, title: str, page: int) -> list[dict]:
    """One recommendation per treatment and row: "CABG: One-vessel CAD — Without proximal LAD stenosis." """
    head, pairs = dual
    grade_cols = {j for _, c, l in pairs for j in (c, l)}
    above = next((r for r in reversed(rows[:head]) if any(r)), [])
    heading = " ".join(c for c in above if c and c not in {p[0] for p in pairs})
    title = _join(title, heading) if title else heading
    recs, sub = [], ""
    for row in rows[head + 1:]:
        text = " ".join(c for j, c in enumerate(row) if c and j not in grade_cols).strip()
        if not text or JUNK_ROW_RE.match(text):
            continue
        grades = [(label, _grade(row[c]), _grade(row[l])) for label, c, l in pairs]
        graded = [(label, c, l) for label, c, l in grades if TABLE_COR_RE.match(c) and TABLE_LOE_RE.match(l)]
        if not graded:
            sub = text if len(text) < 250 else sub
            continue
        text = _strip_refs(text)
        for label, c, l in graded:
            body = f"{label}: {sub} — {text}" if sub else f"{label}: {text}"
            recs.append({"page": page, "family": "esc", "cor": c, "loe": l, "num": None, "text": body,
                         "table": title, "sub": sub, "supportive": ""})
    return recs


def _table_rows_to_recs(rows: list[list[str]], title: str, page: int, state: dict, cols=None) -> list[dict]:
    """Recommendations from one table's rows (cells already cleaned with _cell).

    A row with a grade starts a recommendation ("1. " numbers are taken off and kept). A row without one:
      - continues the last recommendation when that one has not ended its sentence (a row split by a page break);
      - in an ACC/AHA table, otherwise holds supportive text ("See Online Data Supplement 1. | The history ...");
        it is given to the table's recommendations by its 1., 2. numbers, or whole to each when not numbered;
      - in an ESC table, otherwise is a sub-heading ("Newly detected murmur") kept with the rows under it.
    `state` carries the last recommendation and sub-heading over to the next table (a table continued on the
    next page). `cols` (from _grade_columns or _continued_columns) is found here when not given."""
    cols = cols or _grade_columns(rows)
    if cols is None:
        return []
    head, cor_col, loe_col, family = cols
    state["cols"] = (head, cor_col, loe_col, family, len(rows[0]) if rows else 0)
    if not title and head > 0:  # 2017 ACC/AHA: the title is the table's own first row, above COR | LOE
        title = " ".join(c for row in rows[:head] for c in row if c)
    title = CONTINUED_RE.sub(" ", TITLE_TAIL_RE.sub("", title or "")).strip()
    if title and title != state.get("title"):
        state.update(title=title, sub="")
    title = state.get("title", "")
    recs, supportive = [], []
    head_row = rows[head] if head >= 0 else None
    cor_zone, loe_zone = _zone(head_row, cor_col), _zone(head_row, loe_col)
    carry: dict[int, str] = {}
    for row in rows[head + 1:]:
        cor = next((g for g in (_grade(row[j]) for j in cor_zone if j < len(row)) if g), "")
        loe = next((g for g in (_grade(row[j]) for j in loe_zone if j < len(row)) if g), "")
        graded = bool(TABLE_COR_RE.match(cor) and TABLE_LOE_RE.match(loe))
        # a row without a grade keeps every cell: "See Online Data Supplement 1." sits in the COR column
        skip = set(cor_zone) | set(loe_zone) if graded else set()
        text = " ".join(c for j, c in enumerate(row) if c and j not in skip).strip()
        text = WATERMARK_LEAD_RE.sub("", text)
        last = state.get("rec")
        if graded and not text and last is not None:
            # two grades in one cell: "... should include intravenous beta blockers. In those with contraindications
            # ..., a calcium channel blocker is reasonable." The second grade's row has no text of its own; its
            # recommendation is the last sentence of the row above.
            parts = re.split(r"(?<=[a-z0-9)\]][.])\s+(?=[A-Z])", last["text"])
            if len(parts) > 1:
                last["text"] = " ".join(parts[:-1])
                rec = {**last, "cor": cor, "loe": loe, "text": parts[-1], "num": None, "supportive": ""}
                recs.append(rec)
                state["rec"] = rec
            continue
        if not text or JUNK_ROW_RE.match(text):
            continue
        if graded:
            cells = [(j, c) for j, c in enumerate(row) if c and j not in skip]
            if len(cells) > 1:  # "For prognosis" | "Left main disease ...": remember the category
                carry = {j: c for j, c in cells[:-1]}
            elif cells and carry and all(j < cells[0][0] for j in carry):
                text = " ".join(list(carry.values()) + [text])
            text = _strip_refs(text)
            num = REC_NUMBER_RE.match(text)
            rec = {"page": page, "family": family, "cor": cor, "loe": loe, "num": int(num.group(1)) if num else None,
                   "text": text[num.end():] if num else text, "table": title, "sub": state.get("sub", ""),
                   "supportive": ""}
            recs.append(rec)
            state["rec"] = rec
        elif last is not None and not _ends_sentence(last["text"]) and not SUPPLEMENT_RE.match(text):
            last["text"] = _join(last["text"], text)
        elif family == "aha" and last is not None:
            supportive.append(text)
        elif len(text) < 250:
            state["sub"] = text
    if supportive:
        whole = " ".join(supportive)
        targets = recs or ([state["rec"]] if state.get("rec") else [])
        numbered = _split_numbered(SUPPLEMENT_RE.sub("", whole).lstrip(" .0-9,and"))
        for rec in targets:
            part = numbered.get(rec["num"]) if numbered and rec["num"] else None
            rec["supportive"] = _join(rec["supportive"], part or whole)
    return recs


def _title_above(page, bbox) -> str:
    """An ESC "Recommendation Table 2 — Recommendations for ..." title printed just above the table."""
    clip = fitz.Rect(bbox[0] - 5, max(0, bbox[1] - 90), bbox[2] + 5, bbox[1] + 1)
    m = TITLE_ABOVE_RE.search(_cell(page.get_text("text", clip=clip)))
    return m.group(1).strip() if m else ""


def _with_text_column(page, table, rows: list[list[str]], cols) -> list[list[str]]:
    """Rows of a table the finder read as only its Class / Level columns (the recommendation column has no
    ruling lines): each row's text is read from the page left of the table, at the row's height, starting at the
    "Recommendations" header word. Other tables are returned as they are."""
    head, cor_col, loe_col, _ = cols
    if any(c for row in rows for j, c in enumerate(row) if j not in (cor_col, loe_col)):
        return rows
    try:
        boxes = [r.bbox for r in table.rows]
    except Exception:
        return rows
    if len(boxes) != len(rows):
        return rows
    hy0, hy1 = boxes[head][1], boxes[head][3]
    x_right = table.bbox[0]
    starts = [w[0] for w in page.get_text("words")
              if w[4].lower().startswith("recommendation") and w[2] <= x_right + 1 and w[1] < hy1 and w[3] > hy0]
    if not starts:
        return rows
    x_left = max(starts) - 2
    out = []
    for i, row in enumerate(rows):
        text = "" if i <= head else _cell(page.get_text("text", clip=fitz.Rect(x_left, boxes[i][1], x_right,
                                                                               boxes[i][3])))
        out.append([text] + row)
    # the grade columns moved one to the right
    return out


def _table_recommendations(doc, last_page: int, skip_pages: set[int]) -> list[dict]:
    """Recommendations read from the recommendation tables of pages 1..last_page (not the skipped ones)."""
    out, state = [], {}
    vocab = _doc_vocab(doc)
    for page_no in range(1, last_page + 1):
        if page_no in skip_pages:
            continue
        page = doc[page_no - 1]
        if not TABLE_PAGE_RE.search(page.get_text()):
            continue
        try:
            tables = page.find_tables().tables
        except Exception:
            continue
        for t in sorted(tables, key=lambda t: (round(t.bbox[0] / 150), t.bbox[1])):  # column, then top to bottom
            rows = [[_repair_words(_cell(c), vocab) for c in row] for row in t.extract()]
            dual = _dual_grade_columns(rows)
            if dual:
                title = next((" ".join(c for c in r if c) for r in rows[: dual[0] - 1] if any(r)), "")
                out.extend(_dual_rows_to_recs(rows, dual, title or _title_above(page, t.bbox), page_no))
                state.clear()
                continue
            cols = _grade_columns(rows)
            if cols is None:
                cols = _continued_columns(rows, state)
                if cols is None:
                    continue
                out.extend(_table_rows_to_recs(rows, "", page_no, state, cols))
                continue
            wider = _with_text_column(page, t, rows, cols)
            if wider is not rows:
                rows, cols = wider, _grade_columns(wider)
            title_rows = " ".join(" ".join(c for c in r if c) for r in rows[: cols[0]])
            title = title_rows or _title_above(page, t.bbox)
            out.extend(_table_rows_to_recs(rows, title, page_no, state, cols))
    return out


def _supportive_sections(stream: str, page_at) -> list[dict]:
    """ACC/AHA "Recommendation-Specific Supportive Text" sections: {"page", "items": {1: text, 2: text}}."""
    out = []
    for m in SUPPORTIVE_RE.finditer(stream):
        body = stream[m.end(): m.end() + SUPPORTIVE_MAX_CHARS]
        end = SUPPORTIVE_END_RE.search(body)
        if end:
            body = body[: end.start()]
        items = _split_numbered(body)
        if items:
            out.append({"page": page_at(m.start()), "items": items, "used": False})
    return out


def _attach_supportive(recs: list[dict], sections: list[dict]) -> None:
    """Gives each numbered ACC/AHA table recommendation without supportive text the matching item of the next
    supportive-text section (same page or up to 2 pages later). A table's rows restart at 1."""
    groups, cur = [], []
    for r in recs:
        if r["family"] != "aha" or not r["num"]:
            continue
        if r["num"] == 1 and cur:
            groups.append(cur)
            cur = []
        cur.append(r)
    if cur:
        groups.append(cur)
    for g in groups:
        if all(r["supportive"] for r in g):
            continue
        sec = next((s for s in sections if not s["used"] and g[0]["page"] <= s["page"] <= g[-1]["page"] + 2), None)
        if sec is None:
            continue
        sec["used"] = True
        for r in g:
            if not r["supportive"] and r["num"] in sec["items"]:
                r["supportive"] = sec["items"][r["num"]]


def _norm_key(text: str) -> str:
    """Equal for the same recommendation read twice (letters and digits only, whole text: lettered sub-items
    share a long first part)."""
    return re.sub(r"[^a-z0-9]+", "", text.lower())


def _overlaps(key: str, keys: list[str], min_ratio: float = 0.85) -> bool:
    """`key` is the same recommendation as one of `keys` read differently: one holds the other whole (the text
    rules can catch a sub-heading before a row, or cut its last words), or they are nearly the same text.
    Two recommendations that only start or end alike ("Triple therapy ... after PCI" / "... after an ACS") are
    not the same."""
    for k in keys:
        if len(k) >= 30 and len(key) >= 30 and (k in key or key in k):
            return True
    for k in keys:
        m = difflib.SequenceMatcher(None, key, k, autojunk=False)
        if m.real_quick_ratio() >= min_ratio and m.quick_ratio() >= min_ratio and m.ratio() >= min_ratio:
            return True
    return False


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
    vocab = _doc_vocab(doc)
    doc_text = " ".join(" ".join(b) for b in pages)
    # some documents (JACC executive summaries) end every section with its own reference list: only the one after
    # the last recommendation table is the end of the guideline
    table_pages = [i for i, p in enumerate(doc, start=1) if TABLE_PAGE_RE.search(p.get_text("text"))]
    last_table_page = max(table_pages, default=0)

    chunks: list[dict] = []
    section = ""
    stop = False
    last_page = len(pages)
    stream = ""              # whole cleaned document, for recommendation extraction
    spans: list[tuple] = []  # (offset in stream, page, section, summary page?)
    for page_no, blocks in enumerate(pages, start=1):
        if stop:
            break
        buf = ""
        meta = dict(labels=labels, summary=page_no in summary_pages)
        for block in blocks:
            repeated = re.sub(r"\d+", "#", block) in noise and not KEEP_HEADING_RE.match(block)
            if repeated or len(block) < 3 or _is_noise(block):
                continue
            # Everything after the final reference-list heading is references/appendices, except recommendation
            # boxes printed on the same page as the first references.
            ref = REFERENCES_START_RE.search(block)
            if stop:
                if not REC_BOX_BLOCK_RE.search(block):
                    continue
            elif ref and page_no > len(pages) * 0.4 and page_no >= last_table_page:
                block = block[: ref.start()].strip()
                stop = True
                last_page = page_no
                if not block:
                    continue
            block = _repair_words(_fix_symbols(block, doc_text), vocab)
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
        # Chunks never cross pages, so every chunk cites exactly one page.
        if buf:
            chunks.append(_chunk(source, year, page_no, section, buf, pdf, **meta))
    table_recs = _table_recommendations(doc, last_page, summary_pages)
    ada_recs = _ada_recommendations(doc, summary_pages, vocab)
    doc.close()
    chunks = [c for c in chunks if len(c["text"]) >= 80]

    def page_at(pos):
        return next((sp[1] for sp in reversed(spans) if sp[0] <= pos), 1)

    def section_of(page):
        return next((sp[2] for sp in spans if sp[1] == page), "") or next(
            (sp[2] for sp in reversed(spans) if sp[1] < page), "")

    _attach_supportive(table_recs, _supportive_sections(stream, page_at))
    esc_tables = bool(ESC_TABLE_HEAD_RE.search(doc_text))

    seen = set()
    for r in table_recs:
        body = _clean_rec_text(TRAILING_CITATION_RE.sub("", re.sub(r"\s+", " ", r["text"])).strip())
        label = f"COR {r['cor']}, LOE {r['loe']}" if r["family"] == "aha" else f"Class {r['cor']}, Level {r['loe']}"
        key = _norm_key(body)
        if len(body) < 20 or key in seen:
            continue
        seen.add(key)
        table = " — ".join(x for x in (r["table"], r["sub"]) if x)
        chunk = {"source": source, "year": year, "page": r["page"], "page_label": labels[r["page"] - 1],
                 "section": section_of(r["page"]), "file": pdf.name, "kind": "recommendation",
                 "cor": r["cor"], "loe": r["loe"], "text": f"Recommendation ({label}): {body}"}
        if table:
            chunk["table"] = table
        if r["supportive"]:
            chunk["supportive"] = re.sub(r"\s+", " ", r["supportive"]).strip()
        chunks.append(chunk)
    # The text rules also run on every document: they read the formats that are not tables, and table rows the
    # table finder missed. A row both read is kept once, from the table (its grade is read cell by cell).
    table_keys = list(seen)
    # no ACC/AHA row rule on an ESC document (ESC tables, no COR / LOE header): there it can read the end of one row
    # and the next section's number ("... I A 8. Preventing ...") as a row
    is_esc = (bool(re.search(r"\bESC\b|European Society of Cardiology", doc_text[:6000]))
              and not TABLE_PAGE_AHA_RE.search(doc_text))
    skip = frozenset({"aha"}) if is_esc else frozenset()
    for r in _recommendations(stream, spans, skip=skip, esc_tables=esc_tables) + ada_recs:
        key = _norm_key(r["text"].split("): ", 1)[-1])
        if key in seen or _overlaps(key, table_keys):
            continue
        seen.add(key)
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

    # Build the definitions glossary now so the first question does not wait for it.
    from chatbot.RAG.guideline_index import GuidelineIndex
    from chatbot.RAG.guideline_search import glossary
    terms = glossary(GuidelineIndex(out), use_cache=False)
    print(f"Wrote glossary: {sum(len(t) for t in terms.values())} terms from {len(terms)} guidelines")

    # And each trial's own-paper passages (enrolment criteria, summary), so trial questions do not search them.
    from chatbot.RAG import guideline_search, trial_passages
    guideline_search._INDEX = GuidelineIndex(out)
    print(f"Wrote trial passages: {trial_passages.precompute()} trials")


if __name__ == "__main__":
    main()
