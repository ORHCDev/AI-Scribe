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
CHECKLIST_TYPES = ("problem", "symptom", "result", "medication")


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
        q = _one_line(q)
        if q and q.lower() not in {o.lower() for o in queries}:
            queries.append(q)
    return checklist, queries[:max_queries]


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
            if isinstance(c, list):  # compact form: [condition, status, evidence]
                c = dict(zip(("condition", "status", "evidence"), c))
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
        "missing_data": [_one_line(x) for x in data.get("missing_data") or [] if _one_line(x)],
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


def unsupported_numbers(statement: str, sources: list[str]) -> set[str]:
    """Numbers in the statement that none of the sources (cited passages, the letter) contains."""
    have = set()
    for s in sources:
        have |= {str(float(m.group(1))) for m in _NUMBER_RE.finditer(s or "")}
    return numbers(statement) - have


def passage_text(p: dict) -> str:
    """What a passage can be checked against: its text (with a recommendation's table title and supportive
    text) and its own year / page / grade."""
    return " ".join(str(x) for x in (p.get("table"), p.get("text"), p.get("supportive"), p.get("year"),
                                      p.get("page_label"), p.get("page"), p.get("cor"), p.get("loe")) if x)


# A suggestion that only keeps what the patient already receives or does ("Continue GDMT") is not a change
_ALREADY_RE = re.compile(r"^\s*(?:continue|maintain|keep|carry on|remain)\b", re.IGNORECASE)


def move_already_done(answer: dict) -> list[str]:
    """Suggestions that only continue the current plan go to in_line; returns their actions."""
    moved = [s["action"] for s in answer["suggestions"] if _ALREADY_RE.match(s["action"])]
    if moved:
        answer["suggestions"] = [s for s in answer["suggestions"] if not _ALREADY_RE.match(s["action"])]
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
    move_already_done(answer)  # after the checks: what moves was checked against its cited passages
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
