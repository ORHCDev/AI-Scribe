"""
Evidence Rag checks (no models): what cannot be checked against the letter and the cited passages is left out.
"""

import json

from chatbot.RAG import evidence_checks as checks

LETTER = ("65 yo woman with non-ischemic cardiomyopathy, LVEF improved from 30% to 55%. Paroxysmal atrial "
          "fibrillation. Medications: Apixaban 5 mg twice daily, Ivabradine 5 mg daily, Spironolactone 50 mg daily.")

PASSAGES = {
    1: {"source": "2022 AHA/ACC/HFSA Heart Failure Guideline", "year": 2022, "page_label": "e895",
        "text": "Recommendation (COR 1, LOE B-R): In patients with HFimpEF after treatment, GDMT should be continued "
                "to prevent relapse of HF and LV dysfunction."},
    2: {"source": "2023 ACC/AHA AF Guideline", "year": 2023, "page_label": "e40",
        "text": "Recommendation (COR 1, LOE A): In patients with AF and an estimated annual stroke risk of 2% or "
                "greater, anticoagulation is recommended."},
    3: {"source": "2022 AHA/ACC/HFSA Heart Failure Guideline", "year": 2022, "page_label": "e900",
        "text": "Ivabradine can be beneficial in HFrEF with LVEF 35% or less, in sinus rhythm with a resting heart "
                "rate of 70 bpm or more on maximally tolerated beta blocker."},
}


GDMT = {"action": "Start GDMT review", "addresses": "LVEF improved from 30% to 55%",
        "reason": "HFimpEF: GDMT continued to prevent relapse", "verify": "", "cites": [1]}


def answer_json(**overrides):
    data = {
        "direct_answer": "", "direct_answer_cites": [],
        "suggestions": [GDMT,
                        {"action": "Reduce spironolactone to 12.5 mg", "addresses": "Spironolactone 50 mg", "cites": [1]},
                        {"action": "Review ivabradine", "addresses": "Ivabradine 5 mg daily", "cites": [3]}],
        "missing_data": ["Resting heart rate"],
        "in_line": "Apixaban 5 mg twice daily continued"
    }
    data.update(overrides)
    return json.dumps(data)


def test_parse_plan():
    checklist, queries = checks.parse_plan(
        '```json {"checklist": [{"type": "symptom", "text": "dizzy on standing"}, {"type": "x", "text": "bad"}],'
        ' "queries": ["a b", "A B", "c d"]}```', 6)
    assert checklist == [{"type": "symptom", "text": "dizzy on standing"}]
    assert queries == ["a b", "c d"]
    assert checks.parse_plan("not json", 6) == ([], [])


def test_quote_must_be_in_the_letter():
    assert checks.quote_in_letter("LVEF improved from 30% to 55%", LETTER)
    assert checks.quote_in_letter("paroxysmal atrial fibrillation", LETTER)
    assert not checks.quote_in_letter("persistent atrial fibrillation", LETTER)
    assert not checks.quote_in_letter("in sinus rhythm", LETTER)
    # words of the letter picked from far apart are not a quote
    assert not checks.quote_in_letter("woman twice daily", LETTER)


def test_rec_statuses_from_checked_quotes():
    reply = json.dumps({"recommendations": [
        {"n": 1, "conditions": [{"condition": "HFimpEF", "status": "met", "evidence": "LVEF improved from 30% to 55%"}]},
        # "met" with a quote the letter does not contain counts as unknown
        {"n": 2, "conditions": [{"condition": "AF", "status": "met", "evidence": "Paroxysmal atrial fibrillation"},
                                {"condition": "stroke risk 2%", "status": "met", "evidence": "high stroke risk"}]},
        {"n": 3, "conditions": [{"condition": "LVEF 35% or less", "status": "not_met",
                                 "evidence": "LVEF improved from 30% to 55%"}]},
    ]})
    s = checks.rec_statuses(reply, [1, 2, 3, 4], LETTER)
    assert [s[n]["status"] for n in (1, 2, 3, 4)] == [checks.ELIGIBLE, checks.UNKNOWN, checks.EXCLUDED, checks.UNKNOWN]
    assert s[2]["conditions"][1]["status"] == "unknown"
    assert all(v["status"] == checks.UNKNOWN for v in checks.rec_statuses("not json", [1, 2], LETTER).values())


def test_numbers_ignore_citations_names_and_point_scores():
    assert checks.numbers("Start SGLT2 inhibitor [3] after PCSK9; CHA2DS2-VASc score of 3") == set()
    assert checks.numbers("rosuvastatin 20 mg, LDL-C < 1.8 mmol/L") == {"20.0", "1.8"}
    assert checks.unsupported_numbers("target 1.8 and 55%", ["LDL-C below 1.8", "LVEF 55%"]) == set()


def test_check_answer_drops_what_its_sources_do_not_back():
    answer = checks.parse_answer(answer_json())
    answer, removed = checks.check_answer(answer, PASSAGES, eligible={1}, letter=LETTER)
    # kept: cites the eligible [1], numbers in the letter
    assert [s["action"] for s in answer["suggestions"]] == ["Start GDMT review"]
    # 12.5 mg is in no source; [3] is neither eligible nor a recommendation with unconfirmed conditions
    assert any("12.5" in r for r in removed) and any("may meet" in r for r in removed)


def test_suggestion_that_only_continues_the_plan_goes_to_in_line():
    answer = checks.parse_answer(answer_json(suggestions=[{**GDMT, "action": "Continue GDMT"}, GDMT]))
    answer, _ = checks.check_answer(answer, PASSAGES, eligible={1}, letter=LETTER)
    assert [s["action"] for s in answer["suggestions"]] == ["Start GDMT review"]
    assert answer["in_line"] == "Apixaban 5 mg twice daily continued; Continue GDMT."


def test_unconfirmed_recommendation_becomes_a_suggestion_with_what_to_verify():
    answer = checks.parse_answer(answer_json())
    answer, removed = checks.check_answer(answer, PASSAGES, eligible={1}, letter=LETTER,
                                          unconfirmed={3: ["sinus rhythm", "resting heart rate 70 bpm or more"]})
    ivabradine = [s for s in answer["suggestions"] if s["action"] == "Review ivabradine"][0]
    # added by code, so a suggestion from an unconfirmed recommendation never reads as confirmed
    assert ivabradine["verify"] == "Confirm in the chart: sinus rhythm; resting heart rate 70 bpm or more"
    assert answer["suggestions"][0]["verify"] == ""


def test_numbers_in_the_reason_are_checked_too():
    answer = checks.parse_answer(answer_json(suggestions=[
        {"action": "Start GDMT review", "addresses": "LVEF", "reason": "cuts relapse by 44%", "cites": [1]}]))
    answer, removed = checks.check_answer(answer, PASSAGES, eligible={1}, letter=LETTER)
    assert answer["suggestions"] == [] and any("44" in r for r in removed)


def test_citation_to_a_missing_passage_is_dropped():
    answer = checks.parse_answer(answer_json(suggestions=[
        {"action": "Start GDMT review", "addresses": "LVEF", "reason": "trial support", "cites": [1, 9]}]))
    answer, removed = checks.check_answer(answer, PASSAGES, eligible={1}, letter=LETTER)
    assert answer["suggestions"] == [] and any("does not exist" in r for r in removed)


def test_uncited_free_text_numbers_must_be_somewhere_in_the_evidence():
    answer = checks.parse_answer(answer_json(missing_data=["Potassium", "LDL above 12345"]))
    answer, _ = checks.check_answer(answer, PASSAGES, eligible={1}, letter=LETTER)
    assert answer["missing_data"] == ["Potassium"]


def test_verification_keeps_only_supported_and_fitting_statements():
    answer = checks.parse_answer(answer_json())
    answer, _ = checks.check_answer(answer, PASSAGES, eligible={1}, letter=LETTER)
    assert "Reason: HFimpEF" in checks.statements_to_verify(answer)[0]["text"]
    answer["suggestions"].append({**answer["suggestions"][0], "id": 9, "action": "Something else"})
    reply = json.dumps({"results": [{"id": "S1", "supported": True, "fits_patient": True}]})
    answer, removed = checks.apply_verification(answer, reply)
    assert [s["action"] for s in answer["suggestions"]] == ["Start GDMT review"]  # S9 not in the reply: not verified
    assert len(removed) == 1


def test_failed_verification_keeps_nothing():
    answer = checks.parse_answer(answer_json())
    answer, _ = checks.check_answer(answer, PASSAGES, eligible={1}, letter=LETTER)
    answer, removed = checks.apply_verification(answer, None)
    assert answer["suggestions"] == []


def test_render_puts_reason_and_verify_under_each_suggestion_and_sources_in_the_list():
    answer = checks.parse_answer(answer_json())
    answer, removed = checks.check_answer(answer, PASSAGES, eligible={1}, letter=LETTER,
                                          unconfirmed={3: ["sinus rhythm"]})
    md, sources = checks.render(answer, PASSAGES)
    assert ("1. Start GDMT review [1]\n   Why: HFimpEF: GDMT continued to prevent relapse\n"
            "2. Review ivabradine [2]\n   To verify: Confirm in the chart: sinus rhythm") in md
    # sources are not written in the answer; they go to the collapsible list, renumbered in order of use
    assert "Sources" not in md and "Letter items" not in md and "To verify\n" not in md
    assert [s["id"] for s in sources] == ["[1] 2022 AHA/ACC/HFSA Heart Failure Guideline (2022)",
                                          "[2] 2022 AHA/ACC/HFSA Heart Failure Guideline (2022)"]
    assert "Key evidence" not in md and "Caveats" not in md
    assert sources[0]["data_type"] == "p.e895, COR 1, LOE B-R" and sources[0]["source_type"] == "guideline"
    assert "left out" not in md  # what was removed is only in the console
    assert "12.5" not in md


def test_no_suggestion_says_so():
    answer = checks.parse_answer(answer_json(suggestions=[]))
    md, _ = checks.render(answer, PASSAGES)
    assert "No change could be recommended" in md


def test_reply_cut_off_by_the_length_limit_keeps_its_complete_part():
    cut = ('{"suggestions": [{"action": "Continue GDMT", "addresses": "LVEF improved", "cites": [1]}], '
           '"in_line": "Apixaban continued", "missing_data": ["LDL-C"], "extra": [{"text": "Recommendation (COR')
    answer = checks.parse_answer(cut)
    assert answer is not None and answer["suggestions"][0]["action"] == "Continue GDMT"
    assert answer["missing_data"] == ["LDL-C"] and answer["in_line"] == "Apixaban continued"
    # an escaped quote inside a string does not end it; the cut-off {"y": ...} is dropped
    assert (checks.parse_json(r'{"a": "say \"hi\" }", "b": [1, 2], "c": [{"x": 1}, {"y": "z')
            == {"a": 'say "hi" }', "b": [1, 2], "c": [{"x": 1}]})
    assert checks.parse_json("no json at all") is None


def test_citations_inside_the_text_get_the_shown_numbers():
    answer = checks.parse_answer(answer_json(suggestions=[
        {**GDMT, "reason": "GDMT prevents relapse [1, 3]; see also [9]", "verify": "heart rate [3]"}]))
    answer, _ = checks.check_answer(answer, PASSAGES, eligible={1}, letter=LETTER)
    md, sources = checks.render(answer, PASSAGES)
    # [1] is shown as [1], passage 3 becomes [2], the missing [9] is dropped
    assert "Why: GDMT prevents relapse [1][2]; see also" in md and "To verify: heart rate [2]" in md
    assert len(sources) == 2


def test_compact_conditions_and_category_names():
    reply = json.dumps({"recommendations": [
        {"n": 1, "conditions": [["HFimpEF", "met", "LVEF improved from 30% to 55%"], ["risk category", "unknown", ""]]},
        {"n": 2, "conditions": [["laboratory threshold", "unknown", ""]]}]})
    s = checks.rec_statuses(reply, [1, 2], LETTER)
    # a category name is not a condition: [1] is eligible, [2] has no real condition and stays unknown
    assert s[1]["status"] == checks.ELIGIBLE and len(s[1]["conditions"]) == 1
    assert s[2]["status"] == checks.UNKNOWN
