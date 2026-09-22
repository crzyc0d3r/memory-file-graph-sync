"""Turn Markdown prose into entities and relationships.

Extraction here is rule-based on purpose. A memory layer runs before *every*
agent turn, so it has to be fast, free, offline and above all deterministic:
the same file must produce the same graph every time, or incremental indexing
cannot tell a real change from model noise. Rules are also inspectable — when a
wrong edge shows up you can find the pattern that made it.

The cost is coverage. These patterns catch the structural sentences that matter
("X manages Y", "X owns Y", "X depends on Y") and ignore the rest. Swapping in a
model-based extractor means replacing this one function, as long as it stays
deterministic for unchanged input.
"""

from __future__ import annotations

import re
from typing import List, Sequence, Tuple

from .store import Entity

# --------------------------------------------------------------------- types

PERSON_HINTS = ("alice", "bob", "carol", "dave", "erin")
TEAM_WORDS = ("team", "squad", "guild", "group", "crew")
SYSTEM_WORDS = ("service", "api", "database", "pipeline", "cluster", "queue", "cache")
PROJECT_WORDS = ("project", "migration", "rollout", "launch", "initiative")


def classify(name: str) -> str:
    """Best-effort node type. Wrong types cost little; wrong edges cost a lot."""
    lowered = name.lower()
    if any(word in lowered for word in TEAM_WORDS):
        return "Team"
    if any(word in lowered for word in SYSTEM_WORDS):
        return "System"
    if any(word in lowered for word in PROJECT_WORDS):
        return "Project"
    if lowered in PERSON_HINTS:
        return "Person"
    # A bare capitalised single word in prose is usually a person or product.
    if re.fullmatch(r"[A-Z][a-z]+", name):
        return "Person"
    return "Thing"


# ---------------------------------------------------------------- patterns

# A noun phrase: an optional article, then capitalised or lowercase words.
NP = r"(?:the\s+)?([A-Za-z][\w'-]*(?:\s+[a-z][\w'-]*){0,3})"

PATTERNS: Sequence[Tuple[str, re.Pattern[str]]] = (
    ("manages", re.compile(rf"\b{NP}\s+(?:manages|manage|leads|lead|runs|run|heads|head)\s+{NP}", re.I)),
    ("owns", re.compile(rf"\b{NP}\s+(?:owns|own|maintains|maintain|(?:is|are) responsible for)\s+{NP}", re.I)),
    ("depends_on", re.compile(rf"\b{NP}\s+(?:depends? on|relies? on|calls?)\s+{NP}", re.I)),
    ("part_of", re.compile(rf"\b{NP}\s+(?:(?:is|are) part of|belongs? to|sits? in)\s+{NP}", re.I)),
    ("reports_to", re.compile(rf"\b{NP}\s+reports to\s+{NP}", re.I)),
    ("related_to", re.compile(rf"\b{NP}\s+(?:affects?|impacts?|blocks?|relates? to|related to)\s+{NP}", re.I)),
    ("uses", re.compile(rf"\b{NP}\s+(?:uses?|(?:is|are) built on|(?:is|are) deployed on)\s+{NP}", re.I)),
)

# Markdown "- key: value" lines are the other reliable source of structure.
FIELD = re.compile(r"^\s*[-*]\s*([A-Za-z][\w \-]{0,40}?)\s*:\s*(.+?)\s*$")

_STOP_HEAD = {"we", "i", "it", "they", "there", "this", "that", "you", "he", "she"}


def _clean(raw: str) -> str:
    name = re.sub(r"\s+", " ", raw).strip(" .,;:!?-")
    name = re.sub(r"^(?:the|a|an)\s+", "", name, flags=re.I)
    return name


def _usable(name: str) -> bool:
    return bool(name) and len(name) > 1 and name.lower() not in _STOP_HEAD


def extract(text: str) -> List[Tuple[Entity, str, Entity]]:
    """All (source, predicate, target) triples found in ``text``.

    Deterministic and order-stable: duplicates are dropped by first appearance,
    never by set iteration order.
    """
    found: List[Tuple[Entity, str, Entity]] = []
    seen = set()

    def add(source_name: str, predicate: str, target_name: str) -> None:
        source_name, target_name = _clean(source_name), _clean(target_name)
        if not (_usable(source_name) and _usable(target_name)):
            return
        if source_name.lower() == target_name.lower():
            return
        key = (source_name.lower(), predicate, target_name.lower())
        if key in seen:
            return
        seen.add(key)
        found.append(
            (
                Entity(source_name, classify(source_name)),
                predicate,
                Entity(target_name, classify(target_name)),
            )
        )

    for line in text.splitlines():
        field = FIELD.match(line)
        if field:
            key, value = field.group(1).strip(), field.group(2).strip()
            # "- owner: Alice" becomes (Alice, owns, <enclosing subject>)? No --
            # without the enclosing heading that edge would be invented. Record
            # it as a plain relation between the key and the value instead.
            predicate = re.sub(r"\W+", "_", key.lower()).strip("_") or "related_to"
            add(value, predicate, key)
            continue
        for predicate, pattern in PATTERNS:
            for match in pattern.finditer(line):
                add(match.group(1), predicate, match.group(2))

    return found


def split_chunks(text: str, size: int = 400, overlap: int = 80) -> List[str]:
    """Split on whitespace-delimited tokens with an overlap.

    Overlap is what keeps a fact that straddles a boundary intact in at least
    one chunk. Without it, exactly the sentences that connect two topics -- the
    ones worth retrieving -- are the ones most likely to be cut in half.
    """
    if size <= 0:
        raise ValueError("size must be positive")
    if not 0 <= overlap < size:
        raise ValueError("overlap must be non-negative and smaller than size")

    tokens = text.split()
    if not tokens:
        return []
    step = size - overlap
    chunks = []
    for start in range(0, len(tokens), step):
        window = tokens[start : start + size]
        if not window:
            break
        chunks.append(" ".join(window))
        if start + size >= len(tokens):
            break
    return chunks
