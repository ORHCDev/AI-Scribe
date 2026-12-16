"""
RRF cut before MedCPT and the saved trial passages (no models, a small fake index).
"""

import os

import numpy as np

from chatbot.RAG import guideline_search as gs
from chatbot.RAG import trial_passages as tp


class _FakeIndex:
    def __init__(self, index_dir, texts, vectors):
        self.index_dir = index_dir
        self.chunks = [{"source": f"S{i}", "text": t} for i, t in enumerate(texts)]
        v = np.asarray(vectors, dtype=np.float32)
        self.embeddings = v / np.linalg.norm(v, axis=1, keepdims=True)


def _hits(index):
    return [{**c, "id": i, "rerank_text": gs.context_text(c)} for i, c in enumerate(index.chunks)]


def test_rrf_cut_keeps_the_best_by_vector_and_keyword_rank(tmp_path):
    texts = ["spironolactone in resistant hypertension",      # best by keyword, worst by vector
             "unrelated passage about valves",
             "another unrelated passage about pacing",
             "a passage about anticoagulation",
             "a passage about lipids"]
    query_vec = [1.0, 0.0]
    vectors = [[0.0, 1.0], [0.9, 0.1], [0.8, 0.2], [0.7, 0.3], [0.6, 0.4]]
    index = _FakeIndex(tmp_path, texts, vectors)
    gs._BM25_STATS = None
    kept = gs.rrf_cut(index, query_vec, "resistant hypertension spironolactone", _hits(index), "rerank_text", 3)
    ids = [h["id"] for h in kept]
    assert len(ids) == 3
    assert 0 in ids                     # the keyword match is not lost to the vector rank alone
    assert ids == sorted(ids)           # original order kept
    assert gs.rrf_cut(index, query_vec, "q", _hits(index), "rerank_text", 10) == _hits(index)  # nothing to cut


def test_trial_passages_saved_and_read_back(tmp_path, monkeypatch):
    (tmp_path / gs.CHUNKS_FILE).write_text('{"source": "RCT A"}\n', encoding="utf-8")
    np.save(tmp_path / gs.EMBEDDINGS_FILE, np.zeros((1, 2), dtype=np.float32))
    index = _FakeIndex(tmp_path, ["text"], [[1.0, 0.0]])
    trials = {"RCT A": {"criteria": [{"id": np.int64(3), "score": np.float32(0.5), "text": "eligible if"}],
                        "summary": []}}
    tp.save(index, trials)
    back = tp.load(index)
    assert back["RCT A"]["criteria"][0]["id"] == 3
    assert isinstance(back["RCT A"]["criteria"][0]["id"], int)

    # copying the index to another PC changes the file dates, not the content: still used
    os.utime(tmp_path / gs.CHUNKS_FILE, (1, 1))
    assert tp.load(_FakeIndex(tmp_path, ["text"], [[1.0, 0.0]])) == back

    # another index content: not used
    (tmp_path / gs.CHUNKS_FILE).write_text('{"source": "RCT B"}\n', encoding="utf-8")
    assert tp.load(_FakeIndex(tmp_path, ["text"], [[1.0, 0.0]])) == {}

    # another search setting: not used
    (tmp_path / gs.CHUNKS_FILE).write_text('{"source": "RCT A"}\n', encoding="utf-8")
    monkeypatch.setattr(tp, "TRIAL_PASSAGE_CANDIDATES", 99)
    assert tp.load(_FakeIndex(tmp_path, ["text"], [[1.0, 0.0]])) == {}


def test_unreadable_trial_passages_file_is_ignored(tmp_path):
    (tmp_path / tp.TRIAL_PASSAGES_FILE).write_text("{not json", encoding="utf-8")
    assert tp.load(_FakeIndex(tmp_path, ["text"], [[1.0, 0.0]])) == {}
