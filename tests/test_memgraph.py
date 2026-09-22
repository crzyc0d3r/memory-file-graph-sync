"""Everything runs offline against a temp directory and an in-file SQLite DB."""

from __future__ import annotations

from pathlib import Path

import pytest

from memgraph import Config, GraphStore, Indexer, recall
from memgraph.config import _mini_yaml, load_config
from memgraph.extract import classify, extract, split_chunks
from memgraph.index import content_hash


@pytest.fixture()
def workspace(tmp_path: Path) -> Config:
    (tmp_path / "memory").mkdir()
    (tmp_path / "MEMORY.md").write_text(
        "Alice manages the auth team.\nThe auth team owns the sessions service.\n",
        "utf-8",
    )
    (tmp_path / "memory" / "staging.md").write_text(
        "Permission issues relate to the auth team.\n", "utf-8"
    )
    return Config(
        memory_root=str(tmp_path),
        database=str(tmp_path / "graph.sqlite3"),
        chunk_tokens=40,
        chunk_overlap=8,
    )


@pytest.fixture()
def store(workspace: Config):
    with GraphStore(workspace.database_path, scope=workspace.scope) as handle:
        yield handle


# ------------------------------------------------------------------ chunking

def test_chunks_overlap_so_boundary_facts_survive():
    text = " ".join(f"w{i}" for i in range(100))
    chunks = split_chunks(text, size=40, overlap=10)
    assert len(chunks) > 1
    first, second = chunks[0].split(), chunks[1].split()
    assert first[-10:] == second[:10]


def test_short_text_is_one_chunk():
    assert split_chunks("a b c", size=40, overlap=8) == ["a b c"]


def test_empty_text_yields_no_chunks():
    assert split_chunks("", size=40, overlap=8) == []


def test_bad_chunk_parameters_rejected():
    with pytest.raises(ValueError):
        split_chunks("a b", size=10, overlap=10)
    with pytest.raises(ValueError):
        split_chunks("a b", size=0)


# ---------------------------------------------------------------- extraction

def test_extracts_the_structural_relationship():
    triples = extract("Alice manages the auth team.")
    assert ("Alice", "manages", "auth team") in [
        (s.name, p, t.name) for s, p, t in triples
    ]


def test_article_is_stripped_so_names_match_across_sentences():
    a = extract("Alice manages the auth team.")[0][2].name
    b = extract("The auth team owns the sessions service.")[0][0].name
    assert a == b == "auth team"


def test_extraction_is_deterministic():
    text = "Alice manages the auth team. The auth team owns the sessions service."
    assert extract(text) == extract(text)


def test_duplicate_triples_collapse():
    text = "Alice manages the auth team. Alice manages the auth team."
    assert len(extract(text)) == 1


def test_self_referential_triples_dropped():
    assert extract("The auth team owns the auth team.") == []


def test_pronoun_subjects_ignored():
    assert not any(s.name.lower() == "we" for s, _, _ in extract("We own the queue."))


def test_markdown_fields_become_relationships():
    triples = extract("- owner: Alice\n- status: blocked\n")
    predicates = {p for _, p, _ in triples}
    assert "owner" in predicates


def test_classify_types():
    assert classify("auth team") == "Team"
    assert classify("sessions service") == "System"
    assert classify("Alice") == "Person"
    assert classify("the big migration") == "Project"


# -------------------------------------------------------------- incremental

def test_first_sync_indexes_everything(workspace, store):
    report = Indexer(store, workspace).sync()
    assert len(report.added) == 2
    assert report.chunks >= 2
    assert report.relationships >= 3


def test_second_sync_does_no_work(workspace, store):
    Indexer(store, workspace).sync()
    report = Indexer(store, workspace).sync()
    assert report.added == [] and report.updated == []
    assert len(report.unchanged) == 2
    assert report.chunks == 0


def test_changed_file_is_reindexed_not_duplicated(workspace, store):
    indexer = Indexer(store, workspace)
    indexer.sync()
    before = store.counts()["chunks"]

    path = workspace.root_path / "MEMORY.md"
    path.write_text("Bob manages the auth team.\n", "utf-8")
    report = indexer.sync()

    assert report.updated == [str(path)]
    assert store.counts()["chunks"] <= before  # replaced, not appended
    facts = [r.sentence() for r in store.neighbourhood(
        [e.id for e in store.find_entities("Bob auth team")]
    )]
    assert any("Bob manages" in f for f in facts)
    assert not any("Alice manages" in f for f in facts)


def test_deleted_file_is_forgotten(workspace, store):
    indexer = Indexer(store, workspace)
    indexer.sync()
    (workspace.root_path / "memory" / "staging.md").unlink()
    report = indexer.sync()
    assert len(report.removed) == 1
    assert all("staging" not in path for path in store.known_files())


def test_source_files_are_never_modified(workspace, store):
    path = workspace.root_path / "MEMORY.md"
    before = content_hash(path)
    Indexer(store, workspace).sync()
    assert content_hash(path) == before


# ------------------------------------------------------------------- recall

def test_recall_connects_facts_written_in_different_files(workspace, store):
    """The question this project exists to answer.

    Nobody wrote "Alice handles auth permissions". Two facts a file apart imply
    it, and only a traversal finds that.
    """
    Indexer(store, workspace).sync()
    context = recall(store, "who handles auth permissions?", workspace)
    facts = " | ".join(r.sentence() for r in context.relationships)
    assert "Alice manages auth team" in facts


def test_recall_reports_provenance(workspace, store):
    Indexer(store, workspace).sync()
    context = recall(store, "auth team", workspace)
    assert context.sources
    assert all(Path(source).exists() for source in context.sources)
    assert "MEMORY.md" in context.render()


def test_recall_on_an_unrelated_query_is_empty(workspace, store):
    Indexer(store, workspace).sync()
    context = recall(store, "quarterly revenue forecast spreadsheet", workspace)
    assert context.is_empty()
    assert context.render() == ""


def test_render_is_truncated_not_unbounded(workspace, store):
    Indexer(store, workspace).sync()
    rendered = recall(store, "auth team", workspace).render(max_chars=120)
    assert len(rendered) <= 120
    assert rendered.endswith("...")


def test_scopes_do_not_bleed_into_each_other(workspace):
    """Cross-project noise is a real failure mode, so it gets a real test."""
    with GraphStore(workspace.database_path, scope="project-a") as a:
        Indexer(a, workspace).sync()
        assert a.counts()["files"] == 2
    with GraphStore(workspace.database_path, scope="project-b") as b:
        assert b.known_files() == []
        assert recall(b, "auth team", workspace).is_empty()


def test_traversal_depth_is_bounded(workspace, store):
    Indexer(store, workspace).sync()
    seeds = [e.id for e in store.find_entities("Alice")]
    assert len(store.neighbourhood(seeds, hops=0)) <= len(
        store.neighbourhood(seeds, hops=2)
    )


# ------------------------------------------------------------------- config

def test_mini_yaml_parses_scalars_and_lists():
    data = _mini_yaml(
        "# comment\nmemory_root: ~/notes\nchunk_tokens: 200\nmemory_globs:\n  - MEMORY.md\n  - memory/*.md\n"
    )
    assert data["memory_root"] == "~/notes"
    assert data["chunk_tokens"] == 200
    assert data["memory_globs"] == ["MEMORY.md", "memory/*.md"]


def test_missing_config_falls_back_to_defaults(tmp_path):
    config = load_config(str(tmp_path / "nope.yaml"))
    assert config.chunk_tokens == 400


def test_unknown_config_keys_are_ignored(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text("chunk_tokens: 128\nnot_a_real_key: 5\n", "utf-8")
    assert load_config(str(path)).chunk_tokens == 128


def test_memory_files_are_deduplicated(tmp_path):
    (tmp_path / "MEMORY.md").write_text("x", "utf-8")
    config = Config(memory_root=str(tmp_path), memory_globs=["MEMORY.md", "*.md"])
    assert len(config.memory_files()) == 1
