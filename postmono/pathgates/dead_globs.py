"""Finds path globs that no longer point at anything.

CI files name paths by hand, and nothing updates them when code moves. A glob that names the old path stops matching,
and the job it gates stops starting, with no error.

A glob is dead when its anchor, the fixed path in front of its first wildcard segment (see `anchor`), is no tracked
file and no directory that holds one. A glob whose first segment is already a wildcard, such as `**/tox.ini`, watches
for files that may not exist yet and is never dead. Negations and `${{ }}` expressions are not checked.

A trigger glob with braces or an extglob group is reported as unreadable instead: GitHub reads those characters
literally, so the glob matches no real path.
"""

from dataclasses import dataclass

from postmono.pathgates.dialects import Braces, GithubGlob, anchor, is_negated
from postmono.pathgates.gates import PathGlob
from postmono.pathgates.tracked import TrackedPaths
from postmono.paths import rebase


@dataclass(frozen=True)
class DeadGlob:
    """`path_glob` anchors on `anchor`, which is no tracked path."""

    path_glob: PathGlob
    anchor: str


@dataclass(frozen=True)
class UnreadableGlob:
    """`path_glob` cannot match as written, for `reason`."""

    path_glob: PathGlob
    reason: str


class DeadGlobs:
    def __init__(self, tracked: TrackedPaths) -> None:
        self.tracked = tracked

    def _missing_anchor(self, glob: str, base: str) -> str | None:
        """The anchor of `glob` when it is no tracked path, or None when it is one or the glob has none."""
        resolved = rebase(base, glob) if base else glob
        if resolved is None:
            return glob
        literal = anchor(resolved)
        if not literal or literal in self.tracked:
            return None
        return literal

    def dead_anchors(self, path_glob: PathGlob) -> list[str]:
        """The missing anchors of the glob, one per brace option that no combination keeps alive.

        A brace glob often spans a matrix, such as several packages times several subdirectories, where not every
        package has every subdirectory. So an option is dead only when every combination that picks it is dead.
        """
        glob = path_glob.glob.strip()
        if not glob or is_negated(glob) or glob.startswith("$"):
            return []
        matrix = [(picks, self._missing_anchor(text, path_glob.base)) for picks, text in Braces(glob).matrix()]
        if len(matrix) == 1 and not matrix[0][0]:
            missing = matrix[0][1]
            return [missing] if missing is not None else []
        dead: list[str] = []
        for index in range(len(matrix[0][0])):
            for option in dict.fromkeys(picks[index] for picks, _ in matrix):
                anchors = [missing for picks, missing in matrix if picks[index] == option]
                if all(missing is not None for missing in anchors) and anchors[0] not in dead:
                    dead.append(anchors[0])
        return dead

    def findings(self, path_globs: list[PathGlob]) -> list[DeadGlob | UnreadableGlob]:
        """The dead and unreadable globs among `path_globs`, in order, each glob once."""
        found: list[DeadGlob | UnreadableGlob] = []
        for path_glob in dict.fromkeys(path_globs):
            if "${{" in path_glob.glob:
                continue
            reason = GithubGlob(path_glob.glob).unsupported() if path_glob.trigger else None
            if reason is not None:
                found.append(UnreadableGlob(path_glob, reason))
                continue
            found.extend(DeadGlob(path_glob, missing) for missing in self.dead_anchors(path_glob))
        return found
