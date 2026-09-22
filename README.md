# memory-file-graph-sync

A knowledge-graph index that sits beside an agent's plain Markdown memory files,
keeps itself in sync by content hash, and answers questions the files themselves
cannot.

## The problem

Agents that remember things in Markdown — a `MEMORY.md` plus a `memory/`
directory — work well for a week and degrade after that. The usual diagnosis is
that there is too much stored. That is not it. The problem is **structure**, not
volume.

A concrete case:

- Monday, you write: *Alice manages the auth team.*
- Tuesday, in a different file: *Permission issues relate to the auth team.*
- Wednesday, you ask: *who should I talk to about auth permissions?*

Chunked similarity search retrieves both notes, because both mention auth. It
then hands the agent two passages and no answer, because the answer is not in
either passage — it is in the **join** between them. No amount of better
embedding fixes that; the relationship was never stored as a relationship.

Four more failure modes follow from the same root:

| Failure | What it looks like |
|---|---|
| No relationships | Structural facts are stored as generic similar-looking text, so they can only be matched, never traversed. |
| No provenance | You can see that the agent believes something, but not which file it came from or how old it is, without reading the Markdown by hand. |
| Cross-project noise | Notes from one project surface while you are working on another, and get worse as the store grows. |
| Re-reading everything | Without change detection, keeping an index current means reparsing every file on every turn, so nobody runs it on every turn. |

## What this does

It builds a graph of **entities and relationships** from the same Markdown files
and keeps it current. `Alice manages the auth team` becomes:

```
Entity: Alice (Person)  --manages-->  Entity: auth team (Team)
```

Answering the Wednesday question is then a traversal, not a similarity match:

```
auth permissions --related_to--> auth team --managed_by--> Alice
```

Two things it deliberately does **not** do:

- **It never writes to your Markdown.** The files remain the source of truth,
  readable and editable by hand. This is an index beside them; delete the
  database and nothing is lost that cannot be rebuilt in seconds.
- **It does not replace lexical search.** Recall runs both and reports them
  separately, so a caller can tell when the graph had nothing to add rather than
  silently receiving what a plain search would have returned anyway.

## Architecture

```mermaid
flowchart TB
    subgraph disk["Your files — never modified"]
        MD[("MEMORY.md<br/>memory/*.md")]
    end

    subgraph startup["Phase 1 · startup"]
        H["content_hash()<br/>sha256 per file"]
        D{"hash changed?"}
        SK["skip<br/>(the common case)"]
        FG["forget_file()<br/>drop stale chunks + edges"]
        CH["split_chunks()<br/>400 tokens, 80 overlap"]
        EX["extract()<br/>rule-based triples"]
    end

    subgraph db[("SQLite graph · one file")]
        FILES["files<br/>path → sha256"]
        CHUNKS["chunks + FTS5"]
        ENT["entities"]
        REL["relationships<br/>with provenance"]
    end

    subgraph pre["Phase 2 · before each agent turn"]
        Q["query"]
        LEX["search_chunks()<br/>lexical"]
        SEED["find_entities()<br/>names in query + hits"]
        TRAV["neighbourhood()<br/>bounded traversal"]
        CTX["RecalledContext.render()<br/>facts, then evidence"]
    end

    subgraph post["Phase 3 · after each agent turn"]
        RESYNC["sync() again<br/>picks up the agent's own edits"]
    end

    MD --> H --> D
    D -->|no| SK
    D -->|yes| FG --> CH --> EX
    CH --> CHUNKS
    EX --> ENT
    EX --> REL
    H --> FILES

    Q --> LEX --> SEED
    CHUNKS --> LEX
    ENT --> SEED --> TRAV
    REL --> TRAV
    TRAV --> CTX
    LEX --> CTX
    CTX --> AGENT["agent prompt"]

    AGENT --> RESYNC --> MD
    RESYNC -.->|same code path as startup| H
```

The three phases are one operation called at three moments. That is what the
content hash buys: unchanged files — nearly all of them, nearly always — cost
one hash each and no parsing, which is what makes running this before *every*
turn affordable.

## Code map

| Path | Responsibility |
|---|---|
| `memgraph/config.py` | The `Config` dataclass and loading. Falls back to a small built-in YAML-subset parser when PyYAML is absent, so a missing dependency never blocks the agent. Owns file globbing and the scope key. |
| `memgraph/store.py` | The graph itself: SQLite schema for files, chunks, entities and relationships; FTS5 lexical search with a LIKE fallback; and `neighbourhood()`, a depth-bounded recursive CTE. Provenance is a column on every edge, not an afterthought. |
| `memgraph/extract.py` | Markdown → triples. Rule-based and deterministic, because incremental indexing needs the same input to yield the same graph. Also owns `split_chunks`, whose overlap keeps boundary-straddling facts intact. |
| `memgraph/index.py` | The sync loop. Hashes each file, re-indexes only what changed, forgets what was deleted, and returns an `IndexReport` of exactly what it touched. |
| `memgraph/recall.py` | Hybrid retrieval and rendering. Lexical hits seed entity lookup, entity lookup seeds traversal, and `render()` emits facts first with a source on every line. |
| `memory_sync.py` | CLI for the three phases — `startup`, `recall`, `index` — plus `status` and a self-contained `demo`. Wire `recall` into a pre-run hook and `index` into a post-run hook. |
| `tests/` | Offline tests over a temp workspace: chunk overlap, extraction determinism, the incremental path (added / unchanged / updated / deleted), source files staying untouched, scope isolation, and the cross-file recall that motivates the project. |

Reading order: `extract.py` for what a fact *is*, `store.py` for how it is kept,
`index.py` for how it stays current, `recall.py` for how it comes back out.

## Running it

```bash
pip install -r requirements.txt
python memory_sync.py demo
```

```
first sync : 2 added, 0 updated, 0 unchanged, 0 removed; 2 chunks, 4 relationships
second sync: 0 added, 0 updated, 2 unchanged, 0 removed; 0 chunks, 0 relationships

query: who should I talk to about auth permissions?

# Recalled memory

## Known facts
- Permission issues related to auth team  (staging.md)
- auth team owns sessions service  (MEMORY.md)
- Alice manages auth team  (MEMORY.md)
...
```

The second sync doing no work is the load-bearing line: that is what makes this
cheap enough to run before every turn.

Against your own files:

```bash
python memory_sync.py startup
python memory_sync.py recall "who owns the sessions service?"
python memory_sync.py status
python -m pytest tests -q
```

Configuration lives at `~/.config/agent-memory/config.yaml`:

```yaml
memory_root: ~/.agent/workspace
memory_globs:
  - MEMORY.md
  - memory/*.md
database: ~/.local/state/agent-memory/graph.sqlite3
chunk_tokens: 400
chunk_overlap: 80
max_recall_chunks: 6
max_hops: 2
scope: default
```

Use a different `scope` per project. That is the fix for cross-project noise:
scopes share the database file but never see each other's entities, chunks or
files, and there is a test that says so.

## Design notes

- **SQLite, not a graph database.** The working set is one person's memory files
  — thousands of nodes, not millions. Recursive CTEs handle bounded traversal
  fine at that size, and a single file with no server keeps installation to one
  command. Moving to a real graph backend means reimplementing `store.py` alone.
- **Rule-based extraction.** This runs before every turn, so it must be fast,
  offline and above all *deterministic* — otherwise the hash check cannot tell a
  real edit from model noise. The cost is coverage: the patterns catch
  structural sentences and ignore the rest. Swap in a model-based extractor by
  replacing `extract()`, as long as unchanged input still yields an unchanged
  graph.
- **Changed files are replaced wholesale.** Diffing at chunk level would be
  faster but risks leaving edges behind from deleted text, and a stale edge is
  worse than a fast rebuild of one file.
- **Traversal depth is bounded.** Not an optimisation — unbounded traversal from
  a well-connected entity returns the whole graph, which is no more useful as
  context than the raw files were.

## Upstream

This is an independent implementation of a pattern that open-source memory
engines have converged on. Worth reading:

- [Cognee](https://github.com/topoteretes/cognee) — builds knowledge graphs from
  conversational data, and the integration pattern (augment existing memory,
  scan on startup, recall before a run, index after) is the one modelled here.
- [cognee-integrations](https://github.com/topoteretes/cognee-integrations) —
  the agent-side plugins, including the Docker Compose setup for running a graph
  engine locally.
- [sqlite-vec](https://github.com/asg017/sqlite-vec) — the natural next step if
  you want embedding search alongside the FTS5 lexical index used here.
