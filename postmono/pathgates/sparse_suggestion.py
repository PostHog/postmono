"""Suggests a non-cone sparse set for a job from the gate that starts it, so that the job checks out what starts it.

Each glob becomes an entry anchored at the repo root: a trailing `/**` becomes the directory, as in `/lib/`, and any
other glob gets a leading `/`. The includes come first, then the negations, since git lets the last entry that matches
decide. A glob that git may read differently from its own dialect, and a negation that may remove a file the gate
starts, is still written, after a `# check:` line that says why. Git reads such a line as a comment.
"""

from collections.abc import Sequence
from dataclasses import dataclass

from postmono.pathgates.gates import SOME, FilterOutput, PathGate, TriggerPaths

CHECK = "# check:"
# A gate with no include starts for every path but its negations, and `/*` checks out every path.
EVERY_PATH = "/*"
# The characters each dialect reads otherwise than git. Picomatch has its own classes, groups and extglobs, and leaves
# a brace group it cannot expand as text. GitHub reads `?` and `+` as quantifiers of the character before. The policy
# reads a class as Python does, which has no POSIX classes and reads `^` as text.
PICOMATCH_SPECIAL = "[](){}"
GITHUB_SPECIAL = "?+["
POLICY_SPECIAL = "["


@dataclass(frozen=True)
class SuggestedEntry:
    """One entry of the suggested set, and why git may read it otherwise than the glob it came from, if it may."""

    entry: str
    check: str | None = None

    def lines(self) -> list[str]:
        return [f"{CHECK} {self.check}", self.entry] if self.check else [self.entry]


def _entry(glob: str) -> str:
    path = glob.removeprefix("./").lstrip("/")
    if path.endswith("/**"):
        return f"/{path.removesuffix('/**')}/"
    return f"/{path}"


def _mid_segment_globstar(glob: str) -> bool:
    """Whether a `**` stands inside a segment, as in `lib/**.py`, which GitHub reads across directories and git does
    not."""
    return any("**" in segment and segment != "**" for segment in glob.split("/"))


class SparseSuggestion:
    """The entries of a non-cone sparse set for a job: the `tooling` globs, the gate's positive globs, each local
    action directory the job runs, and then the gate's negations."""

    def __init__(self, gates: Sequence[PathGate], tooling: Sequence[str], actions: Sequence[str]) -> None:
        self.gates = gates
        self.tooling = tooling
        self.actions = actions

    @staticmethod
    def _glob_check(gate: PathGate, glob: str) -> str | None:
        """Why git may read the glob, one alternative of a gate glob, otherwise than the gate does, or None."""
        if isinstance(gate, TriggerPaths):
            if any(character in glob for character in GITHUB_SPECIAL) or _mid_segment_globstar(glob):
                return f"GitHub reads '{glob}' otherwise than git; its ?, + and [ and a ** inside a segment differ"
            return None
        if any(character in glob for character in PICOMATCH_SPECIAL):
            return f"picomatch reads '{glob}' otherwise than git; its classes, groups and braces differ"
        return None

    def _includes(self, gate: PathGate) -> list[SuggestedEntry]:
        if not gate.positive_globs():
            return [SuggestedEntry(EVERY_PATH)]
        return [
            SuggestedEntry(_entry(alternative), self._glob_check(gate, alternative))
            for glob in gate.positive_globs()
            for alternative in gate.alternatives(glob)
        ]

    def _negations(self, gate: PathGate) -> list[tuple[str, str | None]]:
        """The gate's negated globs, without their `!`, each with why it may remove a file the gate starts, if it
        may."""
        if isinstance(gate, FilterOutput):
            # Under `some` a `!` entry holds for every path its glob does not match, so it adds paths.
            why = f"under the {SOME} quantifier this entry adds every other path" if gate.quantifier == SOME else None
            return [(rule.glob, why) for rule in gate.excludes()]
        if not isinstance(gate, TriggerPaths):
            return []
        found: list[tuple[str, str | None]] = []
        for index, glob in enumerate(gate.paths):
            if glob.startswith("!"):
                later = any(not other.startswith("!") for other in gate.paths[index + 1 :])
                found.append((glob[1:], "a later glob in paths adds paths back" if later else None))
        added_back = any(glob.startswith("!") for glob in gate.paths_ignore)
        why = "a ! glob in paths-ignore adds paths back" if added_back else None
        found += [(glob, why) for glob in gate.paths_ignore if not glob.startswith("!")]
        return found

    def _negation_entries(self) -> list[SuggestedEntry]:
        entries: list[SuggestedEntry] = []
        for gate in self.gates:
            for glob, why in self._negations(gate):
                for alternative in gate.alternatives(glob):
                    # Another gate may start a file that this one removes, and a file one gate starts starts the job.
                    check = why or self._glob_check(gate, alternative)
                    if check is None and len(self.gates) > 1:
                        check = "another gate of the job may start files that this removes"
                    entries.append(SuggestedEntry(f"!{_entry(alternative)}", check))
        for glob in self.tooling:
            if glob.startswith("!"):
                entries.append(SuggestedEntry(f"!{_entry(glob[1:])}", "the gate may start files that this removes"))
        return entries

    def _tooling_entries(self) -> list[SuggestedEntry]:
        entries: list[SuggestedEntry] = []
        for glob in self.tooling:
            if glob.startswith("!"):
                continue
            check = None
            if any(character in glob for character in POLICY_SPECIAL):
                check = f"the policy reads '{glob}' otherwise than git; its classes differ"
            entries.append(SuggestedEntry(_entry(glob), check))
        return entries

    def entries(self) -> list[SuggestedEntry]:
        includes = [*self._tooling_entries(), *(entry for gate in self.gates for entry in self._includes(gate))]
        includes += [SuggestedEntry(f"/{directory}/") for directory in self.actions]
        # Each entry once, where it first stands.
        by_entry: dict[str, SuggestedEntry] = {}
        for entry in [*includes, *self._negation_entries()]:
            by_entry.setdefault(entry.entry, entry)
        return list(by_entry.values())

    def lines(self) -> list[str]:
        """The entries one per line, each `# check:` line before the entry it is about."""
        return [line for entry in self.entries() for line in entry.lines()]
