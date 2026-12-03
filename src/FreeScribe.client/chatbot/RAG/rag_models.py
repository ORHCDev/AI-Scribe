# The two models the guideline / RCT index needs, loaded once on first use and independent of the
# patient VectorDB (whose VectorSearch is None when the database is unreachable).
#   MedEmbed  (abhinand/MedEmbed-base-v0.1): query embeddings; must match the model that built the index
#   MedCPT    (ncbi/MedCPT-cross-encoder):  reranking
# Both download from Hugging Face the first time (about 440 MB each), then load from the local cache.

import logging
import threading

EMBED_MODEL = "abhinand/MedEmbed-base-v0.1"
RERANK_MODEL = "ncbi/MedCPT-cross-encoder"

_lock = threading.Lock()
_search = None


class LocalSearch:
    """The .model / .cross_encoder / .rank interface guideline_search uses (same as VectorSearch's)."""

    def __init__(self):
        from sentence_transformers import CrossEncoder, SentenceTransformer
        self.model = SentenceTransformer(EMBED_MODEL)
        self.cross_encoder = CrossEncoder(RERANK_MODEL)

    def rank(self, query, docs, key, batch_size=8):
        scores = self.cross_encoder.predict([(query, d[key]) for d in docs], batch_size=batch_size)
        return sorted(zip(scores, docs), key=lambda x: x[0], reverse=True)


def get_local_search() -> LocalSearch:
    global _search
    with _lock:
        if _search is None:
            logging.getLogger(__name__).info("Loading %s and %s", EMBED_MODEL, RERANK_MODEL)
            _search = LocalSearch()
    return _search
