"""Embeddings über einen separaten kleinen llama-server (--embedding). Nicht generativ, eigenes Budget."""

from __future__ import annotations

import httpx
import numpy as np

from ..config import EmbedConfig


class Embedder:
    def __init__(self, cfg: EmbedConfig):
        self.cfg = cfg
        self._http = httpx.Client(base_url=cfg.base_url, timeout=120)

    def _embed(self, texts: list[str]) -> np.ndarray:
        out = []
        for i in range(0, len(texts), self.cfg.batch_size):
            r = self._http.post("/v1/embeddings", json={"model": self.cfg.model_id, "input": texts[i:i + self.cfg.batch_size]})
            r.raise_for_status()
            out += [d["embedding"] for d in sorted(r.json()["data"], key=lambda d: d["index"])]
        mat = np.asarray(out, dtype=np.float32)
        norms = np.linalg.norm(mat, axis=1, keepdims=True)
        return mat / np.maximum(norms, 1e-9)

    def embed_documents(self, texts: list[str]) -> np.ndarray:
        return self._embed([self.cfg.doc_prefix + t[:2000] for t in texts])

    def embed_query(self, text: str) -> np.ndarray:
        return self._embed([self.cfg.query_prefix + text])[0]

    def health(self) -> bool:
        try:
            return self._http.get("/health", timeout=3).status_code == 200
        except httpx.HTTPError:
            return False
