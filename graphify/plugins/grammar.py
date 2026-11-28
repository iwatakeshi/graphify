"""Load a tree-sitter ``Language`` from a :class:`GrammarSpec`.

Three sources are supported:

* an installed Python binding module (``tree_sitter_mylang.language()``);
* a compiled shared library exporting ``tree_sitter_<name>``;
* a grammar source tree (``src/parser.c`` + optional scanner), compiled once
  with the system C compiler into ``$GRAPHIFY_CACHE_HOME/grammars`` (default
  ``~/.cache/graphify/grammars``) and reused until a source file changes.
"""
from __future__ import annotations

import ctypes
import hashlib
import os
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from typing import Any

from graphify.plugins.spec import GrammarSpec


class GrammarError(RuntimeError):
    """The grammar could not be loaded (missing, failed to compile, ABI mismatch)."""


_LOCK = threading.Lock()
_LANGUAGES: dict[tuple, Any] = {}
_LIBRARIES: dict[str, ctypes.CDLL] = {}  # keep handles alive for the process lifetime
_PARSERS = threading.local()


def grammar_cache_dir() -> Path:
    base = os.environ.get("GRAPHIFY_CACHE_HOME")
    if base:
        return Path(base).expanduser() / "grammars"
    xdg = os.environ.get("XDG_CACHE_HOME")
    root = Path(xdg).expanduser() if xdg else Path.home() / ".cache"
    return root / "graphify" / "grammars"


def _shared_suffix() -> str:
    if sys.platform == "darwin":
        return ".dylib"
    if sys.platform == "win32":
        return ".dll"
    return ".so"


def _capsule_from_pointer(ptr: int) -> Any:
    new = ctypes.pythonapi.PyCapsule_New
    new.restype = ctypes.py_object
    new.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_void_p]
    return new(ptr, b"tree_sitter.Language", None)


def _language_from_library(path: Path, symbol: str) -> Any:
    from tree_sitter import Language

    key = str(Path(path).resolve())
    lib = _LIBRARIES.get(key)
    if lib is None:
        try:
            lib = ctypes.CDLL(key)
        except OSError as exc:
            raise GrammarError(f"cannot load grammar library {path}: {exc}") from exc
        _LIBRARIES[key] = lib
    try:
        fn = getattr(lib, symbol)
    except AttributeError:
        raise GrammarError(f"{path} does not export {symbol}()") from None
    fn.restype = ctypes.c_void_p
    fn.argtypes = []
    ptr = fn()
    if not ptr:
        raise GrammarError(f"{symbol}() in {path} returned NULL")
    return _wrap_language(Language, _capsule_from_pointer(ptr), str(path))


def _wrap_language(language_cls: Any, capsule: Any, where: str) -> Any:
    try:
        return language_cls(capsule)
    except ValueError as exc:
        # tree-sitter raises ValueError("Incompatible Language version ...")
        raise GrammarError(
            f"grammar {where} is incompatible with the installed tree-sitter runtime: {exc}. "
            "Regenerate it with a tree-sitter CLI whose ABI the runtime supports."
        ) from exc


def compile_grammar(spec: GrammarSpec, *, force: bool = False) -> Path:
    """Compile ``spec.source`` into a cached shared library and return its path."""
    src = spec.source_dir()
    if src is None or not (src / "parser.c").is_file():
        raise GrammarError(f"grammar {spec.name!r}: no parser.c under {spec.source}")
    c_files = [src / "parser.c"]
    cxx_files: list[Path] = []
    if (src / "scanner.c").is_file():
        c_files.append(src / "scanner.c")
    elif (src / "scanner.cc").is_file():
        cxx_files.append(src / "scanner.cc")

    cc = os.environ.get("CC", "cc")
    cxx = os.environ.get("CXX", "c++")
    compiler = cxx if cxx_files else cc
    d = hashlib.sha256()
    d.update(f"{spec.c_symbol}|{compiler}|{sys.platform}|{os.uname().machine if hasattr(os, 'uname') else ''}".encode())
    for f in (*c_files, *cxx_files):
        d.update(f.name.encode())
        d.update(f.read_bytes())
    # Headers the scanner may include (tree_sitter/parser.h, local helpers).
    for header in sorted(src.rglob("*.h")):
        d.update(str(header.relative_to(src)).encode())
        d.update(header.read_bytes())
    out_dir = grammar_cache_dir()
    out = out_dir / f"{spec.name}-{d.hexdigest()[:16]}{_shared_suffix()}"
    if out.is_file() and not force:
        return out

    out_dir.mkdir(parents=True, exist_ok=True)
    lock_path = out_dir / f".{out.name}.lock"
    with open(lock_path, "w") as lock_fh:
        try:
            import fcntl
            fcntl.flock(lock_fh, fcntl.LOCK_EX)
        except ImportError:  # Windows: best effort, the final replace is atomic
            pass
        if out.is_file() and not force:
            return out
        fd, tmp = tempfile.mkstemp(prefix=f".{spec.name}-", suffix=_shared_suffix(), dir=out_dir)
        os.close(fd)
        cmd = [compiler, "-shared", "-fPIC", "-O2", "-I", str(src)]
        if cxx_files:
            cmd += ["-x", "c", *map(str, c_files), "-x", "c++", *map(str, cxx_files)]
        else:
            cmd += [*map(str, c_files)]
        cmd += ["-o", tmp]
        print(f"[graphify] compiling tree-sitter grammar {spec.name!r} from {src} ...",
              file=sys.stderr, flush=True)
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True)
        except FileNotFoundError:
            os.unlink(tmp)
            raise GrammarError(
                f"grammar {spec.name!r}: C compiler {compiler!r} not found (set CC/CXX)"
            ) from None
        if proc.returncode != 0:
            os.unlink(tmp)
            raise GrammarError(
                f"grammar {spec.name!r} failed to compile:\n{proc.stderr.strip()[-4000:]}"
            )
        os.replace(tmp, out)
    return out


def load_language(spec: GrammarSpec) -> Any:
    """Return the tree-sitter ``Language`` for ``spec`` (memoised per process)."""
    key = (spec.name, spec.module, spec.function, str(spec.library), str(spec.source), spec.c_symbol)
    lang = _LANGUAGES.get(key)
    if lang is not None:
        return lang
    with _LOCK:
        lang = _LANGUAGES.get(key)
        if lang is not None:
            return lang
        try:
            from tree_sitter import Language
        except ImportError as exc:  # pragma: no cover - tree-sitter is a hard dependency
            raise GrammarError("tree-sitter not installed") from exc
        if spec.module:
            import importlib
            try:
                mod = importlib.import_module(spec.module)
            except ImportError as exc:
                raise GrammarError(f"grammar module {spec.module} not installed: {exc}") from exc
            fn = getattr(mod, spec.function, None)
            if fn is None:
                raise GrammarError(f"{spec.module} has no {spec.function}()")
            lang = _wrap_language(Language, fn(), spec.module)
        elif spec.library:
            lang = _language_from_library(Path(spec.library), spec.c_symbol)
        else:
            lang = _language_from_library(compile_grammar(spec), spec.c_symbol)
        _LANGUAGES[key] = lang
        return lang


def get_parser(spec: GrammarSpec) -> Any:
    """A thread-local ``Parser`` for ``spec``'s language."""
    cache = getattr(_PARSERS, "parsers", None)
    if cache is None:
        cache = _PARSERS.parsers = {}
    parser = cache.get(spec)
    if parser is None:
        from tree_sitter import Parser
        parser = cache[spec] = Parser(load_language(spec))
    return parser
