"""Pluggable languages (fork-only; not part of upstream graphify).

Register a language without editing graphify: drop a plugin directory with a
``language.toml`` (+ tags query) into ``~/.config/graphify/languages/``, point
``GRAPHIFY_LANGUAGE_PLUGINS`` at one, ship a package exposing the
``graphify.languages`` entry point, or call :func:`register_language`.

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

__all__ = [
    "GrammarSpec",
    "ImportRules",
    "LanguagePlugin",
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
