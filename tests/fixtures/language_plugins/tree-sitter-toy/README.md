Minimal tree-sitter grammar used by `tests/test_language_plugins.py`.

`src/parser.c` is generated; regenerate after editing `grammar.js` with:

    npx tree-sitter-cli@0.25.3 generate
