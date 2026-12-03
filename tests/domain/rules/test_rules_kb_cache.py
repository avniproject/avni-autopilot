"""The rules knowledge base's embedding cache mirrors the catalog: vectors of
rows a sync removed are dropped without any embedding call."""

from __future__ import annotations

import json
from pathlib import Path

from domain.rules.knowledge_base import KnowledgeBase


class _CountingEmbedder:
    def __init__(self) -> None:
        self.calls = 0

    def embed(self, texts: list[str], input_type: str) -> list[list[float]]:
        self.calls += 1
        return [[1.0, 0.0, 0.0] for _text in texts]


def _row(name: str) -> dict:
    return {"name": name, "kind": "method", "signature": f"x.{name}()", "use_when": "", "example_snippet": ""}


def test_vectors_of_rows_no_longer_in_the_catalog_are_dropped_without_embedding(tmp_path: Path) -> None:
    catalog = tmp_path / "helpers" / "entities" / "individual.json"
    catalog.parent.mkdir(parents=True)
    (tmp_path / "examples").mkdir()
    catalog.write_text(json.dumps([_row("Individual.kept"), _row("Individual.removed")]), encoding="utf-8")
    first = _CountingEmbedder()
    KnowledgeBase(tmp_path, embedder=first).rebuild()
    assert first.calls == 1
    catalog.write_text(json.dumps([_row("Individual.kept")]), encoding="utf-8")

    second = _CountingEmbedder()
    KnowledgeBase(tmp_path, embedder=second).rebuild()

    assert second.calls == 0
    keys = set(json.loads((tmp_path / ".embeddings.json").read_text(encoding="utf-8"))["entries"])
    assert keys == {key for key in keys if "kept" in key}
    assert len(keys) == 1


def test_a_cache_that_matches_the_catalog_is_not_rewritten(tmp_path: Path) -> None:
    catalog = tmp_path / "helpers" / "entities" / "individual.json"
    catalog.parent.mkdir(parents=True)
    (tmp_path / "examples").mkdir()
    catalog.write_text(json.dumps([_row("Individual.kept")]), encoding="utf-8")
    KnowledgeBase(tmp_path, embedder=_CountingEmbedder()).rebuild()
    cache = tmp_path / ".embeddings.json"
    written = cache.stat().st_mtime_ns

    KnowledgeBase(tmp_path, embedder=_CountingEmbedder()).rebuild()

    assert cache.stat().st_mtime_ns == written
