"""Each RCT's enrolment criteria as a list (trial_criteria.yaml, next to this file), given to the trial criteria
check in place of the passages of the trial's paper.

The check used to pull the criteria out of two passages per trial on every question, which went wrong in ways the
same list does not: one item of an "at least one of" list was taken as required (SPRINT ruled out for "age 75 or
older" in a 65-year-old), table headings and baseline rows were taken as criteria (STEP-HFpEF), and an inclusion
cut off before "Key exclusion criteria" was called an exclusion (SUSTAIN-6). On 8 letters the list cut wrong
exclusions from about 12 to about 4 at the same time per question.

A trial without an entry (one added to the library later) is still checked from its passages."""
import logging
import os
import re
import threading

import yaml

CRITERIA_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "trial_criteria.yaml")

_CRITERIA, _LOCK = None, threading.Lock()
# A checked criterion is marked as the list item that has at least this share of its words
LISTED_MIN_OVERLAP = 0.8
_WORD_RE = re.compile(r"[a-z]{4,}|\d+(?:\.\d+)?")
_STOP = {"with", "have", "patients", "patient", "history", "than", "least", "more", "less", "were", "that", "from",
         "within", "before", "after", "years", "level"}


def load(path: str = CRITERIA_FILE) -> dict:
    """{source: entry} from the yaml; {} when the file is missing or unreadable (the passages are used)."""
    try:
        with open(path, encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
        return data if isinstance(data, dict) else {}
    except (OSError, yaml.YAMLError) as e:
        logging.warning("Trial criteria file not read (%s): trials are checked from their passages", e)
        return {}


def criteria() -> dict:
    """The criteria of every trial that has an entry, read once."""
    global _CRITERIA
    with _LOCK:
        if _CRITERIA is None:
            _CRITERIA = load()
        return _CRITERIA


def entry(source: str) -> dict | None:
    """One trial's entry, or None when it has none (or no inclusion or exclusion criteria to check)."""
    e = criteria().get(source)
    if isinstance(e, dict) and (e.get("inclusion") or e.get("exclusion")):
        return e
    return None


def block_lines(source: str) -> list[str] | None:
    """The lines that stand for a trial's passages in the criteria check, or None without an entry."""
    e = entry(source)
    if e is None:
        return None
    # no population line: the check wrote "Black adults with ..." or "without diabetes or prior stroke" as criteria
    lines = [f"  Inclusion: {x}" for x in e.get("inclusion") or []]
    lines += [f"  Exclusion: {x}" for x in e.get("exclusion") or []]
    return lines


def _words(text) -> set[str]:
    return set(_WORD_RE.findall(str(text).lower())) - _STOP


def direction(criteria: list, source: str) -> list:
    """The checked criteria ([criterion, kind, ...]) of a trial with a list, each marked "inclusion" or "exclusion"
    as the list item it shares most words with (at least LISTED_MIN_OVERLAP of its words; left as written when
    an inclusion and an exclusion match it equally, or nothing does). The check sometimes wrote an item as the
    opposite: "unable to take statins" as an exclusion of CLEAR Outcomes ruled out a statin-intolerant patient.
    The share is high because the check also wrote criteria the list does not have ("stage D heart failure" for
    CASTLE-AF): at 0.5 those took the direction of a list item that only shared "heart failure"."""
    e = entry(source)
    if e is None:
        return criteria
    items = [(_words(x), kind) for kind in ("inclusion", "exclusion") for x in e.get(kind) or []]
    out = []
    for c in criteria:
        if isinstance(c, list) and len(c) >= 2:
            words = _words(c[0])
            shares = {}
            for item, kind in items if words else []:
                shares[kind] = max(shares.get(kind, 0.0), len(words & item) / len(words))
            best = max(shares.values(), default=0.0)
            kinds = [k for k, v in shares.items() if v == best]
            if best >= LISTED_MIN_OVERLAP and len(kinds) == 1:
                c = [c[0], kinds[0]] + list(c[2:])
        out.append(c)
    return out
