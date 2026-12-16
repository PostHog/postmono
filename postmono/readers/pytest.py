"""What pytest collects: the test file names and plugin modules its config sets, which units hold no test module, and
the paths a command line passes to it."""

import re
import shlex
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import PurePosixPath

from postmono.paths import is_under
from postmono.readers.checkout import ReaderError, RepoSources

# pytest's default when no config sets python_files.
DEFAULT_PYTHON_FILES = ("test_*.py", "*_test.py")
ROOT_CONFIG = "pytest.ini"
CONFIG_NAMES = ("pytest.ini", "tox.ini", "setup.cfg", "pyproject.toml")
# pytest loads the conftest.py of its rootdir, where pytest.ini sits, for every run below it.
ROOT_CONFTEST = "conftest.py"
TEST_DIRECTORIES = ("test", "tests")
IGNORE_FLAG = "--ignore="
# A bash array assignment, `NAME=(word ...)`, on one line, with an optional trailing comment.
SHELL_ARRAY = re.compile(r"^\s*([A-Z_]+)=\(([^()#]*)\)\s*(?:#.*)?$")
# A `$NAME` or `${...}` expansion, which reads a variable. Any other mention of an array's name may change it.
SHELL_EXPANSION = re.compile(r"\$\{[^}]*\}|\$[A-Za-z_][A-Za-z0-9_]*")
# `eval`, `source` or `.` as a command: shell code this reader does not see, which may set any variable.
UNSEEN_CODE = re.compile(r"(?:^|[\s;&|(`])(?:eval|source)(?=\s|$)|(?:^|[;&|(`])\s*\.(?=\s|$)")
# `"${NAME[@]}"` after shlex: the one indirection a pytest line may use, since the array's literal assignment names
# exactly the words it expands to.
ARRAY_EXPANSION = re.compile(r"^\$\{([A-Z_]+)\[@\]\}$")
# pytest options whose value is the next word when written without `=`, so that word is no target.
VALUE_OPTIONS = frozenset(
    (
        "-k",
        "-m",
        "-p",
        "-n",
        "-c",
        "-o",
        "-W",
        "--ignore",
        "--ignore-glob",
        "--deselect",
        "--rootdir",
        "--confcutdir",
        "--basetemp",
        "--durations",
        "--maxfail",
        "--tb",
        "--log-level",
        "--dist",
        "--reruns",
        "--config-file",
        "--junitxml",
        "--junit-xml",
        "--log-file",
        "--log-cli-level",
        "--override-ini",
        "--import-mode",
        "--capture",
    )
)
# After this word every word is an operand, an option-like one included.
END_OF_OPTIONS = "--"
# Characters that make a shell word expand to something other than its own text.
EXPANDING = set("$`*?[{")
# The characters of shell operators such as `&&`, `;`, `|` and `>`, which end a command's arguments.
SHELL_OPERATOR_CHARACTERS = frozenset("();<>|&")


@dataclass(frozen=True)
class PytestConfig:
    python_files: tuple[str, ...]
    # Repo paths of the modules `-p <module>` loads, which run before any test or conftest.
    plugin_files: tuple[str, ...]
    # Every tracked config the reader parses, pytest.ini first. A broken one makes the reader raise.
    config_files: tuple[str, ...]
    # The rootdir conftest.py, when it is tracked.
    root_conftest: tuple[str, ...]
    # The root config's addopts as written, for a caller that refuses an option it cannot follow.
    addopts: str = ""

    def test_globs(self) -> list[str]:
        return [f"**/{pattern}" for pattern in self.python_files]


class PytestConfigReader:
    """Reads the root pytest.ini and refuses a config whose test files it cannot name exactly.

    A nested config that sets its own python_files is accepted only when its directory holds no file the root patterns
    match, since pytest would read that tree with other patterns and the root globs would misname its tests.
    """

    def __init__(self, sources: RepoSources) -> None:
        self.sources = sources

    def _root_section(self) -> dict[str, str]:
        if not self.sources.is_file(ROOT_CONFIG):
            raise ReaderError(f"the root {ROOT_CONFIG} is missing or has no [pytest] section")
        parser = self.sources.ini(ROOT_CONFIG)
        if not parser.has_section("pytest"):
            raise ReaderError(f"the root {ROOT_CONFIG} is missing or has no [pytest] section")
        return dict(parser["pytest"])

    def _plugins(self, addopts: str) -> list[str]:
        try:
            tokens = shlex.split(addopts)
        except ValueError as error:
            raise ReaderError(f"cannot split {ROOT_CONFIG} addopts: {error}") from error
        modules: list[str] = []
        for index, token in enumerate(tokens):
            if token == "-p":
                if index + 1 == len(tokens):
                    raise ReaderError(f"{ROOT_CONFIG} addopts ends with -p and no module")
                name = tokens[index + 1]
            elif token.startswith("-p") and not token.startswith("--"):
                name = token[2:]
            else:
                continue
            if not name.startswith("no:"):
                modules.append(name)
        return modules

    def _module_file(self, module: str, pythonpath: list[str]) -> str:
        relative = PurePosixPath(*module.split("."))
        for directory in pythonpath:
            for candidate in (relative.with_suffix(".py"), relative / "__init__.py"):
                path = PurePosixPath(directory) / candidate
                if self.sources.is_file(path.as_posix()):
                    return path.as_posix().removeprefix("./")
        raise ReaderError(f"pytest plugin {module!r} resolves to no file on pythonpath {' '.join(pythonpath)}")

    def _nested_python_files(self, path: str) -> bool:
        if PurePosixPath(path).name == "pyproject.toml":
            data = self.sources.toml(path)
            return "python_files" in data.get("tool", {}).get("pytest", {}).get("ini_options", {})
        parser = self.sources.ini(path)
        return any(parser.has_option(name, "python_files") for name in ("pytest", "tool:pytest"))

    def _check_nested(self, python_files: tuple[str, ...]) -> list[str]:
        """Refuses a nested config whose own python_files would misname root tests, and returns every nested config."""
        tracked = self.sources.tracked()
        configs = [path for path in tracked if PurePosixPath(path).name in CONFIG_NAMES and path != ROOT_CONFIG]
        for config in configs:
            if not self._nested_python_files(config):
                continue
            directory = PurePosixPath(config).parent
            prefix = "" if directory == PurePosixPath(".") else f"{directory}/"
            for path in tracked:
                if path.startswith(prefix) and any(PurePosixPath(path).match(pattern) for pattern in python_files):
                    raise ReaderError(
                        f"{config} sets its own python_files, but {path} in its tree matches the root's patterns"
                    )
        return configs

    def read(self) -> PytestConfig:
        section = self._root_section()
        python_files = tuple(section.get("python_files", "").split()) or DEFAULT_PYTHON_FILES
        addopts = section.get("addopts", "")
        pythonpath = section.get("pythonpath", "").split() or ["."]
        plugins = [self._module_file(module, pythonpath) for module in self._plugins(addopts)]
        nested = self._check_nested(python_files)
        conftest = (ROOT_CONFTEST,) if ROOT_CONFTEST in self.sources.tracked_set() else ()
        return PytestConfig(
            python_files=python_files,
            plugin_files=tuple(plugins),
            config_files=(ROOT_CONFIG, *nested),
            root_conftest=conftest,
            addopts=addopts,
        )


class TestlessUnits:
    """Which units under one parent directory hold no test module, so a runner gives them no job."""

    # A class whose name starts with Test, which pytest would try to collect from a test module that imports it.
    __test__ = False

    def __init__(self, python_files: tuple[str, ...], test_directories: tuple[str, ...] = TEST_DIRECTORIES) -> None:
        self.python_files = python_files
        self.test_directories = test_directories

    def _is_test(self, file: PurePosixPath) -> bool:
        return any(PurePosixPath(file.name).full_match(pattern) for pattern in self.python_files)

    @staticmethod
    def _skipped(file: PurePosixPath, skipped: Iterable[str], skipped_in_unit: Iterable[str]) -> bool:
        if len(file.parts) > 2 and file.parts[1] in skipped_in_unit:
            return True
        return any(is_under(file.as_posix(), subtree) for subtree in skipped)

    def testless(
        self, parent: str, tracked: list[str], skipped: tuple[str, ...] = (), skipped_in_unit: tuple[str, ...] = ()
    ) -> list[str]:
        """The units under `parent` with no test module that the run collects, from every tracked repo path. A
        `python_files` pattern with a `/`, which pytest matches against the whole path, raises ReaderError.

        `skipped` lists subtrees, relative to `parent`, that the run does not collect, and `skipped_in_unit` names
        directories directly inside each unit that it does not collect. A unit with Python under a test directory but
        no test module raises ReaderError: a new naming layout would read as testless and drop the unit's job.
        """
        if any("/" in pattern for pattern in self.python_files):
            raise ReaderError(f"python_files {self.python_files} has a path pattern, which the reader does not match")
        files_by_unit: dict[str, list[PurePosixPath]] = {}
        for path in tracked:
            if not path.startswith(f"{parent}/"):
                continue
            relative = PurePosixPath(path).relative_to(parent)
            if len(relative.parts) < 2:
                continue
            files_by_unit.setdefault(relative.parts[0], []).append(relative)
        testless: list[str] = []
        for unit, files in sorted(files_by_unit.items()):
            collected = [file for file in files if not self._skipped(file, skipped, skipped_in_unit)]
            if any(self._is_test(file) for file in collected):
                continue
            if any(file.suffix == ".py" and set(file.parts[1:-1]) & set(self.test_directories) for file in collected):
                raise ReaderError(f"{parent}/{unit} has Python under a test directory but no test module")
            testless.append(unit)
        return testless


@dataclass(frozen=True)
class Operands:
    """The words of a pytest command that are no option and no value of one, and the words that follow an option
    this reader does not know without `=`, which may be its value or an operand."""

    known: tuple[str, ...]
    ambiguous: tuple[str, ...]

    @classmethod
    def of(cls, words: list[str]) -> "Operands":
        known: list[str] = []
        ambiguous: list[str] = []
        for index, word in enumerate(words):
            if word == END_OF_OPTIONS:
                known += words[index + 1 :]
                break
            if word.startswith("-"):
                continue
            previous = words[index - 1] if index > 0 else ""
            if previous in VALUE_OPTIONS:
                continue
            if previous.startswith("-") and "=" not in previous:
                ambiguous.append(word)
                continue
            known.append(word)
        return cls(known=tuple(known), ambiguous=tuple(ambiguous))


def normal_path(word: str) -> str:
    """A path operand as a repo path: no `./` and no trailing slash."""
    return PurePosixPath(word).as_posix().removeprefix("./")


def literal_words(text: str, where: str) -> list[str]:
    """The shell words of `text`, refused when any could expand to something other than its own text."""
    if EXPANDING & set(text):
        raise ReaderError(f"{where} is not a literal: {text!r}")
    try:
        return shlex.split(text, comments=True)
    except ValueError as error:
        raise ReaderError(f"{where} does not split as shell words: {error}") from error


@dataclass(frozen=True)
class PytestTargets:
    """The paths each run of one pytest command passes as targets, and the subtrees every run ignores."""

    targets: dict[str, tuple[str, ...]]
    ignored: tuple[str, ...]

    @classmethod
    def from_words(cls, runs: dict[str, list[str]], ignores: list[str], where: str) -> "PytestTargets":
        """Reads each run's arguments, whose operands are its targets, and the `--ignore=` arguments the runs share.
        A run with no target, a word that may be an option's value or a target, or a shared argument that is no
        `--ignore=`, raises ReaderError."""
        targets: dict[str, tuple[str, ...]] = {}
        for run, words in runs.items():
            found = Operands.of(words)
            if found.ambiguous:
                raise ReaderError(f"{where}: the {run} arguments hold {found.ambiguous[0]!r} after an unknown option")
            targets[run] = tuple(normal_path(word) for word in found.known)
            if not targets[run]:
                raise ReaderError(f"{where}: the {run} arguments name no target")
        ignored: list[str] = []
        for word in ignores:
            if not word.startswith(IGNORE_FLAG):
                raise ReaderError(f"{where}: the ignores hold {word!r}, which is no {IGNORE_FLAG}")
            ignored.append(normal_path(word.removeprefix(IGNORE_FLAG)))
        return cls(targets=targets, ignored=tuple(ignored))

    def targeted(self, path: str) -> bool:
        """Whether a run names the subtree, or a path inside it, as a target. A target above it does not count: the
        ignores cancel it in the runs that share them."""
        return any(is_under(target, path) for targets in self.targets.values() for target in targets)

    def target_roots(self) -> list[str]:
        """Every run's targets, less the ones that sit inside another target."""
        every = {target for targets in self.targets.values() for target in targets}
        return sorted(target for target in every if not any(is_under(target, other) for other in every - {target}))

    def ignored_elsewhere(self) -> list[str]:
        """The ignored subtrees that no run targets."""
        return sorted(path for path in self.ignored if not self.targeted(path))


class PytestCommandLines:
    """The paths that lines of shell pass to pytest: the literal operands of each line that starts with `pytest `,
    plus the literal words of a `NAME=(...)` array that such a line expands whole as `"${NAME[@]}"`, as its last
    assignment above the line sets it.

    An array no pytest line expands proves nothing. A later line that names the array outside an expansion, such as a
    scalar `A=x`, `A+=(...)`, `unset A` or `read -a A`, or that runs `eval`, `source` or `.`, may change its words, so
    from there on it expands to nothing, as an array whose assignment the reader cannot read does. A word after an
    option it does not know may be that option's value and counts as no target, and so does any other operand with a
    `$`. A shell operator such as `&&`, `;` or `|` ends the pytest command, and each line's words are read alone, so
    the list can only be shorter than what runs, never longer.
    """

    def __init__(self, lines: list[str]) -> None:
        self.lines = lines

    @staticmethod
    def _words(text: str) -> list[str]:
        try:
            return shlex.split(text, comments=True)
        except ValueError:
            return []

    @staticmethod
    def _command_words(text: str) -> list[str]:
        """The words of the command that `text` starts with: the words after a shell operator belong to another
        program."""
        lexer = shlex.shlex(text, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        words: list[str] = []
        try:
            for word in lexer:
                if set(word) <= SHELL_OPERATOR_CHARACTERS:
                    break
                words.append(word)
        except ValueError:
            return []
        return words

    @staticmethod
    def _changed_arrays(text: str, names: Iterable[str]) -> list[str]:
        """The names among `names` that the line `text` may change: each one it names outside an expansion, and all of
        them when it runs code this reader does not see."""
        bare = SHELL_EXPANSION.sub("", text)
        if UNSEEN_CODE.search(bare):
            return list(names)
        return [name for name in names if re.search(rf"(?<![A-Za-z0-9_]){re.escape(name)}(?![A-Za-z0-9_])", bare)]

    def targets(self) -> list[str]:
        arrays: dict[str, list[str]] = {}
        targets: list[str] = []
        for line in self.lines:
            stripped = line.strip()
            array = SHELL_ARRAY.match(stripped)
            if array is not None:
                arrays[array.group(1)] = self._words(array.group(2))
                continue
            if stripped.startswith("pytest "):
                words: list[str] = []
                for word in self._command_words(stripped.removeprefix("pytest ").rstrip("\\")):
                    expansion = ARRAY_EXPANSION.match(word)
                    words.extend(arrays.get(expansion.group(1), []) if expansion is not None else [word])
                targets.extend(normal_path(word) for word in Operands.of(words).known if "$" not in word)
            for name in self._changed_arrays(stripped, list(arrays)):
                del arrays[name]
        return targets
