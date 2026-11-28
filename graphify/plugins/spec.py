"""Data model for language plugins.

A :class:`LanguagePlugin` describes one language: which files it owns, how to
load its tree-sitter grammar, and how to turn a file into graphify's
``{"nodes", "edges", "raw_calls"}`` extraction dict.

Two authoring styles share this model:

* **Declarative** - a grammar plus a tree-sitter tags query (``tags.scm``);
  :mod:`graphify.plugins.query_extractor` does the extraction.
* **Code** - an ``extractor`` callable ``(path: Path) -> dict`` written against
  :mod:`graphify.plugins.api`.

This module must stay import-light: the registry imports it while
``graphify.detect`` is still initialising, so no tree-sitter and no graphify
imports at module level.
"""
from __future__ import annotations

import hashlib
import importlib
import importlib.util
import os
import sys
import threading
import types
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable


# Bump when the query extractor's output for an unchanged plugin changes, so
# cached extractions of every declarative plugin are invalidated.
QUERY_ENGINE_VERSION = "1"


def normalise_extension(raw: str) -> str:
    ext = raw.strip()
    if not ext:
        raise ValueError("empty extension")
    if not ext.startswith("."):
        ext = "." + ext
    # Dispatch keys on Path.suffix, so a compound extension (".blade.php")
    # could never match; reject it rather than silently owning nothing.
    if len(ext) < 2 or ext.count(".") != 1 or any(ch.isspace() or ch in "/\\" for ch in ext):
        raise ValueError(f"invalid extension {raw!r} (expected a single suffix such as '.myl')")
    return ext.lower()


def _hash_file(digest: "hashlib._Hash", path: Path) -> None:
    digest.update(str(path).encode())
    try:
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                digest.update(chunk)
    except OSError:
        digest.update(b"<missing>")


@dataclass(frozen=True)
class GrammarSpec:
    """Where a tree-sitter grammar comes from. Exactly one source is used,
    checked in this order: ``module``, ``library``, ``source``.

    ``module``
        An importable Python binding (``tree_sitter_<lang>``) whose
        ``function`` attribute returns the language capsule.
    ``library``
        A compiled shared library (``.dylib``/``.so``) exporting ``symbol``.
    ``source``
        A grammar repository (or its ``src/`` directory) containing
        ``parser.c`` and optionally ``scanner.c``/``scanner.cc``; compiled
        once with the system C compiler and cached.
    """

    name: str
    module: str | None = None
    function: str = "language"
    library: Path | None = None
    source: Path | None = None
    symbol: str | None = None

    def __post_init__(self) -> None:
        if not (self.module or self.library or self.source):
            raise ValueError(f"grammar {self.name!r}: set one of module, library or source")

    @property
    def c_symbol(self) -> str:
        return self.symbol or f"tree_sitter_{self.name.replace('-', '_')}"

    def source_dir(self) -> Path | None:
        if self.source is None:
            return None
        src = Path(self.source)
        return src / "src" if (src / "src" / "parser.c").is_file() else src

    def fingerprint(self) -> str:
        d = hashlib.sha256()
        d.update(f"{self.name}|{self.module}|{self.function}|{self.c_symbol}".encode())
        if self.module:
            try:
                spec = importlib.util.find_spec(self.module)
                origin = spec.origin if spec else None
            except (ImportError, ValueError):
                origin = None
            if origin:
                _hash_file(d, Path(origin))
        elif self.library:
            _hash_file(d, Path(self.library))
        elif self.source:
            src = self.source_dir()
            assert src is not None
            for name in ("parser.c", "scanner.c", "scanner.cc"):
                if (src / name).is_file():
                    _hash_file(d, src / name)
        return d.hexdigest()


@dataclass(frozen=True)
class ImportRules:
    """How a declarative plugin turns an import string into a file.

    The captured text (quotes stripped) has ``separator`` replaced by ``/``
    and is looked up relative to the importing file, then under each
    ``search`` directory (relative to the scan root), trying the bare path and
    the path plus each of the plugin's extensions.
    """

    separator: str | None = None
    search: tuple[str, ...] = ()


class LazyCallable:
    """``path/to/file.py:attr`` (or ``package.module:attr``) resolved on first
    call, so discovery never imports plugin code. Under ``spawn`` every worker
    process resolves it again on its own first call."""

    def __init__(self, ref: str, base_dir: Path | None, plugin_name: str) -> None:
        self.ref = ref
        self.base_dir = base_dir
        self.plugin_name = plugin_name
        self._target: Callable | None = None
        self._lock = threading.Lock()

    def file_path(self) -> Path | None:
        mod_ref = self.ref.rsplit(":", 1)[0]
        if mod_ref.endswith(".py"):
            p = Path(os.path.expanduser(mod_ref))
            if not p.is_absolute() and self.base_dir is not None:
                p = self.base_dir / p
            return p
        return None

    def resolve(self) -> Callable:
        if self._target is not None:
            return self._target
        with self._lock:
            if self._target is None:
                if ":" not in self.ref:
                    raise ValueError(f"{self.ref!r}: expected 'module:attribute' or 'file.py:attribute'")
                mod_ref, attr = self.ref.rsplit(":", 1)
                file_path = self.file_path()
                if file_path is not None:
                    mod_name = f"graphify_language_plugin_{self.plugin_name.replace('-', '_')}_{file_path.stem}"
                    module = sys.modules.get(mod_name)
                    if module is None:
                        # Compiled straight from source, never from __pycache__:
                        # the bytecode cache trusts mtime (1s) + size, so a quick
                        # same-size edit to a plugin would be silently ignored.
                        try:
                            code = compile(file_path.read_bytes(), str(file_path), "exec")
                        except OSError as exc:
                            raise ImportError(f"cannot load {file_path}: {exc}") from exc
                        module = types.ModuleType(mod_name)
                        module.__file__ = str(file_path)
                        sys.modules[mod_name] = module
                        try:
                            exec(code, module.__dict__)
                        except BaseException:
                            sys.modules.pop(mod_name, None)
                            raise
                else:
                    module = importlib.import_module(mod_ref)
                target = getattr(module, attr)
                if not callable(target):
                    raise TypeError(f"{self.ref} is not callable")
                self._target = target
        return self._target

    def __call__(self, *args, **kwargs):
        return self.resolve()(*args, **kwargs)

    def __repr__(self) -> str:
        return f"LazyCallable({self.ref!r})"


@dataclass
class LanguagePlugin:
    """One pluggable language.

    ``family`` groups languages that may resolve calls/imports into each other
    (graphify's built-in families include ``python``, ``jsts``, ``jvm``,
    ``native``). It defaults to ``name``, which isolates the language: a call
    in it never binds by name to a same-named function in another language.

    ``override`` lets the plugin claim extensions or shebangs graphify already
    handles; without it those are skipped with a warning.
    """

    name: str
    extensions: tuple[str, ...]
    grammar: GrammarSpec | None = None
    queries: str | None = None                      # tags query text
    query_files: tuple[Path, ...] = ()              # where `queries` came from (fingerprint only)
    extractor: Callable[[Path], dict] | None = None
    resolvers: tuple[Callable, ...] = ()            # (per_file, all_nodes, all_edges) -> None
    shebangs: tuple[str, ...] = ()
    aliases: tuple[str, ...] = ()
    family: str | None = None
    case_insensitive: bool = False
    override: bool = False
    imports: ImportRules = field(default_factory=ImportRules)
    version: str = "0"
    origin: str = "<code>"

    def __post_init__(self) -> None:
        if not self.name or any(ch.isspace() for ch in self.name):
            raise ValueError(f"invalid plugin name {self.name!r}")
        self.extensions = tuple(dict.fromkeys(normalise_extension(e) for e in self.extensions))
        self.shebangs = tuple(self.shebangs)
        self.aliases = tuple(a.lower() for a in self.aliases)
        self.resolvers = tuple(self.resolvers)
        self.query_files = tuple(Path(p) for p in self.query_files)
        if self.extractor is None and not (self.grammar and self.queries):
            raise ValueError(
                f"plugin {self.name!r}: provide an extractor, or a grammar plus tags queries"
            )
        self._fingerprint: str | None = None

    @property
    def language_family(self) -> str:
        return self.family or self.name

    def extract_file(self, path: Path) -> dict:
        """The callable graphify dispatches to for files this plugin owns."""
        if self.extractor is not None:
            return self.extractor(path)
        from graphify.plugins.query_extractor import extract_with_queries
        return extract_with_queries(self, path)

    def fingerprint(self) -> str:
        """Cache-key material: changes whenever this plugin's output could."""
        if self._fingerprint is None:
            d = hashlib.sha256()
            d.update(f"{self.name}|{self.version}|{QUERY_ENGINE_VERSION}|".encode())
            d.update("|".join(self.extensions).encode())
            d.update(repr(self.imports).encode())
            if self.grammar is not None:
                d.update(self.grammar.fingerprint().encode())
            if self.queries:
                d.update(self.queries.encode())
            for fn in (self.extractor, *self.resolvers):
                if isinstance(fn, LazyCallable):
                    d.update(fn.ref.encode())
                    fp = fn.file_path()
                    if fp is not None:
                        _hash_file(d, fp)
                elif fn is not None:
                    code = getattr(fn, "__code__", None)
                    d.update(getattr(fn, "__qualname__", repr(fn)).encode())
                    if code is not None:
                        d.update(code.co_code)
                        if code.co_filename and os.path.isfile(code.co_filename):
                            _hash_file(d, Path(code.co_filename))
            self._fingerprint = d.hexdigest()[:16]
        return self._fingerprint

    def invalidate_fingerprint(self) -> None:
        self._fingerprint = None
