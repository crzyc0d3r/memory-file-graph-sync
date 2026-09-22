"""Startup scan and post-run sync, both hash-driven.

Two phases in the lifecycle use this module:

* **on startup** -- walk the memory files, index anything new or changed, drop
  anything deleted;
* **after each agent run** -- the same walk, so edits the agent itself made to
  its Markdown are reflected before the next turn.

They are the same operation, which is why there is one method. The content hash
is what makes it cheap enough to run on every turn: unchanged files, which is
almost all of them almost always, cost one hash each and no parsing at all.

The Markdown files are never written to. They remain the source of truth and
stay readable and editable by hand; this is an index beside them, and deleting
the database loses nothing that cannot be rebuilt.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import List

from .config import Config
from .extract import extract, split_chunks
from .store import GraphStore


def content_hash(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(65536), b""):
            digest.update(block)
    return digest.hexdigest()


@dataclass
class IndexReport:
    added: List[str] = field(default_factory=list)
    updated: List[str] = field(default_factory=list)
    unchanged: List[str] = field(default_factory=list)
    removed: List[str] = field(default_factory=list)
    chunks: int = 0
    relationships: int = 0

    @property
    def touched(self) -> int:
        return len(self.added) + len(self.updated) + len(self.removed)

    def summary(self) -> str:
        return (
            f"{len(self.added)} added, {len(self.updated)} updated, "
            f"{len(self.unchanged)} unchanged, {len(self.removed)} removed; "
            f"{self.chunks} chunks, {self.relationships} relationships"
        )


class Indexer:
    def __init__(self, store: GraphStore, config: Config) -> None:
        self.store = store
        self.config = config

    def sync(self) -> IndexReport:
        """Bring the graph in line with the files on disk."""
        report = IndexReport()
        on_disk = self.config.memory_files()
        seen = set()

        for path in on_disk:
            key = str(path)
            seen.add(key)
            digest = content_hash(path)
            previous = self.store.file_hash(key)

            if previous == digest:
                report.unchanged.append(key)
                continue

            if previous is not None:
                # Re-index by replacing wholesale. Diffing chunks would be
                # faster but risks leaving edges behind from deleted text, and
                # a stale edge is worse than a slow rebuild of one file.
                self.store.forget_file(key)
                report.updated.append(key)
            else:
                report.added.append(key)

            chunks, relations = self._index_file(path)
            report.chunks += chunks
            report.relationships += relations
            self.store.record_file(key, digest)

        for known in self.store.known_files():
            if known not in seen:
                self.store.forget_file(known)
                report.removed.append(known)

        self.store.commit()
        return report

    def _index_file(self, path: Path) -> tuple[int, int]:
        text = path.read_text("utf-8", errors="replace")
        chunks = split_chunks(text, self.config.chunk_tokens, self.config.chunk_overlap)
        relations = 0
        for ordinal, chunk in enumerate(chunks):
            chunk_id = self.store.add_chunk(str(path), ordinal, chunk)
            for source, predicate, target in extract(chunk):
                self.store.add_relationship(source, predicate, target, chunk_id, str(path))
                relations += 1
        return len(chunks), relations
