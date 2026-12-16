import sys
import json
from pathlib import Path

import pytest

from postmono.cli import EXIT_NO_PLAN, Cli
from postmono.compare import EXIT_DIFFERS
from tests.helpers import git

# A stand-in for `postmono pick`: plans every changed file as one target, with the verdict the stage's row gives.
FAKE_ENGINE = """#!{python}
import sys, json, hashlib
from pathlib import Path

VERDICTS = {verdicts}
EXIT_CODE = {exit_code}

args = dict(zip(sys.argv[2::2], sys.argv[3::2]))
if EXIT_CODE:
    sys.stderr.write("refused\\n")
    sys.exit(EXIT_CODE)
facts = json.loads(Path(args["--facts"]).read_text())
policy = Path(args.get("--model") or args["--config"]).read_bytes()
files = [line.split("\\t")[1] for line in Path(args["--diff-file"]).read_text().splitlines()]
prefix = args["--plan"] + ":" if "--plan" in args else ""
plan = {{
    "stage": facts["stage"],
    "full_pass": facts["full_pass"],
    "inputs": {{"config": hashlib.sha256(policy).hexdigest()}},
    "targets": {{prefix + name: {{"verdict": VERDICTS.get(facts["stage"], "run")}} for name in files}},
}}
Path(args["--out"]).write_text(json.dumps(plan))
"""


def commit(root: Path, files: dict[str, str]) -> str:
    for name, text in files.items():
        (root / name).write_text(text)
    git(root, "add", ".")
    git(root, "commit", "-qm", "c")
    return git(root, "rev-parse", "HEAD")


def fake_engine(path: Path, verdicts: dict[str, str] | None = None, exit_code: int = 0) -> Path:
    path.write_text(FAKE_ENGINE.format(python=sys.executable, verdicts=verdicts or {}, exit_code=exit_code))
    path.chmod(0o755)
    return path


def model(path: Path, stages: list[str], tag: str = "") -> Path:
    path.write_text(json.dumps({"stages": [{"name": stage} for stage in stages], "tag": tag}))
    return path


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "-q")
    commit(root, {"a.py": ""})
    commit(root, {"a.py": "1"})
    commit(root, {"b.py": "1"})
    return root


def run_compare(
    capsys: pytest.CaptureFixture[str],
    root: Path,
    old_engine: Path,
    old_policy: Path,
    new_engine: Path,
    new_policy: Path,
    old_flag: str = "--old-model",
    extra: tuple[str, ...] = (),
) -> tuple[int, list[str]]:
    argv = ["compare", "--root", str(root), "--base", git(root, "rev-parse", "HEAD"), "--commits", "2", *extra]
    argv += ["--old-engine", str(old_engine), old_flag, str(old_policy), "--old-root", str(root)]
    argv += ["--new-engine", str(new_engine), "--new-model", str(new_policy), "--jobs", "2"]
    exit_code = Cli().run(argv)
    return exit_code, capsys.readouterr().out.splitlines()


def test_the_same_plans_pass_even_when_the_policies_differ(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    tmp = repo.parent
    engine = fake_engine(tmp / "engine")
    (tmp / "postmono.toml").write_text('[[stages]]\nname = "ready"\n\n[[stages]]\nname = "queue"\n')
    exit_code, lines = run_compare(
        capsys,
        repo,
        engine,
        tmp / "postmono.toml",
        engine,
        model(tmp / "new.json", ["ready", "queue"], "new"),
        old_flag="--old-config",
    )
    assert exit_code == 0
    assert lines == ["2 commits, stages ready, queue, 8 plans compared, 0 differ"]


def test_a_moved_verdict_fails_and_names_the_commit_stage_and_target(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    tmp = repo.parent
    stages = model(tmp / "model.json", ["ready", "queue"])
    old = fake_engine(tmp / "old")
    new = fake_engine(tmp / "new", verdicts={"queue": "deferred"})
    exit_code, lines = run_compare(capsys, repo, old, stages, new, stages)
    assert exit_code == EXIT_DIFFERS
    assert lines[0] == "2 commits, stages ready, queue, 8 plans compared, 4 differ"
    head = git(repo, "rev-parse", "HEAD")[:12]
    assert f"{head} stage=queue full_pass=false" in lines
    assert '    b.py: {"verdict": "run"} -> {"verdict": "deferred"}' in lines


@pytest.mark.parametrize(
    ("old_exit", "new_exit", "line"),
    [(0, 2, "  new: exit 2 refused"), (2, 2, "  old: exit 2 refused")],
    ids=["one-side", "both-sides"],
)
def test_a_refused_plan_fails(
    repo: Path, capsys: pytest.CaptureFixture[str], old_exit: int, new_exit: int, line: str
) -> None:
    tmp = repo.parent
    stages = model(tmp / "model.json", ["ready"])
    old = fake_engine(tmp / "old", exit_code=old_exit)
    new = fake_engine(tmp / "new", exit_code=new_exit)
    exit_code, lines = run_compare(capsys, repo, old, stages, new, stages)
    assert exit_code == EXIT_DIFFERS
    assert lines[0] == "2 commits, stages ready, 4 plans compared, 4 differ"
    assert line in lines


def test_a_stage_only_one_policy_has_fails(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    tmp = repo.parent
    engine = fake_engine(tmp / "engine")
    exit_code, lines = run_compare(
        capsys, repo, engine, model(tmp / "old.json", ["ready", "queue"]), engine, model(tmp / "new.json", ["ready"])
    )
    assert exit_code == EXIT_DIFFERS
    assert "stages only one policy has: queue" in lines


def test_a_base_git_cannot_read_writes_no_answer(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    tmp = repo.parent
    stages = model(tmp / "model.json", ["ready"])
    engine = fake_engine(tmp / "engine")
    argv = ["compare", "--root", str(repo), "--base", "no-such-commit", "--old-engine", str(engine)]
    argv += [
        "--old-model",
        str(stages),
        "--old-root",
        str(repo),
        "--new-engine",
        str(engine),
        "--new-model",
        str(stages),
    ]
    assert Cli().run(argv) == EXIT_NO_PLAN
    assert "git failed" in capsys.readouterr().err


def test_a_stage_name_with_a_slash_is_compared(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    tmp = repo.parent
    engine = fake_engine(tmp / "engine")
    stages = model(tmp / "model.json", ["release/candidate"])
    exit_code, lines = run_compare(capsys, repo, engine, stages, engine, stages)
    assert exit_code == 0
    assert lines == ["2 commits, stages release/candidate, 4 plans compared, 0 differ"]


@pytest.mark.parametrize(
    ("stages", "commits", "refusal"),
    [([], "2", "no stage in common"), (["ready"], "0", "is not a whole number of at least 1")],
    ids=["no-stage", "no-commit"],
)
def test_a_comparison_that_plans_nothing_writes_no_answer(
    repo: Path, capsys: pytest.CaptureFixture[str], stages: list[str], commits: str, refusal: str
) -> None:
    tmp = repo.parent
    engine = fake_engine(tmp / "engine")
    policy = model(tmp / "model.json", stages)
    argv = ["compare", "--root", str(repo), "--base", "HEAD", "--commits", commits, "--old-engine", str(engine)]
    argv += [
        "--old-model",
        str(policy),
        "--old-root",
        str(repo),
        "--new-engine",
        str(engine),
        "--new-model",
        str(policy),
    ]
    try:
        exit_code = Cli().run(argv)
    except SystemExit as error:
        exit_code = error.code
    assert exit_code == EXIT_NO_PLAN
    assert refusal in capsys.readouterr().err


@pytest.mark.parametrize(
    ("plan", "error"),
    [
        (None, "cannot run"),
        ("{", "wrote no readable plan"),
        ('{"inputs": null}', "plan's inputs is not a JSON object"),
        ('{"targets": []}', "plan's targets is not a JSON object"),
    ],
    ids=["engine-missing", "plan-unreadable", "inputs-null", "targets-list"],
)
def test_an_engine_that_cannot_plan_fails_the_comparison(
    repo: Path, capsys: pytest.CaptureFixture[str], plan: str | None, error: str
) -> None:
    tmp = repo.parent
    stages = model(tmp / "model.json", ["ready"])
    broken = tmp / "broken"
    if plan is not None:
        broken.write_text(
            f"#!{sys.executable}\nimport sys\nargs = dict(zip(sys.argv[2::2], sys.argv[3::2]))\n"
            f"open(args['--out'], 'w').write({plan!r})\n"
        )
        broken.chmod(0o755)
    exit_code, lines = run_compare(capsys, repo, fake_engine(tmp / "old"), stages, broken, stages)
    assert exit_code == EXIT_DIFFERS
    assert any(line.startswith("  new: ") and error in line for line in lines)


def test_a_plan_is_compared_at_its_own_stages(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    tmp = repo.parent
    policy = tmp / "model.json"
    policy.write_text(json.dumps({"stages": [{"name": "ready"}], "plans": {"vendors": {"stages": [{"name": "ci"}]}}}))
    old = fake_engine(tmp / "old")
    new = fake_engine(tmp / "new", verdicts={"ci": "deferred"})
    exit_code, lines = run_compare(capsys, repo, old, policy, new, policy, extra=("--plan", "vendors"))
    assert exit_code == EXIT_DIFFERS
    assert lines[0] == "2 commits, stages ci, 4 plans compared, 4 differ"
    assert '    vendors:b.py: {"verdict": "run"} -> {"verdict": "deferred"}' in lines
