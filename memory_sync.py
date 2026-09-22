#!/usr/bin/env python3
"""Command-line entry point for the three lifecycle phases.

    memory_sync.py startup                       # scan and index
    memory_sync.py recall "who handles auth?"    # context for the next turn
    memory_sync.py index                         # sync after an agent run
    memory_sync.py status                        # what is in the graph
    memory_sync.py demo                          # end-to-end, in a temp dir

Designed to be wired into an agent's pre-run and post-run hooks: `recall` writes
a context block to stdout, `index` is a no-op costing one hash per file when
nothing changed.
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path

from memgraph import Config, GraphStore, Indexer, load_config, recall


def _open(config: Config) -> GraphStore:
    return GraphStore(config.database_path, scope=config.scope)


def cmd_startup(config: Config, args) -> int:
    with _open(config) as store:
        report = Indexer(store, config).sync()
    if args.json:
        print(json.dumps(report.__dict__, indent=2, default=list))
    else:
        print(report.summary())
    return 0


def cmd_index(config: Config, args) -> int:
    return cmd_startup(config, args)


def cmd_recall(config: Config, args) -> int:
    with _open(config) as store:
        context = recall(store, args.query, config)
    if args.json:
        print(json.dumps(
            {
                "relationships": [r.sentence() for r in context.relationships],
                "chunks": [{"path": c.path, "ordinal": c.ordinal} for c in context.chunks],
                "sources": context.sources,
            },
            indent=2,
        ))
    else:
        rendered = context.render()
        print(rendered if rendered else "(nothing recalled)")
    return 0


def cmd_status(config: Config, args) -> int:
    with _open(config) as store:
        counts = store.counts()
        counts["fts"] = int(store.has_fts)
        files = store.known_files()
    print(json.dumps({"scope": config.scope, **counts, "files": files}, indent=2))
    return 0


DEMO_MEMORY = {
    "MEMORY.md": (
        "# Working memory\n\n"
        "Week 1. Alice manages the auth team, and has done since the rewrite.\n"
        "The auth team owns the sessions service.\n"
    ),
    "memory/staging.md": (
        "# Staging notes\n\n"
        "Week 2. Permission issues relate to the auth team; they showed up "
        "after the last deploy.\n"
        "The sessions service depends on the token cache.\n"
    ),
}


def cmd_demo(_config: Config, args) -> int:
    """Show the payoff: a query whose answer was never written down."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        for name, text in DEMO_MEMORY.items():
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, "utf-8")

        config = Config(memory_root=str(root), database=str(root / "graph.sqlite3"))
        with _open(config) as store:
            print("first sync :", Indexer(store, config).sync().summary())
            print("second sync:", Indexer(store, config).sync().summary())
            print()

            query = args.query or "who should I talk to about auth permissions?"
            print(f"query: {query}\n")
            print(recall(store, query, config).render() or "(nothing recalled)")
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default=None, help="path to config.yaml")
    parser.add_argument("--scope", default=None, help="override the memory scope")
    parser.add_argument("--json", action="store_true")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("startup", help="scan memory files and index new or changed ones")
    sub.add_parser("index", help="sync after an agent run")
    sub.add_parser("status", help="what is currently in the graph")
    recall_parser = sub.add_parser("recall", help="retrieve context for a query")
    recall_parser.add_argument("query")
    demo_parser = sub.add_parser("demo", help="end-to-end walkthrough in a temp dir")
    demo_parser.add_argument("query", nargs="?", default="")

    args = parser.parse_args(argv)
    config = load_config(args.config)
    if args.scope:
        config.scope = args.scope

    handlers = {
        "startup": cmd_startup,
        "index": cmd_index,
        "recall": cmd_recall,
        "status": cmd_status,
        "demo": cmd_demo,
    }
    return handlers[args.command](config, args)


if __name__ == "__main__":
    sys.exit(main())
