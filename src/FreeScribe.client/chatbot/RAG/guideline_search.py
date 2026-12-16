# Semantic retrieval over the guideline / RCT index (RAG/guideline_index), used by EvidenceRAGWorkflow.
# Kept outside chatbot.Tools so it imports without the other tools' heavy dependencies.

import json
import logging
import re
from pathlib import Path

from chatbot.RAG.guideline_index import (CHUNKS_FILE, EMBEDDINGS_FILE, GuidelineIndex, context_text,
                                         index_fingerprint)

_INDEX: GuidelineIndex | None = None

# Rerank adjustments by chunk kind, in MedCPT logit units (logits span roughly -15..15).
# Recommendation rows carry COR/LOE and the exact population, so they should outrank
# discussion text; "what's new" summary tables are often mis-extracted. Tuned on
# guideline_gold.yaml with guideline_eval --rec-boost.
KIND_BOOST = {"recommendation": 1.0, "text": 0.0, "summary": -3.0}
# A recommendation's supportive text shown to the LLM, at most this many characters (the index keeps it whole)
SUPPORTIVE_PROMPT_CHARS = 1500


def _rerank_logits(vec_search, query: str, docs: list[dict], key: str) -> list[float]:
    """MedCPT scores as raw logits. VectorSearch.rank uses CrossEncoder.predict's default
    sigmoid, which saturates near 1.0 for every good match and cannot separate them."""
    pairs = [(query, d[key]) for d in docs]
    ce = getattr(vec_search, "cross_encoder", None)
    if ce is not None:
        try:
            import torch
            return [float(x) for x in ce.predict(pairs, batch_size=8, activation_fn=torch.nn.Identity())]
        except TypeError:  # older sentence-transformers without activation_fn
            pass
    scored = vec_search.rank(query, docs, key=key, batch_size=8)
    by_id = {id(d): float(s) for s, d in scored}
    return [by_id[id(d)] for d in docs]
PER_SOURCE_CAP = 5  # keep room for a second guideline so differences can be shown

# Before MedCPT, the candidates can be cut to the best `rerank_top` by reciprocal rank fusion (RRF) of their vector
# rank and their BM25 keyword rank. MedCPT time is proportional to the passages it scores (about 0.2 s each on a
# clinic PC without a GPU). Measured on 8 letters, every pick read against its letter: RRF top 20 -> MedCPT picked
# as many fitting recommendations as MedCPT over all 40 (83 vs 79 of 142; 21 vs 24 wrong) and the same trials
# but one; RRF or BM25 alone, without MedCPT, picked 2-3 times as many wrong ones (61 and 71 of 158).
RRF_K = 60
_BM25_TOKEN_RE = re.compile(r"[a-z0-9]+(?:[.-][a-z0-9]+)*")
_BM25_STOP = {"the", "a", "an", "of", "and", "or", "to", "in", "for", "with", "on", "is", "are", "be", "by", "at",
              "as", "that", "this", "it", "from", "was", "were", "who", "which", "patients", "patient"}
_BM25_STATS = None  # (index, {term: idf}, average passage length), built on first use (about 1 s)


def _bm25_tokens(text: str) -> list[str]:
    return [t for t in _BM25_TOKEN_RE.findall((text or "").lower()) if t not in _BM25_STOP]


def _bm25_stats(index) -> tuple[dict, float]:
    global _BM25_STATS
    if _BM25_STATS is None or _BM25_STATS[0] is not index:
        import math
        from collections import Counter
        df, total = Counter(), 0
        for c in index.chunks:
            toks = _bm25_tokens(context_text(c))
            df.update(set(toks))
            total += len(toks)
        n = max(len(index.chunks), 1)
        idf = {t: math.log(1 + (n - k + 0.5) / (k + 0.5)) for t, k in df.items()}
        _BM25_STATS = (index, idf, total / n)
    return _BM25_STATS[1], _BM25_STATS[2]


def _bm25(query: str, text: str, idf: dict, avgdl: float, k1: float = 1.5, b: float = 0.75) -> float:
    from collections import Counter
    d = Counter(_bm25_tokens(text))
    dl = sum(d.values())
    return sum(idf.get(t, 0.0) * d[t] * (k1 + 1) / (d[t] + k1 * (1 - b + b * dl / (avgdl or 1)))
               for t in set(_bm25_tokens(query)) if t in d)


def rrf_cut(index, query_vec, query: str, hits: list[dict], key: str, n: int) -> list[dict]:
    """The n hits ranked best by RRF of their vector rank (cosine to query_vec) and their BM25 rank (query
    against hit[key]), in their original order."""
    if len(hits) <= n:
        return hits
    import numpy as np
    q = np.asarray(query_vec, dtype=np.float32)
    q = q / (np.linalg.norm(q) + 1e-8)
    with np.errstate(all="ignore"):
        sims = index.embeddings[[h["id"] for h in hits]] @ q
    idf, avgdl = _bm25_stats(index)
    bm = [_bm25(query, h[key], idf, avgdl) for h in hits]
    vec_rank = {int(i): r for r, i in enumerate(np.argsort(-sims, kind="stable"))}
    bm_rank = {i: r for r, i in enumerate(sorted(range(len(hits)), key=lambda i: -bm[i]))}
    fused = sorted(range(len(hits)), key=lambda i: -(1 / (RRF_K + vec_rank[i]) + 1 / (RRF_K + bm_rank[i])))
    keep = set(fused[:n])
    return [h for i, h in enumerate(hits) if i in keep]


def _index() -> GuidelineIndex:
    global _INDEX
    if _INDEX is None:
        _INDEX = GuidelineIndex()
    return _INDEX


def rewrite_query(ai_conn, prompts: dict, question: str) -> str:
    """Asks the LLM to restate a (possibly informal) question in guideline terminology,
    e.g. 'ldl target after MI?' -> 'LDL-C goal clinical ASCVD secondary prevention ...'.
    Returns '' on any failure; retrieval then uses the original question only."""
    try:
        resp = ai_conn.send_message(prompts["guideline_query_rewrite"].format(user_input=question))
        resp = resp.replace("```json", "").replace("```", "").strip()
        return (json.loads(resp).get("query") or "").strip()
    except Exception as e:  # never block retrieval on the rewrite
        logging.warning(f"Guideline query rewrite failed: {e}")
        return ""


def retrieve_guideline_passages(
    vec_search,
    query: str,
    top_k: int = 8,
    source: str = "",
    candidates: int = 40,
    extra_queries: list[str] | None = None,
    kind_boost: dict | None = None,
    per_source_cap: int = PER_SOURCE_CAP,
    doc_type: str | None = None,
    kinds: tuple[str, ...] | None = None,
    query_vector=None,
    rerank_top: int | None = None,
) -> list[dict]:
    """
    1. Vector search for the question (and any rewritten queries); union of candidates.
       With `rerank_top`, only the best rerank_top of them by RRF (vector + BM25) go on to MedCPT.
    2. MedCPT rerank against the original question, adjusted by chunk kind.
    3. Drop discussion chunks that repeat a selected recommendation; cap per guideline.
    `doc_type` ("guideline" or "study") keeps only that kind of document; chunks from an index built
    before doc_type existed count as guidelines. `kinds` keeps only those chunk kinds (e.g. recommendations).
    `query_vector` is the query's MedEmbed vector when the caller already has it (saves encoding it again).
    Returns chunk dicts with 'rerank_score' (adjusted) in ranked order.
    """
    index = _index()
    kind_boost = KIND_BOOST if kind_boost is None else kind_boost
    pool: dict[int, dict] = {}
    main_vec = None
    for q in [query, *(extra_queries or [])]:
        if not q:
            continue
        vec = query_vector if (q == query and query_vector is not None) else vec_search.model.encode(q)
        if q == query:
            main_vec = vec
        for h in index.search(vec, query=q, top_k=candidates, source=source or None,
                              doc_type=doc_type, kinds=kinds):
            pool.setdefault(h["id"], h)
    if not pool:
        return []
    hits = list(pool.values())
    for h in hits:
        h["rerank_text"] = context_text(h)
    if rerank_top and main_vec is not None:
        hits = rrf_cut(index, main_vec, query, hits, "rerank_text", rerank_top)
    # Rerank against the original question only. Also scoring the rewrite helped informal
    # questions but hurt others on the gold set (hit@8 1.00 -> 0.95), so rewrites only widen
    # the candidate pool.
    logits = _rerank_logits(vec_search, query, hits, key="rerank_text")
    scored = sorted(
        ((s + kind_boost.get(h.get("kind", "text"), 0.0), h) for s, h in zip(logits, hits)),
        key=lambda x: x[0], reverse=True,
    )

    out, per_source, rec_heads = [], {}, []
    for score, h in scored:
        if len(out) >= top_k:
            break
        if per_source.get(h["source"], 0) >= per_source_cap:
            continue
        if h.get("kind") != "recommendation" and any(r in h["text"] for r in rec_heads):
            continue  # same content as a recommendation already selected
        if h.get("kind") == "recommendation":
            rec_heads.append(h["text"].split("): ", 1)[-1][:80])
        h.pop("rerank_text", None)
        per_source[h["source"]] = per_source.get(h["source"], 0) + 1
        out.append({**h, "rerank_score": score})
    return out


def page_ref(p: dict) -> str:
    return f"p.{p.get('page_label') or p['page']}"


def format_passages(passages: list[dict], start: int = 1) -> str:
    if not passages:
        return "No relevant guideline passages were found."
    labels = {"recommendation": "RECOMMENDATION", "summary": "SUMMARY TABLE", "text": "DISCUSSION"}
    parts = []
    for i, p in enumerate(passages, start=start):
        section = f", section {p['section']}" if p.get("section") else ""
        kind = labels.get(p.get("kind", "text"), "DISCUSSION")
        published = f"published {p['year']}; " if p.get("year") else ""
        table = f"Table: {p['table']}\n" if p.get("table") else ""
        supportive = ""
        if p.get("supportive"):
            s = p["supportive"]
            supportive = "\nSupportive text: " + (s[:SUPPORTIVE_PROMPT_CHARS].rsplit(" ", 1)[0] + " ..."
                                                    if len(s) > SUPPORTIVE_PROMPT_CHARS else s)
        parts.append(f"[{i}] {kind} | {p['source']} ({published}{page_ref(p)}{section})\n{table}{p['text']}{supportive}")
    return "\n\n".join(parts)


# ── Definitions a recommendation points to ─────────────────────────────────────────────────────────────
# A recommendation often names something defined elsewhere in its guideline ("risk-enhancing factors",
# "very high risk", "(Table 3)", "see Section 4.2.6"). find_definitions looks that up in the same guideline,
# so the answer has the definition and not only the term.
DEFINED_TERM_RE = re.compile(
    r"risk[- ]enhancing factors?|risk enhancers?|very[- ]high[- ]risk|high[- ]risk (?:features?|conditions?|criteria)"
    r"|major ASCVD events|ASCVD risk equivalents?",
    re.IGNORECASE,
)
TABLE_REF_RE = re.compile(r"\b(Table|Figure)\s+(\d{1,2})\b", re.IGNORECASE)
SECTION_REF_RE = re.compile(r"\bsee Sections?\s+(\d+(?:\.\d+)*)", re.IGNORECASE)
# Chunks tested per reference: the rerank runs on at most this many
DEFINITION_CANDIDATES = 30
# Rerank bonus (logit units) for a chunk that defines a term rather than only mentions it: the term in a table
# caption ("Table 3. Risk-Enhancing Factors ...") or followed by "include", "are defined as", ":" ...
DEFINES_TERM_BONUS = 5.0


# A table is often longer than one chunk: a chosen chunk with a table / figure caption also takes up to this many
# of the chunks that follow it (same guideline, same or next page)
TABLE_CONTINUATION_CHUNKS = 2
CAPTION_RE = re.compile(r"\b(?:Table|TABLE|Figure|FIGURE|Box)\s+\d+[.:]?\s+[A-Z]")


def _join_overlapping(a: str, b: str) -> str:
    """a + b without the text the two consecutive chunks share (chunks overlap by about 200 characters)."""
    for k in range(min(len(a), len(b), 600), 19, -1):  # b starts with the end of a
        if a.endswith(b[:k]):
            return a + b[k:]
    head = b[:60]  # b starts inside the end of a and goes on past it
    at = a.rfind(head, max(0, len(a) - 600)) if len(head) >= 20 else -1
    return a[:at] + b if at != -1 else f"{a} {b}"


def _with_table_rest(index: GuidelineIndex, chunk: dict) -> dict:
    """The chunk, plus the chunks that continue its table when it holds a table or figure caption."""
    if not CAPTION_RE.search(chunk["text"]):
        return chunk
    text, i = chunk["text"], chunk["id"]
    for j in range(i + 1, min(i + 1 + TABLE_CONTINUATION_CHUNKS, len(index.chunks))):
        nxt = index.chunks[j]
        if (nxt["source"] != chunk["source"] or nxt.get("kind") == "recommendation"
                or not 0 <= (nxt.get("page") or 0) - (chunk.get("page") or 0) <= 1):
            break
        text = _join_overlapping(text, nxt["text"])
    return {**chunk, "text": text}


def _defines_term(text: str, term: str) -> bool:
    t = r"[- ]+".join(map(re.escape, term.split()))
    return bool(re.search(rf"\b(?:Table|Figure|Box)\s+\d+[.:]?\s+[^.]{{0,60}}?{t}", text, re.IGNORECASE)
                or re.search(rf"{t}\w*\s*(?:\([^)]{{0,20}}\)\s*)?(?::|include|are defined|is defined|defined as|"
                             rf"comprise|consist|are those|such as)", text, re.IGNORECASE))


def referenced_definitions(text: str) -> list[tuple[str, str]]:
    """What a recommendation points to, as (kind, key): ("term", "very high risk"), ("table", "Table 3"),
    ("figure", "Figure 2"), ("section", "4.2.6"). Each once, in order of appearance."""
    refs = []
    for m in DEFINED_TERM_RE.finditer(text or ""):
        refs.append(("term", re.sub(r"[- ]+", " ", m.group(0).lower())))
    for m in TABLE_REF_RE.finditer(text or ""):
        refs.append((m.group(1).lower(), f"{m.group(1).capitalize()} {m.group(2)}"))
    for m in SECTION_REF_RE.finditer(text or ""):
        refs.append(("section", m.group(1)))
    out = []
    for r in refs:
        if r not in out:
            out.append(r)
    return out


# ── Glossary: terms each guideline defines somewhere ("X is defined as", "X refers to", "Table 4. Definitions
# of X", ...), built once from the index. A recommendation that uses such a term gets its definition even when it
# does not say "as defined" or point to a table.
_WORD = r"[\w\-–/]+"
GLOSSARY_PATTERNS = [
    re.compile(rf"((?:{_WORD}\s+){{0,5}}{_WORD})\s*,?\s*(?:is|are)\s+defined\s+as", re.IGNORECASE),
    re.compile(rf"((?:{_WORD}\s+){{0,5}}{_WORD})\s*[,(]\s*defined\s+as", re.IGNORECASE),
    re.compile(rf"((?:{_WORD}\s+){{0,5}}{_WORD})\s+refers?\s+to\b", re.IGNORECASE),
    re.compile(rf"((?:{_WORD}\s+){{0,5}}{_WORD})\s+(?:includes?|comprises?)\s*:", re.IGNORECASE),
    re.compile(r"\b(?:Table|TABLE|Figure|FIGURE|Box)\s+\d+[.:]?\s+(?:Definitions?\s+of|Criteria\s+for(?:\s+Defining|"
               r"\s+the\s+Diagnosis\s+of)?|Classification\s+of|Diagnostic\s+Criteria\s+for)\s+(.{3,60}?)"
               r"(?=\s+[A-Z][a-z]|[.:“\"]|$)"),
]
_GLOSSARY_STOP = {"the", "a", "an", "of", "and", "or", "to", "with", "when", "this", "these", "that", "which", "in",
                  "for", "is", "are", "also", "please", "readers", "should", "term", "definition", "synopsis", "as",
                  "be", "by", "on", "at", "it", "its", "their", "our", "we", "who", "have", "has", "such", "patients",
                  "individuals", "adults", "people"}
_GLOSSARY_BAD = re.compile(r"recommendation|please|readers|prevalence|guideline|section|table|figure|study|trial|"
                           r"formatting|approach|might|\bmay\b|\bcan\b", re.IGNORECASE)
# A term in more than this share of its guideline's recommendations is the guideline's own topic
# ("hypertension" in the BP guideline): its definition would be attached everywhere, so it is left out.
GLOSSARY_MAX_SHARE = 0.2
GLOSSARY_TERMS_PER_REC = 2
_GLOSSARY: dict | None = None


def _clean_term(raw: str) -> str:
    """The defined term from the words before "is defined as" etc.: no leading stop words or citation numbers,
    no doubled heading ("resistant hypertension resistant hypertension"); "" when it is not a usable term."""
    words = re.sub(r"[“”\"()]", " ", raw.lower()).split()
    if "synopsis" in words:
        words = words[len(words) - words[::-1].index("synopsis"):]
    while words and (words[0] in _GLOSSARY_STOP or re.fullmatch(r"[\d\-–,.]+", words[0])):
        words = words[1:]
    for k in range(1, len(words) // 2 + 1):
        if words[-k:] == words[-2 * k:-k]:
            words = words[-k:]
            break
    term = " ".join(words)
    if not words or len(words) > 6 or _GLOSSARY_BAD.search(term):
        return ""
    if len(words) == 1 and len(words[0]) < 5:
        return ""
    return term if any(re.search(r"[a-z]{3,}", w) for w in words) else ""


def term_pattern(term: str) -> re.Pattern:
    """The term as a whole phrase, spaces and hyphens interchangeable ("very-high-risk" = "very high risk")."""
    parts = [re.escape(x) for x in re.split(r"[\s\-]+", term.strip()) if x]
    return re.compile(r"(?<![\w-])" + r"[\s\-]+".join(parts) + r"(?![\w-])", re.IGNORECASE)


GLOSSARY_FILE = "glossary.json"


def _glossary_key(index) -> str:
    """Changes when the index content or the glossary rules change, so a stale cache file is never used."""
    import hashlib
    parts = [str(GLOSSARY_MAX_SHARE), _GLOSSARY_BAD.pattern, " ".join(sorted(_GLOSSARY_STOP))]
    parts += [p.pattern for p in GLOSSARY_PATTERNS]
    parts.append(index_fingerprint(index))  # the content, so a copied index keeps its glossary
    return hashlib.sha1("\n".join(parts).encode("utf-8")).hexdigest()


def _cache_path(index) -> Path | None:
    index_dir = getattr(index, "index_dir", None)
    return Path(index_dir) / GLOSSARY_FILE if index_dir is not None else None


def _load_glossary(index) -> dict | None:
    path = _cache_path(index)
    if path is None or not path.exists():
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if data.get("key") == _glossary_key(index):
            return data["glossary"]
    except (OSError, ValueError, KeyError) as e:
        logging.warning(f"Glossary cache unreadable, rebuilding: {e}")
    return None


def _save_glossary(index, out: dict) -> None:
    path = _cache_path(index)
    if path is None:
        return
    try:
        tmp = path.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"key": _glossary_key(index), "glossary": out}, f, ensure_ascii=False)
        tmp.replace(path)
    except OSError as e:
        logging.warning(f"Could not save glossary cache to {path}: {e}")


def glossary(index: GuidelineIndex | None = None, use_cache: bool = True) -> dict:
    """{source: {term: [chunk ids that define it]}}, only terms some recommendation of that guideline uses.
    Saved as glossary.json next to the index (built at ingest) and reused until the index or these rules change."""
    global _GLOSSARY
    if _GLOSSARY is not None and index is None:
        return _GLOSSARY
    shared = index is None
    index = index or _index()
    cached = _load_glossary(index) if use_cache else None
    if cached is not None:
        if shared:
            _GLOSSARY = cached
        return cached
    out = _build_glossary(index)
    _save_glossary(index, out)
    if shared:
        _GLOSSARY = out
    return out


def _build_glossary(index) -> dict:
    recs: dict[str, list[str]] = {}
    for c in index.chunks:
        if c.get("kind") == "recommendation":
            recs.setdefault(c["source"], []).append(c["text"].split("): ", 1)[-1])
    found: dict[str, dict[str, list[int]]] = {}
    for i, c in enumerate(index.chunks):
        if c.get("kind") == "recommendation":
            continue
        for pat in GLOSSARY_PATTERNS:
            for m in pat.finditer(c["text"]):
                term = _clean_term(m.group(1))
                if term:
                    ids = found.setdefault(c["source"], {}).setdefault(term, [])
                    if i not in ids:
                        ids.append(i)
    out = {}
    for source, terms in found.items():
        texts = recs.get(source, [])
        for term, ids in terms.items():
            uses = sum(1 for t in texts if term_pattern(term).search(t))
            if uses and uses <= max(3, GLOSSARY_MAX_SHARE * len(texts)):
                out.setdefault(source, {})[term] = ids
    return out


def _candidates(index: GuidelineIndex, source: str, kind: str, key: str) -> list[dict]:
    """Non-recommendation chunks of `source` that can hold the definition of `key`."""
    if kind == "glossary":
        return [{**index.chunks[i], "id": i} for i in glossary().get(source, {}).get(key, [])]
    if kind == "term":
        pattern = re.compile(r"[- ]+".join(map(re.escape, key.split())), re.IGNORECASE)
    elif kind in ("table", "figure"):
        word, num = key.split()
        # the caption ("Table 3. Risk-Enhancing Factors ..."), not a mention ("see Table 3")
        pattern = re.compile(rf"\b{word}\s+{num}\b[.:]?\s+[A-Z]", re.IGNORECASE)
    else:
        pattern = None
    out = []
    for i, c in enumerate(index.chunks):
        if c["source"] != source or c.get("kind") == "recommendation":
            continue
        if kind == "section":
            if not str(c.get("section") or "").startswith(key + " "):
                continue
        elif not pattern.search(c["text"]):
            continue
        out.append({**c, "id": i})
    return out


def find_definitions(vec_search, recommendation: dict, exclude_ids: set | None = None,
                     per_reference: int = 1, skip: list[str] | None = None) -> list[dict]:
    """Passages from the recommendation's own guideline that define what it points to. Each passage gets
    'defines' (the term, table, figure or "section N") and 'rerank_score'. Passages in exclude_ids (already in
    the evidence) and references in `skip` (their 'defines' values, already looked up) are skipped."""
    index = _index()
    exclude_ids = set(exclude_ids or ())
    body = recommendation["text"].split("): ", 1)[-1]
    refs = referenced_definitions(body)
    named = {k for kind, k in refs if kind == "term"}
    # terms this guideline defines that the recommendation uses (longest, i.e. most specific, first)
    used = sorted((t for t in glossary().get(recommendation["source"], {}) if term_pattern(t).search(body)),
                  key=len, reverse=True)
    refs += [("glossary", t) for t in used if t not in named][:GLOSSARY_TERMS_PER_REC]
    out = []
    for kind, key in refs:
        if (f"section {key}" if kind == "section" else key) in (skip or ()):
            continue
        cands = [c for c in _candidates(index, recommendation["source"], kind, key) if c["id"] not in exclude_ids]
        if not cands:
            continue
        # The definition of a term is ranked against "<term> definition"; a table, figure or section against
        # the recommendation itself (its content is what the recommendation relies on).
        query = f"{key}: definition, criteria and list of {key}" if kind in ("term", "glossary") else body
        if len(cands) > DEFINITION_CANDIDATES:
            import numpy as np
            q = np.asarray(vec_search.model.encode(query), dtype=np.float32)
            sims = index.embeddings[[c["id"] for c in cands]] @ (q / (np.linalg.norm(q) + 1e-8))
            cands = [cands[i] for i in np.argsort(-sims)[:DEFINITION_CANDIDATES]]
        for c in cands:
            c["rerank_text"] = context_text(c)
        logits = _rerank_logits(vec_search, query, cands, key="rerank_text")
        if kind in ("term", "glossary"):
            logits = [s + (DEFINES_TERM_BONUS if _defines_term(c["text"], key) else 0.0) for s, c in zip(logits, cands)]
        ranked = sorted(zip(logits, cands), key=lambda x: x[0], reverse=True)[:per_reference]
        for score, c in ranked:
            c.pop("rerank_text", None)
            out.append({**_with_table_rest(index, c), "rerank_score": float(score),
                        "defines": f"section {key}" if kind == "section" else key})
            exclude_ids.add(c["id"])
    return out
