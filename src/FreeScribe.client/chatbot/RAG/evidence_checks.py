"""
Checks that keep the Evidence Rag answer to what its sources support. Accuracy comes before completeness:
anything that cannot be checked is left out of the answer, never shown with a warning.

No models here (the workflow makes the LLM calls); these functions parse the LLM's JSON, check it against the
letter and the cited passages, and render the final markdown:
  parse_plan          checklist of the letter's items + search queries
  rec_statuses        each recommendation's conditions -> eligible / unknown / excluded (quotes checked)
  parse_answer        the answer as JSON (suggestions with their reason and what to verify, missing data, ...)
  check_answer        citations and numbers checked; what fails is dropped
  apply_verification  the LLM's support / patient-fit verdicts; what fails is dropped
  render              the markdown shown in the chat, and its sources (built from the passages themselves)
"""

import json
import re

ELIGIBLE, UNKNOWN, EXCLUDED = "eligible", "unknown", "excluded"
CHECKLIST_TYPES = ("problem", "symptom", "result", "medication", "lifestyle")


def parse_json(text: str) -> dict | None:
    """The first JSON object in an LLM reply (code fences allowed); None when there is none. A reply cut off
    before its end (the model's output length limit) is repaired: everything up to the last complete element
    is kept and the open brackets are closed."""
    cleaned = (text or "").replace("```json", "").replace("```", "").strip()
    match = re.search(r"\{.*\}", cleaned, re.DOTALL)
    try:
        data = json.loads(match.group(0) if match else cleaned)
    except (ValueError, AttributeError):
        data = _repair_truncated(cleaned)
    return data if isinstance(data, dict) else None


def _repair_truncated(text: str) -> dict | None:
    """The longest prefix of a cut-off JSON object that ends after a complete object or list, with its open
    brackets closed; None when there is none."""
    start = text.find("{")
    if start == -1:
        return None
    text = text[start:]
    stack, in_string, escape, cuts = [], False, False, []
    for i, ch in enumerate(text):
        if in_string:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch in "{[":
            stack.append(ch)
        elif ch in "}]":
            if not stack:
                break
            stack.pop()
            cuts.append((i, tuple(stack)))
    for i, open_ in reversed(cuts[-300:]):
        closers = "".join("}" if b == "{" else "]" for b in reversed(open_))
        try:
            data = json.loads(text[: i + 1] + closers)
        except ValueError:
            continue
        if isinstance(data, dict):
            return data
    return None


def _one_line(x) -> str:
    return " ".join(str(x or "").split())


def _cites(x) -> list[int]:
    out = []
    for c in x if isinstance(x, list) else [x]:
        try:
            n = int(str(c).strip().strip("[]"))
        except ValueError:
            continue
        if n not in out:
            out.append(n)
    return out


# ── Plan: checklist and queries ────────────────────────────────────────────────────────────────────────────
def parse_plan(text: str, max_queries: int) -> tuple[list[dict], list[str]]:
    """([{"type", "text"}], [queries]) from the planning reply; ([], []) when it is not the expected JSON."""
    data = parse_json(text) or {}
    checklist = []
    for item in data.get("checklist") or []:
        if not isinstance(item, dict):
            continue
        kind = _one_line(item.get("type")).lower()
        line = _one_line(item.get("text"))
        if line and kind in CHECKLIST_TYPES and line.lower() not in {c["text"].lower() for c in checklist}:
            checklist.append({"type": kind, "text": line})
    queries = []
    for q in data.get("queries") or []:
        if isinstance(q, dict):  # the model sometimes writes {"query": "..."} instead of the bare string
            q = q.get("query") or q.get("text") or ""
        q = _one_line(q)
        if q and q.lower() not in {o.lower() for o in queries}:
            queries.append(q)
    return checklist, queries[:max_queries]



# Words that say how much or when, not what: an item is not covered by a query that shares only these
_COVERAGE_STOP = {"severe", "moderate", "mild", "chronic", "acute", "new", "low", "high", "elevated", "reduced",
                  "continued", "current", "daily", "with", "from", "without", "history", "patient", "left", "right",
                  "upon", "after", "each", "since", "recent", "persistent", "paroxysmal", "occasional", "mild-moderate",
                  "heart", "rate", "blood", "level", "value", "shows", "noted",  # in almost every query
                  "mmol", "umol", "mmhg", "mg/dl"}  # units
# Guideline wording for common risk factors, so their query finds the recommendation rather than the word
_COVERAGE_WORDING = [
    (re.compile(r"alcohol|drink|beer|wine", re.I), "alcohol reduction"),
    (re.compile(r"smok|tobacco|vap|cigar", re.I), "smoking cessation"),
    (re.compile(r"obes|overweight|weight gain|\bbmi\b", re.I), "weight loss obesity"),
    (re.compile(r"sedentary|inactiv|exercise|physical activity", re.I), "physical activity exercise"),
    (re.compile(r"sleep apn|\bosa\b", re.I), "obstructive sleep apnea treatment CPAP"),
    # a vital sign: the number is the finding, so the query names it
    (re.compile(r"tachycard|(?:heart rate|\bhr\b|pulse)\D{0,15}\b(?:1\d\d)\b", re.I), "sinus tachycardia"),
    (re.compile(r"bradycard|(?:heart rate|\bhr\b|pulse)\D{0,15}\b(?:[2-4]\d)\b", re.I), "sinus bradycardia"),
]
# Letter shorthand (and its spelling slips) spelled out, so "a-fib" is covered by "atrial fibrillation"
_COVERAGE_SYNONYMS = [
    (re.compile(r"\ba-?fib\b|\baf\b", re.I), "atrial fibrillation"),
    (re.compile(r"\bhe?f-?ref\b", re.I), "hfref heart failure reduced ejection fraction"),
    (re.compile(r"\bhf\b|\bchf\b", re.I), "heart failure"),
    (re.compile(r"\bosa\b", re.I), "sleep apnea"),
    (re.compile(r"\bmr\b", re.I), "mitral regurgitation"),
    (re.compile(r"\bt2dm?\b|\bdm\b", re.I), "diabetes"),
    (re.compile(r"\bhtn\b", re.I), "hypertension"),
    (re.compile(r"\bcad\b", re.I), "coronary artery disease"),
    (re.compile(r"\bckd\b", re.I), "chronic kidney disease"),
    # every lipid value and lipid drug is one topic: a query about LDL or statins covers HDL and cholesterol
    (re.compile(r"\b(?:ldl|hdl|non-hdl|cholesterol|triglycerides?|tg|lipids?|dyslipidemia|hyperlipidemia|"
                r"statins?|lipid-lowering)\b", re.I), "lipid"),
]
COVERAGE_TYPES = ("lifestyle", "problem", "symptom", "result")  # in this order of priority; not medications


def _content_words(text: str) -> list[str]:
    for rx, full in _COVERAGE_SYNONYMS:
        text = rx.sub(full, str(text or ""))
    words = re.findall(r"[a-z][a-z0-9-]+", str(text or "").lower())
    return [w for w in words if (len(w) >= 4 or w in {"af", "hf", "mr", "osa", "ckd", "cad", "ldl", "bnp"})
            and w not in _COVERAGE_STOP]


def uncovered_items(checklist: list[dict], queries: list[str]) -> list[dict]:
    """Checklist items (not medications) that no query is about: fewer than half of the item's content words
    appear, by their first 4 letters, in any query. Their recommendations were never searched for, so a
    suggestion about them could only cite the wrong recommendation (measured: sleep apnea, obesity, alcohol)."""
    def stems(words):
        return {w[:4] for w in words}
    query_stems = [stems(_content_words(q)) for q in queries]
    out = []
    for item in checklist:
        if item["type"] not in COVERAGE_TYPES:
            continue
        wording = next((w for rx, w in _COVERAGE_WORDING if rx.search(item["text"])), None)
        # covered when a query is about the item in its own words or in the guideline's ("heart rate 111" is
        # about sinus tachycardia)
        ways = [w for w in (stems(_content_words(item["text"])), stems(_content_words(wording or ""))) if w]
        if ways and not any(len(w & q) * 2 >= len(w) for w in ways for q in query_stems):
            out.append(item)
    return sorted(out, key=lambda i: COVERAGE_TYPES.index(i["type"]))


def coverage_queries(items: list[dict], checklist: list[dict], limit: int) -> list[str]:
    """One query per uncovered item, at most `limit`: lifestyle items merged into one with the patient's main
    condition (the first problem), each in guideline wording where known."""
    main = next((c["text"] for c in checklist if c["type"] == "problem"), "")
    anchor = re.sub(r"\bhe?f-?ref\b", "HFrEF", re.sub(r"\ba-?fib\b", "atrial fibrillation", main, flags=re.I),
                    flags=re.I)
    lifestyle, others = [], []
    for item in items:
        wording = next((w for rx, w in _COVERAGE_WORDING if rx.search(item["text"])), None)
        if item["text"] == main or (item["type"] == "lifestyle" and not wording):
            continue  # the main condition anchors every query; a lifestyle item that is not a known risk factor
            # (e.g. "careful monitoring of salt intake") needs no recommendation of its own
        if item["type"] == "lifestyle" or (wording and "sleep apnea" not in wording and item["type"] == "problem"):
            lifestyle.append(wording or item["text"])
        else:
            others.append(f"{wording or item['text']} evaluation management")  # the main condition can be
            # unrelated to a symptom or result (measured: "shortness of breath ... dyslipidemia")
    out = []
    if lifestyle:
        out.append(" ".join(dict.fromkeys(lifestyle)) + (f" {anchor}" if anchor else ""))
    for q in others:
        if q not in out:
            out.append(q)
    return out[:limit]

def _unique(items: list[str]) -> list[str]:
    """The items without repeats (case ignored), first wording kept."""
    seen, out = set(), []
    for x in items:
        if x.lower() not in seen:
            seen.add(x.lower())
            out.append(x)
    return out


# ── Conditions of each recommendation ──────────────────────────────────────────────────────────────────────
def _norm(text: str) -> str:
    return " ".join(re.sub(r"[^\w%≥≤<>.]+", " ", str(text or "").lower()).split())


def quote_in_letter(quote: str, letter: str) -> bool:
    """True when the quote is in the letter: as a whole (ignoring case, spacing and punctuation), or every word
    of 3+ characters of a quote of at least 2 such words appears in the letter in the same order, close together."""
    q, l = _norm(quote), _norm(letter)
    if len(q) < 3:
        return False
    if q in l:
        return True
    words = [w for w in q.split() if len(w) >= 3]
    if len(words) < 2:
        return False
    # the words in order and close together (within twice the quote's length), not scattered over the letter
    start = l.find(words[0])
    while start != -1:
        at, ok = start + len(words[0]), True
        for w in words[1:]:
            at = l.find(w, at)
            if at == -1 or at - start > 2 * len(q) + 20:
                ok = False
                break
            at += len(w)
        if ok:
            return True
        start = l.find(words[0], start + 1)
    return False


# The kinds of condition the prompt lists; a reply that gives one of these as a condition says nothing
_CATEGORY_NAMES = {"population", "diagnosis", "severity", "rhythm", "ejection fraction", "risk category",
                   "laboratory threshold", "current or previous treatment", "current treatment", "previous treatment",
                   "absence of a contraindication", "contraindication"}


def rec_statuses(text: str, numbers: list[int], letter: str) -> dict[int, dict]:
    """{n: {"status", "conditions"}} for each recommendation number. A condition counts as met or not met only
    when its evidence quote is really in the letter (otherwise it is unknown). All met -> eligible; any not met
    -> excluded; else unknown. A recommendation the reply leaves out, or a reply that is not JSON, is unknown."""
    data = parse_json(text) or {}
    by_n = {}
    for rec in data.get("recommendations") or []:
        if isinstance(rec, dict):
            ns = _cites(rec.get("n"))
            if ns:
                by_n[ns[0]] = rec
    out = {}
    for n in numbers:
        conditions = []
        for c in (by_n.get(n) or {}).get("conditions") or []:
            if isinstance(c, list):  # compact form: [condition, evidence, status]; the older [condition, status, evidence]
                if len(c) >= 3 and _one_line(c[1]).lower() in ("met", "not_met", "unknown") \
                        and _one_line(c[2]).lower() not in ("met", "not_met", "unknown"):
                    c = [c[0], c[2], c[1]] + list(c[3:])
                c = dict(zip(("condition", "evidence", "status"), c))
            if not isinstance(c, dict) or not _one_line(c.get("condition")) \
                    or _one_line(c.get("condition")).lower() in _CATEGORY_NAMES:
                continue
            status = _one_line(c.get("status")).lower()
            evidence = _one_line(c.get("evidence"))
            if status not in ("met", "not_met") or not quote_in_letter(evidence, letter):
                status, evidence = "unknown", ""
            conditions.append({"condition": _one_line(c.get("condition")), "status": status, "evidence": evidence})
        if n not in by_n or not conditions:
            status = UNKNOWN
        elif any(c["status"] == "not_met" for c in conditions):
            status = EXCLUDED
        elif all(c["status"] == "met" for c in conditions):
            status = ELIGIBLE
        else:
            status = UNKNOWN
        out[n] = {"status": status, "conditions": conditions}
    return out


# ── The answer ─────────────────────────────────────────────────────────────────────────────────────────────
def parse_answer(text: str) -> dict | None:
    """The answer JSON with every field present and cleaned; None when the reply is not JSON."""
    data = parse_json(text)
    if data is None:
        return None

    def items(key, fields=("text",)):
        out = []
        for x in data.get(key) or []:
            if isinstance(x, str):
                x = {"text": x}
            if not isinstance(x, dict):
                continue
            item = {f: _one_line(x.get(f)) for f in fields}
            item["cites"] = _cites(x.get("cites") or [])
            if item.get(fields[0]):
                out.append(item)
        return out

    suggestions = items("suggestions", ("action", "addresses", "reason", "verify"))
    for i, s in enumerate(suggestions, 1):
        s["id"] = i
    return {
        "direct_answer": {"text": _one_line(data.get("direct_answer")), "cites": _cites(data.get("direct_answer_cites") or [])},
        "suggestions": suggestions,
        "missing_data": _unique([_one_line(x) for x in data.get("missing_data") or [] if _one_line(x)]),
        "in_line": _one_line(data.get("in_line")),
    }


_CITE_RE = re.compile(r"\[\s*\d+(?:\s*[,–-]\s*\d+)*\s*\]")
# A point score the answer computes from the letter ("CHA2DS2-VASc score of 3"): its total is not in any
# passage; the LLM verification checks it against the letter instead.
_SCORE_RE = re.compile(r"(?:CHA2?DS2?-?VAS[c]?|CHA₂DS₂-VASc|CHA2DS2-VA|HAS-BLED)\D{0,25}\d+", re.IGNORECASE)
_NUMBER_RE = re.compile(r"(?<![\w.])(\d+(?:\.\d+)?)(?![\w])")


def numbers(text: str) -> set[str]:
    """Numbers in a statement (doses, thresholds, targets), without citation brackets or point-score totals.
    Numbers inside names (SGLT2, PCSK9, CHA2DS2) do not count."""
    text = _SCORE_RE.sub(" ", _CITE_RE.sub(" ", text or ""))
    return {str(float(m.group(1))) for m in _NUMBER_RE.finditer(text)}


# mmol/L <-> mg/dL (and umol/L for creatinine): the letter gives mmol/L and US guidelines mg/dL, so a value
# converted from either side is the same value (measured: LDL 4.38 mmol/L written as 169 mg/dL was removed)
_UNIT_FACTORS = (38.67, 88.57, 88.4, 18.0)  # cholesterol, triglycerides, creatinine, glucose


def _converted(x: float, have: set[float]) -> bool:
    return any(abs(x - y * f) <= 0.015 * x or abs(x - y / f) <= 0.015 * x
               for y in have if y for f in _UNIT_FACTORS)


def unsupported_numbers(statement: str, sources: list[str]) -> set[str]:
    """Numbers in the statement that none of the sources (cited passages, the letter) contains, as given or
    converted between mmol/L and mg/dL."""
    have = set()
    for s in sources:
        have |= {str(float(m.group(1))) for m in _NUMBER_RE.finditer(s or "")}
    values = {float(h) for h in have}
    return {n for n in numbers(statement) - have if not (float(n) and _converted(float(n), values))}


def passage_text(p: dict) -> str:
    """What a passage can be checked against: its text (with a recommendation's table title and supportive
    text) and its own year / page / grade."""
    return " ".join(str(x) for x in (p.get("table"), p.get("text"), p.get("supportive"), p.get("year"),
                                      p.get("page_label"), p.get("page"), p.get("cor"), p.get("loe")) if x)


# A suggestion that only keeps what the patient already receives or does ("Continue GDMT") is not a change
_ALREADY_RE = re.compile(r"^\s*(?:continue|maintain|keep|carry on|remain)\b", re.IGNORECASE)


# A suggestion that changes or reviews a treatment is not already done, even when the patient has that
# treatment: such a word before the treatment's name ("Consider stopping amlodipine", "Add ezetimibe to Crestor")
_CHANGE_RE = re.compile(r"^(?:increas|decreas|reduc|stop|discontinu|switch|titrat|adjust|dos|replac|withdraw|"
                        r"hold|chang|optimi|lower|rais|add|resum|restart|adher|complian|review|reassess|evaluat|"
                        r"assess|reconsider|deprescrib|taper|monitor)", re.IGNORECASE)
# What the letter says the patient uses: "treated with CPAP", "on CPAP", "uses CPAP"
_TREATED_RE = re.compile(r"\b(?:treated with|on|uses|using)\s+(?:a\s+|an\s+)?([A-Za-z][\w-]{2,})", re.IGNORECASE)
_NOT_TREATMENTS = {"the", "his", "her", "their", "this", "that", "average", "examination", "exam", "admission",
                   "arrival", "phone", "consent", "behalf", "day", "days", "daily", "weekly", "occasion", "board"}


def current_treatments(letter: str) -> set[str]:
    """Lower-case names of what the letter says the patient takes or uses: the first word of each item of its
    MEDICATIONS line, and the word after "treated with" / "on" / "uses" (e.g. CPAP)."""
    names = set()
    m = re.search(r"MEDICATIONS?\s*:\s*(.+)", letter or "", re.IGNORECASE)
    if m:
        for item in re.split(r",|&|;|\band\b", m.group(1)):
            w = re.findall(r"[A-Za-z][\w-]{2,}", item)
            if w:
                names.add(w[0].lower())
    for m in _TREATED_RE.finditer(letter or ""):
        word = m.group(1).lower()
        if word not in _NOT_TREATMENTS and (m.group(1).isupper() or m.group(0).lower().startswith("treated")):
            names.add(word)
    return names - {"nil", "none"}


def _already_has(action: str, treatments: set[str]) -> bool:
    words = [w.lower() for w in re.findall(r"[A-Za-z][\w-]{2,}", action)]
    for i, w in enumerate(words):
        if w in treatments:
            return not any(_CHANGE_RE.match(v) for v in words[:i])
    return False


def move_already_done(answer: dict, letter: str = "") -> list[str]:
    """Suggestions that only continue the current plan, or offer a treatment the letter says the patient already
    has without changing it (e.g. CPAP when "treated with CPAP"), go to in_line; returns their actions."""
    treatments = current_treatments(letter)
    moved = [s["action"] for s in answer["suggestions"]
             if _ALREADY_RE.match(s["action"]) or _already_has(s["action"], treatments)]
    if moved:
        answer["suggestions"] = [s for s in answer["suggestions"] if s["action"] not in moved]
        answer["in_line"] = "; ".join(x.strip().rstrip(".;") for x in [answer["in_line"], *moved] if x.strip()) + "."
    return moved


def check_answer(answer: dict, passages: dict[int, dict], eligible: set[int], letter: str,
                 unconfirmed: dict[int, list[str]] | None = None) -> tuple[dict, list[str]]:
    """The answer without what its sources do not back, and why each removed statement was removed:
      suggestions   must cite a recommendation that is ELIGIBLE or whose conditions are not confirmed
                    (`unconfirmed`: rec number -> its conditions the letter does not confirm); every citation
                    must exist; every number (action, reason, what to verify) must be in a cited passage or the
                    letter. A suggestion that cites no ELIGIBLE recommendation gets the unconfirmed conditions
                    added to what to verify, by code, so it never reads as confirmed.
      direct answer citations must exist; numbers in the cited passages or the letter
      in line       numbers in the letter (suggestions that only continue the current plan are moved here)
      missing data  numbers somewhere in the evidence or the letter"""
    removed, unconfirmed = [], unconfirmed or {}

    def ok(text, cites, need_rec=False, letter_only=False):
        if any(c not in passages for c in cites):
            return "cites a passage that does not exist"
        if need_rec and not any(c in eligible or c in unconfirmed for c in cites):
            return "cites no guideline recommendation the patient may meet"
        sources = [letter] + ([] if letter_only else [passage_text(passages[c]) for c in cites])
        bad = unsupported_numbers(text, sources)
        return f"numbers not in its sources: {', '.join(sorted(bad))}" if bad else ""

    kept = []
    for s in answer["suggestions"]:
        why = ok(f"{s['action']} {s['addresses']} {s['reason']} {s['verify']}", s["cites"], need_rec=True)
        if why:
            removed.append(f"suggestion '{s['action'][:60]}': {why}")
            continue
        if not any(c in eligible for c in s["cites"]):
            conditions = []
            for c in s["cites"]:
                for cond in unconfirmed.get(c, []):
                    if cond not in conditions:
                        conditions.append(cond)
            confirm = "Confirm in the chart: " + "; ".join(conditions) if conditions else \
                "Confirm in the chart that the patient meets the recommendation's conditions"
            s["verify"] = f"{s['verify']} {confirm}".strip() if s["verify"] else confirm
        kept.append(s)
    answer["suggestions"] = kept
    d = answer["direct_answer"]
    if d["text"]:
        why = ok(d["text"], d["cites"])
        if not why and not d["cites"] and numbers(d["text"]):
            why = "numbers without a citation"
        if why:
            removed.append(f"direct answer: {why}")
            answer["direct_answer"] = {"text": "", "cites": []}
    if answer["in_line"] and unsupported_numbers(answer["in_line"], [letter]):
        removed.append("in line: numbers not in the letter")
        answer["in_line"] = ""
    # free text without citations: its numbers must be somewhere in the evidence or the letter
    everything = [letter] + [passage_text(p) for p in passages.values()]
    kept = []
    for x in answer["missing_data"]:
        bad = unsupported_numbers(x, everything)
        (removed.append(f"missing_data '{x[:60]}': numbers not in the evidence or the letter") if bad else kept.append(x))
    answer["missing_data"] = kept
    move_already_done(answer, letter)  # after the checks: what moves was checked against its cited passages
    return answer, removed


def statements_to_verify(answer: dict) -> list[dict]:
    """[{"id", "text", "cites"}] for the LLM verification: suggestions with their reason and what to verify
    (S1..) and the direct answer (D)."""
    out = []
    for s in answer["suggestions"]:
        text = f"{s['action']} (addresses: {s['addresses']})"
        if s["reason"]:
            text += f" Reason: {s['reason']}"
        if s["verify"]:
            text += f" To verify first: {s['verify']}"
        out.append({"id": f"S{s['id']}", "text": text, "cites": s["cites"]})
    if answer["direct_answer"]["text"]:
        out.append({"id": "D", "text": answer["direct_answer"]["text"], "cites": answer["direct_answer"]["cites"]})
    return out


def apply_verification(answer: dict, text: str | None) -> tuple[dict, list[str]]:
    """Keeps only statements the verification reply marks supported and fitting the patient. A statement the
    reply does not mention, or a reply that is not JSON (text None or unparsable), counts as not verified."""
    verdicts = {}
    for r in (parse_json(text) or {}).get("results") or []:
        if isinstance(r, dict) and r.get("id"):
            verdicts[str(r["id"]).strip().upper()] = r
    removed = []

    def passes(sid, label):
        v = verdicts.get(sid)
        if v and v.get("supported") is True and v.get("fits_patient", True) is True:
            return True
        reason = _one_line((v or {}).get("reason")) or "not verified"
        removed.append(f"{label}: {reason}")
        return False

    answer["suggestions"] = [s for s in answer["suggestions"] if passes(f"S{s['id']}", f"suggestion '{s['action'][:60]}'")]
    if answer["direct_answer"]["text"] and not passes("D", "direct answer"):
        answer["direct_answer"] = {"text": "", "cites": []}
    return answer, removed


# ── Rendering ──────────────────────────────────────────────────────────────────────────────────────────────
def _grade(p: dict) -> str:
    m = re.match(r"Recommendation \(([^)]*)\)", p.get("text") or "")
    return m.group(1) if m else ""


def source_line(n: int, p: dict) -> str:
    """"[n] <source> (<year>), p.<page>, <grade>" from the passage itself, never from the LLM."""
    page = p.get("page_label") or p.get("page")
    grade = f", {_grade(p)}" if _grade(p) else ""
    year = f" ({p['year']})" if p.get("year") else ""
    return f"[{n}] {' '.join(str(p.get('source', '')).split())}{year}, p.{page}{grade}"


def source_entry(n: int, p: dict) -> dict:
    """A source for the chat window's "Sources [N]" list (UI/Widgets/SourcesWindow.py shows
    "<Type> | <data_type> | <id> | <date>")."""
    page = p.get("page_label") or p.get("page")
    year = f" ({p['year']})" if p.get("year") else ""
    detail = ", ".join(x for x in (f"p.{page}" if page else "", _grade(p)) if x)
    return {"source_type": "study" if p.get("doc_type") == "study" else "guideline",
            "id": f"[{n}] {' '.join(str(p.get('source', '')).split())}{year}",
            "data_type": detail, "obs_date": None, "score": None}


def render(answer: dict, passages: dict[int, dict]) -> tuple[str, list[dict]]:
    """The answer as markdown, and its sources for the chat window's collapsible list. Citations are
    renumbered [1], [2], ... in the order they first appear."""
    parts, shown = [], {}  # passage number -> number shown

    def cite(cs):
        out = ""
        for c in cs:
            if c not in passages:
                continue
            if c not in shown:
                shown[c] = len(shown) + 1
            out += f"[{shown[c]}]"
        return f" {out}" if out else ""

    def renumber(text):
        """Citations the LLM wrote inside a sentence ("[2, 27]") get the numbers shown in the source list."""
        return _CITE_RE.sub(lambda m: cite(_cites(re.split(r"[,–-]", m.group(0).strip("[] ")))).strip(), text).strip()

    d = answer["direct_answer"]
    if d["text"]:
        parts.append("### Answer\n" + renumber(d["text"]) + cite(d["cites"]))
    if answer["suggestions"]:
        lines = []
        for i, s in enumerate(answer["suggestions"], 1):
            lines.append(f"{i}. {renumber(s['action'])}{cite(s['cites'])}")
            if s["reason"]:
                lines.append(f"   Why: {renumber(s['reason'])}")
            if s["verify"]:
                lines.append(f"   To verify: {renumber(s['verify'])}")
        parts.append("### Suggested changes and gaps\n" + "\n".join(lines))
    else:
        parts.append("### Suggested changes and gaps\nNo change could be recommended from the library.")
    if answer["missing_data"]:
        parts.append("### Missing data\n" + "\n".join(f"- {renumber(x)}" for x in answer["missing_data"]))
    if answer["in_line"]:
        parts.append("### Already in line with the current plan\n" + renumber(answer["in_line"]))
    sources = [source_entry(m, passages[n]) for n, m in sorted(shown.items(), key=lambda x: x[1])]
    return "\n\n".join(parts), sources


# ── Trials that may fit the patient ────────────────────────────────────────────────────────────────────────
def parse_trials(text: str) -> list[dict] | None:
    """[{"n", "name", "what", "why_fit", "cites"}] from the trial answer; None when the reply is not JSON."""
    data = parse_json(text)
    if data is None:
        return None
    out = []
    for x in data.get("trials") or []:
        if not isinstance(x, dict):
            continue
        n = _cites(x.get("n"))
        item = {"n": n[0] if n else None, "name": _one_line(x.get("name")), "what": _one_line(x.get("what")),
                "why_fit": _one_line(x.get("why_fit")), "cites": _cites(x.get("cites") or []), "confirm": ""}
        if item["n"] is not None and item["name"]:
            out.append(item)
    return out


def criteria_as_conditions(criteria: list) -> list[dict]:
    """Trial enrolment criteria [criterion, inclusion / exclusion, evidence, yes / no / unknown] (or the older
    [criterion, inclusion / exclusion, yes / no / unknown, evidence]) as conditions the
    patient must meet: an inclusion criterion the patient has is met, one he does not have is not met; an exclusion
    criterion the patient has is not met (shown as "has <criterion>"), one he does not have is met. The sign is set
    here, not by the LLM rewriting exclusions as negations (it got those backwards)."""
    out = []
    for c in criteria:
        if isinstance(c, dict):
            c = [c.get("criterion"), c.get("type"), c.get("has"), c.get("evidence")]
        if not isinstance(c, list) or len(c) < 3:
            continue
        name, kind = _one_line(c[0]), _one_line(c[1]).lower()
        if len(c) > 3 and _one_line(c[3]).lower() in ("yes", "no", "unknown") \
                and _one_line(c[2]).lower() not in ("yes", "no", "unknown"):
            has, evidence = _one_line(c[3]).lower(), _one_line(c[2])  # evidence first, then the verdict
        else:
            has, evidence = _one_line(c[2]).lower(), (_one_line(c[3]) if len(c) > 3 else "")
        if has not in ("yes", "no", "unknown", "") and kind == "inclusion":
            # a quote where "yes" belongs: ["aged at least 18 years", "inclusion", "68 yo"] or [..., "68 yo", "68 yo"];
            # the quote is still checked against the letter
            has, evidence = "yes", evidence or _one_line(c[2])
        if not name or kind not in ("inclusion", "exclusion"):
            continue
        if has not in ("yes", "no"):
            status = "unknown"
        elif kind == "inclusion":
            status = "met" if has == "yes" else "not_met"
        else:
            status = "not_met" if has == "yes" else "met"
        label = name if kind == "inclusion" else (f"has {name} (exclusion)" if has == "yes" else f"no {name}")
        out.append({"condition": label, "status": status, "evidence": evidence})
    return out


def _name_matches(name: str, source: str, texts: list[str]) -> bool:
    """The trial's name (e.g. "CASTLE-AF") is in its document title or its cited passages, ignoring case,
    spaces and hyphens."""
    def squash(s):
        return re.sub(r"[^a-z0-9]", "", (s or "").lower())
    words = [squash(w) for w in re.split(r"[\s/]+", name) if len(squash(w)) >= 3]
    hay = squash(source + " " + " ".join(texts))
    return bool(words) and all(w in hay for w in words[:2])


def check_trials(trials: list[dict], candidates: dict[int, dict], passages: dict[int, dict], letter: str,
                 unconfirmed: dict[int, list[str]]) -> tuple[list[dict], list[str]]:
    """Trials kept only when: `n` is a candidate trial not excluded by the eligibility check, every citation is a
    passage of that same trial, and every number in what / why is in its cited passages or the letter. The
    criteria the letter does not confirm are added to "confirm" by code."""
    kept, removed, seen = [], [], set()
    by_source = {c["source"]: n for n, c in candidates.items()}
    for t in trials:
        # the trial is the one its citations come from (the LLM sometimes numbers trials by its own order)
        cited = {passages[p]["source"] for p in t["cites"] if p in passages}
        if len(cited) == 1 and next(iter(cited)) in by_source:
            t["n"] = by_source[next(iter(cited))]
        c = candidates.get(t["n"])
        why = ""
        if c is None:
            why = "not one of the trials checked against the patient"
        elif t["n"] in seen:
            why = "listed twice"
        else:
            t["cites"] = t["cites"] or c["passages"]
            if any(p not in passages or passages[p]["source"] != c["source"] for p in t["cites"]):
                why = "cites a passage that is not from this trial"
            elif not _name_matches(t["name"], c["source"], [passages[p]["text"] for p in t["cites"]]):
                why = f"the name does not match the trial it cites ({c['source']})"
            else:
                bad = unsupported_numbers(f"{t['what']} {t['why_fit']}",
                                          [letter] + [passage_text(passages[p]) for p in t["cites"]])
                why = f"numbers not in its sources: {', '.join(sorted(bad))}" if bad else ""
        if why:
            removed.append(f"trial '{t['name'][:40]}': {why}")
            continue
        seen.add(t["n"])
        t["source"] = c["source"]
        todo = unconfirmed.get(t["n"]) or []
        t["confirm"] = "; ".join(todo)
        kept.append(t)
    return kept, removed


def trial_statements(trials: list[dict]) -> list[dict]:
    """The trials for the LLM verification (T1..)."""
    return [{"id": f"T{i}", "text": f"Trial {t['name']}: {t['what']} Fits the patient because: {t['why_fit']}",
             "cites": t["cites"]} for i, t in enumerate(trials, 1)]


def apply_trial_verification(trials: list[dict], text: str | None,
                             letter: str = "") -> tuple[list[dict], list[str], list[dict]]:
    """(kept, removed, doubtful). A trial whose statement is not in its passages is removed. One the check
    says the patient is outside of is not removed on the check's word: only with an exact letter quote it goes to
    "check by hand" with that reason and quote; without one it stays (the check removed EMPEROR-Reduced for "already
    receiving the trial medication" and SUSTAIN-6, a diabetes trial, for "patient has type II diabetes")."""
    verdicts = {str(r.get("id", "")).strip().upper(): r for r in (parse_json(text) or {}).get("results") or []
                if isinstance(r, dict)}
    kept, removed, doubtful = [], [], []
    for i, t in enumerate(trials, 1):
        v = verdicts.get(f"T{i}")
        reason = _one_line((v or {}).get("reason"))
        if not v or v.get("supported") is not True:
            removed.append(f"trial '{t['name'][:40]}': {reason or 'not verified'}")
        elif v.get("fits_patient", True) is False:
            quote = _one_line(v.get("evidence"))
            if quote and quote_in_letter(quote, letter):
                doubtful.append({"name": t["name"], "source": t.get("source"), "cites": t["cites"],
                                 "note": f'may be outside the trial: {reason or "see the letter"} - the letter says '
                                         f'"{quote}"'})
                removed.append(f"trial '{t['name'][:40]}' to check by hand: {reason}")
            else:
                kept.append(t)
                removed.append(f"(kept) unquoted not-a-fit for '{t['name'][:40]}': {reason}")
        else:
            kept.append(t)
    return kept, removed, doubtful


def render_trials(trials: list[dict], passages: dict[int, dict],
                  undecided: list[dict] | None = None) -> tuple[str, list[dict]]:
    """### Trials that may fit this patient: "1. Name [1]" with What / Why it fits / To confirm, then the
    trials whose "not a fit" reason did not hold up on checking (the doctor decides). Trials found not to fit
    are not shown."""
    shown = {}

    def cite(cs):
        out = ""
        for c in cs:
            if c in passages:
                shown.setdefault(c, len(shown) + 1)
                out += f"[{shown[c]}]"
        return f" {out}" if out else ""

    def renumber(text):
        return _CITE_RE.sub(lambda m: cite(_cites(re.split(r"[,–-]", m.group(0).strip("[] ")))).strip(), text).strip()

    lines = []
    for i, t in enumerate(trials, 1):
        lines.append(f"{i}. {t['name']}{cite(t['cites'])}")
        if t["what"]:
            lines.append(f"   What: {renumber(t['what'])}")
        if t["why_fit"]:
            lines.append(f"   Why it fits: {renumber(t['why_fit'])}")
        if t["confirm"]:
            lines.append(f"   To confirm: {t['confirm']}")
    parts = ["### Trials that may fit this patient\n" + ("\n".join(lines) if lines else
                                                          "No trial in the library could be matched to this patient.")]
    if undecided:
        parts.append("### Not decided, check by hand\n" + "\n".join(
            f"- {x['name']}: {x.get('note') or 'the letter does not settle ' + x['condition']}{cite(x['cites'][:1])}"
            for x in undecided))
    sources = [source_entry(m, passages[n]) for n, m in sorted(shown.items(), key=lambda x: x[1])]
    return "\n\n".join(parts), sources
