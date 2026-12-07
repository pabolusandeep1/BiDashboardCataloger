"""Local vector embeddings for semantic search and similarity/overlap grouping.

Stored in the gitignored data dir as ``vector_index.npz``. Embedder selection
(env ``DASHBOARD_HUB_EMBEDDER``):
  * ``auto`` (default): sentence-transformers ``all-MiniLM-L6-v2`` if the package is installed
    AND the model is already cached locally (no download is attempted); otherwise hashing.
  * ``sentence-transformers``: same as auto but logs a warning if unavailable.
  * ``hash``: deterministic feature-hashing embedder (no dependencies, works offline).
"""
from __future__ import annotations

import hashlib
import logging
import os
import re
from pathlib import Path
from typing import Iterable

import numpy as np

from .common import NOT_DETECTED, data_dir, display_value

log = logging.getLogger("dashboard_hub.vectors")

INDEX_FILE = "vector_index.npz"
ST_MODEL = "sentence-transformers/all-MiniLM-L6-v2"

_STOPWORDS = frozenset(
    "a an the and or of for to in on at by with from is are be this that these those it its as "
    "data dashboard dashboards report reports iowa hhs page not detected".split()
)


def record_text(rec: dict) -> str:
    """Text used for embedding: only grounded fields (``Not detected`` values are skipped)."""
    parts = []
    for field in ("title", "program", "division", "data_summary", "filters_detected",
                  "lowest_geography", "platform", "parent_title"):
        val = display_value(rec.get(field))
        if val and val != NOT_DETECTED:
            parts.append(val)
    return " | ".join(parts)


class HashingEmbedder:
    """Feature-hashed word unigrams, bigrams, and character 4-grams (L2-normalized)."""

    name = "hash-v1"

    def __init__(self, dim: int = 1024):
        self.dim = dim

    @staticmethod
    def _bucket(token: str, dim: int) -> tuple[int, float]:
        h = int.from_bytes(hashlib.md5(token.encode("utf-8")).digest()[:8], "little")
        return h % dim, (1.0 if (h >> 63) & 1 else -1.0)

    def _features(self, text: str) -> dict[str, float]:
        words = [w for w in re.findall(r"[a-z0-9]+", text.lower()) if w not in _STOPWORDS and len(w) > 1]
        feats: dict[str, float] = {}
        for w in words:
            feats["w:" + w] = feats.get("w:" + w, 0) + 1.0
            padded = f"#{w}#"
            for i in range(len(padded) - 3):
                key = "c:" + padded[i:i + 4]
                feats[key] = feats.get(key, 0) + 0.3
        for a, b in zip(words, words[1:]):
            feats[f"b:{a}_{b}"] = feats.get(f"b:{a}_{b}", 0) + 1.0
        return feats

    def encode(self, texts: list[str]) -> np.ndarray:
        out = np.zeros((len(texts), self.dim), dtype=np.float32)
        for row, text in enumerate(texts):
            for tok, count in self._features(text).items():
                idx, sign = self._bucket(tok, self.dim)
                out[row, idx] += sign * np.log1p(count)
        norms = np.linalg.norm(out, axis=1, keepdims=True)
        norms[norms == 0] = 1.0
        return out / norms


class SentenceTransformerEmbedder:
    name = "st-all-MiniLM-L6-v2"

    def __init__(self):
        from sentence_transformers import SentenceTransformer  # optional

        # local_files_only: never download a model implicitly.
        self.model = SentenceTransformer(ST_MODEL, local_files_only=True)

    def encode(self, texts: list[str]) -> np.ndarray:
        vecs = self.model.encode(texts, normalize_embeddings=True, show_progress_bar=False)
        return np.asarray(vecs, dtype=np.float32)


_EMBEDDER_CACHE: dict[str, object] = {}


def get_embedder(preference: str | None = None):
    pref = (preference or os.environ.get("DASHBOARD_HUB_EMBEDDER", "auto")).lower()
    if pref in _EMBEDDER_CACHE:
        return _EMBEDDER_CACHE[pref]
    embedder = None
    if pref in ("auto", "sentence-transformers"):
        try:
            embedder = SentenceTransformerEmbedder()
        except Exception as exc:  # noqa: BLE001 - missing package or uncached model
            level = logging.WARNING if pref == "sentence-transformers" else logging.DEBUG
            log.log(level, "sentence-transformers unavailable (%s); using hashing embedder.", exc)
    embedder = embedder or HashingEmbedder()
    _EMBEDDER_CACHE[pref] = embedder
    return embedder


def _text_hash(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()


class VectorStore:
    def __init__(self, ddir: Path | None = None, embedder=None):
        self.path = (ddir or data_dir()) / INDEX_FILE
        self.embedder = embedder or get_embedder()
        self.ids: list[str] = []
        self.hashes: list[str] = []
        self.vectors = np.zeros((0, 1), dtype=np.float32)

    # ----------------------------------------------------------------- persistence
    def load(self) -> bool:
        if not self.path.exists():
            return False
        with np.load(self.path, allow_pickle=False) as npz:
            if str(npz["embedder"]) != self.embedder.name:
                log.info("Index built with %s; current embedder is %s. Rebuild needed.",
                         npz["embedder"], self.embedder.name)
                return False
            self.ids = [str(x) for x in npz["ids"]]
            self.hashes = [str(x) for x in npz["hashes"]]
            self.vectors = npz["vectors"].astype(np.float32)
        return True

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.stem + ".tmp.npz")
        np.savez_compressed(tmp, ids=np.array(self.ids, dtype=str), hashes=np.array(self.hashes, dtype=str),
                            vectors=self.vectors, embedder=np.array(self.embedder.name))
        tmp.replace(self.path)

    # ----------------------------------------------------------------- build / update
    def update(self, records: Iterable[dict]) -> dict:
        """Embed new/changed records, drop ids no longer in ``records``. Returns counts."""
        records = list(records)
        existing = {rid: (h, i) for i, (rid, h) in enumerate(zip(self.ids, self.hashes))}
        texts = {r["id"]: record_text(r) for r in records}
        new_ids, new_hashes, rows, to_embed = [], [], [], []
        reused = 0
        for rid, text in texts.items():
            h = _text_hash(text)
            new_ids.append(rid)
            new_hashes.append(h)
            if rid in existing and existing[rid][0] == h:
                rows.append(self.vectors[existing[rid][1]])
                reused += 1
            else:
                rows.append(None)
                to_embed.append((len(rows) - 1, text))
        if to_embed:
            embedded = self.embedder.encode([t for _, t in to_embed])
            for (pos, _), vec in zip(to_embed, embedded):
                rows[pos] = vec
        self.ids, self.hashes = new_ids, new_hashes
        self.vectors = np.vstack(rows).astype(np.float32) if rows else np.zeros((0, 1), dtype=np.float32)
        return {"embedded": len(to_embed), "reused": reused, "total": len(new_ids),
                "embedder": self.embedder.name}

    def ensure(self, records: list[dict]) -> "VectorStore":
        """Load the saved index and, in memory only, embed any records it lacks. Never writes."""
        self.load()
        self.update(records)
        return self

    # ----------------------------------------------------------------- queries
    def search(self, query: str, top_k: int = 20, min_score: float = 0.05) -> list[tuple[str, float]]:
        if not self.ids or not query.strip():
            return []
        q = self.embedder.encode([query])[0]
        scores = self.vectors @ q
        order = np.argsort(-scores)[:top_k]
        return [(self.ids[i], float(scores[i])) for i in order if scores[i] >= min_score]

    def similar_to(self, rid: str, top_k: int = 5) -> list[tuple[str, float]]:
        if rid not in self.ids:
            return []
        i = self.ids.index(rid)
        scores = self.vectors @ self.vectors[i]
        order = [j for j in np.argsort(-scores) if j != i][:top_k]
        return [(self.ids[j], float(scores[j])) for j in order]

    def similarity_groups(self, threshold: float = 0.6, ids: Iterable[str] | None = None) -> list[dict]:
        """Connected components of records whose pairwise cosine similarity >= threshold."""
        keep = [i for i, rid in enumerate(self.ids) if ids is None or rid in set(ids)]
        if len(keep) < 2:
            return []
        sub = self.vectors[keep]
        sims = sub @ sub.T
        parent = list(range(len(keep)))

        def find(x: int) -> int:
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x

        pairs = np.argwhere(np.triu(sims, k=1) >= threshold)
        for a, b in pairs:
            parent[find(int(a))] = find(int(b))
        comps: dict[int, list[int]] = {}
        for i in range(len(keep)):
            comps.setdefault(find(i), []).append(i)
        groups = []
        for members in comps.values():
            if len(members) < 2:
                continue
            block = sims[np.ix_(members, members)]
            off = block[~np.eye(len(members), dtype=bool)]
            groups.append({"ids": [self.ids[keep[m]] for m in members],
                           "mean_similarity": float(off.mean()), "max_similarity": float(off.max())})
        return sorted(groups, key=lambda g: (-len(g["ids"]), -g["mean_similarity"]))


def rebuild_index(records: list[dict], ddir: Path | None = None) -> dict:
    """Update and persist the on-disk index (called by the pipeline / Scrap UI only)."""
    store = VectorStore(ddir)
    store.load()
    stats = store.update(records)
    store.save()
    return stats
