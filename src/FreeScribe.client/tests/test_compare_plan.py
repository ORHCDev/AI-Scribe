"""
Logic of the "Compare Action Plan" prompt (no LLM, no Oscar, no UI): plan A from the result box,
plan B from the evidence chatbot's answer, and when either one can be offered.
"""

from types import SimpleNamespace

from utils import compare_plan, ebm


def answer(summary="Increase rosuvastatin to 20 mg daily.", demo="123", **extra):
    return SimpleNamespace(metadata={"evidence_summary": summary, "evidence_demo_no": demo, **extra})


def test_plan_b_is_the_evidence_summary():
    assert compare_plan.plan_b_from_result("evidence_search", answer(), "123") == \
        ("Increase rosuvastatin to 20 mg daily.", "")


def test_plan_b_is_one_line_without_extra_spaces():
    plan, _ = compare_plan.plan_b_from_result("evidence_search", answer("Add  ezetimibe\n10 mg. "), "123")
    assert plan == "Add ezetimibe 10 mg."


def test_no_plan_b_from_another_workflow():
    plan, reason = compare_plan.plan_b_from_result("oscar_search", answer(), "123")
    assert plan == "" and "oscar_search" in reason


def test_no_plan_b_without_a_summary():
    plan, reason = compare_plan.plan_b_from_result("evidence_search", answer(summary=""), "123")
    assert plan == "" and "no summary" in reason


def test_no_plan_b_for_another_patient():
    plan, reason = compare_plan.plan_b_from_result("evidence_search", answer(demo="999"), "123")
    assert plan == "" and "another patient" in reason


def test_no_plan_b_without_an_answer():
    assert compare_plan.plan_b_from_result("evidence_search", None, "123")[0] == ""


def test_plan_b_offered_only_when_ready_for_the_open_patient():
    state = compare_plan.new_state(123)
    assert "still being made" in compare_plan.plan_b_text(state, "123")[1]
    state.update(status=compare_plan.READY, plan_b="Plan B")
    assert compare_plan.plan_b_text(state, "123") == ("Plan B", "")
    assert compare_plan.plan_b_text(state, "456")[0] == ""
    assert compare_plan.plan_b_text({}, "123")[0] == ""
    state.update(status=compare_plan.FAILED, reason="the chatbot failed")
    assert compare_plan.plan_b_text(state, "123") == ("", "no evidence plan: the chatbot failed")


def test_plan_a_is_the_result_box_without_ebm_lines():
    box = f"{ebm.STATUS_PREFIX} Check: no LDL in 12 months\nStart Crestor 10 mg daily\nRecheck lipids in 3 months\n"
    assert compare_plan.plan_a_text(box) == ("Start Crestor 10 mg daily\nRecheck lipids in 3 months", "")


def test_no_plan_a_while_the_rules_run():
    box = f"{ebm.STATUS_PREFIX} Running the EBM rules and checking them against the chart...\n"
    plan, reason = compare_plan.plan_a_text(box)
    assert plan == "" and reason


def test_length_label_counts_like_aplan():
    assert compare_plan.length_label("a\nb") == f"4/{ebm.APLAN_MAX_CHARS} characters"  # newline saved as \r\n
    assert "too long" in compare_plan.length_label("x" * (ebm.APLAN_MAX_CHARS + 1))


def test_plan_b_section_is_added_once_at_the_bottom_and_never_saved_with_plan_a():
    box = "Start Crestor 10 mg daily\n[EBM] Check: no LDL\n"
    state = compare_plan.new_state("123")
    box = compare_plan.with_plan_b(box, compare_plan.plan_b_lines(state))
    assert box.endswith("Asking the evidence chatbot... (see the chat window)")
    state.update(status=compare_plan.READY, plan_b="Add ezetimibe 10 mg daily.")
    box = compare_plan.with_plan_b(box, compare_plan.plan_b_lines(state))
    assert box.count(compare_plan.PLAN_B_HEADER) == 1
    assert "Asking the evidence chatbot" not in box and "Add ezetimibe 10 mg daily." in box
    assert ebm.plan_from_result_box(box) == "Start Crestor 10 mg daily"


def test_plan_b_section_says_why_there_is_none():
    state = compare_plan.new_state("123")
    state.update(status=compare_plan.FAILED, reason="the chatbot failed")
    assert compare_plan.plan_b_lines(state) == [f"{ebm.STATUS_PREFIX}   No plan B: the chatbot failed"]


def test_save_both_script_adds_plan_b_as_aplanb_before_submit():
    js = compare_plan.save_both_js()
    assert js is not None
    assert "var planB = arguments[4];" in js and '"m$APLANB#value"' in js
    assert js.index("extra.value = planB") < js.index("submit.click()")
    assert ebm.EBM_FRAME_JS.count("APLANB") == 0  # the EBM prompt's own script is unchanged


def test_latest_query_only_for_the_two_plan_types():
    assert "type = 'APLANB'" in compare_plan.latest_query("12", "APLANB")
    assert "demographicNo = 12 " in compare_plan.latest_query("12", "APLAN")
    import pytest
    with pytest.raises(ValueError):
        compare_plan.latest_query("12", "BP")


def test_saved_check():
    old = {"id": 1, "dataField": "old plan"}
    assert compare_plan.saved_check(old, {"id": 2, "dataField": "Add  ezetimibe\n10 mg"}, "Add ezetimibe 10 mg")[0]
    assert compare_plan.saved_check(None, {"id": 2, "dataField": "Add ezetimibe"}, "Add ezetimibe 10 mg")[0]  # cut at 255
    assert compare_plan.saved_check(old, old, "Add ezetimibe 10 mg") == (False, "no new measurement in the database")
    assert compare_plan.saved_check(old, None, "x")[0] is False
    assert not compare_plan.saved_check(old, {"id": 3, "dataField": "something else"}, "Add ezetimibe")[0]


def test_save_both_script_waits_longer_than_the_ebm_script():
    js = compare_plan.save_both_js()
    assert f"}}, {compare_plan.SAVE_WAIT_MS});" in js and "}, 60000);" not in js
    assert compare_plan.SAVE_SCRIPT_TIMEOUT_S * 1000 > compare_plan.SAVE_WAIT_MS
    assert "}, 60000);" in ebm.EBM_FRAME_JS  # the EBM prompt's own save is unchanged
