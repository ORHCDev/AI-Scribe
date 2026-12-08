"""
Recommendation extraction from guideline tables (no PDFs, no models): rows read cell by cell into
recommendations, supportive text kept with its recommendation, continued tables, GRADE sub-items, and the
check that keeps a recommendation read by both the table finder and the text rules only once.
"""

from chatbot.RAG import ingest_guidelines as ig
from chatbot.RAG.guideline_index import context_text
from chatbot.RAG.guideline_search import SUPPORTIVE_PROMPT_CHARS, format_passages


def test_acc_aha_row_without_number_keeps_its_supportive_text():
    # 2017 syncope layout: title row, header row, one recommendation, then "See Online Data Supplement" + text
    rows = [
        ["Recommendation for History and Physical Examination", "", ""],
        ["COR", "LOE", "Recommendation"],
        ["I", "B-NR", "A detailed history and physical examination should be performed in patients with syncope.58–66"],
        ["See Online Data Supplement 1.", "", "The history should aim to identify the prognosis and diagnosis."],
    ]
    recs = ig._table_rows_to_recs(rows, "", 9, {})
    assert len(recs) == 1
    r = recs[0]
    assert (r["family"], r["cor"], r["loe"], r["num"]) == ("aha", "I", "B-NR", None)
    assert r["text"].startswith("A detailed history")
    assert r["table"] == "Recommendation for History and Physical Examination"
    assert "identify the prognosis" in r["supportive"]
    assert "See Online Data Supplement 1." in r["supportive"]  # nothing of the row is dropped


def test_numbered_supportive_text_goes_to_the_matching_row():
    rows = [
        ["COR", "LOE", "Recommendations"],
        ["1", "A", "1. In patients with HFrEF, beta blockers are recommended."],
        ["2a", "B-R", "2. In patients with HFrEF, ivabradine can be beneficial."],
        ["See Online Data Supplement 5.", "", "1. Beta blockers reduce mortality. 2. Ivabradine reduces HF hospitalization."],
    ]
    recs = ig._table_rows_to_recs(rows, "Recommendations for GDMT", 30, {})
    assert [r["num"] for r in recs] == [1, 2]
    assert recs[0]["text"] == "In patients with HFrEF, beta blockers are recommended."
    assert recs[0]["supportive"] == "Beta blockers reduce mortality."
    assert recs[1]["supportive"] == "Ivabradine reduces HF hospitalization."


def test_esc_subheading_and_row_split_by_a_page_break():
    state = {}
    page1 = [
        ["Recommendations", "Classa", "Levelb"],
        ["Newly detected murmur", "", ""],
        ["In patients with a newly detected murmur and symptoms of CVD, TTE is", "I", "C"],
    ]
    recs = ig._table_rows_to_recs(page1, "Recommendations for pre-operative assessment", 20, state)
    assert recs[0]["sub"] == "Newly detected murmur"
    assert recs[0]["family"] == "esc"
    # next page: the rest of the sentence, in a table with the same columns and no header row
    page2 = [["recommended before NCS.", "", ""],
             ["In patients with dyspnoea, an ECG is recommended before NCS.", "IIa", "B"]]
    cols = ig._continued_columns(page2, state)
    assert cols == (-1, 1, 2, "esc")
    more = ig._table_rows_to_recs(page2, "", 21, state, cols)
    assert recs[0]["text"].endswith("TTE is recommended before NCS.")
    assert len(more) == 1 and more[0]["cor"] == "IIa"
    assert more[0]["table"] == "Recommendations for pre-operative assessment"  # carried over


def test_table_without_grade_columns_is_not_read():
    rows = [["Drug", "Dose"], ["Bisoprolol", "1.25 mg"]]
    assert ig._table_rows_to_recs(rows, "", 1, {}) == []
    assert ig._continued_columns(rows, {}) is None


def test_class_legend_table_gives_no_recommendations():
    # ACC/AHA "Table 1" explains the grades; its rows are not graded recommendations
    rows = [["COR", "LOE"], ["CLASS I (STRONG) Benefit >>> Risk", "LEVEL A"]]
    assert ig._table_rows_to_recs(rows, "", 3, {}) == []


def test_supportive_section_after_the_table_is_attached_by_number():
    recs = [{"family": "aha", "num": 1, "page": 16, "supportive": ""},
            {"family": "aha", "num": 2, "page": 16, "supportive": ""}]
    stream = ("Synopsis The cause of HF should be sought. Recommendation-Specific Supportive Text "
              "1. Identifying the cause of HF is important. 2. Laboratory evaluation guides therapy. "
              "7.3.2 Diuretics Diuretics relieve congestion.")
    sections = ig._supportive_sections(stream, lambda pos: 16)
    ig._attach_supportive(recs, sections)
    assert recs[0]["supportive"] == "Identifying the cause of HF is important."
    assert recs[1]["supportive"] == "Laboratory evaluation guides therapy."


def test_grade_sub_items_keep_their_shared_first_part():
    stream = ("RECOMMENDATION 4. In adults with T2D and either established ASCVD or multiple risk factors for ASCVD, "
              "we recommend use of: a. GLP-1RA or SGLT2i to reduce the risk of CV mortality or MACE (Strong Recommenda- "
              "tion; Moderate-Quality Evidence), b. SGLT2i to reduce the risk of hospitalization for HF (Strong "
              "Recommendation; Moderate-Quality Evidence), c. GLP-1RA to reduce the risk of nonfatal stroke (Strong "
              "Recommendation; Moderate-Quality Evidence).")
    recs = ig._recommendations(stream, [(0, 10, "", False)])
    assert len(recs) == 3
    assert "GLP-1RA or SGLT2i" in recs[0]["text"]
    assert "we recommend use of: SGLT2i to reduce the risk of hospitalization for HF" in recs[1]["text"]
    assert "we recommend use of: GLP-1RA to reduce the risk of nonfatal stroke" in recs[2]["text"]


def test_same_recommendation_read_twice_is_found_but_similar_ones_are_not():
    table = [ig._norm_key("Triple therapy with aspirin, clopidogrel, and oral anticoagulation for longer than "
                          "1 week after an ACS should be considered in patients with AF when ischaemic risk outweighs "
                          "the bleeding risk.")]
    # the text rules caught a sub-heading before the same row
    assert ig._overlaps(ig._norm_key("Antithrombotic therapy after ACS Triple therapy with aspirin, clopidogrel, "
                                     "and oral anticoagulation for longer than 1 week after an ACS should be "
                                     "considered in patients with AF when ischaemic risk outweighs the bleeding risk."),
                        table)
    # another recommendation that only starts alike
    assert not ig._overlaps(ig._norm_key("Triple therapy with aspirin, clopidogrel, and an oral anticoagulant for "
                                         "longer than 1 week should be considered after PCI when the risk of stent "
                                         "thrombosis outweighs the bleeding risk."), table)


def test_table_title_and_supportive_text_reach_the_models_and_the_llm():
    chunk = {"source": "2017 Syncope Guideline", "section": "2.3 Initial Evaluation", "kind": "recommendation",
             "year": 2017, "page": 9, "page_label": "e68",
             "table": "Recommendation for Electrocardiography",
             "text": "Recommendation (COR I, LOE B-NR): In the initial evaluation of patients with syncope, a "
                     "resting 12-lead ECG is useful.",
             "supportive": "ECG is widely available. " * 200}
    ctx = context_text(chunk)
    assert ctx.index("Electrocardiography") < ctx.index("Recommendation (COR I") < ctx.index("ECG is widely")
    shown = format_passages([chunk])
    assert "Table: Recommendation for Electrocardiography" in shown
    assert "Supportive text: ECG is widely available." in shown
    assert len(shown) < len(chunk["supportive"])  # long supportive text is shortened for the prompt
    assert shown.endswith("...") and SUPPORTIVE_PROMPT_CHARS < len(chunk["supportive"])


def test_esc_row_after_continued_heading_is_kept_by_the_text_rules():
    # a table continued on the next page: the finder may miss its rows; the text rules must still keep them
    stream = ("Recommendations Classa Levelb Quinidine may be considered in patients with CAD and electrical storm "
              "due to recurrent PVT when other AAD therapy fails. IIb C Continued Autonomic modulation may be "
              "considered in patients with electrical storm refractory to drug treatment and in whom catheter "
              "ablation is ineffective or not possible. IIb C ")
    recs = ig._recommendations(stream, [(0, 38, "", False)], esc_tables=True)
    texts = [r["text"].split("): ", 1)[1] for r in recs]
    assert any(t.startswith("Autonomic modulation may be considered") for t in texts), texts


def test_watermark_letters_and_grade_one_column_off():
    # "ACCEPTED MANUSCRIPT" watermark letters in the cells; a header cell spanning two columns
    rows = [
        ["COR", "", "LOE", "", "Recommendations"],
        ["I", "", "C A", "", "C 4. Potassium supplementation is recommended for adults with elevated BP."],
        ["", "IIa", "C-EO", "", "5. For adults with a normal BP, repeat evaluation every year is reasonable."],
    ]
    recs = ig._table_rows_to_recs(rows, "Recommendations for Follow-Up", 49, {})
    assert [(r["cor"], r["loe"], r["num"]) for r in recs] == [("I", "A", 4), ("IIa", "C-EO", 5)]
    assert recs[0]["text"].startswith("Potassium supplementation")


def test_second_grade_without_text_takes_the_last_sentence():
    rows = [
        ["COR", "LOE", "Recommendations"],
        ["1", "B-NR", "3. In patients with AAS, initial management should include intravenous beta blockers. In those "
                      "with contraindications to beta blockers, an intravenous calcium channel blocker is reasonable."],
        ["2a", "B-NR", ""],
    ]
    recs = ig._table_rows_to_recs(rows, "", 72, {})
    assert [(r["cor"], r["loe"]) for r in recs] == [("1", "B-NR"), ("2a", "B-NR")]
    assert recs[0]["text"].endswith("intravenous beta blockers.")
    assert recs[1]["text"].startswith("In those with contraindications")


def test_row_reference_numbers_are_taken_off_but_not_values():
    assert ig._strip_refs("With proximal LAD stenosis382–389") == "With proximal LAD stenosis"
    assert ig._strip_refs("Left main disease with stenosis >50%.c 68–71") == "Left main disease with stenosis >50%."
    assert ig._strip_refs("Screening is recommended in patients aged 65") == "Screening is recommended in patients aged 65"
    assert ig._strip_refs("Aspirin 75–100 mg daily is recommended lifelong.") == "Aspirin 75–100 mg daily is recommended lifelong."


def test_table_with_a_grade_pair_per_treatment():
    rows = [
        ["Recommendation for the type of revascularization", "", "", "", ""],
        ["Recommendations according to extent of CAD", "CABG", "", "PCI", ""],
        ["", "", "", "", ""],
        ["", "Classa", "Levelb", "Classa", "Levelb"],
        ["One-vessel CAD", "", "", "", ""],
        ["Without proximal LAD stenosis.", "IIb", "C", "I", "C"],
        ["Left main disease with high SYNTAX score (>33).c 69,121", "I", "A", "III", "B"],
    ]
    dual = ig._dual_grade_columns(rows)
    recs = ig._dual_rows_to_recs(rows, dual, "Recommendation for the type of revascularization", 21)
    assert [(r["text"], r["cor"], r["loe"]) for r in recs] == [
        ("CABG: One-vessel CAD — Without proximal LAD stenosis.", "IIb", "C"),
        ("PCI: One-vessel CAD — Without proximal LAD stenosis.", "I", "C"),
        ("CABG: One-vessel CAD — Left main disease with high SYNTAX score (>33).", "I", "A"),
        ("PCI: One-vessel CAD — Left main disease with high SYNTAX score (>33).", "III", "B"),
    ]
    assert "extent of CAD" in recs[0]["table"]


def test_next_table_title_and_page_break_grade_are_taken_out_of_the_text():
    assert ig._clean_rec_text(
        "In patients with IPAH at high risk of death, initial combination therapy should be consideredd "
        "Recommendations for treatment decisions during follow-up") == (
        "In patients with IPAH at high risk of death, initial combination therapy should be consideredd")
    assert ig._clean_rec_text(
        "PM implantation should be considered for patients with severe CHD and sinus or IIa C Continued junctional "
        "bradycardia.") == ("PM implantation should be considered for patients with severe CHD and sinus or junctional "
                            "bradycardia.")
    # a title-like phrase inside the recommendation itself stays
    kept = "It is recommended to follow the recommendations for antithrombotic therapy in patients with AF."
    assert ig._clean_rec_text(kept) == kept


def test_words_split_in_table_cells_are_joined_again():
    from collections import Counter
    vocab = Counter({"fibrinolytic": 40, "inflammatory": 30, "anti": 20, "recommended": 300, "recom": 1,
                     "mended": 2, "setting": 20, "set": 10, "the": 5000, "of": 5000, "in": 5000, "to": 5000,
                     "into": 30, "moved": 3, "clinic": 5})
    assert ig._repair_words("min of fbi rinolytic administration", vocab) == "min of fibrinolytic administration"
    assert ig._repair_words("Anti-infal mmatory therapy", vocab) == "Anti-inflammatory therapy"
    assert ig._repair_words("are recom mended given", vocab) == "are recommended given"
    assert ig._repair_words("in the set ting of NCS", vocab) == "in the setting of NCS"
    assert ig._repair_words("moved in to the clinic", vocab) == "moved in to the clinic"  # two real words stay
    assert ig._cell("in the set\xad\nting of") == "in the setting of"
