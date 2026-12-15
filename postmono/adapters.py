"""The checks PostMono makes that a repo's adapter needs too, so the adapter calls them instead of keeping copies.

The names in `__all__` are the public surface: a minor release keeps them and what they answer. Everything else in
the package may change in any release. REFERENCE.md lists them under "Helpers for an adapter".
"""

from dataclasses import dataclass
from typing import Any

from postmono.globs import GlobContainment, GlobOverlap
from postmono.inputs import EvidenceReader, ImportGraph, Revisions, WatchedAnswerReader
from postmono.paths import is_repo_path

__all__ = [
    "GlobContainment",
    "GlobOverlap",
    "ImportGraph",
    "WatchedGraph",
    "WatchedGraphError",
    "WatchedGraphReader",
    "is_repo_path",
]


class WatchedGraphError(Exception):
    """Why a `watched` answer cannot describe the revisions. The caller reads the answer as unknown."""


@dataclass(frozen=True)
class WatchedGraph:
    """A whole `watched` answer: each group's imported groups, and the groups that pass the level."""

    imports: dict[str, frozenset[str]]
    isolated: frozenset[str]


class WatchedGraphReader:
    """Reads a `watched` answer, format 2, as `pick` reads it, for one head and optionally one base.

    The answer must carry the head stamp, and a base stamp it carries must match. It must also be clean and complete,
    with a closure for every group, as `pick` requires. Anything less raises WatchedGraphError.
    """

    def __init__(self, head: str, base: str | None = None) -> None:
        self.revisions = Revisions(base=base, head=head)

    def read(self, file: str, data: Any) -> WatchedGraph:
        """Reads the parsed JSON of `file`. `file` only names the answer in the error."""
        if not isinstance(data, dict) or data.get("format") != EvidenceReader.WATCHED_FORMAT:
            raise WatchedGraphError(f"{file} is not format {EvidenceReader.WATCHED_FORMAT}")
        stamp_problem = self.revisions.stamp_problem(file, data, require_stamps=True, reads_base=False)
        if stamp_problem:
            raise WatchedGraphError(stamp_problem)
        halves = WatchedAnswerReader(file, data).halves()
        if halves.problem or halves.imports is None or halves.sets is None:
            raise WatchedGraphError(halves.problem or halves.imports_problem or halves.sets_problem)
        return WatchedGraph(imports=halves.imports, isolated=halves.sets.isolated)
