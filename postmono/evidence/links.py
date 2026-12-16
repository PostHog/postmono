"""The links answer: every tracked symlink under some directories and the repo paths it runs through.

For each link it lists each repo path the link runs through: each hop of the chain, the real location of the link and
of each hop (a symlinked directory on the way names a path that is not the link's own), and the real path the chain
ends at. A change to any of them reaches the link, so the answer lists one pair per link and path, in the format of
Links evidence in REFERENCE.md. It reads the head tree only, without revision stamps; `postmono.evidence.envelope` adds
them.

A path outside the checkout is left out, since no change in the diff can touch it. A failed `git ls-files`, a link to
the checkout root, which every change would reach, and a file system error other than a missing path raise
ReaderError and write nothing, and `pick` widens the plan for missing evidence.
"""

import os
import errno
from pathlib import Path

from postmono.paths import is_repo_path, is_under
from postmono.readers.checkout import ReaderError, RepoSources

MAX_HOPS = 40
# What a chain that ends nowhere raises: a missing path, a file on the way to a directory, or a loop.
MISSING = (errno.ENOENT, errno.ENOTDIR, errno.ELOOP)


def real_path(full: str) -> str | None:
    """The real path of `full`, or None when it ends nowhere. Any other error, such as an unreadable directory, raises
    ReaderError: the answer would lack the paths behind it."""
    try:
        return os.path.realpath(full, strict=True)
    except OSError as error:
        if error.errno in MISSING:
            return None
        raise ReaderError(f"cannot resolve {full}: {error}") from error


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
        directory = real_path(os.path.dirname(full))
        if directory is None:
            # A deleted directory has no real location, and its text path is already in the list.
            return None
        return os.path.relpath(os.path.join(directory, os.path.basename(full)), self.real_root)

    def _links_left_by_dots(self, full: str) -> list[str]:
        """The real location of each directory link that a `..` in `full` steps out of. The normalized path drops such
        a link, but retargeting it moves where `full` ends."""
        if not full.startswith(f"{self.root}/"):
            return []
        found: list[str] = []
        prefix = self.root
        for part in full.removeprefix(f"{self.root}/").split("/"):
            if part == ".." and os.path.islink(prefix):
                real = self._real_location(prefix)
                if real is not None:
                    found.append(real)
            prefix = os.path.join(prefix, part)
        return found

    def _in_checkout(self, link: str, path: str) -> bool:
        if path == ".":
            raise ReaderError(f"{link} runs through the checkout root, which every change reaches")
        return is_repo_path(path)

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
            paths.extend(self._links_left_by_dots(current))
            paths.append(os.path.relpath(os.path.normpath(current), self.root))
            real = self._real_location(current)
            if real is not None:
                paths.append(real)
        end = real_path(current)
        if end is not None:
            paths.append(os.path.relpath(end, self.real_root))
        return [path for path in dict.fromkeys(paths) if path != link and self._in_checkout(link, path)]

    def evidence(self, under: list[str]) -> dict:
        # Every link counts, also one where no test runs. A link too many can only run more.
        links = self.links(under)
        pairs = [{"link": link, "target": target} for link in links for target in self.run_paths(link)]
        return {"format": 1, "links": pairs}
