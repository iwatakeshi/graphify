"""Cross-file resolution for tags-query plugins.

Runs once per declarative plugin, in graphify's language-resolver pass (after
the shared by-name call pass and stub rewiring). It only adds edges or
retargets existing ones in place, never deletes: on an incremental rebuild the
resolvers see scratch lists, and in-place edits are what persists.

What it resolves, for the plugin's own files:

* calls to an imported name (``from m import f`` / ``import m.{f as g}``)
  to ``m``'s top-level ``f()`` - including through an alias, which the shared
  pass cannot see;
* ``mod.f()`` where ``mod`` is an imported module, to the module's ``f()``;
* ``r.m()`` where ``r`` has a declared type ``T`` (``@binding.*``), and
  ``T.m()`` on a type name, to ``T``'s method ``.m()`` - ``T`` found through
  the file's imports first, else as the unique type of that name in the
  language family;
* stubs (type references, supertypes, ``impl`` blocks of types defined
  elsewhere) whose name the file imports, onto the imported definition.

Every lookup fails closed: zero or several candidates leave things as they are.
"""
from __future__ import annotations

import os
from collections import defaultdict
from dataclasses import dataclass
from typing import Callable, Iterable

from graphify.plugins.query_extractor import CONTAINER_KINDS, FACTS_KEY
from graphify.plugins.spec import LanguagePlugin

_TYPE_KINDS = CONTAINER_KINDS | {"type"}


@dataclass(frozen=True)
class _Import:
    name: str | None          # imported symbol; None = the module itself
    target: str | None        # canonical target file path, None = outside the corpus


def _norm(path: str) -> str:
    return os.path.normcase(os.path.normpath(path))


class _Files:
    """Matches file paths across absolute (fresh extraction) and root-relative
    (nodes carried over from a saved graph) spellings."""

    def __init__(self) -> None:
        self.keys: set[str] = set()
        # Keys by file name, so a lookup that misses the exact spelling only
        # compares paths ending in the same name instead of every file in the
        # corpus (a miss is common: imports of modules outside the corpus).
        self._by_name: dict[str, set[str]] = defaultdict(set)
        self._found: dict[str, frozenset[str]] = {}

    def add(self, source_file: str) -> str:
        key = _norm(source_file)
        if key not in self.keys:
            self.keys.add(key)
            self._by_name[os.path.basename(key)].add(key)
            self._found.clear()
        return key

    def find(self, path: str) -> frozenset[str]:
        want = _norm(path)
        hit = self._found.get(want)
        if hit is not None:
            return hit
        if want in self.keys:
            hit = frozenset({want})
        else:
            hit = frozenset(
                k for k in self._by_name.get(os.path.basename(want), ())
                if not os.path.isabs(k) and want.endswith(os.sep + k)
                or os.path.isabs(k) and not os.path.isabs(want) and k.endswith(os.sep + want)
            )
        self._found[want] = hit
        return hit


def make_resolver(plugin: LanguagePlugin) -> Callable[[list, list, list], None]:
    def resolve(per_file: list, all_nodes: list, all_edges: list) -> None:
        _resolve(plugin, per_file, all_nodes, all_edges)

    resolve.__qualname__ = resolve.__name__ = f"query_resolver[{plugin.name}]"
    return resolve


def _results(per_file: Iterable) -> Iterable[dict]:
    return (r for r in per_file if isinstance(r, dict))


def _file_source(result: dict) -> str | None:
    nodes = result.get("nodes") or []
    for node in nodes:
        if (node.get("metadata") or {}).get("kind") == "file" and node.get("source_file"):
            return str(node["source_file"])
    return str(nodes[0]["source_file"]) if nodes and nodes[0].get("source_file") else None


def _resolve(plugin: LanguagePlugin, per_file: list, all_nodes: list, all_edges: list) -> None:
    from graphify.extract import _lang_family  # loaded: we run inside extract()

    family = plugin.language_family
    files = _Files()
    node_by_id: dict[str, dict] = {}
    funcs: dict[tuple[str, str], set[str]] = defaultdict(set)       # (file, name) -> ids
    types_in: dict[tuple[str, str], set[str]] = defaultdict(set)    # (file, label) -> ids
    types_named: dict[str, set[str]] = defaultdict(set)             # label -> ids
    in_family: dict[str, bool] = {}

    def family_file(source_file: object) -> str | None:
        if not source_file:
            return None
        sf = str(source_file)
        ok = in_family.get(sf)
        if ok is None:
            ok = in_family[sf] = _lang_family(sf) == family
        return files.add(sf) if ok else None

    for node in all_nodes:
        nid = node.get("id")
        if not isinstance(nid, str):
            continue
        node_by_id[nid] = node
        key = family_file(node.get("source_file"))
        if key is None:
            continue
        label = str(node.get("label", ""))
        kind = (node.get("metadata") or {}).get("kind")
        if label.endswith("()") and not label.startswith("."):
            funcs[(key, label[:-2])].add(nid)
        elif kind in _TYPE_KINDS or (
            kind is None and label and "(" not in label and not label.startswith(".")
            and label != os.path.basename(str(node.get("source_file")))
        ):
            types_in[(key, label)].add(nid)
            types_named[label].add(nid)

    methods: dict[tuple[str, str], set[str]] = defaultdict(set)     # (owner, ".m()") -> ids
    calls_from: dict[str, list[dict]] = defaultdict(list)
    for edge in all_edges:
        rel = edge.get("relation")
        if rel == "method":
            target = node_by_id.get(edge.get("target"))
            if target is not None:
                methods[(edge.get("source"), str(target.get("label", "")))].add(edge["target"])
        elif rel == "calls":
            calls_from[edge.get("source")].append(edge)

    # Imports, per importing file.
    imports: dict[str, dict[str, _Import]] = defaultdict(dict)
    for result in _results(per_file):
        facts = result.get(FACTS_KEY) or {}
        if facts.get("language") != plugin.name:
            continue
        importer = _file_source(result)
        if not importer:
            continue
        key = files.add(importer)
        for fact in facts.get("imports") or []:
            target = None
            if fact.get("target"):
                target = os.path.join(os.path.dirname(importer), fact["target"])
            imports[key].setdefault(str(fact["local"]), _Import(fact.get("name"), target))

    def types_for(name: str, file_imports: dict[str, _Import]) -> set[str]:
        imp = file_imports.get(name)
        if imp is not None:
            if imp.target is None or imp.name is None:
                return set()   # from outside the corpus, or a module, not a type
            return {t for k in files.find(imp.target) for t in types_in.get((k, imp.name), ())}
        return types_named.get(name, set())

    def add_call(caller: str, target: str, rc: dict, *, confidence: str, context: str,
                 replace_label: str | None = None) -> None:
        existing = calls_from[caller]
        if any(e.get("target") == target for e in existing):
            return
        if replace_label is not None:
            # The shared pass bound the bare name to a same-named function
            # elsewhere; the import says otherwise. Retarget in place.
            for e in existing:
                if str(node_by_id.get(e.get("target"), {}).get("label")) == replace_label:
                    e["target"] = target
                    e["confidence"] = confidence
                    e["context"] = context
                    return
        edge = {
            "source": caller, "target": target, "relation": "calls",
            "confidence": confidence, "context": context,
            "source_file": rc.get("source_file", ""),
            "source_location": rc.get("source_location"), "weight": 1.0,
        }
        all_edges.append(edge)
        existing.append(edge)

    for result in _results(per_file):
        for rc in result.get("raw_calls") or []:
            if rc.get("language") != plugin.name:
                continue
            caller, callee = rc.get("caller_nid"), rc.get("callee")
            if not caller or not callee or caller not in node_by_id:
                continue
            key = family_file(rc.get("source_file"))
            file_imports = imports.get(key, {}) if key else {}

            if not rc.get("is_member_call"):
                imp = file_imports.get(callee)
                if imp is None or imp.target is None:
                    continue
                hits = {t for k in files.find(imp.target)
                        for t in funcs.get((k, imp.name or callee), ())}
                if len(hits) == 1:
                    add_call(caller, hits.pop(), rc, confidence="EXTRACTED",
                             context="import", replace_label=f"{callee}()")
                continue

            receiver_type = rc.get("receiver_type")
            receiver_name = rc.get("receiver_name")
            if receiver_name and receiver_type is None:
                imp = file_imports.get(receiver_name)
                if imp is not None and imp.name is None and imp.target is not None:
                    hits = {t for k in files.find(imp.target) for t in funcs.get((k, callee), ())}
                    if len(hits) == 1:
                        add_call(caller, hits.pop(), rc, confidence="EXTRACTED",
                                 context="module_call")
                    continue
            type_name = receiver_type or receiver_name
            if not type_name:
                continue
            owners = types_for(type_name, file_imports)
            if len(owners) != 1:
                continue
            hits = methods.get((next(iter(owners)), f".{callee}()"), set())
            if len(hits) == 1:
                add_call(caller, next(iter(hits)), rc, confidence="INFERRED",
                         context="typed_receiver" if receiver_type else "static_call")

    # Stubs named by an import: retarget onto the imported definition.
    stubs = {
        nid for nid, n in node_by_id.items()
        if not n.get("source_file") and (n.get("metadata") or {}).get("language") == plugin.name
    }
    if not stubs or not imports:
        return
    retargeted = False
    for edge in all_edges:
        key = family_file(edge.get("source_file"))
        file_imports = imports.get(key) if key else None
        if not file_imports:
            continue
        for end in ("source", "target"):
            nid = edge.get(end)
            if nid not in stubs:
                continue
            label = str(node_by_id[nid].get("label", ""))
            if label not in file_imports:
                continue
            owners = types_for(label, file_imports)
            if len(owners) == 1:
                edge[end] = next(iter(owners))
                retargeted = True
    if retargeted:
        referenced = {e.get("source") for e in all_edges} | {e.get("target") for e in all_edges}
        all_nodes[:] = [n for n in all_nodes if n.get("id") not in stubs or n.get("id") in referenced]
