"""Pluggable languages (fork-only; not part of upstream graphify).

Register a language without editing graphify: drop a plugin directory with a
``language.toml`` (+ tags query) into ``~/.config/graphify/languages/``, point
``GRAPHIFY_LANGUAGE_PLUGINS`` at one, ship a package exposing the
``graphify.languages`` entry point, put one in a trusted project's
``.graphify/languages/``, or call :func:`register_language`.

See ``docs/language-plugins.md``. Plugin code should import helpers from
:mod:`graphify.plugins.api` only.

This package is imported by ``graphify.detect`` while it initialises, so keep
it free of heavy imports (no tree-sitter, no graphify.extract).
"""
from __future__ import annotations

from graphify.plugins.registry import (
    alias_extension,
    cache_salt_for,
    ensure_discovered,
    plugin_for_path,
    project_into,
    register_language,
    registered_languages,
    skipped_reasons,
    unregister_language,
)
from graphify.plugins.spec import GrammarSpec, ImportRules, LanguagePlugin


def activate_project(root):
    """Load ``root``'s trusted project plugins (see :mod:`graphify.plugins.project`)."""
    from graphify.plugins.project import activate_project as _activate
    return _activate(root)

__all__ = [
    "GrammarSpec",
    "ImportRules",
    "LanguagePlugin",
    "activate_project",
    "alias_extension",
    "cache_salt_for",
    "ensure_discovered",
    "plugin_for_path",
    "project_into",
    "register_language",
    "registered_languages",
    "skipped_reasons",
    "unregister_language",
]
