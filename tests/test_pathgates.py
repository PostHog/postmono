import json
from typing import Any

import pytest

from postmono.inputs import InputError
from postmono.pathgates import (
    DORNY,
    EVERY,
    SOME,
    VETO,
    ActionReader,
    Braces,
    CargoManifests,
    CrateClosure,
    DeadGlob,
    DeadGlobs,
    ExpressionError,
    FilterAction,
    FilterCoverage,
    FilterOutput,
    GateSources,
    GateSyntax,
    GithubGlob,
    OutputExpression,
    PathGlob,
    PicomatchGlob,
    RustGlob,
    TrackedPaths,
    TriggerPaths,
    UnreadableGlob,
    WorkflowReader,
    anchor,
)

# The inner group hides a 300-way outer group from any count taken before expanding it.
OVER_BUDGET_NESTED_GLOB = "{{x,y}," + ",".join(f"c{i}" for i in range(300)) + "}"
# Every group repeats one option, so the distinct results stay at one while the work doubles per group.
OVER_BUDGET_DUPLICATE_GLOB = "{a,a}" * 20


# A filters block string is YAML; these tests write it as JSON, which is YAML too.
SYNTAX = GateSyntax(json.loads)
# A copy of the action that vetoes, run side by side in `parallel` groups, with a filters file input of its own.
COPY = FilterAction("./.github/actions/paths-filter", VETO, (("shared-filters", "filters"),))
FILTER_FILES = {
    "ci/filters.json": {"filters": {"shared": ["lib/**"]}},
    "ci/dorny.json": {"from_file": ["docs/**"]},
}
COPY_SYNTAX = GateSyntax(json.loads, FILTER_FILES.get, (COPY, DORNY), ("parallel",))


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
        ("src/[id]/**", "src/[id]/page.ts", True),
        ("src/[id]/**", "src/d/page.ts", True),
        ("src/[a-c]/**", "src/[a-c]/page.ts", False),
        ("src/\\[id\\]/**", "src/i/page.ts", False),
        ("!lib/**", "lib/x.py", False),
        ("./lib/*.py", "lib/x.py", True),
        ("src/*/**", "src/foo.py", False),
        ("src/*/**", "src/a/foo.py", True),
        ("src/a*/**", "src/ab", False),
        ("src/?/**", "src/a", True),
        ("src/@(a|**)/x", "src/a/b/x", False),
        ("src/@(a|**)/x", "src/b/x", True),
        ("src/{app}/**", "src/app/main.py", False),
        ("src/{app}/**", "src/{app}/main.py", True),
    ],
)
def test_picomatch_glob(glob: str, path: str, expected: bool) -> None:
    assert PicomatchGlob(glob).match(path) is expected


def test_a_glob_without_a_regex_is_an_input_error() -> None:
    with pytest.raises(InputError, match=r"cannot read the glob 'src/\[z-a\]/\*\*'"):
        PicomatchGlob("src/[z-a]/**").match("src/a/b")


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
    ("data", "expected"),
    [
        ({True: {"pull_request": {"paths": ["lib/**"]}}}, ["pull_request"]),
        ({"on": "pull_request_target"}, ["pull_request_target"]),
        ({"on": ["push", "pull_request"]}, ["push", "pull_request"]),
        ({"on": {"push": {"paths": ["lib/**"]}, "schedule": None}}, ["push", "schedule"]),
        ({"jobs": {}}, []),
    ],
    ids=["yaml-1.1-true-key", "event-name", "event-list", "event-table", "no-trigger"],
)
def test_workflow_reader_reads_every_spelling_of_the_triggers(data: dict[Any, Any], expected: list[str]) -> None:
    assert list(WorkflowReader("ci.yml", data, SYNTAX).events()) == expected


def test_workflow_reader_reads_filter_steps_in_step_lists_and_block_strings() -> None:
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
                {"uses": "dorny/paths-filter@v3", "with": {"filters": "${{ inputs.filters }}"}},
                {
                    "uses": "dorny/paths-filter@v3",
                    "with": {"filters": {"e": ["e/**"]}, "predicate-quantifier": "every"},
                },
                {"uses": "actions/checkout@v4", "with": {"filters": {"x": ["x/**"]}}},
                {"uses": "./.github/actions/paths-filter-v2", "with": {"filters": {"y": ["y/**"]}}},
            ]
        }
    }
    reader = WorkflowReader(
        ".github/workflows/ci.yml", {"on": {"pull_request": {"paths": ["a/**", "!a/x/**"]}}, "jobs": jobs}, COPY_SYNTAX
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
    ("with_", "refusal"),
    [
        ({"filters": {"a": ["a/**"]}, "predicate-quantifier": "evrey"}, "predicate-quantifier 'evrey'"),
        ({"filters": {"a": ["a/**"]}, "predicate-quantifier": "Every"}, "predicate-quantifier 'Every'"),
        ({"filters": {"a": ["a/**", 123]}}, "the entry 123"),
        ({"filters": {"a": None}}, "the entry None"),
        ({"filters": {"a": [{"added": ["a/**", 1]}]}}, "maps 'added' to 1"),
    ],
    ids=["misspelled-quantifier", "capitalized-quantifier", "number-entry", "empty-output", "number-glob"],
)
def test_workflow_reader_refuses_a_filter_step_the_action_fails(with_: dict[str, Any], refusal: str) -> None:
    jobs = {"changes": {"steps": [{"uses": "dorny/paths-filter@v3", "with": with_}]}}
    with pytest.raises(InputError, match=f"ci.yml job 'changes' step\\[0\\]: .*{refusal}"):
        WorkflowReader("ci.yml", {"jobs": jobs}, SYNTAX).filter_steps()


def test_workflow_reader_parses_each_filters_block_once() -> None:
    parsed: list[str] = []

    def load_yaml(text: str) -> object:
        parsed.append(text)
        return json.loads(text)

    jobs = {
        name: {"steps": [{"uses": "dorny/paths-filter@v3", "with": {"filters": f'{{"{name}": ["{name}/**"]}}'}}]}
        for name in ("a", "b")
    }
    reader = WorkflowReader("ci.yml", {"jobs": jobs}, GateSyntax(load_yaml))
    for _ in range(3):
        assert reader.job_filters("a") is not None and reader.job_filters("b") is not None
    assert len(parsed) == 2


def test_without_step_lists_a_parallel_group_is_one_step_of_no_action() -> None:
    steps = [{"parallel": [{"uses": "dorny/paths-filter@v3", "with": {"filters": {"a": ["a/**"]}}}]}]
    action = {"runs": {"steps": steps}}
    assert ActionReader("a/action.yml", action, SYNTAX).gates() == []
    assert len(ActionReader("a/action.yml", action, COPY_SYNTAX).gates()) == 1


def test_gate_sources_read_each_filters_file_once_at_the_file() -> None:
    copy_step = {
        "uses": "./.github/actions/paths-filter",
        "with": {"shared-filters": "./ci/filters.json", "filters": '{"own": ["src/**"], "shared": ["own/**"]}'},
    }
    # The action toolkit trims an input, so a block string with one line names a file.
    dorny_step = {"uses": "dorny/paths-filter@v3", "with": {"filters": "ci/dorny.json\n"}}
    gone_step = {"uses": "dorny/paths-filter@v3", "with": {"filters": "ci/gone.json"}}
    workflows = {
        f".github/workflows/{name}.yml": {"on": "pull_request", "jobs": {"changes": {"steps": [copy_step, dorny_step]}}}
        for name in ("one", "two")
    }
    # A step that reads the same file with another quantifier starts for other paths, so it is a gate of its own.
    every_step = {
        "uses": "dorny/paths-filter@v3",
        "with": {"filters": "ci/dorny.json", "predicate-quantifier": "every"},
    }
    action = {"runs": {"steps": [copy_step, gone_step, every_step]}}
    sources = GateSources(workflows, {".github/actions/x/action.yml": action}, COPY_SYNTAX)
    located = [(gate.source, gate.location) for gate in sources.gates() if gate.source.startswith("ci/")]
    assert located == [
        ("ci/filters.json", "filters 'shared'"),
        ("ci/dorny.json", "filter 'from_file'"),
        ("ci/dorny.json", "filter 'from_file'"),
    ]
    assert [gate.gate.quantifier for gate in sources.gates() if gate.source == "ci/dorny.json"] == [SOME, EVERY]
    outputs = sources.workflows[".github/workflows/one.yml"].job_filters("changes")
    assert outputs is not None
    assert outputs["shared"].positive_globs() == ["own/**"] and outputs["from_file"].quantifier == SOME
    references = {(glob.source, glob.location, glob.glob) for glob in sources.file_references()}
    assert (".github/actions/x/action.yml", "step[1] input 'filters'", "ci/gone.json") in references
    file_globs = {(glob.source, glob.location, glob.glob) for glob in sources.path_globs()}
    assert ("ci/filters.json", "filters 'shared'", "lib/**") in file_globs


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
        (["{lib/**,x}/team.py", "apps/**"], ["lib/team.py"], [("lib/team.py", ("added", "modified", "deleted"))], 0),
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
        "globstar-inside-braces-is-checked-per-file",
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


def test_filter_coverage_reads_a_class_that_starts_with_a_bracket_as_the_policy_does() -> None:
    coverage = FilterCoverage(["src/a.py"]).check(["src/[]a].py"], [FilterOutput(["src/**", "!src/a.py"], VETO)])
    assert ([file.file for file in coverage.missed], coverage.proven) == (["src/a.py"], 0)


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


def test_crate_closure_reads_a_dependency_on_the_crate_at_the_repo_root() -> None:
    manifests = {
        "Cargo.toml": '[package]\nname = "root"\n',
        "tools/cli/Cargo.toml": '[package]\nname = "cli"\n[dependencies]\nroot = { path = "../.." }\n',
    }
    tracked = TrackedPaths([*manifests, "src/lib.rs", "tools/cli/src/main.rs"])
    closure = CrateClosure(CargoManifests(manifests).graph(), tracked)
    assert [gap.root for gap in closure.gaps(TriggerPaths(["tools/cli/**", "src/**"]))] == []
    assert closure.gaps(TriggerPaths(["**"])) == []
    # The cli's own files lie under the root, but they belong to the cli, so they do not cover the root crate.
    assert [(gap.root, gap.dependency) for gap in closure.gaps(TriggerPaths(["tools/cli/**"]))] == [("tools/cli", "")]


def test_crate_closure_keeps_the_leading_dot_of_a_crate_directory() -> None:
    manifests = {
        "app/Cargo.toml": '[package]\nname = "app"\n[dependencies]\ndep = { path = "../.crates/dep" }\n',
        ".crates/dep/Cargo.toml": '[package]\nname = "dep"\n',
        ".crates/dep/inner/Cargo.toml": '[package]\nname = "inner"\n',
    }
    tracked = TrackedPaths([*manifests, "app/src/main.rs", ".crates/dep/src/lib.rs", ".crates/dep/inner/src/lib.rs"])
    closure = CrateClosure(CargoManifests(manifests).graph(), tracked)
    # The nested crate's files are its own, so a gate that starts only for them misses edits to the outer crate.
    gaps = closure.gaps(TriggerPaths(["app/**", ".crates/dep/inner/**"]))
    assert [(gap.root, gap.dependency) for gap in gaps] == [("app", ".crates/dep")]


def test_crate_closure_follows_the_workspace_a_package_names() -> None:
    manifests = {
        "ws/Cargo.toml": '[workspace]\nmembers = []\n[workspace.dependencies]\nlib = { path = "lib" }\n',
        "ws/lib/Cargo.toml": '[package]\nname = "lib"\n',
        "apps/tool/Cargo.toml": '[package]\nname = "tool"\nworkspace = "../../ws"\n[dependencies]\n'
        "lib = { workspace = true }\n",
    }
    tracked = TrackedPaths([*manifests, "ws/lib/src/lib.rs", "apps/tool/src/main.rs"])
    gaps = CrateClosure(CargoManifests(manifests).graph(), tracked).gaps(TriggerPaths(["apps/tool/**"]))
    assert [(gap.root, gap.dependency) for gap in gaps] == [("apps/tool", "ws/lib")]


def test_cargo_manifests_name_the_ones_that_do_not_parse() -> None:
    assert CargoManifests(CARGO).unreadable == ["rust/broken/Cargo.toml"]


def test_crate_closure_reads_a_crate_at_the_repo_root() -> None:
    manifests = {
        "Cargo.toml": '[package]\nname = "tool"\n[dependencies]\nlib = { path = "lib" }\n',
        "lib/Cargo.toml": '[package]\nname = "lib"\n',
    }
    tracked = TrackedPaths([*manifests, "src/main.rs", "lib/src/lib.rs"])
    gaps = CrateClosure(CargoManifests(manifests).graph(), tracked).gaps(TriggerPaths(["*.toml", "src/**"]))
    assert [(gap.root, gap.dependency) for gap in gaps] == [("", "lib")]


REAL_OUTPUT = (
    "${{ contains(github.event.pull_request.labels.*.name, 'run-ci') && 'true' || "
    "((steps.filter.outputs.backend || 'true') == 'true' || steps.filter.outputs.prompts == 'true') "
    "&& 'true' || 'false' }}"
)


@pytest.mark.parametrize(
    ("expression", "outputs"),
    [
        (REAL_OUTPUT, ["backend", "prompts"]),
        (
            "${{ steps.filter.outputs.backend == 'true' || 'true' == steps.filter.outputs.prompts }}",
            ["backend", "prompts"],
        ),
        ("${{ steps.filter.outputs.schema }}", ["schema"]),
        ("${{ steps.filter.outputs.migrations || 'true' }}", ["migrations"]),
        ("${{ github.event_name == 'push' || steps.filter.outputs.a == 'true' || steps.filter.outputs.a }}", ["a"]),
    ],
    ids=["label-and-wrapper", "comparisons", "bare-output", "defaulted-output", "boolean-term"],
)
def test_output_expression_reads_the_filter_outputs_that_make_it_true(expression: str, outputs: list[str]) -> None:
    found = OutputExpression(expression).step_outputs()
    assert [(item.step, item.output) for item in found] == [("filter", output) for output in outputs]


@pytest.mark.parametrize(
    ("old", "new", "refusal"),
    [
        (" || steps.filter.outputs.prompts", " && steps.filter.outputs.prompts", "need not be true"),
        ("|| steps.filter.outputs.prompts == 'true'", "|| !(steps.filter.outputs.prompts == 'true')", "need not"),
        ("steps.filter.outputs.prompts == 'true'", "steps.filter.outputs.prompts != 'false'", "need not be true"),
        ("&& 'true' || 'false' }}", "&& 'true' || 'false' && github.event_name == 'push' }}", "a conjunction"),
        ("contains(", "'false' || contains(", "is read only when"),
        ("contains(", "inputs.force || contains(", "is no comparison"),
        ("contains(", "steps.filter.outputs.x || contains(", "is read only when"),
        ("&& 'true' || 'false' }}", "&& 'true' || 'true' }}", "always true"),
        ("${{ ", "${{ steps.filter.outputs.a == 'true' && steps.filter.outputs.b == 'true' && 'true' || ", "several"),
        (" }}", " }} ${{ 'x' }}", "is not one"),
    ],
    ids=[
        "conjunction",
        "negation",
        "unknown-comparison",
        "unknown-shape",
        "literal-first",
        "non-boolean-term",
        "bare-output-first",
        "always-true",
        "conjunction-of-outputs",
        "two-expressions",
    ],
)
def test_output_expression_refuses_what_could_start_less(old: str, new: str, refusal: str) -> None:
    expression = REAL_OUTPUT.replace(old, new, 1)
    assert expression != REAL_OUTPUT
    with pytest.raises(ExpressionError, match=refusal):
        OutputExpression(expression).step_outputs()


def test_filter_coverage_checks_a_globstar_in_nested_braces_per_file() -> None:
    # picomatch reads `src/{**,{a,b}}/x` as needing a directory between `src` and `x`, so it misses `src/x`.
    coverage = FilterCoverage(["src/x"]).check(["src/**/x"], [FilterOutput(["src/{**,{a,b}}/x"], VETO)])
    assert ([file.file for file in coverage.missed], coverage.proven) == (["src/x"], 0)
