# Each trial's passages from its own paper (its enrolment criteria and its summary), found by two fixed queries.
# They are the same for every question, so they are searched once per index and kept in trial_passages.json next
# to the index: built at ingest, and filled in as trials come up. Without the file, the two searches cost about
# 6 s per trial on a clinic PC without a GPU (about 54 s per trial question, 10 trials).
# Kept outside chatbot.Workflows so the ingest step can build the file without the workflows' dependencies.
#
# To build it (and glossary.json) for an index that already exists, without reading the PDFs again, from
# src/FreeScribe.client:
#     python -m chatbot.RAG.trial_passages                 # only what is missing or out of date
#     python -m chatbot.RAG.trial_passages --rebuild       # everything again
#     python -m chatbot.RAG.trial_passages --index-dir PATH
# Local models only (MedEmbed, MedCPT); no LLM, no internet once the models are downloaded. About 2.5 min for
# 143 trials on a Mac, longer on a PC without a GPU; the files can be built on one PC and copied with the index.

import hashlib
import json
import logging
import re
from pathlib import Path

from chatbot.RAG.guideline_index import index_fingerprint
from chatbot.RAG.guideline_search import KIND_BOOST, _index, retrieve_guideline_passages

TRIAL_CRITERIA_QUERY = "patients were eligible if inclusion criteria exclusion criteria enrolled"
TRIAL_SUMMARY_QUERY = "patients were randomly assigned compared with primary end point results conclusions"
TRIAL_PASSAGE_CANDIDATES = 15
# (query, passages kept, role). Each search returns 3 more than it keeps, so enough remain once the workflow
# leaves out flow-diagram passages; the file keeps the search results as they are, before that step.
OWN_QUERIES = ((TRIAL_CRITERIA_QUERY, 2, "criteria"), (TRIAL_SUMMARY_QUERY, 1, "summary"))
TRIAL_PASSAGES_FILE = "trial_passages.json"
# A study document is a trial when the library names it "RCT <name> for <topic> <year>.pdf". The words "randomly
# assigned" are not enough: a cohort study, a review and a risk analysis that mention randomized trials were
# taken for trials and shown by their file names ("1nejm200007063430103"). A Wiki Journal Club summary named
# "RCT ..." counts even when its text lacks those words.
RCT_FILE_RE = re.compile(r"^RCT\b", re.IGNORECASE)


def trial_sources(index=None) -> set[str]:
    """Study documents that are trials: those the library names "RCT ..."."""
    index = index or _index()
    return {c["source"] for c in index.chunks
            if c.get("doc_type") == "study" and RCT_FILE_RE.match(c.get("file") or "")}


def _key(index) -> str:
    """Changes when the index or the way the passages are searched changes, so a stale file is never used."""
    from chatbot.RAG.rag_models import RERANK_MODEL
    parts = [index_fingerprint(index), repr(OWN_QUERIES), str(TRIAL_PASSAGE_CANDIDATES), repr(KIND_BOOST),
             RERANK_MODEL]
    return hashlib.sha1("\n".join(parts).encode("utf-8")).hexdigest()


def search_own(search, source: str) -> dict[str, list[dict]]:
    """{role: passages} of the trial's own paper for each of OWN_QUERIES, best first."""
    return {role: [h for h in retrieve_guideline_passages(search, q, top_k=k + 3, source=source, doc_type="study",
                                                          candidates=TRIAL_PASSAGE_CANDIDATES,
                                                          per_source_cap=k + 3)
                   if h["source"] == source]
            for q, k, role in OWN_QUERIES}


def _path(index) -> Path | None:
    index_dir = getattr(index, "index_dir", None)
    return Path(index_dir) / TRIAL_PASSAGES_FILE if index_dir is not None else None


def load(index) -> dict:
    """{source: {role: passages}} saved for this index; {} when there is no file or it is for another index."""
    path = _path(index)
    if path is None or not path.exists():
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if data.get("key") == _key(index):
            return data.get("trials") or {}
        logging.info("Trial passages file is for another index or search; searching again")
    except (OSError, ValueError, AttributeError) as e:
        logging.warning(f"Trial passages file unreadable, searching again: {e}")
    return {}


def _plain(x):
    return x.item() if hasattr(x, "item") else str(x)  # numpy numbers


def save(index, trials: dict) -> None:
    path = _path(index)
    if path is None:
        return
    try:
        tmp = path.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"key": _key(index), "trials": trials}, f, ensure_ascii=False, default=_plain)
        tmp.replace(path)
    except OSError as e:
        logging.warning(f"Could not save trial passages to {path}: {e}")


def precompute(search=None, rebuild: bool = False) -> int:
    """Searches every trial of the current index (guideline_search._index()) not yet in the file (every trial,
    with rebuild) and saves it. Returns the number of trials in the file."""
    if search is None:
        from chatbot.RAG.rag_models import get_local_search
        search = get_local_search()
    index = _index()
    trials = {} if rebuild else load(index)
    for source in sorted(trial_sources(index) - set(trials)):
        trials[source] = search_own(search, source)
    save(index, trials)
    return len(trials)


def main(argv=None):
    import argparse
    import time
    from chatbot.RAG import guideline_search
    from chatbot.RAG.guideline_index import DEFAULT_INDEX_DIR, GuidelineIndex
    ap = argparse.ArgumentParser(description="Build glossary.json and trial_passages.json for an existing "
                                             "guideline / RCT index (no PDFs, no LLM).")
    ap.add_argument("--index-dir", default=str(DEFAULT_INDEX_DIR))
    ap.add_argument("--rebuild", action="store_true", help="build both files again even if they are up to date")
    args = ap.parse_args(argv)
    index = GuidelineIndex(args.index_dir)
    guideline_search._INDEX = index  # the searches below use the module's index
    t = time.time()
    terms = guideline_search.glossary(index, use_cache=not args.rebuild)
    print(f"glossary.json: {sum(len(v) for v in terms.values())} terms from {len(terms)} guidelines "
          f"({time.time() - t:.0f} s)")
    t = time.time()
    n = precompute(rebuild=args.rebuild)
    print(f"{TRIAL_PASSAGES_FILE}: {n} trials ({time.time() - t:.0f} s)")


if __name__ == "__main__":
    main()
