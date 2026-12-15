from pathlib import PurePosixPath
from typing import Any

import pytest

from postmono.adapters import (
    GlobContainment,
    GlobOverlap,
    ImportGraph,
    WatchedGraphError,
    WatchedGraphReader,
    is_repo_path,
)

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
