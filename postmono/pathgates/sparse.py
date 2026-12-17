"""Reads the sparse sets of `actions/checkout` steps: the paths a job checks out, and nothing else.

A sparse set names paths by hand, as a gate does, and nothing updates it when code moves. An entry that names the old
path checks out nothing, and the job then fails, or passes having read less than it should.

With `sparse-checkout-cone-mode: false` git reads the entries as `.gitignore` patterns, in order, the last match
winning. An entry with a slash at its start or in its middle is anchored at the repo root. One without, such as
`proto/` or `package.json`, matches at any depth, so it checks out every `proto/` directory of the repo, not only the
one at the root. In cone mode, the action's default, each entry is a directory from the root.

An entry with a `${{ }}` expression, and a step that checks out another repository, are not read.
"""

import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from postmono.globs import GlobSet
from postmono.pathgates.gates import PathGate
from postmono.pathgates.steps import located_steps
from postmono.pathgates.tracked import TrackedPaths

CHECKOUT_USES = "actions/checkout"
SPARSE_INPUT = "sparse-checkout"
CONE_INPUT = "sparse-checkout-cone-mode"
# A step that checks out this repository may say so by naming it, written here without spaces.
THIS_REPOSITORY = "${{github.repository}}"
# A `ref` that checks out the revision under check, written without spaces.
THIS_REVISION = (
    "${{github.sha}}",
    "${{github.ref}}",
    "${{github.head_ref}}",
    "${{github.event.pull_request.head.sha}}",
    "${{github.event.pull_request.head.ref}}",
)
# The characters git reads specially in a pattern segment.
GIT_SPECIAL = "*?[\\"
# POSIX character classes git accepts inside brackets, as regex class contents.
POSIX_CLASSES = {
    "alnum": "a-zA-Z0-9",
    "alpha": "a-zA-Z",
    "blank": " \\t",
    "cntrl": "\\x00-\\x1f\\x7f",
    "digit": "0-9",
    "graph": "\\x21-\\x7e",
    "lower": "a-z",
    "print": "\\x20-\\x7e",
    "punct": re.escape("!\"#$%&'()*+,-./:;<=>?@[\\]^_`{|}~"),
    "space": "\\s",
    "upper": "A-Z",
    "xdigit": "0-9A-Fa-f",
}


def _runs_checkout(uses: object) -> bool:
    return isinstance(uses, str) and (uses == CHECKOUT_USES or uses.startswith(f"{CHECKOUT_USES}@"))


@dataclass(frozen=True)
class SparseEntry:
    """One entry of a sparse set, where it is written, and whether the set is in cone mode."""

    source: str
    location: str
    pattern: str
    cone: bool

    @property
    def negated(self) -> bool:
        return not self.cone and self.pattern.startswith("!")

    @property
    def body(self) -> str:
        """The entry without its `!`."""
        return self.pattern[1:] if self.negated else self.pattern

    @property
    def directory_only(self) -> bool:
        return not self.cone and self.body.endswith("/")

    @property
    def anchored(self) -> bool:
        """Whether git matches the entry from the repo root only: every cone entry, and a pattern with a slash at its
        start or in its middle."""
        return self.cone or "/" in self.body.rstrip("/")

    def anchor(self) -> str:
        """The literal path git reads the entry from, which must be tracked: an anchored entry up to its first segment
        with a wildcard or a backslash, without `.` segments. `""` for an entry with none, such as an unanchored one or
        the repo root, which cone mode names `.`; such an entry is never dead.

        Git reads every other character as text, braces and `+` included, so the anchor is read here and not by a
        glob dialect."""
        if not self.anchored:
            return ""
        literal: list[str] = []
        for segment in self.body.strip("/").split("/"):
            if any(character in segment for character in GIT_SPECIAL):
                break
            if segment not in ("", "."):
                literal.append(segment)
        return "/".join(literal)


@dataclass(frozen=True)
class SparseCheckout:
    """One checkout step's sparse set, where it is written."""

    source: str
    location: str
    entries: tuple[SparseEntry, ...]
    cone: bool


@dataclass(frozen=True)
class FullCheckout:
    """A checkout step of this repository without a sparse set, where it is written. It checks out every tracked
    file."""

    source: str
    location: str


class CheckoutReader:
    """Finds the `actions/checkout` steps with a sparse set in a list of steps, and reads their entries."""

    def __init__(self, source: str, step_lists: tuple[str, ...]) -> None:
        self.source = source
        self.step_lists = step_lists

    @staticmethod
    def _expression(value: str) -> str:
        """The value with the spaces inside `${{ }}` taken out, so `${{github.sha}}` reads as `${{ github.sha }}`."""
        return re.sub(r"\s+", "", value)

    def _other_repository(self, with_: dict[str, Any]) -> bool:
        repository = with_.get("repository")
        return isinstance(repository, str) and self._expression(repository) not in ("", THIS_REPOSITORY)

    def _other_revision(self, with_: dict[str, Any]) -> bool:
        """Whether the step checks out a revision whose tree may differ from the one under check, such as a tag or the
        base of a pull request, where a path HEAD lost can still exist."""
        ref = with_.get("ref")
        return isinstance(ref, str) and self._expression(ref) not in ("", *THIS_REVISION)

    @staticmethod
    def _cone(with_: dict[str, Any]) -> bool:
        # The action turns cone mode on only for `true`, any case, and takes `true` when the input is empty.
        return (str(with_.get(CONE_INPUT, "")).strip() or "true").upper() == "TRUE"

    @staticmethod
    def _patterns(value: object) -> list[str]:
        lines = [str(line).strip() for line in (value if isinstance(value, list) else str(value).splitlines())]
        return [line for line in lines if line and not line.startswith("#") and "${{" not in line]

    def _own_checkouts(self, steps: object, job: str | None) -> list[tuple[str, dict[str, Any]]]:
        """Where each checkout step of this repository is, with its inputs."""
        found: list[tuple[str, dict[str, Any]]] = []
        for located in located_steps(steps, job, self.step_lists):
            if not _runs_checkout(located.step.get("uses")):
                continue
            with_ = located.step.get("with")
            with_ = with_ if isinstance(with_, dict) else {}
            if not self._other_repository(with_):
                found.append((located.location, with_))
        return found

    def full(self, steps: object, job: str | None) -> list[FullCheckout]:
        """Each checkout step of this repository without a sparse set. Such a step checks out every tracked file,
        wherever its `path` puts them."""
        return [
            FullCheckout(self.source, location)
            for location, with_ in self._own_checkouts(steps, job)
            if with_.get(SPARSE_INPUT) is None
        ]

    def paths(self, steps: object, job: str | None) -> list[str]:
        """The directory each checkout step of this repository puts the repo in, by its `path` input, when that is
        not the workspace itself. A step that runs a local action names it under that directory."""
        found: list[str] = []
        for _, with_ in self._own_checkouts(steps, job):
            path = with_.get("path")
            if isinstance(path, str) and "${{" not in path and path.strip().removeprefix("./").strip("/"):
                found.append(path.strip().removeprefix("./").strip("/"))
        return found

    def read(self, steps: object, job: str | None) -> list[SparseCheckout]:
        found: list[SparseCheckout] = []
        for located in located_steps(steps, job, self.step_lists):
            with_ = located.step.get("with")
            if not _runs_checkout(located.step.get("uses")) or not isinstance(with_, dict):
                continue
            if with_.get(SPARSE_INPUT) is None or self._other_repository(with_) or self._other_revision(with_):
                continue
            cone = self._cone(with_)
            where = f"{located.location} {SPARSE_INPUT}"
            patterns = self._patterns(with_[SPARSE_INPUT])
            entries = tuple(SparseEntry(self.source, where, pattern, cone) for pattern in patterns)
            if entries:
                found.append(SparseCheckout(self.source, located.location, entries, cone))
        return found


def _bracket(glob: str, start: int) -> tuple[str, int] | None:
    """The regex class for the bracket expression at `start` and the index after it, or None when it never closes,
    so the `[` is text. A `]` first in the class is a member, and `[:digit:]` and its siblings are POSIX classes."""
    index = start + 1
    negate = index < len(glob) and glob[index] in "!^"
    index += negate
    members: list[str] = []
    # The last plain member, which a following `-` makes the start of a range.
    previous: str | None = None
    first = True
    while index < len(glob):
        character = glob[index]
        if character == "]" and not first:
            # Git never lets a class match the `/` between directories.
            return f"(?!/)[{'^' if negate else ''}{''.join(members)}]", index + 1
        if glob.startswith("[:", index) and ":]" in glob[index + 2 :]:
            close = glob.index(":]", index + 2)
            members.append(POSIX_CLASSES.get(glob[index + 2 : close], ""))
            index = close + 2
        elif character == "\\" and index + 1 < len(glob):
            members.append(re.escape(glob[index + 1]))
            previous = glob[index + 1]
            index += 2
            first = False
            continue
        elif character == "-" and previous is not None and index + 1 < len(glob) and glob[index + 1] != "]":
            end = glob[index + 1]
            # Git compares the start of a range as a plain member first, so a reversed range such as `[z-a]`
            # matches its start alone.
            if end >= previous:
                members.append(f"-{re.escape(end)}")
            index += 2
            previous = None
            first = False
            continue
        else:
            members.append(re.escape(character))
            previous = character
            index += 1
            first = False
            continue
        previous = None
        first = False
    return None


def _regex(glob: str) -> str:
    """A `.gitignore` glob as a regex body: `*` and `?` stay in one segment, `**` crosses segments."""
    out: list[str] = []
    index = 0
    while index < len(glob):
        # `**` crosses directories only as a whole segment; anywhere else it is a plain `*`.
        whole = (index == 0 or glob[index - 1] == "/") and glob[index + 2 : index + 3] in ("", "/")
        if glob.startswith("**/", index) and whole:
            out.append("(?:.*/)?")
            index += 3
        elif glob.startswith("**", index) and whole:
            out.append(".*")
            index += 2
        elif glob[index] == "*":
            out.append("[^/]*")
            index += 1
        elif glob[index] == "?":
            out.append("[^/]")
            index += 1
        elif glob[index] == "[" and (bracket := _bracket(glob, index)) is not None:
            out.append(bracket[0])
            index = bracket[1]
        elif glob[index] == "\\" and index + 1 < len(glob):
            out.append(re.escape(glob[index + 1]))
            index += 2
        else:
            out.append(re.escape(glob[index]))
            index += 1
    return "".join(out)


def _compile(glob: str) -> re.Pattern[str]:
    """The glob as a regex. A class git accepts but no path can match, such as `[z-a]` or an unknown POSIX class,
    matches nothing, as in git."""
    try:
        return re.compile(_regex(glob))
    except re.error:
        return re.compile("(?!)")


class SparsePattern:
    """A non-cone entry as git reads it: it matches one path, a directory or a file, by its whole path when anchored
    and by its last name when not. A directory-only entry matches directories only."""

    def __init__(self, entry: SparseEntry) -> None:
        self.entry = entry
        self.regex = _compile(entry.body.strip("/"))
        # Read once: a gate check calls `matches` for every path prefix of every checked-out file.
        self.directory_only = entry.directory_only
        self.anchored = entry.anchored

    def matches(self, path: str, directory: bool) -> bool:
        if self.directory_only and not directory:
            return False
        return self.regex.fullmatch(path if self.anchored else path.rsplit("/", 1)[-1]) is not None


class NonConeSet:
    """A non-cone sparse set read as git reads it. Git walks a path from the root: at each directory and at the
    file, the last entry that matches that path decides, and a deeper decision overrides one above it. A path no
    entry decides is not checked out."""

    def __init__(self, patterns: list[SparsePattern]) -> None:
        self.patterns = patterns

    def deciding(self, path: str) -> SparsePattern | None:
        parts = path.split("/")
        decided: SparsePattern | None = None
        for depth in range(1, len(parts) + 1):
            prefix = "/".join(parts[:depth])
            last = None
            for pattern in self.patterns:
                if pattern.matches(prefix, directory=depth < len(parts)):
                    last = pattern
            decided = last or decided
        return decided

    def checks_out(self, path: str) -> bool:
        decided = self.deciding(path)
        return decided is not None and not decided.entry.negated


@dataclass(frozen=True)
class LooseEntry:
    """An unanchored entry through which its set checks out tracked paths below the root: how many, and the first."""

    entry: SparseEntry
    count: int
    example: str


class SparseIndex:
    """Finds the unanchored entries of the non-cone sparse sets through which a set checks out tracked paths below
    the root. Such an entry is often written for the root alone, as in `proto/`, and then checks out every directory
    of that name. Where every depth is meant, as `package.json` for a pnpm install, `**/package.json` says so.

    An unanchored entry that matches nothing is not dead, as `**/tox.ini` in a gate is not: it checks out a file of
    that name once one exists.
    """

    def __init__(self, tracked: TrackedPaths) -> None:
        self.tracked = tracked
        self._by_name: dict[str, list[str]] | None = None

    def _names(self) -> dict[str, list[str]]:
        """Each tracked file under every name it or a directory above it has, built on first use."""
        if self._by_name is None:
            self._by_name = {}
            for file in self.tracked.files:
                for part in dict.fromkeys(file.split("/")):
                    self._by_name.setdefault(part, []).append(file)
        return self._by_name

    def _candidates(self, entry: SparseEntry) -> list[str]:
        """The tracked files with a name the entry may match: an unanchored entry is one name, maybe with a slash."""
        name = entry.body.rstrip("/")
        if not any(character in name for character in GIT_SPECIAL):
            return self._names().get(name, [])
        matcher = _compile(name)
        names = [known for known in self._names() if matcher.fullmatch(known)]
        return sorted({file for known in names for file in self._names()[known]})

    @staticmethod
    def _unanchored(checkout: SparseCheckout) -> list[SparseEntry]:
        if checkout.cone:
            return []
        return [entry for entry in checkout.entries if not entry.anchored and not entry.negated]

    def loose_entries(self, checkout: SparseCheckout) -> list[LooseEntry]:
        unanchored = self._unanchored(checkout)
        if not unanchored:
            return []
        patterns = [SparsePattern(entry) for entry in checkout.entries]
        written = NonConeSet(patterns)
        found: list[LooseEntry] = []
        for entry in unanchored:
            # The same set with this one entry anchored at the root: what it checks out no longer is a loose path.
            rooted = SparseEntry(entry.source, entry.location, f"/{entry.body}", cone=False)
            anchored = NonConeSet([SparsePattern(rooted) if p.entry is entry else p for p in patterns])
            loose = [
                path for path in self._candidates(entry) if written.checks_out(path) and not anchored.checks_out(path)
            ]
            if loose:
                found.append(LooseEntry(entry, len(loose), loose[0]))
        return found


@dataclass(frozen=True)
class UnstartedEntry:
    """An entry through which a job checks out tracked files whose change does not start the job: how many, and the
    first."""

    entry: SparseEntry
    count: int
    example: str


class SparseCoverage:
    """Finds the tracked files a job checks out whose change does not start it.

    A gate says when a job runs and the sparse set says what it reads. Both state one fact by hand, and they drift: a
    file the job reads but whose change does not start it can break the job, or change what it does, with no run to
    show it.
    """

    def __init__(self, tracked: TrackedPaths) -> None:
        self.tracked = tracked

    def _candidates(self, checkouts: Sequence[SparseCheckout]) -> list[str]:
        """The tracked files that a positive entry may check out, in order. Only a positive entry checks a path out,
        so the files below no such entry's prefix need no walk, which on a large repo is most of them."""
        prefixes = {entry.anchor() for checkout in checkouts for entry in checkout.entries if not entry.negated}
        if "" in prefixes:
            return self.tracked.files
        files: set[str] = set()
        for prefix in prefixes:
            files.update(self.tracked.files_under(prefix))
            # An entry that is all literal may name a file itself.
            if self.tracked.is_file(prefix):
                files.add(prefix)
        return sorted(files)

    @staticmethod
    def _deciding(sets: list[NonConeSet], path: str) -> SparsePattern | None:
        """The entry that checks the path out in the first set that does, or None when no set checks it out."""
        for sparse_set in sets:
            decided = sparse_set.deciding(path)
            if decided is not None and not decided.entry.negated:
                return decided
        return None

    def unstarted(
        self, checkouts: Sequence[SparseCheckout], gates: Sequence[PathGate], tooling: GlobSet
    ) -> list[UnstartedEntry]:
        """The entries of the job's non-cone `checkouts` through which it checks out a tracked file that `tooling`
        does not admit and that no gate of `gates` starts for, for a modification. A file one of the sets checks out
        is checked out, and the entry that decides it there is the one reported."""
        sets = [NonConeSet([SparsePattern(entry) for entry in checkout.entries]) for checkout in checkouts]
        files: dict[SparseEntry, list[str]] = {}
        for path in self._candidates(checkouts):
            decided = self._deciding(sets, path)
            if decided is None or tooling.match(path):
                continue
            if any(gate.fires(path) for gate in gates):
                continue
            files.setdefault(decided.entry, []).append(path)
        entries = dict.fromkeys(entry for checkout in checkouts for entry in checkout.entries if entry in files)
        return [UnstartedEntry(entry, len(files[entry]), files[entry][0]) for entry in entries]
