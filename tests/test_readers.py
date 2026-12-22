import os
import subprocess
from pathlib import Path
from textwrap import indent

import pytest

from postmono.globs import GlobSet
from postmono.readers import (
    NOT_ASSIGNED,
    CargoBuild,
    CargoManifests,
    LocalCrate,
    LockfileReach,
    LockfileSide,
    PackageInstalls,
    ProtocOutputs,
    PytestCommandLines,
    PytestConfigReader,
    PytestTargets,
    ReaderError,
    RepoSources,
    TestlessUnits,
    UnitTreeReader,
    WorkflowConsumers,
    WorkflowInputs,
    WorkflowInputsReader,
    WorkflowText,
    literal_assignment,
    lockfile_reach,
    parse_lockfile,
    unchanged_lockfile_reach,
    workspace_links,
)
from postmono.readers.cargo import CONFIG_GLOB

GIT_ENV = {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}


def git_repo(root: Path, files: dict[str, str], links: dict[str, str] | None = None) -> Path:
    for name, text in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text)
    for name, target in (links or {}).items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).symlink_to(target)
    subprocess.run(["git", "init", "-q"], cwd=root, check=True, env=GIT_ENV)
    subprocess.run(["git", "add", "."], cwd=root, check=True, env=GIT_ENV)
    return root


# --- Checkout and Python literals ---


def test_sources_list_tracked_files_and_symlinks_and_refuse_a_missing_file(tmp_path: Path) -> None:
    sources = RepoSources(git_repo(tmp_path, {"a/x.toml": "k = 1\n"}, links={"a/y": "x.toml"}))
    (tmp_path / "untracked.txt").write_text("")

    assert sources.tracked() == ["a/x.toml", "a/y"]
    assert sources.tracked_symlinks() == ["a/y"]
    assert sources.toml("a/x.toml") == {"k": 1}
    with pytest.raises(ReaderError, match="cannot read gone.txt"):
        sources.text("gone.txt")


def test_sources_refuse_a_checkout_git_cannot_list(tmp_path: Path) -> None:
    with pytest.raises(ReaderError, match="cannot list tracked files"):
        RepoSources(tmp_path / "missing").tracked()


def test_sources_refuse_a_tracked_name_that_is_no_utf8(tmp_path: Path) -> None:
    root = git_repo(tmp_path, {"a.txt": ""})
    blob = subprocess.run(
        ["git", "hash-object", "-w", "a.txt"], cwd=root, check=True, capture_output=True, text=True, env=GIT_ENV
    ).stdout.strip()
    # The index takes any bytes as a name, also ones no file system here would store.
    entry = f"100644,{blob},".encode() + b"caf\xe9.txt"
    subprocess.run([b"git", b"update-index", b"--add", b"--cacheinfo", entry], cwd=root, check=True, env=GIT_ENV)
    with pytest.raises(ReaderError, match="cannot list tracked files"):
        RepoSources(root).tracked()


def test_literal_assignment_reads_the_first_module_level_literal() -> None:
    text = "def f():\n    NAME = 1\nNAME = ('a', 'b')\nNAME = 2\n"
    assert literal_assignment(text, "NAME", "x.py") == ("a", "b")
    assert literal_assignment(text, "OTHER", "x.py") is NOT_ASSIGNED
    with pytest.raises(ReaderError, match="not a literal"):
        literal_assignment("NAME = compute()\n", "NAME", "x.py")


# --- pytest ---


def test_pytest_reader_resolves_plugins_on_pythonpath(tmp_path: Path) -> None:
    ini = "[pytest]\npythonpath = . common\naddopts = -p no:warnings -p boot_gc --reuse-db\n"
    root = git_repo(tmp_path, {"pytest.ini": ini, "common/boot_gc.py": "", "conftest.py": ""})
    config = PytestConfigReader(RepoSources(root)).read()
    assert config.plugin_files == ("common/boot_gc.py",)
    assert config.test_globs() == ["**/test_*.py", "**/*_test.py"]
    assert config.root_conftest == ("conftest.py",)
    assert config.addopts == "-p no:warnings -p boot_gc --reuse-db"


@pytest.mark.parametrize(
    "files",
    [
        {"pytest.ini": "[pytest]\naddopts = -p missing_plugin\n"},
        {"pytest.ini": "[tool:pytest]\n"},
        {
            "pytest.ini": "[pytest]\n",
            "evals/pytest.ini": "[pytest]\npython_files = eval_*.py\n",
            "evals/test_judge.py": "",
        },
    ],
    ids=["plugin-not-found", "no-pytest-section", "nested-python-files-over-root-tests"],
)
def test_pytest_reader_refuses_a_config_whose_tests_it_cannot_name(tmp_path: Path, files: dict[str, str]) -> None:
    with pytest.raises(ReaderError):
        PytestConfigReader(RepoSources(git_repo(tmp_path, files))).read()


def test_testless_units_name_units_whose_only_tests_the_run_skips() -> None:
    tracked = [
        "apps/conftest.py",
        "apps/alpha/backend/test/test_api.py",
        "apps/beta/jobs/tests/test_job.py",
        "apps/beta/backend/api.py",
        "apps/gamma/vendors/test_stripe.py",
        "core/test/test_api.py",
    ]
    check = TestlessUnits(("test_*.py",))
    assert check.testless("apps", tracked, skipped=("gamma/vendors",), skipped_in_unit=("jobs",)) == ["beta", "gamma"]
    assert check.testless("apps", tracked) == []


def test_testless_units_refuse_a_test_directory_without_a_test_module() -> None:
    tracked = ["apps/conftest.py", "apps/alpha/backend/tests/check_api.py"]
    with pytest.raises(ReaderError, match="apps/alpha"):
        TestlessUnits(("test_*.py",)).testless("apps", tracked)


def test_testless_units_refuse_a_python_files_path_pattern() -> None:
    with pytest.raises(ReaderError, match="path pattern"):
        TestlessUnits(("spec/*.py",)).testless("apps", ["apps/alpha/spec/check.py"])


def test_pytest_targets_find_what_the_runs_leave_to_others() -> None:
    targets = PytestTargets.from_words(
        {"core": ["core", "./extra/", "-x", "-k", "slow", "--ignore", "core/slow"], "jobs": ["core/jobs"]},
        ["--ignore=core/jobs", "--ignore=core/slow"],
        "the test job",
    )
    assert targets.target_roots() == ["core", "extra"]
    assert targets.ignored_elsewhere() == ["core/slow"]


def test_pytest_targets_read_every_word_after_the_end_of_options_as_a_target() -> None:
    targets = PytestTargets.from_words({"core": ["core", "--junitxml", "out.xml", "--", "-k", "jobs"]}, [], "the job")
    assert targets.targets == {"core": ("core", "-k", "jobs")}


@pytest.mark.parametrize(
    "runs, ignores",
    [({"core": ["-x"]}, []), ({"core": ["core"]}, ["core/slow"]), ({"core": ["--some-plugin-option", "core"]}, [])],
    ids=["run-without-target", "ignore-without-flag", "word-after-unknown-option"],
)
def test_pytest_targets_refuse_arguments_they_cannot_read(runs: dict[str, list[str]], ignores: list[str]) -> None:
    with pytest.raises(ReaderError):
        PytestTargets.from_words(runs, ignores, "the test job")


def test_pytest_command_lines_expand_a_literal_array_and_skip_other_indirections() -> None:
    lines = [
        "TEST_TARGETS=(old/targets)",
        "TEST_TARGETS=(jobs apps/*/jobs)",
        "OTHER=(never/run)",
        'pytest "${TEST_TARGETS[@]}" ./tools $EXTRA --ignore jobs/slow --reuse-db \\',
        "echo pytest everything",
        "TEST_TARGETS=(later/targets)",
    ]
    assert PytestCommandLines(lines).targets() == ["jobs", "apps/*/jobs", "tools"]


def test_pytest_command_lines_count_no_comment_and_no_value_of_an_unknown_option() -> None:
    lines = [
        "A=(old)",
        "A=(new) # moved",
        "B=(known)",
        'B=("$(list_targets)")',
        'pytest "${A[@]}" "${B[@]}" --plugin-option maybe/target ./core # ./jobs',
    ]
    assert PytestCommandLines(lines).targets() == ["new", "core"]


@pytest.mark.parametrize(
    "change, targets",
    [
        ("A=apps/b", ["core"]),
        ("A+=(apps/b)", ["core"]),
        ("unset A", ["core"]),
        ("source ./env.sh", ["core"]),
        ('echo "${A[@]}" $A', ["apps/a", "core"]),
    ],
    ids=["scalar-assignment", "append", "unset", "unseen-code", "a-read-changes-nothing"],
)
def test_pytest_command_lines_forget_an_array_a_later_line_may_change(change: str, targets: list[str]) -> None:
    lines = ["A=(apps/a)", change, 'pytest "${A[@]}" core']
    assert PytestCommandLines(lines).targets() == targets


@pytest.mark.parametrize(
    "lines, targets",
    [
        (["pytest ./apps/a && echo ./apps/b"], ["apps/a"]),
        (["pytest core; echo done", "pytest jobs | tee log/out"], ["core", "jobs"]),
        (["pytest -- core", "pytest --ignore tests/slow tools"], ["core", "tools"]),
    ],
    ids=["and-list", "semicolon-and-pipe", "end-of-options-stays-on-its-line"],
)
def test_pytest_command_lines_read_each_command_alone(lines: list[str], targets: list[str]) -> None:
    assert PytestCommandLines(lines).targets() == targets


# --- The unit tree ---


def test_unit_tree_resolves_a_symlink_in_the_unit_parent(tmp_path: Path) -> None:
    root = git_repo(
        tmp_path, {"apps/alpha/a.py": "", "shared/config.toml": ""}, links={"apps/ruff.toml": "../shared/config.toml"}
    )
    assert UnitTreeReader(RepoSources(root)).read("apps/*").link_targets == (
        "shared/config.toml",
        "shared/config.toml/**",
    )


@pytest.mark.parametrize("glob, links", [("apps/*", {"apps/outside": "../../elsewhere"}), ("apps/**", {})])
def test_unit_tree_refuses_what_it_cannot_place(tmp_path: Path, glob: str, links: dict[str, str]) -> None:
    root = git_repo(tmp_path, {"apps/alpha/a.py": ""}, links=links)
    with pytest.raises(ReaderError):
        UnitTreeReader(RepoSources(root)).read(glob)


# --- Cargo ---

CRATES = {
    "rust/Cargo.toml": '[workspace]\nmembers = ["a", "b"]\n[workspace.dependencies]\nshared = { path = "shared" }\n',
    "rust/.cargo/config.toml": "",
    "rust/a/Cargo.toml": '[dependencies]\nb = { path = "../b" }\nshared = { workspace = true }\n'
    '[dev-dependencies]\ntesting = { path = "../testing" }\n',
    "rust/a/py/Cargo.toml": '[package]\nname = "py"\n[workspace]\n[dependencies]\na = { path = ".." }\n',
    "rust/b/Cargo.toml": "[dependencies]\n",
    "rust/shared/Cargo.toml": "",
    "rust/testing/Cargo.toml": "",
    "rust/unused/Cargo.toml": "",
}


def cargo_build(files: dict[str, str]) -> CargoBuild:
    manifests = {path: text for path, text in files.items() if path.endswith("Cargo.toml")}
    configs = {path: text for path, text in files.items() if "/.cargo/" in f"/{path}"}
    return CargoBuild(CargoManifests(manifests), configs)


def test_cargo_build_follows_path_and_workspace_dependencies_to_the_workspace_root() -> None:
    files = {**CRATES, "Cargo.toml": "[package]\n", ".cargo/config": ""}
    # Cargo reads no manifest above the workspace root.
    assert cargo_build(files).paths(["rust/a/py", "web"]) == [
        "rust/a/**",
        "rust/a/py/**",
        "rust/b/**",
        "rust/shared/**",
        "rust/Cargo.toml",
        CONFIG_GLOB,
    ]


def test_cargo_build_paths_match_a_cargo_config_that_a_change_deletes_or_adds() -> None:
    # The checkout of a change that deletes rust/.cargo/config.toml no longer holds it, and one that adds
    # rust/a/.cargo/config.toml held none before. Both change the build, so the paths must match them.
    files = {"rust/Cargo.toml": "[workspace]\n", "rust/a/Cargo.toml": "[package]\n"}
    paths = GlobSet(cargo_build(files).paths(["rust/a"]))
    assert paths.match("rust/.cargo/config.toml")
    assert paths.match("rust/a/.cargo/config")


@pytest.mark.parametrize("root", [".", ""])
def test_cargo_build_reads_a_crate_at_the_repo_root(root: str) -> None:
    files = {"Cargo.toml": '[package]\n[dependencies]\nb = { path = "b" }\n', "b/Cargo.toml": ""}
    # b has no workspace root, so Cargo reads every manifest above it, the root crate's included.
    assert cargo_build(files).paths([root]) == ["**", "b/**", "Cargo.toml", CONFIG_GLOB]


def test_cargo_build_reads_a_workspace_in_a_hidden_directory() -> None:
    files = {".ws/Cargo.toml": "[workspace]\n", ".ws/.cargo/config": "", ".ws/a/Cargo.toml": "[package]\n"}
    assert cargo_build(files).paths([".ws/a"]) == [".ws/a/**", ".ws/Cargo.toml", CONFIG_GLOB]


def test_cargo_build_builds_the_members_of_a_virtual_workspace() -> None:
    files = {
        "rust/Cargo.toml": '[workspace]\nmembers = ["a", "crates/*"]\nexclude = ["crates/old"]\n',
        "rust/a/Cargo.toml": '[package]\n[dependencies]\nshared = { path = "../../shared" }\n',
        "rust/crates/b/Cargo.toml": "[package]\n",
        "rust/crates/old/Cargo.toml": '[package]\n[dependencies]\nlegacy = { path = "../../../legacy" }\n',
        "shared/Cargo.toml": "[package]\n",
        "legacy/Cargo.toml": "[package]\n",
    }
    assert cargo_build(files).paths(["rust"]) == [
        "rust/**",
        "rust/a/**",
        "rust/crates/b/**",
        "shared/**",
        "rust/Cargo.toml",
        CONFIG_GLOB,
    ]


def test_cargo_build_builds_the_default_members_of_a_workspace() -> None:
    files = {
        "Cargo.toml": '[package]\n[workspace]\nmembers = ["a", "b"]\ndefault-members = ["b"]\n',
        "a/Cargo.toml": "[package]\n",
        "b/Cargo.toml": "[package]\n",
    }
    assert cargo_build(files).paths(["."]) == ["**", "b/**", "Cargo.toml", CONFIG_GLOB]


def test_cargo_build_reads_the_workspace_a_package_names() -> None:
    files = {
        "ws/Cargo.toml": '[workspace]\n[workspace.dependencies]\nshared = { path = "../shared" }\n',
        "crates/Cargo.toml": "[workspace]\n",
        "crates/a/Cargo.toml": '[package]\nworkspace = "../../ws"\n[dependencies]\nshared = { workspace = true }\n',
        "shared/Cargo.toml": "[package]\n",
    }
    # Cargo goes to the named root and reads no manifest above the crate, the nearer workspace included.
    assert cargo_build(files).paths(["crates/a"]) == ["crates/a/**", "shared/**", "ws/Cargo.toml", CONFIG_GLOB]


@pytest.mark.parametrize(
    "path, text",
    [
        ("rust/b/Cargo.toml", '[dependencies]\nfar = { path = "../../../far" }\n'),
        ("rust/b/Cargo.toml", '[dependencies]\ngone = { path = "../gone" }\n'),
        ("rust/b/Cargo.toml", "[dependencies\n"),
        ("rust/Cargo.toml", '[workspace]\n[patch.crates-io]\nb = { path = "b" }\n'),
        ("rust/a/Cargo.toml", "[dependencies]\nshared = { workspace = true }\n"),
        ("rust/b/Cargo.toml", '[dependencies]\nabsolute = { path = "/opt/crate" }\n'),
        ("rust/a/py/Cargo.toml", '[package]\n[patch.crates-io]\nb = { path = "../../b" }\n'),
        ("rust/a/py/Cargo.toml", '[package]\nworkspace = "../../gone"\n'),
        ("rust/a/py/Cargo.toml", '[package]\nworkspace = "../b"\n'),
        ("rust/.cargo/config.toml", 'paths = ["overrides/b"]\n'),
        ("rust/.cargo/config.toml", '[patch.crates-io]\nb = { path = "b" }\n'),
        ("rust/.cargo/config.toml", "[build\n"),
        ("rust/a/py/Cargo.toml", '[package]\n[workspace]\ndefault-members = ["../../../far"]\n'),
    ],
    ids=[
        "outside-the-repo",
        "no-manifest",
        "unparsable",
        "patch",
        "no-workspace-root",
        "absolute",
        "standalone-patch",
        "named-workspace-missing",
        "named-workspace-not-a-root",
        "config-paths",
        "config-patch",
        "config-unparsable",
        "member-outside-the-repo",
    ],
)
def test_cargo_build_refuses_what_it_cannot_follow(path: str, text: str) -> None:
    files = {**CRATES, path: text}
    if path == "rust/a/Cargo.toml":
        del files["rust/Cargo.toml"]
    with pytest.raises(ReaderError):
        cargo_build(files).paths(["rust/a/py"])


NAMED_CRATES = {
    # A bare workspace root is no crate, and neither is a manifest outside the root asked for.
    "rust/Cargo.toml": '[workspace]\nmembers = ["core"]\n',
    "rust/core/Cargo.toml": '[package]\nname = "core-lib"\n[[bin]]\nname = "tool"\n',
    "rust/core/py/Cargo.toml": '[package]\nname = "core-py"\n[workspace]\n',
    "rusty/Cargo.toml": '[package]\nname = "elsewhere"\n',
}


def test_cargo_manifests_list_the_tracked_crates_below_a_root(tmp_path: Path) -> None:
    root = git_repo(tmp_path, {**NAMED_CRATES, "rust/core/not-Cargo.toml": "[package\n"})
    (tmp_path / "rust/new").mkdir()
    (tmp_path / "rust/new/Cargo.toml").write_text('[package]\nname = "untracked"\n')

    assert CargoManifests.tracked(RepoSources(root)).crates("rust") == [
        LocalCrate("core-lib", "core"),
        LocalCrate("core-py", "core/py"),
    ]


@pytest.mark.parametrize(
    ("files", "root", "message"),
    [
        ({"rust/b/Cargo.toml": "[package\n"}, "rust", "cannot parse rust/b/Cargo.toml"),
        ({"rust/b/Cargo.toml": '[package]\nversion = "1.0.0"\n'}, "rust", "without a name"),
        ({"rust/b/Cargo.toml": '[package]\nname = "core-lib"\n'}, "rust", "both name the crate core-lib"),
        ({"rust/Cargo.toml": '[package]\nname = "root"\n'}, "rust", "in rust itself"),
        ({}, "crates", "no tracked crate below crates"),
    ],
    ids=["unparsable", "nameless", "two-crates-with-one-name", "crate-in-the-root", "no-crate"],
)
def test_cargo_manifests_refuse_a_crate_list_they_cannot_make_whole(
    files: dict[str, str], root: str, message: str
) -> None:
    manifests = CargoManifests({**NAMED_CRATES, **files})
    with pytest.raises(ReaderError, match=message):
        manifests.crates(root)


def test_tracked_cargo_manifests_refuse_one_that_does_not_parse(tmp_path: Path) -> None:
    root = git_repo(tmp_path, {**NAMED_CRATES, "tools/x/Cargo.toml": "[package\n"})
    with pytest.raises(ReaderError, match="cannot parse tools/x/Cargo.toml"):
        CargoManifests.tracked(RepoSources(root))


# --- Workflows ---

CI_WORKFLOW = """jobs:
    test:
        env:
            COMPOSE_FILE: docker-compose.dev.yml
        steps:
            - uses: ./.github/actions/setup
            - run: |
                  python -m pip wheel --no-deps --wheel-dir "$RUNNER_TEMP/wheels" ./parser
                  npm ci --omit=dev --prefix web/builder
                  docker compose -f docker-compose.dev.yml --file=docker-compose.ci.yml -f docker-compose.extra.yml up
                  docker compose -p ci --file docker-compose.dev.yml logs -f db \\
                      --tail 20
"""
CI_FILES = {
    ".depot/workflows/ci.yml": CI_WORKFLOW,
    ".depot/actions/setup/action.yml": "runs:\n    steps:\n        - uses: ./.github/actions/uv\n",
    ".depot/actions/uv/action.yml": "runs: {}\n",
    "docker-compose.dev.yml": "services:\n    db:\n        extends:\n            file: docker-compose.base.yml\n",
    "docker-compose.base.yml": "services:\n    db: {}\n",
    "docker-compose.ci.yml": "services: {}\n",
    "docker-compose.extra.yml": "services: {}\n",
    "parser/setup.py": "",
    "web/builder/package.json": "{}",
}


def read_workflow_inputs(root: Path) -> WorkflowInputs:
    path = ".depot/workflows/ci.yml"
    return WorkflowInputsReader(RepoSources(root)).read(WorkflowText(path, (root / path).read_text()))


def test_workflow_inputs_follow_actions_compose_files_and_built_packages(tmp_path: Path) -> None:
    assert read_workflow_inputs(git_repo(tmp_path, CI_FILES)) == WorkflowInputs(
        actions=(".depot/actions/setup", ".depot/actions/uv"),
        compose_files=(
            "docker-compose.base.yml",
            "docker-compose.ci.yml",
            "docker-compose.dev.yml",
            "docker-compose.extra.yml",
        ),
        packages=("parser", "web/builder"),
    )


def test_workflow_inputs_read_the_commands_of_actions_and_continued_lines(tmp_path: Path) -> None:
    action = "runs:\n    steps:\n        - run: |\n              pip wheel \\\n                  ./tools\n"
    action += "              npm ci --prefix=web/app\n"
    files = {**CI_FILES, ".depot/actions/uv/action.yml": action, "tools/setup.py": "", "web/app/package.json": "{}"}
    assert read_workflow_inputs(git_repo(tmp_path, files)).packages == ("parser", "tools", "web/app", "web/builder")


def test_workflow_inputs_refuse_compose_without_a_named_file(tmp_path: Path) -> None:
    workflow = "jobs:\n    test:\n        steps:\n            - run: docker compose up\n"
    files = {".depot/workflows/ci.yml": workflow, "compose.yaml": "services: {}\n"}
    with pytest.raises(ReaderError):
        read_workflow_inputs(git_repo(tmp_path, files))


WORKING_DIRECTORY_FILES = {
    "parser/setup.py": "",
    "sub/parser/setup.py": "",
    "docker-compose.dev.yml": "services: {}\n",
    "rust/docker-compose.yml": "services: {}\n",
}


@pytest.mark.parametrize(
    "workflow, packages, compose_files",
    [
        (
            "jobs:\n    build:\n        steps:\n            - run: pip wheel ./parser\n"
            "    other:\n        defaults:\n            run:\n                working-directory: upstream-master\n"
            "        steps:\n            - working-directory: elsewhere\n              run: echo hi\n",
            ("parser",),
            (),
        ),
        (
            "jobs:\n    build:\n        steps:\n            - working-directory: sub\n              run: pip wheel ./parser\n"
            "            - run: pip wheel ./parser\n",
            ("parser", "sub/parser"),
            (),
        ),
        (
            "jobs:\n    build:\n        defaults:\n            run:\n                working-directory: rust # tests\n"
            "        steps:\n            - run: docker compose -f ../docker-compose.dev.yml -f docker-compose.yml up\n",
            (),
            ("docker-compose.dev.yml", "rust/docker-compose.yml"),
        ),
        (
            "defaults:\n    run:\n        working-directory: 'sub'\njobs:\n    build:\n        steps:\n"
            "        - run: pip wheel ./parser\n        - working-directory: ${{ github.workspace }}\n"
            "          run: pip wheel ./parser\n",
            ("parser", "sub/parser"),
            (),
        ),
    ],
    ids=["unrelated-job", "step", "job-defaults", "workflow-defaults-and-workspace"],
)
def test_workflow_inputs_read_paths_from_the_working_directory_of_their_step(
    tmp_path: Path, workflow: str, packages: tuple[str, ...], compose_files: tuple[str, ...]
) -> None:
    files = {".depot/workflows/ci.yml": workflow, **WORKING_DIRECTORY_FILES}
    inputs = read_workflow_inputs(git_repo(tmp_path, files))
    assert (inputs.packages, inputs.compose_files) == (packages, compose_files)


def test_workflow_inputs_ignore_an_action_input_named_working_directory(tmp_path: Path) -> None:
    action = "inputs:\n    working-directory:\n        description: where\nruns:\n    steps:\n"
    action += "        - run: pip wheel ./parser\n"
    files = {**CI_FILES, ".depot/actions/uv/action.yml": action}
    assert read_workflow_inputs(git_repo(tmp_path, files)).packages == ("parser", "web/builder")


@pytest.mark.parametrize(
    "path, old, new",
    [
        (".depot/actions/setup/action.yml", "./.github/actions/uv", "./.github/actions/gone"),
        ("docker-compose.dev.yml", "extends:\n            file: docker-compose.base.yml", "extends: { file: x.yml }"),
        ("docker-compose.base.yml", "services:", "include:\n    - other.yml\nservices:"),
        ("docker-compose.base.yml", "services:", "include: [other.yml]\nservices:"),
        ("docker-compose.base.yml", "services:", '"include": [other.yml]\nservices:'),
        (".depot/workflows/ci.yml", "-p ci --file", "-p ci \\\n                      --file"),
        (".depot/workflows/ci.yml", "./parser", "./$PARSER"),
        (".depot/workflows/ci.yml", "-f docker-compose.extra.yml", "-f gone.yml"),
        ("docker-compose.dev.yml", "file: docker-compose.base.yml", '"file": gone.yml'),
        ("docker-compose.base.yml", "services:\n    db: {}", "  include:\n    - other.yml\n  services:\n    db: {}"),
        ("docker-compose.base.yml", "services:\n    db: {}", "{include: [other.yml], services: {db: {}}}"),
        (
            ".depot/workflows/ci.yml",
            "            - run: |",
            "            - working-directory: ${{ matrix.dir }}\n              run: |",
        ),
        (
            ".depot/workflows/ci.yml",
            "            - run: |",
            "            - working-directory: ../outside\n              run: |",
        ),
        (
            ".depot/workflows/ci.yml",
            "        steps:",
            "        defaults:\n            run:\n                working-directory: sub\n        steps:",
        ),
    ],
    ids=[
        "action-without-action-file",
        "inline-extends",
        "include",
        "inline-include",
        "quoted-include",
        "options-continue-on-the-next-line",
        "package-path-not-literal",
        "untracked-compose-file",
        "quoted-extends-file-key",
        "indented-include",
        "flow-mapping",
        "working-directory-expression",
        "working-directory-outside-the-repo",
        "working-directory-without-the-package",
    ],
)
def test_workflow_inputs_refuse_what_they_cannot_read_as_tracked_paths(
    tmp_path: Path, path: str, old: str, new: str
) -> None:
    files = {**CI_FILES, path: CI_FILES[path].replace(old, new)}
    with pytest.raises(ReaderError):
        read_workflow_inputs(git_repo(tmp_path, files))


NAMING_WORKFLOW = """on:
    pull_request:
        paths:
            - scripts/trigger-only.sh
jobs:
    test:
        steps:
            - uses: ./.github/actions/setup
            - uses: ./.github/workflows/reusable.yml
            - run: |
                  python scripts/run.py  # scripts/in-comment.sh
                  node --test scripts/*.test.js
                  oxfmt --check "scripts/*.md"
                  shellcheck scripts
            - uses: actions/github-script@v7
              with:
                  script: require('./scripts/required.js')
                  files: scripts/*.yml
            - run: cat "$GITHUB_WORKSPACE/config/matcher.json"
"""
NAMING_FILES = {
    ".github/workflows/ci.yml": NAMING_WORKFLOW,
    ".github/workflows/reusable.yml": "on: workflow_call\njobs: {}\n",
    ".github/actions/setup/action.yml": "runs:\n    steps:\n        - run: bash scripts/setup.sh\n",
    ".depot/workflows/ci.yml": "jobs:\n    test:\n        steps:\n            - uses: ./.github/actions/setup\n",
    ".depot/actions/setup/action.yml": "runs: {}\n",
    **{
        f"scripts/{name}": ""
        for name in (
            "trigger-only.sh",
            "run.py",
            "in-comment.sh",
            "a.test.js",
            "b.test.js",
            "notes.md",
            "required.js",
            "setup.sh",
            "x.yml",
        )
    },
    "config/matcher.json": "{}",
}


def test_workflow_consumers_name_what_the_jobs_run_or_read(tmp_path: Path) -> None:
    ci = ".github/workflows/ci.yml"
    # A trigger path, a comment, a quoted or non-run glob and a bare directory name no file.
    assert WorkflowConsumers(RepoSources(git_repo(tmp_path, NAMING_FILES))).consumers() == {
        ".depot/actions/setup": [".depot/workflows/ci.yml"],
        ".github/actions/setup": [ci],
        ".github/workflows/reusable.yml": [ci],
        "config/matcher.json": [ci],
        "scripts/a.test.js": [ci],
        "scripts/b.test.js": [ci],
        "scripts/required.js": [ci],
        "scripts/run.py": [ci],
        "scripts/setup.sh": [".github/actions/setup/action.yml"],
    }


@pytest.mark.parametrize(
    ("step", "expected"),
    [
        ("run: 'node --test scripts/*.test.js'  # all", ["scripts/a.test.js", "scripts/b.test.js"]),
        ('run: "echo \\"x\\"; node --test scripts/*.test.js"', ["scripts/a.test.js", "scripts/b.test.js"]),
        ("run: 'python tool.py'\n  shell: bash\n  working-directory: pkg", ["pkg/tool.py"]),
        (
            "run: |\n    cat > x.yml <<EOF\n    - uses: ./scripts/absent\n    EOF\n    python scripts/run.py",
            ["scripts/run.py"],
        ),
        ('run: |\n    echo " # note"; python scripts/run.py', ["scripts/run.py"]),
        ("run: python tool.py lib/*.py\n  working-directory: pkg", ["pkg/lib/x.py", "pkg/tool.py"]),
        ("run: cd .. && python scripts/run.py\n  working-directory: pkg", ["scripts/run.py"]),
        ("run: python tool.py lib/*.py\n  working-directory: ${{ matrix.dir }}", ["pkg/lib/x.py", "pkg/tool.py"]),
        ('run: echo "all ${flags[*]}"', []),
    ],
    ids=[
        "single-quoted-value",
        "double-quoted-value",
        "quoted-value-before-other-keys",
        "uses-in-a-heredoc-is-no-step",
        "hash-in-a-string",
        "working-directory",
        "checkout-root-despite-a-working-directory",
        "unknown-working-directory-could-be-any",
        "array-subscript-is-no-glob",
    ],
)
def test_workflow_consumers_read_a_run_value_as_the_shell_does(tmp_path: Path, step: str, expected: list[str]) -> None:
    text = "jobs:\n  test:\n    steps:\n" + indent(f"- {step}\n", " " * 6)
    files = {**NAMING_FILES, ".github/workflows/ci.yml": text, "pkg/tool.py": "", "pkg/lib/x.py": "", "README": ""}
    consumers = WorkflowConsumers(RepoSources(git_repo(tmp_path, files))).consumers()
    assert [path for path, named_by in consumers.items() if ".github/workflows/ci.yml" in named_by] == expected


@pytest.mark.parametrize("value", ["'node scripts/a.test.js", '"node \\x41"'], ids=["unclosed", "escape"])
def test_workflow_consumers_refuse_a_quoted_run_value_they_cannot_read(tmp_path: Path, value: str) -> None:
    text = f"jobs:\n  test:\n    steps:\n      - run: {value}\n"
    with pytest.raises(ReaderError, match="quoted run value"):
        WorkflowConsumers(RepoSources(git_repo(tmp_path, {".github/workflows/ci.yml": text}))).consumers()


def test_workflow_consumers_refuse_a_local_step_with_nothing_to_run(tmp_path: Path) -> None:
    files = {**NAMING_FILES, ".github/workflows/ci.yml": NAMING_WORKFLOW.replace("actions/setup", "actions/gone")}
    with pytest.raises(ReaderError, match="actions/gone"):
        WorkflowConsumers(RepoSources(git_repo(tmp_path, files))).consumers()


def test_workflow_text_keeps_a_job_with_its_comments_and_refuses_an_ambiguous_one() -> None:
    text = "jobs:\n    a:\n        # marker\n        steps: []\n    b:\n        steps: []\non:\n    push:\n"
    assert WorkflowText("ci.yml", text).job("a") == ["    a:", "        # marker", "        steps: []"]
    # A key of the same name outside the jobs block is no job.
    with pytest.raises(ReaderError, match="0 jobs named 'push'"):
        WorkflowText("ci.yml", text).job("push")
    with pytest.raises(ReaderError, match="2 jobs named 'a'"):
        WorkflowText("ci.yml", text.replace("    b:", "    a:")).job("a")


# --- pnpm ---

LOCKFILE = """lockfileVersion: '9.0'

importers:

  .:
    devDependencies:
      prettier:
        specifier: 3.0.0
        version: 3.0.0

  web:
    dependencies:
      left-pad:
        specifier: ^1.0.0
        version: 1.0.0
      '@example/shared':
        specifier: workspace:*
        version: link:../common/shared

  common/shared:
    dependencies:
      '@example/util':
        specifier: workspace:*
        version: link:../util

  common/util: {}

packages:

  left-pad@1.0.0:
    resolution: {integrity: sha512-a}

  left-pad@1.1.0:
    resolution: {integrity: sha512-b}

  prettier@3.0.0:
    resolution: {integrity: sha512-c}

  prettier@3.1.0:
    resolution: {integrity: sha512-d}

snapshots:

  left-pad@1.0.0: {}

  left-pad@1.1.0: {}

  prettier@3.0.0: {}

  prettier@3.1.0: {}
"""
WORKSPACE = "packages:\n  - web\n  - common/*\ncatalog:\n  left-pad: ^1.0.0\n"
UNKNOWN_LINK = LOCKFILE.replace("link:../common/shared", "link:../elsewhere")
BOOTED = f"""---
lockfileVersion: '9.0'

importers:

  .:
    packageManagerDependencies:
      pnpm:
        specifier: 12.0.0
        version: 12.0.0

---
{LOCKFILE}"""
EVERYTHING = LockfileReach(everything=True)


@pytest.mark.parametrize(
    "base_lockfile, lockfile, workspace, expected",
    [
        (LOCKFILE, LOCKFILE, WORKSPACE, LockfileReach(everything=False)),
        (UNKNOWN_LINK, UNKNOWN_LINK, WORKSPACE, None),
        (LOCKFILE, LOCKFILE, WORKSPACE.replace("^1.0.0", "^1.1.0"), LockfileReach(everything=False)),
        (LOCKFILE, LOCKFILE, WORKSPACE.replace("  - common/*\n", ""), EVERYTHING),
        (
            LOCKFILE,
            LOCKFILE.replace("version: 1.0.0", "version: 1.1.0"),
            WORKSPACE,
            LockfileReach(False, ("left-pad",)),
        ),
        (
            LOCKFILE,
            LOCKFILE.replace("version: 3.0.0", "version: 3.1.0"),
            WORKSPACE,
            LockfileReach(False, ("prettier",)),
        ),
        (LOCKFILE, UNKNOWN_LINK, WORKSPACE, None),
        (BOOTED, BOOTED, WORKSPACE, LockfileReach(everything=False)),
        (BOOTED, BOOTED.replace("12.0.0", "12.1.0"), WORKSPACE, EVERYTHING),
    ],
    ids=[
        "unchanged",
        "unchanged-unknown-link",
        "catalog-only",
        "workspace-packages",
        "importer-dependency",
        "root-only-dependency",
        "unknown-link",
        "unchanged-boot-document",
        "pnpm-version",
    ],
)
def test_lockfile_reach_compares_two_revisions(
    base_lockfile: str, lockfile: str, workspace: str, expected: LockfileReach | None
) -> None:
    base = LockfileSide(parse_lockfile(base_lockfile), WORKSPACE)
    head = LockfileSide(parse_lockfile(lockfile), workspace)
    assert lockfile_reach(base, head, "web") == expected
    if base_lockfile == lockfile and workspace == WORKSPACE:
        assert unchanged_lockfile_reach(head, "web") == expected


@pytest.mark.parametrize("terminator", ["\r", "\u2028", "\u2029"])
def test_a_lockfile_with_a_line_terminator_pnpm_never_writes_is_unreadable(terminator: str) -> None:
    padded_key = "  a" + ": " * 20_000 + terminator

    assert parse_lockfile(LOCKFILE) is not None
    assert parse_lockfile(f"{LOCKFILE}{padded_key}\n") is None


@pytest.mark.parametrize("glob", ["'**/**/**/zzz'", "'a?b?c?d'"])
def test_a_workspace_glob_with_too_many_wildcards_is_unreadable(glob: str) -> None:
    workspace = WORKSPACE.replace("  - common/*\n", f"  - common/*\n  - {glob}\n")

    assert unchanged_lockfile_reach(LockfileSide(parse_lockfile(LOCKFILE), WORKSPACE), "web") == LockfileReach(False)
    assert unchanged_lockfile_reach(LockfileSide(parse_lockfile(LOCKFILE), workspace), "web") is None


def test_a_workspace_glob_that_compiles_to_no_regex_is_unreadable() -> None:
    # A `?` keeps its regex meaning, so a leading one repeats nothing.
    workspace = WORKSPACE.replace("  - common/*\n", "  - common/*\n  - ?/packages\n")
    assert unchanged_lockfile_reach(LockfileSide(parse_lockfile(LOCKFILE), workspace), "web") is None


def test_workspace_links_follow_links_from_the_importer() -> None:
    lockfile = parse_lockfile(LOCKFILE)
    assert workspace_links(lockfile, "web") == {
        "common/shared": {"@example/shared"},
        "common/util": {"@example/shared"},
    }
    assert workspace_links(lockfile, "missing") is None


# --- Protoc output and package installs ---

PROTO_OUTPUTS = {
    "proto/a/v1/a.proto": "syntax = 'proto3';\n",
    "proto/b/b.proto": "syntax = 'proto3';\n",
    "py/a/v1/a_pb2.py": "# Generated by the protocol buffer compiler.  DO NOT EDIT!\n# source: a/v1/a.proto\n",
    "py/a/v1/a_pb2_grpc.py": "import grpc\n",
    "ts/a/v1/a_pb.ts": "// @generated by protoc-gen-es v2\n// @generated from file a/v1/a.proto (package a.v1, syntax proto3)\n",
    "go/b/b.pb.go": "// Code generated by protoc-gen-go. DO NOT EDIT.\n// source: b/b.proto\n",
    "go/b/b_grpc.pb.go": "// Code generated by protoc-gen-go-grpc. DO NOT EDIT.\n",
    "vendor/x_pb2.py": "# source: outside/x.proto\n",
}


def test_protoc_outputs_name_each_source_under_a_root_and_skip_a_source_the_checkout_lacks(tmp_path: Path) -> None:
    outputs = ProtocOutputs(RepoSources(git_repo(tmp_path, PROTO_OUTPUTS))).by_source(("proto",))
    assert outputs == {
        "proto/a/v1/a.proto": ["py/a/v1/a_pb2.py", "ts/a/v1/a_pb.ts"],
        "proto/b/b.proto": ["go/b/b.pb.go"],
    }


@pytest.mark.parametrize("root", ["", "."])
def test_protoc_outputs_place_a_source_under_the_repo_root(tmp_path: Path, root: str) -> None:
    files = {"a.proto": "syntax = 'proto3';\n", "gen/a_pb2.py": "# source: a.proto\n"}
    assert ProtocOutputs(RepoSources(git_repo(tmp_path, files))).by_source((root,)) == {"a.proto": ["gen/a_pb2.py"]}


@pytest.mark.parametrize(
    ("files", "message"),
    [
        ({"py/c_pb2.py": "import grpc\n"}, "names no source"),
        ({"py/c_pb2.py": "# source: v1/a.proto\n"}, "no tracked file under exactly one root"),
        ({"py/c_pb2.py": "# source: ../a.proto\n"}, "no relative path"),
    ],
    ids=["no-header", "another-include-path", "source-outside-the-repo"],
)
def test_protoc_outputs_refuse_an_output_they_cannot_place(tmp_path: Path, files: dict[str, str], message: str) -> None:
    sources = RepoSources(git_repo(tmp_path, {**PROTO_OUTPUTS, **files}))
    with pytest.raises(ReaderError, match=message):
        ProtocOutputs(sources).by_source(("proto",))


INSTALLS_LOCKFILE = """lockfileVersion: '9.0'

importers:

  .:
    dependencies:
      shared:
        specifier: workspace:*
        version: link:libs/shared

  app:
    dependencies:
      native:
        specifier: workspace:*
        version: link:../crates/native

  crates/native:
    dependencies:
      shared:
        specifier: workspace:*
        version: link:../../libs/shared

  libs/shared: {}
"""


def test_package_installs_name_the_manifests_that_install_each_directory(tmp_path: Path) -> None:
    files = {
        "pnpm-lock.yaml": INSTALLS_LOCKFILE,
        "pyproject.toml": (
            '[project]\nname = "root"\ndependencies = ["Ext>=1"]\n[tool.uv.sources]\next = { path = "crates/ext" }\n'
            '[tool.uv.workspace]\nmembers = ["tools/cli"]\n'
        ),
        "crates/ext/pyproject.toml": (
            '[project]\nname = "ext"\n[dependency-groups]\ndev = ["helper"]\n[tool.uv.sources]\nhelper = { path = "../helper" }\n'
        ),
        "crates/helper/pyproject.toml": '[project]\nname = "helper"\n',
        "apps/legacy/pyproject.toml": (
            '[project]\nname = "legacy"\n[tool.uv]\ndev-dependencies = ["helper"]\n'
            '[tool.uv.sources]\nhelper = { path = "../../crates/helper" }\n'
        ),
        # A workspace member gets the root's sources, but uv applies one only to a package the member depends on.
        "tools/cli/pyproject.toml": '[project]\nname = "cli"\n',
    }
    consumers = PackageInstalls(RepoSources(git_repo(tmp_path, files))).consumers()
    assert consumers == {
        "libs/shared": ["app/package.json", "crates/native/package.json", "package.json"],
        "crates/native": ["app/package.json"],
        "crates/ext": ["pyproject.toml"],
        "crates/helper": ["apps/legacy/pyproject.toml", "crates/ext/pyproject.toml", "pyproject.toml"],
    }


def test_package_installs_count_a_local_package_the_project_builds_with(tmp_path: Path) -> None:
    files = {
        "pyproject.toml": (
            '[build-system]\nrequires = ["native>=1"]\n[project]\nname = "root"\n'
            '[tool.uv.sources]\nnative = { path = "crates/native" }\n'
        ),
        "crates/native/pyproject.toml": '[project]\nname = "native"\n',
    }
    assert PackageInstalls(RepoSources(git_repo(tmp_path, files))).consumers() == {"crates/native": ["pyproject.toml"]}


@pytest.mark.parametrize("dynamic", ["dependencies", "optional-dependencies"])
def test_package_installs_keep_every_source_of_a_project_whose_dependencies_a_backend_fills(
    tmp_path: Path, dynamic: str
) -> None:
    files = {
        "pyproject.toml": (
            f'[project]\nname = "root"\ndynamic = ["{dynamic}"]\n[tool.uv.sources]\next = {{ path = "crates/ext" }}\n'
        ),
        "crates/ext/pyproject.toml": '[project]\nname = "ext"\n',
    }
    assert PackageInstalls(RepoSources(git_repo(tmp_path, files))).consumers() == {"crates/ext": ["pyproject.toml"]}


@pytest.mark.parametrize(
    ("files", "message"),
    [
        ({"pnpm-lock.yaml": "lockfileVersion: '9.0'\n\npackages: {}\n"}, "no importers"),
        ({"pnpm-lock.yaml": "lockfileVersion: '9.0'\n\nimporters: {}\n"}, "no importers"),
        (
            {"pnpm-lock.yaml": INSTALLS_LOCKFILE.replace("link:../crates/native", "link:../../elsewhere")},
            "outside the repo",
        ),
        (
            {"pnpm-lock.yaml": INSTALLS_LOCKFILE.replace("link:../crates/native", "file:crates/native")},
            "as a file: copy",
        ),
        ({"pyproject.toml": '[project]\nname = "root"\n[tool.uv.sources]\nx = { path = "../x" }\n'}, "x"),
        (
            {
                "pnpm-lock.yaml": "lockfileVersion: 5.4\n\nimporters:\n\n  app:\n    dependencies:\n      native: link:../n\n"
            },
            "older than this reader can follow",
        ),
        (
            {
                "pyproject.toml": '[project]\nname = "root"\n',
                "apps/client/pyproject.toml": '[project]\nname = "client"\n[tool.uv.sources]\nroot = { path = "../.." }\n',
            },
            "installs the repo root",
        ),
    ],
    ids=[
        "lockfile-without-importers",
        "lockfile-with-an-empty-importers-section",
        "pnpm-link-outside-the-repo",
        "pnpm-injected-file-dependency",
        "uv-source-outside-the-repo",
        "lockfile-format-without-nested-importers",
        "uv-project-installing-the-repo-root",
    ],
)
def test_package_installs_refuse_a_source_they_cannot_place(
    tmp_path: Path, files: dict[str, str], message: str
) -> None:
    with pytest.raises(ReaderError, match=message):
        PackageInstalls(RepoSources(git_repo(tmp_path, files))).consumers()


# An installed crate outside the main workspace that wraps a crate above it, as a binding does.
BINDING_FILES = {
    "pyproject.toml": (
        '[project]\nname = "root"\ndependencies = ["ext"]\n[tool.uv.sources]\next = { path = "rust/engine/python" }\n'
    ),
    "rust/Cargo.toml": '[workspace]\nmembers = ["engine"]\n[workspace.dependencies]\nshared = { path = "shared" }\n',
    "rust/engine/Cargo.toml": (
        '[package]\nname = "engine"\n[dependencies]\nshared = { workspace = true }\n'
        '[dev-dependencies]\ntesting = { path = "../testing" }\n'
    ),
    "rust/engine/python/pyproject.toml": '[project]\nname = "ext"\n',
    "rust/engine/python/Cargo.toml": '[package]\nname = "engine-python"\n[workspace]\n[dependencies]\nengine = { path = ".." }\n',
    "rust/shared/Cargo.toml": '[package]\nname = "shared"\n',
    "rust/testing/Cargo.toml": '[package]\nname = "testing"\n',
    "rust/unused/Cargo.toml": '[package]\nname = "unused"\n',
}
MOVED_CRATE = {
    **BINDING_FILES,
    "rust/engine/python/native/Cargo.toml": BINDING_FILES["rust/engine/python/Cargo.toml"].replace('".."', '"../.."'),
}
del MOVED_CRATE["rust/engine/python/Cargo.toml"]


@pytest.mark.parametrize(
    ("files", "binding"),
    [(BINDING_FILES, []), (MOVED_CRATE, ["rust/engine/python/native"])],
    ids=["crate-in-the-installed-directory", "crate-below-it"],
)
def test_package_installs_name_each_crate_an_installed_crate_is_built_from(
    tmp_path: Path, files: dict[str, str], binding: list[str]
) -> None:
    installs = PackageInstalls(RepoSources(git_repo(tmp_path, files)))

    assert installs.consumers() == {"rust/engine/python": ["pyproject.toml"]}
    # Not `testing`, which only the crate's own tests build, nor `unused`.
    built = sorted(["rust/engine", "rust/engine/python", "rust/shared", *binding])
    assert installs.consumers_with_crates() == {directory: ["pyproject.toml"] for directory in built}


def test_a_crate_two_installed_crates_share_lists_the_manifests_of_both(tmp_path: Path) -> None:
    files = {
        "pnpm-lock.yaml": INSTALLS_LOCKFILE,
        "crates/native/Cargo.toml": '[package]\nname = "native"\n[dependencies]\next = { path = "../ext" }\n',
        "pyproject.toml": (
            '[project]\nname = "root"\ndependencies = ["ext"]\n[tool.uv.sources]\next = { path = "crates/ext" }\n'
        ),
        "crates/ext/pyproject.toml": '[project]\nname = "ext"\n',
        "crates/ext/Cargo.toml": '[package]\nname = "ext"\n',
    }
    consumers = PackageInstalls(RepoSources(git_repo(tmp_path, files))).consumers_with_crates()
    assert consumers == {
        "crates/ext": ["app/package.json", "pyproject.toml"],
        "crates/native": ["app/package.json"],
        "libs/shared": ["app/package.json", "crates/native/package.json", "package.json"],
    }


@pytest.mark.parametrize(
    ("files", "message"),
    [
        ({"tools/x/Cargo.toml": "[package\n"}, "cannot parse tools/x/Cargo.toml"),
        ({"rust/engine/python/Cargo.toml": '[workspace]\nmembers = ["../*"]\n'}, "has no \\[package\\]"),
        (
            {"rust/shared/Cargo.toml": '[package]\n[dependencies]\ngone = { path = "../gone" }\n'},
            "no tracked Cargo.toml",
        ),
        (
            {
                "rust/Cargo.toml": '[workspace]\n[patch.crates-io]\nserde = { path = "serde" }\n',
                "rust/engine/Cargo.toml": '[package]\nname = "engine"\n',
            },
            "has \\[patch\\]",
        ),
        ({"rust/.cargo/config.toml": 'paths = ["serde"]\n'}, "sets paths"),
        (
            {
                "Cargo.toml": '[package]\nname = "root"\n',
                "rust/shared/Cargo.toml": '[package]\n[dependencies]\nroot = { path = "../.." }\n',
            },
            "built from the repo root",
        ),
    ],
    ids=[
        "unparsable-manifest",
        "installed-manifest-without-a-package",
        "dependency-without-a-manifest",
        "patch-in-the-workspace-above",
        "config-that-overrides-crates",
        "crate-in-the-repo-root",
    ],
)
def test_package_installs_refuse_crates_they_cannot_follow(tmp_path: Path, files: dict[str, str], message: str) -> None:
    installs = PackageInstalls(RepoSources(git_repo(tmp_path, {**BINDING_FILES, **files})))
    with pytest.raises(ReaderError, match=message):
        installs.consumers_with_crates()
