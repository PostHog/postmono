"""Checks that paths-filter outputs start every file a list of policy globs admits.

A job that a filter output gates sees no change to a file the output misses. When the policy admits such a file, a
change to it alone lands without the tests the policy asks for. The outputs may start more, never less.

A glob passes without reading files when an output contains it: one of the output's includes contains the glob, and
every exclude of that output that could veto a path of the glob lies inside an exclude that follows the glob in the
policy. Then a file added under the glob later is covered too. When containment cannot be shown, every tracked file
the glob admits is checked instead, for every change type.
"""

from collections.abc import Sequence
from dataclasses import dataclass

from postmono.globs import GlobContainment, GlobOverlap, GlobSet, is_literal
from postmono.pathgates.dialects import Braces, PicomatchGlob
from postmono.pathgates.gates import CHANGE_TYPES, EVERY, SOME, FilterOutput


@dataclass(frozen=True)
class MissedFile:
    """`file`, which the policy glob `glob` admits, starts no output for a change of the types in `change_types`."""

    glob: str
    file: str
    change_types: tuple[str, ...]


@dataclass(frozen=True)
class Coverage:
    """What `FilterCoverage.check` found, and how many globs it proved by containment or checked file by file."""

    missed: tuple[MissedFile, ...]
    proven: int
    checked_per_file: int


class FilterCoverage:
    def __init__(self, tracked: list[str]) -> None:
        self.tracked = tracked

    @staticmethod
    def _comparable(glob: str) -> list[str] | None:
        """The brace options of a filter glob as repo paths, or None when one of them does not read as GlobSet reads
        it. A `**` inside a brace group spans no `/` next to the group, as in `src/{**,a}/b`, which needs `src/x/b`, so
        its expansion would claim more than the glob matches."""
        if _globstar_in_braces(glob):
            return None
        alternatives = [alternative.removeprefix("./") for alternative in Braces(glob).expand()]
        if not all(PicomatchGlob(alternative).reads_as_globset() for alternative in alternatives):
            return None
        return alternatives

    def _output_contains(self, output: FilterOutput, glob: str, later_excludes: list[str]) -> bool:
        # Under `every` each entry narrows the output, which this proof does not follow, so its files get checked.
        if output.quantifier == EVERY:
            return False
        # An include limited to some change types starts no file for the others.
        includes = [
            outer
            for rule in output.includes()
            if rule.change_types is None
            for outer in self._comparable(rule.glob) or []
        ]
        if not any(GlobContainment(outer, glob).holds() for outer in includes):
            return False
        # Under `some` a `!` entry only adds paths, so nothing can veto.
        if output.quantifier == SOME:
            return True
        for rule in output.excludes():
            alternatives = self._comparable(rule.glob)
            if alternatives is None:
                return False
            # Picomatch lets a trailing `/**` match its directory too, which GlobSet does not, so that is one more veto.
            vetoes = [*alternatives, *(veto.removesuffix("/**") for veto in alternatives if veto.endswith("/**"))]
            for veto in vetoes:
                if not GlobOverlap(veto, glob).exists():
                    continue
                if not any(GlobContainment(later, veto).holds() for later in later_excludes):
                    return False
        return True

    def _missed(self, glob: str, later_excludes: list[str], outputs: Sequence[FilterOutput]) -> list[MissedFile]:
        admitted = GlobSet([glob, *(f"!{pattern}" for pattern in later_excludes)])
        files = [glob] if is_literal(glob) else self.tracked
        missed: list[MissedFile] = []
        for file in files:
            if not admitted.match(file):
                continue
            change_types = tuple(
                change_type
                for change_type in CHANGE_TYPES
                if not any(output.fires(file, change_type) for output in outputs)
            )
            if change_types:
                missed.append(MissedFile(glob, file, change_types))
        return missed

    def check(self, globs: Sequence[str], outputs: Sequence[FilterOutput]) -> Coverage:
        """Checks the policy globs `globs`, read as GlobSet reads them, against `outputs`, any of which may start a
        file. A `!` glob removes what the globs before it admit, so it counts for those globs only."""
        missed: list[MissedFile] = []
        proven = 0
        checked_per_file = 0
        for index, glob in enumerate(globs):
            if glob.startswith("!"):
                continue
            later_excludes = [pattern[1:] for pattern in globs[index + 1 :] if pattern.startswith("!")]
            if any(self._output_contains(output, glob, later_excludes) for output in outputs):
                proven += 1
                continue
            checked_per_file += 1
            missed.extend(self._missed(glob, later_excludes, outputs))
        return Coverage(missed=tuple(dict.fromkeys(missed)), proven=proven, checked_per_file=checked_per_file)


def _globstar_in_braces(glob: str) -> bool:
    """Whether a `**` stands inside a brace group at any depth, as in `src/{**,{a,b}}/x`."""
    depth = 0
    index = 0
    while index < len(glob):
        character = glob[index]
        if character == "\\":
            index += 2
            continue
        if character == "{":
            depth += 1
        elif character == "}" and depth:
            depth -= 1
        elif depth and glob.startswith("**", index):
            return True
        index += 1
    return False
