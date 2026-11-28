"""Per-project language plugins: ``<project>/.graphify/languages/*/``.

A project plugin runs code (a Python extractor, or a compiled grammar) on
every scan of that project, so it loads only when the project is trusted:

* its path (or a parent directory) is listed in the user's
  ``trusted-projects`` file (``~/.config/graphify/trusted-projects``; one path
  per line, ``#`` comments) - managed with
  ``python -m graphify.plugins trust|untrust [PATH]``; or
* ``GRAPHIFY_TRUST_PROJECT_PLUGINS=1`` is set (trusts every project).

An untrusted project's plugins are skipped with a one-time note.

Activation follows the scan root: ``rcfile.activate_language_overrides(root)``
calls :func:`activate_project` before reading ``.graphifyrc`` (so
``language.<ext>=<project plugin>`` works). A project plugin takes precedence
over a user/entry-point plugin with the same name or extension; that plugin is
suspended while the project is active and restored afterwards. The active
root is exported in ``GRAPHIFY_PROJECT_PLUGIN_ROOT`` so spawned extraction
workers load the same plugins.
"""
from __future__ import annotations

import os
import sys
import threading
from pathlib import Path

from graphify.plugins.discovery import (
    PluginLoadError,
    _plugin_dirs_under,
    load_plugin_dir,
    plugins_disabled,
    user_config_dir,
)
from graphify.plugins.spec import LanguagePlugin

PROJECT_PLUGIN_DIR = Path(".graphify") / "languages"
ROOT_ENV = "GRAPHIFY_PROJECT_PLUGIN_ROOT"
TRUST_ENV = "GRAPHIFY_TRUST_PROJECT_PLUGINS"
TRUST_FILE = "trusted-projects"

_LOCK = threading.RLock()
_ACTIVE_ROOT: Path | None = None
_ACTIVE_SIGNATURE: tuple = ()
_ACTIVE: list[LanguagePlugin] = []
_SUSPENDED: list[LanguagePlugin] = []
_NOTED_UNTRUSTED: set[str] = set()


def trust_file() -> Path:
    return user_config_dir() / TRUST_FILE


def trusted_projects() -> list[Path]:
    try:
        lines = trust_file().read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    out = []
    for line in lines:
        line = line.split("#", 1)[0].strip()
        if line:
            out.append(Path(os.path.expanduser(line)).resolve())
    return out


def is_trusted(root: Path) -> bool:
    if os.environ.get(TRUST_ENV, "").strip().lower() in ("1", "true", "yes", "on"):
        return True
    root = Path(root).resolve()
    return any(root == t or root.is_relative_to(t) for t in trusted_projects())


def _write_trusted(paths: list[Path]) -> None:
    f = trust_file()
    f.parent.mkdir(parents=True, exist_ok=True)
    header = ("# Projects whose .graphify/languages plugins graphify may load.\n"
              "# One path per line; a directory trusts everything below it.\n")
    f.write_text(header + "".join(f"{p}\n" for p in paths), encoding="utf-8")


def trust(root: Path) -> Path:
    root = Path(root).resolve()
    current = trusted_projects()
    if root not in current:
        _write_trusted([*current, root])
    return root


def untrust(root: Path) -> bool:
    root = Path(root).resolve()
    current = trusted_projects()
    if root not in current:
        return False
    _write_trusted([p for p in current if p != root])
    return True


def project_plugin_dirs(root: Path) -> list[Path]:
    return list(_plugin_dirs_under(Path(root) / PROJECT_PLUGIN_DIR))


def _signature(dirs: list[Path]) -> tuple:
    """Changes when any file in the project's plugin directories changes, so a
    long-running watch picks up an edited plugin on its next rebuild."""
    sig = []
    for d in dirs:
        for dirpath, dirnames, filenames in os.walk(d):
            dirnames[:] = [n for n in dirnames if n != "__pycache__"]
            for name in sorted(filenames):
                p = os.path.join(dirpath, name)
                try:
                    st = os.stat(p)
                except OSError:
                    continue
                sig.append((p, st.st_mtime_ns, st.st_size))
    return tuple(sorted(sig))


def _warn(msg: str) -> None:
    print(f"[graphify] warning: language plugin: {msg}", file=sys.stderr)


def _deactivate() -> None:
    from graphify.plugins import registry

    global _ACTIVE_ROOT, _ACTIVE_SIGNATURE
    for plugin in _ACTIVE:
        registry.unregister_language(plugin.name)
        prefix = f"graphify_language_plugin_{plugin.name.replace('-', '_')}_"
        for mod in [m for m in sys.modules if m.startswith(prefix)]:
            del sys.modules[mod]   # a reload must re-import edited plugin code
    _ACTIVE.clear()
    for plugin in _SUSPENDED:
        try:
            registry.register_language(plugin)
        except ValueError as exc:
            _warn(f"could not restore {plugin.name!r}: {exc}")
    _SUSPENDED.clear()
    _ACTIVE_ROOT = None
    _ACTIVE_SIGNATURE = ()
    os.environ.pop(ROOT_ENV, None)


def activate_project(root: Path | str | None) -> list[LanguagePlugin]:
    """Make ``root``'s trusted project plugins the active ones (replacing any
    previous project's). Returns the plugins now active for the project."""
    global _ACTIVE_ROOT, _ACTIVE_SIGNATURE
    from graphify.plugins import registry

    with _LOCK:
        if plugins_disabled() or root is None:
            if _ACTIVE_ROOT is not None:
                _deactivate()
            return []
        root = Path(root).resolve()
        dirs = project_plugin_dirs(root)
        signature = _signature(dirs)
        if root == _ACTIVE_ROOT and signature == _ACTIVE_SIGNATURE:
            return list(_ACTIVE)
        if _ACTIVE_ROOT is not None:
            _deactivate()
        if not dirs:
            return []
        if not is_trusted(root):
            if str(root) not in _NOTED_UNTRUSTED:
                _NOTED_UNTRUSTED.add(str(root))
                print(
                    f"[graphify] note: {root / PROJECT_PLUGIN_DIR} has {len(dirs)} language "
                    f"plugin(s) that were not loaded because the project is not trusted. "
                    f"Trust it with: python -m graphify.plugins trust {root}",
                    file=sys.stderr,
                )
            return []

        registry.ensure_discovered()
        for d in dirs:
            try:
                plugin = load_plugin_dir(d)
            except PluginLoadError as exc:
                _warn(str(exc))
                continue
            # The project's own plugin wins over a user-level one it collides with.
            for other in registry.registered_languages():
                if other in _ACTIVE:
                    continue
                if other.name == plugin.name or set(registry.owned_extensions(other)) & set(plugin.extensions):
                    registry.unregister_language(other.name)
                    _SUSPENDED.append(other)
            try:
                registry.register_language(plugin)
            except ValueError as exc:
                _warn(f"{plugin.origin}: {exc}")
                continue
            _ACTIVE.append(plugin)
        _ACTIVE_ROOT = root
        _ACTIVE_SIGNATURE = signature
        os.environ[ROOT_ENV] = str(root)
        return list(_ACTIVE)


def activate_from_env() -> None:
    """Worker processes: load the project the parent had active."""
    root = os.environ.get(ROOT_ENV)
    if root:
        activate_project(root)


def active_project() -> tuple[Path | None, list[LanguagePlugin]]:
    return _ACTIVE_ROOT, list(_ACTIVE)


def _reset_for_tests() -> None:
    with _LOCK:
        if _ACTIVE_ROOT is not None:
            _deactivate()
        _SUSPENDED.clear()
        _NOTED_UNTRUSTED.clear()
        os.environ.pop(ROOT_ENV, None)
