"""
Retrieval probe for the Evidence Rag workflow: how deep do the relevant passages sit?

No LLM, no Oscar: only the local guideline / RCT index and the two local models (MedEmbed, MedCPT).
For each search query it looks much deeper than the workflow does (default 200 vector candidates per
category instead of 40) and writes every candidate's ranks to a CSV, so you can mark which passages are
relevant and then see whether the workflow's current numbers reach them.

Run from src/FreeScribe.client.

1. Probe: write the CSV (the queries come from a YAML file or from --query)
       python -m chatbot.RAG.eval.retrieval_probe probe --queries chatbot/RAG/eval/retrieval_probe.yaml
       python -m chatbot.RAG.eval.retrieval_probe probe --query "ivabradine heart failure improved ejection fraction"
   The easiest queries to use are the workflow's own: run Evidence Rag in the app and copy the line
   "[Evidence Rag] queries: [...]" from the console. Queries must not contain patient names.

2. Mark: open the CSV in Excel and put 1 in the "relevant" column of each passage a clinician would want
   in the answer (leave the rest empty). Only the top --show rows per query and category are written, so
   mark within those.

3. Score: how deep the marked passages are, compared with the workflow's current numbers
       python -m chatbot.RAG.eval.retrieval_probe score retrieval_probe.csv

Columns: rerank_rank is the rank after MedCPT (what the quotas cut), vector_rank the rank in the first
vector search (what "candidates" cuts), selected_now whether the workflow as it is now would pass the
passage to the LLM for this query.
"""

import argparse
import csv
import sys
from pathlib import Path

DEFAULT_CANDIDATES = 200
DEFAULT_SHOW = 20
DEFAULT_OUT = "retrieval_probe.csv"

# The workflow's current numbers. Read from the code when it imports; these copies are the fallback.
# The guideline mode no longer searches studies (trial questions have their own mode); the study numbers are the
# last ones it used, kept so the probe can still show the study category.
CURRENT = {"candidates_rec": 40, "candidates_discussion": 30, "candidates_study": 20,
           "rec": 4, "discussion": 2, "study": 2, "rec_per_guideline": 3,
           "per_source_cap": 5, "min_score": 0.0}

# (category, doc_type, kinds) as EvidenceRAGWorkflow._search asks for them
CATEGORIES = [
    ("rec", "guideline", ("recommendation",)),
    ("discussion", "guideline", ("text",)),
    ("study", "study", None),
]

FIELDS = ["case", "query", "category", "rerank_rank", "vector_rank", "score", "selected_now", "why_not", "kind", "year",
          "source", "page", "section", "text_start", "relevant"]


def _current_numbers() -> dict:
    nums = dict(CURRENT)
    try:
        from chatbot.RAG import guideline_search as gs
        from chatbot.Workflows import EvidenceRAGWorkflow as w
        nums.update(candidates_rec=w.REC_CANDIDATES, candidates_discussion=w.DISCUSSION_CANDIDATES,
                    rec=w.REC_PER_QUERY, discussion=w.DISCUSSION_PER_QUERY,
                    rec_per_guideline=w.REC_PER_GUIDELINE, min_score=w.MIN_RERANK_SCORE,
                    per_source_cap=gs.PER_SOURCE_CAP)
    except Exception as e:  # the workflow imports app modules; the copies above still apply
        print(f"(using the built-in copy of the workflow's numbers: {e})", file=sys.stderr)
    return nums


def _load_queries(args) -> list[tuple[str, str]]:
    """[(case, query)] from --query and/or the YAML file (cases: [{name, queries: [...]}])."""
    pairs = [("cli", q) for q in (args.query or [])]
    if args.queries:
        import yaml
        data = yaml.safe_load(Path(args.queries).read_text(encoding="utf-8")) or {}
        for case in data.get("cases") or []:
            for q in case.get("queries") or []:
                pairs.append((str(case.get("name") or "case"), " ".join(str(q).split())))
    return [(c, q) for c, q in pairs if q]


def _selected_now(ranked: list[dict], category: str, nums: dict) -> dict[int, str]:
    """{id: ""} for each passage the workflow would pass on for this query and category, and {id: why not}
    for the others: outside its vector candidates, below its minimum score, over its per-guideline cap, or
    past its quota."""
    quota = nums[category]
    cap = nums["rec_per_guideline"] if category == "rec" else nums["per_source_cap"]
    result, per_source, taken = {}, {}, 0
    for h in ranked:
        if h["vector_rank"] > nums[f"candidates_{category}"]:
            result[h["id"]] = f"outside the {nums[f'candidates_{category}']} vector candidates"
        elif h["score"] < nums["min_score"]:
            result[h["id"]] = f"score below {nums['min_score']}"
        elif taken >= quota:
            result[h["id"]] = f"past the quota of {quota}"
        elif per_source.get(h["source"], 0) >= cap:
            result[h["id"]] = f"over the cap of {cap} per guideline"
        else:
            per_source[h["source"]] = per_source.get(h["source"], 0) + 1
            taken += 1
            result[h["id"]] = ""
    return result


def probe(args):
    from chatbot.RAG.guideline_index import context_text
    from chatbot.RAG.guideline_search import KIND_BOOST, _index, _rerank_logits
    from chatbot.RAG.rag_models import get_local_search

    pairs = _load_queries(args)
    if not pairs:
        raise SystemExit("No queries: give --queries FILE.yaml or --query \"...\"")
    nums = _current_numbers()
    print(f"Workflow now: {nums}")
    search, index = get_local_search(), _index()
    print(f"Index: {len(index.chunks)} chunks from {len(index.sources())} documents")

    rows = []
    for case, query in pairs:
        vec = search.model.encode(query)
        print(f"\n=== [{case}] {query}")
        for category, doc_type, kinds in CATEGORIES:
            hits = index.search(vec, query=query, top_k=args.candidates, doc_type=doc_type, kinds=kinds)
            for i, h in enumerate(hits, 1):
                h["vector_rank"] = i
            if not hits:
                print(f"  {category}: no passages of this kind in the index")
                continue
            logits = _rerank_logits(search, query, [{**h, "t": context_text(h)} for h in hits], key="t")
            for h, s in zip(hits, logits):
                h["score"] = s + KIND_BOOST.get(h.get("kind", "text"), 0.0)
            ranked = sorted(hits, key=lambda h: h["score"], reverse=True)
            why_not = _selected_now(ranked, category, nums)
            print(f"  {category}: {len(hits)} candidates; top {args.show}:")
            for r, h in enumerate(ranked[: args.show], 1):
                sel = " " if why_not[h["id"]] else "*"
                print(f"   {sel}{r:3} vec#{h['vector_rank']:<4} {h['score']:6.2f}  {h['source'][:60]}  "
                      f"p.{h.get('page_label') or h.get('page')}")
                rows.append({
                    "case": case, "query": query, "category": category, "rerank_rank": r,
                    "vector_rank": h["vector_rank"], "score": f"{h['score']:.2f}",
                    "selected_now": "" if why_not[h["id"]] else "yes", "why_not": why_not[h["id"]],
                    "kind": h.get("kind", "text"),
                    "year": h.get("year") or "", "source": h["source"],
                    "page": h.get("page_label") or h.get("page"), "section": h.get("section") or "",
                    "text_start": " ".join(h["text"].split())[:200], "relevant": "",
                })
    with open(args.out, "w", newline="", encoding="utf-8-sig") as f:  # utf-8-sig: Excel opens it correctly
        writer = csv.DictWriter(f, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows(rows)
    print(f"\n* = the workflow passes it on now. Wrote {len(rows)} rows to {args.out}: put 1 in 'relevant' for the "
          f"passages a clinician would want, then run: python -m chatbot.RAG.eval.retrieval_probe score {args.out}")


def score(args):
    nums = _current_numbers()
    with open(args.csv, newline="", encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))
    marked = [r for r in rows if str(r.get("relevant") or "").strip().lower() in {"1", "y", "yes", "x", "true"}]
    if not marked:
        raise SystemExit("No rows marked relevant (put 1 in the 'relevant' column).")
    print(f"Workflow now: candidates rec {nums['candidates_rec']} / discussion {nums['candidates_discussion']} / study "
          f"{nums['candidates_study']}, per query rec {nums['rec']} / discussion "
          f"{nums['discussion']} / study {nums['study']}, rec per guideline {nums['rec_per_guideline']}\n")

    for category in [c for c, _, _ in CATEGORIES]:
        rel = [r for r in marked if r["category"] == category]
        if not rel:
            continue
        missed = [r for r in rel if r["selected_now"] != "yes"]
        rerank_ranks = sorted(int(r["rerank_rank"]) for r in rel)
        vector_ranks = sorted(int(r["vector_rank"]) for r in rel)
        print(f"{category}: {len(rel)} relevant, {len(rel) - len(missed)} passed on now, {len(missed)} missed")
        print(f"  rerank ranks of relevant passages: {rerank_ranks}  (quota now {nums[category]})")
        print(f"  vector ranks of relevant passages: {vector_ranks}  (candidates now {nums[f'candidates_{category}']})")
        # per query: how many relevant passages, and the deepest one
        per_query = {}
        for r in rel:
            per_query.setdefault((r["case"], r["query"]), []).append(int(r["rerank_rank"]))
        print(f"  quota that would reach every relevant passage of a query: max {max(max(v) for v in per_query.values())}"
              f", median {sorted(max(v) for v in per_query.values())[len(per_query) // 2]} over {len(per_query)} queries")
        cand = nums[f"candidates_{category}"]
        beyond = [r for r in rel if int(r["vector_rank"]) > cand]
        if beyond:
            print(f"  {len(beyond)} relevant passage(s) are outside the {cand} vector candidates: "
                  f"raise candidates to at least {max(int(r['vector_rank']) for r in beyond)}")
        for r in missed:
            print(f"    missed: [{r['case']}] {r['query'][:50]} | {r['source'][:50]} p.{r['page']} - rerank rank "
                  f"{r['rerank_rank']}, {r.get('why_not') or 'not passed on'}")
        reasons = {}
        for r in missed:
            key = (r.get("why_not") or "not passed on").split(" of ")[0].split(" below")[0]
            reasons[key] = reasons.get(key, 0) + 1
        if reasons:
            print(f"  missed because: {reasons}")
        print()


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("probe", help="rank candidates for each query and write a CSV to mark")
    p.add_argument("--queries", help="YAML file: cases: [{name: ..., queries: [...]}]")
    p.add_argument("--query", action="append", help="a query (repeatable)")
    p.add_argument("--candidates", type=int, default=DEFAULT_CANDIDATES,
                   help=f"vector candidates per query and category (default {DEFAULT_CANDIDATES})")
    p.add_argument("--show", type=int, default=DEFAULT_SHOW,
                   help=f"rows written per query and category (default {DEFAULT_SHOW})")
    p.add_argument("--out", default=DEFAULT_OUT)
    s = sub.add_parser("score", help="summarize a marked CSV")
    s.add_argument("csv")
    args = ap.parse_args()
    probe(args) if args.cmd == "probe" else score(args)


if __name__ == "__main__":
    main()
