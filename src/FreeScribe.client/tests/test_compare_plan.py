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


def test_save_scripts_return_after_the_click_without_waiting_for_a_reload():
    for js in (ebm.EBM_FRAME_JS, compare_plan.save_both_js()):
        click = js.index("submit.click();")
        assert "finish({submitted: true}, true);" in js[click:]   # returns right away, keeps the frame
        assert "finish({saved: false})" not in js and "finish({saved: true})" not in js


def test_saved_check_ignores_characters_a_latin1_database_replaces():
    plan = "Target LDL ≤ 1.8 → add ezetimibe 10 mg"
    assert compare_plan.saved_check(None, {"id": 2, "dataField": "Target LDL ? 1.8 ? add ezetimibe 10 mg"}, plan)[0]
    assert not compare_plan.saved_check(None, {"id": 2, "dataField": "Target LDL ? 2.6 ? add ezetimibe 10 mg"}, plan)[0]


class _Clock:
    def __init__(self):
        self.t = 0.0

    def sleep(self, s):
        self.t += s

    def now(self):
        return self.t


def test_wait_until_saved_reads_until_the_new_measurement_is_there():
    old, clock = {"id": 1, "dataField": "old plan"}, _Clock()
    reads = iter([old, old, {"id": 2, "dataField": "Add ezetimibe 10 mg"}])
    ok, note = compare_plan.wait_until_saved(lambda: next(reads), old, "Add ezetimibe 10 mg", clock.sleep, clock.now)
    assert ok is True and clock.t == 2 * compare_plan.SAVE_POLL_INTERVAL_S


def test_wait_until_saved_gives_up_after_the_limit():
    old, clock = {"id": 1, "dataField": "old plan"}, _Clock()
    ok, note = compare_plan.wait_until_saved(lambda: old, old, "Add ezetimibe", clock.sleep, clock.now)
    assert ok is False and note == "no new measurement in the database"
    assert compare_plan.SAVE_POLL_MAX_S <= clock.t < compare_plan.SAVE_POLL_MAX_S + compare_plan.SAVE_POLL_INTERVAL_S


def test_wait_until_saved_stops_at_a_new_measurement_with_other_text():
    old, clock = {"id": 1, "dataField": "old plan"}, _Clock()
    ok, note = compare_plan.wait_until_saved(lambda: {"id": 3, "dataField": "other"}, old, "Add ezetimibe",
                                             clock.sleep, clock.now)
    assert ok is False and "does not match" in note and clock.t == 0


def test_wait_until_saved_unknown_when_the_database_fails():
    def fail():
        raise RuntimeError("down")
    assert compare_plan.wait_until_saved(fail, None, "x", _Clock().sleep, _Clock().now)[0] is None
