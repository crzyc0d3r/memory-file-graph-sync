"""Auto-recall: turn a query into context to prepend to the agent's prompt.

Retrieval is hybrid, and the two halves answer different questions.

*Lexical search* finds passages that mention the query's words. It is what
flat memory already does, and it is genuinely good at "show me what I wrote
about X".

*Graph traversal* answers the question flat memory cannot: "who handles auth
permissions?" when nobody ever wrote that sentence. The facts exist a week
apart -- Alice manages the auth team; permission issues relate to the auth team
-- and only a traversal connects them.

Running both and reporting them separately matters. A caller that sees an empty
``relationships`` list knows the graph had nothing to add, rather than silently
receiving the same chunks a plain search would have given.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import List

from .config import Config
from .store import Chunk, GraphStore, Relationship


@dataclass
class RecalledContext:
    chunks: List[Chunk] = field(default_factory=list)
    relationships: List[Relationship] = field(default_factory=list)
    sources: List[str] = field(default_factory=list)

    def is_empty(self) -> bool:
        return not self.chunks and not self.relationships

    def render(self, max_chars: int = 4000) -> str:
        """Format as a context block, facts first.

        Facts come first because they are short, dense and already resolved; the
        passages below them are evidence. Every line carries its source file, so
        the agent -- and whoever reads the transcript later -- can tell where a
        claim came from without opening anything.
        """
        if self.is_empty():
            return ""

        lines = ["# Recalled memory", ""]
        if self.relationships:
            lines.append("## Known facts")
            for relationship in self.relationships:
                origin = relationship.path.rsplit("/", 1)[-1]
                lines.append(f"- {relationship.sentence()}  ({origin})")
            lines.append("")
        if self.chunks:
            lines.append("## Relevant notes")
            for chunk in self.chunks:
                origin = chunk.path.rsplit("/", 1)[-1]
                snippet = chunk.text.strip().replace("\n", " ")
                lines.append(f"- [{origin}#{chunk.ordinal}] {snippet}")
        rendered = "\n".join(lines)
        if len(rendered) > max_chars:
            rendered = rendered[: max_chars - 3].rstrip() + "..."
        return rendered


def recall(store: GraphStore, query: str, config: Config) -> RecalledContext:
    """Retrieve memory relevant to ``query``."""
    scored = store.search_chunks(query, limit=config.max_recall_chunks * 2)
    chunks = [chunk for chunk, score in scored if score >= config.min_score]
    chunks = chunks[: config.max_recall_chunks]

    # Seed the traversal from entities named in the query *and* from entities
    # named in the retrieved passages. The second source is what lets a query
    # that names none of the graph's entities still reach the graph.
    seed_text = query + " " + " ".join(chunk.text for chunk in chunks)
    entities = store.find_entities(seed_text)
    relationships = store.neighbourhood(
        [e.id for e in entities if e.id is not None], hops=config.max_hops
    )

    sources = []
    for path in [c.path for c in chunks] + [r.path for r in relationships]:
        if path and path not in sources:
            sources.append(path)

    return RecalledContext(chunks=chunks, relationships=relationships, sources=sources)
