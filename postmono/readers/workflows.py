"""Reads workflows in GitHub Actions syntax as text: one job's lines, and what a workflow reads from the checkout
besides the code it tests.

These readers keep the file's comments, which a YAML parser drops, so a repo can mark a line for its own reader. Each
finds a block by its indentation and refuses what it does not understand, so a workflow edit can never make a reader
return less. The path gates read the same files parsed, in `postmono.pathgates.workflows`.
"""

import re
import shlex
from dataclasses import dataclass
from pathlib import PurePosixPath

from postmono.readers.checkout import ReaderError, RepoSources

USES = re.compile(r"^\s*(?:-\s+)?uses:\s*['\"]?\./([^'\"\s#]+)")
COMPOSE_FILE_ENV = re.compile(r"^\s*COMPOSE_FILE:\s*['\"]?([^'\"\s#]+)")
COMPOSE_COMMAND = re.compile(r"\bdocker compose\s(.*)$")
COMPOSE_FILE_OPTIONS = ("-f", "--file")
# The other global options of `docker compose` that take a value as the next word.
COMPOSE_VALUE_OPTIONS = (
    "-p",
    "--project-name",
    "--profile",
    "--env-file",
    "--project-directory",
    "--ansi",
    "--progress",
    "--parallel",
)
PIP_BUILD = re.compile(r"\bpip (?:install|wheel)\s(.*)$")
NPM_CI = re.compile(r"\bnpm ci\s(.*)$")
ACTION_FILES = ("action.yml", "action.yaml")
# Depot runs a `./.github/actions/<name>` step of a workflow under .depot/ from `.depot/actions/<name>`.
DEPOT_WORKFLOWS = ".depot/"
GITHUB_ACTIONS = ".github/actions/"
DEPOT_ACTIONS = ".depot/actions/"


def indent_of(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def is_content(line: str) -> bool:
    stripped = line.strip()
    return bool(stripped) and not stripped.startswith("#")


def nested_lines(lines: list[str], start: int) -> list[str]:
    """The lines nested under `lines[start]`: every following line until a content line indented no deeper."""
    base = indent_of(lines[start])
    block: list[str] = []
    for line in lines[start + 1 :]:
        if is_content(line) and indent_of(line) <= base:
            break
        block.append(line)
    return block


class WorkflowText:
    """A workflow file's lines, with its path for messages."""

    def __init__(self, path: str, text: str) -> None:
        # The repo path, for messages.
        self.path = path
        self.lines = text.split("\n")

    def job(self, name: str) -> list[str]:
        """The lines of the job `name` under the top-level `jobs:` key, its key line first."""
        if "jobs:" not in self.lines:
            raise ReaderError(f"{self.path} has no top-level jobs")
        jobs_at = self.lines.index("jobs:")
        block_end = jobs_at + 1 + len(nested_lines(self.lines, jobs_at))
        children = [index for index in range(jobs_at + 1, block_end) if is_content(self.lines[index])]
        if not children:
            raise ReaderError(f"{self.path} has no jobs")
        job_indent = indent_of(self.lines[children[0]])
        found = [
            index
            for index in children
            if indent_of(self.lines[index]) == job_indent and self.lines[index].split("#")[0].strip() == f"{name}:"
        ]
        if len(found) != 1:
            raise ReaderError(f"{self.path} has {len(found)} jobs named {name!r}, not one")
        return [self.lines[found[0]], *nested_lines(self.lines, found[0])]


@dataclass(frozen=True)
class WorkflowInputs:
    # Directories of the local actions the workflow runs, the actions those actions run included.
    actions: tuple[str, ...]
    # The compose files the workflow starts services from, and every file they extend.
    compose_files: tuple[str, ...]
    # Directories the workflow installs or builds a package from with pip or npm.
    packages: tuple[str, ...]


class WorkflowInputsReader:
    """Reads the forms a workflow uses to run, start or build something from the checkout. Each path it finds must be
    tracked, and a form it cannot read as literal paths raises, so the lists are never partial."""

    def __init__(self, sources: RepoSources) -> None:
        self.sources = sources

    def _action_directory(self, workflow: str, where: str, target: str) -> str:
        directory = PurePosixPath(target).as_posix()
        if workflow.startswith(DEPOT_WORKFLOWS) and directory.startswith(GITHUB_ACTIONS):
            directory = DEPOT_ACTIONS + directory.removeprefix(GITHUB_ACTIONS)
        if not any(f"{directory}/{name}" in self.sources.tracked_set() for name in ACTION_FILES):
            raise ReaderError(f"{where} uses ./{target}, but {directory} holds no tracked action file")
        return directory

    def _action_file(self, directory: str) -> str:
        return next(
            f"{directory}/{name}" for name in ACTION_FILES if f"{directory}/{name}" in self.sources.tracked_set()
        )

    def _actions(self, workflow: str, lines: list[str]) -> list[str]:
        """Composite actions run their own `uses:` steps, so the actions they name count too."""
        pending = [(workflow, match.group(1)) for line in lines if (match := USES.match(line))]
        found: list[str] = []
        while pending:
            where, target = pending.pop(0)
            directory = self._action_directory(workflow, where, target)
            if directory in found:
                continue
            found.append(directory)
            action = self._action_file(directory)
            nested = [line for line in self.sources.text(action).split("\n") if is_content(line)]
            pending.extend((action, match.group(1)) for line in nested if (match := USES.match(line)))
        return sorted(found)

    def _tracked_file(self, where: str, path: str) -> str:
        if "$" in path or path not in self.sources.tracked_set():
            raise ReaderError(f"{where} names {path}, which is no tracked file")
        return path

    def _words(self, where: str, text: str) -> list[str]:
        try:
            return shlex.split(text.rstrip("\\"))
        except ValueError as error:
            raise ReaderError(f"{where} has a build command that does not split as shell words: {error}") from error

    def _compose_file_options(self, where: str, text: str) -> list[str]:
        """Every file a `docker compose` command names with `-f` or `--file` before its subcommand, each of which it
        merges. After the subcommand `-f` means something else, such as `logs -f`. A command that continues on the
        next line before its subcommand raises, since a later file would be missed."""
        words = self._words(where, text)
        files: list[str] = []
        index = 0
        while index < len(words):
            word = words[index]
            if word.startswith("--file="):
                files.append(word.removeprefix("--file="))
            elif word in COMPOSE_FILE_OPTIONS or word in COMPOSE_VALUE_OPTIONS:
                if index + 1 == len(words):
                    raise ReaderError(f"{where} has a docker compose {word} with no value on its line")
                if word in COMPOSE_FILE_OPTIONS:
                    files.append(words[index + 1])
                index += 1
            elif not word.startswith("-"):
                return files
            index += 1
        if text.rstrip().endswith("\\"):
            raise ReaderError(f"{where} has a docker compose command whose options continue on the next line")
        return files

    def _compose_files(self, workflow: str, lines: list[str]) -> list[str]:
        named: list[str] = []
        for line in lines:
            env = COMPOSE_FILE_ENV.match(line)
            if env is not None:
                named.extend(env.group(1).split(":"))
            command = COMPOSE_COMMAND.search(line)
            if command is not None:
                named.extend(self._compose_file_options(workflow, command.group(1)))
        pending = [self._tracked_file(workflow, path.removeprefix("./")) for path in named]
        found: list[str] = []
        while pending:
            path = pending.pop(0)
            if path in found:
                continue
            found.append(path)
            pending.extend(self._extended_files(path))
        return sorted(found)

    def _extended_files(self, compose_file: str) -> list[str]:
        """The files that a compose file's services extend. Compose also merges `include:` files, which this reader
        does not follow, so a compose file with one raises."""
        lines = self.sources.text(compose_file).split("\n")
        directory = PurePosixPath(compose_file).parent
        extended: list[str] = []
        for index, line in enumerate(lines):
            stripped = line.split("#")[0].strip()
            key, colon, value = stripped.partition(":")
            # YAML may quote a key.
            key = key.strip().strip("'\"")
            if key == "include" and colon and indent_of(line) == 0:
                raise ReaderError(f"{compose_file} includes other compose files, which the reader does not follow")
            if key != "extends" or not colon:
                continue
            if value.strip():
                raise ReaderError(f"{compose_file} has an inline `extends:` on line {index + 1}, which is not read")
            for nested in nested_lines(lines, index):
                key, _, value = nested.split("#")[0].strip().partition(":")
                if key == "file" and value.strip():
                    path = (directory / value.strip().strip("'\"")).as_posix()
                    extended.append(self._tracked_file(compose_file, path))
        return extended

    def _package_directory(self, where: str, word: str) -> str:
        directory = PurePosixPath(word).as_posix().removeprefix("./")
        if "$" in directory or not any(path.startswith(f"{directory}/") for path in self.sources.tracked()):
            raise ReaderError(f"{where} builds a package from {word}, which is no tracked directory")
        return directory

    def _packages(self, workflow: str, lines: list[str]) -> list[str]:
        """A pip operand that starts with `./` is a local package, as is the `--prefix` directory of `npm ci`."""
        found: set[str] = set()
        for line in lines:
            pip = PIP_BUILD.search(line)
            if pip is not None:
                words = [word for word in self._words(workflow, pip.group(1)) if word.startswith("./")]
                found.update(self._package_directory(workflow, word) for word in words)
            npm = NPM_CI.search(line)
            if npm is not None:
                words = self._words(workflow, npm.group(1))
                prefixes = [words[index + 1] for index, word in enumerate(words[:-1]) if word == "--prefix"]
                found.update(self._package_directory(workflow, word) for word in prefixes)
        return sorted(found)

    def read(self, workflow: WorkflowText) -> WorkflowInputs:
        lines = [line for line in workflow.lines if is_content(line)]
        return WorkflowInputs(
            actions=tuple(self._actions(workflow.path, lines)),
            compose_files=tuple(self._compose_files(workflow.path, lines)),
            packages=tuple(self._packages(workflow.path, lines)),
        )
