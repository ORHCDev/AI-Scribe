import json

from UI.QuickQuestionsWindow import (
    DEFAULT_QUICK_QUESTIONS, clean_quick_questions, load_quick_questions, save_quick_questions,
)


def test_defaults_when_nothing_saved(tmp_path):
    assert load_quick_questions(tmp_path / "none.json") == DEFAULT_QUICK_QUESTIONS


def test_save_then_load_keeps_order_and_edits(tmp_path):
    p = tmp_path / "q.json"
    items = [("Lipids", "What lipid targets apply to this patient?"), ("RCTs", "Which trials fit?")]
    save_quick_questions(items, p)
    assert load_quick_questions(p) == items
    assert json.loads(p.read_text())[0] == {"label": "Lipids", "question": "What lipid targets apply to this patient?"}


def test_incomplete_items_are_left_out(tmp_path):
    p = tmp_path / "q.json"
    saved = save_quick_questions([(" A ", " q1 "), ("", "q2"), ("C", "  ")], p)
    assert saved == [("A", "q1")]
    assert load_quick_questions(p) == [("A", "q1")]


def test_empty_list_stays_empty(tmp_path):
    p = tmp_path / "q.json"
    save_quick_questions([], p)
    assert load_quick_questions(p) == []


def test_unreadable_file_falls_back_to_defaults(tmp_path):
    p = tmp_path / "q.json"
    p.write_text("{not json")
    assert load_quick_questions(p) == DEFAULT_QUICK_QUESTIONS


def test_clean_skips_malformed():
    assert clean_quick_questions([("a", "b"), ("only one",), None, ("c", "d")]) == [("a", "b"), ("c", "d")]
