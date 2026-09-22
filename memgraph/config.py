"""Configuration, read from YAML if PyYAML is present and from a tiny built-in
parser if it is not.

The dependency-free fallback is deliberate: a memory layer that refuses to start
because a config parser is missing is worse than useless, since the agent it
serves still has to run.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List

DEFAULT_CONFIG_PATH = "~/.config/agent-memory/config.yaml"


@dataclass
class Config:
    # Where the agent already keeps its memory. These files are never modified.
    memory_root: str = "~/.agent/workspace"
    memory_globs: List[str] = field(default_factory=lambda: ["MEMORY.md", "memory/*.md"])

    # Where the graph lives.
    database: str = "~/.local/state/agent-memory/graph.sqlite3"

    # Chunking. Overlap keeps a fact that straddles a boundary intact in at
    # least one chunk.
    chunk_tokens: int = 400
    chunk_overlap: int = 80

    # Recall.
    max_recall_chunks: int = 6
    max_hops: int = 2
    min_score: float = 0.05

    # Scope. Memories are partitioned so one project's notes cannot surface in
    # another's queries -- the cross-project bleed that makes flat memory
    # degrade as it grows.
    scope: str = "default"

    @property
    def root_path(self) -> Path:
        return Path(os.path.expanduser(self.memory_root))

    @property
    def database_path(self) -> Path:
        return Path(os.path.expanduser(self.database))

    def memory_files(self) -> List[Path]:
        """Every Markdown file the agent treats as memory, deduplicated."""
        found: List[Path] = []
        root = self.root_path
        for pattern in self.memory_globs:
            found.extend(sorted(root.glob(pattern)))
        seen, unique = set(), []
        for path in found:
            if path.is_file() and path not in seen:
                seen.add(path)
                unique.append(path)
        return unique


_SCALAR = re.compile(r"^\s*([A-Za-z_][\w-]*)\s*:\s*(.*)$")
_ITEM = re.compile(r"^\s*-\s+(.*)$")


def _mini_yaml(text: str) -> Dict[str, Any]:
    """Enough YAML for this config: scalars, and lists of scalars."""
    data: Dict[str, Any] = {}
    current_key: str | None = None
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        item = _ITEM.match(line)
        if item and current_key:
            data.setdefault(current_key, []).append(_coerce(item.group(1)))
            continue
        scalar = _SCALAR.match(line)
        if scalar:
            key, raw = scalar.group(1), scalar.group(2).strip()
            if raw == "":
                current_key = key
                data[key] = []
            else:
                current_key = None
                data[key] = _coerce(raw)
    return data


def _coerce(raw: str) -> Any:
    raw = raw.strip().strip('"').strip("'")
    if raw.lower() in {"true", "false"}:
        return raw.lower() == "true"
    try:
        return int(raw)
    except ValueError:
        pass
    try:
        return float(raw)
    except ValueError:
        return raw


def load_config(path: str | None = None) -> Config:
    """Load config, falling back to defaults when the file does not exist."""
    resolved = Path(os.path.expanduser(path or DEFAULT_CONFIG_PATH))
    if not resolved.exists():
        return Config()
    text = resolved.read_text("utf-8")
    try:
        import yaml  # type: ignore

        data = yaml.safe_load(text) or {}
    except ImportError:
        data = _mini_yaml(text)
    known = {f for f in Config.__dataclass_fields__}
    return Config(**{k: v for k, v in data.items() if k in known})
