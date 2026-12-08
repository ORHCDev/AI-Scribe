"""
EvidenceRAGWorkflow: evidence_search with the semantic guideline / RCT index instead of the BM25 agent.

Like EvidenceWorkflow: the selected patient's latest letter as patient context and the same 255-character
summary. Accuracy comes before completeness: what cannot be checked is left out of the answer.

  1. plan        LLM: checklist of the letter's items (problems, symptoms, results, medications, lifestyle) + queries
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

import copy
import json
import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor

from chatbot.RAG import evidence_checks as checks
from chatbot.RAG.guideline_search import (find_definitions, format_passages, page_ref, retrieve_guideline_passages,
                                          term_pattern)
from chatbot.Workflows.EvidenceWorkflow import EvidenceWorkflow
from chatbot.Workflows.Workflow import WorkflowContext, WorkflowResult, workflow

# Up to 8 queries: the main conditions, plus new symptoms, abnormal results, medications whose indication
# may have changed and lifestyle risk factors (each gets its own query, see DEFAULT_QUERY_PROMPT)
MAX_QUERIES = 8
# Vector (MedEmbed) candidates per query that MedCPT reranks, per kind; the rerank is most of the search time.
# Recommendations keep 40: relevant ones sat as deep as vector rank 38 (retrieval probe, 83 selected; 11% lost
# at 30). Studies: the deepest relevant one was rank 16. Discussion: 30 changed about a quarter of the picks.
# 90 per query instead of 120, so 8 queries cost about what 6 did.
REC_CANDIDATES, DISCUSSION_CANDIDATES, STUDY_CANDIDATES = 40, 30, 20
# Checklist items (problems, symptoms, results, lifestyle) that no query is about get a query of their own, at
# most this many, recommendations only (40 candidates each, about half the cost of a full query): without one a
# suggestion about them could only cite the wrong recommendation, and verification removed it (letter 2: sleep
# apnea, obesity, alcohol)
MAX_COVERAGE_QUERIES = 3
# Every LLM call at temperature 0: the same letter then gets the same plan, and so the same answer (measured: the
# default 0.1 gave two different plans in three runs of one letter, with different suggestions)
EVIDENCE_RAG_TEMPERATURE = 0.0
# Trial mode searches with the checklist items plus at most this many of the plan's queries
TRIAL_PLAN_QUERIES = 6
# Separate quotas per query, so recommendations and discussion never compete: long discussion passages that
# repeat the query's words outrank a short recommendation row when they are ranked together (measured: the
# 2025 BP guideline's hypokalemia screening recommendation fell from rank 1-3 to outside the top 8).
REC_PER_QUERY, DISCUSSION_PER_QUERY, STUDY_PER_QUERY = 4, 1, 2
MAX_REC_PASSAGES, MAX_DISCUSSION_PASSAGES, MAX_STUDY_PASSAGES = 20, 6, 8
# At most this many of a query's recommendations from one guideline, so another guideline (often a newer or older
# version) on the same question still gets a slot. Per query only: one guideline can give up to 3 per query, so
# up to 24 across 8 queries before the cap of MAX_REC_PASSAGES.
REC_PER_GUIDELINE = 3
# Passages that MedCPT scores below this (raw logit, after the kind boost) are left out rather than used to fill
# a quota: real matches score about +5 to +20, unrelated ones about -5 to -10.
MIN_RERANK_SCORE = 0.0
# Definitions the selected recommendations point to ("risk-enhancing factors", "(Table 3)", "see Section 4.2.6"),
# looked up in each recommendation's own guideline: one passage per reference, at most this many in all.
MAX_DEFINITION_PASSAGES = 10
# The condition check asks about this many recommendations per LLM call, all calls at the same time: one call
# for all 20 was cut off by the server's reply length (about 3,500 characters: 9 of 20 checked, the rest unknown).
CONDITION_BATCH = 5
# Characters of a definition given to the condition check, and of a passage given to the verification
DEFINITION_CHARS, VERIFY_PASSAGE_CHARS = 1500, 1500
# The general question about a patient ("What are the guideline recommendations for this patient?"): the
# suggestions are the answer, so a separate direct answer is not shown
GENERAL_QUESTION_RE = re.compile(r"recommendations?\b.*\b(?:this|the) patient|next steps?|what should (?:i|we) do",
                                 re.IGNORECASE)
# Trial questions ("Which trials fit this patient?") get the trial mode: trials that may fit, each with what it
# tested and why it fits, after its enrolment criteria are checked against the letter.
TRIAL_QUESTION_RE = re.compile(r"\b(?:trials?|rcts?)\b|\bstud(?:y|ies)\b", re.IGNORECASE)
# Trials checked against the patient per question, passages per query when looking for them, and passages of
# each trial's own paper given to the checks (its enrolment criteria, its summary, the passage that matched)
MAX_TRIALS, TRIAL_HITS_PER_QUERY, TRIAL_PASSAGE_CANDIDATES = 6, 6, 15
TRIAL_SEARCH_CANDIDATES = 15  # vector candidates per trial query: MedCPT reranks each, so this sets the time
# Trial papers are written differently from guideline queries ("patients were randomly assigned..."), so trial
# mode also asks "randomized trial of patients with <item>" for the letter's items (measured on 3 letters: MedCPT
# scores went from about -15..0 to +5..+15, and 2 to 5 more trials were found). Up to this many items:
MAX_TRIAL_ITEM_QUERIES = 10
# Trials whose best passage scores below this are not checked (trial scores run lower than guideline scores)
TRIAL_MIN_SCORE = -3.0
TRIAL_CRITERIA_QUERY = "patients were eligible if inclusion criteria exclusion criteria enrolled"
TRIAL_SUMMARY_QUERY = "patients were randomly assigned compared with primary end point results conclusions"
# A study document counts as a trial (not a review or an old guideline filed as a study) when at least this many
# of its passages describe random assignment
TRIAL_MIN_RANDOM_PASSAGES = 2
_RANDOM_RE = re.compile(r"\brandom(?:ly assigned|ly allocated|ized|ised|ization|isation)\b", re.IGNORECASE)
_TRIAL_SOURCES = None  # filled on first use from the index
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
6. Lifestyle risk factors the letter mentions as current (alcohol use, smoking or vaping, physical inactivity,
   excess weight): merge them into one query about them in this patient's condition (e.g. "alcohol
   reduction smoking cessation physical activity atrial fibrillation heart failure").
With more topics than queries, merge related topics into one query rather than drop a symptom or a
medication question. Only topics that the question and the letter call for. No patient names or identifiers.

Also list the CHECKLIST: every item in the letter the answer has to address, as short phrases copied from the
letter: each cardiovascular problem or one that changes cardiac treatment ("problem"; e.g. diabetes, kidney
disease, sleep apnea; not unrelated history such as a hip replacement), each new or worsening symptom or exam
finding ("symptom"; e.g. a resting heart rate over 100 or under 50, low blood pressure), each abnormal result ("result"; the findings of one test as one item; only a value the letter calls
abnormal or one clearly outside the usual range, in the letter's own words - never add "low" or "high"), each current
medication with its dose ("medication") and each current lifestyle risk factor the letter mentions ("lifestyle";
e.g. drinks alcohol daily, smokes, sedentary; not "non-smoker"). Leave the checklist empty when there is no patient context.

Respond ONLY with JSON: {{"checklist": [{{"type": "problem", "text": "..."}}], "queries": ["...", "..."]}}"""


DEFAULT_CONDITIONS_PROMPT = """\
You check whether a patient meets the conditions of guideline recommendations. You only read; you do not advise.

PATIENT LETTER
{patient_context}

RECOMMENDATIONS (each with the definitions of the terms it uses, from the same guideline)
{recommendations}

For each recommendation, list every condition it states about the patient: population, diagnosis, severity,
rhythm, ejection fraction, risk category, laboratory threshold, current or previous treatment, absence of a
contraindication. Only what the patient must have or be, never the treatment or test the recommendation
proposes: for "Permanent pacing is indicated for symptoms directly attributable to sinus node dysfunction"
the one condition is "symptoms directly attributable to sinus node dysfunction", not "permanent pacing is
indicated". Use the definitions given to know what a term such as "very high risk" requires. For each
condition give its status:
- "met": the letter states it. Copy the exact words of the letter that show it into "evidence".
- "not_met": the letter states the opposite of this same condition (e.g. "LVEF 55%" against "LVEF 35% or
  less"). Copy the exact words of the letter into "evidence". Words about something else are not a reason.
- "unknown": the letter does not say (evidence ""). Never infer from what is usual, likely or typical.
A diagnosis the letter gives in other words is met: coronary artery disease, chronic coronary disease or
clinical ASCVD by any coronary stenosis or disease seen on angiography or CT (e.g. "moderate single vessel
disease"), a previous MI, PCI or CABG, whatever its severity and even without symptoms or ischemia on testing.
Name each condition as the recommendation states it, in a few words (e.g. "LVEF 40% or less", "eGFR above
30"), never a category name such as "risk category". Each evidence is the shortest exact quote that shows it.

Respond ONLY with JSON, one [condition, status, evidence] list per condition:
{{"recommendations": [{{"n": 1, "conditions": [["LVEF 40% or less", "met", "LVEF is 25%"], ["NYHA class II to IV", "unknown", ""]]}}]}}"""


DEFAULT_ANSWER_PROMPT = """\
You are a cardiology advisor helping a clinician decide the NEXT steps for a patient. Read the question, the
patient's letter and the evidence; your task and the reply format are at the end.

USER QUESTION
"{user_input}"

CHECKLIST (items of the letter to consider)
{checklist}

PATIENT CONTEXT (most recent letter from the selected patient's chart, or
"(no patient context)" when no patient is selected)
{patient_context}

EVIDENCE (each passage shows the year its document was published)
{context}

YOUR TASK
Use ONLY the evidence above and the letter. Accuracy comes before completeness: leave a point out rather than
state anything the evidence does not support. The letter's Assessment and Plan say what the clinician has
already decided; do not just confirm it. Find what it does not cover: recommendations the patient meets but
does not yet receive, drugs or doses to adjust or stop (including drugs whose indication no longer applies),
tests or monitoring to order, and the evaluation of new symptoms or abnormal findings. Go through every item
of the CHECKLIST.

RULES
- Every suggestion cites the guideline recommendation it comes from by its number; discussion, definition and
  study passages only as support. Prefer ELIGIBLE RECOMMENDATIONS; one under CONDITIONS NOT CONFIRMED only
  when the letter makes it likely to apply, and then "verify" says which conditions to confirm first.
- reason: one or two sentences - what the cited recommendation says and which facts of the letter make it
  apply; when a trial backs it, add its result in a few words and cite that passage too.
- verify: what to check before acting (a condition, dose, interaction, result, or a trial population that
  differs from the patient); empty if nothing.
- What the patient already receives or does is not a suggestion: put it in in_line.
- action is something to do for the patient (start, stop, change, order, refer, counsel). A condition to
  confirm is not an action: it goes in that suggestion's verify, or in missing_data.
- Before suggesting a drug or dose, read the letter's current dose and its allergies and intolerances: never
  suggest a dose the patient already takes, nor one the letter says caused a problem (e.g. a higher dose that
  worsened kidney function); never suggest what a recommendation reserves for symptoms or findings the letter
  says are absent.
- Copy every number (dose, threshold, target, interval) from the cited passage or the letter.
- A simple point score (CHA2DS2-VASc, HAS-BLED) may be computed from the letter, naming the items counted.
  Equation-based risk (PREVENT, pooled cohort equations, SCORE2): put it and its missing inputs in
  missing_data.
- When guidelines disagree, follow the most recent one.
- missing_data: facts the letter does not give that a recommendation needs (e.g. an LDL-C value, an aortic
  diameter), not recommendations.
- At most 8 suggestions, most important first, in your own words; never copy whole recommendations.
- direct_answer only for a narrower question (e.g. which trials fit this patient), with citations; leave it
  empty when the question asks for recommendations or next steps for the patient.

Respond ONLY with this JSON, no other text:
{{"direct_answer": "", "direct_answer_cites": [],
 "suggestions": [{{"action": "what to do", "addresses": "the item of the letter it addresses",
                   "reason": "why", "verify": "what to check first, or empty", "cites": [1]}}],
 "missing_data": ["fact needed, and for which recommendation"],
 "in_line": "one short line: what the current plan already does right"}}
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
- "fits_patient": false if
  - the letter shows the patient does not meet the cited recommendation's conditions, or another condition or
    medication in the letter makes it inappropriate;
  - the letter shows the patient already receives it, has had it or has it planned (the same drug or drug
    class, test or procedure; e.g. already on an SGLT2 inhibitor, an echo already planned);
  - the cited recommendation or trial is for a population the letter shows the patient is not in (e.g. a
    trial of LVEF 35% or less when the patient's LVEF is 55%).
  Otherwise true. Only what the letter states counts: a condition it does not give (a risk score, a lab not
  reported) never makes fits_patient false, above all when the statement says to confirm it first. A
  suggestion to evaluate, test or confirm something the letter leaves open fits the patient; a diagnosis the
  letter calls untreated has not had its treatment.
  For a trial (id T1, T2, ...), fits_patient is only whether the patient matches the trial's population;
  already receiving the trial's treatment does not make it false.
- "reason": a few words when either is false.

Respond ONLY with JSON: {{"results": [{{"id": "S1", "supported": true, "fits_patient": true, "reason": ""}}]}}"""


DEFAULT_TRIAL_CRITERIA_PROMPT = """\
You check whether a patient could have been enrolled in randomized trials. You only read; you do not advise.

PATIENT LETTER
{patient_context}

TRIALS (each with passages from its own paper)
{trials}

For each trial, list its main enrolment criteria exactly as its passages state them, each marked "inclusion"
(patients had to have it, e.g. "LVEF 35% or less") or "exclusion" (patients with it were left out, e.g. "acute
pulmonary edema"). Only criteria written in the passages; an empty list when they give none. For each, say
whether the letter shows the patient HAS it:
- "yes": the letter states the patient has it; a value inside the criterion's range counts (e.g. "NYHA 2" for
  "NYHA class II to IV", "LVEF 25%" for "LVEF 35% or less"). Copy the exact words of the letter into "evidence".
- "no": the letter states the patient does not have it (about this same thing, e.g. "LVEF 55%" against "LVEF
  35% or less"). Copy the exact words of the letter into "evidence". Words about something else are no reason.
- "unknown": the letter does not say (evidence ""). Never infer from what is usual, likely or typical.
A patient taking a drug has an indication for it: "indication for a statin" is "yes" when the letter lists a
statin (quote it).
Each criterion in a few words; each evidence the shortest exact quote that shows it.

Respond ONLY with JSON, one [criterion, inclusion or exclusion, yes / no / unknown, evidence] list per criterion:
{{"trials": [{{"n": 1, "criteria": [["LVEF 35% or less", "inclusion", "yes", "LVEF is 25%"], ["acute pulmonary edema", "exclusion", "unknown", ""]]}}]}}"""


DEFAULT_TRIAL_ANSWER_PROMPT = """\
You help a clinician see which randomized trials enrolled patients like this one. Read the question, the
patient's letter and the trials; your task and the reply format are at the end.

USER QUESTION
"{user_input}"

PATIENT CONTEXT
{patient_context}

TRIALS (each with its enrolment criteria checked against the letter, and passages from its own paper)
{trials}

YOUR TASK
For each trial above write:
- name: the trial's short name (e.g. "CASTLE-AF").
- what: one or two sentences from its passages - who was enrolled, what was compared, the main result.
- why_fit: the inclusion criteria (what the trial required, e.g. its disease and LVEF) the letter shows the
  patient meets, with the letter's facts; not the exclusions the patient happens not to have.
Use ONLY the passages and the letter; copy every number from them. Cite only that trial's passages, by their
numbers. List the trials most relevant to the patient first; leave a trial out only when its passages do not
say what it tested.

Respond ONLY with this JSON, no other text:
{{"trials": [{{"n": 1, "name": "", "what": "", "why_fit": "", "cites": [1]}}]}}
"n" is the number after TRIAL; "cites" are passage numbers in brackets from that same trial.
"""

DEFAULT_TRIAL_VERIFY_PROMPT = """\
You check statements about whether a patient matches randomized trials. You do not add anything.

PATIENT LETTER
{patient_context}

STATEMENTS (each with passages from the trial's own paper)
{statements}

For each statement give:
- For a trial said to fit (id T1, T2, ...):
  "supported": true only if what it says about the trial is in its passages (a faithful paraphrase is fine).
  "fits_patient": false if the letter shows the patient is outside the trial's enrolled population: a
  required criterion the letter shows is not the case (use the latest value: e.g. LVEF now 55% when the trial
  required 35% or less), or an exclusion the patient has (e.g. a trial of people without heart disease or
  without an indication for a statin, when the patient has heart failure or takes a statin). The patient
  already receiving the trial's treatment does not by itself matter.
- For a trial said not to fit (id X1, X2, ...): "supported": true only if the letter's words really show the
  patient does not meet that criterion; a value inside the criterion's range is not a reason (e.g. "NYHA 2"
  does not contradict "NYHA class II to IV"), nor are words about something else. "fits_patient": true.
- "reason": a few words when either is false.

Respond ONLY with JSON: {{"results": [{{"id": "T1", "supported": true, "fits_patient": true, "reason": ""}}]}}"""



def _same_text_key(p: dict) -> str:
    """The passage's words, lower case, without spaces or punctuation: the same passage in two copies of one
    guideline (the library has some) gets the same key."""
    return re.sub(r"[^a-z0-9]", "", (p.get("text") or "").lower())[:300]


def _definition_keys(definitions: list[dict]) -> list[tuple]:
    """What the condition check sees of the definitions: which passage, for which term and recommendations."""
    return [(d["id"], d["defines"], tuple(d["for_rec"])) for d in definitions]


def _keep(passages: list[dict]) -> list[dict]:
    return [p for p in passages if p.get("rerank_score", 0.0) >= MIN_RERANK_SCORE]


def _merge(groups: list[list[dict]], limit: int) -> list[dict]:
    """Round-robin over the per-query results (best first), without repeats (the same passage, or the same
    text from another copy of the guideline), up to `limit`."""
    out, seen, texts = [], set(), set()
    for rank in range(max((len(g) for g in groups), default=0)):
        for group in groups:
            if rank < len(group) and group[rank]["id"] not in seen:
                key = _same_text_key(group[rank])
                seen.add(group[rank]["id"])
                if key and key in texts:
                    continue
                texts.add(key)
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
        conn = wf_context.ai_conn
        if hasattr(conn, "temperature"):  # a copy: the connection other workflows use keeps its own setting
            conn = copy.copy(conn)
            conn.temperature = EVIDENCE_RAG_TEMPERATURE
        return conn.send_message((wf_context.prompts.get(key) or default).format(**fields))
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

    def _search(self, queries: list[str], coverage: list[str] | None = None) -> tuple[list[dict], list[dict], list[dict]]:
        """(guideline recommendations, guideline discussion, study passages) for the queries; the coverage
        queries look for recommendations only."""
        recs = self._search_recs(queries, coverage)
        return (recs, *self._search_other(queries))

    @staticmethod
    def _vectors(queries: list[str]) -> dict:
        """Each query's MedEmbed vector, encoded once (one at a time, so the vectors match a single encode)."""
        from chatbot.RAG.rag_models import get_local_search
        search = get_local_search()
        return {q: search.model.encode(q) for q in dict.fromkeys(queries)}

    def _search_recs(self, queries: list[str], coverage: list[str] | None = None,
                     vectors: dict | None = None) -> list[dict]:
        """Guideline recommendations for the queries and the coverage queries."""
        from chatbot.RAG.rag_models import get_local_search
        search = get_local_search()
        vectors = vectors or self._vectors([*queries, *(coverage or [])])
        recs = [_keep(retrieve_guideline_passages(search, q, top_k=REC_PER_QUERY, doc_type="guideline",
                                                  kinds=("recommendation",), candidates=REC_CANDIDATES,
                                                  per_source_cap=REC_PER_GUIDELINE, query_vector=vectors.get(q)))
                for q in [*queries, *(coverage or [])]]
        return _merge(recs, MAX_REC_PASSAGES)

    def _search_other(self, queries: list[str], vectors: dict | None = None) -> tuple[list[dict], list[dict]]:
        """(guideline discussion, study passages) for the queries."""
        from chatbot.RAG.rag_models import get_local_search
        search = get_local_search()
        vectors = vectors or self._vectors(queries)
        discussion, study = [], []
        for q in queries:
            discussion.append(_keep(retrieve_guideline_passages(search, q, top_k=DISCUSSION_PER_QUERY,
                                                                doc_type="guideline", kinds=("text",),
                                                                candidates=DISCUSSION_CANDIDATES,
                                                                query_vector=vectors.get(q))))
            study.append(_keep(retrieve_guideline_passages(search, q, top_k=STUDY_PER_QUERY, doc_type="study",
                                                           candidates=STUDY_CANDIDATES, query_vector=vectors.get(q))))
        return _merge(discussion, MAX_DISCUSSION_PASSAGES), _merge(study, MAX_STUDY_PASSAGES)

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
        batches = [list(range(i, min(i + CONDITION_BATCH, len(blocks)))) for i in range(0, len(blocks), CONDITION_BATCH)]

        def check(batch):
            reply = _ask(context, "evidence_rag_conditions", DEFAULT_CONDITIONS_PROMPT, "condition check",
                         patient_context=patient_context, recommendations="\n\n".join(blocks[i] for i in batch))
            data = checks.parse_json(reply)
            if data is None:
                _log_unreadable(f"condition check [{batch[0] + 1}-{batch[-1] + 1}]", reply)
            return (data or {}).get("recommendations") or []

        with ThreadPoolExecutor(max_workers=len(batches)) as pool:  # the calls run at the same time
            found = [r for part in pool.map(check, batches) for r in part]
        return checks.rec_statuses(json.dumps({"recommendations": found}), numbers, patient_context)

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

    @staticmethod
    def _trial_sources() -> set[str]:
        """Study documents that are trials: enough of their passages describe random assignment."""
        global _TRIAL_SOURCES
        if _TRIAL_SOURCES is None:
            from chatbot.RAG.guideline_search import _index
            counts = {}
            for c in _index().chunks:
                if c.get("doc_type") == "study" and _RANDOM_RE.search(c.get("text") or ""):
                    counts[c["source"]] = counts.get(c["source"], 0) + 1
            _TRIAL_SOURCES = {s for s, k in counts.items() if k >= TRIAL_MIN_RANDOM_PASSAGES}
        return _TRIAL_SOURCES

    def _find_trials(self, queries: list[str]) -> list[dict]:
        """[{"source", "passages": [passage dicts]}] for up to MAX_TRIALS trials, best match first: the passages
        that matched the queries, plus each trial's enrolment criteria and summary from its own paper."""
        from chatbot.RAG.rag_models import get_local_search
        search, trials = get_local_search(), self._trial_sources()
        best = {}
        for q in queries:
            for h in retrieve_guideline_passages(search, q, top_k=TRIAL_HITS_PER_QUERY, doc_type="study",
                                                 candidates=TRIAL_SEARCH_CANDIDATES, per_source_cap=1):
                if h["source"] in trials and h.get("rerank_score", 0.0) >= TRIAL_MIN_SCORE:
                    if h["rerank_score"] > best.get(h["source"], {}).get("rerank_score", float("-inf")):
                        best[h["source"]] = h
        ranked = sorted(best.values(), key=lambda h: h["rerank_score"], reverse=True)[:MAX_TRIALS]
        out = []
        for hit in ranked:
            found = {hit["id"]: hit}
            for q, k in ((TRIAL_CRITERIA_QUERY, 2), (TRIAL_SUMMARY_QUERY, 1)):
                for h in retrieve_guideline_passages(search, q, top_k=k, source=hit["source"], doc_type="study",
                                                     candidates=TRIAL_PASSAGE_CANDIDATES, per_source_cap=k):
                    if h["source"] == hit["source"]:
                        found.setdefault(h["id"], h)
            out.append({"source": hit["source"], "passages": list(found.values())})
        return out

    def _run_trials(self, question: str, patient_context: str, queries: list[str], context: WorkflowContext,
                    times: dict, lap) -> WorkflowResult:
        """Trial mode: trials that may fit, their enrolment criteria checked against the letter (as for
        recommendations: a quote the letter really contains), then what each tested and why it fits."""
        found = self._find_trials(queries)
        lap("trial search (local models)")
        if not found:
            return WorkflowResult(response="### Trials that may fit this patient\nNo trial in the library matched "
                                           "this question.", sources=[], metadata={"queries": queries})
        passages, candidates, blocks = {}, {}, []
        for n, trial in enumerate(found, 1):
            nums = []
            for p in trial["passages"]:
                passages[len(passages) + 1] = p
                nums.append(len(passages))
            candidates[n] = {"source": trial["source"], "passages": nums}
            year = trial["passages"][0].get("year") or "year ?"
            blocks.append(f"TRIAL {n}: {trial['source']} ({year})\n" + "\n".join(
                f"  [{m}] {' '.join(passages[m]['text'].split())[:VERIFY_PASSAGE_CHARS]}" for m in nums))

        # enrolment criteria against the letter, CONDITION_BATCH trials per call, the calls at the same time
        numbers = list(candidates)
        if patient_context:
            batches = [numbers[i:i + 3] for i in range(0, len(numbers), 3)]

            def check(batch):
                reply = _ask(context, "evidence_rag_trial_criteria", DEFAULT_TRIAL_CRITERIA_PROMPT, "trial criteria",
                             patient_context=patient_context, trials="\n\n".join(blocks[n - 1] for n in batch))
                data = checks.parse_json(reply)
                if data is None:
                    _log_unreadable(f"trial criteria {batch}", reply)
                return [{"n": x.get("n"), "conditions": checks.criteria_as_conditions(x.get("criteria") or [])}
                        for x in (data or {}).get("trials") or [] if isinstance(x, dict)]

            with ThreadPoolExecutor(max_workers=len(batches)) as pool:
                rows = [r for part in pool.map(check, batches) for r in part]
            statuses = checks.rec_statuses(json.dumps({"recommendations": rows}), numbers, patient_context)
        else:
            statuses = {n: {"status": checks.UNKNOWN, "conditions": []} for n in numbers}
        lap("trial criteria (LLM)")

        not_fit = []
        for n in numbers:
            if statuses[n]["status"] == checks.EXCLUDED:
                c = next(c for c in statuses[n]["conditions"] if c["status"] == "not_met")
                not_fit.append({"name": candidates[n]["source"], "source": candidates[n]["source"],
                                "cites": candidates[n]["passages"], "condition": c["condition"],
                                "evidence": c["evidence"],
                                "reason": f'{c["condition"]} - the letter says "{c["evidence"]}"'})
        # "may fit" needs at least one enrolment criterion the letter confirms; with none, nothing ties it to the patient
        open_trials = [n for n in numbers if statuses[n]["status"] != checks.EXCLUDED
                       and (not patient_context or any(c["status"] == "met" for c in statuses[n]["conditions"]))]
        unconfirmed = {n: [c["condition"] for c in statuses[n]["conditions"] if c["status"] != "met"]
                       or ["enrolment criteria not found in the library text"] for n in open_trials
                       if statuses[n]["status"] == checks.UNKNOWN}
        trial_text = []
        for k, n in enumerate(open_trials, 1):  # numbered 1..k in the answer prompt, mapped back after
            crit = "; ".join(f'{c["condition"]}: {c["status"]}' for c in statuses[n]["conditions"]) or "not found"
            block = blocks[n - 1].replace(f"TRIAL {n}:", f"TRIAL {k}:", 1)
            trial_text.append(block.replace("\n", f"\n  Enrolment criteria vs the letter: {crit}\n", 1))

        trials, removed, undecided = [], [], []
        if open_trials:
            fields = dict(user_input=question, patient_context=patient_context or "(no patient context)",
                          trials="\n\n".join(trial_text))
            reply = _ask(context, "evidence_rag_trial_answer", DEFAULT_TRIAL_ANSWER_PROMPT, "trial answer", **fields)
            parsed = checks.parse_trials(reply)
            if parsed is None:
                _log_unreadable("trial answer", reply)
                reply = _ask(context, "evidence_rag_trial_answer", DEFAULT_TRIAL_ANSWER_PROMPT, "trial answer",
                             **fields)
                parsed = checks.parse_trials(reply)
            if parsed is None:
                _log_unreadable("trial answer (retry)", reply)
                return WorkflowResult(response="No verified answer could be produced (the model's reply could not "
                                               "be read). Please ask again.", sources=[], metadata={"queries": queries})
            lap("trial answer (LLM)")
            open_candidates = {k: candidates[n] for k, n in enumerate(open_trials, 1)}
            unconfirmed = {k: unconfirmed[n] for k, n in enumerate(open_trials, 1) if n in unconfirmed}
            trials, removed = checks.check_trials(parsed, open_candidates, passages, patient_context, unconfirmed)
        # one verification call: each kept trial (T1..) and each "not a fit" reason (X1..)
        statements = checks.trial_statements(trials) + [
            {"id": f"X{i}", "text": f"Trial {x['source']} does not fit: it requires {x['condition']}, and the letter "
                                    f'says "{x["evidence"]}".', "cites": x["cites"]} for i, x in enumerate(not_fit, 1)]
        if statements and patient_context:
            blocks_v = []
            for s in statements:
                cited = "\n".join(f"  [{c}] {passages[c]['source']}: {passages[c]['text'][:VERIFY_PASSAGE_CHARS]}"
                                  for c in s["cites"] if c in passages)
                blocks_v.append(f"{s['id']}: {s['text']}\nCited passages:\n{cited}")
            reply = _ask(context, "evidence_rag_trial_verify", DEFAULT_TRIAL_VERIFY_PROMPT, "verification",
                         patient_context=patient_context, statements="\n\n".join(blocks_v))
            trials, not_verified = checks.apply_trial_verification(trials, reply)
            removed += not_verified
            verdicts = {str(r.get("id", "")).upper(): r for r in (checks.parse_json(reply) or {}).get("results") or []
                        if isinstance(r, dict)}
            kept_not_fit = []
            for i, x in enumerate(not_fit, 1):  # a reason the check does not confirm: left for the doctor to decide
                v = verdicts.get(f"X{i}")
                if v and v.get("supported") is True:
                    kept_not_fit.append(x)
                else:
                    undecided.append(x)
                    removed.append(f"not-a-fit reason for {x['source'][:40]}: {(v or {}).get('reason') or 'not verified'}")
            not_fit = kept_not_fit
        lap("verification (LLM)")
        if LOG_RETRIEVAL:
            print(f"[Evidence Rag] trial mode, queries: {queries}")
            for n in numbers:
                print(f"[Evidence Rag]   trial {n}: {candidates[n]['source'][:70]}  {statuses[n]['status']}")
            for r in removed:
                print(f"[Evidence Rag]   removed {r}")
            print(f"[Evidence Rag] seconds per step: {times} - total {round(sum(times.values()), 1)}")
        resp, sources = checks.render_trials(trials, passages, undecided)
        return WorkflowResult(response=resp, sources=sources,
                              metadata={"queries": queries, "mode": "trials", "removed": removed,
                                        "trials": [candidates[n]["source"] for n in numbers]})

    def run(self, user_input: str, context: WorkflowContext) -> WorkflowResult:
        if not user_input.strip():
            return WorkflowResult(response="")

        times, t0 = {}, time.perf_counter()

        def lap(step):
            nonlocal t0
            times[step] = round(time.perf_counter() - t0, 1)
            t0 = time.perf_counter()

        resolved_input = self._resolve_query(user_input, context)
        patient_context = self._patient_context(context)
        lap("letter")
        checklist, queries = self._plan(resolved_input, patient_context, context)
        lap("plan (LLM)")
        if TRIAL_QUESTION_RE.search(resolved_input):
            order = ["problem", "symptom", "result", "medication"]  # lifestyle items are not what trials enrol by
            items = sorted((c for c in checklist if c["type"] in order), key=lambda c: order.index(c["type"]))
            trial_queries = [f"randomized trial of patients with {c['text']}" for c in items[:MAX_TRIAL_ITEM_QUERIES]]
            return self._run_trials(resolved_input, patient_context, trial_queries + queries[:TRIAL_PLAN_QUERIES], context, times,
                                    lap)

        coverage = checks.coverage_queries(checks.uncovered_items(checklist, queries), checklist,
                                           MAX_COVERAGE_QUERIES)
        if coverage and LOG_RETRIEVAL:
            print(f"[Evidence Rag] coverage queries: {coverage}")
        # The condition check (LLM) only needs the recommendations, so it runs while the discussion and study
        # passages are searched (local models). Its definitions are then checked against the ones found with
        # every passage known; if they differ, the condition check is run again, so the result is the same as
        # running the steps one after another.
        try:
            vectors = self._vectors([*queries, *coverage])
            recs = self._search_recs(queries, coverage, vectors)
            lap("search recommendations (local models)")
            early_definitions = self._definitions(recs, recs)
            with ThreadPoolExecutor(max_workers=1) as pool:
                early = pool.submit(self._conditions, recs, early_definitions, patient_context, context)
                discussion, study = self._search_other(queries, vectors)
                lap("search discussion and studies (local models, during the condition check)")
                definitions = self._definitions(recs, recs + discussion + study)
                statuses = early.result()
        except FileNotFoundError as e:
            return WorkflowResult(response=(
                f"The guideline / RCT index is not built yet ({e}). From src/FreeScribe.client run: "
                "python -m chatbot.RAG.ingest_guidelines (it reads the PDFs in chatbot/evidence)"))
        if _definition_keys(definitions) != _definition_keys(early_definitions):
            statuses = self._conditions(recs, definitions, patient_context, context)
            if LOG_RETRIEVAL:
                print("[Evidence Rag] definitions changed once discussion/studies were known; condition check rerun")
        lap("condition check (LLM, rest of the wait)")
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
        lap("prepare")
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
        if patient_context and GENERAL_QUESTION_RE.search(resolved_input):
            answer["direct_answer"] = {"text": "", "cites": []}
        answer, removed = checks.check_answer(answer, passages, eligible, patient_context, unconfirmed)
        lap("answer (LLM)")
        answer, not_verified = self._verify(answer, passages, patient_context, context)
        removed += not_verified
        lap("verification (LLM)")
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
        lap("summary (LLM)")
        if LOG_RETRIEVAL:
            print(f"[Evidence Rag] seconds per step: {times} - total {round(sum(times.values()), 1)}")
        return WorkflowResult(response=resp, sources=sources, metadata=metadata)
