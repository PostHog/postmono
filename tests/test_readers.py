import os
import subprocess
from pathlib import Path

import pytest

from postmono.readers import NOT_ASSIGNED, ReaderError, RepoSources, literal_assignment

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


def test_literal_assignment_reads_the_first_module_level_literal() -> None:
    text = "def f():\n    NAME = 1\nNAME = ('a', 'b')\nNAME = 2\n"
    assert literal_assignment(text, "NAME", "x.py") == ("a", "b")
    assert literal_assignment(text, "OTHER", "x.py") is NOT_ASSIGNED
    with pytest.raises(ReaderError, match="not a literal"):
        literal_assignment("NAME = compute()\n", "NAME", "x.py")
