"""SQLite-backed graph store: entities, relationships, and the chunks they came from.

Why SQLite and not a graph database: the working set here is one developer's
memory files, which is thousands of nodes, not millions. A single file with no
server keeps the whole thing installable in one command, and recursive CTEs
handle bounded traversal perfectly well at this size. Swapping in a real graph
backend means reimplementing this one module.

Provenance is a first-class column, not an afterthought. The failure mode this
whole project exists to fix is memory you cannot interrogate: you can see that
the agent believes something, but not where it learned it or how old that is.
Every node and edge here carries the file and chunk it came from.
"""

from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

SCHEMA = """
CREATE TABLE IF NOT EXISTS files (
    path        TEXT PRIMARY KEY,
    sha256      TEXT NOT NULL,
    scope       TEXT NOT NULL DEFAULT 'default',
    indexed_at  REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS chunks (
    id          INTEGER PRIMARY KEY,
    path        TEXT NOT NULL,
    ordinal     INTEGER NOT NULL,
    text        TEXT NOT NULL,
    scope       TEXT NOT NULL DEFAULT 'default',
    created_at  REAL NOT NULL,
    UNIQUE (path, ordinal)
);

CREATE TABLE IF NOT EXISTS entities (
    id          INTEGER PRIMARY KEY,
    name        TEXT NOT NULL,
    kind        TEXT NOT NULL,
    scope       TEXT NOT NULL DEFAULT 'default',
    UNIQUE (name, scope)
);

CREATE TABLE IF NOT EXISTS relationships (
    id          INTEGER PRIMARY KEY,
    source_id   INTEGER NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
    predicate   TEXT NOT NULL,
    target_id   INTEGER NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
    chunk_id    INTEGER REFERENCES chunks(id) ON DELETE CASCADE,
    path        TEXT NOT NULL,
    observed_at REAL NOT NULL,
    UNIQUE (source_id, predicate, target_id, chunk_id)
);

CREATE INDEX IF NOT EXISTS idx_rel_source ON relationships(source_id);
CREATE INDEX IF NOT EXISTS idx_rel_target ON relationships(target_id);
CREATE INDEX IF NOT EXISTS idx_chunks_path ON chunks(path);
"""

# Full-text search over chunk text. Created separately because FTS5 is a
# compile-time option and a small number of Python builds ship without it; the
# store degrades to LIKE matching rather than failing.
FTS_SCHEMA = """
CREATE VIRTUAL TABLE IF NOT EXISTS chunk_fts USING fts5(
    text, content='chunks', content_rowid='id'
);
"""


@dataclass(frozen=True)
class Entity:
    name: str
    kind: str
    id: Optional[int] = None


@dataclass(frozen=True)
class Relationship:
    source: str
    predicate: str
    target: str
    path: str = ""
    observed_at: float = 0.0

    def sentence(self) -> str:
        return f"{self.source} {self.predicate.replace('_', ' ')} {self.target}"


@dataclass(frozen=True)
class Chunk:
    path: str
    ordinal: int
    text: str
    id: Optional[int] = None


class GraphStore:
    def __init__(self, database: str | Path = ":memory:", scope: str = "default") -> None:
        self.scope = scope
        if database != ":memory:":
            Path(database).parent.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(str(database))
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("PRAGMA foreign_keys = ON")
        self.connection.executescript(SCHEMA)
        self.has_fts = self._try_fts()
        self.connection.commit()

    def _try_fts(self) -> bool:
        try:
            self.connection.executescript(FTS_SCHEMA)
            return True
        except sqlite3.OperationalError:
            return False

    def close(self) -> None:
        self.connection.close()

    def __enter__(self) -> "GraphStore":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # --------------------------------------------------------------- files
    def file_hash(self, path: str) -> Optional[str]:
        row = self.connection.execute(
            "SELECT sha256 FROM files WHERE path = ? AND scope = ?", (path, self.scope)
        ).fetchone()
        return row["sha256"] if row else None

    def record_file(self, path: str, sha256: str) -> None:
        self.connection.execute(
            "INSERT INTO files (path, sha256, scope, indexed_at) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(path) DO UPDATE SET sha256 = excluded.sha256, "
            "indexed_at = excluded.indexed_at",
            (path, sha256, self.scope, time.time()),
        )

    def known_files(self) -> List[str]:
        rows = self.connection.execute(
            "SELECT path FROM files WHERE scope = ? ORDER BY path", (self.scope,)
        ).fetchall()
        return [row["path"] for row in rows]

    def forget_file(self, path: str) -> None:
        """Drop everything derived from a file that is gone or has changed.

        Relationships cascade from chunks; entities left with no relationships
        are cleaned up so the graph does not accumulate orphans.
        """
        if self.has_fts:
            self.connection.execute(
                "DELETE FROM chunk_fts WHERE rowid IN "
                "(SELECT id FROM chunks WHERE path = ? AND scope = ?)",
                (path, self.scope),
            )
        self.connection.execute(
            "DELETE FROM chunks WHERE path = ? AND scope = ?", (path, self.scope)
        )
        self.connection.execute("DELETE FROM files WHERE path = ?", (path,))
        self._prune_entities()

    def _prune_entities(self) -> None:
        self.connection.execute(
            "DELETE FROM entities WHERE id NOT IN "
            "(SELECT source_id FROM relationships UNION SELECT target_id FROM relationships)"
        )

    # -------------------------------------------------------------- writes
    def add_chunk(self, path: str, ordinal: int, text: str) -> int:
        cursor = self.connection.execute(
            "INSERT INTO chunks (path, ordinal, text, scope, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (path, ordinal, text, self.scope, time.time()),
        )
        chunk_id = int(cursor.lastrowid)
        if self.has_fts:
            self.connection.execute(
                "INSERT INTO chunk_fts (rowid, text) VALUES (?, ?)", (chunk_id, text)
            )
        return chunk_id

    def upsert_entity(self, name: str, kind: str) -> int:
        self.connection.execute(
            "INSERT INTO entities (name, kind, scope) VALUES (?, ?, ?) "
            "ON CONFLICT(name, scope) DO NOTHING",
            (name, kind, self.scope),
        )
        row = self.connection.execute(
            "SELECT id FROM entities WHERE name = ? AND scope = ?", (name, self.scope)
        ).fetchone()
        return int(row["id"])

    def add_relationship(
        self, source: Entity, predicate: str, target: Entity, chunk_id: int, path: str
    ) -> None:
        source_id = self.upsert_entity(source.name, source.kind)
        target_id = self.upsert_entity(target.name, target.kind)
        self.connection.execute(
            "INSERT OR IGNORE INTO relationships "
            "(source_id, predicate, target_id, chunk_id, path, observed_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (source_id, predicate, target_id, chunk_id, path, time.time()),
        )

    def commit(self) -> None:
        self.connection.commit()

    # --------------------------------------------------------------- reads
    def search_chunks(self, query: str, limit: int = 10) -> List[Tuple[Chunk, float]]:
        """Lexical search over chunk text, best match first."""
        terms = [t for t in _words(query) if len(t) > 2]
        if not terms:
            return []
        if self.has_fts:
            match = " OR ".join(terms)
            try:
                rows = self.connection.execute(
                    "SELECT c.id, c.path, c.ordinal, c.text, bm25(chunk_fts) AS rank "
                    "FROM chunk_fts JOIN chunks c ON c.id = chunk_fts.rowid "
                    "WHERE chunk_fts MATCH ? AND c.scope = ? "
                    "ORDER BY rank LIMIT ?",
                    (match, self.scope, limit),
                ).fetchall()
                # bm25 returns lower-is-better; map to a 0..1-ish score.
                return [
                    (Chunk(r["path"], r["ordinal"], r["text"], r["id"]), 1.0 / (1.0 - r["rank"]))
                    for r in rows
                ]
            except sqlite3.OperationalError:
                pass
        return self._search_like(terms, limit)

    def _search_like(self, terms: Sequence[str], limit: int) -> List[Tuple[Chunk, float]]:
        rows = self.connection.execute(
            "SELECT id, path, ordinal, text FROM chunks WHERE scope = ?", (self.scope,)
        ).fetchall()
        scored = []
        for row in rows:
            words = set(_words(row["text"]))
            overlap = sum(1 for term in terms if term in words)
            if overlap:
                scored.append(
                    (Chunk(row["path"], row["ordinal"], row["text"], row["id"]),
                     overlap / len(terms))
                )
        scored.sort(key=lambda pair: pair[1], reverse=True)
        return scored[:limit]

    def find_entities(self, text: str) -> List[Entity]:
        """Entities whose name appears in ``text``.

        This is the bridge from a free-text query into the graph: match names,
        then traverse. It is why "who handles auth permissions?" can reach a
        fact written down weeks earlier in different words.
        """
        lowered = text.lower()
        rows = self.connection.execute(
            "SELECT id, name, kind FROM entities WHERE scope = ?", (self.scope,)
        ).fetchall()
        return [
            Entity(row["name"], row["kind"], row["id"])
            for row in rows
            if row["name"].lower() in lowered
        ]

    def neighbourhood(self, entity_ids: Iterable[int], hops: int = 2, limit: int = 60):
        """Relationships within ``hops`` of the seed entities.

        A recursive CTE with a depth bound. The bound is not an optimisation —
        it is the whole point. Unbounded traversal from a well-connected entity
        returns the entire graph, which is no more useful as context than the
        raw files were.
        """
        seeds = list(entity_ids)
        if not seeds:
            return []
        placeholders = ",".join("?" for _ in seeds)
        rows = self.connection.execute(
            f"""
            WITH RECURSIVE reachable(id, depth) AS (
                SELECT id, 0 FROM entities WHERE id IN ({placeholders})
                UNION
                SELECT CASE WHEN r.source_id = reachable.id THEN r.target_id
                            ELSE r.source_id END, reachable.depth + 1
                FROM relationships r
                JOIN reachable
                  ON r.source_id = reachable.id OR r.target_id = reachable.id
                WHERE reachable.depth < ?
            )
            SELECT DISTINCT s.name AS source, r.predicate, t.name AS target,
                   r.path, r.observed_at
            FROM relationships r
            JOIN entities s ON s.id = r.source_id
            JOIN entities t ON t.id = r.target_id
            WHERE r.source_id IN (SELECT id FROM reachable)
               OR r.target_id IN (SELECT id FROM reachable)
            ORDER BY r.observed_at DESC
            LIMIT ?
            """,
            (*seeds, hops, limit),
        ).fetchall()
        return [
            Relationship(r["source"], r["predicate"], r["target"], r["path"], r["observed_at"])
            for r in rows
        ]

    def counts(self) -> Dict[str, int]:
        return {
            table: int(
                self.connection.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"]
            )
            for table in ("files", "chunks", "entities", "relationships")
        }


def _words(text: str) -> List[str]:
    return [
        word
        for word in "".join(c.lower() if c.isalnum() else " " for c in text).split()
        if word
    ]
