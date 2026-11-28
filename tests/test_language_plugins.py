"""Language plugin system (fork-only): registry, projection, discovery,
grammar loading, the tags-query extractor, and the upstream hook points."""
from __future__ import annotations

import ast
import os
import shutil
import sys
from pathlib import Path

import pytest

import graphify.build as build_mod
import graphify.detect as detect_mod
import graphify.extract as extract_mod
import graphify.rcfile as rcfile_mod
from graphify import resolver_registry
from graphify.plugins import (
    GrammarSpec,
    ImportRules,
    LanguagePlugin,
    plugin_for_path,
    register_language,
    unregister_language,
)
from graphify.plugins import registry
from graphify.plugins.discovery import _coerce, discover, load_plugin_dir
from graphify.plugins.grammar import GrammarError, compile_grammar, load_language

FIXTURES = Path(__file__).parent / "fixtures" / "language_plugins"
TOY_PLUGIN = FIXTURES / "toy-plugin"
TOY_GRAMMAR = FIXTURES / "tree-sitter-toy"

needs_cc = pytest.mark.skipif(
    shutil.which("cc") is None or sys.platform == "win32",
    reason="compiling a grammar needs a C compiler",
)


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path_factory):
    monkeypatch.setenv("GRAPHIFY_CACHE_HOME", str(tmp_path_factory.getbasetemp() / "grammar-cache"))
    yield
    registry._reset_for_tests()
    rcfile_mod.set_language_overrides(None)


def _dummy_extract(path: Path) -> dict:
    nid = f"dummy_{path.stem}"
    return {"nodes": [{"id": nid, "label": path.name, "file_type": "code",
                       "source_file": str(path), "source_location": "L1"}], "edges": []}


def _dummy(name="zed", exts=(".zed",), **kw) -> LanguagePlugin:
    return LanguagePlugin(name=name, extensions=exts, extractor=_dummy_extract, **kw)


# ── registry & projection ──────────────────────────────────────────────────

def test_register_projects_into_every_table_and_unregister_restores():
    before_ci = extract_mod._CASE_INSENSITIVE_EXTS

    def resolve(per_file, nodes, edges):
        pass

    plugin = register_language(_dummy(shebangs=("zedi",), aliases=("zedlang",),
                                      case_insensitive=True, resolvers=(resolve,)))
    assert ".zed" in detect_mod.CODE_EXTENSIONS
    assert "zedi" in detect_mod._SHEBANG_CODE_INTERPRETERS
    assert extract_mod._DISPATCH[".zed"] == plugin.extract_file
    assert extract_mod._SHEBANG_DISPATCH["zedi"] == plugin.extract_file
    assert extract_mod._LANG_FAMILY_BY_EXT[".zed"] == "zed"
    assert extract_mod._lang_is_case_insensitive("a/b.zed")
    assert build_mod._EDGE_LANG_FAMILY[".zed"] == "zed"
    assert rcfile_mod.LANGUAGE_ALIASES["zed"] == ".zed"
    assert rcfile_mod.LANGUAGE_ALIASES["zedlang"] == ".zed"
    assert any(r.resolve is resolve for r in resolver_registry.registered_resolvers())
    assert detect_mod.classify_file(Path("x.zed")) == detect_mod.FileType.CODE
    assert extract_mod._get_extractor(Path("x.ZED")) == plugin.extract_file
    assert plugin_for_path("dir/x.zed") is plugin

    unregister_language("zed")
    assert ".zed" not in detect_mod.CODE_EXTENSIONS
    assert ".zed" not in extract_mod._DISPATCH
    assert ".zed" not in extract_mod._LANG_FAMILY_BY_EXT
    assert ".zed" not in build_mod._EDGE_LANG_FAMILY
    assert "zed" not in rcfile_mod.LANGUAGE_ALIASES
    assert "zedi" not in extract_mod._SHEBANG_DISPATCH
    assert extract_mod._CASE_INSENSITIVE_EXTS == before_ci
    assert not any(r.resolve is resolve for r in resolver_registry.registered_resolvers())
    assert extract_mod._get_extractor(Path("x.zed")) is None


def test_builtin_extension_needs_override():
    with pytest.raises(ValueError, match="built-in"):
        register_language(_dummy(name="mypy", exts=(".py",)))
    builtin = extract_mod._DISPATCH[".py"]
    plugin = register_language(_dummy(name="mypy", exts=(".py",), override=True))
    assert extract_mod._DISPATCH[".py"] == plugin.extract_file
    unregister_language("mypy")
    assert extract_mod._DISPATCH[".py"] is builtin


def test_partial_conflict_keeps_the_free_extensions(capsys):
    plugin = register_language(_dummy(name="mix", exts=(".py", ".mix")))
    assert registry.owned_extensions(plugin) == [".mix"]
    assert extract_mod._DISPATCH[".py"] is extract_mod.extract_python
    assert "built-in" in capsys.readouterr().err


def test_second_plugin_cannot_steal_an_extension():
    register_language(_dummy(name="first", exts=(".dup",)))
    with pytest.raises(ValueError, match="already claimed"):
        register_language(_dummy(name="second", exts=(".dup",)))


def test_duplicate_name_requires_replace():
    register_language(_dummy())
    with pytest.raises(ValueError, match="already registered"):
        register_language(_dummy())
    register_language(_dummy(exts=(".zed2",)), replace=True)
    assert ".zed" not in extract_mod._DISPATCH and ".zed2" in extract_mod._DISPATCH


def test_invalid_specs_are_rejected():
    with pytest.raises(ValueError):
        LanguagePlugin(name="x", extensions=(".a.b",), extractor=_dummy_extract)
    with pytest.raises(ValueError, match="extractor"):
        LanguagePlugin(name="x", extensions=(".x",))
    with pytest.raises(ValueError):
        GrammarSpec(name="x")


def test_graphifyrc_can_name_a_plugin_language(tmp_path):
    register_language(_dummy())
    (tmp_path / ".graphifyrc").write_text("language.inc=zed\n", encoding="utf-8")
    assert rcfile_mod.load_graphifyrc(tmp_path)["languages"] == {".inc": ".zed"}
    rcfile_mod.activate_language_overrides(tmp_path)
    assert extract_mod._get_extractor(Path("a.inc")) == extract_mod._DISPATCH[".zed"]


def test_cache_salt_tracks_the_plugin_fingerprint():
    plugin = register_language(_dummy())
    salt = rcfile_mod.cache_salt("a.zed")
    assert salt == f"plugin=zed@{plugin.fingerprint()}"
    assert rcfile_mod.cache_salt("a.py") is None
    register_language(_dummy(version="2"), replace=True)
    assert rcfile_mod.cache_salt("a.zed") != salt


def test_extensionless_script_dispatches_by_shebang(tmp_path):
    plugin = register_language(_dummy(shebangs=("zedi",)))
    script = tmp_path / "tool"
    script.write_text("#!/usr/bin/env zedi\nprint\n", encoding="utf-8")
    assert detect_mod.classify_file(script) == detect_mod.FileType.CODE
    assert extract_mod._get_extractor(script) == plugin.extract_file


def test_code_plugin_runs_through_extract(tmp_path):
    register_language(_dummy())
    (tmp_path / "a.zed").write_text("anything", encoding="utf-8")
    result = extract_mod.extract([tmp_path / "a.zed"], root=tmp_path)
    assert any(n["label"] == "a.zed" for n in result["nodes"])


# ── discovery ──────────────────────────────────────────────────────────────

def test_manifest_defaults_come_from_the_grammar():
    plugin = load_plugin_dir(TOY_PLUGIN)
    assert plugin.name == "toy"
    assert plugin.extensions == (".toy",)          # tree-sitter.json file-types
    assert plugin.grammar.source == TOY_GRAMMAR.resolve()
    assert plugin.grammar.c_symbol == "tree_sitter_toy"
    assert plugin.query_files == (TOY_GRAMMAR.resolve() / "queries" / "tags.scm",)
    assert "@definition.class" in plugin.queries
    assert plugin.imports == ImportRules(search=("lib",))


def test_discover_sources_and_kill_switch(monkeypatch, tmp_path):
    monkeypatch.delenv("GRAPHIFY_NO_PLUGINS", raising=False)
    monkeypatch.setenv("GRAPHIFY_CONFIG_HOME", str(tmp_path / "nothing"))
    monkeypatch.setenv("GRAPHIFY_LANGUAGE_PLUGINS", str(FIXTURES))
    assert [p.name for p in discover()] == ["toy"]
    monkeypatch.setenv("GRAPHIFY_NO_PLUGINS", "1")
    assert discover() == []


def test_user_dir_and_broken_manifest_is_skipped(monkeypatch, tmp_path, capsys):
    monkeypatch.delenv("GRAPHIFY_NO_PLUGINS", raising=False)
    monkeypatch.delenv("GRAPHIFY_LANGUAGE_PLUGINS", raising=False)
    monkeypatch.setenv("GRAPHIFY_CONFIG_HOME", str(tmp_path))
    good = tmp_path / "languages" / "good"
    bad = tmp_path / "languages" / "bad"
    good.mkdir(parents=True)
    bad.mkdir(parents=True)
    (good / "plugin.py").write_text(
        "def extract(path):\n    return {'nodes': [], 'edges': []}\n", encoding="utf-8")
    (good / "language.toml").write_text(
        'name = "good"\nextensions = ["gd"]\n[python]\nextractor = "plugin.py:extract"\n',
        encoding="utf-8")
    (bad / "language.toml").write_text('name = "bad"\nextensions = [', encoding="utf-8")
    plugins = discover()
    assert [p.name for p in plugins] == ["good"]
    assert plugins[0].extract_file(Path("x.gd")) == {"nodes": [], "edges": []}
    assert "bad" in capsys.readouterr().err


def test_entry_point_objects_are_coerced():
    p = _dummy()
    assert _coerce(p, "ep") == [p]
    assert _coerce(lambda: [p], "ep") == [p]
    assert [x.name for x in _coerce(str(FIXTURES), "ep")] == ["toy"]
    with pytest.raises(ValueError):
        _coerce(42, "ep")


# ── grammar loading and the tags-query extractor ────────────────────────────

def test_python_module_grammar_and_query_plugin(tmp_path):
    queries = """
    (class_definition name: (identifier) @name) @definition.class
    (function_definition name: (identifier) @name) @definition.function
    (call function: (identifier) @name) @reference.call
    (call function: (attribute object: (_) @receiver attribute: (identifier) @name)) @reference.call
    """
    register_language(LanguagePlugin(
        name="pyq", extensions=(".pyq",),
        grammar=GrammarSpec(name="python", module="tree_sitter_python"),
        queries=queries,
    ))
    src = tmp_path / "m.pyq"
    src.write_text("class A:\n    def m(self):\n        self.n()\n        f()\n"
                   "    def n(self):\n        pass\n\ndef f():\n    g()\n", encoding="utf-8")
    result = extract_mod._get_extractor(src)(src)
    labels = {n["label"] for n in result["nodes"]}
    assert {"m.pyq", "A", ".m()", ".n()", "f()"} <= labels
    rel = {(e["relation"]) for e in result["edges"]}
    assert {"contains", "method", "calls"} <= rel
    by_id = {n["id"]: n["label"] for n in result["nodes"]}
    calls = {(by_id[e["source"]], by_id[e["target"]]) for e in result["edges"] if e["relation"] == "calls"}
    assert calls == {(".m()", ".n()"), (".m()", "f()")}
    assert [c["callee"] for c in result["raw_calls"]] == ["g"]


def test_bad_query_reports_an_error(tmp_path):
    register_language(LanguagePlugin(
        name="pyq", extensions=(".pyq",),
        grammar=GrammarSpec(name="python", module="tree_sitter_python"),
        queries="(no_such_node) @definition.function",
    ))
    src = tmp_path / "m.pyq"
    src.write_text("x = 1\n", encoding="utf-8")
    assert "query failed" in extract_mod._get_extractor(src)(src)["error"]


def test_missing_grammar_module_reports_an_error(tmp_path):
    register_language(LanguagePlugin(
        name="nope", extensions=(".nope",),
        grammar=GrammarSpec(name="nope", module="tree_sitter_does_not_exist"),
        queries="(x) @name",
    ))
    src = tmp_path / "a.nope"
    src.write_text("", encoding="utf-8")
    assert "not installed" in extract_mod._get_extractor(src)(src)["error"]


@needs_cc
def test_source_grammar_compiles_once_and_loads_as_library():
    spec = load_plugin_dir(TOY_PLUGIN).grammar
    lib = compile_grammar(spec)
    assert lib.is_file()
    assert compile_grammar(spec) == lib       # cached
    lang = load_language(GrammarSpec(name="toy", library=lib))
    assert lang.abi_version >= 13
    with pytest.raises(GrammarError, match="does not export"):
        load_language(GrammarSpec(name="toy", library=lib, symbol="tree_sitter_nope"))


def _toy_project(root: Path) -> None:
    (root / "lib").mkdir()
    (root / "main.toy").write_text(
        'import "util";\n'
        "class App : Base {\n"
        "  fn run() { self.step(); helper(); shared(); }\n"
        "  fn step() { log.write(); }\n"
        "}\n"
        "fn helper() { run_all(); }\n",
        encoding="utf-8",
    )
    (root / "lib" / "util.toy").write_text(
        "class Base { fn init() { } }\nfn shared() { }\nfn run_all() { }\n", encoding="utf-8")
    # A same-named Python function must never receive a call from Toy code.
    (root / "other.py").write_text("def run_all():\n    pass\n", encoding="utf-8")


@needs_cc
def test_declarative_plugin_end_to_end(tmp_path):
    register_language(load_plugin_dir(TOY_PLUGIN))
    _toy_project(tmp_path)
    files = extract_mod.collect_files(tmp_path)
    assert {f.name for f in files} == {"main.toy", "util.toy", "other.py"}
    result = extract_mod.extract(files, root=tmp_path)
    nodes = {n["id"]: n for n in result["nodes"]}

    def edge_set(relation):
        return {
            (nodes[e["source"]]["label"], nodes[e["target"]]["label"],
             Path(nodes[e["target"]].get("source_file", "")).name)
            for e in result["edges"]
            if e["relation"] == relation and e["source"] in nodes and e["target"] in nodes
        }

    assert edge_set("calls") >= {
        (".run()", ".step()", "main.toy"),
        (".run()", "helper()", "main.toy"),
        (".run()", "shared()", "util.toy"),
        ("helper()", "run_all()", "util.toy"),
    }
    assert ("helper()", "run_all()", "other.py") not in edge_set("calls")
    assert ("main.toy", "util.toy", "util.toy") in edge_set("imports_from")
    assert ("App", "Base", "util.toy") in edge_set("inherits")
    assert ("App", ".run()", "main.toy") in edge_set("method")


@needs_cc
def test_editing_the_query_changes_the_cache_salt(tmp_path):
    plugin_dir = tmp_path / "toy"
    shutil.copytree(TOY_PLUGIN, plugin_dir)
    shutil.copytree(TOY_GRAMMAR, tmp_path / "tree-sitter-toy")
    plugin = register_language(load_plugin_dir(plugin_dir))
    salt = rcfile_mod.cache_salt("a.toy")
    tags = tmp_path / "tree-sitter-toy" / "queries" / "tags.scm"
    tags.write_text(tags.read_text(encoding="utf-8") + "\n; edited\n", encoding="utf-8")
    register_language(load_plugin_dir(plugin_dir), replace=True)
    assert rcfile_mod.cache_salt("a.toy") != salt
    assert plugin.name == "toy"


# ── upstream hook points (fails loudly after an upstream merge moves them) ──

@pytest.mark.parametrize("module", [detect_mod, extract_mod, build_mod])
def test_hook_is_the_last_table_touching_statement(module):
    tree = ast.parse(Path(module.__file__).read_text(encoding="utf-8"))
    body = [n for n in tree.body if not (
        isinstance(n, ast.If) and isinstance(n.test, ast.Compare)
        and getattr(n.test.left, "id", None) == "__name__")]
    last = body[-1]
    assert isinstance(last, ast.Expr) and isinstance(last.value, ast.Call)
    assert getattr(last.value.func, "id", "") == "_fork_plugins_project_into"
    assert last.value.args[0].value == module.__name__


def test_every_projected_table_still_exists():
    import graphify.extractors.markdown as md
    import graphify.watch as watch
    assert isinstance(detect_mod.CODE_EXTENSIONS, set)
    assert isinstance(detect_mod._SHEBANG_CODE_INTERPRETERS, set)
    for attr in ("_DISPATCH", "_SHEBANG_DISPATCH", "_LANG_FAMILY_BY_EXT"):
        assert isinstance(getattr(extract_mod, attr), dict), attr
    assert isinstance(extract_mod._CASE_INSENSITIVE_EXTS, (set, frozenset))
    assert isinstance(build_mod._EDGE_LANG_FAMILY, dict)
    assert isinstance(rcfile_mod.LANGUAGE_ALIASES, dict)
    assert isinstance(watch._WATCHED_EXTENSIONS, (set, frozenset))
    assert isinstance(md._MD_CITEABLE_EXTS, (set, frozenset))
    assert callable(resolver_registry.register)


# ── impl/extension blocks, typed receivers, package-rooted imports ──────────

_IMPL_QUERIES = """
(class_definition !superclasses name: (identifier) @name) @definition.class
(class_definition superclasses: (argument_list (identifier) @name)) @definition.impl
(function_definition name: (identifier) @name) @definition.function
(call function: (attribute object: (identifier) @receiver attribute: (identifier) @name)) @reference.call
"""


def _impl_plugin() -> LanguagePlugin:
    # Python's grammar standing in for an `extension Base { ... }` language:
    # `class Ext(Base)` reopens Base.
    return LanguagePlugin(
        name="pyx", extensions=(".pyx",),
        grammar=GrammarSpec(name="python", module="tree_sitter_python"),
        queries=_IMPL_QUERIES,
    )


def test_impl_block_reopens_a_local_type_and_typed_receiver_resolves(tmp_path):
    register_language(_impl_plugin())
    src = tmp_path / "a.pyx"
    src.write_text(
        "class Base:\n    def k(self):\n        pass\n\n"
        "class Ext(Base):\n    def m(self):\n        Base.k()\n\n"
        "class Other(Remote):\n    def r(self):\n        pass\n",
        encoding="utf-8")
    result = extract_mod._get_extractor(src)(src)
    nodes = {n["id"]: n for n in result["nodes"]}
    edges = {(nodes[e["source"]]["label"], e["relation"], nodes[e["target"]]["label"])
             for e in result["edges"] if e["source"] in nodes and e["target"] in nodes}
    assert ("Base", "method", ".m()") in edges          # Ext's body joins Base
    assert (".m()", "calls", ".k()") in edges           # Base.k() on a local type
    assert ("Remote", "method", ".r()") in edges        # external type -> stub owner
    remote = next(n for n in result["nodes"] if n["label"] == "Remote")
    assert remote["source_file"] == ""
    assert [n["label"] for n in result["nodes"]].count("Base") == 1


def test_impl_stub_is_rewired_onto_the_real_type_in_another_file(tmp_path):
    register_language(_impl_plugin())
    (tmp_path / "a.pyx").write_text("class Ext(Remote):\n    def r(self):\n        pass\n",
                                    encoding="utf-8")
    (tmp_path / "b.pyx").write_text("class Remote:\n    pass\n", encoding="utf-8")
    result = extract_mod.extract(sorted(tmp_path.glob("*.pyx")), root=tmp_path)
    nodes = {n["id"]: n for n in result["nodes"]}
    owner = [nodes[e["source"]] for e in result["edges"]
             if e["relation"] == "method" and nodes.get(e["target"], {}).get("label") == ".r()"]
    assert [Path(o.get("source_file", "")).name for o in owner] == ["b.pyx"]


@needs_cc
def test_package_rooted_import_walks_up_to_the_scan_root(tmp_path):
    register_language(load_plugin_dir(TOY_PLUGIN))
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "main.toy").write_text('import "app/util";\nfn a() { }\n', encoding="utf-8")
    (tmp_path / "app" / "util.toy").write_text("fn b() { }\n", encoding="utf-8")
    result = extract_mod.extract(sorted(tmp_path.rglob("*.toy")), root=tmp_path)
    nodes = {n["id"]: n for n in result["nodes"]}
    imports = {(nodes[e["source"]]["label"], nodes[e["target"]]["label"])
               for e in result["edges"] if e["relation"] == "imports_from"
               and e["source"] in nodes and e["target"] in nodes}
    assert imports == {("main.toy", "util.toy")}


# ── imports bind names; declared types type receivers (cross-file) ─────────

_BINDING_QUERIES = """
(class_definition !superclasses name: (identifier) @name) @definition.class
(class_definition superclasses: (argument_list (identifier) @name)) @definition.impl
(function_definition name: (identifier) @name) @definition.function

(import_from_statement
  module_name: (dotted_name) @name
  name: (dotted_name) @import.name) @reference.import
(import_from_statement
  module_name: (dotted_name) @name
  name: (aliased_import name: (dotted_name) @import.name alias: (identifier) @import.alias)) @reference.import
(import_statement name: (dotted_name) @name) @reference.import

(typed_parameter (identifier) @binding.name type: (type (identifier) @binding.type))
(assignment left: (identifier) @binding.name type: (type (identifier) @binding.type))
(typed_parameter type: (type (identifier) @name)) @reference.type

(call function: (identifier) @name) @reference.call
(call function: (attribute object: (_) @receiver attribute: (identifier) @name)) @reference.call
"""


def _binding_plugin() -> LanguagePlugin:
    return LanguagePlugin(
        name="pyz", extensions=(".pyz",),
        grammar=GrammarSpec(name="python", module="tree_sitter_python"),
        queries=_BINDING_QUERIES,
        imports=ImportRules(separator="."),
    )


def _binding_project(root: Path) -> None:
    (root / "b.pyz").write_text(
        "class Engine:\n    def start(self):\n        pass\n    def stop(self):\n        pass\n\n"
        "def helper():\n    pass\n\ndef other():\n    pass\n\ndef third():\n    pass\n", encoding="utf-8")
    # Same names again, so a by-name guess is ambiguous and only imports decide.
    (root / "c.pyz").write_text(
        "class Engine:\n    def start(self):\n        pass\n    def stop(self):\n        pass\n\n"
        "def helper():\n    pass\n\ndef other():\n    pass\n\ndef third():\n    pass\n", encoding="utf-8")
    (root / "a.pyz").write_text(
        "from b import helper\n"
        "from b import other as o\n"
        "from b import Engine\n"
        "import b\n\n"
        "class Car:\n"
        "    motor: Engine\n"
        "    def go(self):\n"
        "        self.motor.start()\n\n"
        "class Turbo(Engine):\n"
        "    def boost(self):\n"
        "        pass\n\n"
        "def run(e: Engine):\n"
        "    helper()\n"
        "    o()\n"
        "    e.start()\n"
        "    Engine.stop()\n"
        "    b.third()\n", encoding="utf-8")


def _labelled_edges(result: dict, relation: str) -> set[tuple[str, str, str, str]]:
    nodes = {n["id"]: n for n in result["nodes"]}
    return {
        (nodes[e["source"]]["label"], nodes[e["target"]]["label"],
         Path(nodes[e["target"]].get("source_file") or "?").name, e.get("context", ""))
        for e in result["edges"]
        if e["relation"] == relation and e["source"] in nodes and e["target"] in nodes
    }


def test_imports_and_declared_types_resolve_across_files(tmp_path):
    register_language(_binding_plugin())
    _binding_project(tmp_path)
    result = extract_mod.extract(sorted(tmp_path.glob("*.pyz")), root=tmp_path)
    calls = _labelled_edges(result, "calls")
    assert {
        ("run()", "other()", "b.pyz", "import"),          # through the alias `o`
        ("run()", ".start()", "b.pyz", "typed_receiver"),  # e: Engine
        ("run()", ".stop()", "b.pyz", "static_call"),      # Engine.stop()
        ("run()", "third()", "b.pyz", "module_call"),      # b.third()
        (".go()", ".start()", "b.pyz", "typed_receiver"),  # self.motor: Engine
    } <= calls
    # helper() is bound by graphify's own import-aware call pass already.
    assert ("run()", "helper()", "b.pyz") in {c[:3] for c in calls}
    assert not any(target_file == "c.pyz" for _, _, target_file, _ in calls)


def test_imported_names_retarget_stubs(tmp_path):
    register_language(_binding_plugin())
    _binding_project(tmp_path)
    result = extract_mod.extract(sorted(tmp_path.glob("*.pyz")), root=tmp_path)
    assert ("run()", "Engine", "b.pyz", "") in _labelled_edges(result, "references")
    # `class Turbo(Engine)` reopens the imported Engine: its method joins b's.
    owners = [
        n for n in result["nodes"]
        if n["label"] == "Engine" and any(
            e["relation"] == "method" and e["source"] == n["id"]
            and next(m for m in result["nodes"] if m["id"] == e["target"])["label"] == ".boost()"
            for e in result["edges"])
    ]
    assert [Path(o["source_file"]).name for o in owners] == ["b.pyz"]
    assert not any(n["label"] == "Engine" and not n.get("source_file") for n in result["nodes"])


def test_without_imports_ambiguous_names_stay_unlinked(tmp_path):
    register_language(_binding_plugin())
    _binding_project(tmp_path)
    (tmp_path / "a.pyz").write_text(
        "def run(e: Engine):\n    helper()\n    e.start()\n    Engine.start()\n",
        encoding="utf-8")
    result = extract_mod.extract(sorted(tmp_path.glob("*.pyz")), root=tmp_path)
    assert not {c for c in _labelled_edges(result, "calls") if c[0] == "run()"}


def test_external_import_blocks_a_same_named_corpus_match(tmp_path):
    register_language(_binding_plugin())
    (tmp_path / "b.pyz").write_text("class Engine:\n    def start(self):\n        pass\n",
                                    encoding="utf-8")
    (tmp_path / "a.pyz").write_text(
        "from vendor import Engine\n\ndef run(e: Engine):\n    e.start()\n", encoding="utf-8")
    result = extract_mod.extract(sorted(tmp_path.glob("*.pyz")), root=tmp_path)
    assert not {c for c in _labelled_edges(result, "calls") if c[0] == "run()"}


def test_import_facts_survive_the_cache(tmp_path):
    register_language(_binding_plugin())
    _binding_project(tmp_path)
    files = sorted(tmp_path.glob("*.pyz"))
    first = _labelled_edges(extract_mod.extract(files, root=tmp_path), "calls")
    second = _labelled_edges(extract_mod.extract(files, root=tmp_path), "calls")
    assert first == second and ("run()", "other()", "b.pyz", "import") in second


# ── per-project plugins (.graphify/languages) and trust ─────────────────────

from graphify.plugins import project as project_mod  # noqa: E402


def _project_plugin(root: Path, name="proj", exts='["pj"]', tag="v1") -> Path:
    d = root / ".graphify" / "languages" / name
    d.mkdir(parents=True, exist_ok=True)
    (d / "language.toml").write_text(
        f'name = "{name}"\nextensions = {exts}\n[python]\nextractor = "plugin.py:extract"\n',
        encoding="utf-8")
    (d / "plugin.py").write_text(
        "def extract(path):\n"
        f"    return {{'nodes': [{{'id': 'n_' + path.stem, 'label': '{tag}', 'file_type': 'code',\n"
        "             'source_file': str(path), 'source_location': 'L1'}], 'edges': []}\n",
        encoding="utf-8")
    return d


@pytest.fixture
def plugin_env(monkeypatch, tmp_path):
    monkeypatch.delenv("GRAPHIFY_NO_PLUGINS", raising=False)
    monkeypatch.delenv("GRAPHIFY_LANGUAGE_PLUGINS", raising=False)
    monkeypatch.delenv(project_mod.TRUST_ENV, raising=False)
    monkeypatch.delenv(project_mod.ROOT_ENV, raising=False)
    monkeypatch.setenv("GRAPHIFY_CONFIG_HOME", str(tmp_path / "config"))
    registry._reset_for_tests()
    return tmp_path


def test_untrusted_project_plugins_are_not_loaded(plugin_env, capsys):
    proj = plugin_env / "repo"
    _project_plugin(proj)
    rcfile_mod.activate_language_overrides(proj)
    assert extract_mod._get_extractor(proj / "a.pj") is None
    assert "not trusted" in capsys.readouterr().err
    rcfile_mod.activate_language_overrides(proj)
    assert "not trusted" not in capsys.readouterr().err   # noted once per root


def test_trusted_project_plugin_follows_the_scan_root(plugin_env):
    proj, other = plugin_env / "repo", plugin_env / "elsewhere"
    _project_plugin(proj)
    other.mkdir()
    project_mod.trust(plugin_env)              # a parent directory trusts what is below it
    (proj / ".graphifyrc").write_text("language.inc=proj\n", encoding="utf-8")
    assert rcfile_mod.activate_language_overrides(proj) == {".inc": ".pj"}
    assert extract_mod._get_extractor(proj / "a.pj") is not None
    assert extract_mod._get_extractor(proj / "a.inc") is extract_mod._DISPATCH[".pj"]
    assert os.environ[project_mod.ROOT_ENV] == str(proj.resolve())
    (proj / "a.pj").write_text("x", encoding="utf-8")
    result = extract_mod.extract([proj / "a.pj"], root=proj)
    assert any(n["label"] == "v1" for n in result["nodes"])

    rcfile_mod.activate_language_overrides(other)
    assert extract_mod._get_extractor(other / "a.pj") is None
    assert project_mod.ROOT_ENV not in os.environ


def test_project_plugin_wins_over_a_user_plugin_then_restores_it(plugin_env):
    user = register_language(_dummy(name="userpj", exts=(".pj",)))
    proj = plugin_env / "repo"
    _project_plugin(proj)
    project_mod.trust(proj)
    project_mod.activate_project(proj)
    assert plugin_for_path("a.pj").name == "proj"
    project_mod.activate_project(plugin_env)    # a project without plugins
    assert plugin_for_path("a.pj") is user


def test_editing_a_project_plugin_reloads_it(plugin_env):
    proj = plugin_env / "repo"
    _project_plugin(proj)
    project_mod.trust(proj)
    (proj / "a.pj").write_text("x", encoding="utf-8")
    project_mod.activate_project(proj)
    assert extract_mod._get_extractor(proj / "a.pj")(proj / "a.pj")["nodes"][0]["label"] == "v1"
    salt = rcfile_mod.cache_salt(proj / "a.pj")
    import time
    time.sleep(0.01)
    _project_plugin(proj, tag="v2")
    project_mod.activate_project(proj)
    assert extract_mod._get_extractor(proj / "a.pj")(proj / "a.pj")["nodes"][0]["label"] == "v2"
    assert rcfile_mod.cache_salt(proj / "a.pj") != salt


def test_trust_env_and_untrust(plugin_env, monkeypatch):
    proj = plugin_env / "repo"
    _project_plugin(proj)
    assert not project_mod.is_trusted(proj)
    monkeypatch.setenv(project_mod.TRUST_ENV, "1")
    assert project_mod.is_trusted(proj)
    monkeypatch.delenv(project_mod.TRUST_ENV)
    project_mod.trust(proj)
    assert project_mod.is_trusted(proj / "sub")
    assert project_mod.untrust(proj) and not project_mod.is_trusted(proj)
    assert "# Projects" in project_mod.trust_file().read_text(encoding="utf-8")


def test_spawned_worker_loads_the_parents_project(plugin_env, monkeypatch):
    proj = plugin_env / "repo"
    _project_plugin(proj)
    project_mod.trust(proj)
    project_mod.activate_project(proj)
    root_env = os.environ[project_mod.ROOT_ENV]
    # What a fresh worker sees: no plugins registered, the parent's env.
    registry._reset_for_tests()
    monkeypatch.setenv(project_mod.ROOT_ENV, root_env)
    registry.ensure_discovered()
    assert plugin_for_path("a.pj").name == "proj"


def test_every_package_directory_ships_in_the_distribution():
    # pyproject lists packages explicitly; a package missing from the list is
    # silently absent from a non-editable install (`No module named graphify.plugins`).
    import tomllib
    repo = Path(__file__).resolve().parents[1]
    listed = set(tomllib.loads((repo / "pyproject.toml").read_text(encoding="utf-8"))
                 ["tool"]["setuptools"]["packages"])
    on_disk = {
        ".".join(p.parent.relative_to(repo).parts)
        for p in (repo / "graphify").rglob("__init__.py")
        if "__pycache__" not in p.parts
    }
    assert on_disk <= listed, f"missing from [tool.setuptools] packages: {sorted(on_disk - listed)}"
