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

A trusted project's own plugins (`<project>/.graphify/languages/*/`) load on
top of these — see [Project plugins](#project-plugins).

`GRAPHIFY_NO_PLUGINS=1` turns discovery off (the test suite does this).
`graphify.plugins.register_language(plugin)` registers one from code.

## Project plugins

A plugin can live inside the project it serves:

```
my-project/.graphify/languages/mylang/language.toml
```

Because it runs code on every scan of that project (a Python extractor, a
compiled grammar), it loads only when the project is trusted:

```
python -m graphify.plugins trust ~/src/my-project    # or a parent dir: trusts all below it
python -m graphify.plugins untrust ~/src/my-project
python -m graphify.plugins list --project ~/src/my-project
```

The list lives in `~/.config/graphify/trusted-projects` (one path per line).
`GRAPHIFY_TRUST_PROJECT_PLUGINS=1` trusts every project. An untrusted project's
plugins are skipped with a one-time note.

Project plugins follow the scan root: scanning another project unloads them.
They take precedence over a user-level plugin with the same name or extension
(which comes back afterwards), load before `.graphifyrc` is read (so
`language.inc=mylang` works), are re-read when any file in their directory
changes (a running `watch` picks up edits), and reach parallel extraction
workers through `GRAPHIFY_PROJECT_PLUGIN_ROOT`.

When calling graphify as a library, activate the project the way the CLI does
before collecting files: `graphify.rcfile.activate_language_overrides(root)`
(or `graphify.detect.detect(root)`).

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
| `@reference.call` (+ optional `@receiver`) | a call — see [Calls](#calls) |
| `@reference.import` | `imports_from` the resolved file (file dir → each parent up to the scan root → `[imports] search`), else `imports` a module stub |
| `@import.name` (+ optional `@import.alias`), inside an import pattern | the names the import brings in (`from m import a as b`, `import m.{a}`); one alias per name, or one alias for the whole module |
| `@binding.name` + `@binding.type` (no `@name`) | a declared type: parameters and typed locals bind in their callable, fields in their container, top-level bindings file-wide |
| `@reference.inherits` / `@reference.implementation` | `inherits` / `implements` from the enclosing container |
| `@reference.type` | `references` from the enclosing definition |

Nesting comes from source ranges. Predicates such as `#match?`, `#not-match?`,
`#eq?` work; unknown captures (`@doc`, `@local.*`) are ignored.

### Calls

| call | resolves to |
|---|---|
| `f()` | a unique `f()` in the same file; else the imported `f` (through `@import.name`, aliases included); else by name across the language family when unique (graphify's shared pass) |
| `self.m()` / `this.m()` | the enclosing type's `.m()` |
| `x.m()`, `x` declared `x: T` | `T`'s `.m()` |
| `self.f.m()`, field `f: T` | `T`'s `.m()` |
| `T.m()` | `T`'s `.m()` (a static/associated call) |
| `mod.f()`, `mod` an imported module | `mod`'s top-level `f()` |

`T` is looked up through the file's imports first; a name imported from
outside the corpus never binds to a same-named corpus type. Without an import,
`T` must be the only type of that name in the language family.
`@import.name` also retargets stubs: a type reference, supertype or `impl`
block naming an imported type attaches to that file's definition even when
another file defines the same name.

Receivers whose type is only known by inference (`let x = make()`, chained
calls, generics, inherited methods) are not resolved.

Unresolved names fail closed, as in the built-ins: an ambiguous type or call
(two definitions with that name) is left unlinked rather than guessed.

Example (Python's grammar):

```scheme
(import_from_statement
  module_name: (dotted_name) @name
  name: (dotted_name) @import.name) @reference.import
(typed_parameter (identifier) @binding.name type: (type (identifier) @binding.type))
(call function: (attribute object: (_) @receiver attribute: (identifier) @name)) @reference.call
```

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
