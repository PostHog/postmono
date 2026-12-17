"""The checks PostMono makes that a repo's adapter needs too, so the adapter calls them instead of keeping copies.

The names in `__all__` are the public surface: a minor release keeps them and what they answer. Everything else in
the package may change in any release. REFERENCE.md lists them under "Helpers for an adapter".
"""

import re
import posixpath
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from fnmatch import fnmatchcase
from typing import Any

from postmono.globs import GlobContainment, GlobOverlap
from postmono.inputs import EvidenceReader, ImportGraph, Revisions, WatchedAnswerReader
from postmono.paths import is_repo_path, is_under

__all__ = [
    "GlobContainment",
    "GlobOverlap",
    "ImportGraph",
    "UvSources",
    "UvSourcesError",
    "WatchedGraph",
    "WatchedGraphError",
    "WatchedGraphReader",
    "is_repo_path",
    "is_under",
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


PYPROJECT = "pyproject.toml"
# Source keys that name no directory of the checkout.
REMOTE_SOURCE_KEYS = ("git", "url", "index")
NAME_SEPARATORS = re.compile(r"[-_.]+")

# Parses the pyproject.toml at a repo path, or returns None when there is none.
PyprojectLoader = Callable[[str], Mapping[str, Any] | None]


class UvSourcesError(Exception):
    """A `[tool.uv.sources]` or `[tool.uv.workspace]` entry that names no place in the repo. The caller cannot tell
    which local packages the project installs, so it reads the answer as unknown."""


class UvSources:
    """The repo directories a uv project installs from the checkout, as `[tool.uv.sources]` names them.

    A `path` source is relative to the directory of the pyproject.toml that names it, and a `workspace = true` source
    names the workspace member whose `[project] name` matches. Sources that name no repo path (`git`, `url`, `index`)
    are skipped. Each directory found is read in turn, so a local package's own local packages count too, and a
    workspace member also gets its workspace root's sources, as uv applies them to every member.

    `load` parses the pyproject.toml at a repo path, or returns None when the repo has none there; it is called once per
    path. `pyprojects` lists the repo's pyproject.toml paths, which a workspace member glob such as `packages/*` or
    `packages/**/app` is matched against; without it, a member glob is refused. Every entry counts, whether or not the project lists the dependency, since a caller that
    admits more paths never runs less.
    """

    def __init__(self, load: PyprojectLoader, pyprojects: Collection[str] = ()) -> None:
        self.load = load
        self.pyprojects = pyprojects
        self._loaded: dict[str, Mapping[str, Any] | None] = {}
        # Each workspace root's directories and members by name, since every member's sources read them again.
        self._workspaces: dict[str, tuple[list[str], dict[str, str]]] = {}

    def _load(self, path: str) -> Mapping[str, Any] | None:
        """The parsed pyproject.toml at `path`. Every project of a workspace reads every member, so each is parsed once."""
        if path not in self._loaded:
            self._loaded[path] = self.load(path)
        return self._loaded[path]

    @staticmethod
    def _normalized(name: str) -> str:
        """A package name as PEP 503 compares it."""
        return NAME_SEPARATORS.sub("-", name).lower()

    @staticmethod
    def _file(directory: str) -> str:
        return f"{directory}/{PYPROJECT}" if directory else PYPROJECT

    @staticmethod
    def _uv(pyproject: Mapping[str, Any]) -> Mapping[str, Any]:
        tool = pyproject.get("tool")
        uv = tool.get("uv") if isinstance(tool, Mapping) else None
        return uv if isinstance(uv, Mapping) else {}

    def _join(self, directory: str, path: str, where: str) -> str:
        """`path`, relative to `directory`, as a repo path, `""` for the repo root."""
        joined = posixpath.normpath(posixpath.join(directory, path)) if not posixpath.isabs(path) else path
        if joined == ".":
            return ""
        if not is_repo_path(joined):
            raise UvSourcesError(f"{where} names {path!r}, which is no path inside the repo")
        return joined

    def _member_directories(self, root: str, workspace: Mapping[str, Any]) -> list[str]:
        where = f"{self._file(root)} [tool.uv.workspace]"
        listed = [workspace.get("members", []), workspace.get("exclude", [])]
        if not all(isinstance(value, list) and all(isinstance(item, str) for item in value) for value in listed):
            raise UvSourcesError(f"{where} members and exclude must be lists of paths")
        members, excluded = ([self._join(root, item, where) for item in value] for value in listed)
        directories: list[str] = []
        for member in members:
            if not any(character in member for character in "*?["):
                directories.append(member)
                continue
            if not self.pyprojects:
                raise UvSourcesError(f"{where} member {member!r} is a glob, and no pyproject.toml list was given")
            directories += [
                path.removesuffix(PYPROJECT).rstrip("/")
                for path in sorted(self.pyprojects)
                if path.endswith(f"/{PYPROJECT}") and self._segments_match(member, posixpath.dirname(path))
            ]
        return [
            directory
            for directory in dict.fromkeys(directories)
            if not any(self._segments_match(pattern, directory) for pattern in excluded)
        ]

    @classmethod
    def _parts_match(cls, parts: list[str], names: list[str]) -> bool:
        if not parts:
            return not names
        if parts[0] == "**":
            return any(cls._parts_match(parts[1:], names[index:]) for index in range(len(names) + 1))
        return bool(names) and fnmatchcase(names[0], parts[0]) and cls._parts_match(parts[1:], names[1:])

    @classmethod
    def _segments_match(cls, pattern: str, directory: str) -> bool:
        """Whether `directory` matches `pattern` as uv matches a member glob: one segment per `*`, and any number of
        segments, none included, for a `**` segment."""
        return cls._parts_match(pattern.split("/"), directory.split("/"))

    def _workspace_members(self, root: str, workspace: Mapping[str, Any]) -> tuple[list[str], dict[str, str]]:
        """The workspace's directories, its root first, and its members by normalized project name, read once."""
        if root in self._workspaces:
            return self._workspaces[root]
        directories = [root, *self._member_directories(root, workspace)]
        members: dict[str, str] = {}
        for member in directories:
            loaded = self._load(self._file(member))
            project = loaded.get("project") if loaded is not None else None
            name = project.get("name") if isinstance(project, Mapping) else None
            if member != root and not isinstance(name, str):
                raise UvSourcesError(f"workspace member {self._file(member)} names no project")
            if isinstance(name, str):
                members[self._normalized(name)] = member
        self._workspaces[root] = (directories, members)
        return directories, members

    def _workspace(self, directory: str) -> tuple[str, dict[str, str]] | None:
        """The workspace that `directory` belongs to, as its root and its members by normalized project name, or None.
        Only the closest workspace above is looked at, and a project it does not list, or excludes, belongs to none,
        as uv reads it."""
        candidate = directory
        while True:
            pyproject = self._load(self._file(candidate))
            workspace = self._uv(pyproject).get("workspace") if pyproject is not None else None
            if isinstance(workspace, Mapping):
                directories, members = self._workspace_members(candidate, workspace)
                if directory not in directories:
                    return None
                return candidate, members
            if not candidate:
                return None
            candidate = posixpath.dirname(candidate)

    def _source(self, directory: str, name: str, entry: Any, members: dict[str, str] | None) -> str | None:
        where = f"{self._file(directory)} [tool.uv.sources] {name!r}"
        if not isinstance(entry, Mapping):
            raise UvSourcesError(f"{where} is not a table")
        if any(key in entry for key in REMOTE_SOURCE_KEYS):
            return None
        if entry.get("workspace") is True:
            member = (members or {}).get(self._normalized(name))
            if member is None:
                raise UvSourcesError(f"{where} names no workspace member")
            return member
        path = entry.get("path")
        if not isinstance(path, str):
            raise UvSourcesError(f"{where} has no path")
        return self._join(directory, path, where)

    def _sources(self, directory: str) -> list[str]:
        """The directories that the project in `directory` names in its sources, its workspace root's first."""
        pyproject = self._load(self._file(directory))
        if pyproject is None:
            return []
        workspace = self._workspace(directory)
        root, members = workspace if workspace is not None else (None, None)
        tables = [(directory, self._uv(pyproject).get("sources", {}))]
        if root is not None and root != directory:
            root_pyproject = self._load(self._file(root)) or {}
            tables.insert(0, (root, self._uv(root_pyproject).get("sources", {})))
        found: list[str] = []
        for declared_in, table in tables:
            if not isinstance(table, Mapping):
                raise UvSourcesError(f"{self._file(declared_in)} [tool.uv.sources] is not a table")
            for name, value in table.items():
                for entry in value if isinstance(value, list) else [value]:
                    source = self._source(declared_in, name, entry, members)
                    if source is not None:
                        found.append(source)
        return found

    def directories(self, project: str = "") -> list[str]:
        """Each repo directory, or file, that the project in the directory `project` installs from the checkout,
        directly or through another local package, once, in the order they are found. `""` is the repo root."""
        if project and not is_repo_path(project):
            raise UvSourcesError(f"{project!r} is no path inside the repo")
        found: list[str] = []
        queue = [project]
        seen = {project}
        while queue:
            for source in self._sources(queue.pop(0)):
                if source in seen:
                    continue
                seen.add(source)
                found.append(source)
                queue.append(source)
        return found
