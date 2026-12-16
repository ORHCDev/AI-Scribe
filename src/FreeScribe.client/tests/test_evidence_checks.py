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


TRIAL_PASSAGES = {
    1: {"source": "RCT CASTLE AF for AF and CHF 2018", "year": 2018, "page": 417, "doc_type": "study",
        "text": "Patients with symptomatic paroxysmal or persistent AF, LVEF of 35% or less and an ICD were "
                "randomly assigned to catheter ablation or medical therapy."},
    2: {"source": "RCT CASTLE AF for AF and CHF 2018", "year": 2018, "page": 420, "doc_type": "study",
        "text": "The primary end point occurred in 28.5% of the ablation group and 44.6% of the medical-therapy group."},
    3: {"source": "RCT COAPT for MR 2018", "year": 2018, "page": 1, "doc_type": "study",
        "text": "Patients with heart failure and moderate-to-severe or severe secondary mitral regurgitation."},
}
TRIAL_CANDIDATES = {1: {"source": "RCT CASTLE AF for AF and CHF 2018", "passages": [1, 2]},
                    2: {"source": "RCT COAPT for MR 2018", "passages": [3]}}


def test_trials_keep_own_citations_and_add_what_to_confirm():
    reply = json.dumps({"trials": [
        {"n": 1, "name": "CASTLE-AF", "what": "Ablation vs drugs in AF with LVEF 35% or less; 28.5% vs 44.6%.",
         "why_fit": "The patient has paroxysmal atrial fibrillation.", "cites": [1, 2]},
        {"n": 2, "name": "COAPT", "what": "TEER for secondary MR.", "why_fit": "MR", "cites": [1]},  # not its paper
        {"n": 9, "name": "Invented", "what": "x", "why_fit": "y", "cites": [1]},
        {"n": 1, "name": "CASTLE-AF", "what": "x", "why_fit": "y", "cites": [1]}]})
    trials, removed = checks.check_trials(checks.parse_trials(reply), TRIAL_CANDIDATES, TRIAL_PASSAGES, LETTER,
                                          {1: ["an ICD"]})
    assert [t["name"] for t in trials] == ["CASTLE-AF"] and trials[0]["confirm"] == "an ICD"
    # COAPT citing a CASTLE-AF passage: taken as CASTLE-AF (from its citation), already listed; the invented
    # trial too; a citation mixing two trials is not from one trial
    assert sum("listed twice" in r for r in removed) == 3


def test_trial_name_must_match_the_paper_it_cites():
    reply = json.dumps({"trials": [{"n": 2, "name": "PARTNER", "what": "x", "why_fit": "y", "cites": [3]},
                                   {"n": 1, "name": "CASTLE AF", "what": "x", "why_fit": "y", "cites": [1, 3]}]})
    trials, removed = checks.check_trials(checks.parse_trials(reply), TRIAL_CANDIDATES, TRIAL_PASSAGES, LETTER, {})
    assert trials == [] and any("name does not match" in r for r in removed)
    assert any("not from this trial" in r for r in removed)


def test_trial_numbers_must_be_in_its_paper_or_the_letter():
    reply = json.dumps({"trials": [{"n": 1, "name": "CASTLE-AF", "what": "Mortality fell by 38%.", "why_fit": "AF",
                                    "cites": [1, 2]}]})
    trials, removed = checks.check_trials(checks.parse_trials(reply), TRIAL_CANDIDATES, TRIAL_PASSAGES, LETTER, {})
    assert trials == [] and any("38" in r for r in removed)


def test_trial_render_and_verification():
    reply = json.dumps({"trials": [{"n": 1, "name": "CASTLE-AF", "what": "Ablation vs drugs [2].",
                                    "why_fit": "Paroxysmal atrial fibrillation.", "cites": [1]}]})
    trials, _ = checks.check_trials(checks.parse_trials(reply), TRIAL_CANDIDATES, TRIAL_PASSAGES, LETTER,
                                    {1: ["LVEF 35% or less"]})
    kept, removed, doubtful = checks.apply_trial_verification(trials, json.dumps({"results": [
        {"id": "T1", "supported": True, "fits_patient": True}]}), LETTER)
    assert len(kept) == 1 and not removed and not doubtful
    md, sources = checks.render_trials(kept, TRIAL_PASSAGES)
    assert ("1. CASTLE-AF [1]\n   What: Ablation vs drugs [2].\n   Why it fits: Paroxysmal atrial fibrillation.\n"
            "   To confirm: LVEF 35% or less") in md
    assert "not a fit" not in md
    assert [s["source_type"] for s in sources] == ["study", "study"]
    assert checks.apply_trial_verification(trials, None)[0] == []


def test_trial_not_a_fit_needs_a_letter_quote_and_is_left_to_the_doctor():
    reply = json.dumps({"trials": [{"n": 1, "name": "CASTLE-AF", "what": "Ablation vs drugs [2].",
                                    "why_fit": "Paroxysmal atrial fibrillation.", "cites": [1]}]})
    trials, _ = checks.check_trials(checks.parse_trials(reply), TRIAL_CANDIDATES, TRIAL_PASSAGES, LETTER, {})
    unquoted = json.dumps({"results": [{"id": "T1", "supported": True, "fits_patient": False,
                                        "reason": "already on the trial drug", "evidence": "not in the letter"}]})
    kept, _, doubtful = checks.apply_trial_verification(trials, unquoted, LETTER)
    assert len(kept) == 1 and not doubtful
    quote = LETTER.split(".")[0].strip()
    quoted = json.dumps({"results": [{"id": "T1", "supported": True, "fits_patient": False,
                                      "reason": "outside the trial", "evidence": quote}]})
    kept, _, doubtful = checks.apply_trial_verification(trials, quoted, LETTER)
    assert kept == [] and len(doubtful) == 1
    md, _ = checks.render_trials([], TRIAL_PASSAGES, doubtful)
    assert "Not decided, check by hand" in md and "may be outside the trial" in md


def test_trial_criteria_sign_is_set_by_code():
    conds = checks.criteria_as_conditions([
        ["LVEF 35% or less", "inclusion", "yes", "LVEF improved from 30% to 55%"],
        ["acute pulmonary edema", "exclusion", "no", "Lungs clear"],
        ["prior stroke", "exclusion", "yes", "stroke in 2020"],
        ["NYHA class II to IV", "inclusion", "unknown", ""],
        ["bad row", "maybe", "yes", ""]])
    assert [(c["condition"], c["status"]) for c in conds] == [
        ("LVEF 35% or less", "met"), ("no acute pulmonary edema", "met"),
        ("has prior stroke (exclusion)", "not_met"), ("NYHA class II to IV", "unknown")]


def test_trial_is_taken_from_its_citations_when_numbered_by_order():
    reply = json.dumps({"trials": [{"n": 1, "name": "COAPT", "what": "TEER for secondary MR.", "why_fit": "MR",
                                    "cites": [3]}]})
    trials, removed = checks.check_trials(checks.parse_trials(reply), TRIAL_CANDIDATES, TRIAL_PASSAGES, LETTER, {})
    assert [t["source"] for t in trials] == ["RCT COAPT for MR 2018"] and not removed


def test_trial_not_fit_reason_that_did_not_hold_is_left_to_the_doctor():
    passages = {1: {"source": "RCT CASTLE AF", "text": "NYHA class II to IV", "page": 2, "year": 2018, "doc_type": "study"}}
    undecided = [{"name": "RCT CASTLE AF", "condition": "NYHA class II to IV", "cites": [1]}]
    md, sources = checks.render_trials([], passages, undecided)
    assert "### Not decided, check by hand\n- RCT CASTLE AF: the letter does not settle NYHA class II to IV [1]" in md
    assert len(sources) == 1


def test_lifestyle_items_are_kept_in_the_checklist():
    checklist, _ = checks.parse_plan(json.dumps({"checklist": [{"type": "lifestyle", "text": "drinks 3 beers daily"},
                                                               {"type": "problem", "text": "atrial fibrillation"}],
                                                 "queries": ["alcohol atrial fibrillation"]}), 6)
    assert [c["type"] for c in checklist] == ["lifestyle", "problem"]


# Letter 2's checklist and the plan's queries in one of its runs
COVERAGE_CHECKLIST = [{"type": t, "text": x} for t, x in [
    ("problem", "HFrEF"), ("problem", "paroxysmal a-fib"), ("problem", "type II diabetes"),
    ("problem", "severe sleep apnea"), ("problem", "obese"), ("problem", "moderate mitral regurgitation"),
    ("symptom", "leg pain"), ("result", "EF 25-30%"), ("medication", "apixaban 5 mg b.i.d"),
    ("lifestyle", "continued alcohol use")]]
COVERAGE_QUERIES = ["guideline recommendations HFrEF atrial fibrillation management",
                    "pharmacological therapy HFrEF with type 2 diabetes and obesity",
                    "management of moderate mitral regurgitation in HFrEF"]


def test_uncovered_checklist_items_get_their_own_query():
    items = checks.uncovered_items(COVERAGE_CHECKLIST, COVERAGE_QUERIES)
    texts = [i["text"] for i in items]
    # covered: HFrEF, diabetes, obese (obesity), mitral regurgitation; medications are never checked
    assert "severe sleep apnea" in texts and "continued alcohol use" in texts and "leg pain" in texts
    assert not {"HFrEF", "type II diabetes", "obese", "moderate mitral regurgitation", "apixaban 5 mg b.i.d"} & set(texts)
    assert texts[0] == "continued alcohol use"  # lifestyle first
    queries = checks.coverage_queries(items, COVERAGE_CHECKLIST, 3)
    assert queries[0] == "alcohol reduction HFrEF"
    assert "obstructive sleep apnea treatment CPAP evaluation management" in queries
    assert len(queries) <= 3


def test_covered_checklist_needs_no_extra_query():
    queries = COVERAGE_QUERIES + ["sleep apnea treatment heart failure", "alcohol leg pain paroxysmal a-fib EF"]
    assert checks.uncovered_items(COVERAGE_CHECKLIST, queries) == []


def test_letter_shorthand_counts_as_covered():
    checklist = [{"type": "problem", "text": "HefREF"}, {"type": "problem", "text": "paroxysmal a-fib"},
                 {"type": "problem", "text": "severe sleep apnea"}]
    items = checks.uncovered_items(checklist, ["HFrEF atrial fibrillation management"])
    assert [i["text"] for i in items] == ["severe sleep apnea"]
    assert checks.coverage_queries(items, checklist, 3) == [
        "obstructive sleep apnea treatment CPAP evaluation management"]


def test_coverage_skips_the_main_condition_and_healthy_habits():
    checklist = [{"type": "problem", "text": "non-ischemic cardiomyopathy"},
                 {"type": "lifestyle", "text": "careful monitoring of water and salt intake"},
                 {"type": "lifestyle", "text": "smokes half a pack a day"}]
    items = checks.uncovered_items(checklist, ["heart failure improved ejection fraction"])
    assert checks.coverage_queries(items, checklist, 3) == ["smoking cessation non-ischemic cardiomyopathy"]


def test_fast_heart_rate_is_searched_as_tachycardia():
    checklist = [{"type": "problem", "text": "dyslipidemia"}, {"type": "symptom", "text": "Heart rate was 111 BPM"}]
    items = checks.uncovered_items(checklist, ["dyslipidemia LDL goal", "heart failure management"])
    assert checks.coverage_queries(items, checklist, 3) == ["sinus tachycardia evaluation management"]
    assert checks.uncovered_items(checklist, ["sinus tachycardia evaluation", "dyslipidemia"]) == []


def test_numbers_converted_between_units_are_supported():
    letter = "LDL - 4.38 mmol/L"
    assert checks.unsupported_numbers("LDL-C of 169 mg/dL", [letter]) == set()
    assert checks.unsupported_numbers("LDL-C of 1.8 mmol/L (70 mg/dL)", ["LDL-C <70 mg/dL"]) == set()
    assert checks.unsupported_numbers("LDL-C of 250 mg/dL", [letter]) == {"250.0"}


def test_treatment_the_patient_already_has_goes_to_in_line():
    letter = ("RISK FACTORS: obstructive sleep apnea treated with CPAP.\n"
              "MEDICATIONS:  Amlodipine 10 mg daily, Bisoprolol 2.5 mg daily, & Crestor 10 mg daily.")
    assert {"cpap", "amlodipine", "bisoprolol", "crestor"} <= checks.current_treatments(letter)
    answer = {"suggestions": [
        {"action": "Counsel the patient on the effectiveness of CPAP for blood pressure reduction"},
        {"action": "Consider stopping amlodipine given hypotension"},
        {"action": "Add ezetimibe to Crestor"},
        {"action": "Start CPAP"}], "in_line": "", "missing_data": []}
    moved = checks.move_already_done(answer, letter)
    assert moved == ["Counsel the patient on the effectiveness of CPAP for blood pressure reduction", "Start CPAP"]
    assert [s["action"] for s in answer["suggestions"]] == ["Consider stopping amlodipine given hypotension",
                                                             "Add ezetimibe to Crestor"]


def test_untreated_condition_is_not_a_current_treatment():
    letter = "Patient has severe sleep apnea (untreated). He is on his feet all day.\nMEDICATIONS:   Nil."
    assert checks.current_treatments(letter) == set()


def test_lab_values_are_covered_by_a_lipid_query():
    checklist = [{"type": "result", "text": "Cholesterol - 5.12 mmol/L"}, {"type": "result", "text": "HDL -1.06 mmol/L"},
                 {"type": "result", "text": "inferior Q waves"}]
    items = checks.uncovered_items(checklist, ["statin therapy indications intermediate risk LDL 3.42"])
    assert [i["text"] for i in items] == ["inferior Q waves"]


def test_missing_data_repeats_are_dropped():
    answer = checks.parse_answer(json.dumps({"suggestions": [], "missing_data": [
        "Presence of symptoms of hyponatremia", "Weight", "presence of symptoms of hyponatremia"]}))
    assert answer["missing_data"] == ["Presence of symptoms of hyponatremia", "Weight"]


def test_plan_queries_written_as_objects():
    reply = '{"checklist": [], "queries": [{"query": "statin intolerance"}, "AF anticoagulation"]}'
    assert checks.parse_plan(reply, 8)[1] == ["statin intolerance", "AF anticoagulation"]


def test_trial_criterion_without_yes_but_with_a_quote():
    conds = checks.criteria_as_conditions([["aged at least 18 years", "inclusion", "68 yo"],
                                           ["prior stroke", "exclusion", "had a stroke"],
                                           ["diagnosed hypertension", "inclusion", "treated hypertension",
                                            "treated hypertension"]])
    assert conds[0] == {"condition": "aged at least 18 years", "status": "met", "evidence": "68 yo"}
    assert conds[1]["status"] == "unknown"
    assert conds[2]["status"] == "met" and conds[2]["evidence"] == "treated hypertension"


def test_evidence_rag_prompts_format():
    """Every Evidence Rag prompt in the yaml fills with .format(): a stray brace makes the step fail silently."""
    import os
    from string import Formatter
    import yaml
    path = os.path.join(os.path.dirname(__file__), "..", "prompts", "chatbot_prompts.yaml")
    prompts = {k: v for k, v in yaml.safe_load(open(path, encoding="utf-8")).items() if k.startswith("evidence_rag")}
    assert prompts
    for key, text in prompts.items():
        fields = {f for _, f, _, _ in Formatter().parse(text) if f}
        text.format(**{f: "x" for f in fields})


def test_evidence_before_verdict_order():
    # the prompts ask for the evidence before the verdict; the older order still parses
    conds = checks.criteria_as_conditions([
        ["LVEF 35% or less", "inclusion", "LVEF is 25%", "yes"],
        ["prior stroke", "exclusion", "", "unknown"],
        ["aged 18 to 75", "inclusion", "68 yo", "no"],
        ["NYHA class II to IV", "inclusion", "unknown", ""]])
    assert conds[0] == {"condition": "LVEF 35% or less", "status": "met", "evidence": "LVEF is 25%"}
    assert conds[1]["status"] == "unknown" and conds[1]["evidence"] == ""
    assert conds[2] == {"condition": "aged 18 to 75", "status": "not_met", "evidence": "68 yo"}
    assert conds[3]["status"] == "unknown"
    letter = "LVEF is 25%. NYHA 2."
    text = '{"recommendations": [{"n": 1, "conditions": [["LVEF 40% or less", "LVEF is 25%", "met"], ' \
           '["NYHA class II to IV", "met", "NYHA 2"], ["on dialysis", "", "unknown"]]}]}'
    out = checks.rec_statuses(text, [1], letter)
    assert [c["status"] for c in out[1]["conditions"]] == ["met", "met", "unknown"]
    assert out[1]["conditions"][0]["evidence"] == "LVEF is 25%"
