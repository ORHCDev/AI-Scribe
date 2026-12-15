"""
"Compare Action Plan" prompt: two action plans for the open patient, side by side, and the doctor picks one.

Plan A is the EBM prompt's action plan (the EBM form rules), made by the EBM prompt's own code, unchanged.
Plan B is the evidence chatbot's 255-character summary (EvidenceWorkflow's metadata["evidence_summary"])
of its answer to QUESTION, asked in the chat window so the question and the full answer stay there.
"Complete Compare Action Plan" is the same, but asks plan B with the "Complete Workflow"
(complete_workflow: evidence search plus the patient's whole chart as context).
Populate opens a window with both plans; the chosen one (edited or not) is saved to APLAN the same way
the EBM prompt saves its plan.
"""

import time

from utils import ebm

COMPARE_PROMPT = "Compare Action Plan"
COMPLETE_COMPARE_PROMPT = "Complete Compare Action Plan"
QUESTION = "What are the recommended next management steps for this patient?"
EVIDENCE_WORKFLOW = "evidence_search"
COMPLETE_WORKFLOW = "complete_workflow"
PREFIX = "[Compare]"

# Plan B states
RUNNING, READY, FAILED = "running", "ready", "failed"

WORKFLOW_LABELS = {EVIDENCE_WORKFLOW: "evidence search", COMPLETE_WORKFLOW: "complete workflow"}


def workflow_for_prompt(prompt: str) -> str:
    """The chatbot workflow a compare prompt asks plan B with."""
    return COMPLETE_WORKFLOW if prompt == COMPLETE_COMPARE_PROMPT else EVIDENCE_WORKFLOW


def new_state(demo_no, prompt: str = COMPARE_PROMPT) -> dict:
    """Plan B for a new compare run on this patient: not ready yet."""
    return {"demo_no": str(demo_no), "prompt": prompt, "workflow": workflow_for_prompt(prompt),
            "run": object(), "status": RUNNING, "plan_b": "", "reason": ""}


def plan_b_from_result(workflow_type, result, demo_no,
                       expected_workflow: str = EVIDENCE_WORKFLOW) -> tuple[str, str]:
    """(plan B, "") from the chatbot's answer, or ("", why there is none)."""
    if result is None:
        return "", "the chatbot gave no answer"
    if workflow_type != expected_workflow:
        label = WORKFLOW_LABELS.get(expected_workflow, expected_workflow)
        return "", f"the chatbot answered with {workflow_type or 'no workflow'} instead of {label}"
    metadata = getattr(result, "metadata", None) or {}
    summary = " ".join(str(metadata.get("evidence_summary") or "").split())
    if not summary:
        return "", "the evidence answer has no summary"
    if str(metadata.get("evidence_demo_no") or "").strip() != str(demo_no):
        # The chatbot reads the patient from Oscar itself: never offer one patient's plan for another
        return "", "the evidence answer was made for another patient"
    return summary, ""


def plan_b_text(state: dict, demo_no) -> tuple[str, str]:
    """(plan B, "") for the patient now open, or ("", why it cannot be offered)."""
    if not state or state.get("demo_no") != str(demo_no):
        return "", "no evidence plan was made for this patient; click Generate Note first"
    if state.get("status") == RUNNING:
        return "", "the evidence plan is still being made (see the chat window)"
    if state.get("status") != READY:
        return "", f"no evidence plan: {state.get('reason') or 'it failed'}"
    return state.get("plan_b") or "", ""


def plan_a_text(result_box_text: str) -> tuple[str, str]:
    """(plan A, "") from the result box, or ("", why there is none)."""
    plan = ebm.plan_from_result_box(result_box_text)
    if not plan:
        return "", "no EBM plan in the result box (still running, or the rules gave none)"
    return plan, ""


PLAN_B_HEADER = f"{ebm.STATUS_PREFIX} ───── Plan B: evidence summary (pick A or B at Populate) ─────"


def plan_b_lines(state: dict) -> list:
    """Plan B's section of the result box: its status, or the plan. Every line starts with [EBM], so
    saving plan A from the result box never saves it."""
    status = (state or {}).get("status")
    if status == READY:
        plan = state.get("plan_b") or ""
        return [f"{ebm.STATUS_PREFIX}   {plan}", f"{ebm.STATUS_PREFIX}   ({length_label(plan)})"]
    if status == FAILED:
        return [f"{ebm.STATUS_PREFIX}   No plan B: {state.get('reason') or 'it failed'}"]
    return [f"{ebm.STATUS_PREFIX}   Asking the evidence chatbot... (see the chat window)"]


def with_plan_b(box_text: str, lines: list) -> str:
    """The result box with plan B's section (replaced if already there) at the bottom."""
    text = (box_text or "").rstrip("\n")
    at = text.find(PLAN_B_HEADER)
    if at != -1:
        text = text[:at].rstrip("\n")
    return "\n\n".join(part for part in (text, "\n".join([PLAN_B_HEADER] + list(lines))) if part)


# ── A -> APLAN and B -> APLANB in one EBM form submit ───────────────────────────────────────────────────
# The EBM form (fid 757) has no APLANB field. This copy of ebm.EBM_FRAME_JS adds a hidden
# <textarea name="m$APLANB#value"> to the form just before it is submitted. Whether Oscar saves it as an
# APLANB measurement depends on Oscar reading every m$ field it receives, not only the template's fields:
# the save checks the database afterwards and says which happened. ebm.EBM_FRAME_JS itself is unchanged.
APLANB_TYPE = "APLANB"
APLANB_FIELD = f"m${APLANB_TYPE}#value"

_JS_ARGS = "var url = arguments[0], mode = arguments[1], plan = arguments[2], skip = arguments[3];"
_JS_SUBMIT = "    submit.click();\n"
_JS_ADD_B = """    if (planB) {
        var form = submit.form || ap.form || d.forms[0];
        var extra = d.createElement("textarea");
        extra.name = %s;
        extra.style.display = "none";
        extra.value = planB;
        form.appendChild(extra);
    }
"""


# Selenium's limit for the form script (loading the form and the billing history, then the submit click; the
# script does not wait for the save).
SAVE_SCRIPT_TIMEOUT_S = 90
# After the submit, the database is read every SAVE_POLL_INTERVAL_S until the new measurement is there, at most
# SAVE_POLL_MAX_S (Oscar has taken about 85 s to save this form).
SAVE_POLL_INTERVAL_S = 3
SAVE_POLL_MAX_S = 120


def save_both_js() -> str | None:
    """ebm.EBM_FRAME_JS that also submits plan B (its 5th argument) as APLANB; None when the EBM script no longer
    has the lines this hooks into (then nothing is saved)."""
    js = ebm.EBM_FRAME_JS
    if js.count(_JS_ARGS) != 1 or js.count(_JS_SUBMIT) != 1:
        return None
    js = js.replace(_JS_ARGS, _JS_ARGS + "\nvar planB = arguments[4];")
    return js.replace(_JS_SUBMIT, _JS_ADD_B % f'"{APLANB_FIELD}"' + _JS_SUBMIT)


def latest_query(demo_no, measurement_type: str) -> str:
    """Newest measurement of this type for the patient (dataField, dateEntered, id)."""
    if measurement_type not in ("APLAN", APLANB_TYPE):
        raise ValueError(measurement_type)
    return (f"SELECT id, dataField, dateEntered FROM measurements WHERE demographicNo = {int(demo_no)} "
            f"AND type = '{measurement_type}' ORDER BY dateEntered DESC, id DESC LIMIT 1")


def saved_check(before: dict | None, after: dict | None, plan: str) -> tuple[bool, str]:
    """(saved, note) from the newest measurement before and after the submit. Oscar keeps only the start of
    a value longer than 255 characters, so a saved value that starts the plan counts."""
    def norm(text):
        # Non-ASCII characters (≥, →, –) and "?" are left out: a latin1 database stores them as "?" or drops them
        text = "".join(ch for ch in str(text or "") if ord(ch) < 128 and ch != "?")
        return " ".join(text.split())
    if not after or (before and after.get("id") == before.get("id")):
        return False, "no new measurement in the database"
    saved, wanted = norm(after.get("dataField")), norm(plan)
    if saved == wanted or (saved and wanted.startswith(saved)):
        return True, "saved"
    return False, "a new measurement was saved but its text does not match the plan"


def wait_until_saved(newest, before, plan: str, sleep=time.sleep, clock=time.monotonic) -> tuple[bool | None, str]:
    """(saved, note) after the submit: `newest()` (the newest measurement, read through the database; it raises
    when the query fails) is read every SAVE_POLL_INTERVAL_S until a new measurement is there, at most
    SAVE_POLL_MAX_S. saved is None when the database could not be read."""
    deadline = clock() + SAVE_POLL_MAX_S
    while True:
        try:
            after = newest()
        except Exception as e:
            return None, f"the database could not be read ({type(e).__name__}); check the chart"
        ok, note = saved_check(before, after, plan)
        is_new = bool(after) and not (before and after.get("id") == before.get("id"))
        if ok or is_new or clock() >= deadline:
            return ok, note
        sleep(SAVE_POLL_INTERVAL_S)


def length_label(plan: str) -> str:
    """How much of APLAN the plan takes, e.g. "212/255 characters"."""
    n = ebm.saved_length(plan or "")
    label = f"{n}/{ebm.APLAN_MAX_CHARS} characters"
    if n > ebm.APLAN_MAX_CHARS:
        label += " - too long: Oscar keeps only the start"
    return label
