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
from dataclasses import dataclass
from typing import Any

from postmono.pathgates.gates import PathGlob
from postmono.pathgates.steps import located_steps
from postmono.pathgates.tracked import TrackedPaths

CHECKOUT_USES = "actions/checkout"
SPARSE_INPUT = "sparse-checkout"
CONE_INPUT = "sparse-checkout-cone-mode"
# A step that checks out this repository may say so by naming it.
THIS_REPOSITORY = "${{ github.repository }}"
WILDCARDS = "*?["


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

    def path_glob(self) -> PathGlob:
        """The entry as a repo glob with the same anchor, so `dead_globs` reads it as it reads a gate's globs: an
        anchored entry from the root, an unanchored one under `**/`, which never anchors on a missing path."""
        body = self.body.strip("/") if self.anchored else f"**/{self.body.rstrip('/')}"
        return PathGlob(self.source, self.location, f"!{body}" if self.negated else body)


@dataclass(frozen=True)
class SparseCheckout:
    """One checkout step's sparse set, where it is written."""

    source: str
    location: str
    entries: tuple[SparseEntry, ...]
    cone: bool


class CheckoutReader:
    """Finds the `actions/checkout` steps with a sparse set in a list of steps, and reads their entries."""

    def __init__(self, source: str, step_lists: tuple[str, ...]) -> None:
        self.source = source
        self.step_lists = step_lists

    @staticmethod
    def _other_repository(with_: dict[str, Any]) -> bool:
        repository = with_.get("repository")
        return isinstance(repository, str) and repository.strip() not in ("", THIS_REPOSITORY)

    @staticmethod
    def _cone(with_: dict[str, Any]) -> bool:
        # The action reads the input as a boolean, true unless it is `false`.
        return str(with_.get(CONE_INPUT, "true")).strip().lower() != "false"

    @staticmethod
    def _patterns(value: object) -> list[str]:
        lines = [str(line).strip() for line in (value if isinstance(value, list) else str(value).splitlines())]
        return [line for line in lines if line and not line.startswith("#") and "${{" not in line]

    def read(self, steps: object, job: str | None) -> list[SparseCheckout]:
        found: list[SparseCheckout] = []
        for located in located_steps(steps, job, self.step_lists):
            with_ = located.step.get("with")
            if not _runs_checkout(located.step.get("uses")) or not isinstance(with_, dict):
                continue
            if with_.get(SPARSE_INPUT) is None or self._other_repository(with_):
                continue
            cone = self._cone(with_)
            where = f"{located.location} {SPARSE_INPUT}"
            patterns = self._patterns(with_[SPARSE_INPUT])
            entries = tuple(SparseEntry(self.source, where, pattern, cone) for pattern in patterns)
            if entries:
                found.append(SparseCheckout(self.source, located.location, entries, cone))
        return found


def _regex(glob: str) -> str:
    """A `.gitignore` glob as a regex body: `*` and `?` stay in one segment, `**` crosses segments."""
    out: list[str] = []
    index = 0
    while index < len(glob):
        if glob.startswith("**/", index):
            out.append("(?:.*/)?")
            index += 3
        elif glob.startswith("**", index):
            out.append(".*")
            index += 2
        elif glob[index] == "*":
            out.append("[^/]*")
            index += 1
        elif glob[index] == "?":
            out.append("[^/]")
            index += 1
        elif glob[index] == "[" and "]" in glob[index + 2 :]:
            close = glob.index("]", index + 2)
            group = glob[index + 1 : close]
            out.append(f"[{'^' + group[1:] if group.startswith('!') else group}]")
            index = close + 1
        else:
            out.append(re.escape(glob[index]))
            index += 1
    return "".join(out)


class SparsePattern:
    """A non-cone entry read as git reads it: it matches a path when it matches the path or a directory above it."""

    def __init__(self, entry: SparseEntry) -> None:
        self.entry = entry
        body = _regex(entry.body.strip("/"))
        # A directory-only entry matches a directory, so a path below it, never the file itself.
        tail = "/.+" if entry.directory_only else "(?:/.*)?"
        self._root = re.compile(f"{body}{tail}")
        # Only an unanchored entry also matches from a directory below the root.
        self._below = None if entry.anchored else re.compile(f".+/{body}{tail}")

    def matches_from_root(self, path: str) -> bool:
        return self._root.fullmatch(path) is not None

    def matches_below_root(self, path: str) -> bool:
        return self._below is not None and self._below.fullmatch(path) is not None

    def matches(self, path: str) -> bool:
        return self.matches_from_root(path) or self.matches_below_root(path)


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
        if not any(character in name for character in WILDCARDS):
            return self._names().get(name, [])
        matcher = re.compile(_regex(name))
        names = [known for known in self._names() if matcher.fullmatch(known)]
        return sorted({file for known in names for file in self._names()[known]})

    @staticmethod
    def _unanchored(checkout: SparseCheckout) -> list[SparseEntry]:
        if checkout.cone:
            return []
        return [entry for entry in checkout.entries if not entry.anchored and not entry.negated]

    @staticmethod
    def _checks_out(patterns: list[SparsePattern], path: str) -> bool:
        """Whether git checks out the path: the last entry that matches it decides."""
        included = False
        for pattern in patterns:
            if pattern.matches(path):
                included = not pattern.entry.negated
        return included

    def loose_entries(self, checkout: SparseCheckout) -> list[LooseEntry]:
        unanchored = self._unanchored(checkout)
        if not unanchored:
            return []
        patterns = [SparsePattern(entry) for entry in checkout.entries]
        found: list[LooseEntry] = []
        for entry in unanchored:
            pattern = SparsePattern(entry)
            below = [
                path
                for path in self._candidates(entry)
                if pattern.matches_below_root(path)
                and not pattern.matches_from_root(path)
                and self._checks_out(patterns, path)
            ]
            if below:
                found.append(LooseEntry(entry, len(below), below[0]))
        return found
