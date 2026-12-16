"""
The trial criteria list (chatbot/RAG/trial_criteria.yaml) and the lines it gives the trial criteria check.
"""

from chatbot.RAG import trial_criteria as tc

MEASURES = {"age", "lvef", "egfr", "nyha", "sbp", "dbp", "ldl", "hdl", "tg", "hba1c", "bmi", "ntprobnp", "bnp",
            "uacr", "potassium", "hr", "crp", "hb", "ferritin", "tsat", "crcl", "platelets", "lvot_gradient",
            "cha2ds2vasc"}


def test_every_entry_is_well_formed():
    data = tc.load()
    assert len(data) >= 143
    for source, e in data.items():
        assert source.startswith("RCT "), source
        assert set(e) <= {"population", "inclusion", "exclusion", "checks", "note"}, source
        assert e.get("inclusion"), source  # every trial has something it required
        for item in (e.get("inclusion") or []) + (e.get("exclusion") or []):
            assert isinstance(item, str) and item.strip(), source
        for check in e.get("checks") or []:
            measure, op, value = check
            assert measure in MEASURES and op in ("<", "<=", ">", ">=", "==") and isinstance(value, (int, float)), source


def test_block_lines_from_the_list(tmp_path, monkeypatch):
    f = tmp_path / "c.yaml"
    f.write_text('"RCT X for HF 2020":\n  population: HFrEF\n  inclusion: ["LVEF 40% or less", "One of: a; b"]\n'
                 '  exclusion: ["eGFR under 20"]\n  checks: [[lvef, "<=", 40]]\n')
    monkeypatch.setattr(tc, "_CRITERIA", tc.load(str(f)))
    assert tc.block_lines("RCT X for HF 2020") == ["  Inclusion: LVEF 40% or less",
                                                   "  Inclusion: One of: a; b", "  Exclusion: eGFR under 20"]
    assert tc.block_lines("RCT Y for AF 2021") is None  # no entry: the passages are used


def test_missing_or_broken_file_gives_no_criteria(tmp_path):
    assert tc.load(str(tmp_path / "none.yaml")) == {}
    bad = tmp_path / "bad.yaml"
    bad.write_text("a: [unclosed\n")
    assert tc.load(str(bad)) == {}


def test_listed_direction_follows_the_list(monkeypatch):
    monkeypatch.setattr(tc, "_CRITERIA", {"RCT CLEAR Outcomes for Lipids 2023": {
        "inclusion": ["Age 18 to 85", "Unable or unwilling to take statins because of side effects"],
        "exclusion": ["Severe kidney disease"]}})
    got = tc.direction([["Unable or unwilling to take statins", "exclusion", "Crestor (muscle pains)", "yes"],
                          ["Severe kidney disease", "inclusion", "", "unknown"],
                          ["something not in the list", "exclusion", "", "unknown"]],
                         "RCT CLEAR Outcomes for Lipids 2023")
    assert [c[1] for c in got] == ["inclusion", "exclusion", "exclusion"]
