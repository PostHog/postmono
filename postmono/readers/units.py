"""The directory that holds the units of `[units] glob`, and what sits loose in it."""

import os
from dataclasses import dataclass
from pathlib import PurePosixPath

from postmono.readers.checkout import ReaderError, RepoSources


@dataclass(frozen=True)
class UnitTree:
    # The directory every unit sits directly in, for `[units] glob = "<parent>/*"`.
    parent: str
    # The repo paths that the tracked symlinks directly in `parent` point to, each with `<target>/**`.
    link_targets: tuple[str, ...]


class UnitTreeReader:
    """Reads the unit parent from the unit glob, and resolves every tracked symlink that sits directly in it.

    A file directly in the parent belongs to no unit and loads for all of them, and so does whatever a link there
    points to.
    """

    def __init__(self, sources: RepoSources) -> None:
        self.sources = sources

    def _resolve(self, link: str) -> str:
        target = self.sources.link_target(link)
        resolved = os.path.normpath(os.path.join(PurePosixPath(link).parent.as_posix(), target))
        if os.path.isabs(target) or resolved == ".." or resolved.startswith("../"):
            raise ReaderError(f"the symlink {link} points outside the repo: {target}")
        return PurePosixPath(resolved).as_posix()

    def read(self, unit_glob: str) -> UnitTree:
        parent, separator, star = unit_glob.rpartition("/")
        if not separator or star != "*" or not parent or any(mark in parent for mark in "*?[{"):
            raise ReaderError(f"[units] glob {unit_glob!r} is not <directory>/*")
        targets: list[str] = []
        links = [path for path in self.sources.tracked_symlinks() if PurePosixPath(path).parent.as_posix() == parent]
        for path in links:
            target = self._resolve(path)
            targets.extend([target, f"{target}/**"])
        return UnitTree(parent=parent, link_targets=tuple(sorted(set(targets))))
