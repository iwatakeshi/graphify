# Fork notes

This fork adds pluggable languages (`docs/language-plugins.md`). It is not
meant for upstream; this file lists every point where it touches upstream code
so merges from upstream stay mechanical.

## Fork-only files

- `graphify/plugins/` — registry, discovery, project plugins and trust,
  grammar loading, tags-query extractor and its cross-file resolver, `api` for
  plugin authors, `python -m graphify.plugins`.
- `tests/test_language_plugins.py`, `tests/fixtures/language_plugins/`.
- `docs/language-plugins.md`, `FORK.md`.

## Edits to upstream files (all marked `fork:plugins`)

| file | change |
|---|---|
| `graphify/detect.py` | last statement: `_fork_plugins_project_into("graphify.detect")` |
| `graphify/extract.py` | last statement before `if __name__ == "__main__":`: `_fork_plugins_project_into("graphify.extract")` |
| `graphify/build.py` | last statement: `_fork_plugins_project_into("graphify.build")` |
| `graphify/rcfile.py` | `parse_language_value` falls back to plugin names; `cache_salt` appends the plugin fingerprint; `activate_language_overrides` loads the scan root's trusted project plugins first |
| `pyproject.toml` | `graphify.plugins` added to `[tool.setuptools] packages` (without it a non-editable install has no plugin system) |
| `tests/conftest.py` | sets `GRAPHIFY_NO_PLUGINS=1` so the suite ignores your personal plugins |

Performance fixes in upstream code (marked `fork:perf`; drop them if upstream
fixes the same thing — the graph output is byte-identical either way):

| file | change |
|---|---|
| `graphify/extract.py` | `_rewire_unique_stub_nodes`: Rust module-path lookups memoize `_source_path` and index nodes by resolved path instead of scanning and `Path.resolve()`-ing every node per `use` edge (was O(use edges x nodes) filesystem calls) |
| `graphify/paths.py` | `_is_test_path` memoized; `disambiguate_ambiguous_candidates` builds its test-candidate set once instead of per candidate (was O(n^2) per call) |
| `graphify/markdown_resolution.py` | `resolve_markdown_mentions` caches each candidate's qualifier evidence for the pass |

The three hook lines must stay the **last** top-level statement of their
module: the registry patches tables defined above them. If an upstream merge
appends code after a hook, move the hook back to the end.

## Tables the registry patches

`graphify/plugins/registry.py` projects each plugin into these upstream tables.
If upstream renames or retypes one, `tests/test_language_plugins.py`
(`test_every_projected_table_still_exists`, `test_hook_is_the_last_...`) fails —
update the matching `_project_*` function.

- `detect.CODE_EXTENSIONS`, `detect._SHEBANG_CODE_INTERPRETERS`
- `extract._DISPATCH`, `extract._SHEBANG_DISPATCH`, `extract._LANG_FAMILY_BY_EXT`,
  `extract._CASE_INSENSITIVE_EXTS`
- `build._EDGE_LANG_FAMILY`
- `rcfile.LANGUAGE_ALIASES`
- `watch._WATCHED_EXTENSIONS`, `extractors.markdown._MD_CITEABLE_EXTS`
  (these derive from `CODE_EXTENSIONS` at import, so they only need patching
  for plugins registered at runtime)
- `resolver_registry` (plugin resolvers are appended after the built-ins)

New upstream tables keyed by extension (a new family map, a new suffix set)
will not know plugin languages until a projector is added for them. After a
merge, grep the diff for new `dict[str, str]`/`frozenset({".` tables keyed by
extension.

## After merging upstream

```
uv run pytest -q tests/test_language_plugins.py
uv run pytest -q -n auto
```

The tags-query resolver reads per-file import facts under the
`plugin_facts` key (they ride the AST cache like `swift_extensions`) and relies
on `extract()` running `run_language_resolvers` after `_rewire_unique_stub_nodes`
and the shared call pass. If upstream reorders those, the cross-file tests in
`tests/test_language_plugins.py` fail.
