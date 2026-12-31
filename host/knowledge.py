"""
knowledge.py - Document RAG: answer questions from Jason's own documents (docs/knowledge/*.md).

Pipeline (the classic RAG steps):
  1. Chunk     each Markdown file is split at its "## " headings (one topic per chunk).
  2. Embed     every chunk becomes a vector with nomic-embed-text, running locally in Ollama
               (POST /api/embed - a local API, no cloud).
  3. Store     vectors go into a ChromaDB collection on disk; rebuilt only when a file changes.
  4. Retrieve  the question is embedded the same way; the closest chunks by cosine similarity
               are returned, but only if they are close enough to really be about the question.
  5. Generate  llm_agent puts those chunks in the prompt as CONTEXT and tells the model to answer
               from them only, or say it doesn't know.
"""
from __future__ import annotations

import hashlib
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import httpx

log = logging.getLogger("rag")

DOCS_DIR = Path(__file__).resolve().parent.parent / "docs" / "knowledge"
EMBED_MODEL = "nomic-embed-text"
MIN_SIMILARITY = 0.70   # below this the best chunk is about something else: don't use RAG
KEYWORD_BOOST = 0.20
_COMMON = {"this", "that", "they", "their", "with", "from", "other", "also", "most", "many", "more",
           "after", "before", "earlier", "since", "until", "about", "famous", "colours", "population",
           "official", "currency", "people", "well", "some", "visitors", "drinks", "desserts", "sweets",
           "music", "writers", "both", "plays", "founded", "known", "great", "world", "cup", "african",
           "africa", "league", "champions", "nations", "national", "president", "independence", "day",
           "roman", "mediterranean", "north", "sahara", "unesco", "heritage", "site", "europe"}


@dataclass
class Chunk:
    source: str      # file name
    title: str       # the "## " heading
    text: str
    score: float = 0.0


def _chunks(path: Path) -> list[Chunk]:
    doc = path.read_text(encoding="utf-8")
    out = []
    for part in re.split(r"(?m)^## ", doc)[1:]:
        title, _, body = part.partition("\n")
        out.append(Chunk(path.name, title.strip(), f"{title.strip()}\n{body.strip()}"))
    return out


class KnowledgeBase:
    def __init__(self, ollama_url: str = "http://localhost:11434", db_dir: str | Path = "jason_data",
                 docs_dir: Path = DOCS_DIR) -> None:
        self.url = ollama_url.rstrip("/").removesuffix("/v1")
        self.docs_dir = docs_dir
        self.chunks: list[Chunk] = []
        self._col = None
        try:
            import chromadb
            client = chromadb.PersistentClient(path=str(Path(db_dir) / "chroma"))
            # cosine distance = 1 - cosine similarity
            self._col = client.get_or_create_collection("knowledge", metadata={"hnsw:space": "cosine"})
        except Exception as e:  # noqa: BLE001
            log.warning("📚 RAG documents disabled (ChromaDB unavailable: %s)", e)

    # ------------------------------------------------------------------ indexing
    def _embed(self, texts: list[str]) -> list[list[float]]:
        r = httpx.post(f"{self.url}/api/embed", json={"model": EMBED_MODEL, "input": texts}, timeout=120)
        r.raise_for_status()
        return r.json()["embeddings"]

    def build(self) -> int:
        """Index docs/knowledge/*.md (only re-embeds when the files changed). Returns chunk count."""
        if self._col is None:
            return 0
        files = sorted(self.docs_dir.glob("*.md"))
        self.chunks = [c for f in files for c in _chunks(f)]
        digest = hashlib.sha1("".join(c.text for c in self.chunks).encode()).hexdigest()
        if self._col.count() == len(self.chunks) and self._col.metadata.get("digest") == digest:
            log.info("📚 RAG documents: %d chunks from %d files (cached)", len(self.chunks), len(files))
            return len(self.chunks)
        try:
            # nomic-embed-text expects a task prefix on documents and queries
            vecs = self._embed([f"search_document: {c.text}" for c in self.chunks])
        except Exception as e:  # noqa: BLE001
            log.warning("📚 RAG documents unavailable (run: ollama pull %s): %s", EMBED_MODEL, e)
            self.chunks = []
            return 0
        if self._col.count():
            self._col.delete(ids=self._col.get()["ids"])
        self._col.add(ids=[f"{c.source}#{i}" for i, c in enumerate(self.chunks)], embeddings=vecs,
                      documents=[c.text for c in self.chunks],
                      metadatas=[{"source": c.source, "title": c.title} for c in self.chunks])
        self._col.modify(metadata={"digest": digest})
        log.info("📚 RAG documents: indexed %d chunks from %d files", len(self.chunks), len(files))
        return len(self.chunks)

    # ------------------------------------------------------------------ retrieval
    def search(self, question: str, k: int = 3) -> list[Chunk]:
        """Closest chunks, best first, each with its cosine similarity in .score."""
        if self._col is None or not self.chunks:
            return []
        try:
            q = self._embed([f"search_query: {question}"])[0]
        except Exception as e:  # noqa: BLE001
            log.debug("embedding failed: %s", e)
            return []
        res = self._col.query(query_embeddings=[q], n_results=min(k, len(self.chunks)))
        return [Chunk(m["source"], m["title"], d, 1 - dist)
                for d, m, dist in zip(res["documents"][0], res["metadatas"][0], res["distances"][0])]

    def _names(self) -> set[str]:
        """Proper nouns in the documents (Tunisia, Esperance, Sidi...): the topics they can answer."""
        words = {w.lower() for c in self.chunks for w in re.findall(r"\b[A-Z][a-zA-Z'-]{3,}", c.text)}
        return (words | {"tunisian", "tunisians", "algerian", "algerians"}) - _COMMON

    def relevant(self, question: str, k: int = 3) -> Optional[list[Chunk]]:
        """Chunks to answer from, or None if the documents don't cover the question.

        Hybrid retrieval: vector similarity, plus a keyword boost when a name from the question
        appears in the chunk. Embeddings miss rare names ("Esperance"); keywords miss paraphrases."""
        names = {w for w in re.findall(r"[a-z'-]{4,}", question.lower()) if w in self._names()}
        if not names:          # nothing in the question that the documents are about
            return None
        hits = self.search(question, k=len(self.chunks))
        # Only rare names boost (Esperance, Kabylie); "Algeria" is in most chunks and says nothing.
        rare = {n for n in names if sum(n in c.text.lower() for c in self.chunks) <= 3}
        for h in hits:
            if any(n in h.text.lower() for n in rare):
                h.score += KEYWORD_BOOST
        hits.sort(key=lambda h: h.score, reverse=True)
        if not hits or hits[0].score < MIN_SIMILARITY:
            return None
        return [h for h in hits[:k] if h.score >= hits[0].score - 0.08]

if __name__ == "__main__":   # python knowledge.py "where is sidi bou said?"
    import sys
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    kb = KnowledgeBase()
    kb.build()
    for q in sys.argv[1:] or ["Where is Sidi Bou Said?", "Who is the president of Algeria?",
                              "When was Esperance founded?", "What's the weather in Paris?"]:
        print(f"\n{q}")
        rel = kb.relevant(q)
        print("  ->", [f"{h.score:.2f} {h.source} > {h.title}" for h in rel] if rel else "not in documents")
