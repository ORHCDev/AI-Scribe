"""
EvidenceRAGWorkflow: evidence_search with the semantic guideline / RCT index instead of the BM25 agent.

Like EvidenceWorkflow: the selected patient's latest letter as patient context and the same 255-character
summary. Accuracy comes before completeness: what cannot be checked is left out of the answer.

  1. plan        LLM: checklist of the letter's items (problems, symptoms, results, medications) + queries
  2. retrieval   semantic index: recommendations, discussion and studies per query, then the definitions the
                 recommendations use (terms, tables, sections, glossary) from the same guideline
  3. conditions  LLM: each recommendation's conditions met / not met / unknown, with the letter's own words
                 (checked in code); those with a condition not met are dropped; a suggestion from one with a
                 condition not confirmed gets that condition added to its "To verify" by code
  4. answer      LLM: JSON (suggestions, each with its reason and what to verify first; missing data, ...)
  5. checks      code: citations exist, suggestions cite a recommendation not excluded, numbers are in the cited
                 passages or the letter; LLM: each statement supported by its sources and fitting the patient
  6. render      markdown; its sources (built from the passages, never from the LLM) go to the chat window's
                 collapsible "Sources [N]" list

"""

import logging

from chatbot.RAG import evidence_checks as checks
from chatbot.RAG.guideline_search import (find_definitions, format_passages, page_ref, retrieve_guideline_passages,
                                          term_pattern)
from chatbot.Workflows.EvidenceWorkflow import EvidenceWorkflow
from chatbot.Workflows.Workflow import WorkflowContext, WorkflowResult, workflow

# Up to 6 queries: the main conditions, plus new symptoms, abnormal results and medications whose indication
# may have changed (each gets its own query, see DEFAULT_QUERY_PROMPT)
MAX_QUERIES = 6
# Separate quotas per query, so recommendations and discussion never compete: long discussion passages that
# repeat the query's words outrank a short recommendation row when they are ranked together (measured: the
# 2025 BP guideline's hypokalemia screening recommendation fell from rank 1-3 to outside the top 8).
REC_PER_QUERY, DISCUSSION_PER_QUERY, STUDY_PER_QUERY = 4, 1, 2
MAX_REC_PASSAGES, MAX_DISCUSSION_PASSAGES, MAX_STUDY_PASSAGES = 20, 6, 8
# At most this many of a query's recommendations from one guideline, so another guideline (often a newer or older
# version) on the same question still gets a slot. Per query only: one guideline can give up to 3 per query, so
# up to 18 in all across 6 queries.
REC_PER_GUIDELINE = 3
# Passages that MedCPT scores below this (raw logit, after the kind boost) are left out rather than used to fill
# a quota: real matches score about +5 to +20, unrelated ones about -5 to -10.
MIN_RERANK_SCORE = 0.0
# Definitions the selected recommendations point to ("risk-enhancing factors", "(Table 3)", "see Section 4.2.6"),
# looked up in each recommendation's own guideline: one passage per reference, at most this many in all.
MAX_DEFINITION_PASSAGES = 10
# Characters of a definition given to the condition check, and of a passage given to the verification
DEFINITION_CHARS, VERIFY_PASSAGE_CHARS = 1500, 1500
# Put at the top of the retrieved evidence.
GUIDELINE_VERSION_RULE = (
    "NOTE ON GUIDELINE VERSIONS: each passage shows the year its document was published. When guidelines "
    "disagree on the same question, follow the most recently published one: give its recommendation, and say "
    "that the older guideline's different recommendation is superseded (name both and their years). Use an "
    "older guideline only for points no newer passage addresses, and say it is older."
)
# Print each run's queries and retrieved passages (source, page, kind, score; no passage text) to the console
LOG_RETRIEVAL = True

DEFAULT_QUERY_PROMPT = """\
You write search queries for a library of cardiology guidelines (ACC/AHA, ESC) and randomized
controlled trial papers.

USER QUESTION
"{user_input}"

PATIENT CONTEXT (most recent letter from the selected patient's chart, or "(no patient context)")
{patient_context}

Write short search queries (5 to 15 words each) that would find the guideline recommendations and
trials needed to answer the question for this patient: 3 to {max_queries} queries when there is patient
context (1 or 2 only for a narrow question without patient context). One clinical topic per query, in
guideline wording. Cover, in this order of priority:
1. The patient's main cardiac conditions, one topic each (for example lipid lowering, blood pressure,
   antithrombotic therapy, heart failure, rhythm, valve disease), naming the condition (e.g. "LDL-C goal
   chronic coronary disease after myocardial infarction"). Add another condition only when it changes that
   topic's recommendation (e.g. diabetes for glucose-lowering drugs).
2. Each new or worsening symptom or exam finding in the letter (e.g. dizziness on standing, leg edema,
   syncope, palpitations, worse shortness of breath): one query about its evaluation and management in this
   patient's condition (e.g. "orthostatic hypotension heart failure evaluation medication review"). Symptoms
   are often missing from the diagnosis list; query them anyway.
3. Each abnormal result (e.g. low potassium, very high triglycerides, a new murmur): one query about its
   evaluation and secondary causes (e.g. "screening for secondary hypertension primary aldosteronism
   hypokalemia"), not only about treating it.
4. Each current medication whose indication may have changed because the patient's condition changed (e.g.
   ejection fraction recovered, rhythm now atrial fibrillation, kidney function worse, long after PCI or an
   ICD implant): one query about continuing, adjusting or stopping it (e.g. "ivabradine indication heart
   failure improved ejection fraction atrial fibrillation", "antiplatelet therapy duration after PCI with
   oral anticoagulation").
5. Conditions that change each other's treatment (e.g. atrial fibrillation with coronary disease after PCI,
   heart failure with atrial fibrillation, kidney disease): one query for the combination itself (e.g.
   "antithrombotic therapy atrial fibrillation chronic coronary disease after PCI oral anticoagulation
   aspirin"), because guidelines have specific recommendations for such patients.
With more topics than queries, merge related topics into one query rather than drop a symptom or a
medication question. Only topics that the question and the letter call for. No patient names or identifiers.

Also list the CHECKLIST: every item in the letter the answer has to address, as short phrases copied from the
letter: each problem / diagnosis ("problem"), each new or worsening symptom or exam finding ("symptom"), each
abnormal result ("result") and each current medication with its dose ("medication"). Leave the checklist empty
when there is no patient context.

Respond ONLY with JSON: {{"checklist": [{{"type": "problem", "text": "..."}}], "queries": ["...", "..."]}}"""


DEFAULT_CONDITIONS_PROMPT = """\
You check whether a patient meets the conditions of guideline recommendations. You only read; you do not advise.

PATIENT LETTER
{patient_context}

RECOMMENDATIONS (each with the definitions of the terms it uses, from the same guideline)
{recommendations}

For each recommendation, list every condition it states about the patient: population, diagnosis, severity,
rhythm, ejection fraction, risk category, laboratory threshold, current or previous treatment, absence of a
contraindication. Use the definitions given to know what a term such as "very high risk" requires. For each
condition give its status:
- "met": the letter states it. Copy the exact words of the letter that show it into "evidence".
- "not_met": the letter states the opposite. Copy the exact words of the letter into "evidence".
- "unknown": the letter does not say. Never infer from what is usual, likely or typical.

Respond ONLY with JSON:
{{"recommendations": [{{"n": 1, "conditions": [{{"condition": "...", "status": "met", "evidence": "exact words from the letter"}}]}}]}}"""


DEFAULT_ANSWER_PROMPT = """\
You are a cardiology advisor helping a clinician decide the NEXT steps for a patient. Use ONLY the evidence
below and the patient's letter. Accuracy comes before completeness: leave a point out rather than state
anything the evidence does not support.

YOUR TASK
The letter's Assessment and Plan say what the clinician has already decided. Do NOT treat that plan as the
answer and do not just confirm it: find what it does not cover - recommendations the patient meets but does
not yet receive, drugs or doses to adjust or stop (including drugs whose indication no longer applies), tests
or monitoring to order, and the evaluation of new symptoms or abnormal findings.

RULES
- Every suggestion must cite the guideline recommendation it comes from by its number. Discussion, definition
  and study passages may be cited as support, never alone.
- Prefer recommendations under ELIGIBLE RECOMMENDATIONS (the letter confirms all their conditions). One under
  CONDITIONS NOT CONFIRMED may be a suggestion only when the letter makes it likely to apply; then "verify"
  must say which of its conditions to confirm first.
- reason: one or two sentences on why - what the cited recommendation says and which facts of the letter make
  it apply; when a trial or study passage backs it, add its result in a few words and cite that passage too.
  verify: what to check before acting (a condition, a dose, an interaction, a result, or a trial population
  that differs from the patient); empty if nothing.
- Do not suggest what the patient already receives; mention it in in_line.
- Copy every number (dose, threshold, target, interval) from the cited passage or the letter.
- When a recommendation depends on a simple point score (e.g. CHA2DS2-VASc, HAS-BLED), compute it from the
  letter and name the items counted. Do not compute equation-based risk (PREVENT, pooled cohort equations,
  SCORE2): put the estimate and its missing inputs in missing_data.
- Follow the newest guideline when versions disagree.
- Do not invent patient details.
- Go through every item of the CHECKLIST; leave out items with nothing to suggest.
- missing_data: facts the letter does not give that a recommendation needs (e.g. an LDL-C value, an aortic
  diameter), not recommendations.
- Keep the reply short: at most 8 suggestions, in your own words. Never copy whole recommendations; cite them
  by number instead.
- When the question asks something narrower (e.g. which trials fit this patient), answer it in direct_answer,
  citing the passages.

Respond ONLY with JSON:
{{"direct_answer": "", "direct_answer_cites": [],
 "suggestions": [{{"action": "what to do", "addresses": "the item of the letter it addresses",
                   "reason": "why (with the trial result if one backs it)", "verify": "what to check first, or empty",
                   "cites": [1]}}],
 "missing_data": ["result or fact needed, and for which recommendation"],
 "in_line": "one short line: what the current plan already does right"}}
Suggestions are numbered in the order you list them (first = 1), most important first.

USER QUESTION
"{user_input}"

CHECKLIST (items of the letter to consider)
{checklist}

PATIENT CONTEXT (most recent letter from the selected patient's chart, or
"(no patient context)" when no patient is selected)
{patient_context}

EVIDENCE
{context}
"""


DEFAULT_VERIFY_PROMPT = """\
You verify statements from a cardiology answer against their sources. You do not add anything.

PATIENT LETTER
{patient_context}

STATEMENTS (each with the passages it cites)
{statements}

For each statement give:
- "supported": true only if everything it says (what to do, for whom, numbers, strength) is in its cited
  passages or the letter. A faithful paraphrase is fine; anything added, generalized or changed is not.
- "fits_patient": false if the letter shows the patient does not meet the cited recommendation's conditions,
  or another condition or medication in the letter makes it inappropriate; otherwise true.
- "reason": a few words when either is false.

Respond ONLY with JSON: {{"results": [{{"id": "S1", "supported": true, "fits_patient": true, "reason": ""}}]}}"""


def _merge(groups: list[list[dict]], limit: int) -> list[dict]:
    """Round-robin over the per-query results (best first), without repeats, up to `limit`."""
    out, seen = [], set()
    for rank in range(max((len(g) for g in groups), default=0)):
        for group in groups:
            if rank < len(group) and group[rank]["id"] not in seen:
                seen.add(group[rank]["id"])
                out.append(group[rank])
    return out[:limit]


def _log_unreadable(step: str, reply: str | None):
    """Console note on why a step's reply was not used: no reply, or its length and how it ends (a reply cut off
    mid-way usually means the model's output length limit)."""
    if not LOG_RETRIEVAL:
        return
    if reply is None:
        print(f"[Evidence Rag] {step}: no reply from the language model")
    else:
        tail = " ".join(reply.split())[-80:]
        print(f"[Evidence Rag] {step}: reply not readable as JSON ({len(reply)} characters, ends: ...{tail})")


def _ask(wf_context, key: str, default: str, label: str, **fields) -> str | None:
    """One LLM call with the yaml prompt `key` (or the default) filled with `fields`; None when it fails."""
    try:
        return wf_context.ai_conn.send_message((wf_context.prompts.get(key) or default).format(**fields))
    except Exception as e:
        logging.getLogger(__name__).warning("Evidence RAG %s failed: %s", label, e)
        return None


@workflow(
    name="evidence_rag",
    description=(
        "Experimental copy of evidence_search for side-by-side testing. NEVER choose this "
        "workflow; it is only used when the user picks it by hand."
    ),
    keywords=[],
)
class EvidenceRAGWorkflow(EvidenceWorkflow):
    def _plan(self, question: str, patient_context: str, context: WorkflowContext) -> tuple[list[dict], list[str]]:
        """(checklist of the letter's items, search queries)."""
        reply = _ask(context, "evidence_rag_queries", DEFAULT_QUERY_PROMPT, "planning", user_input=question,
                     patient_context=patient_context or "(no patient context)", max_queries=MAX_QUERIES)
        checklist, queries = checks.parse_plan(reply, MAX_QUERIES)
        if not queries:
            _log_unreadable("planning", reply)
        return (checklist if patient_context else []), (queries or [question])

    def _search(self, queries: list[str]) -> tuple[list[dict], list[dict], list[dict]]:
        """(guideline recommendations, guideline discussion, study passages) for the queries."""
        from chatbot.RAG.rag_models import get_local_search
        search = get_local_search()
        recs, discussion, study = [], [], []

        def keep(passages):
            return [p for p in passages if p.get("rerank_score", 0.0) >= MIN_RERANK_SCORE]

        for q in queries:
            recs.append(keep(retrieve_guideline_passages(search, q, top_k=REC_PER_QUERY, doc_type="guideline",
                                                         kinds=("recommendation",),
                                                         per_source_cap=REC_PER_GUIDELINE)))
            discussion.append(keep(retrieve_guideline_passages(search, q, top_k=DISCUSSION_PER_QUERY,
                                                               doc_type="guideline", kinds=("text",))))
            study.append(keep(retrieve_guideline_passages(search, q, top_k=STUDY_PER_QUERY, doc_type="study")))
        return (_merge(recs, MAX_REC_PASSAGES), _merge(discussion, MAX_DISCUSSION_PASSAGES),
                _merge(study, MAX_STUDY_PASSAGES))

    @staticmethod
    def _definitions(recs: list[dict], taken: list[dict]) -> list[dict]:
        """Passages defining what the recommendations point to or use, each with 'defines' and 'for_rec' (the [n]
        of every recommendation that uses it); none already in the evidence. A term is looked up once per
        guideline, however many of its recommendations use it."""
        from chatbot.RAG.rag_models import get_local_search
        search = get_local_search()
        exclude = {p["id"] for p in taken}
        out, by_ref = [], {}
        for n, rec in enumerate(recs, 1):
            done = [k for k in by_ref if k[0] == rec["source"]]
            found = find_definitions(search, rec, exclude_ids=exclude, skip=[k[1] for k in done])
            for d in found:
                key = (rec["source"], d["defines"])
                if key in by_ref:
                    continue
                exclude.add(d["id"])
                by_ref[key] = {**d, "for_rec": [n]}
                out.append(by_ref[key])
            # a definition an earlier recommendation of this guideline already brought: add this one to its users
            body = rec["text"].split("): ", 1)[-1]
            for key in done:
                term = key[1][len("section "):] if key[1].startswith("section ") else key[1]
                if term_pattern(term).search(body) or f"section {term}" in body.lower():
                    by_ref[key]["for_rec"].append(n)
        return out[:MAX_DEFINITION_PASSAGES]

    def _conditions(self, recs: list[dict], definitions: list[dict], patient_context: str,
                    context: WorkflowContext) -> dict[int, dict]:
        """{n: {"status", "conditions"}} for each recommendation [n]; all unknown without a letter."""
        numbers = list(range(1, len(recs) + 1))
        if not patient_context or not recs:
            return {n: {"status": checks.UNKNOWN, "conditions": []} for n in numbers}
        blocks = []
        for n, rec in enumerate(recs, 1):
            defs = [d for d in definitions if n in d["for_rec"]]
            text = f"[{n}] {rec['source']} ({rec.get('year') or 'year ?'}): {rec['text']}"
            for d in defs:
                text += f"\n    Definition of \"{d['defines']}\": {d['text'][:DEFINITION_CHARS]}"
            blocks.append(text)
        reply = _ask(context, "evidence_rag_conditions", DEFAULT_CONDITIONS_PROMPT, "condition check",
                     patient_context=patient_context, recommendations="\n\n".join(blocks))
        if checks.parse_json(reply) is None:
            _log_unreadable("condition check", reply)
        return checks.rec_statuses(reply, numbers, patient_context)

    @staticmethod
    def _log(queries: list[str], sections: list[tuple[str, list[dict]]], statuses: dict | None = None):
        """The queries and, per passage, its number, kind, source, page and rerank score (no passage text)."""
        if not LOG_RETRIEVAL:
            return
        print(f"[Evidence Rag] queries: {queries}")
        n = 0
        for title, passages in sections:
            print(f"[Evidence Rag] {title}: {len(passages)}")
            for p in passages:
                n += 1
                status = f"  {statuses[n]['status']}" if statuses and n in statuses else ""
                print(f"[Evidence Rag]   [{n}] {p.get('kind', 'text'):14} {p.get('rerank_score', 0):6.2f}  "
                      f"{p['source'][:70]}  {page_ref(p)}{status}"
                      + (f"  defines \"{p['defines']}\" for {p['for_rec']}" if p.get("defines") else ""))

    @staticmethod
    def _evidence_text(queries: list[str], recs: list[dict], statuses: dict[int, dict], discussion: list[dict],
                       study: list[dict], definitions: list[dict]) -> str:
        """The evidence for the answer, numbered once across the sections so [n] citations are unique.
        Recommendations are split by their condition check; excluded ones are left out entirely."""
        def rec_block(n, rec):
            block = format_passages([rec], start=n)
            unconfirmed = [c["condition"] for c in statuses[n]["conditions"] if c["status"] != "met"]
            if unconfirmed:
                block += "\n    Not confirmed in the letter: " + "; ".join(unconfirmed)
            return block

        eligible = [rec_block(n, r) for n, r in enumerate(recs, 1) if statuses[n]["status"] == checks.ELIGIBLE]
        unknown = [rec_block(n, r) for n, r in enumerate(recs, 1) if statuses[n]["status"] == checks.UNKNOWN]
        start = len(recs) + 1
        definitions = [{**d, "text": f'(Defines "{d["defines"]}", used in recommendation '
                                     f'{", ".join(f"[{n}]" for n in d["for_rec"])}.) {d["text"]}'}
                       for d in definitions]
        sections = [
            "SEARCH QUERIES: " + "; ".join(queries),
            GUIDELINE_VERSION_RULE,
            "ELIGIBLE RECOMMENDATIONS (the letter confirms every condition)\n" + ("\n\n".join(eligible) or "(none)"),
            "CONDITIONS NOT CONFIRMED (a suggestion only with what to confirm in \"verify\")\n" + ("\n\n".join(unknown) or "(none)"),
            "GUIDELINE DISCUSSION (supporting text, not formal recommendations)\n"
            + (format_passages(discussion, start=start) if discussion else "(none found)"),
            "TRIALS AND OTHER STUDIES (RCTs and other research papers)\n"
            + (format_passages(study, start=start + len(discussion)) if study else "(none found)"),
        ]
        if definitions:
            sections.append("DEFINITIONS (what the recommendations refer to, from the same guideline)\n"
                            + format_passages(definitions, start=start + len(discussion) + len(study)))
        return "\n\n".join(sections)

    def _verify(self, answer: dict, passages: dict[int, dict], patient_context: str,
                context: WorkflowContext) -> tuple[dict, list[str]]:
        """The LLM check that each remaining statement is supported by its sources and fits the patient."""
        statements = checks.statements_to_verify(answer)
        if not statements:
            return answer, []
        blocks = []
        for s in statements:
            cited = "\n".join(f"  [{c}] {passages[c].get('source', '')}: {passages[c]['text'][:VERIFY_PASSAGE_CHARS]}"
                              for c in s["cites"] if c in passages) or "  (no passage cited)"
            blocks.append(f"{s['id']}: {s['text']}\nCited passages:\n{cited}")
        reply = _ask(context, "evidence_rag_verify", DEFAULT_VERIFY_PROMPT, "verification",
                     patient_context=patient_context or "(no patient context)", statements="\n\n".join(blocks))
        if reply is None or checks.parse_json(reply) is None:  # one retry; then nothing counts as verified
            reply = _ask(context, "evidence_rag_verify", DEFAULT_VERIFY_PROMPT, "verification",
                         patient_context=patient_context or "(no patient context)", statements="\n\n".join(blocks))
        return checks.apply_verification(answer, reply)

    def run(self, user_input: str, context: WorkflowContext) -> WorkflowResult:
        if not user_input.strip():
            return WorkflowResult(response="")

        resolved_input = self._resolve_query(user_input, context)
        patient_context = self._patient_context(context)
        checklist, queries = self._plan(resolved_input, patient_context, context)

        try:
            recs, discussion, study = self._search(queries)
        except FileNotFoundError as e:
            return WorkflowResult(response=(
                f"The guideline / RCT index is not built yet ({e}). From src/FreeScribe.client run: "
                "python -m chatbot.RAG.ingest_guidelines (it reads the PDFs in chatbot/evidence)"))
        definitions = self._definitions(recs, recs + discussion + study)
        statuses = self._conditions(recs, definitions, patient_context, context)
        self._log(queries, [("guideline recommendations", recs), ("guideline discussion", discussion),
                            ("studies", study), ("definitions", definitions)], statuses)

        # every passage by its [n]; excluded recommendations are not in the evidence and cannot be cited
        passages = {n: r for n, r in enumerate(recs, 1) if statuses[n]["status"] != checks.EXCLUDED}
        for n, p in enumerate(discussion + study + definitions, len(recs) + 1):
            passages[n] = p
        eligible = {n for n in passages if n <= len(recs) and statuses[n]["status"] == checks.ELIGIBLE}
        evidence_text = self._evidence_text(queries, recs, statuses, discussion, study, definitions)

        if context.conversation_history and context.memory_needed:
            history = "\n".join(context.conversation_history)
            convo_history = f"Conversation History:\n{history}\n\nQuestion: {resolved_input}"
        else:
            convo_history = resolved_input
        fields = dict(user_input=convo_history, patient_context=patient_context or "(no patient context)",
                      checklist="\n".join(f"C{i}. {c['text']} ({c['type']})" for i, c in enumerate(checklist, 1))
                      or "(none)",
                      context=evidence_text)
        reply = _ask(context, "evidence_rag_answer", DEFAULT_ANSWER_PROMPT, "answer", **fields)
        answer = checks.parse_answer(reply)
        if answer is None:  # one retry for a reply that is not JSON
            _log_unreadable("answer", reply)
            reply = _ask(context, "evidence_rag_answer", DEFAULT_ANSWER_PROMPT, "answer", **fields)
            answer = checks.parse_answer(reply)
        if answer is None:
            _log_unreadable("answer (retry)", reply)
            why = ("the language model could not be reached; is it running?" if reply is None
                   else "the model's reply could not be read")
            return WorkflowResult(response=f"No verified answer could be produced ({why}). Please ask again.",
                                  sources=[], metadata={"queries": queries})

        unconfirmed = {n: [c["condition"] for c in statuses[n]["conditions"] if c["status"] != "met"]
                       or ["that the patient meets the recommendation's conditions"]
                       for n in passages if n <= len(recs) and statuses[n]["status"] == checks.UNKNOWN}
        answer, removed = checks.check_answer(answer, passages, eligible, patient_context, unconfirmed)
        answer, not_verified = self._verify(answer, passages, patient_context, context)
        removed += not_verified
        if LOG_RETRIEVAL:
            print(f"[Evidence Rag] eligible recommendations: {sorted(eligible)}; removed {len(removed)} statement(s)")
            for r in removed:
                print(f"[Evidence Rag]   removed {r}")
        resp, sources = checks.render(answer, passages)

        metadata_context = evidence_text[:8000]
        if patient_context:
            metadata_context = f"PATIENT CONTEXT:\n{patient_context[:2000]}\n\nEVIDENCE:\n{evidence_text[:6000]}"
        metadata = {"queries": queries, "context": metadata_context, "checklist": checklist,
                    "passages": {"recommendation": len(recs), "eligible": len(eligible), "discussion": len(discussion),
                                 "study": len(study), "definition": len(definitions)},
                    "removed": removed}
        if answer["suggestions"]:  # the chart summary only from verified suggestions
            summary = self._summary(resp, context)
            if summary:
                metadata["evidence_summary"] = summary
                metadata["evidence_demo_no"] = str(context.curr_demo or "").strip() or None
        return WorkflowResult(response=resp, sources=sources, metadata=metadata)
