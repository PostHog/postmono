import json
import bisect
import hashlib
import subprocess
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

from postmono.config import Config, ConfigError
from postmono.globs import GlobSet
from postmono.paths import is_repo_path

C_ESCAPES = {"a": 7, "b": 8, "t": 9, "n": 10, "v": 11, "f": 12, "r": 13, '"': 34, "\\": 92}
# The statuses `git diff --name-status --no-renames` gives for two commits. R and C lines carry two paths, U, X and B
# need a merge, a git bug or -B, so a line with any other status was not written by that command.
DIFF_STATUSES = ("A", "M", "D", "T")


class InputError(Exception):
    """An input the planner cannot read. The caller writes no plan, and CI falls back to its full run."""


@dataclass(frozen=True)
class ChangeSet:
    files: tuple[str, ...]
    deleted: frozenset[str]


class ChangeReader:
    """Reads `git diff --name-status --no-renames`: a rename counts as a deletion plus an addition.

    A diff file holds git's text output, where unusual names come quoted. `from_git` reads `-z` output, which never
    quotes a name.
    """

    def from_git(self, root: Path, base: str, head: str) -> ChangeSet:
        command = ["git", "diff", "--name-status", "--no-renames", "-z", base, head]
        try:
            # Read as bytes: text mode would turn a carriage return in a path into a line feed.
            output = subprocess.run(command, cwd=root, capture_output=True, check=True).stdout.decode("utf-8")
        except (OSError, ValueError, subprocess.CalledProcessError) as error:
            # A ValueError is a path that is not UTF-8.
            raise InputError(f"cannot diff {base}..{head}: {error}") from error
        fields = [item for item in output.split("\0") if item]
        if len(fields) % 2 != 0:
            raise InputError("git diff output has a status without a path")
        return self._build(list(zip(fields[0::2], fields[1::2])))

    def _unquote(self, file: str) -> str:
        """Decodes a path the way git quotes it without `-z`: a name with a control character, a quote, a backslash or
        a non-ASCII byte comes in double quotes, with C escapes and three-digit octal bytes of its UTF-8 encoding.

        A quoted name that does not decode raises InputError. Read as written, it would match no glob and run nothing.
        """
        if not file.startswith('"'):
            return file
        if len(file) < 3 or not file.endswith('"'):
            raise InputError(f"diff path {file!r} has no closing quote or no name")
        body = file[1:-1]
        decoded = bytearray()
        index = 0
        while index < len(body):
            char = body[index]
            if char == '"':
                raise InputError(f"diff path {file!r} has an unescaped quote")
            if char != "\\":
                decoded += char.encode()
                index += 1
                continue
            escape = body[index + 1 : index + 2]
            if escape in C_ESCAPES:
                decoded.append(C_ESCAPES[escape])
                index += 2
                continue
            digits = body[index + 1 : index + 4]
            if len(digits) == 3 and all(digit in "01234567" for digit in digits) and int(digits, 8) <= 0xFF:
                decoded.append(int(digits, 8))
                index += 4
                continue
            raise InputError(f"diff path {file!r} has an unknown escape at {body[index : index + 4]!r}")
        try:
            return decoded.decode("utf-8")
        except UnicodeDecodeError as error:
            raise InputError(f"diff path {file!r} is not UTF-8: {error}") from error

    def from_file(self, path: Path) -> ChangeSet:
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, ValueError) as error:
            raise InputError(f"cannot read diff file {path}: {error}") from error
        return self.from_text(text)

    def from_text(self, text: str) -> ChangeSet:
        # git escapes every control character inside a quoted name, so "\n" is the only line break. splitlines() would
        # also break on U+0085 and U+2028, which git writes raw with core.quotePath=false.
        lines = text.split("\n")
        pairs: list[tuple[str, str]] = []
        for line in lines:
            if not line.strip():
                continue
            status, separator, file = line.partition("\t")
            if not separator or not file:
                raise InputError(f"diff line {line!r} is not '<status>\\t<path>'")
            # git quotes a name with a control character, so a raw one is a line git did not write, such as one
            # ending in the \r of a CRLF file. The tab of a rename line's second path is one too.
            if not file.startswith('"') and any(ord(char) < 32 or ord(char) == 127 for char in file):
                raise InputError(f"diff line {line!r} has more than one path or a control character in its path")
            pairs.append((status, self._unquote(file)))
        return self._build(pairs)

    def from_paths(self, path: Path) -> list[str]:
        """Reads one changed path per line, quoted as git quotes a name without `-z`, and refuses a path that the
        rules would misread, the same as a diff file's. A path is kept as written: trimmed, it would be another file.
        """
        try:
            lines = path.read_text(encoding="utf-8").split("\n")
        except (OSError, ValueError) as error:
            raise InputError(f"cannot read the changed files {path}: {error}") from error
        files = []
        for line in lines:
            if not line.strip():
                continue
            if not line.startswith('"') and any(ord(char) < 32 or ord(char) == 127 for char in line):
                raise InputError(f"changed path {line!r} has a control character")
            file = self._unquote(line)
            if not is_repo_path(file):
                raise InputError(f"changed path {file!r} is no relative path inside the repo")
            files.append(file)
        if not files:
            raise InputError(f"{path} names no changed file")
        return files

    def _build(self, pairs: list[tuple[str, str]]) -> ChangeSet:
        """Refuses a status or a path that the planner would misread. Read as written, such a path would match no glob
        and run nothing."""
        for status, file in pairs:
            if status not in DIFF_STATUSES:
                raise InputError(f"diff status {status!r} of {file!r} is not one of {', '.join(DIFF_STATUSES)}")
            if not is_repo_path(file):
                raise InputError(f"diff path {file!r} is no relative path inside the repo")
        files = sorted({file for _, file in pairs})
        deleted = frozenset(file for status, file in pairs if status.startswith("D"))
        return ChangeSet(files=tuple(files), deleted=deleted)


@dataclass(frozen=True)
class Revisions:
    """The full SHAs a plan is for. Both are None for a diff file, which names no revision."""

    base: str | None
    head: str | None

    def stamp_problem(self, file: str, data: dict[str, Any], require_stamps: bool, reads_base: bool) -> str:
        """Why the file's base or head stamp rules it out, or "" when the stamps fit these revisions.

        Every producer reads the head tree, so a required stamp is always the head. A producer that also reads the
        base, such as a selector, a reach or a diff lane fact, answers for one diff only, so it needs a base stamp too.
        The graph and the links describe the head tree alone, and Hoglint writes no base stamp.
        """
        for key, expected in (("base", self.base), ("head", self.head)):
            stamp = data.get(key)
            if stamp is None:
                if require_stamps and (key == "head" or reads_base):
                    return f"{file} has no {key} stamp"
                continue
            if expected is not None and stamp != expected:
                return f"{file} describes {key} {stamp}, not {expected}"
        return ""


class RevisionReader:
    def sha(self, root: Path, revision: str) -> str:
        command = ["git", "rev-parse", "--verify", "--end-of-options", f"{revision}^{{commit}}"]
        try:
            return subprocess.run(command, cwd=root, capture_output=True, text=True, check=True).stdout.strip()
        except (OSError, subprocess.CalledProcessError) as error:
            raise InputError(f"cannot resolve {revision}: {error}") from error


class TrackedFiles:
    def under(self, root: Path) -> list[str] | None:
        """The files git tracks under `root`, relative to it, or None when git cannot list them."""
        command = ["git", "ls-files", "-z"]
        try:
            output = subprocess.run(command, cwd=root, capture_output=True, check=True).stdout.decode("utf-8")
        except (OSError, ValueError, subprocess.CalledProcessError):
            return None
        return [file for file in output.split("\0") if file]


class TrackedDirectories:
    """Says whether a directory holds a file git tracks, from the tracked files under the same root."""

    def __init__(self, files: list[str]) -> None:
        self.files = sorted(files)

    def holds(self, directory: str) -> bool:
        inside = bisect.bisect_left(self.files, directory + "/")
        if inside < len(self.files) and self.files[inside].startswith(directory + "/"):
            return True
        # A submodule is one entry, its gitlink, at the directory itself.
        exact = bisect.bisect_left(self.files, directory)
        return exact < len(self.files) and self.files[exact] == directory


@dataclass(frozen=True)
class Facts:
    stage: str
    full_pass: bool
    skips: dict[str, str]
    stage_source: str
    digest: str
    head: str | None = None
    # The targets whose tests already passed on this head, outside this run.
    passed: frozenset[str] = frozenset()


class FactsReader:
    def from_file(self, path: Path) -> Facts:
        try:
            raw = path.read_bytes()
        except OSError as error:
            raise InputError(f"cannot read facts {path}: {error}") from error
        return self.from_bytes(raw, str(path))

    def from_bytes(self, raw: bytes, source: str) -> Facts:
        """Reads facts from the bytes of `source`, a file name the errors cite."""
        try:
            data = json.loads(raw)
        except (ValueError, RecursionError) as error:
            raise InputError(f"cannot read facts {source}: {error}") from error
        return self._build(data, raw)

    def for_stage(self, stage: str) -> Facts:
        data = {"stage": stage, "full_pass": False, "skips": {}, "stage_source": "--stage"}
        return self._build(data, json.dumps(data, sort_keys=True).encode())

    def _build(self, data: Any, raw: bytes) -> Facts:
        if not isinstance(data, dict):
            raise InputError("facts must be a JSON object")
        stage = data.get("stage")
        full_pass = data.get("full_pass", False)
        skips = data.get("skips", {})
        head = data.get("head")
        passed = data.get("passed", [])
        if not isinstance(stage, str):
            raise InputError("facts name no stage")
        if not isinstance(full_pass, bool):
            raise InputError("facts full_pass must be true or false")
        if not isinstance(skips, dict) or not all(isinstance(value, str) for value in skips.values()):
            raise InputError("facts skips must map a target to its reason")
        if head is not None and not isinstance(head, str):
            raise InputError("facts head must be a commit SHA")
        if not isinstance(passed, list) or not all(isinstance(target, str) for target in passed):
            raise InputError("facts passed must list targets")
        return Facts(
            stage=stage,
            full_pass=full_pass,
            skips=dict(skips),
            stage_source=str(data.get("stage_source", "")),
            digest="sha256:" + hashlib.sha256(raw).hexdigest(),
            head=head,
            passed=frozenset(passed),
        )

    def check_head(self, facts: Facts, revisions: Revisions, require_stamps: bool) -> None:
        """Refuses facts written for another head. The stage, the skips and the passed targets were resolved for one
        commit, so a plan for another commit must not take them. `full_pass` may still describe earlier heads of the
        same change.

        A diff file names no revision, so it is not compared. The caller skips `--stage` facts, which carry no head."""
        if revisions.head is None:
            return
        if facts.head is None:
            if require_stamps:
                raise InputError("facts have no head stamp")
            return
        if facts.head != revisions.head:
            raise InputError(f"facts describe head {facts.head}, not {revisions.head}")


@dataclass(frozen=True)
class Unit:
    id: str
    directory: str


class Inventory:
    """The units of the repo: one directory per unit, found by the [units] globs. A unit's id is the directory's name,
    or the id `[units] ids` gives the directory."""

    def __init__(self, units: list[Unit]) -> None:
        self.units = sorted(units, key=lambda unit: unit.id)
        self.ids = [unit.id for unit in self.units]
        # A unit directory inside another one holds its own files, so the deepest directory owns a file whatever the
        # ids are.
        self.deepest_first = sorted(self.units, key=lambda unit: (-len(unit.directory), unit.directory))

    @classmethod
    def scan(cls, root: Path, config: Config) -> "Inventory":
        """Lists the directories `[units] glob` matches under `root`, and the files git tracks there."""
        suite_ids = frozenset(suite.id for suite in config.suites)
        directories = cls.directories(root, config.unit_globs)
        return cls.discover(directories, TrackedFiles().under(root), suite_ids, config.unit_ids)

    @staticmethod
    def directories(root: Path, unit_globs: tuple[str, ...]) -> list[str]:
        """The directories under `root` that the unit globs match, each glob in turn, relative to `root`."""
        return [
            directory.relative_to(root).as_posix()
            for pattern in unit_globs
            for directory in sorted(root.glob(pattern))
            if directory.is_dir()
        ]

    @classmethod
    def discover(
        cls, directories: list[str], tracked: list[str] | None, suite_ids: frozenset[str], ids: Mapping[str, str]
    ) -> "Inventory":
        """The units among `directories`, the matches of each unit glob in turn, given the files git tracks. `ids`
        gives a directory its id in place of its name."""
        units: dict[str, Unit] = {}
        # A directory that holds no tracked file, such as a cache a tool left beside the units, is no unit. When git
        # lists no tracked file under the root, as outside a repository, the directories on disk are all there is.
        holding = TrackedDirectories(tracked) if tracked else None
        for directory in directories:
            if holding is not None and not holding.holds(directory):
                continue
            unit = Unit(id=ids.get(directory, PurePosixPath(directory).name), directory=directory)
            if unit.id in units:
                raise ConfigError(f"two unit directories share the id {unit.id!r}")
            # A plan keys units and suites in one targets table, so the suite's entry would replace the unit's.
            if unit.id in suite_ids:
                raise ConfigError(f"the unit directory {unit.directory!r} has the id of suite {unit.id!r}")
            units[unit.id] = unit
        return cls(list(units.values()))

    def owner_of(self, file: str) -> str | None:
        for unit in self.deepest_first:
            if file.startswith(unit.directory + "/"):
                return unit.id
        return None


class ImportGraph:
    """Who imports whom, indexed by the imported unit so a walk visits each import once."""

    def __init__(self, imports: Mapping[str, Iterable[str]]) -> None:
        self.importers_of: dict[str, set[str]] = {}
        for importer, imported in imports.items():
            for unit in imported:
                self.importers_of.setdefault(unit, set()).add(importer)

    def importers(self, units: Iterable[str]) -> dict[str, int]:
        """Each unit that imports one of `units`, directly or through other units, with its shortest hop count."""
        start = set(units)
        depth: dict[str, int] = {}
        frontier = start
        hops = 0
        while frontier:
            hops += 1
            reached = set()
            for unit in frontier:
                for importer in self.importers_of.get(unit, ()):
                    if importer not in depth and importer not in start:
                        reached.add(importer)
            for importer in reached:
                depth[importer] = hops
            frontier = reached
        return depth


@dataclass(frozen=True)
class GraphEvidence:
    """Which units are isolated, which files form each one's contract, and who imports whom."""

    present: bool
    complete: bool
    reason: str
    covers: GlobSet
    isolated: frozenset[str]
    watched: dict[str, frozenset[str]]
    imports: dict[str, frozenset[str]]
    # The files code can import, where they differ from `covers`: a file the scan leaves out still resolves as an
    # import target, so other files' edges can name it.
    importable: GlobSet | None = None

    def usable(self) -> bool:
        return self.present and self.complete

    def can_be_imported(self, file: str) -> bool:
        globs = self.covers if self.importable is None else self.importable
        return globs.match(file)

    def importers(self, units: set[str]) -> dict[str, int]:
        """Each unit that imports one of `units`, with its shortest hop count."""
        return ImportGraph(self.imports).importers(units)


@dataclass(frozen=True)
class SelectorEvidence:
    present: bool
    status: str
    reason: str
    full_run: tuple[str, ...]
    sees_cascades: bool
    subset: dict[str, tuple[str, ...]]
    units: frozenset[str]

    def trusted(self) -> bool:
        # A producer writes not_run when no changed file can be in the selector's answer, so that answer is empty. A
        # missing file also reads as not_run, but nothing then says the answer is empty, so it stays untrusted.
        return self.status == "ok" or (self.present and self.status == "not_run")

    def files(self, variants: tuple[str, ...]) -> list[str]:
        return sorted({file for variant in variants for file in self.subset.get(variant, ())})


@dataclass(frozen=True)
class ReachEvidence:
    present: bool
    complete: bool
    reason: str
    targets: frozenset[str]


@dataclass(frozen=True)
class LinkedChange:
    """A changed path read at a link's location: `path` is where the link makes the change land."""

    path: str
    changed: str
    link: str


@dataclass(frozen=True)
class LinksEvidence:
    """Tracked symbolic links, each with every repo path it runs through: the hops of its chain and their real
    locations. One pair per link and path."""

    present: bool
    reason: str
    pairs: tuple[tuple[str, str], ...]

    def linked_changes(self, files: tuple[str, ...]) -> list[LinkedChange]:
        found: list[LinkedChange] = []
        for link, target in self.pairs:
            for file in files:
                if file == target:
                    found.append(LinkedChange(link, file, link))
                elif file.startswith(f"{target}/"):
                    found.append(LinkedChange(link + file[len(target) :], file, link))
                elif target.startswith(f"{file}/"):
                    # The changed path is a directory link on the way to the target, so the chain itself changed.
                    found.append(LinkedChange(link, file, link))
        return sorted(set(found), key=lambda change: (change.path, change.changed))


@dataclass(frozen=True)
class EvidenceSet:
    graph: GraphEvidence
    selectors: dict[str, SelectorEvidence]
    reach: dict[str, ReachEvidence] = field(default_factory=dict)
    # None when the config names no links evidence, so the repo has no links to follow.
    links: LinksEvidence | None = None
    # The sha256 of the bytes of each evidence file that was read, by file name.
    digests: dict[str, str] = field(default_factory=dict)


class MalformedEvidence(Exception):
    pass


class EvidenceFields:
    """Typed reads from one evidence object. A wrong type raises MalformedEvidence, so the file reads as unknown.

    Without the check a string where a list belongs would be read one character at a time and could narrow the plan.
    """

    def __init__(self, data: Any, where: str) -> None:
        if not isinstance(data, dict):
            raise MalformedEvidence(f"{where} is not an object")
        self.data = data
        self.where = where

    def _is_strings(self, value: Any) -> bool:
        return isinstance(value, list) and all(isinstance(item, str) for item in value)

    def require(self, key: str) -> None:
        if key not in self.data:
            raise MalformedEvidence(f"{self.where} has no {key}")

    def strings(self, key: str) -> list[str]:
        value = self.data.get(key, [])
        if not self._is_strings(value):
            raise MalformedEvidence(f"{self.where} {key} is not a list of strings")
        return value

    def flag(self, key: str) -> bool:
        value = self.data.get(key)
        if not isinstance(value, bool):
            raise MalformedEvidence(f"{self.where} {key} is not true or false")
        return value

    def table(self, key: str) -> dict[str, Any]:
        value = self.data.get(key, {})
        if not isinstance(value, dict):
            raise MalformedEvidence(f"{self.where} {key} is not an object")
        return value

    def string_lists(self, key: str) -> dict[str, list[str]]:
        lists: dict[str, list[str]] = {}
        for name, value in self.table(key).items():
            if not self._is_strings(value):
                raise MalformedEvidence(f"{self.where} {key}.{name} is not a list of strings")
            lists[name] = value
        return lists


@dataclass(frozen=True)
class WatchedSets:
    isolated: frozenset[str]
    closures: dict[str, frozenset[str]]


@dataclass(frozen=True)
class WatchedHalves:
    """A watched answer read once, as two halves. Each half is None when it cannot be read, and its problem says why.

    `problem` says why the answer as a whole cannot describe this tree, or is "" when it can. It also names a
    `claimed` that is no path or null and a `passes` that is not true or false, which the halves read past: a group
    whose `passes` is not true is not isolated.
    """

    problem: str
    imports: dict[str, frozenset[str]] | None
    imports_problem: str
    sets: WatchedSets | None
    sets_problem: str


class WatchedAnswerReader:
    """Reads graph evidence in the `watched` answer format 2: one group per unit, named by the unit id, with its
    verdict and `closure`, the files code outside the group runs, and `graph`, each group's imported groups.

    The answer must describe exactly the tree the plan is for. `dirty` true means scanned files differ from `head`,
    so the closure may name files the tree no longer has, or miss files it gained. Anything less than a clean, complete
    answer reads as unknown, which widens the plan.

    Pick and the merge-queue lanes both read the answer here. Pick needs the whole answer; the lanes use each half
    that can be read.
    """

    def __init__(self, file: str, data: dict[str, Any]) -> None:
        self.file = file
        self.data = data

    def _stamp_problem(self) -> str:
        """Why the answer cannot describe any one revision, or "" when it can."""
        # The reader compares the head stamp with the plan's revision. A null head means the producer saw no commit,
        # so nothing ties the answer to any revision.
        if not isinstance(self.data.get("head"), str):
            return f"{self.file} names no head revision"
        if self.data.get("dirty") is not False:
            return f"{self.file} does not say its scanned files match its head (dirty is {self.data.get('dirty')!r})"
        return ""

    def _complete_problem(self) -> str:
        if self.data.get("complete") is True:
            return ""
        problems = self.data.get("problems")
        listed = "; ".join(str(problem) for problem in problems) if isinstance(problems, list) else ""
        return f"{self.file} says it is incomplete" + (f": {listed}" if listed else "")

    def _missing_key_problem(self) -> str:
        fields = EvidenceFields(self.data, self.file)
        try:
            fields.require("groups")
            fields.require("graph")
        except MalformedEvidence as error:
            return f"malformed: {error}"
        return ""

    def _graph_problem(self) -> str:
        fields = EvidenceFields(self.data, self.file)
        try:
            fields.require("graph")
            fields.string_lists("graph")
        except MalformedEvidence as error:
            return f"malformed: {error}"
        return ""

    def _closure_problem(self, group: str, entry: Any) -> str:
        try:
            fields = EvidenceFields(entry, f"{self.file} group {group}")
            # An empty closure would read as "no contract file changed" for an isolated unit, so it must be named.
            fields.require("closure")
            fields.strings("closure")
        except MalformedEvidence as error:
            return f"malformed: {error}"
        return ""

    def _flag_problem(self, group: str, entry: dict[str, Any]) -> str:
        where = f"{self.file} group {group}"
        claimed = entry.get("claimed")
        if claimed is not None and not isinstance(claimed, str):
            return f"malformed: {where} claimed is not a path or null"
        try:
            EvidenceFields(entry, where).flag("passes")
        except MalformedEvidence as error:
            return f"malformed: {error}"
        return ""

    def _covers_problem(self) -> str:
        if "covers" not in self.data:
            return f"malformed: {self.file} has no covers"
        try:
            covers = EvidenceFields(self.data, self.file).strings("covers")
        except MalformedEvidence as error:
            return f"malformed: {error}"
        if not covers:
            return f"malformed: {self.file} covers is empty"
        # The answer means "matches an include and no exclusion", where GlobSet lets the last match decide. The two
        # agree only while every exclusion comes after every include.
        seen_exclusion = False
        for pattern in covers:
            if pattern.startswith("!"):
                seen_exclusion = True
            elif seen_exclusion:
                return f"malformed: {self.file} covers lists an include after an exclusion"
        return ""

    def halves(self) -> WatchedHalves:
        """Reads the group graph and the watched sets apart, so a fault in one leaves the other.

        An incomplete answer, or a group without a readable closure, has no watched sets, which means no unit is
        isolated, while its graph still names every importer. Every graph key is kept, an empty import list included,
        because a key says the unit was walked.
        """
        stamp_problem = self._stamp_problem()
        if stamp_problem:
            return WatchedHalves(stamp_problem, None, stamp_problem, None, stamp_problem)
        complete_problem = self._complete_problem()
        missing_key_problem = self._missing_key_problem()
        groups = self.data.get("groups")
        if not isinstance(groups, dict):
            groups_problem = missing_key_problem or f"malformed: {self.file} groups is not an object"
            return WatchedHalves(complete_problem or groups_problem, None, groups_problem, None, groups_problem)

        closure_problem = ""
        group_problem = ""
        isolated: set[str] = set()
        closures: dict[str, frozenset[str]] = {}
        for group, entry in groups.items():
            problem = self._closure_problem(group, entry)
            if problem:
                closure_problem = closure_problem or problem
                group_problem = group_problem or problem
                continue
            group_problem = group_problem or self._flag_problem(group, entry)
            closures[group] = frozenset(entry["closure"])
            # Isolation is passing the level. A level that no unit claims gives every group a null claimed, so the
            # claim cannot be a condition.
            if entry.get("passes") is True:
                isolated.add(group)

        graph_problem = self._graph_problem()
        imports = None
        if not graph_problem:
            imports = {group: frozenset(imported) for group, imported in self.data["graph"].items()}
        sets_problem = complete_problem or closure_problem
        sets = None
        if not sets_problem:
            sets = WatchedSets(isolated=frozenset(isolated), closures=closures)
        problems = (complete_problem, missing_key_problem, group_problem, graph_problem)
        problem = next((problem for problem in problems if problem), "")
        return WatchedHalves(problem, imports, graph_problem, sets, sets_problem)

    def graph(self) -> GraphEvidence:
        halves = self.halves()
        problem = halves.problem or self._covers_problem()
        if problem or halves.imports is None or halves.sets is None:
            return GraphEvidence(False, False, problem, GlobSet([]), frozenset(), {}, {})
        # `covers` names the scanned sources. Closure files are read too, so a change to one is always a change the
        # graph accounts for.
        closure_files = {file for files in halves.sets.closures.values() for file in files}
        covers = GlobSet(self.data["covers"], literal_paths=closure_files)
        # Exclusions bound what the answer accounts for, not what code can import. Without one the two sets are equal,
        # and can_be_imported falls back to covers.
        importable = GlobSet(covers.include, literal_paths=closure_files) if covers.ordered else None
        return GraphEvidence(
            present=True,
            complete=True,
            reason="",
            covers=covers,
            isolated=halves.sets.isolated,
            watched=halves.sets.closures,
            imports={group: imported for group, imported in halves.imports.items() if imported},
            importable=importable,
        )


@dataclass(frozen=True)
class EvidenceFile:
    """One evidence file as the evidence directory gave it: its bytes, or None with the reason it gave none."""

    raw: bytes | None
    reason: str = ""


class EvidenceDirectory:
    """Reads the bytes of every evidence file the policy names, so that EvidenceReader decides from them alone.

    Evidence inside --root could come from the change it plans, so a change could narrow its own plan. Such a file is
    not read, and neither is any file without an evidence directory.
    """

    def __init__(self, directory: Path | None, root: Path) -> None:
        self.directory = directory
        self.root = root

    def read(self, config: Config) -> dict[str, EvidenceFile]:
        return {source.file: self._file(source.file) for source in config.evidence}

    def _file(self, file: str) -> EvidenceFile:
        if self.directory is None:
            return EvidenceFile(None, "no --evidence-dir given")
        root = self.root.resolve()
        directory = self.directory.resolve()
        if directory.is_relative_to(root):
            return EvidenceFile(None, f"the evidence directory {directory} is inside --root {root}")
        path = (directory / file).resolve()
        if path.is_relative_to(root):
            return EvidenceFile(None, f"{file} resolves to {path}, inside --root {root}")
        if not path.exists():
            return EvidenceFile(None, f"{file} is missing")
        try:
            return EvidenceFile(path.read_bytes())
        except OSError as error:
            return EvidenceFile(None, f"{file} is unreadable: {error}")


class EvidenceReader:
    """Reads evidence from the bytes of its files. A missing or malformed file reads as unknown, which widens the plan.

    A file the mapping leaves out reads as missing. A reach file is read only when one of its triggers is among the
    changed files, or the paths a tracked link runs them through, since nothing else uses it. Any changed file counts,
    because a joining file that is not admitted fires its triggers too, and the planner fires a trigger at a link's path.
    """

    FORMAT = 1
    # The `watched` answer of an import-graph tool that names each group's closure and the group graph itself.
    WATCHED_FORMAT = 2

    def __init__(self, files: Mapping[str, EvidenceFile], revisions: Revisions, require_stamps: bool) -> None:
        self.files = files
        self.revisions = revisions
        self.require_stamps = require_stamps
        self.digests: dict[str, str] = {}

    def read(self, config: Config, changes: ChangeSet) -> EvidenceSet:
        self.digests = {}
        graph = self._graph(config)
        selectors = {
            source.name: self._selector(source.file, self._variants_reading(config, source.name))
            for source in config.evidence_of_kind("selector")
        }
        link_sources = config.evidence_of_kind("links")
        links = self._links(link_sources[0].file) if link_sources else None
        paths = list(changes.files)
        if links is not None and links.present:
            paths += [change.path for change in links.linked_changes(changes.files)]
        reach: dict[str, ReachEvidence] = {}
        for source in config.evidence_of_kind("reach"):
            if any(source.triggers.match(path) for path in paths):
                reach[source.name] = self._reach(source.file)
            else:
                reach[source.name] = ReachEvidence(False, False, "not read: no trigger changed", frozenset())
        return EvidenceSet(graph=graph, selectors=selectors, reach=reach, links=links, digests=dict(self.digests))

    def _load(
        self, file: str, formats: tuple[int, ...] = (FORMAT,), reads_base: bool = False
    ) -> tuple[dict[str, Any] | None, str]:
        found = self.files.get(file, EvidenceFile(None, f"{file} is missing"))
        if found.raw is None:
            return None, found.reason
        self.digests[file] = hashlib.sha256(found.raw).hexdigest()
        try:
            data = json.loads(found.raw)
        except (ValueError, RecursionError) as error:
            return None, f"{file} is unreadable: {error}"
        if not isinstance(data, dict) or data.get("format") not in formats:
            return None, f"{file} is not format {' or '.join(str(number) for number in formats)}"
        reason = self.revisions.stamp_problem(file, data, self.require_stamps, reads_base)
        if reason:
            return None, reason
        return data, ""

    def _graph(self, config: Config) -> GraphEvidence:
        sources = config.evidence_of_kind("graph")
        unknown = GraphEvidence(False, False, "no graph evidence is configured", GlobSet([]), frozenset(), {}, {})
        if not sources:
            return unknown
        data, reason = self._load(sources[0].file, (self.FORMAT, self.WATCHED_FORMAT))
        if data is None:
            return GraphEvidence(False, False, reason, GlobSet([]), frozenset(), {}, {})
        file = sources[0].file
        if data["format"] == self.WATCHED_FORMAT:
            return WatchedAnswerReader(file, data).graph()
        complete = data.get("complete") is True
        try:
            fields = EvidenceFields(data, file)
            # A non-isolated unit's test change cascades as `test_cascade`, which a stage can defer, where a watched or
            # deleted test of an isolated unit is a contract change. So a missing units table or isolated flag would
            # read an isolated unit as non-isolated and narrow the plan. A unit the table leaves out still counts as
            # non-isolated, so a producer must list every unit that can be isolated.
            fields.require("units")
            units = {
                unit: EvidenceFields(entry, f"{file} unit {unit}") for unit, entry in fields.table("units").items()
            }
            isolated = frozenset(unit for unit, entry in units.items() if entry.flag("isolated"))
            # An empty watched list hides an isolated unit's contract changes, an empty imports table hides every
            # importer, and empty covers hide deleted unit files, so each narrows the plan. A missing one is unknown,
            # not empty. A unit that imports nothing may still be left out of the imports table.
            for unit in isolated:
                units[unit].require("watched")
            fields.require("imports")
            fields.require("covers")
            return GraphEvidence(
                present=True,
                complete=complete,
                reason="" if complete else f"{file} says it is incomplete",
                covers=GlobSet(fields.strings("covers")),
                isolated=isolated,
                watched={unit: frozenset(entry.strings("watched")) for unit, entry in units.items()},
                imports={unit: frozenset(imported) for unit, imported in fields.string_lists("imports").items()},
            )
        except MalformedEvidence as error:
            return GraphEvidence(False, False, f"malformed: {error}", GlobSet([]), frozenset(), {}, {})

    def _variants_reading(self, config: Config, selector: str) -> frozenset[str]:
        return frozenset(
            variant for suite in config.suites if suite.subset_from == selector for variant in suite.variants
        )

    def _selector(self, file: str, variants: frozenset[str]) -> SelectorEvidence:
        data, reason = self._load(file, reads_base=True)
        if data is None:
            return SelectorEvidence(False, "not_run", reason, (), False, {}, frozenset())
        status = data.get("status")
        if status not in ("ok", "failed", "not_run", "disabled"):
            return SelectorEvidence(True, "failed", f"{file} has status {status!r}", (), False, {}, frozenset())
        if status == "not_run":
            # not_run stands for an ok answer that sees cascades and names nothing, so a cascade stays waivable after a
            # full pass. A file that says otherwise contradicts its status, and dropping those fields would trust an
            # answer the producer did not give. A field of the wrong type, such as `units: null`, is no answer either.
            try:
                fields = EvidenceFields(data, file)
                fields.strings("full_run")
                fields.string_lists("subset")
                fields.strings("units")
            except MalformedEvidence as error:
                return SelectorEvidence(True, "failed", f"malformed: {error}", (), False, {}, frozenset())
            contradicting = [key for key in ("full_run", "subset", "units") if data.get(key)]
            if data.get("sees_cascades", True) is not True:
                contradicting.append("sees_cascades")
            if contradicting:
                reason = f"malformed: {file} is not_run but sets {', '.join(contradicting)}"
                return SelectorEvidence(True, "failed", reason, (), False, {}, frozenset())
            return SelectorEvidence(True, "not_run", str(data.get("reason", "")), (), True, {}, frozenset())
        if status == "disabled":
            return SelectorEvidence(True, "disabled", str(data.get("reason", "")), (), False, {}, frozenset())
        try:
            fields = EvidenceFields(data, file)
            if status == "ok":
                # A trusted answer without a subset selects no test, without full_run requests no full run, and without
                # units names no unit, so each would narrow the plan. A missing one is unknown, not empty.
                fields.require("subset")
                fields.require("full_run")
                fields.require("units")
            subset = {variant: tuple(sorted(files)) for variant, files in fields.string_lists("subset").items()}
            # A name that is no repo path, such as "", still counts as a selected test, so a suite would run a subset
            # with no runnable file where an empty selection widens.
            unusable = sorted({repr(name) for files in subset.values() for name in files if not is_repo_path(name)})
            if unusable:
                raise MalformedEvidence(f"{file} subset names {', '.join(unusable)}, which is no test path")
            # No suite runs the tests listed under a variant it does not configure. Trusting such an answer would let
            # its files stand in for a cascade while every configured variant defers, so the suite would run nothing.
            unknown = sorted(set(subset) - variants)
            if unknown:
                raise MalformedEvidence(f"{file} subset names {', '.join(unknown)}, which no suite reading it runs")
            return SelectorEvidence(
                present=True,
                status=status,
                reason=str(data.get("reason", "")),
                full_run=tuple(sorted(fields.strings("full_run"))),
                sees_cascades=data.get("sees_cascades") is True,
                subset=subset,
                units=frozenset(fields.strings("units")),
            )
        except MalformedEvidence as error:
            return SelectorEvidence(True, "failed", f"malformed: {error}", (), False, {}, frozenset())

    def _reach(self, file: str) -> ReachEvidence:
        data, reason = self._load(file, reads_base=True)
        if data is None:
            return ReachEvidence(False, False, reason, frozenset())
        try:
            targets = EvidenceFields(data, file).strings("targets")
        except MalformedEvidence as error:
            return ReachEvidence(True, False, f"malformed: {error}", frozenset())
        complete = data.get("complete") is True
        # A complete file with no targets field would read as "reaches nothing", so only an explicit list counts.
        if complete and "targets" not in data:
            return ReachEvidence(True, False, f"malformed: {file} says it is complete but has no targets", frozenset())
        return ReachEvidence(
            present=True,
            complete=complete,
            reason="" if complete else f"{file} says it is incomplete",
            targets=frozenset(targets),
        )

    def _links(self, file: str) -> LinksEvidence:
        data, reason = self._load(file)
        if data is None:
            return LinksEvidence(False, reason, ())
        # A file without a links field would read as "no links", which drops every linked change.
        if "links" not in data:
            return LinksEvidence(False, f"malformed: {file} has no links", ())
        entries = data["links"]
        if not isinstance(entries, list):
            return LinksEvidence(False, f"malformed: {file} links is not a list", ())
        pairs: list[tuple[str, str]] = []
        for entry in entries:
            if not (
                isinstance(entry, dict) and isinstance(entry.get("link"), str) and isinstance(entry.get("target"), str)
            ):
                return LinksEvidence(False, f"malformed: {file} has a link entry without a link and a target", ())
            # Links match changed paths by string comparison, so `apps//x`, `./apps/x` or `apps/x/` would match no
            # changed path and drop every change the link carries.
            for path in (entry["link"], entry["target"]):
                if not is_repo_path(path):
                    return LinksEvidence(
                        False, f"malformed: {file} has the link path {path!r}, which is not normalized", ()
                    )
            pairs.append((entry["link"], entry["target"]))
        return LinksEvidence(True, "", tuple(pairs))
