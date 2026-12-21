import json
import textwrap
import subprocess
from pathlib import Path
from typing import Any

import pytest

from postmono.cli import EXIT_NO_PLAN, Cli
from postmono.config import ConfigError
from postmono.globs import GlobSet
from postmono.pathgates import (
    DORNY,
    SOME,
    VETO,
    FilterAction,
    FilterOutput,
    GateSources,
    GateSyntax,
    PathGate,
    SparseSuggestion,
    TrackedPaths,
    TriggerPaths,
)
from postmono.pathgates.checks import Finding, GateChecks, GateInputs
from postmono.pathgates.command import EXIT_FINDINGS, RepoFiles
from postmono.pathgates.settings import CHECKS, DEFAULT_WORKFLOWS, FILTER_COVERAGE, GateSettings, GateSettingsReader
from postmono.pathgates.sparse import NonConeSet, SparseCheckout, SparseCoverage, SparseEntry, SparsePattern
from tests.helpers import git

LABELS = ["[admit] paths", "[units] glob"]


def settings(gates: dict[str, Any]) -> GateSettings:
    read = GateSettingsReader(LABELS).read({"gates": gates})
    assert read is not None
    return read


def test_settings_default_to_every_check_over_the_github_and_depot_files_and_dorny() -> None:
    read = settings({})
    assert read.checks == CHECKS
    assert read.workflows.patterns == DEFAULT_WORKFLOWS
    assert read.workflows.match(".github/workflows/ci.yml") and read.actions.match(".github/actions/a/b/action.yml")
    assert read.workflows.match(".depot/workflows/ci.yml") and read.actions.match(".depot/actions/a/action.yaml")
    assert read.step_lists == ("parallel", "sequential") and settings({"step_lists": []}).step_lists == ()
    assert read.filter_actions == (DORNY,) and read.coverage == ()
    assert GateSettingsReader(LABELS).read({}) is None


def test_settings_keep_the_repo_filter_actions_first_and_add_dorny_once() -> None:
    copy = {"uses": "./ci/paths-filter", "quantifier": "veto", "filter_files": {"shared": "filters"}}
    read = settings({"filters": [copy], "checks": ["filter_coverage", "dead_globs"]})
    assert read.filter_actions == (FilterAction("./ci/paths-filter", VETO, (("shared", "filters"),)), DORNY)
    assert read.checks == ("dead_globs", "filter_coverage")
    every = settings({"filters": [{"uses": "dorny/paths-filter", "quantifier": "every"}]})
    assert [action.quantifier for action in every.filter_actions] == ["every"]


COVERAGE_ROW = {"workflow": "ci.yml", "job": "changes", "outputs": ["backend"], "covers": ["[admit] paths"]}
SPARSE_ROW = {"workflow": "ci.yml", "job": "build", "filter_job": "changes", "outputs": ["backend"]}


@pytest.mark.parametrize(
    ("gates", "error"),
    [
        ({"check": ["dead_globs"]}, "[gates] has unknown keys check"),
        ({"checks": ["contracts"]}, "[gates] checks names contracts"),
        ({"checks": ["dead_globs"], "blocking": ["filter_coverage"]}, "blocking names filter_coverage, which"),
        ({"workflows": ["../ci/*.yml"]}, "no relative path inside the repo"),
        ({"step_lists": "parallel"}, "step_lists must be a list"),
        ({"filters": [{"quantifier": "veto"}]}, "needs uses"),
        ({"filters": [{"uses": "x", "quantifier": "any"}]}, "quantifier must be one of"),
        ({"filters": [{"uses": "x", "filter_files": {"policy": 1}}]}, "filter_files must map"),
        ({"globs": [{"file": "rules.toml"}]}, "keys names no key"),
        ({"globs": [{"file": "/rules.toml", "keys": ["a"]}]}, "file must be a relative path"),
        ({"coverage": [{**COVERAGE_ROW, "covers": ["[admit] path"]}]}, "covers '[admit] path', which the policy"),
        ({"coverage": [{**COVERAGE_ROW, "covers": []}]}, "names neither covers nor paths"),
        ({"coverage": [{**COVERAGE_ROW, "outputs": []}]}, "names no output in outputs or job_outputs"),
        ({"coverage": [{**COVERAGE_ROW, "output": ["x"]}]}, "has unknown keys output"),
        ({"sparse": [{"workflow": "ci.yml", "job": "build"}]}, "names no gate; set outputs, job_outputs or trigger"),
        ({"sparse": [{**SPARSE_ROW, "outputs": [], "trigger": True}]}, "names filter_job, but no output of it"),
        ({"sparse": [{**SPARSE_ROW, "trigger": "yes"}]}, "trigger must be true or false"),
        ({"sparse": [{**SPARSE_ROW, "tooling": ["../x/**"]}]}, "names '../x/**', which is no relative path"),
        ({"sparse": [{**SPARSE_ROW, "tools": ["x"]}]}, "[[gates.sparse]] 0 has unknown keys tools"),
        ({"sparse": [SPARSE_ROW, {**SPARSE_ROW, "outputs": ["docs"]}]}, "1 names job 'build' of ci.yml again"),
    ],
    ids=[
        "misspelled-key",
        "unknown-check",
        "blocking-check-that-does-not-run",
        "workflow-glob-leaves-the-repo",
        "step-lists-not-a-list",
        "filter-without-uses",
        "unknown-quantifier",
        "filter-file-key-not-a-string",
        "glob-file-without-keys",
        "glob-file-absolute",
        "covers-an-unknown-list",
        "coverage-checks-nothing",
        "coverage-without-outputs",
        "coverage-misspelled-key",
        "sparse-without-gate",
        "sparse-filter-job-without-output",
        "sparse-trigger-not-a-boolean",
        "sparse-tooling-leaves-the-repo",
        "sparse-misspelled-key",
        "sparse-job-twice",
    ],
)
def test_settings_refuse_what_they_cannot_honor(gates: dict[str, Any], error: str) -> None:
    with pytest.raises(ConfigError, match=None) as raised:
        GateSettingsReader(LABELS).read({"gates": gates})
    assert error in str(raised.value)


CI = ".github/workflows/ci.yml"
COPY = "./.github/actions/paths-filter"
TRACKED = [
    CI,
    "ci/shared.json",
    "rules.toml",
    "lib/api.py",
    "lib/README.md",
    "apps/alpha/main.py",
    "crates/app/Cargo.toml",
    "crates/app/src/main.rs",
    "crates/dep/Cargo.toml",
    "crates/dep/src/lib.rs",
]
MANIFESTS = {
    "crates/app/Cargo.toml": '[package]\nname = "app"\n[dependencies]\ndep = { path = "../dep" }\n',
    "crates/dep/Cargo.toml": '[package]\nname = "dep"\n',
}
WORKFLOW = {
    True: {"pull_request": {"paths": ["lib/**", "gone/**", "docs/{a,b}.md"]}},
    "jobs": {
        "changes": {
            "steps": [
                {
                    "parallel": [
                        {
                            "uses": COPY,
                            "id": "filter",
                            "with": {
                                "shared": "ci/shared.json",
                                "filters": '{"backend": ["lib/**", "!lib/api.py"], "rust": ["crates/app/**"]}',
                            },
                        }
                    ]
                }
            ]
        }
    },
}
FILES: dict[str, object] = {"ci/shared.json": {"filters": {"docs": ["docs/**"]}}}
RULES = {"path-rule": [{"globs": ["../lib/**"]}, {"globs": ["../moved/**", "*.md"]}]}
POLICY_GLOBS = (("[admit] paths", ("lib/**", "apps/**", "!**/*.md")), ("[units] glob", ("apps/*", "old/*")))
GATES = {
    "workflows": [".github/workflows/*.yml"],
    "step_lists": ["parallel"],
    "filters": [{"uses": COPY, "quantifier": "veto", "filter_files": {"shared": "filters"}}],
    "globs": [{"file": "rules.toml", "keys": ["path-rule.globs", "rule.paths"], "base": "ci"}],
    "coverage": [{**COVERAGE_ROW, "workflow": CI, "outputs": ["backend", "docs"]}],
}


def gate_inputs(gates: dict[str, Any] = GATES, workflow: object = WORKFLOW) -> GateInputs:
    read = settings(gates)
    syntax = read.syntax(json.loads, FILES.get)
    return GateInputs(
        settings=read,
        tracked=TrackedPaths(TRACKED),
        sources=GateSources({CI: workflow}, {}, syntax),
        policy_source="postmono.toml",
        policy_globs=POLICY_GLOBS,
        glob_files={"rules.toml": RULES},
        manifests=MANIFESTS,
    )


def test_gate_checks_report_each_finding_where_it_is_written() -> None:
    found = [(finding.check, finding.source, finding.location) for finding in GateChecks(gate_inputs()).findings()]
    assert found == [
        ("dead_globs", CI, "on.pull_request.paths"),
        ("dead_globs", CI, "on.pull_request.paths"),
        ("dead_globs", "ci/shared.json", "filters 'docs'"),
        ("dead_globs", "postmono.toml", "[units] glob"),
        ("dead_globs", "rules.toml", "path-rule[1].globs[0]"),
        ("dead_globs", "rules.toml", "rule.paths"),
        ("crate_closure", CI, "job 'changes' step id 'filter' filter 'rust'"),
        ("filter_coverage", CI, "job 'changes' outputs backend, docs"),
        ("filter_coverage", CI, "job 'changes' outputs backend, docs"),
    ]
    messages = [finding.message for finding in GateChecks(gate_inputs()).findings()]
    assert "'gone/**' anchors on 'gone'" in messages[0]
    assert "do not expand braces" in messages[1]
    assert "'old/*' anchors on 'old'" in messages[3]
    assert "'../moved/**' anchors on 'moved'" in messages[4]
    assert "holds no glob" in messages[5]
    assert "covers crates/app but not its dependency crates/dep" in messages[6]
    assert messages[7].startswith("lib/api.py is admitted by [admit] paths 'lib/**'")
    assert messages[8].startswith("apps/alpha/main.py is admitted by [admit] paths 'apps/**'")


def test_dead_globs_need_a_filters_file_to_be_a_file() -> None:
    step = {"uses": "dorny/paths-filter@v3", "with": {"filters": "lib"}}
    workflow = {"on": "pull_request", "jobs": {"changes": {"steps": [step]}}}
    findings = GateChecks(gate_inputs({"checks": ["dead_globs"]}, workflow)).findings()
    assert [(finding.location, finding.message) for finding in findings if finding.source == CI] == [
        (
            "job 'changes' step[0] input 'filters'",
            "names the filters file 'lib', which is no tracked file; point it at the file, or drop it",
        )
    ]


def test_gate_checks_run_only_the_checks_turned_on() -> None:
    inputs = gate_inputs({**GATES, "checks": ["crate_closure"]})
    assert {finding.check for finding in GateChecks(inputs).findings()} == {"crate_closure"}


@pytest.mark.parametrize(
    ("row", "problem"),
    [
        ({"workflow": ".github/workflows/gone.yml"}, "names no workflow that [gates] workflows reads"),
        ({"job": "build"}, "names job 'build', which has no paths-filter step"),
        (
            {"outputs": ["backend", "frontend"]},
            "names output 'frontend', which no paths-filter step of job 'changes' has",
        ),
    ],
    ids=["workflow-gone", "job-without-filter", "output-gone"],
)
def test_filter_coverage_reports_a_rule_that_names_no_output(row: dict[str, Any], problem: str) -> None:
    gates = {**GATES, "checks": ["filter_coverage"], "coverage": [{**GATES["coverage"][0], **row}]}
    findings = GateChecks(gate_inputs(gates)).findings()
    assert [finding.message for finding in findings] == [problem]


def workflow_with_output(expression: str) -> dict[Any, Any]:
    changes = {**WORKFLOW["jobs"]["changes"], "outputs": {"run": expression}}
    return {**WORKFLOW, "jobs": {"changes": changes}}


def test_filter_coverage_reads_a_job_output_as_the_filter_outputs_it_reads() -> None:
    gates = {**GATES, "checks": ["filter_coverage"]}
    by_outputs = [finding.message for finding in GateChecks(gate_inputs(gates)).findings()]
    row = {**COVERAGE_ROW, "workflow": CI, "outputs": [], "job_outputs": ["run"]}
    expression = (
        "${{ contains(github.event.pull_request.labels.*.name, 'run-all') && 'true' || "
        "((steps.filter.outputs.backend || 'true') == 'true' || steps.filter.outputs.docs == 'true') "
        "&& 'true' || 'false' }}"
    )
    findings = GateChecks(gate_inputs({**gates, "coverage": [row]}, workflow_with_output(expression))).findings()
    assert [finding.message for finding in findings] == by_outputs
    assert {finding.location for finding in findings} == {"job 'changes' job outputs run"}


@pytest.mark.parametrize(
    ("expression", "problem"),
    [
        (None, "names job output 'run', which is no output of job 'changes'"),
        (
            "${{ steps.filter.outputs.backend == 'true' && steps.filter.outputs.docs == 'true' }}",
            "names job output 'run', which has \"steps.filter.outputs.backend == 'true' && steps.filter.outputs.docs "
            "== 'true'\", which is a conjunction that can end the expression with a value other than 'true'",
        ),
        (
            "${{ steps.build.outputs.backend == 'true' }}",
            "names job output 'run', which reads step 'build', which is no paths-filter step of job 'changes'",
        ),
        (
            "${{ steps.filter.outputs.frontend == 'true' }}",
            "names job output 'run', which reads output 'frontend', which step 'filter' does not have",
        ),
    ],
    ids=["no-such-output", "unreadable", "not-a-filter-step", "no-such-filter-output"],
)
def test_filter_coverage_reports_a_job_output_it_cannot_read(expression: str | None, problem: str) -> None:
    row = {**COVERAGE_ROW, "workflow": CI, "outputs": [], "job_outputs": ["run"]}
    gates = {**GATES, "checks": ["filter_coverage"], "coverage": [row]}
    workflow = WORKFLOW if expression is None else workflow_with_output(expression)
    assert [finding.message for finding in GateChecks(gate_inputs(gates, workflow)).findings()] == [problem]


def test_filter_coverage_takes_globs_listed_in_the_rule() -> None:
    row = {**COVERAGE_ROW, "workflow": CI, "covers": [], "paths": ["rules.toml", "lib/**"]}
    findings = GateChecks(gate_inputs({**GATES, "checks": ["filter_coverage"], "coverage": [row]})).findings()
    assert [finding.message.split(" is admitted")[0] for finding in findings] == ["rules.toml", "lib/api.py"]


def test_with_no_step_lists_the_filter_step_is_not_read() -> None:
    findings = GateChecks(gate_inputs({**GATES, "step_lists": [], "checks": ["filter_coverage"]})).findings()
    assert [finding.message for finding in findings] == ["names job 'changes', which has no paths-filter step"]


def test_a_finding_reads_as_one_line_and_as_json() -> None:
    finding = Finding(FILTER_COVERAGE, CI, "job 'x'", "message")
    assert finding.line() == f"{CI}: job 'x': message"
    assert finding.as_dict() == {"check": FILTER_COVERAGE, "source": CI, "location": "job 'x'", "message": "message"}


def test_gate_syntax_refuses_an_unknown_quantifier() -> None:
    with pytest.raises(ValueError, match="unknown quantifier"):
        GateSyntax(json.loads, actions=(FilterAction("x", "all"),))


# The command line, on a small repo on disk.

POLICY = """
[admit]
paths = ["lib/**", "crates/**"]

[units]
glob = "apps/*"

[[stages]]
name = "review"
"""

REPO_FILES = {
    ".github/workflows/ci.yml": """
        on:
          pull_request:
            paths: ["lib/**", "crates/app/**"]
        jobs:
          changes:
            runs-on: ubuntu-latest
            steps:
              - uses: ./.github/actions/paths-filter
                id: filter
                with:
                  shared: ci/shared.yml
                  filters: |
                    backend:
                      - 'lib/**'
                      - 'crates/**'
                      - '!crates/dep/**'
    """,
    ".github/actions/paths-filter/action.yml": "runs:\n  using: node20\n  main: index.js\n",
    "ci/shared.yml": "filters:\n  docs:\n    - 'docs/**'\n",
    "lib/api.py": "",
    "apps/alpha/main.py": "",
    "crates/app/Cargo.toml": MANIFESTS["crates/app/Cargo.toml"],
    "crates/app/src/main.rs": "",
    "crates/dep/Cargo.toml": MANIFESTS["crates/dep/Cargo.toml"],
    "crates/dep/src/lib.rs": "",
}
REPO_GATES = """
[gates]
filters = [{ uses = "./.github/actions/paths-filter", quantifier = "veto", filter_files = { shared = "filters" } }]

[[gates.coverage]]
workflow = ".github/workflows/ci.yml"
job = "changes"
outputs = ["backend"]
covers = ["[admit] paths"]
"""


def gates_repo(root: Path, gates: str = REPO_GATES, files: dict[str, str] = REPO_FILES) -> Path:
    for path, text in {**files, "postmono.toml": POLICY + gates}.items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(textwrap.dedent(text))
    git(root, "init", "-q")
    git(root, "add", ".")
    return root


def run_gates(root: Path, *args: str) -> int:
    return Cli().run(["gates", "--root", str(root), *args])


def moved_to(ci_dir: str, text: str) -> str:
    """The text with each `.github/` path under `ci_dir` instead."""
    return text.replace(".github/", f"{ci_dir}/")


# GitHub Actions reads its workflows and local actions from .github, Depot CI from .depot, both in the same syntax.
@pytest.mark.parametrize("ci_dir", [".github", ".depot"], ids=["github-actions", "depot-ci"])
def test_gates_prints_each_finding_and_fails(tmp_path: Path, capsys: pytest.CaptureFixture[str], ci_dir: str) -> None:
    files = {moved_to(ci_dir, path): moved_to(ci_dir, text) for path, text in REPO_FILES.items()}
    assert run_gates(gates_repo(tmp_path, gates=moved_to(ci_dir, REPO_GATES), files=files)) == EXIT_FINDINGS
    lines = capsys.readouterr().out.splitlines()
    assert lines == [
        moved_to(ci_dir, line)
        for line in [
            "ci/shared.yml: filters 'docs': 'docs/**' anchors on 'docs', which is no tracked path; repoint it to where "
            "the code moved, or delete it",
            ".github/workflows/ci.yml: on.pull_request.paths: covers crates/app but not its dependency crates/dep "
            "(crates/app -> crates/dep via Cargo.toml); add 'crates/dep/**' or a broader glob",
            ".github/workflows/ci.yml: job 'changes' outputs backend: crates/dep/Cargo.toml is admitted by [admit] paths "
            "'crates/**', but no output starts for added|modified|deleted changes to it; add it to an output, or widen "
            "a glob there",
            ".github/workflows/ci.yml: job 'changes' outputs backend: crates/dep/src/lib.rs is admitted by [admit] paths "
            "'crates/**', but no output starts for added|modified|deleted changes to it; add it to an output, or widen "
            "a glob there",
            "postmono gates: 4 findings (dead_globs 1, crate_closure 1, filter_coverage 2)",
        ]
    ]


def test_gates_writes_json_and_a_warn_only_run_passes(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert run_gates(gates_repo(tmp_path), "--json", "--warn-only") == 0
    report = json.loads(capsys.readouterr().out)
    assert report["checks"] == list(CHECKS) and report["warn_only"] is True
    assert [finding["check"] for finding in report["findings"]] == [
        "dead_globs",
        "crate_closure",
        "filter_coverage",
        "filter_coverage",
    ]
    assert set(report["findings"][0]) == {"check", "source", "location", "message"}


@pytest.mark.parametrize(
    ("settings", "code", "summary"),
    [
        ('blocking = ["filter_coverage"]', EXIT_FINDINGS, "dead_globs, crate_closure only warn"),
        (
            'checks = ["dead_globs", "crate_closure"]\nblocking = ["crate_closure"]',
            EXIT_FINDINGS,
            "(dead_globs 1, crate_closure 1); dead_globs only warn",
        ),
        (
            'checks = ["dead_globs", "crate_closure"]\nblocking = []',
            0,
            "dead_globs, crate_closure only warn, so the exit code is 0",
        ),
    ],
    ids=["coverage-blocks", "closure-blocks", "nothing-blocks"],
)
def test_gates_fails_only_on_the_blocking_checks(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], settings: str, code: int, summary: str
) -> None:
    gates = REPO_GATES.replace("[gates]\n", f"[gates]\n{settings}\n")
    assert run_gates(gates_repo(tmp_path, gates=gates)) == code
    assert summary in capsys.readouterr().out.splitlines()[-1]
    assert run_gates(tmp_path, "--warn-only", "--json") == 0
    assert json.loads(capsys.readouterr().out)["blocking"] == []


def test_gates_passes_when_only_warning_checks_find_something(tmp_path: Path) -> None:
    gates = REPO_GATES.replace(
        "[gates]\n", '[gates]\nchecks = ["dead_globs", "filter_coverage"]\nblocking = ["filter_coverage"]\n'
    )
    gates = gates.replace('covers = ["[admit] paths"]', 'paths = ["lib/**"]')
    assert run_gates(gates_repo(tmp_path, gates=gates)) == 0


def test_gates_passes_on_a_repo_whose_gates_hold(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    files = {**REPO_FILES, "docs/index.md": ""}
    files[".github/workflows/ci.yml"] = files[".github/workflows/ci.yml"].replace("crates/app/**", "crates/**")
    files[".github/workflows/ci.yml"] = files[".github/workflows/ci.yml"].replace("- '!crates/dep/**'", "")
    assert run_gates(gates_repo(tmp_path, files=files)) == 0
    assert (
        capsys.readouterr().out
        == "postmono gates: no findings (dead_globs, crate_closure, filter_coverage, sparse_anchors, sparse_coverage)\n"
    )


DEPOT_WORKFLOW = """
    on: pull_request
    jobs:
      changes:
        outputs:
          backend: ${{ steps.filter.outputs.backend }}
        steps:
          - uses: ./.depot/actions/rust-changes
          - parallel:
              - run: echo lint
              - sequential:
                  - uses: actions/checkout@v4
                  - uses: dorny/paths-filter@v3
                    id: filter
                    with:
                      filters: |
                        backend:
                          - 'lib/**'
                          - 'crates/**'
"""
DEPOT_ACTION = """
    runs:
      using: composite
      steps:
        - parallel:
            - run: echo setup
              shell: bash
            - uses: dorny/paths-filter@v3
              with:
                filters: |
                  rust:
                    - 'crates/app/**'
                    - 'gone/**'
"""


def test_gates_reads_depot_ci_steps_and_composite_actions_by_default(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # The filter sits in a `sequential` group inside a `parallel` block, which a run without the default step lists
    # would not find, so the coverage rule would name a job with no paths-filter step.
    files = {
        **{path: text for path, text in REPO_FILES.items() if not path.startswith((".github/", "ci/"))},
        ".depot/workflows/ci.yml": DEPOT_WORKFLOW,
        ".depot/actions/rust-changes/action.yml": DEPOT_ACTION,
    }
    gates = '[gates]\n\n[[gates.coverage]]\nworkflow = ".depot/workflows/ci.yml"\njob = "changes"\n'
    gates += 'job_outputs = ["backend"]\ncovers = ["[admit] paths"]\n'
    assert run_gates(gates_repo(tmp_path, gates=gates, files=files)) == EXIT_FINDINGS
    assert capsys.readouterr().out.splitlines() == [
        ".depot/actions/rust-changes/action.yml: step[1] filter 'rust': 'gone/**' anchors on 'gone', which is no "
        "tracked path; repoint it to where the code moved, or delete it",
        ".depot/actions/rust-changes/action.yml: step[1] filter 'rust': covers crates/app but not its dependency "
        "crates/dep (crates/app -> crates/dep via Cargo.toml); add 'crates/dep/**' or a broader glob",
        "postmono gates: 2 findings (dead_globs 1, crate_closure 1)",
    ]


def test_gates_lists_the_files_it_reads(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    gates = REPO_GATES + '\n[[gates.globs]]\nfile = "lib/rules.toml"\nkeys = ["globs"]\n'
    assert run_gates(gates_repo(tmp_path, gates=gates), "--list-inputs") == 0
    assert capsys.readouterr().out.splitlines() == [
        "postmono.toml",
        ".github/workflows/*.yml",
        ".github/workflows/*.yaml",
        ".depot/workflows/*.yml",
        ".depot/workflows/*.yaml",
        ".github/actions/**/action.yml",
        ".github/actions/**/action.yaml",
        ".depot/actions/**/action.yml",
        ".depot/actions/**/action.yaml",
        "ci/shared.yml",
        "lib/rules.toml",
        "**/Cargo.toml",
    ]
    gates = gates.replace("[gates]\n", '[gates]\nchecks = ["dead_globs"]\n')
    assert run_gates(gates_repo(tmp_path / "dead", gates=gates), "--list-inputs", "--json") == 0
    assert "**/Cargo.toml" not in json.loads(capsys.readouterr().out)["inputs"]


def test_gates_reads_a_policy_that_adopts_only_the_gates(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    gates = REPO_GATES.replace('covers = ["[admit] paths"]', 'paths = ["lib/**", "crates/**"]')
    root = gates_repo(tmp_path, gates=gates)
    (root / "postmono.toml").write_text(gates)
    assert run_gates(root, "--json") == EXIT_FINDINGS
    assert len(json.loads(capsys.readouterr().out)["findings"]) == 4
    # The planner still needs its tables, so `check` refuses the same file.
    assert Cli().run(["check", "--root", str(root)]) == EXIT_NO_PLAN
    (root / "postmono.toml").write_text(gates + "\n[gatez]\n")
    assert run_gates(root) == EXIT_NO_PLAN
    assert "unknown keys gatez" in capsys.readouterr().err


RUST_PLAN = """
[plans.rust.admit]
paths = ["crates/**", "gone/**"]

[plans.rust.units]
glob = "crates/*"

[[plans.rust.stages]]
name = "review"
"""


def test_gates_reads_the_glob_lists_of_each_plan(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    gates = REPO_GATES.replace("[gates]\n", '[gates]\nchecks = ["dead_globs", "filter_coverage"]\n')
    gates = gates.replace('covers = ["[admit] paths"]', 'covers = ["[plans.rust] [admit] paths"]') + RUST_PLAN
    root = gates_repo(tmp_path, gates=gates)
    assert run_gates(root) == EXIT_FINDINGS
    lines = capsys.readouterr().out.splitlines()
    assert lines[1].startswith("postmono.toml: [plans.rust] [admit] paths: 'gone/**' anchors on 'gone'")
    assert "is admitted by [plans.rust] [admit] paths 'crates/**'" in lines[2]
    # A file of gates, plans and check settings alone has no main policy, and still checks the plans' globs.
    (root / "postmono.toml").write_text(gates + "\n[check]\nblocking = true\n")
    assert run_gates(root) == EXIT_FINDINGS
    assert "[plans.rust] [admit] paths: 'gone/**'" in capsys.readouterr().out


def test_gates_reads_a_built_model(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = gates_repo(tmp_path / "repo", gates='[gates]\nchecks = ["dead_globs"]\nworkflows = []\n')
    model = {
        "admit": {"paths": ["lib/**", "gone/**"]},
        "units": {"glob": ["apps/*"]},
        "stages": [{"name": "review"}],
        "gates": {"checks": ["dead_globs"], "workflows": []},
    }
    (tmp_path / "model.json").write_text(json.dumps(model))
    assert run_gates(root, "--model", str(tmp_path / "model.json")) == EXIT_FINDINGS
    first = capsys.readouterr().out.splitlines()[0]
    # The model is a build output, so a finding names the policy file it was built from.
    assert first.startswith("postmono.toml: [admit] paths: 'gone/**' anchors on 'gone'")


@pytest.mark.parametrize(
    ("gates", "error"),
    [
        ("", "has no [gates] table"),
        ('[gates]\nchecks = ["contracts"]\n', "[gates] checks names contracts"),
    ],
    ids=["no-table", "bad-table"],
)
def test_gates_and_check_refuse_a_policy_they_cannot_read(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], gates: str, error: str
) -> None:
    root = gates_repo(tmp_path, gates=gates)
    assert run_gates(root) == EXIT_NO_PLAN
    assert error in capsys.readouterr().err
    expected = 0 if not gates else EXIT_NO_PLAN
    assert Cli().run(["check", "--config", str(root / "postmono.toml")]) == expected


def test_gates_reads_yaml_as_ci_does_and_each_filters_file_once(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    workflow = """
        on:
          pull_request:
            paths: [no, lib/**]
        jobs:
          changes:
            steps:
              - uses: dorny/paths-filter@v3
                with:
                  filters: ci/shared.yml
              - uses: dorny/paths-filter@v3
                with:
                  filters: |
                    ci/shared.yml
    """
    files = {**REPO_FILES, ".github/workflows/ci.yml": workflow, "ci/shared.yml": "off: [lib/**, crates/**]\n"}
    coverage = '[[gates.coverage]]\nworkflow = ".github/workflows/ci.yml"\njob = "changes"\noutputs = ["off"]\n'
    coverage += 'covers = ["[admit] paths"]\n'
    root = gates_repo(tmp_path, gates='[gates]\nchecks = ["dead_globs", "filter_coverage"]\n' + coverage, files=files)
    read: list[str] = []
    parsed = RepoFiles.parsed

    def counted(self: RepoFiles, path: str) -> object:
        read.append(path)
        return parsed(self, path)

    monkeypatch.setattr(RepoFiles, "parsed", counted)
    assert run_gates(root) == EXIT_FINDINGS
    assert capsys.readouterr().out.splitlines() == [
        ".github/workflows/ci.yml: on.pull_request.paths: 'no' anchors on 'no', which is no tracked path; repoint it "
        "to where the code moved, or delete it",
        "postmono gates: 1 finding (dead_globs 1)",
    ]
    assert read.count("ci/shared.yml") == 1


def test_gates_refuses_a_filters_block_it_cannot_parse(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    files = dict(REPO_FILES)
    files[".github/workflows/ci.yml"] = files[".github/workflows/ci.yml"].replace("- 'lib/**'", "- ['lib/**'")
    assert run_gates(gates_repo(tmp_path, files=files)) == EXIT_NO_PLAN
    assert "cannot read the `filters` block that starts 'backend:'" in capsys.readouterr().err


def test_gates_refuses_a_cargo_manifest_it_cannot_parse(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = gates_repo(tmp_path, files={**REPO_FILES, "crates/dep/Cargo.toml": "[package\n"})
    assert run_gates(root) == EXIT_NO_PLAN
    assert "cannot parse crates/dep/Cargo.toml" in capsys.readouterr().err


SPARSE_TRACKED = [
    CI,
    ".github/actions/build/action.yml",
    "package.json",
    "proto/events.proto",
    "proto/README.md",
    "app/proto/events_pb2.py",
    "app/docs/guide.md",
    "lib/docs/api.md",
    "lib/main.py",
]


def sparse_findings(steps: list[object], checks: list[str], actions: dict[str, object] | None = None) -> list[Finding]:
    read = settings({"checks": checks, "step_lists": ["parallel"]})
    inputs = GateInputs(
        settings=read,
        tracked=TrackedPaths(SPARSE_TRACKED),
        sources=GateSources(
            {CI: {"on": "pull_request", "jobs": {"build": {"steps": steps}}}},
            actions or {},
            read.syntax(json.loads, FILES.get),
        ),
        policy_source="postmono.toml",
        policy_globs=(),
        glob_files={},
        manifests={},
    )
    return GateChecks(inputs).findings()


def checkout(sparse: object, **inputs: object) -> dict[str, object]:
    return {"uses": "actions/checkout@v6", "with": {"sparse-checkout": sparse, **inputs}}


def test_dead_globs_read_each_sparse_set_entry_as_git_anchors_it() -> None:
    # Cone mode, the action's default, reads each entry as a directory from the root. Without it an entry with a
    # leading or middle slash starts at the root, one without matches at any depth and so is never dead.
    steps = [
        # `.` in cone mode is the repo root.
        checkout("gone\nlib\n."),
        {
            "parallel": [
                checkout(
                    "/*\n!/*/\n/lib/\n/old/\nold.cfg\n!/gone/\n/${{ inputs.dir }}/",
                    **{"sparse-checkout-cone-mode": False},
                )
            ]
        },
        checkout("missing/", repository="example/tools"),
        checkout("/also-missing/", repository="${{ github.repository }}", **{"sparse-checkout-cone-mode": "false"}),
        # Git reads `+` as text and drops a `.` segment; the action turns cone mode on only for `true`.
        checkout(
            "/src/c++/gone\n/lib/docs/.\nnothere/",
            repository="${{github.repository}}",
            **{"sparse-checkout-cone-mode": "0"},
        ),
        # A tag may still hold a path HEAD lost, so that checkout is not read; the pull request head is.
        checkout("/tagged/", ref="v1"),
        checkout("/head-gone/", ref="${{github.event.pull_request.head.sha}}"),
    ]
    action = {
        "runs": {
            "using": "composite",
            "steps": [checkout(["lib/main.py", "lib/moved.py"], **{"sparse-checkout-cone-mode": False})],
        }
    }
    findings = sparse_findings(steps, ["dead_globs"], {".github/actions/build/action.yml": action})
    assert [(finding.source, finding.location, finding.message.split(",")[0]) for finding in findings] == [
        (CI, "job 'build' step[0] sparse-checkout", "'gone' anchors on 'gone'"),
        (CI, "job 'build' step[1] sparse-checkout", "'/old/' anchors on 'old'"),
        (CI, "job 'build' step[3] sparse-checkout", "'/also-missing/' anchors on 'also-missing'"),
        (CI, "job 'build' step[4] sparse-checkout", "'/src/c++/gone' anchors on 'src/c++/gone'"),
        (CI, "job 'build' step[6] sparse-checkout", "'/head-gone/' anchors on 'head-gone'"),
        (".github/actions/build/action.yml", "step[0] sparse-checkout", "'lib/moved.py' anchors on 'lib/moved.py'"),
    ]


def test_sparse_anchors_report_an_entry_that_checks_out_paths_below_the_root() -> None:
    no_cone = {"sparse-checkout-cone-mode": False}
    steps = [
        # `proto/` checks out app/proto/ as well. `package.json` matches the root file only, and `docs/` matches only
        # below the root, but a later negation takes lib/docs back out, which leaves app/docs.
        checkout("proto/\npackage.json\ndocs/\n!/lib/docs/", **no_cone),
        # A directory-only entry does not match a file of that name, and `**/` states every depth on purpose.
        checkout("main.py/\n**/proto/", **no_cone),
        # The negation takes app/proto out and the last entry puts the file back, so anchoring `proto/` changes nothing.
        checkout("proto/\n!/app/proto/\n/app/proto/events_pb2.py", **no_cone),
        # Cone mode reads every entry from the root.
        checkout("proto"),
    ]
    findings = sparse_findings(steps, ["sparse_anchors"])
    assert [finding.message for finding in findings] == [
        "'proto/' has no leading or middle slash, so git matches it at any depth and checks out a tracked path below "
        "the root, such as app/proto/events_pb2.py; write '/proto/' for the root only, or '**/proto/' for every depth",
        "'docs/' has no leading or middle slash, so git matches it at any depth and checks out a tracked path below "
        "the root, such as app/docs/guide.md; write '/docs/' for the root only, or '**/docs/' for every depth",
    ]
    assert {finding.location for finding in findings} == {"job 'build' step[0] sparse-checkout"}


GIT_TREE = [
    "top",
    "proto/events.proto",
    "app/proto/events_pb2.py",
    "app/x",
    "app/v2/file",
    "v1/file",
    "lib/docs/api.md",
    "lib/main.py",
    "lib/sub/main.py",
    "lib/日本.py",
    "app/z/file",
    "{foo,bar}/a",
]


@pytest.mark.parametrize(
    "sparse",
    [
        "/*\n!/*/\n/app/proto/",
        "proto/\n!/app/",
        "proto/\n!/app/proto/\n/app/proto/events_pb2.py",
        "v[[:digit:]]/",
        "[!]]",
        "/lib/*.py\n**/docs/",
        "*.md\n!/lib/",
        "/{foo,bar}/",
        "main.py/\n/lib/[!m]*",
        "/lib/**.py",
        "/lib/**/main.py",
        "[z-a]/\nv[[:nope:]]/\n/lib/",
        "*.py\n!/lib/*[!0-9]*.py",
        "/lib/日*",
    ],
)
def test_a_non_cone_set_checks_out_what_git_checks_out(tmp_path: Path, sparse: str) -> None:
    source = tmp_path / "source"
    for path in GIT_TREE:
        (source / path).parent.mkdir(parents=True, exist_ok=True)
        (source / path).write_text("")
    git(source.parent, "init", "-q", str(source))
    git(source, "add", "-A")
    git(source, "commit", "-qm", "tree")
    git(tmp_path, "clone", "-q", "--no-checkout", str(source), "clone")
    subprocess.run(
        ["git", "sparse-checkout", "set", "--no-cone", "--stdin"],
        cwd=tmp_path / "clone",
        input=sparse,
        text=True,
        check=True,
        capture_output=True,
    )
    git(tmp_path / "clone", "checkout", "-q")
    by_git = sorted(path for path in GIT_TREE if (tmp_path / "clone" / path).is_file())
    entries = [SparseEntry(CI, "step", line, cone=False) for line in sparse.splitlines()]
    sparse_set = NonConeSet([SparsePattern(entry) for entry in entries])
    assert sorted(path for path in GIT_TREE if sparse_set.checks_out(path)) == by_git


NO_CONE = {"sparse-checkout-cone-mode": False}
BUILD_SPARSE = "/lib/\n/proto/\n/.github/actions/\n/package.json"
# `every` makes the negation take lib/docs out, where the default `some` would add every other path.
CHANGES_JOB = {
    "outputs": {"run": "${{ steps.filter.outputs.backend == 'true' }}"},
    "steps": [
        {
            "uses": "dorny/paths-filter@v3",
            "id": "filter",
            "with": {"predicate-quantifier": "every", "filters": '{"backend": ["lib/**", "!lib/docs/**"]}'},
        }
    ],
}


def sparse_coverage_report(
    row: dict[str, Any], build: list[object] | None = None, on: object = None, actions: dict[str, object] | None = None
) -> list[Finding]:
    """The sparse_coverage findings for one `[[gates.sparse]]` row."""
    trigger = on if on is not None else {"pull_request": {"paths": ["proto/**", "package.json"]}}
    steps = build if build is not None else [checkout(BUILD_SPARSE, **NO_CONE), {"uses": "./.github/actions/build"}]
    workflow = {"on": trigger, "jobs": {"changes": CHANGES_JOB, "build": {"steps": steps}}}
    read = settings({"checks": ["sparse_coverage"], "sparse": [{**row, "workflow": CI}]})
    inputs = GateInputs(
        settings=read,
        tracked=TrackedPaths(SPARSE_TRACKED),
        sources=GateSources({CI: workflow}, actions or {}, read.syntax(json.loads, FILES.get)),
        policy_source="postmono.toml",
        policy_globs=(),
        glob_files={},
        manifests={},
    )
    return GateChecks(inputs).findings()


def sparse_coverage_findings(
    row: dict[str, Any], build: list[object] | None = None, on: object = None
) -> list[tuple[str, str]]:
    """The location and message of each sparse_coverage finding for one `[[gates.sparse]]` row."""
    return [(finding.location, finding.message) for finding in sparse_coverage_report(row, build, on)]


def test_sparse_coverage_reads_a_full_checkout_in_a_local_action_the_job_runs() -> None:
    build = [checkout("/lib/", **NO_CONE), {"uses": "./.github/actions/setup"}]
    setup = {"runs": {"using": "composite", "steps": [{"uses": "actions/checkout@v6"}]}}
    findings = sparse_coverage_report(SPARSE_ROW, build, actions={".github/actions/setup/action.yml": setup})
    assert [finding.line() for finding in findings] == [
        ".github/actions/setup/action.yml: step[0]: checks out every tracked file; give it a sparse set or drop the rule"
    ]


SPARSE_AT = "job 'build' step[0] sparse-checkout"
UNSTARTED_LIB = (
    SPARSE_AT,
    "'/lib/' checks out a tracked file that does not start the job, such as lib/docs/api.md; add it to the gate, or "
    "list it under tooling",
)
UNSTARTED_PROTO = (
    SPARSE_AT,
    "'/proto/' checks out 2 tracked files that do not start the job, such as proto/README.md; add them to the gate, "
    "or list them under tooling",
)
UNSTARTED_PACKAGE = (
    SPARSE_AT,
    "'/package.json' checks out a tracked file that does not start the job, such as package.json; add it to the "
    "gate, or list it under tooling",
)


def test_sparse_coverage_reports_each_entry_that_checks_out_files_that_do_not_start_the_job() -> None:
    tooling = {**SPARSE_ROW, "tooling": [".github/actions/**"]}
    assert sparse_coverage_findings(tooling) == [UNSTARTED_LIB, UNSTARTED_PROTO, UNSTARTED_PACKAGE]
    # Without tooling the local action the job runs needs a gate too.
    assert sparse_coverage_findings(SPARSE_ROW)[2] == (
        SPARSE_AT,
        "'/.github/actions/' checks out a tracked file that does not start the job, such as "
        ".github/actions/build/action.yml; add it to the gate, or list it under tooling",
    )
    # A job output reads as the filter outputs it reads.
    by_job_output = {**tooling, "outputs": [], "job_outputs": ["run"]}
    assert sparse_coverage_findings(by_job_output) == [UNSTARTED_LIB, UNSTARTED_PROTO, UNSTARTED_PACKAGE]
    # The workflow's own trigger starts the job for proto/ and package.json, and one gate that starts is enough.
    assert sparse_coverage_findings({**tooling, "trigger": True}) == [UNSTARTED_LIB]
    # A trigger without path lists starts for every path.
    assert sparse_coverage_findings({**tooling, "trigger": True}, on="pull_request") == []


def test_sparse_coverage_reads_the_union_of_the_jobs_sparse_sets() -> None:
    # The second set takes lib/docs out, but the first still checks it out, so the job reads it.
    build = [checkout("/lib/", **NO_CONE), checkout("/lib/\n!/lib/docs/\n/proto/", **NO_CONE)]
    assert sparse_coverage_findings(SPARSE_ROW, build) == [
        UNSTARTED_LIB,
        ("job 'build' step[1] sparse-checkout", UNSTARTED_PROTO[1]),
    ]


@pytest.mark.parametrize(
    ("row", "build", "on", "finding"),
    [
        (
            SPARSE_ROW,
            [checkout("/lib/", **NO_CONE), checkout("lib")],
            None,
            (
                "job 'build' step[1] sparse-checkout",
                "is in cone mode, which checks out every file at the root, so the job reads files that do not start "
                "it; set sparse-checkout-cone-mode: false to check the set",
            ),
        ),
        # A checkout of another repository reads none of this one, and one with a path still reads all of it.
        (
            SPARSE_ROW,
            [
                {"uses": "actions/checkout@v6", "with": {"repository": "example/tools"}},
                checkout("/lib/", **NO_CONE),
                {"uses": "actions/checkout@v6", "with": {"path": "other"}},
            ],
            None,
            ("job 'build' step[2]", "checks out every tracked file; give it a sparse set or drop the rule"),
        ),
        (
            SPARSE_ROW,
            [{"uses": "actions/checkout@v4"}],
            None,
            ("job 'build' step[0]", "checks out every tracked file; give it a sparse set or drop the rule"),
        ),
        # Without filter_job the outputs are those of the job itself.
        (
            {"job": "changes", "outputs": ["backend"]},
            None,
            None,
            (
                "job 'changes' sparse-checkout",
                "has no sparse checkout of this repository, so the rule checks nothing; drop the rule",
            ),
        ),
        (
            {**SPARSE_ROW, "job": "deploy"},
            None,
            None,
            ("job 'deploy' sparse-checkout", "names job 'deploy', which the workflow does not have"),
        ),
        (
            {**SPARSE_ROW, "filter_job": "build"},
            None,
            None,
            ("job 'build' sparse-checkout", "names job 'build', which has no paths-filter step"),
        ),
        (
            {**SPARSE_ROW, "outputs": ["frontend"]},
            None,
            None,
            ("job 'build' sparse-checkout", "names output 'frontend', which no paths-filter step of job 'changes' has"),
        ),
        (
            {**SPARSE_ROW, "trigger": True},
            None,
            "push",
            ("job 'build' sparse-checkout", "sets trigger, but the workflow does not run on pull_request"),
        ),
    ],
    ids=[
        "cone-mode",
        "full-checkout-to-a-path",
        "full-checkout",
        "no-sparse-checkout",
        "job-gone",
        "filter-job-without-filter",
        "output-gone",
        "no-trigger",
    ],
)
def test_sparse_coverage_reports_a_rule_it_cannot_check(
    row: dict[str, Any], build: list[object] | None, on: object, finding: tuple[str, str]
) -> None:
    assert sparse_coverage_findings(row, build, on) == [finding]


def test_sparse_coverage_reports_a_rule_that_names_no_workflow() -> None:
    inputs = gate_inputs({"checks": ["sparse_coverage"], "sparse": [{**SPARSE_ROW, "workflow": "gone.yml"}]})
    assert [finding.message for finding in GateChecks(inputs).findings()] == [
        "names no workflow that [gates] workflows reads"
    ]


@pytest.mark.parametrize(
    ("gates", "tooling", "actions", "lines"),
    [
        (
            [FilterOutput(["lib/**", "src/{a,b}/*.py", "pkg/[ab]/**", "!lib/docs/**"], VETO)],
            [".github/actions/**", "ci/[ab].sh", "!.github/actions/old/**"],
            [".github/actions/build", ".github/actions"],
            [
                "/lib/",
                "/src/a/*.py",
                "/src/b/*.py",
                "# check: picomatch reads 'pkg/[ab]/**' otherwise than git; its classes, groups and braces differ",
                "/pkg/[ab]/",
                "!/lib/docs/",
                "# check: the policy reads 'ci/[ab].sh' otherwise than git; its classes differ",
                "/ci/[ab].sh",
                "# check: the gate may start files that this removes",
                "!/.github/actions/old/**",
                "/.github/actions/build/**",
                # The job runs the action at .github/actions, so its entry keeps its last place, after the negation.
                "/.github/actions/**",
            ],
        ),
        (
            [FilterOutput(["lib/**", "!lib/x.py"], SOME), TriggerPaths(["docs/*.md?", "lib/**.py"], ["docs/old/**"])],
            [],
            [],
            [
                "/lib/",
                "# check: GitHub reads 'docs/*.md?' otherwise than git; its ?, + and [ and a ** inside a segment differ",
                "/docs/*.md?",
                "# check: GitHub reads 'lib/**.py' otherwise than git; its ?, + and [ and a ** inside a segment differ",
                "/lib/**.py",
                "# check: under the some quantifier this entry adds every other path",
                "!/lib/x.py",
                "# check: another gate of the job may start files that this removes",
                "!/docs/old/",
            ],
        ),
        (
            [TriggerPaths(["lib/**", "!lib/a/**", "lib/a/b/**", "!lib/c.py"], ["!docs/**", "lib/d/**"])],
            [],
            [],
            [
                "/lib/",
                "/lib/a/b/",
                "# check: a later glob in paths adds paths back",
                "!/lib/a/",
                "!/lib/c.py",
                "# check: a ! glob in paths-ignore adds paths back",
                "!/lib/d/",
            ],
        ),
        ([TriggerPaths([], ["docs/**"])], [], [], ["/*", "!/docs/"]),
        # A repeat after a negation adds files back, so it keeps its last place.
        (
            [TriggerPaths(["lib/**"])],
            ["tools/**", "!tools/old/**", "tools/**"],
            [],
            ["/lib/", "# check: the gate may start files that this removes", "!/tools/old/**", "/tools/**"],
        ),
        (
            [FilterOutput(["src/**", {"deleted": "!src/ignored/**"}], VETO)],
            [],
            [],
            [
                "/src/",
                "# check: this entry removes only deleted changes, and git removes the files for every change",
                "!/src/ignored/",
            ],
        ),
    ],
    ids=[
        "veto-output",
        "some-output-and-trigger",
        "trigger-order",
        "trigger-ignores-only",
        "tooling-repeat",
        "negation-by-change-type",
    ],
)
def test_sparse_suggestion_translates_what_git_reads_alike_and_marks_the_rest(
    gates: list[PathGate], tooling: list[str], actions: list[str], lines: list[str]
) -> None:
    assert SparseSuggestion(gates, tooling, actions).lines() == lines


SPARSE_WORKFLOW = """
    on: pull_request
    jobs:
      changes:
        steps:
          - uses: ./.github/actions/paths-filter
            id: filter
            with:
              filters: |
                backend:
                  - 'lib/**'
                  - 'crates/{app,dep}/src/**'
                  - '!crates/dep/src/skip.rs'
      build:
        needs: changes
        steps:
          - uses: actions/checkout@v6
            with:
              sparse-checkout-cone-mode: false
              sparse-checkout: |
                SPARSE
          - uses: ./.github/actions/setup
"""
SPARSE_FILES = {
    ".github/workflows/ci.yml": SPARSE_WORKFLOW,
    ".github/actions/paths-filter/action.yml": "runs:\n  using: node20\n  main: index.js\n",
    ".github/actions/setup/action.yml": "runs:\n  using: composite\n  steps: []\n",
    "pyproject.toml": "",
    "lib/api.py": "",
    "lib/sub/x.py": "",
    "apps/alpha/main.py": "",
    "crates/app/src/main.rs": "",
    "crates/dep/src/lib.rs": "",
    "crates/dep/src/skip.rs": "",
}
SPARSE_GATES = """
[gates]
checks = ["sparse_coverage"]
filters = [{ uses = "./.github/actions/paths-filter", quantifier = "veto" }]

[[gates.sparse]]
workflow = ".github/workflows/ci.yml"
job = "build"
filter_job = "changes"
outputs = ["backend"]
tooling = ["pyproject.toml", ".github/actions/setup/action.yml"]
"""


def test_gates_suggests_a_sparse_set_that_git_checks_out_as_the_gate_starts(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = gates_repo(tmp_path / "repo", gates=SPARSE_GATES, files=SPARSE_FILES)
    git(root, "commit", "-qm", "tree")
    assert run_gates(root, "--sparse", ".github/workflows/ci.yml:build", "--json") == 0
    suggested = json.loads(capsys.readouterr().out)
    # The gate's includes and negation, then the tooling and the local action the job runs.
    gate = ["/lib/", "/crates/app/src/", "/crates/dep/src/", "!/crates/dep/src/skip.rs"]
    assert suggested == {
        "workflow": ".github/workflows/ci.yml",
        "job": "build",
        "entries": [*gate, "/pyproject.toml", "/.github/actions/setup/action.yml", "/.github/actions/setup/**"],
    }
    git(tmp_path, "clone", "-q", "--no-checkout", str(root), "clone")
    subprocess.run(
        ["git", "sparse-checkout", "set", "--no-cone", "--stdin"],
        cwd=tmp_path / "clone",
        input="\n".join(suggested["entries"]),
        text=True,
        check=True,
        capture_output=True,
    )
    git(tmp_path / "clone", "checkout", "-q")
    tracked = git(root, "ls-files").splitlines()
    gate = FilterOutput(["lib/**", "crates/{app,dep}/src/**", "!crates/dep/src/skip.rs"], VETO)
    started = [path for path in tracked if gate.fires(path)]
    assert started and all((tmp_path / "clone" / path).is_file() for path in started)
    assert not (tmp_path / "clone" / "apps/alpha/main.py").exists()
    # The suggested set, written into the workflow, passes the check.
    workflow = SPARSE_WORKFLOW.replace("SPARSE", "\n                ".join(suggested["entries"]))
    (root / ".github/workflows/ci.yml").write_text(textwrap.dedent(workflow))
    assert run_gates(root) == 0
    capsys.readouterr()
    # A set of every path also checks out the CI files, apps/, the policy and the file the gate leaves out.
    (root / ".github/workflows/ci.yml").write_text(textwrap.dedent(SPARSE_WORKFLOW.replace("SPARSE", "/*")))
    assert run_gates(root) == EXIT_FINDINGS
    assert capsys.readouterr().out.splitlines()[0] == (
        ".github/workflows/ci.yml: job 'build' step[0] sparse-checkout: '/*' checks out 5 tracked files that do not "
        "start the job, such as .github/actions/paths-filter/action.yml; add them to the gate, or list them under "
        "tooling"
    )


@pytest.mark.parametrize(
    ("target", "error"),
    [
        (
            ".github/workflows/ci.yml:deploy",
            "has no [[gates.sparse]] rule for job 'deploy' of .github/workflows/ci.yml",
        ),
        ("build", "--sparse takes <workflow>:<job>"),
    ],
    ids=["no-rule", "no-workflow"],
)
def test_gates_suggests_a_sparse_set_only_for_a_job_with_a_rule(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], target: str, error: str
) -> None:
    root = gates_repo(tmp_path, gates=SPARSE_GATES, files=SPARSE_FILES)
    assert run_gates(root, "--sparse", target) == EXIT_NO_PLAN
    assert error in capsys.readouterr().err


@pytest.mark.parametrize(
    "sets",
    [
        # Each positive entry is anchored and starts with a literal directory, so only the files below them are walked.
        ["/lib/*.py\n!/lib/docs/\n/package.json\n/lib/s[u]b/", "/app/proto/\n/lib/docs/api.md", "/{foo,bar}/"],
        # An unanchored entry matches at any depth, so every file is walked.
        ["/app/proto/", "docs/\n!/app/"],
    ],
    ids=["below-prefixes", "whole-tree"],
)
def test_sparse_coverage_walks_only_the_files_below_a_positive_entry_and_finds_what_a_full_walk_finds(
    sets: list[str],
) -> None:
    tracked = TrackedPaths([*GIT_TREE, "package.json", "app/docs/guide.md", "lib/main.pyc"])
    checkouts = [
        SparseCheckout(
            CI,
            f"step[{index}]",
            tuple(SparseEntry(CI, f"step[{index}]", line, cone=False) for line in text.splitlines()),
            cone=False,
        )
        for index, text in enumerate(sets)
    ]
    gate = FilterOutput(["lib/main.py"], VETO)
    by_walk: dict[SparseEntry, list[str]] = {}
    non_cone = [NonConeSet([SparsePattern(entry) for entry in checkout.entries]) for checkout in checkouts]
    for path in tracked.files:
        decided = next(
            (found for found in (one.deciding(path) for one in non_cone) if found and not found.entry.negated), None
        )
        if decided is not None and not gate.fires(path):
            by_walk.setdefault(decided.entry, []).append(path)
    found = SparseCoverage(tracked).unstarted(checkouts, [gate], GlobSet([]))
    assert {(item.entry, item.count, item.example) for item in found} == {
        (entry, len(paths), paths[0]) for entry, paths in by_walk.items()
    }
    assert found


def git_checkout(tmp_path: Path, tree: list[str], sparse: list[str]) -> list[str]:
    """The files of `tree` that real git checks out with the non-cone sparse set `sparse`."""
    source = tmp_path / "source"
    for path in tree:
        (source / path).parent.mkdir(parents=True, exist_ok=True)
        (source / path).write_text("")
    git(source.parent, "init", "-q", str(source))
    git(source, "add", "-A")
    git(source, "commit", "-qm", "tree")
    git(tmp_path, "clone", "-q", "--no-checkout", str(source), "clone")
    subprocess.run(
        ["git", "sparse-checkout", "set", "--no-cone", "--stdin"],
        cwd=tmp_path / "clone",
        input="\n".join(sparse),
        text=True,
        check=True,
        capture_output=True,
    )
    git(tmp_path / "clone", "checkout", "-q")
    return sorted(path for path in tree if (tmp_path / "clone" / path).is_file())


@pytest.mark.parametrize(
    ("gate", "tooling", "actions", "checked_out"),
    [
        (
            TriggerPaths(["src/**", "!**/*.yml"]),
            [],
            [".github/actions/setup"],
            [".github/actions/setup/action.yml", "src/a.py"],
        ),
        (
            FilterOutput(["lib/**", "!lib/docs/**"], VETO),
            ["lib/docs/**"],
            [],
            ["lib/a.py", "lib/docs/a.yml", "lib/docs/guide.md"],
        ),
    ],
    ids=["trigger-negation-and-local-action", "veto-negation-and-tooling"],
)
def test_a_gate_negation_keeps_the_tooling_and_local_actions(
    tmp_path: Path, gate: PathGate, tooling: list[str], actions: list[str], checked_out: list[str]
) -> None:
    # src/b.yml is the one file the gate's negation keeps out, and other.txt is outside every entry.
    tree = [*checked_out, "src/b.yml", "other.txt"]
    assert git_checkout(tmp_path, tree, SparseSuggestion([gate], tooling, actions).lines()) == checked_out


def test_job_checkouts_follow_composite_actions_once_each() -> None:
    # The job checks the repo out under repo/, so it names an action there; one outside the checkout stays as written.
    steps = [
        checkout("/lib/", path="repo", **NO_CONE),
        {"uses": "./repo/.github/actions/a"},
        {"parallel": [{"uses": "./.github/actions/a"}]},
        {"uses": "./tools/outside"},
    ]
    workflow = {"on": "pull_request", "jobs": {"build": {"steps": steps}}}
    actions = {
        ".github/actions/a/action.yml": {
            "runs": {"using": "composite", "steps": [checkout("/x/", **NO_CONE), {"uses": "./.github/actions/b"}]}
        },
        # Each directory is read once, so an action that runs an earlier one ends the walk.
        ".github/actions/b/action.yaml": {
            "runs": {
                "using": "composite",
                "steps": [
                    {"uses": "./.github/actions/a"},
                    {"uses": "actions/checkout@v6"},
                    {"uses": "./.github/actions/c"},
                ],
            }
        },
    }
    sources = GateSources({CI: workflow}, actions, settings({}).syntax(json.loads, FILES.get))
    reads = sources.job_checkouts(CI, "build")
    assert reads.actions == (".github/actions/a", "tools/outside", ".github/actions/b", ".github/actions/c")
    assert [(checkout.source, checkout.location) for checkout in reads.sparse] == [
        (CI, "job 'build' step[0]"),
        (".github/actions/a/action.yml", "step[0]"),
    ]
    assert [(checkout.source, checkout.location) for checkout in reads.full] == [
        (".github/actions/b/action.yaml", "step[1]")
    ]


def test_a_negation_whose_last_segment_has_a_wildcard_removes_directories_in_git(tmp_path: Path) -> None:
    gate = TriggerPaths(["src/**", "!src/*"])
    assert gate.fires("src/sub/test.py")
    lines = SparseSuggestion([gate], [], []).lines()
    assert lines == [
        "/src/",
        "# check: git also matches directories with '*' and removes every file below them",
        "!/src/*",
    ]
    assert git_checkout(tmp_path, ["src/a.py", "src/sub/test.py"], lines) == []


def test_gate_settings_keep_blocking_in_its_place_for_positional_callers() -> None:
    read = settings({})
    fields = (read.checks, read.workflows, read.actions, read.step_lists, read.filter_actions, read.glob_files, ())
    assert GateSettings(*fields, ("dead_globs",)).blocking == ("dead_globs",)
