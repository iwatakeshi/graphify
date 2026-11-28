"""Declarative extraction from a tree-sitter tags query.

The query follows the ``tags.scm`` conventions tree-sitter grammars already
use (https://tree-sitter.github.io/tree-sitter/4-code-navigation.html), plus a
few graphify-specific captures. Every pattern names its subject with
``@name``.

Definitions — ``@definition.<kind>`` on the defining node:
    callable kinds   function method constructor macro test
    container kinds  class interface struct enum module trait type union
                     protocol namespace object record mixin extension
    ``impl``         a container that reopens a type (``impl Foo { ... }``,
                     ``extension Foo { ... }``): methods inside attach to
                     ``Foo``'s node, or to a stub graphify rewires onto ``Foo``
                     when another file defines it
    any other kind   (constant, variable, field, variant, ...) a plain member

    Nesting comes from source ranges: a definition inside a container gets
    ``method`` (callables) or ``contains`` edges from it; top-level ones hang
    off the file node.

References — ``@reference.<kind>`` on the referring node:
    ``call``            ``@name`` is the callee; an optional ``@receiver``
                        marks a member call (``obj.f()``). ``self``/``this``
                        receivers and types defined in the same file resolve
                        locally; other member calls are left unresolved
    ``import``          ``@name`` is the module path or file string, looked up
                        from the file's directory, each ancestor up to the
                        scan root, then ``[imports] search`` directories
    ``inherits``        the enclosing container inherits ``@name``
    ``implementation``  the enclosing container implements ``@name``
    ``type``            the enclosing definition references type ``@name``

Other captures (``@doc``, ``@local.*`` ...) are ignored.
"""
from __future__ import annotations

import os
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from graphify.plugins.api import (
    ExtractionBuilder,
    active_scan_root,
    error_result,
    line_of,
    make_id,
    node_text,
    read_source_bytes,
)
from graphify.plugins.grammar import GrammarError, get_parser, load_language
from graphify.plugins.spec import LanguagePlugin

CALLABLE_KINDS = frozenset({"function", "method", "constructor", "macro", "test"})
CONTAINER_KINDS = frozenset({
    "class", "interface", "struct", "enum", "module", "trait", "type", "union",
    "protocol", "namespace", "object", "record", "mixin", "extension", "impl",
})
_SELF_RECEIVERS = frozenset({"self", "this", "Self"})

_QUERIES: dict[tuple[str, str], Any] = {}
_QUERY_LOCK = threading.Lock()


def compile_query(plugin: LanguagePlugin) -> Any:
    assert plugin.grammar is not None and plugin.queries
    key = (plugin.name, plugin.fingerprint())
    query = _QUERIES.get(key)
    if query is None:
        with _QUERY_LOCK:
            query = _QUERIES.get(key)
            if query is None:
                from tree_sitter import Query
                query = _QUERIES[key] = Query(load_language(plugin.grammar), plugin.queries)
    return query


@dataclass
class _Def:
    node: Any
    name: str
    kind: str
    nid: str = ""
    label: str = ""

    @property
    def start(self) -> int:
        return self.node.start_byte

    @property
    def end(self) -> int:
        return self.node.end_byte

    @property
    def is_callable(self) -> bool:
        return self.kind in CALLABLE_KINDS

    @property
    def is_container(self) -> bool:
        return self.kind in CONTAINER_KINDS


def _strip_quotes(text: str) -> str:
    text = text.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'`":
        return text[1:-1]
    return text


def _innermost(defs: list[_Def], node: Any, *, want=None) -> _Def | None:
    """Smallest definition whose range contains ``node`` (ties: the later one)."""
    best: _Def | None = None
    s, e = node.start_byte, node.end_byte
    for d in defs:
        if d.start <= s and e <= d.end and (want is None or want(d)):
            if best is None or (d.end - d.start) <= (best.end - best.start):
                best = d
    return best


def _resolve_import(plugin: LanguagePlugin, path: Path, raw: str) -> Path | None:
    rel = raw
    if plugin.imports.separator:
        rel = rel.replace(plugin.imports.separator, "/")
    rel = rel.lstrip("/") if not os.path.isabs(rel) else rel
    if not rel or rel in (".", ".."):
        return None
    # The importing file's directory, then each ancestor up to the scan root
    # (module paths are usually rooted at a package directory: `app/users`
    # imported from inside `app/`), then the configured search directories.
    bases: list[Path] = [path.parent]
    root = active_scan_root()
    if root is not None:
        here = Path(os.path.abspath(path.parent))
        root_abs = Path(os.path.abspath(root))
        if here.is_relative_to(root_abs):
            while here != root_abs:
                here = here.parent
                bases.append(here)
        bases += [root / s for s in plugin.imports.search]
    for base in bases:
        for candidate in (rel, *(rel + ext for ext in plugin.extensions)):
            target = Path(os.path.normpath(base / candidate))
            if target.is_file() and target.suffix.lower() in plugin.extensions:
                return target
    return None


def extract_with_queries(plugin: LanguagePlugin, path: Path) -> dict:
    assert plugin.grammar is not None
    try:
        parser = get_parser(plugin.grammar)
        query = compile_query(plugin)
    except GrammarError as exc:
        return error_result(f"{plugin.name} grammar failed to load: {exc}")
    except Exception as exc:  # QueryError and friends
        return error_result(f"{plugin.name} tags query failed to compile: {exc}")

    from tree_sitter import QueryCursor

    try:
        source = read_source_bytes(path)
        tree = parser.parse(source)
    except Exception as exc:
        return error_result(str(exc))

    out = ExtractionBuilder(path, plugin.name)
    defs: list[_Def] = []
    calls: list[tuple[Any, str, str | None]] = []
    imports: list[tuple[Any, str]] = []
    relations: list[tuple[Any, str, str]] = []  # (node, relation, name)

    for _pattern, caps in QueryCursor(query).matches(tree.root_node):
        name_nodes = caps.get("name") or []
        if not name_nodes:
            continue
        name = node_text(name_nodes[0], source).strip()
        if not name:
            continue
        for cap, nodes in caps.items():
            if cap.startswith("definition."):
                defs.append(_Def(nodes[0], name, cap.split(".", 1)[1]))
            elif cap == "reference.call":
                receiver = caps.get("receiver")
                calls.append((nodes[0], name, node_text(receiver[0], source) if receiver else None))
            elif cap == "reference.import":
                imports.append((nodes[0], _strip_quotes(name)))
            elif cap == "reference.inherits":
                relations.append((nodes[0], "inherits", name))
            elif cap == "reference.implementation":
                relations.append((nodes[0], "implements", name))
            elif cap == "reference.type":
                relations.append((nodes[0], "references", name))

    # Outer definitions first, so a parent's id exists before its children's.
    defs.sort(key=lambda d: (d.start, -d.end))
    containers = [d for d in defs if d.is_container]
    # Types this file defines itself (an `impl`/`extension` of one reopens it).
    local_types = {d.name for d in containers if d.kind != "impl"}
    for d in defs:
        line = line_of(d.node)
        parent = _innermost(
            [c for c in containers if c is not d and not (c.start == d.start and c.end == d.end)],
            d.node,
        )
        parent_id = parent.nid if parent else None
        if d.kind == "impl":
            d.label = d.name
            if d.name in local_types:
                # Reopen a type defined in this file: share its id.
                d.nid = make_id(parent_id or out.stem, d.name)
                if out.add_node(d.nid, d.label, line, kind="type"):
                    out.add_edge(parent_id or out.file_id, d.nid, "contains", line)
            else:
                # A type defined elsewhere: hang the members off a stub, which
                # graphify rewires onto the unique real definition.
                d.nid = out.add_stub(d.name, line, kind="type")
                out.add_edge(out.file_id, d.nid, "references", line,
                             confidence="INFERRED", context="extension")
            continue
        d.nid = make_id(parent_id or out.stem, d.name)
        if d.is_callable:
            in_type = parent is not None
            d.label = f".{d.name}()" if in_type else f"{d.name}()"
            if out.add_node(d.nid, d.label, line, kind=d.kind, callable_=True):
                out.add_edge(parent_id or out.file_id, d.nid, "method" if in_type else "contains", line)
        else:
            d.label = d.name
            if out.add_node(d.nid, d.label, line, kind=d.kind):
                out.add_edge(parent_id or out.file_id, d.nid, "contains", line)

    # Same-file call resolution by label; everything else goes to raw_calls.
    by_label: dict[str, list[_Def]] = {}
    for d in defs:
        if d.is_callable and d.nid:
            by_label.setdefault(d.label, []).append(d)
    callables = [d for d in defs if d.is_callable]
    for node, callee, receiver in calls:
        caller = _innermost(callables, node)
        if caller is None:
            continue  # module-level calls have no caller node, as in the built-ins
        line = line_of(node)
        member = receiver is not None
        if member and receiver in _SELF_RECEIVERS:
            owner = _innermost(containers, caller.node)
            target = make_id(owner.nid, callee) if owner else None
            if target and out.has_node(target):
                out.add_edge(caller.nid, target, "calls", line)
                continue
        if member and receiver in local_types:
            # `Type.method()` on a type this file defines.
            owners = [c for c in containers if c.name == receiver and c.nid]
            target_ids = {make_id(o.nid, callee) for o in owners} & {
                d.nid for d in callables}
            if len(target_ids) == 1:
                out.add_edge(caller.nid, target_ids.pop(), "calls", line)
                continue
        candidates = by_label.get(f".{callee}()" if member else f"{callee}()", [])
        targets = {c.nid for c in candidates}
        if len(targets) == 1 and caller.nid not in targets:
            out.add_edge(caller.nid, targets.pop(), "calls", line)
        elif caller.nid not in targets:
            out.add_raw_call(caller.nid, callee, line, member=member)

    for node, raw in imports:
        line = line_of(node)
        target = _resolve_import(plugin, path, raw)
        if target is not None:
            out.add_edge(out.file_id, make_id(str(target)), "imports_from", line,
                         target_file=str(target))
        else:
            last = raw.replace(plugin.imports.separator or "/", "/").rstrip("/").split("/")[-1]
            module = last.split(".")[0] if not plugin.imports.separator == "." else last
            if module:
                out.add_edge(out.file_id, out.add_stub(module, line, kind="module"),
                             "imports", line)

    for node, relation, name in relations:
        line = line_of(node)
        want = (lambda d: d.is_container) if relation in ("inherits", "implements") else None
        owner = _innermost(defs, node, want=want)
        source_id = owner.nid if owner else out.file_id
        local = {d.nid for d in defs if d.is_container and d.name == name and d.nid}
        target = next(iter(local)) if len(local) == 1 else out.add_stub(name, line, kind="type")
        out.add_edge(source_id, target, relation, line,
                     confidence="EXTRACTED" if len(local) == 1 else "INFERRED")

    return out.result()
