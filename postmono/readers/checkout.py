"""Reads a checkout: the files git tracks, and the text of a file in the work tree."""

import os
import tomllib
import subprocess
import configparser
from pathlib import Path
from typing import Any

SYMLINK_MODE = "120000"


class ReaderError(Exception):
    """A source that a reader cannot read whole. The caller writes no answer from it, since a partial list would
    narrow what runs."""


class RepoSources:
    """Reads repo paths under `root`. It lists the tracked files once, on the first call that needs them, and reads
    each file once. A source it cannot read raises ReaderError, so no reader goes on with a partial list."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self._texts: dict[str, str] = {}
        # Every index entry's path in git's order, and the ones whose mode is a symlink.
        self._tracked: list[str] | None = None
        self._symlinks: list[str] = []
        self._tracked_set: set[str] | None = None

    def text(self, path: str) -> str:
        if path not in self._texts:
            try:
                self._texts[path] = (self.root / path).read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as error:
                raise ReaderError(f"cannot read {path}: {error}") from error
        return self._texts[path]

    def toml(self, path: str) -> dict[str, Any]:
        try:
            return tomllib.loads(self.text(path))
        except tomllib.TOMLDecodeError as error:
            raise ReaderError(f"cannot parse {path}: {error}") from error

    def ini(self, path: str) -> configparser.ConfigParser:
        parser = configparser.ConfigParser(interpolation=None)
        try:
            parser.read_string(self.text(path), source=path)
        except configparser.Error as error:
            raise ReaderError(f"cannot parse {path}: {error}") from error
        return parser

    def is_file(self, path: str) -> bool:
        return (self.root / path).is_file()

    def link_target(self, path: str) -> str:
        try:
            return os.readlink(self.root / path)
        except OSError as error:
            raise ReaderError(f"cannot read the symlink {path}: {error}") from error

    def _list_index(self) -> list[str]:
        """Every tracked path. Also fills `_symlinks` on the first call."""
        if self._tracked is not None:
            return self._tracked
        command = ["git", "ls-files", "-s", "-z"]
        try:
            # Read as bytes: text mode would turn a carriage return in a path into a line feed.
            output = subprocess.run(command, cwd=self.root, capture_output=True, check=True).stdout.decode("utf-8")
        except (OSError, subprocess.CalledProcessError, UnicodeDecodeError) as error:
            raise ReaderError(f"cannot list tracked files: {error}") from error
        tracked: list[str] = []
        for entry in output.split("\0"):
            if not entry:
                continue
            metadata, _, path = entry.partition("\t")
            tracked.append(path)
            if metadata.split(" ")[0] == SYMLINK_MODE:
                self._symlinks.append(path)
        self._tracked = tracked
        return tracked

    def tracked(self) -> list[str]:
        return self._list_index()

    def tracked_set(self) -> set[str]:
        if self._tracked_set is None:
            self._tracked_set = set(self.tracked())
        return self._tracked_set

    def tracked_symlinks(self) -> list[str]:
        self._list_index()
        return self._symlinks
