"""Path gates: the path lists that decide whether a CI job starts for a change.

A workflow trigger's path lists and a paths-filter output read the same-looking globs differently, so a check that
asks whether a gate starts for a file has to know which kind it holds.

- `TriggerPaths`: GitHub's `on.<event>.paths` and `paths-ignore`. The globs use GitHub's syntax (see `GithubGlob`) and
  apply in order, so a later glob adds back a path that an earlier `!` glob removed. GitHub reads every changed file
  the same way, whatever its change type.
- `FilterOutput`: one output of a paths-filter step. The globs are picomatch globs (see `PicomatchGlob`), and braces
  expand. An entry may carry change types, as in `added|modified: 'src/**'`, and then matches only files changed that
  way. How the entries combine is the output's quantifier:
  - `SOME`, the default of `dorny/paths-filter`: one entry that holds is enough, where a `!` entry holds for every
    path its glob does not match, so it adds paths instead of removing them.
  - `EVERY`, dorny's `predicate-quantifier: every`: every entry must hold.
  - `VETO`, which a copy of the action may run instead: one include must match, or there is none, and any `!` entry
    that matches vetoes, wherever it stands.
"""

from dataclasses import dataclass
from typing import Protocol

from postmono.pathgates.dialects import Braces, GithubGlob, PicomatchGlob, is_negated

CHANGE_TYPES = ("added", "modified", "deleted")
SOME = "some"
EVERY = "every"
VETO = "veto"
QUANTIFIERS = (SOME, EVERY, VETO)


@dataclass(frozen=True)
class PathGlob:
    """One glob as a CI file writes it, with where: the repo file and a location inside it, for messages.

    `base` is the directory a relative glob starts from, empty for the repo root. `trigger` marks a workflow trigger
    glob, which GitHub reads in its own syntax.
    """

    source: str
    location: str
    glob: str
    base: str = ""
    trigger: bool = False


class PathGate(Protocol):
    """What the checks ask of a gate. `TriggerPaths` and `FilterOutput` answer it, each in its own dialect."""

    def positive_globs(self) -> list[str]:
        """The globs that add paths, in order, without the ones that remove paths."""
        ...

    def alternatives(self, glob: str) -> list[str]:
        """The globs that one of the gate's globs stands for, such as each option of a brace group."""
        ...

    def glob_matches(self, glob: str, path: str) -> bool:
        """Whether one glob, read in the gate's dialect, matches the path."""
        ...

    def fires(self, path: str, change_type: str = "modified") -> bool:
        """Whether a change of that type to the path starts the gate."""
        ...

    def excluded(self, path: str, change_type: str = "modified") -> bool:
        """Whether a positive glob selects the path but a negation takes it out again."""
        ...


class TriggerPaths:
    """A workflow trigger's `paths` and `paths-ignore`, as GitHub reads them. Either may be empty."""

    def __init__(self, paths: list[str] | None = None, paths_ignore: list[str] | None = None) -> None:
        self.paths = [glob.strip() for glob in paths or [] if glob.strip()]
        self.paths_ignore = [glob.strip() for glob in paths_ignore or [] if glob.strip()]

    @staticmethod
    def _last_match_includes(globs: list[str], path: str) -> bool:
        included = False
        for glob in globs:
            if glob.startswith("!"):
                if GithubGlob(glob[1:]).match(path):
                    included = False
            elif GithubGlob(glob).match(path):
                included = True
        return included

    def positive_globs(self) -> list[str]:
        return [glob for glob in self.paths if not glob.startswith("!")]

    def alternatives(self, glob: str) -> list[str]:
        return [glob]

    def glob_matches(self, glob: str, path: str) -> bool:
        return GithubGlob(glob).match(path)

    def fires(self, path: str, change_type: str = "modified") -> bool:
        if self.paths and not self._last_match_includes(self.paths, path):
            return False
        return not (self.paths_ignore and self._last_match_includes(self.paths_ignore, path))

    def excluded(self, path: str, change_type: str = "modified") -> bool:
        selected = any(GithubGlob(glob).match(path) for glob in self.positive_globs())
        return selected and not self.fires(path, change_type)


@dataclass(frozen=True)
class FilterRule:
    """One entry of a paths-filter output. `glob` has no leading `!`; `negated` says whether it had one."""

    glob: str
    negated: bool
    # None matches every change type.
    change_types: frozenset[str] | None = None

    def matches(self, path: str, change_type: str) -> bool:
        if self.change_types is not None and change_type not in self.change_types:
            return False
        return PicomatchGlob(self.glob).match(path)

    def holds(self, path: str, change_type: str) -> bool:
        """Whether the entry holds as dorny reads it, where a `!` entry holds for a path its glob does not match."""
        if self.change_types is not None and change_type not in self.change_types:
            return False
        return PicomatchGlob(self.glob).match(path) is not self.negated


class FilterOutput:
    """One output of a paths-filter step, from its entries as a YAML parser gives them.

    An entry is a glob, a list of entries (a YAML alias nests one), or a map from change types, such as
    `added|modified`, to a glob or a list of globs. `dorny/paths-filter` fails the step on any other value, so it
    raises ValueError. `quantifier` is one of `QUANTIFIERS`.
    """

    def __init__(self, entries: object, quantifier: str) -> None:
        if quantifier not in QUANTIFIERS:
            raise ValueError(f"unknown quantifier {quantifier!r}")
        self.rules = self._parse(entries)
        self.quantifier = quantifier

    @staticmethod
    def _rule(glob: str, change_types: frozenset[str] | None) -> FilterRule:
        if is_negated(glob):
            return FilterRule(glob[1:], True, change_types)
        return FilterRule(glob, False, change_types)

    @classmethod
    def _globs(cls, value: object, key: object) -> list[str]:
        """The globs a change type maps to: a glob, or a list of globs at any depth."""
        if isinstance(value, str):
            return [value]
        if isinstance(value, list):
            return [glob for item in value for glob in cls._globs(item, key)]
        raise ValueError(f"maps {key!r} to {value!r}, which is no glob or list of globs")

    @classmethod
    def _parse(cls, entries: object) -> list[FilterRule]:
        if isinstance(entries, list):
            return [rule for entry in entries for rule in cls._parse(entry)]
        if isinstance(entries, str):
            return [cls._rule(entries.strip(), None)]
        if not isinstance(entries, dict):
            raise ValueError(f"has the entry {entries!r}, which is no glob, list or map of globs")
        rules: list[FilterRule] = []
        for key, value in entries.items():
            change_types = frozenset(part.strip().lower() for part in str(key).split("|") if part.strip())
            rules.extend(cls._rule(glob.strip(), change_types) for glob in cls._globs(value, key))
        return rules

    def includes(self) -> list[FilterRule]:
        return [rule for rule in self.rules if not rule.negated]

    def excludes(self) -> list[FilterRule]:
        return [rule for rule in self.rules if rule.negated]

    def positive_globs(self) -> list[str]:
        return [rule.glob for rule in self.includes()]

    def alternatives(self, glob: str) -> list[str]:
        return Braces(glob).expand()

    def glob_matches(self, glob: str, path: str) -> bool:
        return PicomatchGlob(glob).match(path)

    def fires(self, path: str, change_type: str = "modified") -> bool:
        if self.quantifier == SOME:
            return any(rule.holds(path, change_type) for rule in self.rules)
        if self.quantifier == EVERY:
            return all(rule.holds(path, change_type) for rule in self.rules)
        includes = self.includes()
        included = not includes or any(rule.matches(path, change_type) for rule in includes)
        return included and not any(rule.matches(path, change_type) for rule in self.excludes())

    def excluded(self, path: str, change_type: str = "modified") -> bool:
        if self.quantifier == EVERY:
            # Every include holds, so only a `!` entry can be why the output does not fire.
            includes_hold = all(rule.holds(path, change_type) for rule in self.includes())
            return includes_hold and not self.fires(path, change_type)
        selected = any(rule.matches(path, change_type) for rule in self.includes())
        return selected and not self.fires(path, change_type)


@dataclass(frozen=True)
class LocatedGate:
    """One gate with where it is written: the repo file and a location inside it, for messages."""

    source: str
    location: str
    gate: TriggerPaths | FilterOutput
