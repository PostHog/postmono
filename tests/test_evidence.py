import os
import json
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from postmono.evidence import AnswerStamper, EnvelopeError, LaneFactWriter, LinkReader, StampedEvidenceWriter
from postmono.lanes_model import EVIDENCE_KINDS
from postmono.readers import ReaderError

BASE = "a" * 40
HEAD = "b" * 40
GIT_ENV = {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}


def test_writes_the_data_with_both_stamps(tmp_path: Path) -> None:
    path = tmp_path / "reach.json"
    StampedEvidenceWriter(BASE, HEAD).write(path, {"format": 1, "complete": True, "targets": ["core"]})

    assert json.loads(path.read_text()) == {
        "format": 1,
        "complete": True,
        "targets": ["core"],
        "base": BASE,
        "head": HEAD,
    }
    assert [entry.name for entry in tmp_path.iterdir()] == ["reach.json"]


def test_a_write_that_fails_leaves_no_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "selection.json"

    def disk_full(descriptor: int) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(os, "fsync", disk_full)
    with pytest.raises(OSError):
        StampedEvidenceWriter(BASE, HEAD).write(path, {"format": 1, "status": "ok"})

    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("base, head", [("a" * 12, HEAD), (BASE, "HEAD"), (BASE, "B" * 40), ("", HEAD)])
def test_refuses_a_stamp_that_is_not_a_full_commit_id(base: str, head: str) -> None:
    with pytest.raises(EnvelopeError):
        StampedEvidenceWriter(base, head)


def test_refuses_data_that_carries_its_own_stamp(tmp_path: Path) -> None:
    path = tmp_path / "links.json"
    with pytest.raises(EnvelopeError):
        StampedEvidenceWriter(BASE, HEAD).write(path, {"format": 1, "head": "c" * 40, "links": []})

    assert not path.exists()


def test_the_stamper_stamps_each_answer_and_skips_one_it_cannot_stamp(tmp_path: Path) -> None:
    answers, evidence = tmp_path / "answers", tmp_path / "evidence"
    answers.mkdir()
    evidence.mkdir()
    texts = {
        "links.json": json.dumps({"format": 1, "links": []}),
        "reach.json": json.dumps({"format": 1, "complete": True, "targets": ["core"]}),
        "stamped.json": json.dumps({"format": 1, "head": "c" * 40, "targets": []}),
        "selection.json": json.dumps([1, 2]),
        "graph.json": '{"format": 1, "comple',
    }
    for name, text in texts.items():
        (answers / name).write_text(text)
    # Files an earlier run with the same stamps left behind, which must not read as this run's answers.
    for name in ("stamped.json", "selection.json", "graph.json"):
        (evidence / name).write_text("{}")

    written = AnswerStamper(StampedEvidenceWriter(BASE, HEAD), answers, evidence).stamp_all()

    assert written == ["links.json", "reach.json"]
    assert sorted(entry.name for entry in evidence.iterdir()) == ["links.json", "reach.json"]
    assert json.loads((evidence / "links.json").read_text()) == {"format": 1, "links": [], "base": BASE, "head": HEAD}


MODEL_REPO = Path(__file__).parent / "model_monorepo"
INSTALLS_ROW = 'installs = { file = "installs.json", kind = "consumers" }'
LANES_TABLE = (MODEL_REPO / "lanes.toml").read_text()
# The model monorepo's lanes, with a fact of the one kind they do not read.
LANES_POLICY = "\n".join(
    [
        (MODEL_REPO / "postmono.toml").read_text(),
        LANES_TABLE.replace("[lanes.evidence]", f"[lanes.evidence]\n{INSTALLS_ROW}"),
    ]
)


def fact_writer(directory: Path, base: str | None = BASE, policy: str = LANES_POLICY) -> LaneFactWriter:
    (directory / "postmono.toml").write_text(policy)
    return LaneFactWriter(
        directory / "postmono.toml", directory / "facts", producer="model facts 1", head=HEAD, base=base
    )


def unreadable() -> dict[str, Any]:
    raise ReaderError("cannot parse svc.toml")


def missing_file() -> dict[str, Any]:
    raise FileNotFoundError


@pytest.mark.parametrize(
    ("name", "read", "file", "fact"),
    [
        (
            "services",
            lambda: {"names": ["api"]},
            "services.json",
            {"kind": "names", "base": None, "complete": True, "problems": [], "data": {"names": ["api"]}},
        ),
        (
            "affected",
            lambda: {"crates": []},
            "affected.json",
            {"kind": "crates_affected", "base": BASE, "complete": True, "problems": [], "data": {"crates": []}},
        ),
        (
            "services",
            unreadable,
            "services.json",
            {"kind": "names", "base": None, "complete": False, "problems": ["cannot parse svc.toml"], "data": None},
        ),
        (
            "services",
            missing_file,
            "services.json",
            {"kind": "names", "base": None, "complete": False, "problems": ["FileNotFoundError"], "data": None},
        ),
    ],
    ids=["known", "known-for-one-diff", "unknown", "unknown-without-a-message"],
)
def test_a_lane_fact_takes_its_file_and_kind_from_the_policy(
    tmp_path: Path, name: str, read: Callable[[], dict[str, Any]], file: str, fact: dict[str, Any]
) -> None:
    problem = fact_writer(tmp_path).write(name, read)

    assert problem == "".join(fact["problems"])
    assert [entry.name for entry in (tmp_path / "facts").iterdir()] == [file]
    text = (tmp_path / "facts" / file).read_text()
    assert json.loads(text) == {"format": 1, "producer": "model facts 1", "head": HEAD, **fact}


# Per kind: the fact, data its reader takes, and data it refuses.
FACT_DATA: dict[str, tuple[str, Any, Any]] = {
    "names": ("services", {"names": ["api"]}, {"names": "api"}),
    "crates": ("crates", {"crates": [{"name": "core", "dir": "core", "binding": False}]}, {"crates": []}),
    "lane_map": ("queue_map", {"files": {"queue/src/a/x.ts": ["q:a"]}, "packages": {}}, {"files": {}}),
    "linked": ("queue_links", {"dirs": {"shared/lib": ["lib"]}}, {"dirs": ["shared/lib"]}),
    "globs": ("workspaces", {"units": {}}, {"units": {"gamma": {"include": ["pkgs/*"]}}}),
    "languages": ("checks", {"files": {"ci/checks/py.yaml": ["python"]}}, {"files": {"ci/checks/py.yaml": "python"}}),
    "files": ("ignores", {"files": []}, ["apps/epsilon"]),
    "consumers": ("installs", {"consumers": {"crates/core": ["web.lock"]}}, {"consumers": {"../core": ["web.lock"]}}),
    "reached": ("reached", {"lanes": ["q:a"]}, {}),
    "crates_affected": ("affected", {"crates": ["core"]}, {"crates": {"core"}}),
}


@pytest.mark.parametrize("kind", [kind for kind in EVIDENCE_KINDS if kind != "watched"])
def test_a_lane_fact_is_known_only_with_data_the_lanes_can_read(tmp_path: Path, kind: str) -> None:
    name, good, bad = FACT_DATA[kind]
    writer = fact_writer(tmp_path)

    assert writer.write(name, lambda: good) == ""
    (file,) = (tmp_path / "facts").iterdir()
    assert json.loads(file.read_text())["data"] == good

    problem = writer.write(name, lambda: bad)
    fact = json.loads(file.read_text())
    assert problem.startswith(file.name)
    assert (fact["complete"], fact["problems"], fact["data"]) == (False, [problem], None)


@pytest.mark.parametrize(
    ("name", "base", "message"),
    [
        ("gone", BASE, "has no 'gone'"),
        ("graph", BASE, "a format of its own"),
        ("reached", None, "needs a base"),
    ],
)
def test_the_lane_fact_writer_refuses_a_fact_it_may_not_write(
    tmp_path: Path, name: str, base: str | None, message: str
) -> None:
    with pytest.raises(EnvelopeError, match=message):
        fact_writer(tmp_path, base).write(name, unreadable)

    assert not (tmp_path / "facts").exists()


@pytest.mark.parametrize(
    ("head", "base", "policy", "message"),
    [
        ("HEAD", None, LANES_POLICY, "head 'HEAD'"),
        (HEAD, "main", LANES_POLICY, "base 'main'"),
        (HEAD, None, '[units]\nglob = ["apps/*"]\n', "names no lane facts"),
    ],
    ids=["head-ref", "base-ref", "policy-without-lanes"],
)
def test_the_lane_fact_writer_refuses_stamps_and_policies_no_fact_can_use(
    tmp_path: Path, head: str, base: str | None, policy: str, message: str
) -> None:
    (tmp_path / "postmono.toml").write_text(policy)
    with pytest.raises(EnvelopeError, match=message):
        LaneFactWriter(tmp_path / "postmono.toml", tmp_path, producer="model facts 1", head=head, base=base)


def make_links_repo(root: Path) -> None:
    (root / "shared/data").mkdir(parents=True)
    (root / "shared/data/rules.json").write_text("{}")
    (root / "apps/alpha").mkdir(parents=True)
    (root / "apps/alpha/AGENTS.md").write_text("docs")
    os.symlink("AGENTS.md", root / "apps/alpha/CLAUDE.md")
    os.symlink("../../shared/data", root / "apps/alpha/data")
    (root / "apps/beta").mkdir(parents=True)
    os.symlink("../alpha/data/rules.json", root / "apps/beta/rules.json")
    os.symlink("../../shared/gone.json", root / "apps/beta/gone.json")
    os.symlink("../apps/alpha/AGENTS.md", root / "shared/outside.md")
    os.symlink("../shared/data/rules.json", root / "apps/rules.json")
    subprocess.run(["git", "init", "--quiet"], cwd=root, check=True, env=GIT_ENV)
    subprocess.run(["git", "add", "."], cwd=root, check=True, env=GIT_ENV)


def test_links_name_every_path_a_link_runs_through(tmp_path: Path) -> None:
    make_links_repo(tmp_path)

    evidence = LinkReader(tmp_path).evidence(["apps/"])

    assert evidence == {
        "format": 1,
        "links": [
            {"link": "apps/alpha/CLAUDE.md", "target": "apps/alpha/AGENTS.md"},
            {"link": "apps/alpha/data", "target": "shared/data"},
            # The dangling chain still names its missing file.
            {"link": "apps/beta/gone.json", "target": "shared/gone.json"},
            # The hop names a path inside a directory link, and the chain ends at the real file a change touches.
            {"link": "apps/beta/rules.json", "target": "apps/alpha/data/rules.json"},
            {"link": "apps/beta/rules.json", "target": "shared/data/rules.json"},
            {"link": "apps/rules.json", "target": "shared/data/rules.json"},
        ],
    }


def test_links_resolve_a_symlinked_directory_before_the_dots_after_it(tmp_path: Path) -> None:
    (tmp_path / "shared/sub").mkdir(parents=True)
    (tmp_path / "shared/rules.json").write_text("{}")
    os.symlink("shared/sub", tmp_path / "alias")
    (tmp_path / "apps/a").mkdir(parents=True)
    os.symlink("../../alias/../rules.json", tmp_path / "apps/a/rules.json")
    subprocess.run(["git", "init", "--quiet"], cwd=tmp_path, check=True, env=GIT_ENV)
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True, env=GIT_ENV)

    targets = LinkReader(tmp_path).run_paths("apps/a/rules.json")

    # The text path names what git would see, the real path is the file a change touches, and retargeting `alias`
    # moves where the `..` after it lands.
    assert targets == ["alias", "rules.json", "shared/rules.json"]


def test_links_name_a_directory_link_inside_the_target_of_another(tmp_path: Path) -> None:
    (tmp_path / "shared/sub").mkdir(parents=True)
    (tmp_path / "shared/sub/rules.json").write_text("{}")
    os.symlink("shared", tmp_path / "middle")
    os.symlink("middle/sub", tmp_path / "alias")
    (tmp_path / "apps/a").mkdir(parents=True)
    os.symlink("../../alias/rules.json", tmp_path / "apps/a/rules.json")
    subprocess.run(["git", "init", "--quiet"], cwd=tmp_path, check=True, env=GIT_ENV)
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True, env=GIT_ENV)

    targets = LinkReader(tmp_path).run_paths("apps/a/rules.json")

    # Neither path names `middle`, but retargeting it moves where `alias` and so the link land.
    assert targets == ["middle", "alias/rules.json", "shared/sub/rules.json"]


def test_links_leave_out_paths_outside_the_checkout(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (tmp_path / "outside").mkdir()
    (tmp_path / "outside/data.json").write_text("{}")
    (repo / "apps").mkdir(parents=True)
    os.symlink("../../outside/data.json", repo / "apps/data.json")
    subprocess.run(["git", "init", "--quiet"], cwd=repo, check=True, env=GIT_ENV)
    subprocess.run(["git", "add", "."], cwd=repo, check=True, env=GIT_ENV)

    assert LinkReader(repo).evidence(["apps/"]) == {"format": 1, "links": []}


def test_links_refuse_a_link_to_the_checkout_root(tmp_path: Path) -> None:
    (tmp_path / "apps").mkdir()
    os.symlink("..", tmp_path / "apps/everything")
    subprocess.run(["git", "init", "--quiet"], cwd=tmp_path, check=True, env=GIT_ENV)
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True, env=GIT_ENV)

    with pytest.raises(ReaderError):
        LinkReader(tmp_path).evidence(["apps/"])


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads any directory")
def test_links_refuse_a_chain_through_an_unreadable_directory(tmp_path: Path) -> None:
    (tmp_path / "locked/data").mkdir(parents=True)
    (tmp_path / "apps").mkdir()
    os.symlink("../locked/data/rules.json", tmp_path / "apps/rules.json")
    subprocess.run(["git", "init", "--quiet"], cwd=tmp_path, check=True, env=GIT_ENV)
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True, env=GIT_ENV)
    (tmp_path / "locked").chmod(0)
    try:
        with pytest.raises(ReaderError):
            LinkReader(tmp_path).evidence(["apps/"])
    finally:
        (tmp_path / "locked").chmod(0o755)


def test_a_carriage_return_in_a_link_name_is_kept(tmp_path: Path) -> None:
    make_links_repo(tmp_path)
    os.symlink("AGENTS.md", tmp_path / "apps/alpha/GUIDE\r.md")
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True, env=GIT_ENV)

    assert "apps/alpha/GUIDE\r.md" in LinkReader(tmp_path).links(["apps/alpha/"])


def test_links_refuse_a_checkout_git_cannot_list(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    with pytest.raises(ReaderError):
        LinkReader(tmp_path).evidence(["apps/"])
