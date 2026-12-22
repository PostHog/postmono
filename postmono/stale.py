"""Finds what a policy still names and the repo no longer needs, for `postmono check --root`.

Nothing updates a policy when files move. A glob that matches no tracked file is often a path that a rename or a
deletion left behind, and a `[lanes]` row that the rows above it cover decides nothing.
"""

import glob
import bisect
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any

from postmono.config import Config, ConfigError, TableReader
from postmono.globs import GlobContainment, GlobOverlap, GlobSet, is_literal, literal_start
from postmono.lanes_model import LaneModel, LaneRule
from postmono.paths import is_repo_path
from postmono.tracked import TrackedPaths

CHECK_KEYS = ("blocking", "unmatched_ok")
TRIPWIRE_LABEL = "[lanes] tripwires["
ALIAS_LABEL = "[lanes.aliases]"
ROOT_SUFFIX = " root"


@dataclass(frozen=True)
class CheckSettings:
    # Whether a finding fails the check. Without it, each one is a warning.
    blocking: bool = False
    # The policy's globs that match no tracked file on purpose.
    unmatched_ok: tuple[str, ...] = ()


class CheckSettingsReader(TableReader):
    """Reads the `[check]` table of the parsed policy."""

    def _strings(self, table: dict[str, Any], key: str, where: str) -> list[str]:
        value = table.get(key, [])
        if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
            raise ConfigError(f"{where} {key} must be a list of strings")
        return value

    def read(self, data: dict[str, Any]) -> CheckSettings:
        table = self._table(data, "check", "[check]")
        self._keys(table, CHECK_KEYS, "[check]")
        blocking = table.get("blocking", False)
        if not isinstance(blocking, bool):
            raise ConfigError("[check] blocking must be true or false")
        unmatched_ok = tuple(self._strings(table, "unmatched_ok", "[check]"))
        for pattern in unmatched_ok:
            # An alias prefix ends in a slash, which no glob does.
            if not is_repo_path(pattern.removeprefix("!").removesuffix("/")):
                raise ConfigError(f"[check] unmatched_ok names {pattern!r}, which is no relative path inside the repo")
        return CheckSettings(blocking, unmatched_ok)


class PathMatcher:
    """Whether a glob matches any path of a list, as the engine matches one."""

    def __init__(self, paths: list[str] | set[str]) -> None:
        self.paths = sorted(paths)

    def matches(self, pattern: str) -> bool:
        """Matches only the paths that start with the pattern's text in front of its first wildcard."""
        if is_literal(pattern):
            path = str(PurePosixPath(pattern))
            index = bisect.bisect_left(self.paths, path)
            return index < len(self.paths) and self.paths[index] == path
        prefix = literal_start(pattern)
        globs = GlobSet([pattern])
        for path in self.paths[bisect.bisect_left(self.paths, prefix) :]:
            if not path.startswith(prefix):
                return False
            if globs.match(path):
                return True
        return False


class UnmatchedGlobs:
    """Collects the globs of a policy that match nothing git tracks, apart from those `unmatched_ok` names."""

    def __init__(self, tracked: list[str], unmatched_ok: tuple[str, ...]) -> None:
        self.tracked = tracked
        self.files = PathMatcher(tracked)
        self.unmatched_ok = unmatched_ok
        self.held: set[str] = set()
        self.excused: set[str] = set()

    def _unmatched(self, names: Sequence[str], matches: Callable[[str], bool]) -> list[str]:
        self.held.update(names)
        unmatched = [name for name in names if not matches(name)]
        self.excused.update(name for name in unmatched if name in self.unmatched_ok)
        return [name for name in unmatched if name not in self.unmatched_ok]

    def _unmatched_globs(self, patterns: tuple[str, ...], matches: Callable[[str], bool]) -> list[str]:
        # An exclusion that names one file counts too: after a rename the list takes the file it kept out. One with a
        # wildcard may keep out files that do not exist yet.
        checked = [pattern for pattern in patterns if not pattern.startswith("!") or is_literal(pattern)]
        return self._unmatched(checked, lambda pattern: matches(pattern.removeprefix("!")))

    def planner(self, config: Config) -> list[str]:
        """The findings in the glob lists the planner reads."""
        return [
            f"{where} names {pattern!r}, which matches no tracked file"
            for where, globs in config.named_globs()
            for pattern in self._unmatched_globs(globs.patterns, self.files.matches)
        ]

    def lanes(self, model: LaneModel) -> list[str]:
        """The findings in the paths of `[lanes]`, each read as the engine reads it.

        A root and an alias prefix are directories, compared as text, so a wildcard character in one stands for
        itself. The rest are globs. A tripwire sees each file after its alias, and every other list sees the file as
        changed. A row such as `["web", "web/**"]` names the directory for a file or a submodule in its place, so a
        glob that matches a directory with a tracked file in it counts as matched.
        """
        tracked = TrackedPaths(self.tracked)
        paths = PathMatcher(tracked.paths)
        aliased = PathMatcher(TrackedPaths([model.canonical(file) for file in self.tracked]).paths)

        def holds_files(directory: str) -> bool:
            return bool(tracked.files_under(directory.removesuffix("/")))

        found: list[str] = []
        for where, patterns in model.path_globs:
            if where.startswith(TRIPWIRE_LABEL):
                for pattern in self._unmatched_globs(patterns, aliased.matches):
                    after = " once [lanes.aliases] is applied" if paths.matches(pattern) else ""
                    found.append(f"{where} names {pattern!r}, which matches no tracked file{after}")
                continue
            if where.startswith(ALIAS_LABEL):
                # Only the prefix. The path an alias leads to needs no file, since only the tripwires see it.
                unmatched = self._unmatched(patterns[:1], holds_files)
            elif where.endswith(ROOT_SUFFIX):
                unmatched = self._unmatched(patterns, holds_files)
            elif where.startswith("[lanes"):
                unmatched = self._unmatched_globs(patterns, paths.matches)
            else:
                continue
            found += [f"{where} names {pattern!r}, which matches no tracked file" for pattern in unmatched]
        return found

    def unneeded(self, whole: bool) -> list[str]:
        """The `unmatched_ok` entries that excuse no glob of the policies read so far. `whole` says those are the whole
        policy file, so a glob that none of them holds is gone."""
        found: list[str] = []
        for pattern in self.unmatched_ok:
            if pattern in self.excused:
                continue
            if pattern in self.held:
                found.append(f"[check] unmatched_ok names {pattern!r}, which now matches a tracked file")
            elif whole:
                found.append(f"[check] unmatched_ok names {pattern!r}, which no checked glob list holds")
        return found


@dataclass(frozen=True)
class LaneRow:
    """A tripwire or a path rule by its place in the policy, such as `tripwires[2]`."""

    where: str
    rule: LaneRule
    # Whether the row stops every file its paths match, whatever the facts, the units and the change are.
    takes: bool

    def name(self) -> str:
        return self.where if self.rule.id == self.where else f"{self.where} {self.rule.id!r}"


class ShadowedRows:
    """Finds the `[lanes]` rows that never decide a file, since the rows above them take every path they can match.

    It compares the globs, not the tracked files. A last row that catches what no row above places, such as `lib/**`,
    is there for files to come, so it is no finding while every file of today has a row. For the same reason a row
    counts only when the comparison is certain, so some shadowed rows are not found.
    """

    def __init__(self, model: LaneModel) -> None:
        self.model = model
        # The engine passes a tripwire without lanes when its consumers fact lists no consumer for the file.
        self.tripwires = [
            LaneRow(f"tripwires[{index}]", rule, takes=rule.consumers is None or bool(rule.lanes))
            for index, rule in enumerate(model.tripwires)
        ]
        self.rules = [
            LaneRow(f"paths[{index}]", rule, takes=self._rule_takes(rule)) for index, rule in enumerate(model.rules)
        ]

    def _rule_takes(self, rule: LaneRule) -> bool:
        """Whether the engine never hands a file that the rule's paths match to the next rule. The kinds `add` and
        `linked` always do, and `crate` does for a file in no crate."""
        if rule.if_target is not None:
            return False
        if rule.kind == "claim":
            return rule.evidence is None and rule.unavailable == "widen"
        return rule.kind in ("inert", "partition", "unit")

    def _covers(self, globs: GlobSet, pattern: str) -> bool:
        """Whether `globs` match every path that `pattern` matches."""
        # Containment is slow for rows of many globs, and one that starts with other text cannot contain the pattern.
        near = [include for include in globs.include if pattern.startswith(literal_start(include))]
        if not any(GlobContainment(include, pattern).holds() for include in near):
            return False
        excludes = [exclude[1:] for exclude in globs.patterns if exclude.startswith("!")]
        return not any(GlobOverlap(exclude, pattern).exists() for exclude in excludes)

    def _taker(self, rows: list[LaneRow], pattern: str) -> LaneRow | None:
        for row in rows:
            if row.takes and self._covers(row.rule.paths, pattern):
                return row
        return None

    def _claiming_tripwire(self, pattern: str) -> LaneRow | None:
        """The tripwire that keeps every path of a path rule's `pattern` from the path rules. A `pass` tripwire above
        it may send a path on to them, and an alias may show the tripwires another path than the rules see."""
        if any(GlobOverlap(f"{glob.escape(prefix)}**", pattern).exists() for prefix in self.model.aliases):
            return None
        taker = self._taker(self.tripwires, pattern)
        if taker is None:
            return None
        for row in self.tripwires[: self.tripwires.index(taker) + 1]:
            if row.rule.kind == "pass" and any(GlobOverlap(sent, pattern).exists() for sent in row.rule.paths.include):
                return None
        return taker

    def _finding(self, row: LaneRow, takers: dict[str, LaneRow | None]) -> list[str]:
        """The finding about `row`, given the row that takes each of its paths, or nothing when one has none."""
        if None in takers.values():
            return []
        taken = ", ".join(f"{pattern!r} by {taker.name()}" for pattern, taker in takers.items() if taker is not None)
        return [f"[lanes] {row.name()} never decides a file, since rows above it take all its paths: {taken}"]

    def findings(self) -> list[str]:
        found: list[str] = []
        for index, row in enumerate(self.tripwires):
            above = self.tripwires[:index]
            found += self._finding(row, {pattern: self._taker(above, pattern) for pattern in row.rule.paths.include})
        for index, row in enumerate(self.rules):
            above = self.rules[:index]
            takers = {
                pattern: self._claiming_tripwire(pattern) or self._taker(above, pattern)
                for pattern in row.rule.paths.include
            }
            found += self._finding(row, takers)
        return found
