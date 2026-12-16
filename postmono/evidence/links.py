"""The links answer: every tracked symlink under some directories and the repo paths it runs through.

For each link it lists each repo path the link runs through: each hop of the chain, the real location of the link and
of each hop (a symlinked directory on the way names a path that is not the link's own), every directory link the file
system resolves on the way to a hop that the hop's path does not already run through, and the real path the chain ends
at. A change to any of them reaches the link, so the answer lists one pair per link and path, in the format of
Links evidence in REFERENCE.md. It reads the head tree only, without revision stamps; `postmono.evidence.envelope` adds
them.

A path outside the checkout is left out, since no change in the diff can touch it. A failed `git ls-files`, a link to
the checkout root, which every change would reach, and a file system error other than a missing path raise
ReaderError and write nothing, and `pick` widens the plan for missing evidence.
"""

import os
import stat
import errno
from pathlib import Path

from postmono.paths import is_repo_path, is_under
from postmono.readers.checkout import ReaderError, RepoSources

MAX_HOPS = 40
# How many symlinks one path may resolve through, the Linux limit. Past it the path ends nowhere, as with ELOOP.
MAX_LINKS = 40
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

    def _directory_links(self, directory: str) -> list[str]:
        """The real location of every symlink the file system resolves on the way to `directory`, in the order it
        resolves them. That holds a link inside the target of another link, and one that a later `..` steps out of:
        the normalized path names neither, but retargeting either moves where the path ends. The walk stops where the
        path ends nowhere, as `real_path` does."""
        if directory.startswith(f"{self.root}/"):
            resolved, rest = self.real_root, directory.removeprefix(f"{self.root}/")
        else:
            resolved, rest = "/", directory
        pending = list(reversed(rest.split("/")))
        found: list[str] = []
        while pending and len(found) < MAX_LINKS:
            part = pending.pop()
            if part in ("", "."):
                continue
            if part == "..":
                resolved = os.path.dirname(resolved)
                continue
            candidate = os.path.join(resolved, part)
            try:
                if not stat.S_ISLNK(os.lstat(candidate).st_mode):
                    resolved = candidate
                    continue
                target = os.readlink(candidate)
            except OSError as error:
                if error.errno in MISSING:
                    return found
                raise ReaderError(f"cannot resolve {directory}: {error}") from error
            found.append(os.path.relpath(candidate, self.real_root))
            if target.startswith("/"):
                resolved = "/"
            pending.extend(reversed(target.split("/")))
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
            text = os.path.relpath(os.path.normpath(current), self.root)
            # A directory link the text path runs through is already covered: a change to it is above that path.
            paths.extend(
                directory_link
                for directory_link in self._directory_links(os.path.dirname(current))
                if not is_under(text, directory_link)
            )
            paths.append(text)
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
