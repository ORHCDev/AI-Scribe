# Semantic retrieval over the guideline / RCT index (RAG/guideline_index), used by EvidenceRAGWorkflow.
# Kept outside chatbot.Tools so it imports without the other tools' heavy dependencies.

import json
import logging

from chatbot.RAG.guideline_index import GuidelineIndex, context_text

_INDEX: GuidelineIndex | None = None

# Rerank adjustments by chunk kind, in MedCPT logit units (logits span roughly -15..15).
# Recommendation rows carry COR/LOE and the exact population, so they should outrank
# discussion text; "what's new" summary tables are often mis-extracted. Tuned on
# guideline_gold.yaml with guideline_eval --rec-boost.
KIND_BOOST = {"recommendation": 1.0, "text": 0.0, "summary": -3.0}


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
) -> list[dict]:
    """
    1. Vector search for the question (and any rewritten queries); union of candidates.
    2. MedCPT rerank against the original question, adjusted by chunk kind.
    3. Drop discussion chunks that repeat a selected recommendation; cap per guideline.
    `doc_type` ("guideline" or "study") keeps only that kind of document; chunks from an index built
    before doc_type existed count as guidelines. `kinds` keeps only those chunk kinds (e.g. recommendations).
    Returns chunk dicts with 'rerank_score' (adjusted) in ranked order.
    """
    index = _index()
    kind_boost = KIND_BOOST if kind_boost is None else kind_boost
    pool: dict[int, dict] = {}
    for q in [query, *(extra_queries or [])]:
        if not q:
            continue
        for h in index.search(vec_search.model.encode(q), query=q, top_k=candidates, source=source or None,
                              doc_type=doc_type, kinds=kinds):
            pool.setdefault(h["id"], h)
    if not pool:
        return []
    hits = list(pool.values())
    for h in hits:
        h["rerank_text"] = context_text(h)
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
        parts.append(f"[{i}] {kind} | {p['source']} ({page_ref(p)}{section})\n{p['text']}")
    return "\n\n".join(parts)
