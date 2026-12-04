"""
Checks that keep the Evidence Rag answer to what its sources support. Accuracy comes before completeness:
anything that cannot be checked is left out of the answer, never shown with a warning.

No models here (the workflow makes the LLM calls); these functions parse the LLM's JSON, check it against the
letter and the cited passages, and render the final markdown:
  parse_plan          checklist of the letter's items + search queries
  rec_statuses        each recommendation's conditions -> eligible / unknown / excluded (quotes checked)
  parse_answer        the answer as JSON (suggestions, to verify, missing data, coverage, ...)
  check_answer        citations and numbers checked; what fails is dropped
  apply_verification  the LLM's support / patient-fit verdicts; what fails is dropped
  render              the markdown shown in the chat, with a source list built from the passages themselves
"""

import json
import re

ELIGIBLE, UNKNOWN, EXCLUDED = "eligible", "unknown", "excluded"
CHECKLIST_TYPES = ("problem", "symptom", "result", "medication")
COVERAGE_STATUSES = ("change", "no_change", "missing_data", "no_evidence")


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
            if not isinstance(c, dict) or not _one_line(c.get("condition")):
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

    suggestions = items("suggestions", ("action", "addresses"))
    for i, s in enumerate(suggestions, 1):
        s["id"] = i
    coverage = []
    raw = data.get("coverage") or []
    if isinstance(raw, dict):  # compact form: {"C1": "no_change", "C2": "change 1 3", ...}
        for key, value in raw.items():
            m = re.fullmatch(r"\s*C?\s*(\d+)\s*", str(key), re.IGNORECASE)
            words = _one_line(value).lower().replace(",", " ").split()
            if not m or not words:
                continue
            status = words[0]
            coverage.append({"item": "", "index": int(m.group(1)),
                             "status": status if status in COVERAGE_STATUSES else "no_evidence",
                             "suggestions": _cites([w.lstrip("#") for w in words[1:]]), "note": ""})
    else:
        for x in raw:
            if isinstance(x, dict) and _one_line(x.get("item")):
                status = _one_line(x.get("status")).lower()
                coverage.append({"item": _one_line(x.get("item")), "index": None,
                                 "status": status if status in COVERAGE_STATUSES else "no_evidence",
                                 "suggestions": _cites(x.get("suggestions") or []), "note": _one_line(x.get("note"))})
    return {
        "direct_answer": {"text": _one_line(data.get("direct_answer")), "cites": _cites(data.get("direct_answer_cites") or [])},
        "suggestions": suggestions,
        "to_verify": items("to_verify"),
        "missing_data": [_one_line(x) for x in data.get("missing_data") or [] if _one_line(x)],
        "in_line": _one_line(data.get("in_line")),
        "coverage": coverage,
        "key_evidence": items("key_evidence"),
        "caveats": [_one_line(x) for x in data.get("caveats") or [] if _one_line(x)],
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
    """What a passage can be checked against: its text and its own year / page / grade."""
    return " ".join(str(x) for x in (p.get("text"), p.get("year"), p.get("page_label"), p.get("page"),
                                      p.get("cor"), p.get("loe")) if x)


def check_answer(answer: dict, passages: dict[int, dict], eligible: set[int], letter: str) -> tuple[dict, list[str]]:
    """The answer without what its sources do not back, and why each removed statement was removed:
      suggestions   must cite at least one ELIGIBLE recommendation; every citation must exist; every number
                    must be in a cited passage or the letter
      to verify, key evidence, direct answer: citations must exist; numbers in the cited passages or the letter
      in line       numbers in the letter
      missing data, caveats: numbers somewhere in the evidence or the letter
    Coverage entries that pointed only to removed suggestions become "no verified recommendation"."""
    removed = []

    def ok(text, cites, need_eligible=False, letter_only=False):
        if any(c not in passages for c in cites):
            return "cites a passage that does not exist"
        if need_eligible and not any(c in eligible for c in cites):
            return "no cited recommendation whose conditions the patient meets"
        sources = [letter] + ([] if letter_only else [passage_text(passages[c]) for c in cites])
        bad = unsupported_numbers(text, sources)
        return f"numbers not in its sources: {', '.join(sorted(bad))}" if bad else ""

    kept = []
    for s in answer["suggestions"]:
        why = ok(f"{s['action']} {s['addresses']}", s["cites"], need_eligible=True)
        (removed.append(f"suggestion '{s['action'][:60]}': {why}") if why else kept.append(s))
    answer["suggestions"] = kept
    for key in ("to_verify", "key_evidence"):
        kept = []
        for x in answer[key]:
            why = ok(x["text"], x["cites"])
            if not why and key == "key_evidence" and not x["cites"]:
                why = "no citation"
            (removed.append(f"{key} '{x['text'][:60]}': {why}") if why else kept.append(x))
        answer[key] = kept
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
    for key in ("missing_data", "caveats"):
        kept = []
        for x in answer[key]:
            bad = unsupported_numbers(x, everything)
            (removed.append(f"{key} '{x[:60]}': numbers not in the evidence or the letter") if bad else kept.append(x))
        answer[key] = kept
    _fix_coverage(answer)
    return answer, removed


def _fix_coverage(answer: dict):
    ids = {s["id"] for s in answer["suggestions"]}
    for c in answer["coverage"]:
        if c["status"] == "change":
            c["suggestions"] = [i for i in c["suggestions"] if i in ids]
            if not c["suggestions"]:
                c["status"], c["note"] = "no_evidence", "no verified recommendation"


def statements_to_verify(answer: dict) -> list[dict]:
    """[{"id", "text", "cites"}] for the LLM verification: suggestions (S1..), to verify (V1..), key evidence
    (K1..) and the direct answer (D)."""
    out = [{"id": f"S{s['id']}", "text": f"{s['action']} (addresses: {s['addresses']})", "cites": s["cites"]}
           for s in answer["suggestions"]]
    out += [{"id": f"V{i}", "text": x["text"], "cites": x["cites"]} for i, x in enumerate(answer["to_verify"], 1)]
    out += [{"id": f"K{i}", "text": x["text"], "cites": x["cites"]} for i, x in enumerate(answer["key_evidence"], 1)]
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
    answer["to_verify"] = [x for i, x in enumerate(answer["to_verify"], 1) if passes(f"V{i}", f"to_verify '{x['text'][:60]}'")]
    answer["key_evidence"] = [x for i, x in enumerate(answer["key_evidence"], 1)
                              if passes(f"K{i}", f"key_evidence '{x['text'][:60]}'")]
    if answer["direct_answer"]["text"] and not passes("D", "direct answer"):
        answer["direct_answer"] = {"text": "", "cites": []}
    _fix_coverage(answer)
    return answer, removed


# ── Rendering ──────────────────────────────────────────────────────────────────────────────────────────────
_COVERAGE_LABEL = {"change": "change suggested", "no_change": "no change", "missing_data": "needs data",
                   "no_evidence": "no verified recommendation in the library"}


def _cite_text(cites: list[int]) -> str:
    return (" " + "".join(f"[{c}]" for c in cites)) if cites else ""


def source_line(n: int, p: dict) -> str:
    """"[n] <source> (<year>), p.<page>, <grade>" from the passage itself, never from the LLM."""
    page = p.get("page_label") or p.get("page")
    grade = ""
    m = re.match(r"Recommendation \(([^)]*)\)", p.get("text") or "")
    if m:
        grade = f", {m.group(1)}"
    year = f" ({p['year']})" if p.get("year") else ""
    return f"[{n}] {p.get('source', '')}{year}, p.{page}{grade}"


def render(answer: dict, passages: dict[int, dict], checklist: list[dict], removed: int) -> str:
    """The answer as markdown, with a source list for every passage it cites."""
    parts, cited = [], []

    def cite(cs):
        for c in cs:
            if c not in cited:
                cited.append(c)
        return _cite_text(cs)

    d = answer["direct_answer"]
    if d["text"]:
        parts.append("### Answer\n" + d["text"] + cite(d["cites"]))
    if answer["suggestions"]:
        lines = [f"{i}. {s['action']}" + (f" (addresses: {s['addresses']})" if s["addresses"] else "") + cite(s["cites"])
                 for i, s in enumerate(answer["suggestions"], 1)]
        parts.append("### Suggested changes and gaps\n" + "\n".join(lines))
    else:
        parts.append("### Suggested changes and gaps\nNo change could be recommended from the library with its "
                     "conditions confirmed in the letter.")
    if answer["to_verify"]:
        parts.append("### To verify\n" + "\n".join(f"- {x['text']}{cite(x['cites'])}" for x in answer["to_verify"]))
    if answer["missing_data"]:
        parts.append("### Missing data\n" + "\n".join(f"- {x}" for x in answer["missing_data"]))
    if answer["in_line"]:
        parts.append("### Already in line with the current plan\n" + answer["in_line"])
    by_text = {c["item"].lower(): c for c in answer["coverage"] if c["item"]}
    by_index = {c["index"]: c for c in answer["coverage"] if c.get("index")}
    shown = {s["id"]: i for i, s in enumerate(answer["suggestions"], 1)}  # suggestion id -> number shown
    if checklist:
        lines = []
        for i, item in enumerate(checklist, 1):
            c = by_index.get(i) or by_text.get(item["text"].lower())
            status = _COVERAGE_LABEL[c["status"]] if c else "not addressed"
            refs = "".join(f" #{shown[i]}" for i in (c or {}).get("suggestions") or [] if i in shown)
            note = f" - {c['note']}" if c and c.get("note") else ""
            lines.append(f"- {item['text']} ({item['type']}): {status}{refs}{note}")
        parts.append("### Letter items checked\n" + "\n".join(lines))
    if answer["key_evidence"]:
        parts.append("### Key evidence\n" + "\n".join(f"- {x['text']}{cite(x['cites'])}" for x in answer["key_evidence"]))
    if answer["caveats"]:
        parts.append("### Caveats\n" + "\n".join(f"- {x}" for x in answer["caveats"]))
    if cited:
        parts.append("### Sources\n" + "\n".join(source_line(n, passages[n]) for n in sorted(cited) if n in passages))
    if removed:
        parts.append(f"_{removed} statement(s) left out because they could not be verified against the cited "
                     "sources and the letter._")
    return "\n\n".join(parts)
