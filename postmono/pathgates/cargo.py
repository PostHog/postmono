"""Reads Cargo manifests, and checks that a path gate that names a crate also starts for the crates it builds from.

When a gate lists a crate but not the local crates it depends on, a change in a dependency does not start the job that
tests the dependent crate.

A glob in a gate names a crate when its anchor (see `anchor`) is a directory whose Cargo.toml has `[package]`, and the
glob matches that Cargo.toml. A glob such as `crate/*.json` selects files inside the crate and does not name it.

The local dependencies come from the manifests alone: `path` dependencies, and `workspace = true` dependencies that
the closest workspace's `[workspace.dependencies]` gives a `path`, with dev, build and target dependencies, followed
through every crate they reach. A dependency counts as covered when the gate starts for one of its own tracked files,
not those of a crate nested in it, for every change type that starts it for the crate's Cargo.toml.
"""

import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any

from postmono.pathgates.dialects import anchor, rebase
from postmono.pathgates.gates import CHANGE_TYPES, PathGate
from postmono.pathgates.tracked import TrackedPaths

MANIFEST = "Cargo.toml"


def manifest_of(directory: str) -> str:
    """The `Cargo.toml` of a crate directory, where `""` is the repo root."""
    return f"{directory}/{MANIFEST}" if directory else MANIFEST


DEPENDENCY_TABLES = ("dependencies", "dev-dependencies", "build-dependencies")


class CrateGraph:
    """Local crate directories, and the local crate directories each one depends on."""

    def __init__(self) -> None:
        self.edges: dict[str, list[str]] = {}

    def add(self, directory: str, dependencies: list[str]) -> None:
        known = self.edges.setdefault(directory, [])
        known.extend(dependency for dependency in dependencies if dependency not in known and dependency != directory)

    def closure(self, root: str) -> dict[str, list[str]]:
        """Every crate `root` reaches, each with the shortest chain of crates from `root` to it."""
        chains: dict[str, list[str]] = {root: [root]}
        queue = [root]
        while queue:
            current = queue.pop(0)
            for dependency in self.edges.get(current, []):
                if dependency in chains:
                    continue
                chains[dependency] = [*chains[current], dependency]
                queue.append(dependency)
        del chains[root]
        return chains


class CargoManifests:
    """A repo's Cargo.toml files, from their text by repo path.

    A manifest that does not parse reads as empty, and `unreadable` names it: the graph then lacks its edges, so a
    caller that must not pass a gate it could not check refuses to go on.
    """

    def __init__(self, texts: Mapping[str, str]) -> None:
        self.unreadable: list[str] = []
        self.manifests = {path: self._parse(path, text) for path, text in texts.items()}

    def _parse(self, path: str, text: str) -> dict[str, Any]:
        try:
            return tomllib.loads(text)
        except tomllib.TOMLDecodeError:
            self.unreadable.append(path)
            return {}

    @staticmethod
    def _dependency_tables(data: dict[str, Any]) -> list[dict[str, Any]]:
        tables = [data.get(name) for name in DEPENDENCY_TABLES]
        targets = data.get("target")
        if isinstance(targets, dict):
            for target in targets.values():
                if isinstance(target, dict):
                    tables.extend(target.get(name) for name in DEPENDENCY_TABLES)
        return [table for table in tables if isinstance(table, dict)]

    def _declared_dependencies(self, workspace: str) -> dict[str, Any]:
        settings = self.manifests.get(manifest_of(workspace), {}).get("workspace")
        dependencies = settings.get("dependencies") if isinstance(settings, dict) else None
        return dependencies if isinstance(dependencies, dict) else {}

    def _workspace_dependencies(self, directory: str) -> tuple[str, dict[str, Any]]:
        """The directory and the `[workspace.dependencies]` of the crate's workspace: the one its `[package]
        workspace` names, as Cargo reads it, or else the closest at or above `directory`."""
        package = self.manifests.get(manifest_of(directory), {}).get("package")
        explicit = package.get("workspace") if isinstance(package, dict) else None
        if isinstance(explicit, str):
            workspace = rebase(directory, explicit)
            return ("", {}) if workspace is None else (workspace, self._declared_dependencies(workspace))
        candidate = PurePosixPath(directory)
        while True:
            workspace = self.manifests.get((candidate / MANIFEST).as_posix(), {}).get("workspace")
            if isinstance(workspace, dict):
                dependencies = workspace.get("dependencies")
                return candidate.as_posix(), dependencies if isinstance(dependencies, dict) else {}
            if candidate == candidate.parent:
                return "", {}
            candidate = candidate.parent

    def _dependency(self, directory: str, name: str, spec: object) -> str | None:
        """The crate directory of one dependency, or None when it is no local crate or leaves the repo."""
        if not isinstance(spec, dict):
            return None
        if isinstance(spec.get("path"), str):
            return rebase(directory, spec["path"])
        if spec.get("workspace") is not True:
            return None
        workspace, workspace_dependencies = self._workspace_dependencies(directory)
        workspace_spec = workspace_dependencies.get(name)
        if not isinstance(workspace_spec, dict) or not isinstance(workspace_spec.get("path"), str):
            return None
        return rebase(workspace, workspace_spec["path"])

    def _dependencies(self, directory: str, data: dict[str, Any]) -> list[str]:
        dependencies: list[str] = []
        for table in self._dependency_tables(data):
            for name, spec in table.items():
                dependency = self._dependency(directory, name, spec)
                if dependency is not None:
                    dependencies.append(dependency)
        return dependencies

    def graph(self) -> CrateGraph:
        """The local dependencies of every crate, by crate directory."""
        graph = CrateGraph()
        for path, data in sorted(self.manifests.items()):
            if PurePosixPath(path).name != MANIFEST or "package" not in data:
                continue
            directory = path.removesuffix(MANIFEST).rstrip("/")
            graph.add(directory, self._dependencies(directory, data))
        return graph


@dataclass(frozen=True)
class ClosureGap:
    """A gate names the crate `root` but does not start for its dependency `dependency`, which `chain` reaches, for
    the change types in `missing`. `excluded` says a negation in the gate is why."""

    root: str
    dependency: str
    chain: tuple[str, ...]
    missing: tuple[str, ...]
    excluded: bool


class CrateClosure:
    def __init__(self, graph: CrateGraph, tracked: TrackedPaths) -> None:
        self.graph = graph
        self.tracked = tracked
        # Every directory with a tracked Cargo.toml. A crate's files stop at a crate nested in it, as Cargo packages
        # them, so a gate that starts only for the nested crate does not cover the outer one.
        self.crate_directories = [self._directory_of(path) for path in tracked.files_named(MANIFEST)]

    @staticmethod
    def _directory_of(manifest: str) -> str:
        # PurePosixPath names the repo root ".", and the graph names it "". Other leading dots belong to the path.
        directory = str(PurePosixPath(manifest).parent)
        if directory == ".":
            return ""
        return directory

    def _own_files(self, directory: str) -> list[str]:
        prefix = f"{directory}/" if directory else ""
        nested = [f"{crate}/" for crate in self.crate_directories if crate != directory and crate.startswith(prefix)]
        return [path for path in self.tracked.files_under(directory) if not any(path.startswith(n) for n in nested)]

    def roots(self, gate: PathGate) -> list[str]:
        """The crates that one glob of the gate names: it anchors on the crate and matches its Cargo.toml."""
        found: list[str] = []
        for glob in gate.positive_globs():
            if "${{" in glob:
                continue
            for alternative in gate.alternatives(glob):
                root = anchor(alternative)
                if root not in self.graph.edges or root in found:
                    continue
                if gate.glob_matches(alternative, manifest_of(root)):
                    found.append(root)
        return found

    def _missing_change_types(self, gate: PathGate, root: str, directory: str) -> tuple[tuple[str, ...], bool]:
        """The change types that start the gate for the root's manifest but for no file in `directory`, and whether a
        negation in the gate is the reason."""
        files = self._own_files(directory)
        missing: list[str] = []
        excluded = False
        for change_type in CHANGE_TYPES:
            if not gate.fires(manifest_of(root), change_type):
                continue
            if any(gate.fires(path, change_type) for path in files):
                continue
            missing.append(change_type)
            excluded = excluded or any(gate.excluded(path, change_type) for path in files)
        return tuple(missing), excluded

    def gaps(self, gate: PathGate) -> list[ClosureGap]:
        """The dependencies of the crates the gate names that it does not start for. A dependency that several named
        crates share is reported once per set of missing change types, with the first crate that reaches it, since
        one fix to the gate covers it for all of them."""
        gaps: list[ClosureGap] = []
        reported: set[tuple[str, tuple[str, ...]]] = set()
        for root in self.roots(gate):
            for dependency, chain in self.graph.closure(root).items():
                missing, excluded = self._missing_change_types(gate, root, dependency)
                if not missing or (dependency, missing) in reported:
                    continue
                reported.add((dependency, missing))
                gaps.append(ClosureGap(root, dependency, tuple(chain), missing, excluded))
        return gaps
