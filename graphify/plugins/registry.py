"""The language-plugin registry and its projection into graphify's tables.

graphify still dispatches through hard-coded module tables
(``detect.CODE_EXTENSIONS``, ``extract._DISPATCH``, ``extract._LANG_FAMILY_BY_EXT``,
``build._EDGE_LANG_FAMILY``, ...). Rather than rewrite every consumer, the
registry *projects* each accepted plugin into those tables, so every reader -
including ones that copy a table at import time - sees plugin languages
exactly like built-in ones.

Hook points (search for ``fork:plugins``): the last statement of
``detect.py``, ``extract.py`` and ``build.py`` calls :func:`project_into`.
``detect`` runs first in every import order that matters (the other two
import it), so discovery and conflict checks always see the complete
built-in tables. Modules that derive tables from ``CODE_EXTENSIONS`` at
import time (``watch``, ``extractors.markdown``) import ``detect`` first and
therefore need no hook of their own; plugins registered later at runtime are
projected into them too.

Once built-in languages move onto this registry the tables become derived
data and the projection layer can be deleted.
"""
from __future__ import annotations

import importlib
import sys
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from graphify.plugins.spec import LanguagePlugin, normalise_extension

_LOCK = threading.RLock()
_PLUGINS: dict[str, LanguagePlugin] = {}
_BY_EXT: dict[str, LanguagePlugin] = {}
_BY_SHEBANG: dict[str, LanguagePlugin] = {}
_BY_ALIAS: dict[str, LanguagePlugin] = {}
_SKIPPED: dict[str, list[str]] = {}   # plugin name -> human-readable reasons
_DISCOVERED = False
_BUILTINS: "_Builtins | None" = None
_PROJECTED_MODULES: set[str] = set()


@dataclass
class _Builtins:
    extensions: frozenset[str]
    shebangs: frozenset[str]
    aliases: frozenset[str]


@dataclass
class _Undo:
    ops: list[Callable[[], None]] = field(default_factory=list)


_UNDO: dict[str, _Undo] = {}  # plugin name -> how to retract its projection


def _warn(msg: str) -> None:
    print(f"[graphify] warning: language plugin: {msg}", file=sys.stderr)


def _builtins() -> _Builtins:
    """Snapshot graphify's own extensions/shebangs/aliases before any plugin
    is projected. Called only once detect is fully initialised."""
    global _BUILTINS
    if _BUILTINS is None:
        detect = sys.modules.get("graphify.detect") or importlib.import_module("graphify.detect")
        exts: set[str] = set()
        for attr in ("CODE_EXTENSIONS", "DOC_EXTENSIONS", "PAPER_EXTENSIONS",
                     "IMAGE_EXTENSIONS", "OFFICE_EXTENSIONS", "VIDEO_EXTENSIONS"):
            exts.update(e.lower() for e in getattr(detect, attr, ()))
        rcfile = importlib.import_module("graphify.rcfile")
        _BUILTINS = _Builtins(
            extensions=frozenset(exts),
            shebangs=frozenset(getattr(detect, "_SHEBANG_CODE_INTERPRETERS", ())),
            aliases=frozenset(rcfile.LANGUAGE_ALIASES),
        )
    return _BUILTINS


def _accept(plugin: LanguagePlugin) -> bool:
    """Claim the plugin's extensions/shebangs/aliases. Returns False (and
    records why) when it ends up owning no extension at all."""
    b = _builtins()
    reasons: list[str] = []
    owned_exts = []
    for ext in plugin.extensions:
        if ext in _BY_EXT:
            reasons.append(f"{ext} already claimed by plugin {_BY_EXT[ext].name!r}")
        elif ext in b.extensions and not plugin.override:
            reasons.append(f"{ext} is a built-in graphify extension (set override = true to claim it)")
        else:
            owned_exts.append(ext)
    if not owned_exts:
        _SKIPPED[plugin.name] = reasons or ["no extensions"]
        return False
    for ext in owned_exts:
        _BY_EXT[ext] = plugin
    for sb in plugin.shebangs:
        if sb in _BY_SHEBANG:
            reasons.append(f"shebang {sb!r} already claimed by plugin {_BY_SHEBANG[sb].name!r}")
        elif sb in b.shebangs and not plugin.override:
            reasons.append(f"shebang {sb!r} is built in (set override = true to claim it)")
        else:
            _BY_SHEBANG[sb] = plugin
    for alias in (plugin.name.lower(), *plugin.aliases):
        if alias in _BY_ALIAS or alias in b.aliases:
            if alias != plugin.name.lower() or alias in b.aliases:
                reasons.append(f"language name {alias!r} is already taken")
            continue
        _BY_ALIAS[alias] = plugin
    _PLUGINS[plugin.name] = plugin
    if reasons:
        _SKIPPED[plugin.name] = reasons
        for r in reasons:
            _warn(f"{plugin.name}: {r}")
    return True


def owned_extensions(plugin: LanguagePlugin) -> list[str]:
    return [ext for ext, p in _BY_EXT.items() if p is plugin]


def _owned_shebangs(plugin: LanguagePlugin) -> list[str]:
    return [sb for sb, p in _BY_SHEBANG.items() if p is plugin]


def _owned_aliases(plugin: LanguagePlugin) -> list[str]:
    return [a for a, p in _BY_ALIAS.items() if p is plugin]


# ── projection ──────────────────────────────────────────────────────────────

def _set_add(undo: _Undo, container: set, key: Any) -> None:
    if key not in container:
        container.add(key)
        undo.ops.append(lambda: container.discard(key))


def _dict_put(undo: _Undo, container: dict, key: Any, value: Any) -> None:
    missing = object()
    previous = container.get(key, missing)
    container[key] = value

    def restore() -> None:
        if previous is missing:
            container.pop(key, None)
        else:
            container[key] = previous
    undo.ops.append(restore)


def _frozenset_add(undo: _Undo, module: Any, attr: str, key: Any) -> None:
    current = getattr(module, attr, None)
    if current is None or key in current:
        return
    if isinstance(current, set):
        _set_add(undo, current, key)
        return
    setattr(module, attr, frozenset(current | {key}))
    undo.ops.append(lambda: setattr(module, attr, frozenset(getattr(module, attr) - {key})))


def _project_detect(mod: Any, plugin: LanguagePlugin, undo: _Undo) -> None:
    for ext in owned_extensions(plugin):
        _set_add(undo, mod.CODE_EXTENSIONS, ext)
    for sb in _owned_shebangs(plugin):
        _set_add(undo, mod._SHEBANG_CODE_INTERPRETERS, sb)


def _project_extract(mod: Any, plugin: LanguagePlugin, undo: _Undo) -> None:
    exts = owned_extensions(plugin)
    for ext in exts:
        _dict_put(undo, mod._DISPATCH, ext, plugin.extract_file)
        _dict_put(undo, mod._LANG_FAMILY_BY_EXT, ext, plugin.language_family)
        if plugin.case_insensitive:
            _frozenset_add(undo, mod, "_CASE_INSENSITIVE_EXTS", ext)
    for sb in _owned_shebangs(plugin):
        _dict_put(undo, mod._SHEBANG_DISPATCH, sb, plugin.extract_file)
    resolvers = list(plugin.resolvers)
    if plugin.extractor is None and plugin.queries:
        # Tags-query plugins get the generic cross-file pass (imports, typed
        # receivers), ahead of any resolvers the plugin brings itself.
        from graphify.plugins.query_resolver import make_resolver
        resolvers.insert(0, make_resolver(plugin))
    if resolvers and exts:
        from graphify import resolver_registry as rr
        # The resolver gate compares suffixes as written, so admit common casings.
        gate = frozenset({*exts, *(e.upper() for e in exts)})
        for i, fn in enumerate(resolvers):
            resolver = rr.LanguageResolver(f"plugin:{plugin.name}:{i}", gate, fn)
            rr.register(resolver)
            undo.ops.append(lambda r=resolver: rr._REGISTRY.remove(r) if r in rr._REGISTRY else None)


def _project_build(mod: Any, plugin: LanguagePlugin, undo: _Undo) -> None:
    for ext in owned_extensions(plugin):
        _dict_put(undo, mod._EDGE_LANG_FAMILY, ext, plugin.language_family)


def _project_rcfile(mod: Any, plugin: LanguagePlugin, undo: _Undo) -> None:
    exts = owned_extensions(plugin)
    if not exts:
        return
    for alias in _owned_aliases(plugin):
        _dict_put(undo, mod.LANGUAGE_ALIASES, alias, exts[0])


def _project_watch(mod: Any, plugin: LanguagePlugin, undo: _Undo) -> None:
    watched = getattr(mod, "_WATCHED_EXTENSIONS", None)
    for ext in owned_extensions(plugin):
        if isinstance(watched, set):
            _set_add(undo, watched, ext)
        elif watched is not None:
            _frozenset_add(undo, mod, "_WATCHED_EXTENSIONS", ext)


def _project_markdown(mod: Any, plugin: LanguagePlugin, undo: _Undo) -> None:
    for ext in owned_extensions(plugin):
        _frozenset_add(undo, mod, "_MD_CITEABLE_EXTS", ext)


_PROJECTORS: dict[str, Callable[[Any, LanguagePlugin, _Undo], None]] = {
    "graphify.rcfile": _project_rcfile,
    "graphify.detect": _project_detect,
    "graphify.extract": _project_extract,
    "graphify.build": _project_build,
    "graphify.watch": _project_watch,
    "graphify.extractors.markdown": _project_markdown,
}

# Modules that call project_into() themselves as their last statement. They
# are only ever projected after that call: before it they may be mid-import
# (detect finishes loading while extract is still importing its extractors).
_HOOKED = ("graphify.detect", "graphify.extract", "graphify.build")

# Modules without a hook, and the table whose presence means "initialised".
# When one is still mid-import it derives its table from the already-patched
# detect.CODE_EXTENSIONS, so skipping it is correct.
_UNHOOKED_READY_ATTR = {
    "graphify.rcfile": "LANGUAGE_ALIASES",
    "graphify.watch": "_WATCHED_EXTENSIONS",
    "graphify.extractors.markdown": "_MD_CITEABLE_EXTS",
}

_PROJECTED: dict[str, set[str]] = {}  # plugin name -> modules it is projected into


def _ready_modules() -> list[str]:
    names = [n for n in _HOOKED if n in _PROJECTED_MODULES]
    for name, attr in _UNHOOKED_READY_ATTR.items():
        mod = sys.modules.get(name)
        if mod is not None and hasattr(mod, attr):
            names.append(name)
    return names


def _project(plugin: LanguagePlugin, module_names: list[str]) -> None:
    undo = _UNDO.setdefault(plugin.name, _Undo())
    done = _PROJECTED.setdefault(plugin.name, set())
    for name in module_names:
        mod = sys.modules.get(name)
        if mod is None or name in done:
            continue
        done.add(name)
        try:
            _PROJECTORS[name](mod, plugin, undo)
        except AttributeError as exc:
            # An upstream merge renamed a table: tests/test_plugins_hooks.py
            # fails loudly, but a user's scan stays alive.
            _warn(f"cannot project {plugin.name!r} into {name}: {exc} "
                  "(an upstream change moved a table this fork patches)")


def ensure_discovered() -> None:
    global _DISCOVERED
    with _LOCK:
        if _DISCOVERED:
            return
        _DISCOVERED = True
        from graphify.plugins.discovery import discover
        for plugin in discover():
            if plugin.name in _PLUGINS:
                _warn(f"{plugin.origin}: a plugin named {plugin.name!r} is already loaded "
                      f"from {_PLUGINS[plugin.name].origin}; skipping")
                continue
            if _accept(plugin):
                _project(plugin, _ready_modules())
            else:
                for r in _SKIPPED.get(plugin.name, []):
                    _warn(f"{plugin.name} ({plugin.origin}) not loaded: {r}")
        # A spawned extraction worker: load the project the parent had active.
        from graphify.plugins.project import activate_from_env
        activate_from_env()


def project_into(module_name: str) -> None:
    """Hook entry point: the last statement of each module in ``_HOOKED``."""
    with _LOCK:
        if module_name != "graphify.detect" and "graphify.detect" not in sys.modules:
            importlib.import_module("graphify.detect")  # snapshots built-ins first
        _PROJECTED_MODULES.add(module_name)
        ensure_discovered()
        ready = _ready_modules()
        for plugin in list(_PLUGINS.values()):
            _project(plugin, ready)


# ── public API ──────────────────────────────────────────────────────────────

def register_language(plugin: LanguagePlugin, *, replace: bool = False) -> LanguagePlugin:
    """Register ``plugin`` at runtime (library use, tests). Projects it into
    every already-loaded hooked module."""
    with _LOCK:
        if "graphify.detect" not in sys.modules:
            importlib.import_module("graphify.detect")
        ensure_discovered()
        if plugin.name in _PLUGINS:
            if not replace:
                raise ValueError(f"language plugin {plugin.name!r} is already registered")
            unregister_language(plugin.name)
        if not _accept(plugin):
            raise ValueError(
                f"language plugin {plugin.name!r} owns no extension: "
                + "; ".join(_SKIPPED.get(plugin.name, []))
            )
        _project(plugin, _ready_modules())
        return plugin


def unregister_language(name: str) -> None:
    with _LOCK:
        plugin = _PLUGINS.pop(name, None)
        if plugin is None:
            return
        for table in (_BY_EXT, _BY_SHEBANG, _BY_ALIAS):
            for key in [k for k, p in table.items() if p is plugin]:
                del table[key]
        _PROJECTED.pop(name, None)
        undo = _UNDO.pop(name, None)
        if undo:
            for op in reversed(undo.ops):
                op()
        _SKIPPED.pop(name, None)


def registered_languages() -> list[LanguagePlugin]:
    ensure_discovered()
    return list(_PLUGINS.values())


def skipped_reasons() -> dict[str, list[str]]:
    return {k: list(v) for k, v in _SKIPPED.items()}


def plugin_for_path(path: Path | str) -> LanguagePlugin | None:
    """The plugin that owns ``path`` (after .graphifyrc remaps), if any."""
    from graphify.rcfile import effective_suffix
    suffix = effective_suffix(path)
    if not suffix:
        return None
    try:
        return _BY_EXT.get(normalise_extension(suffix))
    except ValueError:
        return None


def alias_extension(name: str) -> str | None:
    """Canonical extension for a plugin language name (``.graphifyrc``)."""
    ensure_discovered()
    plugin = _BY_ALIAS.get(name.strip().lower())
    if plugin is None:
        return None
    exts = owned_extensions(plugin)
    return exts[0] if exts else None


def cache_salt_for(path: Path | str) -> str | None:
    """AST-cache salt for a plugin-owned file: changes when the plugin,
    its queries or its grammar change, so stale extractions are not served."""
    if not _PLUGINS:
        return None
    plugin = plugin_for_path(path)
    if plugin is None:
        return None
    return f"plugin={plugin.name}@{plugin.fingerprint()}"


def _reset_for_tests() -> None:
    """Retract every plugin and forget discovery (tests only)."""
    global _DISCOVERED
    with _LOCK:
        from graphify.plugins import project
        project._reset_for_tests()
        for name in list(_PLUGINS):
            unregister_language(name)
        _SKIPPED.clear()
        _DISCOVERED = False
