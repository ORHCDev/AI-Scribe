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


def answer_json(**overrides):
    data = {
        "direct_answer": "", "direct_answer_cites": [],
        "suggestions": [{"action": "Continue GDMT", "addresses": "LVEF improved from 30% to 55%", "cites": [1]},
                        {"action": "Reduce spironolactone to 12.5 mg", "addresses": "Spironolactone 50 mg", "cites": [1]},
                        {"action": "Review ivabradine", "addresses": "Ivabradine 5 mg daily", "cites": [3]}],
        "to_verify": [{"text": "Ivabradine needs sinus rhythm and LVEF 35% or less", "cites": [3]}],
        "missing_data": ["Resting heart rate"],
        "in_line": "Apixaban 5 mg twice daily continued",
        "coverage": [{"item": "Ivabradine 5 mg daily", "status": "change", "suggestions": [3]},
                     {"item": "Spironolactone 50 mg daily", "status": "change", "suggestions": [2]}],
        "key_evidence": [{"text": "Anticoagulation when annual stroke risk is 2% or greater", "cites": [2]}],
        "caveats": ["Trial populations had LVEF 40% or less"],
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
    assert [s["action"] for s in answer["suggestions"]] == ["Continue GDMT"]
    # 12.5 mg is in no source; [3] is not an eligible recommendation
    assert any("12.5" in r for r in removed) and any("conditions the patient meets" in r for r in removed)
    assert len(answer["to_verify"]) == 1 and len(answer["key_evidence"]) == 1
    # coverage that pointed only to removed suggestions no longer says "change"
    assert all(c["status"] != "change" for c in answer["coverage"])


def test_citation_to_a_missing_passage_is_dropped():
    answer = checks.parse_answer(answer_json(key_evidence=[{"text": "Something", "cites": [9]}]))
    answer, removed = checks.check_answer(answer, PASSAGES, eligible={1}, letter=LETTER)
    assert answer["key_evidence"] == [] and any("does not exist" in r for r in removed)


def test_uncited_free_text_numbers_must_be_somewhere_in_the_evidence():
    answer = checks.parse_answer(answer_json(caveats=["Trials enrolled 12345 patients"], missing_data=["Potassium"]))
    answer, _ = checks.check_answer(answer, PASSAGES, eligible={1}, letter=LETTER)
    assert answer["caveats"] == [] and answer["missing_data"] == ["Potassium"]


def test_verification_keeps_only_supported_and_fitting_statements():
    answer = checks.parse_answer(answer_json())
    answer, _ = checks.check_answer(answer, PASSAGES, eligible={1}, letter=LETTER)
    reply = json.dumps({"results": [{"id": "S1", "supported": True, "fits_patient": True},
                                    {"id": "V1", "supported": False, "fits_patient": True, "reason": "added"}]})
    answer, removed = checks.apply_verification(answer, reply)
    assert len(answer["suggestions"]) == 1 and answer["to_verify"] == []
    assert answer["key_evidence"] == []  # K1 not mentioned in the reply: not verified
    assert len(removed) == 2


def test_failed_verification_keeps_nothing():
    answer = checks.parse_answer(answer_json())
    answer, _ = checks.check_answer(answer, PASSAGES, eligible={1}, letter=LETTER)
    answer, removed = checks.apply_verification(answer, None)
    assert answer["suggestions"] == [] and answer["to_verify"] == [] and answer["key_evidence"] == []


def test_render_lists_sources_from_the_passages_and_every_checklist_item():
    answer = checks.parse_answer(answer_json())
    answer, removed = checks.check_answer(answer, PASSAGES, eligible={1}, letter=LETTER)
    answer["coverage"].append({"item": "LVEF improved from 30% to 55%", "status": "change", "suggestions": [1],
                               "note": ""})
    checklist = [{"type": "result", "text": "LVEF improved from 30% to 55%"},
                 {"type": "symptom", "text": "dizzy on standing"}]
    md = checks.render(answer, PASSAGES, checklist, len(removed))
    assert "1. Continue GDMT" in md
    assert "[1] 2022 AHA/ACC/HFSA Heart Failure Guideline (2022), p.e895, COR 1, LOE B-R" in md
    assert "dizzy on standing (symptom): not addressed" in md
    assert "LVEF improved from 30% to 55% (result): change suggested #1" in md
    assert f"{len(removed)} statement(s) left out" in md
    assert "12.5" not in md


def test_no_suggestion_says_so():
    answer = checks.parse_answer(answer_json(suggestions=[], coverage=[]))
    md = checks.render(answer, PASSAGES, [], 0)
    assert "No change could be recommended" in md


def test_coverage_points_to_the_number_shown_after_removals():
    answer = checks.parse_answer(answer_json(
        suggestions=[{"action": "Take 999 mg", "addresses": "x", "cites": [1]},
                     {"action": "Continue GDMT", "addresses": "LVEF improved from 30% to 55%", "cites": [1]}],
        coverage=[{"item": "LVEF improved from 30% to 55%", "status": "change", "suggestions": [2]}]))
    answer, removed = checks.check_answer(answer, PASSAGES, eligible={1}, letter=LETTER)
    md = checks.render(answer, PASSAGES, [{"type": "result", "text": "LVEF improved from 30% to 55%"}], len(removed))
    assert "1. Continue GDMT" in md and "change suggested #1" in md


def test_reply_cut_off_by_the_length_limit_keeps_its_complete_part():
    cut = ('{"suggestions": [{"action": "Continue GDMT", "addresses": "LVEF improved", "cites": [1]}], '
           '"coverage": {"C1": "change 1", "C2": "no_change"}, "key_evidence": [{"text": "Recommendation (COR')
    answer = checks.parse_answer(cut)
    assert answer is not None and answer["suggestions"][0]["action"] == "Continue GDMT"
    assert answer["key_evidence"] == []
    # an escaped quote inside a string does not end it; the cut-off {"y": ...} is dropped
    assert (checks.parse_json(r'{"a": "say \"hi\" }", "b": [1, 2], "c": [{"x": 1}, {"y": "z')
            == {"a": 'say "hi" }', "b": [1, 2], "c": [{"x": 1}]})
    assert checks.parse_json("no json at all") is None


def test_compact_coverage_by_checklist_number():
    answer = checks.parse_answer(answer_json(coverage={"C1": "change 1", "C2": "no_change", "C3": "missing_data"}))
    answer, removed = checks.check_answer(answer, PASSAGES, eligible={1}, letter=LETTER)
    checklist = [{"type": "result", "text": "LVEF improved from 30% to 55%"},
                 {"type": "medication", "text": "Apixaban 5 mg twice daily"},
                 {"type": "symptom", "text": "dizzy on standing"},
                 {"type": "medication", "text": "Ivabradine 5 mg daily"}]
    md = checks.render(answer, PASSAGES, checklist, len(removed))
    assert "LVEF improved from 30% to 55% (result): change suggested #1" in md
    assert "Apixaban 5 mg twice daily (medication): no change" in md
    assert "dizzy on standing (symptom): needs data" in md
    assert "Ivabradine 5 mg daily (medication): not addressed" in md
