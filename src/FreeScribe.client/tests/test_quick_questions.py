import json

from UI.QuickQuestionsWindow import (
    AUTO, DEFAULT_QUICK_QUESTIONS, EVIDENCE_SEARCH, clean_quick_questions, load_quick_questions,
    save_quick_questions, workflow_title,
)


def test_defaults_when_nothing_saved(tmp_path):
    assert load_quick_questions(tmp_path / "none.json") == DEFAULT_QUICK_QUESTIONS


def test_defaults_go_to_evidence_search():
    assert {w for _, _, w in DEFAULT_QUICK_QUESTIONS} == {EVIDENCE_SEARCH}


def test_save_then_load_keeps_order_edits_and_workflow(tmp_path):
    p = tmp_path / "q.json"
    items = [("Meds", "List this patient's medications.", "oscar_search"),
             ("RCTs", "Which trials fit?", EVIDENCE_SEARCH),
             ("Ask", "Anything else?", AUTO)]
    save_quick_questions(items, p)
    assert load_quick_questions(p) == items
    assert json.loads(p.read_text())[0] == {
        "label": "Meds", "question": "List this patient's medications.", "workflow": "oscar_search"}


def test_file_saved_before_workflows_keeps_evidence_search(tmp_path):
    p = tmp_path / "q.json"
    p.write_text(json.dumps([{"label": "Guidelines", "question": "What applies?"}]))
    assert load_quick_questions(p) == [("Guidelines", "What applies?", EVIDENCE_SEARCH)]


def test_incomplete_items_are_left_out(tmp_path):
    p = tmp_path / "q.json"
    saved = save_quick_questions([(" A ", " q1 ", AUTO), ("", "q2", AUTO), ("C", "  ", AUTO)], p)
    assert saved == [("A", "q1", AUTO)]
    assert load_quick_questions(p) == [("A", "q1", AUTO)]


def test_empty_list_stays_empty(tmp_path):
    p = tmp_path / "q.json"
    save_quick_questions([], p)
    assert load_quick_questions(p) == []


def test_unreadable_file_falls_back_to_defaults(tmp_path):
    p = tmp_path / "q.json"
    p.write_text("{not json")
    assert load_quick_questions(p) == DEFAULT_QUICK_QUESTIONS


def test_clean_skips_malformed():
    assert clean_quick_questions([("a", "b", AUTO), ("only one",), None, ("c", "d")]) == [
        ("a", "b", AUTO), ("c", "d", EVIDENCE_SEARCH)]


def test_workflow_titles_match_the_workflow_button():
    assert workflow_title(AUTO) == "Auto"
    assert workflow_title("evidence_search") == "Evidence Search"
