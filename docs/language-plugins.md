# Language plugins (fork)

Add a language to graphify without editing graphify: give it a tree-sitter
grammar and a tags query (or a Python extractor), and every stage — detection,
extraction, cross-file resolution, caching, `watch`, `.graphifyrc` — treats it
like a built-in language.

## Quick start

```
~/.config/graphify/languages/mylang/
├── language.toml
└── tags.scm
```

```toml
# language.toml
name = "mylang"
version = "0.1.0"

[grammar]
source = "~/src/tree-sitter-mylang"   # repo with src/parser.c

[queries]
tags = "tags.scm"

[imports]
separator = "/"
```

```
python -m graphify.plugins list            # is it loaded? what does it own?
python -m graphify.plugins build           # compile/load grammars now
python -m graphify.plugins check a.myl     # what does one file extract to?
graphify update .                          # build the graph as usual
```

Extensions default to the `file-types` in the grammar's `tree-sitter.json`; the
tags query defaults to `<plugin>/tags.scm`, then the grammar's
`queries/tags.scm`.

## Where plugins come from

First claim on an extension wins, in this order:

1. `GRAPHIFY_LANGUAGE_PLUGINS` — `:`-separated plugin dirs, or dirs of plugin dirs.
2. `~/.config/graphify/languages/*/` (`$GRAPHIFY_CONFIG_HOME/languages`, or
   `$XDG_CONFIG_HOME/graphify/languages`).
3. Installed packages with a `graphify.languages` entry point that loads a
   `LanguagePlugin`, a list of them, a plugin directory path, or a callable
   returning any of these.

`GRAPHIFY_NO_PLUGINS=1` turns discovery off (the test suite does this).
`graphify.plugins.register_language(plugin)` registers one from code.

## Grammars

| `[grammar]` key | what it is |
|---|---|
| `source = "path"` | grammar repo (or its `src/`): `parser.c` + optional `scanner.c`/`scanner.cc`, compiled once with `$CC` (default `cc`) into `~/.cache/graphify/grammars/` (`$GRAPHIFY_CACHE_HOME`), recompiled when a source changes |
| `library = "path"` | a compiled `.dylib`/`.so` exporting `tree_sitter_<name>` |
| `module = "tree_sitter_x"` | an installed Python binding (`function`, default `language`) |
| `symbol` | C symbol override (default `tree_sitter_<grammar name>`) |

The grammar's ABI must be one the installed `tree-sitter` runtime supports
(13–15 for 0.25).

## The tags query

Standard tree-sitter `tags.scm` captures, each pattern naming its subject with
`@name`. The full reference is the docstring of
`graphify/plugins/query_extractor.py`; in short:

| capture | effect |
|---|---|
| `@definition.function` / `method` / `constructor` / `macro` / `test` | a callable node; inside a container it becomes a `.name()` method |
| `@definition.class` / `struct` / `enum` / `trait` / `interface` / `module` / `type` / ... | a container node |
| `@definition.impl` | reopens the type `@name` (`impl Foo`, `extension Foo`): its members attach to `Foo` — locally, or via a stub graphify rewires onto `Foo` in another file |
| `@definition.<other>` (`field`, `variant`, `constant`, ...) | a member node with a `contains` edge |
| `@reference.call` (+ optional `@receiver`) | a call; `self`/`this` and same-file types resolve locally, plain calls resolve across files by name within the language family |
| `@reference.import` | `imports_from` the resolved file (file dir → each parent up to the scan root → `[imports] search`), else `imports` a module stub |
| `@reference.inherits` / `@reference.implementation` | `inherits` / `implements` from the enclosing container |
| `@reference.type` | `references` from the enclosing definition |

Nesting comes from source ranges. Predicates such as `#match?`, `#not-match?`,
`#eq?` work; unknown captures (`@doc`, `@local.*`) are ignored.

Unresolved names fail closed, as in the built-ins: an ambiguous type or call
(two definitions with that name) is left unlinked rather than guessed.

## `language.toml` reference

```toml
name = "mylang"                 # also usable in .graphifyrc: language.inc=mylang
version = "0.1.0"             # part of the cache key
extensions = [".myl"]
aliases = []                  # more names for .graphifyrc
shebangs = []                 # interpreters for extensionless scripts
family = "mylang"               # interop group; default = name (isolated)
case_insensitive = false
override = false              # allow claiming extensions graphify already handles

[grammar]                     # see above
[queries]
tags = "tags.scm"             # string or list of files
[imports]
separator = "/"
search = ["src"]              # scan-root-relative

[python]                      # optional, imported lazily (also in worker processes)
extractor = "plugin.py:extract"      # replaces the tags query entirely
resolvers = ["plugin.py:resolve"]    # cross-file passes, run after the built-ins
```

## Python extractors and resolvers

An extractor is `extract(path: Path) -> dict` returning
`{"nodes", "edges", "raw_calls"}`; a resolver is
`resolve(per_file, all_nodes, all_edges) -> None` and mutates the lists in
place. Import helpers only from `graphify.plugins.api` (`ExtractionBuilder`,
`make_id`, `get_parser`, `load_language`, `active_scan_root`, ...): the private
`graphify.extract*` helpers change upstream without notice.

```python
from graphify.plugins.api import ExtractionBuilder, get_parser, read_source_bytes, GrammarSpec

GRAMMAR = GrammarSpec(name="mylang", source="/path/to/tree-sitter-mylang")

def extract(path):
    out = ExtractionBuilder(path, "mylang")
    tree = get_parser(GRAMMAR).parse(read_source_bytes(path))
    ...  # out.add_node(...), out.add_edge(...), out.add_raw_call(...)
    return out.result()
```

## Caching

A plugin-owned file's AST cache key includes the plugin fingerprint: name,
version, extensions, import rules, the tags query text, the grammar sources (or
library/module file), and any Python extractor/resolver files. Editing any of
them re-extracts on the next run; nothing needs `--force`.

## How it is wired (for upstream merges)

See `FORK.md`.
