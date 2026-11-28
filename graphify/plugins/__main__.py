"""``python -m graphify.plugins`` - inspect language plugins.

    python -m graphify.plugins list            # what is loaded, from where
    python -m graphify.plugins check FILE...   # extract files, print a summary
    python -m graphify.plugins check --json FILE
    python -m graphify.plugins build [NAME]    # pre-compile source grammars
    python -m graphify.plugins trust [PATH]    # allow PATH/.graphify/languages plugins
    python -m graphify.plugins untrust [PATH]

``list`` and ``check`` also load the current directory's project plugins
(when trusted); pass ``--project PATH`` to use another project.
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path


def _activate(args) -> None:
    import graphify.extract  # noqa: F401  (projects plugins into every table)
    from graphify.plugins import activate_project
    activate_project(Path(args.project).resolve())


def _cmd_list(args) -> int:
    from graphify.plugins import registered_languages, skipped_reasons
    from graphify.plugins.discovery import user_plugin_dir
    from graphify.plugins.project import (
        PROJECT_PLUGIN_DIR, active_project, project_plugin_dirs, trust_file, trusted_projects,
    )
    from graphify.plugins.registry import owned_extensions

    _activate(args)
    plugins = registered_languages()
    print(f"user plugin dir: {user_plugin_dir()}")
    project_root = Path(args.project).resolve()
    root, active = active_project()
    if project_plugin_dirs(project_root):
        state = f"{len(active)} loaded" if root == project_root else "not trusted, not loaded"
        print(f"project plugins: {project_root / PROJECT_PLUGIN_DIR} ({state})")
    print(f"trusted projects ({trust_file()}): "
          + (", ".join(map(str, trusted_projects())) or "none"))
    if not plugins:
        print("no language plugins loaded")
    for p in plugins:
        mode = "python extractor" if p.extractor else "tags query"
        grammar = ""
        if p.grammar is not None:
            g = p.grammar
            grammar = g.module or str(g.library or g.source)
        print(f"\n{p.name} {p.version}  [{mode}]  family={p.language_family}")
        print(f"  extensions: {', '.join(owned_extensions(p)) or '(none)'}")
        if p.shebangs:
            print(f"  shebangs:   {', '.join(p.shebangs)}")
        if grammar:
            print(f"  grammar:    {grammar}")
        if p.resolvers:
            print(f"  resolvers:  {len(p.resolvers)}")
        print(f"  origin:     {p.origin}")
        print(f"  fingerprint {p.fingerprint()}")
    for name, reasons in skipped_reasons().items():
        for r in reasons:
            print(f"\nnote: {name}: {r}")
    return 0


def _cmd_build(args) -> int:
    from graphify.plugins import registered_languages
    from graphify.plugins.grammar import GrammarError, compile_grammar, load_language

    status = 0
    for p in registered_languages():
        if args.name and p.name != args.name or p.grammar is None:
            continue
        try:
            if p.grammar.source is not None:
                print(f"{p.name}: {compile_grammar(p.grammar, force=args.force)}")
            lang = load_language(p.grammar)
            print(f"{p.name}: grammar ok (ABI {getattr(lang, 'abi_version', '?')})")
        except GrammarError as exc:
            print(f"{p.name}: {exc}", file=sys.stderr)
            status = 1
    return status


def _cmd_trust(args) -> int:
    from graphify.plugins.project import PROJECT_PLUGIN_DIR, project_plugin_dirs, trust, untrust
    path = Path(args.path).resolve()
    if args.cmd == "trust":
        trust(path)
        print(f"trusted {path}")
        if not project_plugin_dirs(path):
            print(f"note: {path / PROJECT_PLUGIN_DIR} has no plugins yet")
        return 0
    if untrust(path):
        print(f"no longer trusted: {path}")
        return 0
    print(f"{path} was not in the trusted list (a trusted parent directory may still cover it)",
          file=sys.stderr)
    return 1


def _cmd_check(args) -> int:
    from graphify.extract import _get_extractor
    from graphify.plugins import plugin_for_path

    _activate(args)

    status = 0
    for raw in args.files:
        path = Path(raw).resolve()
        plugin = plugin_for_path(path)
        extractor = _get_extractor(path)
        if extractor is None:
            print(f"{raw}: no extractor", file=sys.stderr)
            status = 1
            continue
        result = extractor(path)
        if args.json:
            print(json.dumps(result, indent=2, default=str))
            continue
        owner = f"plugin {plugin.name}" if plugin else "built-in"
        print(f"{raw}  ({owner})")
        if result.get("error"):
            print(f"  error: {result['error']}")
            status = 1
        kinds = Counter((n.get("metadata") or {}).get("kind", "?") for n in result.get("nodes", []))
        rels = Counter(e.get("relation") for e in result.get("edges", []))
        print(f"  nodes {len(result.get('nodes', []))}: {dict(kinds)}")
        print(f"  edges {len(result.get('edges', []))}: {dict(rels)}")
        print(f"  unresolved calls: {len(result.get('raw_calls', []))}")
        for n in result.get("nodes", [])[: args.limit]:
            print(f"    {n.get('source_location', ''):>6}  {n['label']}")
    return status


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m graphify.plugins")
    sub = ap.add_subparsers(dest="cmd", required=True)
    ls = sub.add_parser("list", help="show loaded language plugins")
    ls.add_argument("--project", default=".", help="project whose plugins to include")
    ls.set_defaults(fn=_cmd_list)
    for name, text in (("trust", "allow a project's .graphify/languages plugins"),
                       ("untrust", "remove a project from the trusted list")):
        t = sub.add_parser(name, help=text)
        t.add_argument("path", nargs="?", default=".")
        t.set_defaults(fn=_cmd_trust)
    b = sub.add_parser("build", help="compile/load plugin grammars")
    b.add_argument("name", nargs="?")
    b.add_argument("--force", action="store_true", help="recompile even if cached")
    b.set_defaults(fn=_cmd_build)
    c = sub.add_parser("check", help="extract files and summarise the result")
    c.add_argument("files", nargs="+")
    c.add_argument("--json", action="store_true")
    c.add_argument("--limit", type=int, default=40, help="nodes to list per file")
    c.add_argument("--project", default=".", help="project whose plugins to include")
    c.set_defaults(fn=_cmd_check)
    args = ap.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
