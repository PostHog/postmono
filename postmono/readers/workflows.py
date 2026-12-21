"""Reads workflows in GitHub Actions syntax as text: one job's lines, what a workflow reads from the checkout besides
the code it tests, and which tracked files each workflow and composite action names.

These readers keep the file's comments, which a YAML parser drops, so a repo can mark a line for its own reader. Each
finds a block by its indentation and refuses what it does not understand, so a workflow edit can never make a reader
return less. The path gates read the same files parsed, in `postmono.pathgates.workflows`.
"""

import re
import json
import shlex
import posixpath
from dataclasses import dataclass
from fnmatch import fnmatchcase
from functools import cached_property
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
NPM_PREFIX = "--prefix"
ACTION_FILES = ("action.yml", "action.yaml")
# Depot runs a `./.github/actions/<name>` step of a workflow under .depot/ from `.depot/actions/<name>`.
DEPOT_WORKFLOWS = ".depot/"
GITHUB_ACTIONS = ".github/actions/"
DEPOT_ACTIONS = ".depot/actions/"
# The one expression a working directory may hold: it names the checkout root, the default.
WORKSPACE = "${{ github.workspace }}"
# The workflow and composite action files of GitHub Actions and Depot CI.
WORKFLOW_FILE = re.compile(r"(?:\.github|\.depot)/workflows/[^/]+\.ya?ml")
ACTION_FILE = re.compile(r"(?:\.github|\.depot)/actions/.+/action\.ya?ml")
# How a command spells the checkout root in front of a repo path.
WORKSPACE_PREFIXES = (
    "${{ github.workspace }}/",
    "$GITHUB_WORKSPACE/",
    "${GITHUB_WORKSPACE}/",
    "$env:GITHUB_WORKSPACE/",
)
# A run of the characters a repo path or a shell glob over one is written with. Quotes, `$`, `=`, `:`, `,` and
# brackets end it, so `require('./a.js')`, `--file=a.yml` and `"$X/a"` each leave the path, or a word no file has.
PATH_WORD = re.compile(r"[\w./@+*?-]+")
# A shell comment, or a quoted string or an escape before one, where a `#` is text. A quote that does not close on its
# line, such as an apostrophe or a string over several lines, keeps the rest of the line: a word too many only claims
# more lanes.
QUOTED_OR_COMMENT = re.compile(r"""\\.|'[^']*(?:'|$)|"(?:\\.|[^"\\])*(?:"|$)|(?<!\S)#.*""")
# A quoted YAML scalar, and a comment after it.
QUOTED_SCALAR = re.compile(r"""('(?:[^']|'')*'|"(?:\\.|[^"\\])*")(?:\s+#.*)?""")
SHELL_GLOB = re.compile(r"[*?]")
# The subscript of `${flags[*]}`, whose `*` is no glob.
ARRAY_VALUES = "[*]"


def indent_of(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def is_content(line: str) -> bool:
    stripped = line.strip()
    return bool(stripped) and not stripped.startswith("#")


def joined_lines(lines: list[str]) -> list[tuple[int, str]]:
    """The lines with each shell continuation, a line that ends in `\\`, joined to the line after it, each with the
    index of its first line."""
    joined: list[tuple[int, str]] = []
    pending = ""
    start = 0
    for index, line in enumerate(lines):
        if not pending:
            start = index
        if line.rstrip().endswith("\\"):
            pending += line.rstrip().removesuffix("\\") + " "
            continue
        joined.append((start, pending + line))
        pending = ""
    if pending:
        joined.append((start, pending))
    return joined


def nested_lines(lines: list[str], start: int) -> list[str]:
    """The lines nested under `lines[start]`: every following line until a content line indented no deeper."""
    base = indent_of(lines[start])
    block: list[str] = []
    for line in lines[start + 1 :]:
        if is_content(line) and indent_of(line) <= base:
            break
        block.append(line)
    return block


def is_item(line: str) -> bool:
    """Whether the line starts a YAML list item, such as a step."""
    stripped = line.lstrip()
    return stripped == "-" or stripped.startswith("- ")


def key_of(line: str) -> str:
    """The YAML key the line sets, without a list dash or quotes, or `""` for a line that sets none."""
    text = line.strip()
    if is_item(line):
        text = text[1:].strip()
    key, colon, _ = text.partition(":")
    return key.strip().strip("'\"") if colon else ""


class YamlLines:
    """The content lines of one YAML file, walked by their indentation."""

    def __init__(self, lines: list[str]) -> None:
        self.lines = lines

    def parent(self, index: int) -> int | None:
        """The line that holds `lines[index]`. A list item's holder may sit at the item's own indent, as in
        `steps:` followed by `- run: x` at the same column."""
        indent = indent_of(self.lines[index])
        item = is_item(self.lines[index])
        for back in range(index - 1, -1, -1):
            other = self.lines[back]
            if indent_of(other) < indent or (item and indent_of(other) == indent and not is_item(other)):
                return back
        return None

    def chain(self, index: int) -> list[int]:
        """`index` and every line that holds it, innermost first."""
        chain = [index]
        parent = self.parent(index)
        while parent is not None:
            chain.append(parent)
            parent = self.parent(parent)
        return chain

    def child(self, index: int, key: str) -> int | None:
        """The line of the key `key` directly under `lines[index]`, or None. A list item's own first key counts."""
        line = self.lines[index]
        nested = range(index + 1, index + 1 + len(nested_lines(self.lines, index)))
        candidates = [index] if is_item(line) else []
        if is_item(line):
            after_dash = line.lstrip()[1:]
            column = indent_of(line) + 1 + len(after_dash) - len(after_dash.lstrip(" "))
        elif nested:
            column = indent_of(self.lines[nested[0]])
        else:
            return None
        candidates += [child for child in nested if indent_of(self.lines[child]) == column]
        return next((child for child in candidates if key_of(self.lines[child]) == key), None)


@dataclass(frozen=True)
class CommandFile:
    """A file whose steps run commands: a workflow, whose jobs and top level may set `defaults.run`, or a composite
    action, where only a step sets its working directory."""

    path: str
    lines: list[str]
    workflow: bool

    def _literal_directory(self, line: str) -> str:
        """The repo directory a `working-directory:` line names, `""` for the checkout root. A block value, an
        expression or a path outside the repo cannot be read as a literal path, so it raises."""
        value = line.split(" #")[0].partition(":")[2].strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        if value == WORKSPACE:
            return ""
        refusal = ReaderError(
            f"{self.path} runs a command in working-directory {value!r}, which is no literal repo path"
        )
        if not value or value[0] in "|>" or "$" in value:
            raise refusal
        directory = posixpath.normpath(value)
        if directory.startswith("..") or directory.startswith("/"):
            raise refusal
        return "" if directory == "." else directory

    def _default_directory(self, yaml: YamlLines, defaults: int | None) -> int | None:
        """The `working-directory:` line of a `defaults:` block's `run:`, or None."""
        run = yaml.child(defaults, "run") if defaults is not None else None
        return yaml.child(run, "working-directory") if run is not None else None

    def working_directory(self, index: int) -> str:
        """The directory the step that holds `lines[index]` runs in: the step's `working-directory`, else its
        job's `defaults.run`, else the workflow's. A composite action takes no defaults."""
        yaml = YamlLines(self.lines)
        chain = yaml.chain(index)
        parents = list(zip(chain, chain[1:]))
        step = next((line for line, holder in parents if key_of(self.lines[holder]) == "steps"), None)
        found = yaml.child(step, "working-directory") if step is not None else None
        if found is not None:
            return self._literal_directory(self.lines[found])
        if not self.workflow:
            return ""
        job = next((line for line, holder in parents if indent_of(self.lines[holder]) == 0), None)
        job_defaults = yaml.child(job, "defaults") if job is not None else None
        top_level = [
            line for line, text in enumerate(self.lines) if indent_of(text) == 0 and key_of(text) == "defaults"
        ]
        for defaults in (job_defaults, *top_level):
            found = self._default_directory(yaml, defaults)
            if found is not None:
                return self._literal_directory(self.lines[found])
        return ""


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

    def _resolve(self, where: str, directory: str, path: str) -> str:
        """`path` as a command run in `directory` reads it, as a repo path."""
        resolved = posixpath.normpath(posixpath.join(directory, path))
        if resolved.startswith("..") or resolved.startswith("/"):
            raise ReaderError(f"{where} names {path} from {directory or 'the checkout root'}, which is no repo path")
        return resolved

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

    def _compose_files(self, files: list[CommandFile]) -> list[str]:
        """The compose files that the `COMPOSE_FILE` variable and each command's file options name, from the working
        directory of the step that sets or runs them. A command with neither reads Compose's default files, found from
        its working directory, which this reader does not follow, so it raises."""
        named: list[tuple[str, str]] = []
        for file in files:
            for index, line in enumerate(file.lines):
                env = COMPOSE_FILE_ENV.match(line)
                if env is not None:
                    directory = file.working_directory(index)
                    named += [
                        (file.path, self._resolve(file.path, directory, path)) for path in env.group(1).split(":")
                    ]
        from_env = bool(named)
        for file in files:
            for index, line in enumerate(file.lines):
                command = COMPOSE_COMMAND.search(line)
                if command is None:
                    continue
                options = self._compose_file_options(file.path, command.group(1))
                if not options and not from_env:
                    raise ReaderError(
                        f"{file.path} runs docker compose without a compose file, which the reader does not find"
                    )
                directory = file.working_directory(index) if options else ""
                named += [(file.path, self._resolve(file.path, directory, path)) for path in options]
        pending = [self._tracked_file(where, path) for where, path in named]
        found: list[str] = []
        while pending:
            path = pending.pop(0)
            if path in found:
                continue
            found.append(path)
            pending.extend(self._extended_files(path))
        return sorted(found)

    def _root_indent(self, compose_file: str, lines: list[str]) -> int:
        """The indentation of the document's top-level keys. A flow mapping, such as `{include: [a.yml]}`, has no
        key lines to find, so it raises."""
        for line in lines:
            stripped = line.split("#")[0].strip()
            if not stripped or stripped == "---":
                continue
            if stripped.startswith("{"):
                raise ReaderError(f"{compose_file} is a flow mapping, which the reader does not read")
            return indent_of(line)
        return 0

    def _extended_files(self, compose_file: str) -> list[str]:
        """The files that a compose file's services extend. Compose also merges `include:` files, which this reader
        does not follow, so a compose file with one raises."""
        lines = self.sources.text(compose_file).split("\n")
        directory = PurePosixPath(compose_file).parent
        root_indent = self._root_indent(compose_file, lines)
        extended: list[str] = []
        for index, line in enumerate(lines):
            stripped = line.split("#")[0].strip()
            key, colon, value = stripped.partition(":")
            # YAML may quote a key.
            key = key.strip().strip("'\"")
            if key == "include" and colon and indent_of(line) == root_indent:
                raise ReaderError(f"{compose_file} includes other compose files, which the reader does not follow")
            if key != "extends" or not colon:
                continue
            if value.strip():
                raise ReaderError(f"{compose_file} has an inline `extends:` on line {index + 1}, which is not read")
            for nested in nested_lines(lines, index):
                key, _, value = nested.split("#")[0].strip().partition(":")
                if key.strip().strip("'\"") == "file" and value.strip():
                    path = (directory / value.strip().strip("'\"")).as_posix()
                    extended.append(self._tracked_file(compose_file, path))
        return extended

    def _package_directory(self, where: str, working_directory: str, word: str) -> str:
        directory = self._resolve(where, working_directory, word)
        if "$" in directory or not any(path.startswith(f"{directory}/") for path in self.sources.tracked()):
            raise ReaderError(f"{where} builds a package from {word}, which is no tracked directory")
        return directory

    def _npm_prefixes(self, words: list[str]) -> list[str]:
        prefixes = [words[index + 1] for index, word in enumerate(words[:-1]) if word == NPM_PREFIX]
        prefixes.extend(word.removeprefix(f"{NPM_PREFIX}=") for word in words if word.startswith(f"{NPM_PREFIX}="))
        return prefixes

    def _packages(self, files: list[CommandFile]) -> list[str]:
        """A pip operand that starts with `./` is a local package, as is the `--prefix` directory of `npm ci`, each
        from the working directory of its step. A command that continues on the next line is read whole."""
        found: set[str] = set()
        for file in files:
            for index, line in joined_lines(file.lines):
                pip = PIP_BUILD.search(line)
                npm = NPM_CI.search(line)
                if pip is None and npm is None:
                    continue
                words = [word for word in self._words(file.path, pip.group(1)) if word.startswith("./")] if pip else []
                words += self._npm_prefixes(self._words(file.path, npm.group(1))) if npm else []
                if not words:
                    continue
                directory = file.working_directory(index)
                found.update(self._package_directory(file.path, directory, word) for word in words)
        return sorted(found)

    def read(self, workflow: WorkflowText) -> WorkflowInputs:
        """Composite actions run their steps in the same checkout, so their commands count as the workflow's."""
        lines = [line for line in workflow.lines if is_content(line)]
        actions = self._actions(workflow.path, lines)
        files = [CommandFile(workflow.path, lines, workflow=True)]
        for directory in actions:
            action = self._action_file(directory)
            action_lines = [line for line in self.sources.text(action).split("\n") if is_content(line)]
            files.append(CommandFile(action, action_lines, workflow=False))
        compose_files = self._compose_files(files)
        packages = self._packages(files)
        return WorkflowInputs(actions=tuple(actions), compose_files=tuple(compose_files), packages=tuple(packages))


@dataclass(frozen=True)
class RunLine:
    """One line of a `run:` value."""

    # The line as the shell reads it, without the YAML key or quotes.
    text: str
    # The directory it runs in, `""` for the checkout root, or None for one that is no literal repo path.
    directory: str | None


class WorkflowConsumers:
    """Which tracked files each workflow and composite action names, as a `consumers` lane fact states it: the files
    whose change can change what the workflow's jobs do."""

    def __init__(self, sources: RepoSources) -> None:
        self.sources = sources
        self._found: dict[tuple[str, bool], list[str]] = {}

    def _files(self) -> list[str]:
        return [
            path
            for path in self.sources.tracked()
            if WORKFLOW_FILE.fullmatch(path) is not None or ACTION_FILE.fullmatch(path) is not None
        ]

    def _unquoted(self, file: str, scalar: str) -> str:
        """The text of a quoted YAML scalar. JSON has the double-quoted escapes a command needs, and any other raises."""
        match = QUOTED_SCALAR.fullmatch(scalar)
        if match is None:
            raise ReaderError(f"{file} has a quoted run value that does not read as one YAML string: {scalar}")
        quoted = match.group(1)
        if quoted.startswith("'"):
            return quoted[1:-1].replace("''", "'")
        try:
            return json.loads(quoted)
        except ValueError as error:
            raise ReaderError(f"{file} has a quoted run value with an escape that is not read: {scalar}") from error

    def _directory(self, file: CommandFile, index: int) -> str | None:
        try:
            return file.working_directory(index)
        except ReaderError:
            return None

    def _run_lines(self, file: CommandFile) -> dict[int, RunLine]:
        """Each line of a `run:` value by its index. A quoted value is one line, at its key."""
        found: dict[int, RunLine] = {}
        for index, line in enumerate(file.lines):
            if index in found or key_of(line) != "run":
                continue
            # Counted from the key, since a step's other keys sit deeper than the dash of a `- run:`.
            key_line = " " * (len(line) - len(line.lstrip(" -"))) + "run:"
            nested = nested_lines([key_line, *file.lines[index + 1 :]], 0)
            value = [line.partition(":")[2], *nested]
            if not value[0].strip() and nested and key_of(nested[0]):
                # The `run:` of a `defaults:` block, or a job of that name.
                continue
            directory = self._directory(file, index)
            scalar = " ".join(part.strip() for part in value).strip()
            if scalar.startswith(("'", '"')):
                value = [self._unquoted(file.path, scalar), *[""] * (len(value) - 1)]
            found.update((index + offset, RunLine(text, directory)) for offset, text in enumerate(value))
        return found

    def _trigger_lines(self, lines: list[str]) -> set[int]:
        """The index of each line of the top-level `on:` block. Its paths say when the workflow starts, which the path
        gates read, not what its jobs read."""
        found: set[int] = set()
        for index, line in enumerate(lines):
            if indent_of(line) == 0 and key_of(line) == "on":
                found.update(range(index, index + 1 + len(nested_lines(lines, index))))
        return found

    @cached_property
    def _by_name(self) -> dict[str, list[str]]:
        """The tracked files by their last path segment."""
        by_name: dict[str, list[str]] = {}
        for path in self.sources.tracked():
            by_name.setdefault(path.rpartition("/")[2], []).append(path)
        return by_name

    def _matches(self, pattern: str, anywhere: bool) -> list[str]:
        """The tracked files a path or shell glob matches from the checkout root, or from any directory: `*` and `?`
        stay within one path segment."""
        if (pattern, anywhere) not in self._found:
            parts = pattern.split("/")
            is_glob = SHELL_GLOB.search(parts[-1]) is not None
            candidates = self.sources.tracked() if is_glob else self._by_name.get(parts[-1], [])
            found = []
            for path in candidates:
                names = path.split("/")
                if len(names) < len(parts) or (len(names) > len(parts) and not anywhere):
                    continue
                if all(fnmatchcase(name, part) for name, part in zip(names[-len(parts) :], parts)):
                    found.append(path)
            self._found[pattern, anywhere] = found
        return self._found[pattern, anywhere]

    def _files_named(self, word: str, directory: str | None) -> set[str]:
        """The tracked files a word names from `directory` or from the checkout root. The root always counts, since a
        command may change to it, and `hashFiles` and git read paths from it. An unknown directory could be any, so the
        word names each file it matches below one: that claims too much, where a skipped word would claim too little."""
        if directory is None and not word.startswith("/"):
            return set(self._matches(posixpath.normpath(word).replace("../", ""), anywhere=True))
        paths = {posixpath.normpath(word.lstrip("/"))}
        if directory and not word.startswith("/"):
            paths.add(posixpath.normpath(posixpath.join(directory, word)))
        if SHELL_GLOB.search(word) is not None:
            return {file for path in paths for file in self._matches(path, anywhere=False)}
        return paths & self.sources.tracked_set()

    def _uses_target(self, file: str, target: str) -> str:
        """The local action directory or reusable workflow a `uses: ./<target>` step runs. Depot runs a
        `./.github/actions/<name>` step of a file under .depot/ from `.depot/actions/<name>`."""
        path = PurePosixPath(target).as_posix()
        if file.startswith(DEPOT_WORKFLOWS) and path.startswith(GITHUB_ACTIONS):
            path = DEPOT_ACTIONS + path.removeprefix(GITHUB_ACTIONS)
        tracked = self.sources.tracked_set()
        if path in tracked or any(f"{path}/{name}" in tracked for name in ACTION_FILES):
            return path
        raise ReaderError(f"{file} uses ./{target}, which is no tracked action or workflow")

    def _words(self, line: str) -> list[tuple[str, bool]]:
        """The words of a line that could be repo paths, one that starts at the checkout root with a leading `/`, and
        whether a quote or a brace touches it. The shell expands no glob in quotes, where a tool such as a formatter
        reads the pattern, nor one that is only part of a word."""
        text = QUOTED_OR_COMMENT.sub(lambda match: "" if match.group(0).startswith("#") else match.group(0), line)
        for prefix in WORKSPACE_PREFIXES:
            text = text.replace(prefix, " /")
        text = text.replace(ARRAY_VALUES, "")
        words = []
        for match in PATH_WORD.finditer(text):
            touched = text[match.start() - 1 : match.start()] + text[match.end() : match.end() + 1]
            words.append((match.group(0), any(mark in touched for mark in "'\"{},")))
        return words

    def _named(self, path: str) -> set[str]:
        """What one file names outside its triggers: the target of each `uses: ./` step, each word that is a tracked
        file, and in a `run:` value, whose words may start at its working directory, each shell glob's tracked files. A
        word that names a directory, as a lint or a checkout list does, names nothing, since it would make every file
        below it a consumer's."""
        lines = [line for line in self.sources.text(path).split("\n") if is_content(line)]
        file = CommandFile(path, lines, workflow=WORKFLOW_FILE.fullmatch(path) is not None)
        run_lines = self._run_lines(file)
        trigger_lines = self._trigger_lines(lines)
        named: set[str] = set()
        for index, line in enumerate(lines):
            if index in trigger_lines:
                continue
            run = run_lines.get(index)
            uses = USES.match(line) if run is None else None
            if uses is not None:
                named.add(self._uses_target(path, uses.group(1)))
                continue
            for word, touched in self._words(line if run is None else run.text):
                if SHELL_GLOB.search(word) is None or (run is not None and not touched):
                    named.update(self._files_named(word, "" if run is None else run.directory))
        named.discard(path)
        return named

    def consumers(self) -> dict[str, list[str]]:
        """Each tracked file or local action directory a workflow or composite action names, with the files that name
        it, both sorted. A `uses: ./` step whose target is no tracked action directory or file raises."""
        consumers: dict[str, set[str]] = {}
        for file in self._files():
            for path in self._named(file):
                consumers.setdefault(path, set()).add(file)
        return {path: sorted(consumers[path]) for path in sorted(consumers)}
