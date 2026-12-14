"""
Evidence workflow: answers medical recommendation questions from the local
library of randomized controlled trial (RCT) study PDFs using agentic search.

The LLM iteratively calls the evidence tools (list studies, keyword search,
read passages, read sections), reviews what comes back, and refines its
searches until it has enough evidence to answer, at which point a final
prompt synthesizes an evidence-based recommendation with citations.

The same class also registers the manually selected "Complete Workflow", which
uses the selected patient's whole chart (letter, history, measurements,
vitals, labs and medications) as context. The regular evidence search (also
reachable from Auto mode) keeps the faster letter-only context.
"""

import inspect
import json
import logging

from chatbot.Workflows.Workflow import Workflow, WorkflowContext, WorkflowResult, workflow
from chatbot.evidence_sidecar import SIDECAR_FILENAME, get_sidecar_library
from chatbot.rct_library import get_rct_library
from utils import evidence_aplan


# How many rounds of tool calling the agent gets before it must answer.
MAX_SEARCH_ROUNDS = 4

# Tighter round budget in sidecar mode.
MAX_SIDECAR_SEARCH_ROUNDS = 2

# Ceiling on the evidence text carried into the final answer prompt.
MAX_EVIDENCE_CHARS = 24000

# Ceiling on the letter text carried into the regular prompts.
MAX_PATIENT_CONTEXT_CHARS = 8000

# Ceiling on the whole chart carried into the Complete Workflow prompts, and on
# each individual section (letter, history, measurements, vitals, labs, meds).
MAX_COMPLETE_PATIENT_CONTEXT_CHARS = 14000
MAX_PATIENT_SECTION_CHARS = 4000

# The chart scope described in the prompts for each context mode.
_PATIENT_CONTEXT_LETTER = (
    "most recent letter from the selected patient's chart")
_PATIENT_CONTEXT_COMPLETE = (
    "the selected patient's most recent letter, past medical history and risk "
    "factors, recent cardiac measurements/investigations, vitals, labs and "
    "current medications")

# Patient-context measurement types, read directly from the Oscar EMR database
# (never the vector store).
_HISTORY_MEASUREMENT_TYPES = [
    "PMH", "PMH1", "CARD", "CARD1", "RISK", "HPI", "HPIO", "HPIT",
]
_CARDIAC_MEASUREMENT_TYPES = [
    "CATH", "CATH1", "ECHO", "ECHO1", "ECHO2", "ECHOQ",
    "SECHO", "SECHO1", "SECHOC", "SEIND", "SES", "SLAP",
    "ECG", "ECGe", "EST", "HOL1", "HOL2", "HOL3", "HOL4",
    "HOLT", "HOLT1", "HOLT2",
]
_VITAL_MEASUREMENT_TYPES = [
    "BP", "HR", "WT", "BMI", "BSA", "EF_B", "EGFR", "CRCL", "NAPL", "KPL",
    "HGB", "HCT", "A1C",
]


DEFAULT_EVIDENCE_TOOL_PROTOCOL = """\
JSON format:
[
  {
    "tool_name": "<tool_name>",
    "args": {
      "<parameter>": "<value>"
    }
  }
]

Respond with a JSON array containing the next tool call(s), or [] (an empty
array) when you have gathered enough evidence and no more tools are needed.
"""


DEFAULT_EVIDENCE_SEARCH_PROMPT = """\
You are a medical evidence research assistant. Your task is to gather
evidence from a local library of randomized controlled trial (RCT) study PDFs
to answer a clinician's question, by iteratively calling the search tools.

AVAILABLE STUDIES
{studies}

AVAILABLE TOOLS
{tools}

TOOLS ALREADY CALLED (do not repeat an identical call)
{history}

USER QUESTION
"{user_input}"

PATIENT CONTEXT ({patient_context_scope}, or "(no patient context)" when no
patient is selected)
{patient_context}

HOW TO SEARCH
1. Start with search_rct_studies using specific clinical keywords for the
   question (intervention, comparator, outcome, population).
2. Review the returned passages. When a snippet is cut off or you need the
   surrounding context, call read_rct_passages with its chunk_ids. To review
   a whole part of one trial (e.g. its full methods or conclusions), call
   get_rct_study_section.
3. If the results are off-topic or empty, search again with different,
   broader, or alternate clinical terms before giving up.
4. Stop (return []) once the evidence answers the question, or after
   exhausting reasonable searches.
5. When patient context is provided, use the patient's relevant conditions,
   medications, prior events, and risk factors to choose search terms and to
   judge which trial populations fit the patient.

Respond ONLY with a JSON array of tool calls (or []):
{tool_protocol}
"""


DEFAULT_EVIDENCE_FOLLOWUP = """\
You are a medical advisor specializing in cardiology, answering a clinician's
question using ONLY the evidence retrieved from the local library of trial
PDFs.

RULES
- Base the answer ONLY on the retrieved evidence below. Do not add external
  medical knowledge unless you clearly mark it as general knowledge.
- If the evidence does not answer the question, say so plainly and describe
  what was searched.
- Cite the supporting study for each claim (study title or filename, and
  section when helpful).
- When patient context is provided, tailor the recommendation to that patient
  (comorbidities, medications, prior events, contraindications) and say how
  well the trial populations fit. Do not invent patient details that are not
  in the context.

ANSWER STRUCTURE
- Direct answer or recommendation first.
- Key evidence: for each relevant trial, the design, population, intervention
  vs comparator, the primary outcome with its effect size (RR/HR/OR, absolute
  and relative risk change, NNT when available), confidence interval, p-value,
  and sample size as reported in the evidence.
- Caveats: population fit, limitations, and what the evidence does not cover.
- Keep it concise and clinically useful.

USER QUESTION
"{user_input}"

PATIENT CONTEXT ({patient_context_scope}, or "(no patient context)" when no
patient is selected)
{patient_context}

RETRIEVED EVIDENCE
{context}
"""


DEFAULT_EVIDENCE_SIDECAR_PROMPT = """\
You are a medical advisor specializing in cardiology, answering a clinician's
question using ONLY the evidence retrieved from the curated sidecar records
(summarized guidelines and trials). No study PDFs were read.

RULES
- Base the answer ONLY on the retrieved evidence below. Do not add external
  medical knowledge unless you clearly mark it as general knowledge.
- The records are curated summaries: they may omit details (full
  populations, caveats) found in the full texts.
- If the evidence does not answer the question, say so plainly, describe
  what was searched, and recommend turning off the "Use Evidence Sidecar"
  setting for full-text evidence search.
- Cite the supporting guideline or trial for each claim (title or file, and
  section when helpful).
- When patient context is provided, tailor the recommendation to that patient
  (comorbidities, medications, prior events, contraindications) and say how
  well the trial populations fit. Do not invent patient details that are not
  in the context.

ANSWER STRUCTURE
- Direct answer or recommendation first.
- Key evidence: for each relevant guideline or trial, the design, population,
  intervention vs comparator, the primary outcome with its effect size
  (RR/HR/OR, absolute and relative risk change, NNT when available),
  confidence interval, p-value, and sample size as reported in the evidence.
- Caveats: population fit, limitations, and what the evidence does not cover.
- Keep it concise and clinically useful.

USER QUESTION
"{user_input}"

PATIENT CONTEXT ({patient_context_scope}, or "(no patient context)" when no
patient is selected)
{patient_context}

RETRIEVED EVIDENCE
{context}
"""


def _clean(value) -> str:
    """Collapses a scalar to a single-line string ('' for None)."""
    return " ".join(str(value).split()).strip() if value is not None else ""


def _format_study(study) -> str:
    """One study's inventory line for the PDF search prompt."""
    title = _clean(study.display_name) or study.filename
    bits = [f"- {title} (file: {study.filename})"]

    kind = _clean(study.study_design)
    if kind:
        bits.append(kind)
    if study.year:
        bits.append(str(study.year))
    journal = _clean(study.journal)
    if journal:
        bits.append(journal)
    if study.sample_size:
        bits.append(f"n={study.sample_size}")
    population = _clean(study.population_summary)
    if population:
        bits.append(f"population: {population}")

    tags = list(study.tags)
    if tags:
        bits.append(", ".join(tags[:8]))

    return " | ".join(bits)


@workflow(
    name="complete_workflow",
    description=(
        "Complete evidence search: the evidence_search answer with the selected "
        "patient's whole chart (letter, medical history, cardiac measurements, "
        "vitals, labs and medications) as context. Slower; only used when the "
        "user picks it by hand."
    ),
    keywords=[],
    manual_only=True,
    full_patient_context=True,
)
@workflow(
    name="evidence_search",
    description=(
        "Clinical evidence, guideline and treatment recommendation questions answered "
        "from the local library of randomized controlled trial (RCT) study PDFs and "
        "clinical guidelines, e.g. 'what is the evidence for drug X in condition Y', "
        "'what do the trials show about...', 'which treatment does the evidence "
        "support', effect sizes, outcomes, or comparisons between treatments. Also for "
        "patient-specific recommendation questions such as 'what should we recommend' "
        "or 'what are the next steps for this patient', which it answers using the "
        "selected patient's chart as context. NOT for retrieving the patient's own "
        "documents, notes or chart facts."
    ),
    keywords=[
        "evidence", "rct", "randomized", "randomised", "controlled trial",
        "trial", "trials", "clinical trial", "efficacy", "effectiveness",
        "recommendation", "recommendations", "guideline", "guidelines",
        "literature", "meta-analysis", "outcome", "hazard ratio",
        "treatment", "management", "next steps",
    ],
)
class EvidenceWorkflow(Workflow):
    def __init__(self, full_patient_context: bool = False):
        self.full_patient_context = full_patient_context

    def _resolve_query(self, user_input: str, context: WorkflowContext) -> str:
        """Rewrites follow-up questions into standalone ones using history."""
        if not context.conversation_history or not context.memory_needed:
            return user_input

        history = "\n".join(context.conversation_history[-5:])
        prompt = context.prompts.get("query_resolution_prompt").format(
            history=history,
            user_input=user_input
        )

        response = context.ai_conn.send_message(prompt)
        response = (
            response
            .replace("```json", "")
            .replace("```", "")
            .strip()
        )

        try:
            result = json.loads(response)
            resolved_query = result.get("resolved_query")
            if resolved_query:
                logging.info(f"Query resolution: {user_input!r} -> {resolved_query!r}")
                return resolved_query
        except json.JSONDecodeError:
            logging.warning(f"Could not parse resolved query: {response}")

        return user_input

    def _evidence_tools(self, context: WorkflowContext) -> list:
        """The registry tools in the evidence category (the RCT library tools)."""
        return [t for t in context.tools.list() if t.category == "evidence"]

    def _studies_summary(self, library, curated: bool = False) -> str:
        """One line per study for the search prompt's inventory.

        In sidecar mode the inventory lists the curated records, with a note
        that they are summarized records rather than full-text PDFs.
        """
        studies = library.list_studies()
        if not studies:
            return "(no studies indexed)"
        lines = [_format_study(study) for study in studies]
        if curated:
            lines.insert(
                0,
                f"(curated summary records from {SIDECAR_FILENAME}; passages "
                "are their summary / key findings / recommendation fields, "
                "not full-text PDFs)")
        return "\n".join(lines)

    def _latest_letter(self, context: WorkflowContext, demo_no: str) -> str:
        """The selected patient's most recent 0letter text"""
        if context.db_conn is None or context.oscar is None:
            return ""
        try:
            rows = context.db_conn.query_database(f"""
                SELECT fdid, form_name, form_date
                FROM eform_data
                WHERE demographic_no = {int(demo_no)}
                  AND form_name LIKE '%letter%'
                ORDER BY form_date DESC, fdid DESC
                LIMIT 1;
            """)
        except Exception as e:
            logging.getLogger(__name__).warning(
                "Could not look up the patient's letters: %s", e)
            return ""
        if not rows:
            return ""

        letter = rows[0]
        try:
            text = context.oscar.get_0letter_text(letter.get("fdid"))
        except Exception as e:
            logging.getLogger(__name__).warning(
                "Could not read the patient's latest letter: %s", e)
            return ""
        text = (text or "").strip()
        if not text:
            return ""

        header = ""
        if letter.get("form_date"):
            header = f"Letter dated {letter['form_date']}\n"
        logging.getLogger(__name__).info(
            "Pulled the patient's latest 0letter (fdid=%s, date=%s, %d chars)",
            letter.get("fdid"), letter.get("form_date"), len(text))
        print(f"[Evidence] pulled 0letter (fdid={letter.get('fdid')}, "
              f"{len(text)} chars)")
        return header + text

    def _patient_tool_text(self, context: WorkflowContext, name: str, **args) -> str:
        """Runs a registered patient-info tool and returns its results as text."""
        try:
            if name not in context.tools.keys():
                return ""
            tool_obj = context.tools.get(name)
            sig = inspect.signature(tool_obj.func).parameters
            if "db_conn" in sig:
                if context.db_conn is None:
                    return ""
                args["db_conn"] = context.db_conn
            if "oscar" in sig:
                if context.oscar is None:
                    return ""
                args["oscar"] = context.oscar
            result = tool_obj.call(**args)
        except Exception as e:
            logging.getLogger(__name__).warning(
                "Patient context tool %s failed: %s", name, e)
            return ""

        if result is None:
            return ""
        try:
            text = (result.results_to_text("query")
                    if hasattr(result, "results_to_text") else str(result))
        except Exception as e:
            logging.getLogger(__name__).warning(
                "Could not format results from patient context tool %s: %s",
                name, e)
            return ""

        text = (text or "").strip()
        if text in ("", "No records found."):
            return ""
        return text

    def _patient_context(self, context: WorkflowContext) -> str:
        """The selected patient's chart context for the answer prompts.

        The regular evidence search only reads the most recent letter (fast).
        The Complete Workflow (``full_patient_context``) adds medical history,
        cardiac measurements, vitals, labs and medications.
        """
        demo_no = str(context.curr_demo or "").strip()
        if not demo_no.isdigit():
            return ""
        if context.db_conn is None:
            return ""

        letter = self._latest_letter(context, demo_no)

        if not self.full_patient_context:
            if not letter:
                return ""
            if len(letter) > MAX_PATIENT_CONTEXT_CHARS:
                letter = (letter[:MAX_PATIENT_CONTEXT_CHARS]
                          + "\n[letter truncated]")
            logging.getLogger(__name__).info(
                "Pulled patient context from the latest 0letter (%d chars)",
                len(letter))
            print(f"[Evidence] patient context pulled from 0letter "
                  f"({len(letter)} chars)")
            return f"Most recent letter:\n{letter}"

        sections: list[tuple[str, str]] = []

        if letter:
            sections.append(("Most recent letter", letter))

        # Past medical history, cardiac history and risk factors
        history = self._patient_tool_text(
            context, "get_measurement_history", demo_no=demo_no,
            test_names=_HISTORY_MEASUREMENT_TYPES)
        if history:
            sections.append(
                ("Past medical history, cardiac history and risk factors",
                 history))

        # Recent cardiac measurements / investigations
        measurements = self._patient_tool_text(
            context, "get_measurement_history", demo_no=demo_no,
            test_names=_CARDIAC_MEASUREMENT_TYPES)
        if measurements:
            sections.append(
                ("Recent cardiac measurements and investigations", measurements))

        vitals = self._patient_tool_text(
            context, "get_patient_vitals", demo_no=demo_no,
            relevant_vitals=_VITAL_MEASUREMENT_TYPES)
        if vitals:
            sections.append(("Latest vitals", vitals))

        labs = self._patient_tool_text(
            context, "get_recent_lab_results", demo_no=demo_no)
        if labs:
            sections.append(("Recent lab results", labs))

        meds = self._patient_tool_text(
            context, "get_current_medications", demo_no=demo_no)
        if meds:
            sections.append(("Current medications", meds))

        if not sections:
            return ""

        logging.getLogger(__name__).info(
            "Pulled full patient context (%d section(s): %s)",
            len(sections), ", ".join(header for header, _ in sections))
        print(f"[Evidence] full patient context pulled ({len(sections)} "
              f"section(s): {', '.join(header for header, _ in sections)})")

        blocks = []
        for header, text in sections:
            text = text.strip()
            if not text:
                continue
            if len(text) > MAX_PATIENT_SECTION_CHARS:
                text = text[:MAX_PATIENT_SECTION_CHARS] + "\n[...truncated]"
            blocks.append(f"{header}:\n{text}")

        combined = "\n\n".join(blocks)
        if len(combined) > MAX_COMPLETE_PATIENT_CONTEXT_CHARS:
            combined = (combined[:MAX_COMPLETE_PATIENT_CONTEXT_CHARS]
                        + "\n[patient context truncated]")
        return combined

    def _parse_tool_calls(self, response: str) -> list[dict] | None:
        """Parses the LLM's JSON array of tool calls; None when unparseable."""
        cleaned = (
            response
            .replace("```json", "")
            .replace("```", "")
            .replace("**JSON only**", "")
            .strip()
        )
        try:
            parsed = json.loads(cleaned)
        except json.JSONDecodeError:
            # Some models wrap the array in text; try to slice it out.
            start, end = cleaned.find("["), cleaned.rfind("]")
            if start == -1 or end == -1 or end <= start:
                return None
            try:
                parsed = json.loads(cleaned[start:end + 1])
            except json.JSONDecodeError:
                return None
        if not isinstance(parsed, list):
            return None
        return [c for c in parsed if isinstance(c, dict)]

    def _execute_call(self, call: dict, context: WorkflowContext, library=None) -> tuple[str, list]:
        """Runs one tool call, returning (result text, sources).

        Errors are returned as text so the agent can correct itself on the
        next round instead of the workflow failing.

        The active evidence library (parsed PDFs, or the curated sidecar
        records in sidecar mode) is injected into tools that accept one, so
        both modes run the same tools over their own data source.
        """
        name = call.get("tool_name")
        args = call.get("args") or {}
        allowed = {t.name for t in self._evidence_tools(context)}
        if name not in allowed:
            return (f"Error: '{name}' is not an evidence tool. "
                    f"Available: {', '.join(sorted(allowed))}."), []
        try:
            tool_obj = context.tools.get(name)
            sig = inspect.signature(tool_obj.func).parameters
            if "db_conn" in sig:
                args["db_conn"] = context.db_conn
            if "vec_search" in sig:
                args["vec_search"] = context.vec_search
            if "oscar" in sig:
                args["oscar"] = context.oscar
            if "library" in sig:
                if library is not None:
                    args["library"] = library
            elif (library is not None
                  and getattr(library, "source", "") == "sidecar"):
                logging.getLogger(__name__).warning(
                    "Evidence tool %s does not accept a library argument, so "
                    "it ran over the default PDF library even though sidecar "
                    "mode is on", name)
            library_source = (getattr(library, "source", "pdf")
                              if library is not None else "pdf")
            logging.getLogger(__name__).info(
                "Evidence tool %s(%s) running over the %s library",
                name, call.get("args") or {}, library_source)
            print(f"[Evidence] {name} -> {library_source} library")
            res = context.tools.execute_tool(name, **args)
            sources = res.sources or []
            return f"{res.label}\n{res.query_results}", sources
        except Exception as e:
            logging.getLogger(__name__).warning("Evidence tool %s failed: %s", name, e)
            return f"Error calling {name}: {e}", []

    def _summary(self, response: str, context: WorkflowContext) -> str:
        """A 255-character chart summary of the evidence answer.

        The summary is generated automatically for every evidence run, so the
        UI can offer it in a collapsed dropdown. When the summary call fails,
        the answer itself is shortened instead.
        """
        if not (response or "").strip():
            return ""
        try:
            raw = context.ai_conn.send_message(evidence_aplan.build_summary_prompt(
                response, context.prompts.get("evidence_summary_prompt")))
            summary = evidence_aplan.fit_summary(raw)
            if summary:
                return summary
        except Exception as e:
            logging.getLogger(__name__).warning("Evidence summary failed: %s", e)
        return evidence_aplan.fit_summary(response)

    def run(self, user_input: str, context: WorkflowContext) -> WorkflowResult:
        """
        Agentic search over the RCT PDF library.

        Workflow
        --------
        1. Resolve ambiguous input using recent conversation history.
        2. Pull the selected patient's chart context: the latest letter for the
           regular evidence search, or the whole chart (history, measurements,
           vitals, labs, medications) in the Complete Workflow.
        3. Pick the library: the curated sidecar records when the setting is
           on (guidance when there is no usable sidecar file), the parsed
           PDFs otherwise (guidance when none are indexed).
        4. Show the agent the study inventory, patient context and evidence
           tools.
        5. Loop: the LLM picks tool calls (search / read / section), the
           calls run against the selected library, and their results are fed
           back for the next round (up to MAX_SEARCH_ROUNDS rounds, or
           MAX_SIDECAR_SEARCH_ROUNDS in sidecar mode).
        6. Once the LLM stops requesting tools, answer the question from the
           accumulated evidence with the evidence followup prompt (its
           sidecar variant in sidecar mode).
        """
        if not user_input.strip():
            return WorkflowResult(response="")

        resolved_input = self._resolve_query(user_input, context)

        # Selected patient's chart context, so recommendations fit this patient.
        patient_context = self._patient_context(context)

        # The evidence folder configured in config.yaml (Evidence.directory),
        # or None for the default chatbot/evidence folder.
        evidence_dir = getattr(context, "evidence_dir", None)

        # The library every tool searches: the curated sidecar records (the
        # study PDFs are never read) or the parsed PDFs. An empty library
        # short-circuits with guidance.
        curated = bool(getattr(context, "use_evidence_sidecar", True))
        if curated:
            library = get_sidecar_library(evidence_dir)
            if library is None or not library.list_studies():
                logging.getLogger(__name__).warning(
                    "Evidence sidecar mode is ON but no usable sidecar "
                    "library was found, so no evidence search ran")
                print(f"[Evidence] sidecar mode is ON but no usable "
                      f"'{SIDECAR_FILENAME}' was found — no search ran "
                      "(see chatbot.log for the paths searched)")
                return WorkflowResult(
                    response=(
                        "Sidecar-only evidence search is enabled, but no "
                        f"usable '{SIDECAR_FILENAME}' file was found in the "
                        "evidence library. Add sidecar records, or turn off "
                        "'Use Evidence Sidecar' in Settings to search the "
                        "full study PDFs."
                    ),
                    metadata={"evidence_mode": "sidecar",
                              "sidecar_only": True},
                )
            logging.getLogger(__name__).info(
                "Evidence search using the SIDECAR library: %d record(s), "
                "%d chunk(s), max %d search round(s)", len(library.studies),
                len(library.chunks), MAX_SIDECAR_SEARCH_ROUNDS)
            print(f"[Evidence] using SIDECAR library: {len(library.studies)} "
                  f"record(s), {len(library.chunks)} chunk(s), max "
                  f"{MAX_SIDECAR_SEARCH_ROUNDS} search rounds")
        else:
            library = get_rct_library(evidence_dir)
            if not library.list_studies():
                return WorkflowResult(
                    response=(
                        "No study PDFs are indexed yet. Place the RCT / trial / "
                        f"guideline PDFs in the '{library.library_dir}' folder and "
                        "ask again; they are indexed automatically."
                    )
                )
            logging.getLogger(__name__).info(
                "Evidence search using the PDF library (Use Evidence "
                "Sidecar is off)")
            print("[Evidence] using PDF library (Use Evidence Sidecar is off)")

        # ---------------- Agentic search loop ---------------- #
        evidence_tools = self._evidence_tools(context)
        tool_str = ""
        for t in evidence_tools:
            tool_str += f"Tool: {t.name}\nDescription: {t.description}\nParameters: {t.parameters}\n\n"

        # The inventory is the same every round, so build it once.
        studies_summary = self._studies_summary(library, curated)
        max_rounds = MAX_SIDECAR_SEARCH_ROUNDS if curated else MAX_SEARCH_ROUNDS
        max_evidence_chars = MAX_EVIDENCE_CHARS

        evidence_text = ""
        sources: list = []
        tools_tried: list[str] = []
        called: set[str] = set()

        patient_context_scope = (
            _PATIENT_CONTEXT_COMPLETE if self.full_patient_context
            else _PATIENT_CONTEXT_LETTER)

        for round_no in range(1, max_rounds + 1):
            search_prompt = (context.prompts.get("evidence_search_prompt")
                             or DEFAULT_EVIDENCE_SEARCH_PROMPT).format(
                studies=studies_summary,
                tools=tool_str,
                history="\n".join(tools_tried) or "None",
                user_input=resolved_input,
                patient_context=patient_context or "(no patient context)",
                patient_context_scope=patient_context_scope,
                tool_protocol=(context.prompts.get("evidence_tool_protocol")
                               or DEFAULT_EVIDENCE_TOOL_PROTOCOL),
            )
            response = context.ai_conn.send_message(search_prompt)
            calls = self._parse_tool_calls(response)

            if calls is None:
                logging.getLogger(__name__).warning(
                    "Evidence agent round %d returned unparseable output: %r",
                    round_no, response[:200])
                break
            if not calls:
                break  # agent is done gathering evidence

            for call in calls:
                key = json.dumps(call, sort_keys=True)
                if key in called:
                    evidence_text += (
                        f"Tool: {call.get('tool_name')} (skipped: identical call "
                        f"already made)\n\n")
                    continue
                called.add(key)
                name = call.get("tool_name")
                result_text, call_sources = self._execute_call(
                    call, context, library)
                evidence_text += f"Tool: {name}\n{result_text}\n\n"
                sources.extend(call_sources)
                tools_tried.append(f"{name}({call.get('args') or {}})")

        if not evidence_text:
            evidence_text = "No tools were called."

        if len(evidence_text) > max_evidence_chars:
            evidence_text = (
                "[earlier evidence truncated]\n" + evidence_text[-max_evidence_chars:])

        # ---------------- Final answer ---------------- #
        if context.conversation_history and context.memory_needed:
            history = "\n".join(context.conversation_history)
            convo_history = f"Conversation History:\n{history}\n\nQuestion: {resolved_input}"
        else:
            convo_history = resolved_input

        if curated:
            followup_prompt = (context.prompts.get("evidence_sidecar_prompt")
                               or DEFAULT_EVIDENCE_SIDECAR_PROMPT).format(
                user_input=convo_history,
                patient_context=patient_context or "(no patient context)",
                patient_context_scope=patient_context_scope,
                context=evidence_text,
            )
        else:
            followup_prompt = (context.prompts.get("evidence_followup")
                               or DEFAULT_EVIDENCE_FOLLOWUP).format(
                user_input=convo_history,
                patient_context=patient_context or "(no patient context)",
                patient_context_scope=patient_context_scope,
                context=evidence_text,
            )
        logging.getLogger(__name__).info(
            "Evidence followup prompt length: %d (mode: %s)", len(followup_prompt),
            "sidecar" if curated else "pdf")
        resp = context.ai_conn.send_message(followup_prompt)

        metadata_context = evidence_text[:8000]
        if patient_context:
            metadata_context = (f"PATIENT CONTEXT:\n{patient_context[:2000]}\n\n"
                                f"EVIDENCE:\n{evidence_text[:6000]}")

        summary = self._summary(resp, context)
        metadata = {
            "tools_tried": tools_tried,
            "context": metadata_context,
            "evidence_mode": "sidecar" if curated else "pdf",
        }
        if curated:
            metadata["sidecar_only"] = True
        if summary:
            metadata["evidence_summary"] = summary
            metadata["evidence_demo_no"] = str(context.curr_demo or "").strip() or None

        return WorkflowResult(
            response=resp,
            sources=sources,
            metadata=metadata,
        )
