import tomllib
from pathlib import PurePosixPath
from typing import Any

import pytest

from postmono.adapters import (
    GlobContainment,
    GlobOverlap,
    ImportGraph,
    UvSources,
    UvSourcesError,
    WatchedGraphError,
    WatchedGraphReader,
    is_repo_path,
)
from postmono.globs import literal_start

HEAD = "1" * 40
BASE = "2" * 40


@pytest.mark.parametrize(
    ("path", "expected"),
    [("apps/alpha/a.py", True), ("/apps/a.py", False), ("apps/../a.py", False), ("apps//a.py", False)],
)
def test_is_repo_path(path: str, expected: bool) -> None:
    assert is_repo_path(path) is expected


@pytest.mark.parametrize(
    ("left", "right", "expected"),
    [
        ("apps/[ab]/x.py", "apps/a/x.py", True),
        ("apps/**/x.py", "apps/a/b/x.py", True),
        ("apps/**/x.py", "docs/*.md", False),
        ("apps/*", "apps/a/b", False),
        ("apps/?.py", "apps/ab.py", False),
        ("src/a.py", "src/[]a].py", True),
        ("src/a.py", "src/[!]b].py", True),
    ],
)
def test_glob_overlap(left: str, right: str, expected: bool) -> None:
    assert GlobOverlap(left, right).exists() is expected
    assert GlobOverlap(right, left).exists() is expected


@pytest.mark.parametrize(
    ("outer", "inner", "contained"),
    [
        ("lib/**", "lib/api/*.py", True),
        ("**/*.md", "docs/**/*.md", True),
        ("**", "apps/*/skills/**", True),
        ("*.py", "[ab].py", True),
        ("a?.py", "ab.py", True),
        ("lib/*", "lib/**", False),
        ("lib/**/*", "lib/**", False),
        ("apps/*/skills/**", "apps/**/skills/**", False),
        ("a?.py", "a*.py", False),
        ("[ab].py", "a.py", False),
        ("[ab].py", "[cd].py", False),
        ("lib/a**", "lib/ab", False),
        ("lib/**", "lib", False),
        ("lib/**/x", "lib/x", True),
        ("a/??", "a/[]]", False),
    ],
)
def test_glob_containment_proves_what_it_can(outer: str, inner: str, contained: bool) -> None:
    assert GlobContainment(outer, inner).holds() is contained


def test_glob_containment_never_proves_a_glob_that_matches_more() -> None:
    globs = ["a", "**", "**/*.md", "a/**", "a/*", "a/**/*", "a/*.py", "a/?.py", "a/[bc].py", "*/b/**", "a/**/b/*"]
    paths = ["a", "a/b", "a/b.py", "a/c.md", "a/b/c.py", "a/b/c.md", "a/x/b/c.py", "d/b/e.md", "ab.py"]
    proven = [(outer, inner) for outer in globs for inner in globs if GlobContainment(outer, inner).holds()]
    assert len(proven) > len(globs)
    for outer, inner in proven:
        assert inner.startswith(literal_start(outer)), (outer, inner)
        for path in paths:
            assert not PurePosixPath(path).full_match(inner) or PurePosixPath(path).full_match(outer), (outer, inner)


def test_import_graph_names_importers_at_any_depth_less_the_seeds() -> None:
    graph = ImportGraph({"beta": ["alpha"], "gamma": ["beta"], "alpha": ["gamma"], "delta": []})
    assert graph.importers({"alpha"}) == {"beta": 1, "gamma": 2}


def watched(**change: Any) -> dict[str, Any]:
    answer = {
        "format": 2,
        "head": HEAD,
        "base": BASE,
        "dirty": False,
        "complete": True,
        "groups": {
            "alpha": {"claimed": None, "passes": True, "closure": ["apps/alpha/api.py"]},
            "beta": {"claimed": None, "passes": False, "closure": []},
        },
        "graph": {"alpha": [], "beta": ["alpha"]},
    }
    return {**answer, **change}


def test_watched_graph_reader_reads_imports_and_isolated_groups() -> None:
    graph = WatchedGraphReader(HEAD, BASE).read("graph.json", watched(base=None))
    assert graph.imports == {"alpha": frozenset(), "beta": frozenset({"alpha"})}
    assert graph.isolated == {"alpha"}


@pytest.mark.parametrize(
    ("change", "problem"),
    [
        ({"format": 1}, "not format 2"),
        ({"head": "3" * 40}, "describes head"),
        ({"head": None}, "has no head stamp"),
        ({"base": "3" * 40}, "describes base"),
        ({"dirty": True}, "does not say its scanned files match"),
        ({"complete": False}, "says it is incomplete"),
        ({"groups": {"alpha": {"claimed": None, "passes": True}}}, "has no closure"),
        ({"groups": {"alpha": {"claimed": None, "passes": "yes", "closure": []}}}, "passes is not true or false"),
        ({"graph": {"beta": "alpha"}}, "graph.beta is not a list of strings"),
    ],
)
def test_watched_graph_reader_refuses_an_answer_that_cannot_describe_the_revisions(
    change: dict[str, Any], problem: str
) -> None:
    with pytest.raises(WatchedGraphError, match=problem):
        WatchedGraphReader(HEAD, BASE).read("graph.json", watched(**change))


ROOT_PYPROJECT = """
[project]
name = "app"

[tool.uv.workspace]
members = ["packages/*", "tools/owners", "libs/shared"]
exclude = ["packages/scratch"]

[tool.uv.sources]
vm = { path = "rust/vm/python/" }
owners_yaml = { workspace = true }
orm = { git = "https://example.com/orm", rev = "abc" }
torch = [{ index = "cpu", group = "ml" }, { path = "vendor/torch", marker = "sys_platform == 'linux'" }]
"""
UV_FILES = {
    "pyproject.toml": ROOT_PYPROJECT,
    "tools/owners/pyproject.toml": '[project]\nname = "Owners.YAML"\n',
    "packages/core/pyproject.toml": '[project]\nname = "core"\n[tool.uv.sources]\nshared = { path = "../../libs/shared" }\n',
    "packages/scratch/pyproject.toml": "[project]\n",
    "libs/shared/pyproject.toml": '[project]\nname = "shared"\n[tool.uv.sources]\ncore = { workspace = true }\n',
}


def uv_sources(files: dict[str, str]) -> UvSources:
    def load(path: str) -> dict[str, Any] | None:
        return tomllib.loads(files[path]) if path in files else None

    return UvSources(load, [path for path in files if path.endswith("pyproject.toml")])


def test_uv_sources_read_a_workspace_once_for_all_its_members(monkeypatch: pytest.MonkeyPatch) -> None:
    # Every member's sources read the workspace, so reading it again per member costs time with the cube of its size.
    members = {f"packages/m{index}/pyproject.toml": f'[project]\nname = "m{index}"\n' for index in range(20)}
    files = {"pyproject.toml": '[project]\nname = "root"\n[tool.uv.workspace]\nmembers = ["packages/*"]\n', **members}
    sources = uv_sources(files)
    reads = []
    member_directories = UvSources._member_directories
    monkeypatch.setattr(
        UvSources, "_member_directories", lambda self, *args: reads.append(args) or member_directories(self, *args)
    )
    for path in files:
        sources.directories(path.removesuffix("pyproject.toml").rstrip("/"))
    assert len(reads) == 1


def test_uv_sources_name_each_local_package_a_project_installs() -> None:
    assert uv_sources(UV_FILES).directories() == ["rust/vm/python", "tools/owners", "vendor/torch"]
    # A member's own sources count, relative to it, and so do those of the local packages it installs, though
    # libs/shared naming packages/core back adds nothing.
    assert uv_sources(UV_FILES).directories("packages/core") == [
        "rust/vm/python",
        "tools/owners",
        "vendor/torch",
        "libs/shared",
    ]


def test_uv_sources_name_the_repo_root_as_the_empty_path() -> None:
    files = {
        **UV_FILES,
        "tools/owners/pyproject.toml": '[project]\nname = "Owners.YAML"\n[tool.uv.sources]\napp = { path = "../.." }\n',
    }
    assert uv_sources(files).directories("tools/owners") == ["rust/vm/python", "vendor/torch", ""]


@pytest.mark.parametrize(
    ("old", "new", "refusal"),
    [
        ("owners_yaml = { workspace = true }", "other = { workspace = true }", "names no workspace member"),
        ('{ path = "rust/vm/python/" }', '{ path = "../vm" }', "no path inside the repo"),
        ('{ path = "rust/vm/python/" }', '{ path = "/opt/vm" }', "no path inside the repo"),
        ('{ path = "rust/vm/python/" }', '{ path = "/" }', "no path inside the repo"),
        ('{ path = "rust/vm/python/" }', "{ editable = true }", "has no path"),
        ('"tools/owners",', '"tools/missing",', "tools/missing/pyproject.toml names no project"),
        ('vm = { path = "rust/vm/python/" }', 'vm = "rust/vm"', "is not a table"),
    ],
    ids=[
        "unknown-member",
        "path-outside-repo",
        "absolute-path",
        "filesystem-root",
        "no-path",
        "member-without-project",
        "not-a-table",
    ],
)
def test_uv_sources_refuse_a_source_they_cannot_place(old: str, new: str, refusal: str) -> None:
    assert old in ROOT_PYPROJECT
    files = {**UV_FILES, "pyproject.toml": ROOT_PYPROJECT.replace(old, new)}
    with pytest.raises(UvSourcesError, match=refusal):
        uv_sources(files).directories()


@pytest.mark.parametrize("project", ["/opt/app", "../app"])
def test_uv_sources_refuse_a_project_outside_the_repo(project: str) -> None:
    files = {**UV_FILES, f"{project}/pyproject.toml": '[project]\nname = "app"\n'}
    with pytest.raises(UvSourcesError, match="no path inside the repo"):
        uv_sources(files).directories(project)


def test_uv_sources_read_a_recursive_member_glob_and_each_pyproject_once() -> None:
    files = {
        **UV_FILES,
        "pyproject.toml": ROOT_PYPROJECT.replace('"packages/*"', '"packages/**/app"'),
        "packages/nested/more/app/pyproject.toml": '[project]\nname = "deep"\n[tool.uv.sources]\nowners_yaml = { workspace = true }\n',
    }
    loaded: list[str] = []

    def load(path: str) -> dict[str, Any] | None:
        loaded.append(path)
        return tomllib.loads(files[path]) if path in files else None

    sources = UvSources(load, [path for path in files if path.endswith("pyproject.toml")])
    assert sources.directories("packages/nested/more/app") == ["rust/vm/python", "tools/owners", "vendor/torch"]
    assert len(loaded) == len(set(loaded))


def test_uv_sources_need_the_pyproject_list_for_a_member_glob() -> None:
    with pytest.raises(UvSourcesError, match="is a glob"):
        UvSources(lambda path: tomllib.loads(UV_FILES[path]) if path in UV_FILES else None).directories()


def test_uv_sources_give_a_project_outside_the_members_no_workspace() -> None:
    # packages/scratch is excluded, so it is a project of its own: it gets no root sources and no workspace members.
    files = {**UV_FILES, "packages/scratch/pyproject.toml": '[project]\nname = "scratch"\n'}
    assert uv_sources(files).directories("packages/scratch") == []
    files["packages/scratch/pyproject.toml"] += "[tool.uv.sources]\ncore = { workspace = true }\n"
    with pytest.raises(UvSourcesError, match="names no workspace member"):
        uv_sources(files).directories("packages/scratch")
