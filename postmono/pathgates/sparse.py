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
from postmono.pathgates.tracked import TrackedPaths
from postmono.pathgates.workflows import GateSyntax, flatten_steps

CHECKOUT_USES = "actions/checkout"
SPARSE_INPUT = "sparse-checkout"
CONE_INPUT = "sparse-checkout-cone-mode"
# A step that checks out this repository may say so by naming it.
THIS_REPOSITORY = "${{ github.repository }}"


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
        anchored entry from the root, an unanchored one under `**/`, which is never dead."""
        body = self.body.strip("/") if self.anchored else f"**/{self.body.rstrip('/')}"
        return PathGlob(self.source, self.location, f"!{body}" if self.negated else body)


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
        self._below = re.compile(f".+/{body}{tail}")
        self.name = re.compile(_regex(entry.body.rstrip("/")))

    def matches(self, path: str) -> bool:
        if self._root.fullmatch(path):
            return True
        return not self.entry.anchored and self._below.fullmatch(path) is not None

    def matches_only_below_root(self, path: str) -> bool:
        """Whether an unanchored entry matches the path below the root, and not from the root."""
        return not self.entry.anchored and not self._root.fullmatch(path) and self._below.fullmatch(path) is not None


@dataclass(frozen=True)
class SparseCheckout:
    """One checkout step's sparse set, where it is written."""

    source: str
    location: str
    entries: tuple[SparseEntry, ...]
    cone: bool


class NonConeSet:
    """A non-cone sparse set read as git reads it: the last entry that matches a path decides whether git checks it
    out."""

    def __init__(self, checkout: SparseCheckout) -> None:
        self.patterns = [SparsePattern(entry) for entry in checkout.entries]

    def checks_out(self, path: str) -> bool:
        included = False
        for pattern in self.patterns:
            if pattern.matches(path):
                included = not pattern.entry.negated
        return included


class CheckoutReader:
    """Finds the `actions/checkout` steps with a sparse set in a list of steps, and reads their entries."""

    def __init__(self, source: str, syntax: GateSyntax) -> None:
        self.source = source
        self.syntax = syntax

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
        lines = value if isinstance(value, list) else str(value).splitlines()
        return [str(line).strip() for line in lines if str(line).strip() and not str(line).strip().startswith("#")]

    def read(self, steps: object, job: str | None) -> list[SparseCheckout]:
        if not isinstance(steps, list):
            return []
        found: list[SparseCheckout] = []
        for index, step in enumerate(flatten_steps(steps, self.syntax.step_lists)):
            if not isinstance(step, dict) or not _runs_checkout(step.get("uses")):
                continue
            with_ = step.get("with")
            if not isinstance(with_, dict) or with_.get(SPARSE_INPUT) is None or self._other_repository(with_):
                continue
            step_id = step["id"] if isinstance(step.get("id"), str) else None
            reference = f"step id '{step_id}'" if step_id is not None else f"step[{index}]"
            location = f"job '{job}' {reference}" if job is not None else reference
            cone = self._cone(with_)
            entries = tuple(
                SparseEntry(self.source, f"{location} {SPARSE_INPUT}", pattern, cone)
                for pattern in self._patterns(with_[SPARSE_INPUT])
                if "${{" not in pattern
            )
            if entries:
                found.append(SparseCheckout(self.source, location, entries, cone))
        return found


@dataclass(frozen=True)
class LooseEntry:
    """An unanchored entry that checks out tracked paths below the root: how many, and the first of them."""

    entry: SparseEntry
    nested: int
    example: str


class SparseAnchors:
    """Finds the non-cone entries that match below the root, where the set checks out those paths.

    Such an entry is often written for the root alone, as in `proto/`, and then checks out every directory of that name.
    Where every depth is meant, as `package.json` for a pnpm install, `**/package.json` says so. An entry that matches
    only at the root is fine as it is.
    """

    def __init__(self, tracked: TrackedPaths) -> None:
        # Each tracked file under every name it or a directory above it has, so an entry looks up its candidates.
        self._by_name: dict[str, list[str]] = {}
        for file in tracked.files:
            for part in dict.fromkeys(file.split("/")):
                self._by_name.setdefault(part, []).append(file)

    def _candidates(self, pattern: SparsePattern) -> list[str]:
        # An unanchored entry is one name, with at most a slash after it.
        name = pattern.entry.body.rstrip("/")
        if not any(character in name for character in "*?["):
            return self._by_name.get(name, [])
        names = [name for name in self._by_name if pattern.name.fullmatch(name)]
        return sorted({file for name in names for file in self._by_name[name]})

    def findings(self, checkout: SparseCheckout) -> list[LooseEntry]:
        if checkout.cone:
            return []
        found: list[LooseEntry] = []
        sparse_set = NonConeSet(checkout)
        for pattern in sparse_set.patterns:
            entry = pattern.entry
            if entry.anchored or entry.negated:
                continue
            nested = [
                path
                for path in self._candidates(pattern)
                if pattern.matches_only_below_root(path) and sparse_set.checks_out(path)
            ]
            if nested:
                found.append(LooseEntry(entry, len(nested), nested[0]))
        return found
