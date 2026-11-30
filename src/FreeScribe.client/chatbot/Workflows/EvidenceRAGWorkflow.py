"""
EvidenceRAGWorkflow: evidence_search with the semantic guideline / RCT index instead of the BM25 agent.

Same as EvidenceWorkflow: the selected patient's latest letter as patient context, the same
evidence_followup answer prompt (rules and format) and the same 255-character summary, only the
retrieval differs.

"""

import json
import logging
import re

from chatbot.RAG.guideline_search import format_passages, retrieve_guideline_passages
from chatbot.Workflows.EvidenceWorkflow import DEFAULT_EVIDENCE_FOLLOWUP, EvidenceWorkflow
from chatbot.Workflows.Workflow import WorkflowContext, WorkflowResult, workflow

MAX_QUERIES = 4
GUIDELINE_PER_QUERY, STUDY_PER_QUERY = 4, 2
MAX_GUIDELINE_PASSAGES, MAX_STUDY_PASSAGES = 12, 6
# From guidelines only the recommendation rows (with their COR/LOE or Class/Level), not discussion or
# summary-table text. A guideline whose recommendation tables were not extracted gives nothing here.
GUIDELINE_KINDS = ("recommendation",)

DEFAULT_QUERY_PROMPT = """\
You write search queries for a library of cardiology guidelines (ACC/AHA, ESC) and randomized
controlled trial papers.

USER QUESTION
"{user_input}"

PATIENT CONTEXT (most recent letter from the selected patient's chart, or "(no patient context)")
{patient_context}

Write 1 to {max_queries} short search queries (5 to 15 words each) that would find the guideline
recommendations and trials needed to answer the question for this patient. One clinical topic per query
(for example lipid lowering, blood pressure, antithrombotic therapy, diabetes, heart failure, rhythm),
in guideline wording, naming the patient's main cardiac condition (e.g. "LDL-C goal chronic coronary
disease after myocardial infarction"). Add another condition only when it changes that topic's
recommendation (e.g. diabetes for glucose-lowering drugs). Only topics that the question and the
patient's problems call for. No patient names or identifiers.

Respond ONLY with JSON: {{"queries": ["...", "..."]}}"""


def _parse_queries(text: str) -> list[str]:
    """The LLM's queries; [] when its reply is not the expected JSON."""
    cleaned = (text or "").replace("```json", "").replace("```", "").strip()
    match = re.search(r"\{.*\}", cleaned, re.DOTALL)
    try:
        queries = json.loads(match.group(0) if match else cleaned).get("queries") or []
    except (ValueError, AttributeError):
        return []
    out = []
    for q in queries:
        q = " ".join(str(q).split())
        if q and q.lower() not in {o.lower() for o in out}:
            out.append(q)
    return out[:MAX_QUERIES]


def _merge(groups: list[list[dict]], limit: int) -> list[dict]:
    """Round-robin over the per-query results (best first), without repeats, up to `limit`."""
    out, seen = [], set()
    for rank in range(max((len(g) for g in groups), default=0)):
        for group in groups:
            if rank < len(group) and group[rank]["id"] not in seen:
                seen.add(group[rank]["id"])
                out.append(group[rank])
    return out[:limit]


@workflow(
    name="evidence_rag",
    description=(
        "Experimental copy of evidence_search for side-by-side testing. NEVER choose this "
        "workflow; it is only used when the user picks it by hand."
    ),
    keywords=[],
)
class EvidenceRAGWorkflow(EvidenceWorkflow):
    def _queries(self, question: str, patient_context: str, context: WorkflowContext) -> list[str]:
        prompt = (context.prompts.get("evidence_rag_queries") or DEFAULT_QUERY_PROMPT).format(
            user_input=question,
            patient_context=patient_context or "(no patient context)",
            max_queries=MAX_QUERIES,
        )
        try:
            queries = _parse_queries(context.ai_conn.send_message(prompt))
        except Exception as e:
            logging.getLogger(__name__).warning("Evidence RAG query writing failed: %s", e)
            queries = []
        return queries or [question]

    def _search(self, queries: list[str]) -> tuple[list[dict], list[dict]]:
        """(guideline passages, study passages) for the queries."""
        from chatbot.RAG.rag_models import get_local_search
        search = get_local_search()
        guideline, study = [], []
        for q in queries:
            guideline.append(retrieve_guideline_passages(search, q, top_k=GUIDELINE_PER_QUERY, doc_type="guideline",
                                                         kinds=GUIDELINE_KINDS))
            study.append(retrieve_guideline_passages(search, q, top_k=STUDY_PER_QUERY, doc_type="study"))
        return _merge(guideline, MAX_GUIDELINE_PASSAGES), _merge(study, MAX_STUDY_PASSAGES)

    @staticmethod
    def _evidence_text(queries: list[str], guideline: list[dict], study: list[dict]) -> str:
        """The retrieved passages, numbered once across both sections so [n] citations are unique."""
        return "\n\n".join([
            "SEARCH QUERIES: " + "; ".join(queries),
            "GUIDELINE RECOMMENDATIONS\n"
            + (format_passages(guideline) if guideline else "(none found)"),
            "TRIAL (RCT) EVIDENCE\n"
            + (format_passages(study, start=len(guideline) + 1) if study
               else "(none found: no trial papers in the index match)"),
        ])

    def run(self, user_input: str, context: WorkflowContext) -> WorkflowResult:
        if not user_input.strip():
            return WorkflowResult(response="")

        resolved_input = self._resolve_query(user_input, context)
        patient_context = self._patient_context(context)
        queries = self._queries(resolved_input, patient_context, context)

        try:
            guideline, study = self._search(queries)
        except FileNotFoundError as e:
            return WorkflowResult(response=(
                f"The guideline / RCT index is not built yet ({e}). From src/FreeScribe.client run: "
                "python -m chatbot.RAG.ingest_guidelines (it reads the PDFs in chatbot/evidence)"))
        evidence_text = self._evidence_text(queries, guideline, study)

        if context.conversation_history and context.memory_needed:
            history = "\n".join(context.conversation_history)
            convo_history = f"Conversation History:\n{history}\n\nQuestion: {resolved_input}"
        else:
            convo_history = resolved_input

        followup_prompt = (context.prompts.get("evidence_followup") or DEFAULT_EVIDENCE_FOLLOWUP).format(
            user_input=convo_history,
            patient_context=patient_context or "(no patient context)",
            context=evidence_text,
        )
        resp = context.ai_conn.send_message(followup_prompt)

        metadata_context = evidence_text[:8000]
        if patient_context:
            metadata_context = f"PATIENT CONTEXT:\n{patient_context[:2000]}\n\nEVIDENCE:\n{evidence_text[:6000]}"
        metadata = {"queries": queries, "context": metadata_context,
                    "passages": {"guideline": len(guideline), "study": len(study)}}
        summary = self._summary(resp, context)
        if summary:
            metadata["evidence_summary"] = summary
            metadata["evidence_demo_no"] = str(context.curr_demo or "").strip() or None
        return WorkflowResult(response=resp, sources=[], metadata=metadata)
