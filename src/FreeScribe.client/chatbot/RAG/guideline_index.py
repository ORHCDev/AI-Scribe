# File-based vector index over clinical practice guideline PDFs (ACC/AHA, ESC, ...).
# Guidelines are not patient data, so they live outside the patient pgvector tables.
# Built by RAG/ingest_guidelines.py; the index files are derived from copyrighted PDFs
# and must stay out of git (see RAG/guideline_index/ in .git/info/exclude).

import json
import re
from pathlib import Path

import numpy as np

DEFAULT_INDEX_DIR = Path(__file__).resolve().parent / "guideline_index"
CHUNKS_FILE = "chunks.jsonl"
EMBEDDINGS_FILE = "embeddings.npy"

_TOKEN_RE = re.compile(r"[a-z0-9]+(?:\([a-z]\))?")


def _tokens(text: str) -> set[str]:
    return set(_TOKEN_RE.findall(text.lower()))


_FINGERPRINTS: dict = {}  # (files' paths, sizes, dates, chunk count) -> hash, so the files are read once


def index_fingerprint(index) -> str:
    """A hash of the index's content, for the files built from it (glossary.json, trial_passages.json). Not the
    index files' dates: those change when the index is copied to another PC, and the files were then rebuilt
    (the glossary took about 300 s on a clinic PC)."""
    import hashlib
    index_dir = Path(getattr(index, "index_dir", "") or "")
    files = [index_dir / CHUNKS_FILE, index_dir / EMBEDDINGS_FILE]
    stats = tuple((str(f), f.stat().st_size, f.stat().st_mtime_ns) if f.exists() else (str(f),) for f in files)
    memo = (stats, len(index.chunks))
    if memo not in _FINGERPRINTS:
        h = hashlib.sha1()
        if files[0].exists():
            with open(files[0], "rb") as f:
                for block in iter(lambda: f.read(1 << 20), b""):
                    h.update(block)
        h.update(f"{files[1].stat().st_size if files[1].exists() else 0}:{len(index.chunks)}".encode())
        _FINGERPRINTS[memo] = h.hexdigest()
    return _FINGERPRINTS[memo]


def context_text(chunk: dict) -> str:
    """Text used for both embedding and reranking: guideline name and section give the
    models the context a bare passage lacks (e.g. that it is the chronic coronary disease
    guideline). Measured: hit@1 0.82 -> 0.91 on guideline_gold.yaml.
    A recommendation read from a table also carries the table's title and its supportive text (after the
    recommendation, so the models' length limit cuts the supportive text, never the recommendation)."""
    head = f"{chunk['source']} — {chunk['section']}" if chunk.get("section") else chunk["source"]
    parts = [head, chunk.get("table") or "", chunk["text"], chunk.get("supportive") or ""]
    return "\n".join(p for p in parts if p)


class GuidelineIndex:
    """
    In-memory cosine search over guideline chunks.

    Each chunk record holds: source, year, page, section, text.
    Embeddings are L2-normalized MedEmbed vectors (768-d), row-aligned with chunks.
    """

    def __init__(self, index_dir: str | Path = DEFAULT_INDEX_DIR):
        self.index_dir = Path(index_dir)
        self.chunks: list[dict] = []
        self.embeddings: np.ndarray | None = None
        self._load()

    def _load(self):
        chunks_path = self.index_dir / CHUNKS_FILE
        emb_path = self.index_dir / EMBEDDINGS_FILE
        if not chunks_path.exists() or not emb_path.exists():
            raise FileNotFoundError(
                f"Guideline index not found in {self.index_dir}. "
                "Run: python -m chatbot.RAG.ingest_guidelines"
            )
        with open(chunks_path, "r", encoding="utf-8") as f:
            self.chunks = [json.loads(line) for line in f if line.strip()]
        self.embeddings = np.load(emb_path).astype(np.float32)
        if len(self.chunks) != len(self.embeddings):
            raise ValueError(
                f"Index mismatch: {len(self.chunks)} chunks vs {len(self.embeddings)} embeddings"
            )

    def sources(self) -> list[str]:
        return sorted({c["source"] for c in self.chunks})

    def search(
        self,
        query_vec: np.ndarray,
        query: str = "",
        top_k: int = 20,
        source: str | None = None,
        keyword_weight: float = 0.0,
        doc_type: str | None = None,
        kinds: tuple[str, ...] | None = None,
    ) -> list[dict]:
        """
        Returns the top_k chunks by cosine similarity, optionally boosted by keyword
        overlap (off by default: it did not improve results after reranking on the
        gold set). `doc_type` ("guideline" / "study") limits the search to that kind of document
        before the top_k cut, so a few trial papers are not crowded out by many guidelines.
        `kinds` (e.g. ("recommendation",)) keeps only those chunk kinds, also before the cut.
        Each result is the chunk dict plus a 'score'.
        """
        q = np.asarray(query_vec, dtype=np.float32)
        q = q / (np.linalg.norm(q) + 1e-8)
        with np.errstate(all="ignore"):  # spurious matmul warnings from Apple Accelerate BLAS
            scores = self.embeddings @ q

        if query and keyword_weight > 0:
            q_tokens = _tokens(query)
            if q_tokens:
                overlap = np.array(
                    [len(q_tokens & _tokens(c["text"])) / len(q_tokens) for c in self.chunks],
                    dtype=np.float32,
                )
                scores = scores + keyword_weight * overlap

        if source:
            mask = np.array([source.lower() in c["source"].lower() for c in self.chunks])
            scores = np.where(mask, scores, -np.inf)

        if doc_type:
            mask = np.array([c.get("doc_type", "guideline") == doc_type for c in self.chunks])
            scores = np.where(mask, scores, -np.inf)
        if kinds:
            mask = np.array([c.get("kind", "text") in kinds for c in self.chunks])
            scores = np.where(mask, scores, -np.inf)

        order = np.argsort(-scores)[:top_k]
        return [
            {**self.chunks[i], "id": int(i), "score": float(scores[i])}
            for i in order
            if np.isfinite(scores[i])
        ]
