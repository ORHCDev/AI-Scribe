# Builds the guideline / RCT index (RAG/guideline_index/) from the PDFs in chatbot/evidence/, the folder
# evidence_search reads too (guidelines and RCT papers together). Run from src/FreeScribe.client:
#     python -m chatbot.RAG.ingest_guidelines [--pdf-dir DIR [DIR ...]] [--out DIR] [--dry-run]
# --dry-run extracts and chunks only (no embedding model needed) and prints stats.

import argparse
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
# End-of-document reference list: "REFERENCES" (AHA/ACC) or "14. References" (ESC).
REFERENCES_START_RE = re.compile(
    r"(?:^|\s)(?:(?:\d{1,2}\.\s*)?(?:REFERENCES|References)|PRESIDENTS AND STAFF)(?:\s|$)"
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
    r"continued in the next column|COR LOE|Value Statement)\b"
)
# ESC recommendation rows end with the class and level: "... is recommended.495 I B"
ESC_REC_END_RE = re.compile(r"(?<=[.\d)])[a-d]?\s*(?P<cor>IIa|IIb|III|I)\s(?P<loe>[ABC])(?=\s|$)")
ESC_TABLE_HEAD_RE = re.compile(r"(?:Recommendations?\s+)?Class\s?a?\s*Level\s?b?")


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
    year_match = re.match(r"(\d{4})", stem)
    year = int(year_match.group(1)) if year_match else None
    return KNOWN_SOURCES.get(stem, stem.replace("_", " ")), year


RCT_FILE_RE = re.compile(r"^RCT\b", re.IGNORECASE)


def _doc_type(pdf: Path) -> str:
    """"study" for a trial paper, "guideline" for anything else (guidelines, scientific statements).
    The clinic names trial papers "RCT <trial> for <condition> <year>.pdf" in chatbot/evidence."""
    return "study" if RCT_FILE_RE.match(pdf.stem) else "guideline"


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


def _recommendations(stream: str, spans: list[tuple], is_esc: bool) -> list[dict]:
    """Splits the cleaned document text into one record per guideline recommendation."""
    def meta_at(pos):
        cur = spans[0]
        for sp in spans:
            if sp[0] > pos:
                break
            cur = sp
        return cur  # (start, page_no, section, summary)

    recs = []
    if not is_esc:
        starts = list(AHA_REC_RE.finditer(stream))
        for i, m in enumerate(starts):
            end = starts[i + 1].start() if i + 1 < len(starts) else len(stream)
            body = stream[m.end(): min(end, m.end() + 1200)]
            stop = AHA_REC_STOP_RE.search(body)
            if stop:
                body = body[: stop.start()]
            body = _trim_to_sentence(body)
            _, page, section, summary = meta_at(m.start())
            if summary or len(body) < 40:
                continue
            cor = re.sub(r"\s+", " ", m.group("cor"))
            loe = re.sub(r"\s+", " ", m.group("loe"))
            recs.append({"page": page, "section": section, "cor": cor, "loe": loe,
                         "text": f"Recommendation (COR {cor}, LOE {loe}): {body}"})
    else:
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
            _, page, section, summary = meta_at(m.start())
            if summary or len(body) < 40 or not re.search(r"recommended|considered|should|may be|not", body):
                continue
            recs.append({"page": page, "section": section, "cor": m.group("cor"), "loe": m.group("loe"),
                         "text": f"Recommendation (Class {m.group('cor')}, Level {m.group('loe')}): {body.strip()}"})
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
    for r in _recommendations(stream, spans, is_esc="ESC" in source):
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

    all_chunks: list[dict] = []
    for pdf in pdfs:
        chunks = extract_chunks(pdf, max_chars=args.max_chars)
        pages = {c["page"] for c in chunks}
        kinds = Counter(c["kind"] for c in chunks)
        doc_type = _doc_type(pdf)
        for c in chunks:
            c["doc_type"] = doc_type
        print(f"{pdf.name} [{doc_type}]: {len(chunks)} chunks from {len(pages)} pages {dict(kinds)}")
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
    print(f"Wrote {len(all_chunks)} chunks to {out}")


if __name__ == "__main__":
    main()
