"""Stable surface for language-plugin code.

Plugin extractors and resolvers should import from here, never from
``graphify.extract`` or ``graphify.extractors.*``: those private helpers are
renamed freely upstream, while this module is the fork's compatibility layer.

The extraction contract an extractor returns::

    {
        "nodes": [{"id", "label", "file_type": "code", "source_file",
                   "source_location": "L<line>", ...}],
        "edges": [{"source", "target", "relation", "confidence",
                   "source_file", "source_location", "weight", ...}],
        "raw_calls": [{"caller_nid", "callee", "is_member_call",
                       "source_file", "source_location"}],   # optional
    }

``raw_calls`` are calls the file could not resolve on its own; graphify's
shared cross-file pass binds them by name to definitions in files of the same
language family. :class:`ExtractionBuilder` produces this shape.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from graphify.extractors.base import (
    _file_stem,
    _make_id,
    _read_source_bytes,
    _read_text,
    active_scan_root,
)
from graphify.plugins.grammar import GrammarError, get_parser, load_language
from graphify.plugins.spec import GrammarSpec, ImportRules, LanguagePlugin

__all__ = [
    "ExtractionBuilder",
    "GrammarError",
    "GrammarSpec",
    "ImportRules",
    "LanguagePlugin",
    "active_scan_root",
    "file_stem",
    "get_parser",
    "load_language",
    "make_id",
    "node_text",
    "read_source_bytes",
]


def make_id(*parts: str) -> str:
    """graphify's normalised node id for the given parts."""
    return _make_id(*parts)


def file_stem(path: Path) -> str:
    """The id prefix graphify uses for symbols defined in ``path``."""
    return _file_stem(path)


def read_source_bytes(path: Path) -> bytes:
    """File bytes as UTF-8, with graphify's deterministic encoding fallback."""
    return _read_source_bytes(path)


def node_text(node: Any, source: bytes) -> str:
    """Source text of a tree-sitter node."""
    return _read_text(node, source)


def line_of(node: Any) -> int:
    return node.start_point[0] + 1


class ExtractionBuilder:
    """Accumulates nodes/edges/raw_calls for one file, de-duplicating ids."""

    def __init__(self, path: Path, language: str) -> None:
        self.path = path
        self.language = language
        self.source_file = str(path)
        self.stem = file_stem(path)
        self.file_id = make_id(self.source_file)
        self.nodes: list[dict] = []
        self.edges: list[dict] = []
        self.raw_calls: list[dict] = []
        self._ids: set[str] = set()
        self._edge_keys: set[tuple[str, str, str]] = set()
        self.add_node(self.file_id, path.name, 1, kind="file")

    def has_node(self, nid: str) -> bool:
        return nid in self._ids

    def add_node(
        self, nid: str, label: str, line: int, *, kind: str,
        callable_: bool = False, source_backed: bool = True, **metadata: Any,
    ) -> bool:
        """Add a node; returns False when ``nid`` already exists.

        ``source_backed=False`` makes a *stub*: a reference to a name defined
        elsewhere. graphify rewires a stub onto the unique real definition with
        the same label in the same language family.
        """
        if not nid or nid in self._ids:
            return False
        self._ids.add(nid)
        node: dict[str, Any] = {
            "id": nid,
            "label": label,
            "file_type": "code",
            "source_location": f"L{line}",
            "metadata": {"language": self.language, "kind": kind, **metadata},
        }
        # A stub carries an empty source_file: the schema requires the field,
        # and an empty value is what marks it unresolved for the rewire pass.
        node["source_file"] = self.source_file if source_backed else ""
        if callable_:
            node["_callable"] = True
        self.nodes.append(node)
        return True

    def add_edge(
        self, source: str, target: str, relation: str, line: int, *,
        confidence: str = "EXTRACTED", weight: float = 1.0,
        context: str | None = None, target_file: str | None = None,
    ) -> bool:
        key = (source, target, relation)
        if not source or not target or source == target or key in self._edge_keys:
            return False
        self._edge_keys.add(key)
        edge: dict[str, Any] = {
            "source": source,
            "target": target,
            "relation": relation,
            "confidence": confidence,
            "source_file": self.source_file,
            "source_location": f"L{line}",
            "weight": weight,
        }
        if context:
            edge["context"] = context
        if target_file:
            edge["target_file"] = target_file
        self.edges.append(edge)
        return True

    def add_raw_call(self, caller: str, callee: str, line: int, *, member: bool = False,
                     **extra: Any) -> None:
        """An unresolved call. ``extra`` keys travel with it to cross-file
        resolvers (the tags-query resolver reads ``receiver_type`` and
        ``receiver_name``)."""
        self.raw_calls.append({
            "caller_nid": caller,
            "callee": callee,
            "is_member_call": member,
            "source_file": self.source_file,
            "source_location": f"L{line}",
            "language": self.language,
            **{k: v for k, v in extra.items() if v is not None},
        })

    def add_stub(self, name: str, line: int, *, kind: str = "reference") -> str:
        """A stub node for a symbol defined elsewhere; returns its id."""
        nid = make_id(name)
        if nid not in self._ids:
            self.add_node(nid, name, line, kind=kind, source_backed=False)
        return nid

    def result(self) -> dict:
        return {"nodes": self.nodes, "edges": self.edges, "raw_calls": self.raw_calls}


def error_result(message: str) -> dict:
    return {"nodes": [], "edges": [], "error": message}
