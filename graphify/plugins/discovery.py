"""Find language plugins on disk and in installed packages.

Sources, in priority order (the first plugin to claim an extension keeps it):

1. ``GRAPHIFY_LANGUAGE_PLUGINS`` - ``os.pathsep``-separated plugin
   directories, or parents of plugin directories.
2. The user plugin directory: ``$GRAPHIFY_CONFIG_HOME/languages`` or
   ``$XDG_CONFIG_HOME/graphify/languages`` (default
   ``~/.config/graphify/languages``), one sub-directory per plugin.
3. Installed packages exposing the ``graphify.languages`` entry-point group.
   An entry point may load a :class:`LanguagePlugin`, a list of them, a
   plugin directory path, or a zero-argument callable returning any of those.

Project plugins (``<project>/.graphify/languages/``) are handled by
:mod:`graphify.plugins.project`: they follow the scan root and need trust.

``GRAPHIFY_NO_PLUGINS=1`` disables discovery entirely.

A plugin directory holds ``language.toml``::

    name = "mylang"
    version = "0.1.0"
    extensions = [".myl"]          # default: grammar's tree-sitter.json file-types
    aliases = []                  # extra names for .graphifyrc language.<ext>=
    shebangs = []                 # interpreters for extensionless scripts
    family = "mylang"               # default: name
    case_insensitive = false
    override = false              # may claim extensions graphify already handles

    [grammar]                     # exactly one of module / library / source
    source = "~/src/tree-sitter-mylang"
    # library = "build/mylang.dylib"
    # module = "tree_sitter_mylang"
    # symbol = "tree_sitter_mylang"  # default tree_sitter_<grammar name>

    [queries]
    tags = "queries/tags.scm"     # default: <dir>/tags.scm, then grammar's queries/tags.scm

    [imports]
    separator = "::"
    search = ["src", "lib"]       # scan-root-relative directories

    [python]                      # optional code hooks, imported lazily
    extractor = "plugin.py:extract"
    resolvers = ["plugin.py:resolve"]

Relative paths are resolved against the plugin directory; ``~`` expands.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any, Iterable, Iterator

from graphify.plugins.spec import GrammarSpec, ImportRules, LanguagePlugin, LazyCallable

MANIFEST = "language.toml"
ENTRY_POINT_GROUP = "graphify.languages"


class PluginLoadError(ValueError):
    pass


def plugins_disabled() -> bool:
    return os.environ.get("GRAPHIFY_NO_PLUGINS", "").strip().lower() in ("1", "true", "yes", "on")


def user_config_dir() -> Path:
    """``$GRAPHIFY_CONFIG_HOME``, else ``$XDG_CONFIG_HOME/graphify``, else
    ``~/.config/graphify``."""
    base = os.environ.get("GRAPHIFY_CONFIG_HOME")
    if base:
        return Path(base).expanduser()
    xdg = os.environ.get("XDG_CONFIG_HOME")
    root = Path(xdg).expanduser() if xdg else Path.home() / ".config"
    return root / "graphify"


def user_plugin_dir() -> Path:
    return user_config_dir() / "languages"


def _resolve(base: Path, raw: str) -> Path:
    p = Path(os.path.expanduser(str(raw)))
    return (p if p.is_absolute() else (base / p)).resolve()


def _tree_sitter_json(source: Path | None) -> dict:
    if source is None:
        return {}
    for candidate in (source / "tree-sitter.json", source.parent / "tree-sitter.json"):
        if candidate.is_file():
            try:
                data = json.loads(candidate.read_text(encoding="utf-8"))
                grammars = data.get("grammars") or []
                return grammars[0] if grammars else {}
            except (OSError, ValueError):
                return {}
    return {}


def _str_list(value: Any, key: str, where: Path) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        return (value,)
    if isinstance(value, list) and all(isinstance(v, str) for v in value):
        return tuple(value)
    raise PluginLoadError(f"{where}: {key} must be a string or list of strings")


def load_plugin_dir(directory: Path) -> LanguagePlugin:
    """Build a plugin from ``<directory>/language.toml``."""
    import tomllib

    directory = Path(directory).expanduser().resolve()
    manifest = directory / MANIFEST
    try:
        data = tomllib.loads(manifest.read_text(encoding="utf-8"))
    except OSError as exc:
        raise PluginLoadError(f"{manifest}: {exc}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise PluginLoadError(f"{manifest}: {exc}") from exc

    name = data.get("name") or directory.name
    if not isinstance(name, str):
        raise PluginLoadError(f"{manifest}: name must be a string")

    grammar = None
    ts_json: dict = {}
    g = data.get("grammar") or {}
    if g:
        source = _resolve(directory, g["source"]) if g.get("source") else None
        ts_json = _tree_sitter_json(source)
        try:
            grammar = GrammarSpec(
                name=g.get("name") or ts_json.get("name") or name,
                module=g.get("module"),
                function=g.get("function", "language"),
                library=_resolve(directory, g["library"]) if g.get("library") else None,
                source=source,
                symbol=g.get("symbol"),
            )
        except ValueError as exc:
            raise PluginLoadError(f"{manifest}: {exc}") from exc
        if source is not None and not source.exists():
            raise PluginLoadError(f"{manifest}: grammar source {source} does not exist")
        if grammar.library is not None and not Path(grammar.library).is_file():
            raise PluginLoadError(f"{manifest}: grammar library {grammar.library} does not exist")

    extensions = _str_list(data.get("extensions"), "extensions", manifest)
    if not extensions:
        extensions = tuple(f".{ft.lstrip('.')}" for ft in ts_json.get("file-types", []) if isinstance(ft, str))
    if not extensions:
        raise PluginLoadError(f"{manifest}: no extensions (set `extensions = [\".ext\"]`)")

    queries_text = None
    query_files: list[Path] = []
    q = data.get("queries") or {}
    tags_entries = _str_list(q.get("tags"), "queries.tags", manifest)
    if tags_entries:
        query_files = [_resolve(directory, t) for t in tags_entries]
    else:
        for candidate in (
            directory / "tags.scm",
            directory / "queries" / "tags.scm",
            *((grammar.source / "queries" / "tags.scm",) if grammar and grammar.source else ()),
        ):
            if candidate.is_file():
                query_files = [candidate]
                break
    if query_files:
        parts = []
        for qf in query_files:
            try:
                parts.append(qf.read_text(encoding="utf-8"))
            except OSError as exc:
                raise PluginLoadError(f"{manifest}: cannot read query file {qf}: {exc}") from exc
        queries_text = "\n".join(parts)

    py = data.get("python") or {}
    extractor = LazyCallable(py["extractor"], directory, name) if py.get("extractor") else None
    resolvers = tuple(
        LazyCallable(ref, directory, name)
        for ref in _str_list(py.get("resolvers"), "python.resolvers", manifest)
    )

    imp = data.get("imports") or {}
    try:
        return LanguagePlugin(
            name=name,
            extensions=extensions,
            grammar=grammar,
            queries=queries_text,
            query_files=tuple(query_files),
            extractor=extractor,
            resolvers=resolvers,
            shebangs=_str_list(data.get("shebangs"), "shebangs", manifest),
            aliases=_str_list(data.get("aliases"), "aliases", manifest),
            family=data.get("family"),
            case_insensitive=bool(data.get("case_insensitive", False)),
            override=bool(data.get("override", False)),
            imports=ImportRules(
                separator=imp.get("separator"),
                search=_str_list(imp.get("search"), "imports.search", manifest),
            ),
            version=str(data.get("version", "0")),
            origin=str(manifest),
        )
    except ValueError as exc:
        raise PluginLoadError(f"{manifest}: {exc}") from exc


def _plugin_dirs_under(path: Path) -> Iterator[Path]:
    path = Path(path).expanduser()
    if (path / MANIFEST).is_file():
        yield path
        return
    if path.is_dir():
        for child in sorted(path.iterdir()):
            if (child / MANIFEST).is_file():
                yield child


def _coerce(obj: Any, origin: str) -> Iterable[LanguagePlugin]:
    if callable(obj) and not isinstance(obj, LanguagePlugin):
        obj = obj()
    if isinstance(obj, LanguagePlugin):
        if obj.origin == "<code>":
            obj.origin = origin
        return [obj]
    if isinstance(obj, (str, os.PathLike)):
        return [load_plugin_dir(d) for d in _plugin_dirs_under(Path(obj))]
    if isinstance(obj, (list, tuple)):
        out: list[LanguagePlugin] = []
        for item in obj:
            out.extend(_coerce(item, origin))
        return out
    raise PluginLoadError(f"{origin}: expected a LanguagePlugin, got {type(obj).__name__}")


def _warn(msg: str) -> None:
    print(f"[graphify] warning: language plugin: {msg}", file=sys.stderr)


def discover() -> list[LanguagePlugin]:
    """Every plugin from every source, in priority order. Broken plugins are
    reported on stderr and skipped - a scan must not die on one bad plugin."""
    if plugins_disabled():
        return []
    found: list[LanguagePlugin] = []

    env = os.environ.get("GRAPHIFY_LANGUAGE_PLUGINS", "")
    dirs = [Path(p) for p in env.split(os.pathsep) if p.strip()]
    dirs.append(user_plugin_dir())
    for base in dirs:
        for d in _plugin_dirs_under(base):
            try:
                found.append(load_plugin_dir(d))
            except PluginLoadError as exc:
                _warn(str(exc))

    try:
        from importlib.metadata import entry_points
        eps = entry_points(group=ENTRY_POINT_GROUP)
    except Exception as exc:  # pragma: no cover - broken metadata
        _warn(f"cannot read entry points: {exc}")
        eps = []
    for ep in eps:
        origin = f"entry point {ep.name} ({ep.value})"
        try:
            found.extend(_coerce(ep.load(), origin))
        except Exception as exc:
            _warn(f"{origin}: {exc}")
    return found
