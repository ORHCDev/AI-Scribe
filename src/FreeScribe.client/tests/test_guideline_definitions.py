"""
Definition lookup for Evidence Rag (no models, no index): what a recommendation points to, which passage
defines a term rather than only mentions it, and joining a table that runs over two chunks.
"""

from chatbot.RAG import guideline_search as gs


def test_references_found_once_in_order():
    text = ("In intermediate-risk adults, risk-enhancing factors (Table 3) favor statins; very-high-risk "
            "patients (see Section 4.2.6) and risk-enhancing factors again (Table 3).")
    assert gs.referenced_definitions(text) == [
        ("term", "risk enhancing factors"), ("term", "very high risk"), ("table", "Table 3"), ("section", "4.2.6")]


def test_plain_recommendation_has_no_references():
    assert gs.referenced_definitions("In adults with HFimpEF, GDMT should be continued.") == []


def test_defining_passage_is_told_from_a_mention():
    assert gs._defines_term("ASCVD at very high risk includes a history of multiple major events", "very high risk")
    assert gs._defines_term("Table 3. Risk-Enhancing Factors for Clinician-Patient Risk Discussion",
                            "risk enhancing factors")
    assert not gs._defines_term("trials among patients at very high risk showed a benefit", "very high risk")


def test_overlapping_chunks_join_without_repeat():
    a = "Table 3. Risk-Enhancing Factors. Family history of premature ASCVD. Metabolic syndrome with elevated triglycerides"
    b = "Metabolic syndrome with elevated triglycerides. Chronic kidney disease."
    assert gs._join_overlapping(a, b) == ("Table 3. Risk-Enhancing Factors. Family history of premature ASCVD. "
                                          "Metabolic syndrome with elevated triglycerides. Chronic kidney disease.")
    assert gs._join_overlapping("first part", "second part") == "first part second part"


class _FakeIndex:
    def __init__(self, index_dir):
        self.index_dir = index_dir
        self.chunks = [
            {"source": "G", "kind": "recommendation", "text": "1 (I, A): In resistant hypertension, add spironolactone."},
            {"source": "G", "kind": "text", "text": "Resistant hypertension is defined as BP above goal on three drugs."},
        ]


def test_glossary_saved_and_reused(tmp_path, monkeypatch):
    (tmp_path / "chunks.jsonl").write_text("x")
    index = _FakeIndex(tmp_path)
    first = gs.glossary(index)
    assert first == {"G": {"resistant hypertension": [1]}}
    assert (tmp_path / gs.GLOSSARY_FILE).exists()
    monkeypatch.setattr(gs, "_build_glossary", lambda _: (_ for _ in ()).throw(AssertionError("rebuilt")))
    assert gs.glossary(index) == first


def test_glossary_rebuilt_when_index_changes(tmp_path):
    (tmp_path / "chunks.jsonl").write_text("x")
    index = _FakeIndex(tmp_path)
    gs.glossary(index)
    index.chunks[1]["text"] = "Refractory hypertension is defined as BP above goal on five drugs."
    index.chunks[0]["text"] = "1 (I, A): In refractory hypertension, refer."
    (tmp_path / "chunks.jsonl").write_text("changed index")
    assert gs.glossary(index) == {"G": {"refractory hypertension": [1]}}


def test_glossary_kept_when_index_is_copied(tmp_path, monkeypatch):
    import os
    (tmp_path / "chunks.jsonl").write_text("x")
    index = _FakeIndex(tmp_path)
    first = gs.glossary(index)
    os.utime(tmp_path / "chunks.jsonl", (1, 1))  # a copy has new file dates, the same content
    monkeypatch.setattr(gs, "_build_glossary", lambda _: (_ for _ in ()).throw(AssertionError("rebuilt")))
    assert gs.glossary(_FakeIndex(tmp_path)) == first
