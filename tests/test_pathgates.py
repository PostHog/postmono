import json
from typing import Any

import pytest

from postmono.pathgates import (
    EVERY,
    SOME,
    VETO,
    Braces,
    CargoManifests,
    Contract,
    ContractChecker,
    ContractRegistry,
    CrateClosure,
    DeadGlob,
    DeadGlobs,
    FilterCoverage,
    FilterOutput,
    GateError,
    GithubGlob,
    PathGlob,
    PicomatchGlob,
    Producer,
    RustGlob,
    TrackedPaths,
    TriggerPaths,
    UnreadableGlob,
    WorkflowGateKind,
    WorkflowReader,
    anchor,
)

# The inner group hides a 300-way outer group from any count taken before expanding it.
OVER_BUDGET_NESTED_GLOB = "{{x,y}," + ",".join(f"c{i}" for i in range(300)) + "}"
# Every group repeats one option, so the distinct results stay at one while the work doubles per group.
OVER_BUDGET_DUPLICATE_GLOB = "{a,a}" * 20


def workflow(
    on: object, jobs: dict[str, Any] | None = None, source: str = ".github/workflows/ci.yml"
) -> WorkflowReader:
    # A filters block string is YAML; these tests write it as JSON, which is YAML too.
    return WorkflowReader(source, {"on": on, "jobs": jobs or {}}, json.loads)


def filter_job(filters: object, step_id: str = "filter") -> dict[str, Any]:
    return {"steps": [{"uses": "dorny/paths-filter@v3", "id": step_id, "with": {"filters": filters}}]}


@pytest.mark.parametrize(
    ("glob", "path", "expected"),
    [
        ("lib/**", "lib/api/x.py", True),
        ("**/tox.ini", "tox.ini", True),
        ("**/tox.ini", "a/b/tox.ini", True),
        ("*.md", "docs/a.md", False),
        ("apps/*/backend/**", "apps/a/backend/b/c.py", True),
        ("tools/{build,docs}/**", "tools/docs/main.ts", True),
        ("lib/!(jobs/**)/**", "lib/api/x.py", True),
        ("lib/!(jobs/**)/**", "lib/jobs/x.py", False),
        ("lib/[!a]x.py", "lib/bx.py", False),
        ("lib/[^a]x.py", "lib/bx.py", True),
        ("src/**.py", "src/nested/file.py", False),
        ("lib/!(*.test).js", "lib/x.test.js", False),
        ("lib/!(*.test).js", "lib/x.js", True),
        ("lib/!(*.test).js", "lib/a.test.x.js", True),
        ("x/!(a)/**", "x/ab/c", False),
        ("a/**", "a", True),
        ("src/(app)/**", "src/app/page.ts", True),
        ("src/(app)/**", "src/(app)/page.ts", False),
        ("src/(a|b)/x", "src/(a|b)/x", True),
        ("src/\\[id\\]/**", "src/[id]/page.ts", True),
        ("src/\\[id\\]/**", "src/i/page.ts", False),
        ("!lib/**", "lib/x.py", False),
        ("./lib/*.py", "lib/x.py", True),
    ],
)
def test_picomatch_glob(glob: str, path: str, expected: bool) -> None:
    assert PicomatchGlob(glob).match(path) is expected


@pytest.mark.parametrize(
    ("glob", "path", "expected"),
    [
        ("a/**", "a/b/x.rs", True),
        ("a/{b,c}/**", "a/b/x.rs", False),
        ("docs/a?b.md", "docs/b.md", True),
        ("docs/a+b.md", "docs/aaab.md", True),
        ("*.md", "docs/a.md", False),
        ("**/a.md", "a.md", True),
        ("!a/**", "a/x.rs", False),
    ],
)
def test_github_glob(glob: str, path: str, expected: bool) -> None:
    assert GithubGlob(glob).match(path) is expected


@pytest.mark.parametrize(
    ("glob", "path", "expected"),
    [
        ("../apps/*.py", "../apps/a/b.py", True),
        ("a?b", "a/b", True),
        ("**/README*", "README.md", True),
        ("a/**", "a", False),
        ("a/**/b", "a/b", True),
        ("{a,b}/x", "b/x", True),
        ("[!a]x", "bx", True),
        ("a\\*", "ab", False),
    ],
    ids=[
        "star-crosses-separator",
        "question-mark-crosses-separator",
        "leading-globstar-matches-no-directory",
        "trailing-globstar-needs-a-sub-entry",
        "inner-globstar-matches-no-directory",
        "braces",
        "negated-class",
        "escape",
    ],
)
def test_rust_glob(glob: str, path: str, expected: bool) -> None:
    assert RustGlob(glob).match(path) is expected


@pytest.mark.parametrize(
    ("glob", "expected"),
    [
        ("lib/api/flag.py", "lib/api/flag.py"),
        ("lib/models/cohort/**", "lib/models/cohort"),
        ("apps/*/backend/**", "apps"),
        ("lib/!(jobs/**)/**", "lib"),
        ("lib/a+b/**", "lib"),
        ("**/tox.ini", ""),
        (".github/actions/", ".github/actions"),
    ],
)
def test_anchor_stops_at_the_first_special_segment(glob: str, expected: str) -> None:
    assert anchor(glob) == expected


@pytest.mark.parametrize(
    ("glob", "expected"),
    [
        ("tools/{a,b}/**", ["tools/a/**", "tools/b/**"]),
        ("{a,{a,b}}/x", ["a/x", "b/x"]),
        (OVER_BUDGET_NESTED_GLOB, [OVER_BUDGET_NESTED_GLOB]),
        (OVER_BUDGET_DUPLICATE_GLOB, [OVER_BUDGET_DUPLICATE_GLOB]),
    ],
)
def test_braces_expand_within_a_budget(glob: str, expected: list[str]) -> None:
    assert sorted(Braces(glob).expand()) == sorted(expected)


@pytest.mark.parametrize(
    ("glob", "reason"),
    [("lib/{a,b}.py", "do not expand braces"), ("lib/@(a|b).py", "have no extglob groups"), ("lib/**/*.py", None)],
)
def test_github_glob_says_what_it_cannot_read(glob: str, reason: str | None) -> None:
    unsupported = GithubGlob(glob).unsupported()
    assert (unsupported is None) if reason is None else (reason in (unsupported or ""))


@pytest.mark.parametrize(
    ("paths", "paths_ignore", "path", "expected"),
    [
        (["a/**", "!a/b/**", "a/b/keep/**"], None, "a/b/keep/x.rs", True),
        (["a/**", "!a/b/**", "a/b/keep/**"], None, "a/b/other.rs", False),
        (None, ["docs/**"], "docs/x.md", False),
        (None, ["docs/**"], "src/x.rs", True),
        (["src/**"], ["src/**/*.md"], "src/a.md", False),
    ],
    ids=["later-positive-adds-back", "negation-removes", "ignored", "not-ignored", "ignore-after-paths"],
)
def test_trigger_paths_apply_in_order(
    paths: list[str] | None, paths_ignore: list[str] | None, path: str, expected: bool
) -> None:
    assert TriggerPaths(paths, paths_ignore).fires(path) is expected


@pytest.mark.parametrize(
    ("entries", "path", "change_type", "expected"),
    [
        (["a/{b,c}/**"], "a/c/x.rs", "modified", True),
        (["a/**", "!a/b/**", "a/b/keep/**"], "a/b/keep/x.rs", "modified", False),
        ([{"deleted": "**"}], "a/x.rs", "modified", False),
        ([{"deleted": "**"}], "a/x.rs", "deleted", True),
        ([{"added|modified": ["src/**"]}], "src/x.rs", "added", True),
        ([["a/**"], "b/**"], "a/x.rs", "modified", True),
    ],
    ids=[
        "braces-expand",
        "exclude-vetoes-wherever-it-stands",
        "change-type-skips-a-modify",
        "change-type-matches-a-delete",
        "change-type-list",
        "yaml-alias-nests-a-list",
    ],
)
def test_filter_output_fires(entries: list[Any], path: str, change_type: str, expected: bool) -> None:
    assert FilterOutput(entries, VETO).fires(path, change_type) is expected


@pytest.mark.parametrize(
    ("data", "path", "expected"),
    [
        ({True: {"pull_request": {"paths": ["lib/**"]}}}, "lib/x.py", True),
        ({True: {"pull_request": {"paths": ["lib/**"]}}}, "docs/x.md", False),
        ({"on": "pull_request_target"}, "docs/x.md", True),
        ({"on": ["push", "pull_request"]}, "docs/x.md", True),
        ({"on": {"push": {"paths": ["lib/**"]}}}, "lib/x.py", False),
        ({"on": {"pull_request": None, "pull_request_target": {"paths": ["x/**"]}}}, "y.py", True),
        ({"on": {"pull_request": {"paths-ignore": ["docs/**"]}}}, "docs/x.md", False),
    ],
    ids=[
        "yaml-1.1-true-key",
        "path-outside",
        "event-name",
        "event-list",
        "push-only",
        "any-pull-request-event",
        "paths-ignore",
    ],
)
def test_workflow_reader_says_whether_a_pull_request_starts_the_workflow(
    data: dict[Any, Any], path: str, expected: bool
) -> None:
    assert WorkflowReader("ci.yml", data, json.loads).pull_request_starts(path) is expected


def test_workflow_reader_reads_filter_steps_in_parallel_groups_and_block_strings() -> None:
    jobs = {
        "changes": {
            "steps": [
                {
                    "parallel": [
                        {
                            "uses": "./.github/actions/paths-filter",
                            "id": "first",
                            "with": {"filters": '{"a": ["a/**"]}'},
                        }
                    ]
                },
                {"uses": "dorny/paths-filter@v3", "with": {"filters": {"b": ["b/**"], "a": ["c/**"]}}},
                {"uses": "dorny/paths-filter@v3", "with": {"filters": ".github/filters.yml"}},
                {
                    "uses": "dorny/paths-filter@v3",
                    "with": {"filters": {"e": ["e/**"]}, "predicate-quantifier": "every"},
                },
                {"uses": "actions/checkout@v4", "with": {"filters": {"x": ["x/**"]}}},
            ]
        }
    }
    reader = WorkflowReader(
        ".github/workflows/ci.yml",
        {"on": {"pull_request": {"paths": ["a/**", "!a/x/**"]}}, "jobs": jobs},
        json.loads,
        VETO,
    )
    assert [step.quantifier for step in reader.filter_steps()] == [VETO, SOME, EVERY]
    assert [(gate.location, gate.gate.positive_globs()) for gate in reader.gates()] == [
        ("on.pull_request.paths", ["a/**"]),
        ("job 'changes' step id 'first' filter 'a'", ["a/**"]),
        ("job 'changes' step[1] filter 'b'", ["b/**"]),
        ("job 'changes' step[1] filter 'a'", ["c/**"]),
        ("job 'changes' step[3] filter 'e'", ["e/**"]),
    ]
    outputs = reader.job_filters("changes")
    assert outputs is not None and outputs["a"].positive_globs() == ["c/**"]
    assert [(glob.location, glob.glob, glob.trigger) for glob in reader.path_globs()][:2] == [
        ("on.pull_request.paths", "a/**", True),
        ("on.pull_request.paths", "!a/x/**", True),
    ]


@pytest.mark.parametrize(
    ("directory", "expected"),
    [("a", ["a/b/c.py", "a/x.py"]), ("a/b", ["a/b/c.py"]), ("a-b", ["a-b/y.py"]), ("z", [])],
)
def test_tracked_paths_list_files_under_a_directory_only(directory: str, expected: list[str]) -> None:
    tracked = TrackedPaths(["a/x.py", "a/b/c.py", "a-b/y.py", "a0.py", "a.py"])
    assert tracked.files_under(directory) == expected
    assert "a/b" in tracked and "a/b/c" not in tracked


DEAD_TRACKED = TrackedPaths(["live/a.py", "rust/Dockerfile"])


@pytest.mark.parametrize(
    ("glob", "base", "dead"),
    [
        ("gone/file.py", "", ["gone/file.py"]),
        ("gone/**", "", ["gone"]),
        ("live/**/*.py", "", []),
        ("**/tox.ini", "", []),
        ("!gone/**", "", []),
        ("${{ inputs.path }}/**", "", []),
        ("{live,gone}/**", "", ["gone"]),
        ("{live,rust}/{a.py,Dockerfile}", "", []),
        ("{live,gone}/{a.py,x}", "", ["gone/a.py", "live/x"]),
        ("../live/**", "rust", []),
        ("../gone/**", "rust", ["gone"]),
        ("Dockerfile", "rust", []),
        ("../../x/**", "rust", ["../../x/**"]),
    ],
    ids=[
        "dead-file",
        "dead-directory",
        "live-directory-with-wildcard",
        "pure-name-watch-glob",
        "negation-not-checked",
        "expression-not-checked",
        "dead-brace-option",
        "brace-matrix-with-a-live-pick-per-option",
        "brace-options-with-no-live-pick",
        "parent-relative",
        "parent-relative-dead",
        "base-relative",
        "leaves-the-repo",
    ],
)
def test_dead_globs_report_anchors_that_are_gone(glob: str, base: str, dead: list[str]) -> None:
    findings = DeadGlobs(DEAD_TRACKED).findings([PathGlob("ci.yml", "x", glob, base=base)])
    assert [finding.anchor for finding in findings if isinstance(finding, DeadGlob)] == dead


@pytest.mark.parametrize(
    ("glob", "trigger", "expected"),
    [
        ("live/{a,b}.py", True, ["do not expand braces"]),
        ("live/@(a|b).py", True, ["have no extglob groups"]),
        ("live/**/*.py", True, []),
        ("live/{a,b}.py", False, ["anchors on live/b.py"]),
    ],
    ids=["trigger-braces", "trigger-extglob", "trigger-github-syntax", "filter-braces-expand"],
)
def test_dead_globs_report_trigger_globs_github_cannot_read(glob: str, trigger: bool, expected: list[str]) -> None:
    findings = DeadGlobs(DEAD_TRACKED).findings([PathGlob("ci.yml", "x", glob, trigger=trigger)] * 2)
    messages = [
        finding.reason if isinstance(finding, UnreadableGlob) else f"anchors on {finding.anchor}"
        for finding in findings
    ]
    assert len(messages) == len(expected), messages
    for message, fragment in zip(messages, expected):
        assert fragment in message


COVER_TRACKED = [
    "lib/api/team.py",
    "lib/README.md",
    "apps/alpha/backend/api.py",
    "apps/desktop/main.py",
    "apps/alpha/prompts/judge.md",
    "bin/tool.sh",
]
COVER_GLOBS = ["lib/**", "apps/**/*.py", "!apps/desktop/**", "!**/*.md"]
COVER_OUTPUT = ["lib/**", "apps/**/*.py", "!apps/desktop/**", "!**/*.md"]


@pytest.mark.parametrize(
    ("output", "globs", "missed", "proven"),
    [
        (COVER_OUTPUT, COVER_GLOBS, [], 2),
        ([*COVER_OUTPUT, "bin/**"], COVER_GLOBS, [], 2),
        (["{lib,apps}/**", "!apps/desktop/**"], COVER_GLOBS, [], 2),
        (["lib/**/"], ["lib/*/"], [("lib/README.md", ("added", "modified", "deleted"))], 0),
        (["lib/**", "!**/*.md"], COVER_GLOBS, [("apps/alpha/backend/api.py", ("added", "modified", "deleted"))], 1),
        (
            [*COVER_OUTPUT, "!**/api.py"],
            COVER_GLOBS,
            [("apps/alpha/backend/api.py", ("added", "modified", "deleted"))],
            0,
        ),
        (
            [*COVER_OUTPUT, "!apps/@(alpha)/**"],
            COVER_GLOBS,
            [("apps/alpha/backend/api.py", ("added", "modified", "deleted"))],
            0,
        ),
        ([*COVER_OUTPUT, "!lib/[ab]*/**"], COVER_GLOBS, [("lib/api/team.py", ("added", "modified", "deleted"))], 0),
        (["lib/**", {"added|modified": "apps/**"}], COVER_GLOBS, [("apps/alpha/backend/api.py", ("deleted",))], 1),
        (COVER_OUTPUT, ["bin/run.py", *COVER_GLOBS], [("bin/run.py", ("added", "modified", "deleted"))], 2),
    ],
    ids=[
        "same-globs",
        "output-starts-more",
        "braces-expand-before-containment",
        "trailing-slash-include-matches-no-file",
        "dropped-include",
        "vetoing-exclude",
        "extglob-exclude-is-checked-per-file",
        "class-exclude-is-checked-per-file",
        "change-typed-include-misses-a-delete",
        "untracked-literal-is-checked",
    ],
)
def test_filter_coverage_finds_files_the_outputs_miss(
    output: list[Any], globs: list[str], missed: list[tuple[str, tuple[str, ...]]], proven: int
) -> None:
    coverage = FilterCoverage(COVER_TRACKED).check(globs, [FilterOutput(output, VETO)])
    assert [(file.file, file.change_types) for file in coverage.missed] == missed
    assert coverage.proven == proven


@pytest.mark.parametrize(
    ("output", "quantifier", "missed", "proven"),
    [
        (["lib/**", "!./lib/api/**"], VETO, ["lib/api/team.py"], 0),
        (["lib/**", "!lib/api/**"], SOME, [], 1),
        (["lib/**", "**/*.py"], EVERY, ["lib/README.md"], 0),
        (["lib/**", "!lib/*.py/**"], VETO, ["lib/x.py"], 0),
    ],
    ids=[
        "dot-slash-exclude-still-vetoes",
        "some-negation-only-adds",
        "every-narrows-per-file",
        "trailing-globstar-exclude-also-vetoes-its-directory",
    ],
)
def test_filter_coverage_reads_the_output_quantifier(
    output: list[str], quantifier: str, missed: list[str], proven: int
) -> None:
    globs = ["lib/**", "!lib/*.py/**"]
    coverage = FilterCoverage([*COVER_TRACKED, "lib/x.py"]).check(globs, [FilterOutput(output, quantifier)])
    assert [file.file for file in coverage.missed] == missed
    assert coverage.proven == proven


@pytest.mark.parametrize(
    ("entries", "quantifier", "path", "expected"),
    [
        (["src/**", "!src/x/**"], SOME, "docs/a.md", True),
        (["src/**", "!src/x/**"], VETO, "docs/a.md", False),
        (["src/**", "**/*.py"], EVERY, "src/readme.md", False),
        (["src/**", "**/*.py"], EVERY, "src/a.py", True),
        ([{"added": "!src/**"}], SOME, "docs/a.md", False),
    ],
    ids=["some-negation-adds", "veto-negation-removes", "every-needs-each-entry", "every-holds", "some-status-first"],
)
def test_filter_output_combines_entries_by_its_quantifier(
    entries: list[Any], quantifier: str, path: str, expected: bool
) -> None:
    assert FilterOutput(entries, quantifier).fires(path, "modified") is expected


@pytest.mark.parametrize(
    ("entries", "quantifier", "path", "expected"),
    [
        (["src/**", "src/**/*.rs"], EVERY, "src/a.py", False),
        (["src/**", "!src/x/**"], EVERY, "src/x/a.rs", True),
        (["src/**", "!src/x/**"], VETO, "src/x/a.rs", True),
        (["src/**", "!src/x/**"], SOME, "src/x/a.rs", False),
    ],
    ids=["every-failed-include", "every-negation", "veto-negation", "some-negation-never-removes"],
)
def test_filter_output_says_when_a_negation_removes_a_path(
    entries: list[str], quantifier: str, path: str, expected: bool
) -> None:
    assert FilterOutput(entries, quantifier).excluded(path) is expected


def test_filter_coverage_takes_any_of_several_outputs() -> None:
    outputs = [FilterOutput(["lib/**"], VETO), FilterOutput(["apps/**/prompts/**/*.md"], VETO)]
    coverage = FilterCoverage(COVER_TRACKED).check(["lib/**", "apps/**/prompts/**/*.md"], outputs)
    assert (coverage.missed, coverage.proven) == ((), 2)


CARGO = {
    "rust/Cargo.toml": '[workspace]\nmembers = ["app", "common/*"]\nexclude = ["common/skipped"]\n\n'
    '[workspace.dependencies]\nserde = "1"\nshared = { path = "common/shared" }\n',
    "rust/app/Cargo.toml": '[package]\nname = "app"\n\n[dependencies]\nserde = { workspace = true }\n'
    'direct = { path = "../common/direct" }\n\n[dev-dependencies]\nshared = { workspace = true }\n',
    "rust/common/direct/Cargo.toml": '[package]\nname = "direct"\n\n'
    "[target.'cfg(unix)'.dependencies]\ntransitive = { path = \"../transitive\" }\n",
    "rust/common/transitive/Cargo.toml": '[package]\nname = "transitive"\n',
    "rust/common/shared/Cargo.toml": '[package]\nname = "shared"\n',
    "rust/common/skipped/Cargo.toml": '[package]\nname = "skipped"\n',
    "rust/broken/Cargo.toml": "[package\n",
}
CARGO_TRACKED = TrackedPaths(
    [*CARGO, *(f"rust/{crate}/src/lib.rs" for crate in ("app", "common/direct", "common/transitive", "common/shared"))]
)


@pytest.mark.parametrize(
    ("gate", "missing"),
    [
        (TriggerPaths(["rust/app/**", "rust/common/**"]), []),
        (TriggerPaths(["rust/**"]), []),
        (FilterOutput(["rust/app/**", "rust/{common/transitive,common/shared}/**"], VETO), ["rust/common/direct"]),
        (
            TriggerPaths(["rust/app/**", "rust/common/{direct,transitive,shared}/**"]),
            ["rust/common/direct", "rust/common/shared", "rust/common/transitive"],
        ),
        (TriggerPaths(["rust/app/**", "rust/common/**", "!rust/common/shared/**", "rust/common/shared/**"]), []),
        (
            FilterOutput(["rust/app/**", {"deleted": "**"}], VETO),
            [
                "rust/common/direct for added|modified",
                "rust/common/shared for added|modified",
                "rust/common/transitive for added|modified",
            ],
        ),
        (
            TriggerPaths(["rust/app/**", "rust/common/direct/src/**", "rust/common/shared/**"]),
            ["rust/common/transitive"],
        ),
        (
            FilterOutput(["rust/app/**", "rust/common/direct/**", "rust/common/transitive/**"], VETO),
            ["rust/common/shared"],
        ),
        (FilterOutput(["rust/app/**", "rust/common/**/*.rs"], VETO), []),
        (TriggerPaths(["rust/app/**", "rust/common/**", "!rust/common/shared/**"]), ["excluded rust/common/shared"]),
        (FilterOutput(["rust/app/*.json"], VETO), []),
    ],
    ids=[
        "covered",
        "broader-glob-names-no-crate",
        "uncovered-direct-path-dependency",
        "trigger-braces-cover-nothing",
        "trigger-later-positive-adds-back",
        "deleted-anywhere-misses-edits",
        "uncovered-transitive-target-dependency",
        "uncovered-workspace-dev-dependency",
        "wildcard-glob-covers-dependency-files",
        "negation-excludes-dependency",
        "file-select-does-not-name-the-crate",
    ],
)
def test_crate_closure_finds_dependencies_a_gate_misses(gate: TriggerPaths | FilterOutput, missing: list[str]) -> None:
    gaps = CrateClosure(CargoManifests(CARGO).graph(), CARGO_TRACKED).gaps(gate)
    reported = []
    for gap in gaps:
        change_types = "" if len(gap.missing) == 3 else f" for {'|'.join(gap.missing)}"
        reported.append(("excluded " if gap.excluded else "") + gap.dependency + change_types)
    assert reported == missing


SHARED_DEPENDENCY = {
    "r/a/Cargo.toml": '[package]\nname = "a"\n[dependencies]\ns = { path = "../s" }\n',
    "r/b/Cargo.toml": '[package]\nname = "b"\n[dependencies]\ns = { path = "../s" }\n',
    "r/s/Cargo.toml": '[package]\nname = "s"\n',
}


@pytest.mark.parametrize(
    ("entries", "gaps"),
    [
        (["r/a/**", "r/b/**"], [("r/a", ("added", "modified", "deleted"))]),
        ([{"added": "r/a/**"}, {"modified": "r/b/**"}], [("r/a", ("added",)), ("r/b", ("modified",))]),
    ],
    ids=["shared-dependency-once", "once-per-set-of-change-types"],
)
def test_crate_closure_reports_a_shared_dependency_once_per_set_of_change_types(
    entries: list[Any], gaps: list[tuple[str, tuple[str, ...]]]
) -> None:
    tracked = TrackedPaths([*SHARED_DEPENDENCY, "r/s/src/lib.rs"])
    closure = CrateClosure(CargoManifests(SHARED_DEPENDENCY).graph(), tracked)
    assert [(gap.root, gap.missing) for gap in closure.gaps(FilterOutput(entries, VETO))] == gaps


def test_crate_closure_reads_a_crate_at_the_repo_root() -> None:
    manifests = {
        "Cargo.toml": '[package]\nname = "tool"\n[dependencies]\nlib = { path = "lib" }\n',
        "lib/Cargo.toml": '[package]\nname = "lib"\n',
    }
    tracked = TrackedPaths([*manifests, "src/main.rs", "lib/src/lib.rs"])
    gaps = CrateClosure(CargoManifests(manifests).graph(), tracked).gaps(TriggerPaths(["*.toml", "src/**"]))
    assert [(gap.root, gap.dependency) for gap in gaps] == [("", "lib")]


def test_cargo_workspace_members_include_path_dependencies_inside_the_workspace() -> None:
    manifests = {
        "w/Cargo.toml": '[workspace]\nmembers = ["app"]\nexclude = ["vendor"]\n',
        "w/app/Cargo.toml": '[package]\nname = "app"\n[dependencies]\n'
        'shared = { path = "../shared" }\nforked = { path = "../vendor/forked" }\nouter = { path = "../../outer" }\n',
        "w/shared/Cargo.toml": '[package]\nname = "shared"\n',
        "w/vendor/forked/Cargo.toml": '[package]\nname = "forked"\n',
        "outer/Cargo.toml": '[package]\nname = "outer"\n',
    }
    assert CargoManifests(manifests).members("w") == {"app": "w/app/Cargo.toml", "shared": "w/shared/Cargo.toml"}


def test_cargo_manifests_list_workspace_members_by_package_name() -> None:
    root = CARGO["rust/Cargo.toml"] + '\n[package]\nname = "root"\n'
    assert CargoManifests({**CARGO, "rust/Cargo.toml": root}).members("rust") == {
        "root": "rust/Cargo.toml",
        "app": "rust/app/Cargo.toml",
        "direct": "rust/common/direct/Cargo.toml",
        "shared": "rust/common/shared/Cargo.toml",
        "transitive": "rust/common/transitive/Cargo.toml",
    }


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "[[contract]]\nname = 'x'\n",
            ["has unknown top-level keys contract", "must hold at least one [[contracts]] table"],
        ),
        ("", ["must hold at least one [[contracts]] table"]),
        ("contracts = [\n", ["cannot be parsed"]),
        (
            "[[contracts]]\nname = 'cache'\nwhy = 'x'\nproducers = ['a']\ngate = ['b']\n",
            ["contract 'cache' has no 'gates'", "contract 'cache' has unknown keys gate"],
        ),
        (
            "[[contracts]]\nname = 'cache'\nwhy = ''\nproducers = []\ngates = ['b']\n",
            ["'why' must", "'producers' must"],
        ),
    ],
    ids=["misspelled-table", "empty-file", "bad-toml", "misspelled-key", "empty-values"],
)
def test_contract_registry_refuses_what_it_cannot_read(text: str, expected: list[str]) -> None:
    registry = ContractRegistry().read(text)
    assert registry.contracts == ()
    assert len(registry.problems) == len(expected), registry.problems
    for problem, fragment in zip(registry.problems, expected):
        assert fragment in problem


class DictResolver:
    def __init__(self, producers: dict[str, Producer]) -> None:
        self.producers = producers

    def resolve(self, reference: str) -> Producer:
        return self.producers.get(reference, Producer((), "resolves to no tracked file"))


class RuleKind:
    """A gate kind of the test's own, as a repo plugs one in: it starts for the files it lists."""

    description = "rules.toml"

    def __init__(self, starts: set[str]) -> None:
        self.starts = starts

    def claims(self, reference: str) -> bool:
        return reference == "rules.toml"

    def problems(self, reference: str, contract: Contract, files: list[str]) -> list[str]:
        if not contract.consumer_crates:
            raise GateError("needs consumer_crates")
        return [f"does not mark '{file}'" for file in files if file not in self.starts]


CONTRACT_WORKFLOWS = {
    ".github/workflows/rust.yml": workflow(
        ["pull_request"], {"changes": filter_job({"cache": ["apps/flags/**"], "narrow": ["apps/flags/cache.py"]})}
    ),
    ".github/workflows/flags.yml": workflow({"pull_request": {"paths": ["apps/**", "!apps/flags/writer.py"]}}),
    ".github/workflows/nightly.yml": workflow({"schedule": [{"cron": "0 0 * * *"}]}),
}
CONTRACT_PRODUCERS = {
    "apps.flags.cache": Producer(("apps/flags/cache.py",)),
    "apps.flags.writer": Producer(("apps/flags/writer.py",)),
    "apps.flags.moved": Producer(("apps/flags/moved.py",), "has no module-level 'cache'"),
}


@pytest.mark.parametrize(
    ("contract", "expected"),
    [
        ({}, []),
        ({"producers": ("apps.flags.gone",)}, ["producer 'apps.flags.gone' resolves to no tracked file"]),
        ({"producers": ("apps.flags.moved",)}, ["producer 'apps.flags.moved' has no module-level 'cache'"]),
        (
            {"consumer_crates": ("app", "hypercache")},
            ["consumer crate 'hypercache' is no member of the rust/ workspace"],
        ),
        (
            {"producers": ("apps.flags.cache", "apps.flags.writer")},
            ["gate '.github/workflows/flags.yml' does not start for 'apps/flags/writer.py'"],
        ),
        (
            {"producers": ("apps.flags.cache",), "gates": (".github/workflows/rust.yml#changes.cache", "rules.toml")},
            [],
        ),
        (
            {
                "producers": ("apps.flags.cache", "apps.flags.writer"),
                "gates": (".github/workflows/rust.yml#changes.narrow",),
            },
            ["gate '.github/workflows/rust.yml#changes.narrow' does not start for 'apps/flags/writer.py'"],
        ),
        ({"consumer_crates": (), "gates": ("rules.toml",)}, ["gate 'rules.toml' needs consumer_crates"]),
        (
            {
                "gates": (
                    ".github/workflows/gone.yml",
                    ".github/workflows/rust.yml#build.cache",
                    ".github/workflows/rust.yml#changes.frontend",
                    ".github/workflows/rust.yml#changes",
                    ".github/workflows/rust.yml#",
                    ".github/workflows/nightly.yml",
                    "Makefile",
                )
            },
            [
                "gate '.github/workflows/gone.yml' names no workflow file",
                "names job 'build', which the workflow does not have",
                "names filter 'frontend', which no inline paths-filter step of job 'changes' has",
                "must name a paths-filter output as '<workflow>#<job>.<output>'",
                "must name a paths-filter output as '<workflow>#<job>.<output>'",
                "gate '.github/workflows/nightly.yml' has no pull_request trigger",
                "gate 'Makefile' is none of: a workflow under .github/workflows, rules.toml",
            ],
        ),
    ],
    ids=[
        "resolves",
        "producer-gone",
        "producer-symbol-moved",
        "crate-is-no-member",
        "trigger-negation-misses-a-producer",
        "filter-output-and-plugged-kind",
        "filter-output-misses-a-producer",
        "plugged-kind-refuses-a-reference",
        "bad-gate-references",
    ],
)
def test_contract_checker_reports_gates_that_no_longer_start(contract: dict[str, Any], expected: list[str]) -> None:
    fields = {
        "name": "cache",
        "why": "a service reads it",
        "producers": ("apps.flags.cache",),
        "consumer_crates": ("app",),
        "gates": (".github/workflows/rust.yml#changes.cache", ".github/workflows/flags.yml"),
        **contract,
    }
    kinds = [WorkflowGateKind(CONTRACT_WORKFLOWS), RuleKind({"apps/flags/cache.py"})]
    checker = ContractChecker(DictResolver(CONTRACT_PRODUCERS), kinds, {"app": "rust/app/Cargo.toml"}, "rust")
    problems = checker.check(Contract(**fields)).problems
    assert len(problems) == len(expected), problems
    for problem, fragment in zip(problems, expected):
        assert problem.startswith("contract 'cache': ") and fragment in problem, problems


def test_contract_checker_names_the_files_whose_change_it_must_see() -> None:
    contract = Contract("cache", "x", ("apps.flags.cache", "apps.flags.writer"), ("app",), ())
    checker = ContractChecker(DictResolver(CONTRACT_PRODUCERS), [], {"app": "rust/app/Cargo.toml"}, "rust")
    assert checker.check(contract).files == ("apps/flags/cache.py", "apps/flags/writer.py", "rust/app/Cargo.toml")
