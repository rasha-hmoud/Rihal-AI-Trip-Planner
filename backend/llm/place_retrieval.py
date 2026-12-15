"""
Semantic retrieval over Rihal's places (the retrieval step of the planner's RAG).

Each place is turned into a short text (names, category, description) and
embedded once. A visitor's request ("a quiet family evening with nature and
local food") is embedded the same way, and places are ranked by cosine
similarity. Vectors are cached by a hash of the place text, so a place is only
re-embedded when its data changes.
"""

from __future__ import annotations

import hashlib
import json
import os
from typing import Callable, Iterable

import numpy as np

EmbedFunction = Callable[[list[str]], list[list[float]]]

DEFAULT_EMBEDDING_MODEL = "text-embedding-3-small"

CACHE_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "place_embeddings.json"
)


def openai_embed(texts: list[str]) -> list[list[float]]:
    from openai import OpenAI

    client = OpenAI(api_key=os.getenv("OPENAI_API_KEY"))
    response = client.embeddings.create(
        model=os.getenv("OPENAI_EMBEDDING_MODEL", DEFAULT_EMBEDDING_MODEL),
        input=texts,
    )
    return [item.embedding for item in response.data]


def place_text(place: dict) -> str:
    """The text that represents a place in the vector index."""
    parts = [
        place.get("name_ar"),
        place.get("name_en"),
        place.get("category"),
        "outdoor" if place.get("is_outdoor") else "indoor",
        place.get("description"),
    ]
    return " | ".join(str(p) for p in parts if p)


def _text_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _normalize(matrix: np.ndarray) -> np.ndarray:
    norms = np.linalg.norm(matrix, axis=-1, keepdims=True)
    norms[norms == 0] = 1.0
    return matrix / norms


class PlaceIndex:
    """In-memory vector index of places with a JSON cache on disk."""

    def __init__(self, embed: EmbedFunction, cache_path: str | None = CACHE_PATH):
        self.embed = embed
        self.cache_path = cache_path
        self._cache: dict[str, dict] = self._load_cache()
        self._ids: list[str] = []
        self._matrix = np.zeros((0, 0))

    # ------------------------------------------------------------------
    def _load_cache(self) -> dict:
        if not self.cache_path or not os.path.exists(self.cache_path):
            return {}
        try:
            with open(self.cache_path, encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}

    def _save_cache(self) -> None:
        if not self.cache_path:
            return
        try:
            os.makedirs(os.path.dirname(self.cache_path), exist_ok=True)
            with open(self.cache_path, "w", encoding="utf-8") as f:
                json.dump(self._cache, f)
        except OSError:
            pass  # the cache only saves API calls; the index still works without it

    # ------------------------------------------------------------------
    def build(self, places: Iterable[dict]) -> "PlaceIndex":
        texts = {p["place_id"]: place_text(p) for p in places if p.get("place_id")}
        missing = [
            pid for pid, text in texts.items() if self._cache.get(pid, {}).get("hash") != _text_hash(text)
        ]
        if missing:
            vectors = self.embed([texts[pid] for pid in missing])
            for pid, vector in zip(missing, vectors):
                self._cache[pid] = {"hash": _text_hash(texts[pid]), "vector": list(map(float, vector))}
            self._save_cache()

        self._ids = list(texts)
        self._matrix = _normalize(np.array([self._cache[pid]["vector"] for pid in self._ids], dtype=float))
        return self

    def search(self, query: str) -> dict[str, float]:
        """Cosine similarity of every indexed place to the query."""
        if not self._ids or not query.strip():
            return {}
        q = _normalize(np.array(self.embed([query])[0], dtype=float))
        scores = self._matrix @ q
        return {pid: float(score) for pid, score in zip(self._ids, scores)}


_INDEXES: dict[int, PlaceIndex] = {}


def semantic_scores(places: list[dict], query: str, embed: EmbedFunction | None = None) -> dict[str, float]:
    """Similarity of each place to the query, reusing one index per embedding function."""
    embed = embed or openai_embed
    index = _INDEXES.get(id(embed))
    if index is None:
        index = PlaceIndex(embed, cache_path=CACHE_PATH if embed is openai_embed else None)
        _INDEXES[id(embed)] = index
    return index.build(places).search(query)
