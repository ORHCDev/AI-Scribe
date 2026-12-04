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
