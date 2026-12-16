"""The links answer: every tracked symlink under some directories and the repo paths it runs through.

For each link it lists each repo path the link runs through: each hop of the chain, the real location of the link and
of each hop (a symlinked directory on the way names a path that is not the link's own), and the real path the chain
ends at. A change to any of them reaches the link, so the answer lists one pair per link and path, in the format of
Links evidence in REFERENCE.md. It reads the head tree only, without revision stamps; `postmono.evidence.envelope` adds
them.

A failed `git ls-files` raises ReaderError and writes nothing, and `pick` widens the plan for missing evidence.
"""

import os
from pathlib import Path

from postmono.paths import is_under
from postmono.readers.checkout import RepoSources

MAX_HOPS = 40


class LinkReader:
    def __init__(self, root: Path) -> None:
        self.root = str(root.absolute())
        self.real_root = os.path.realpath(self.root)
        self.sources = RepoSources(Path(self.root))

    def links(self, under: list[str]) -> list[str]:
        """The tracked symlinks inside any of the `under` directories, in git's index order."""
        directories = [directory.rstrip("/") for directory in under]
        return [
            path
            for path in self.sources.tracked_symlinks()
            if any(is_under(path, directory) for directory in directories)
        ]

    def _real_location(self, full: str) -> str | None:
        try:
            directory = os.path.realpath(os.path.dirname(full), strict=True)
        except OSError:
            # A deleted directory has no real location, and its text path is already in the list.
            return None
        return os.path.relpath(os.path.join(directory, os.path.basename(full)), self.real_root)

    def run_paths(self, link: str) -> list[str]:
        paths: list[str] = []
        current = os.path.join(self.root, link)
        real = self._real_location(current)
        if real is not None:
            paths.append(real)
        for _ in range(MAX_HOPS):
            if not os.path.islink(current):
                break
            # Joined unnormalized, so the file system resolves a symlinked directory before a `..` after it. The text
            # path is the normalized one, so a dangling chain still names its deleted file.
            current = os.path.join(os.path.dirname(current), os.readlink(current))
            paths.append(os.path.relpath(os.path.normpath(current), self.root))
            real = self._real_location(current)
            if real is not None:
                paths.append(real)
        try:
            paths.append(os.path.relpath(os.path.realpath(current, strict=True), self.real_root))
        except OSError:
            pass
        return [path for path in dict.fromkeys(paths) if path != link]

    def evidence(self, under: list[str]) -> dict:
        # Every link counts, also one where no test runs. A link too many can only run more.
        links = self.links(under)
        pairs = [{"link": link, "target": target} for link in links for target in self.run_paths(link)]
        return {"format": 1, "links": pairs}
