"""Reads Cargo manifests: the local crates each crate depends on, and what a build of some packages compiles.

The local dependencies come from the manifests alone: `path` dependencies, and `workspace = true` dependencies that
the crate's workspace gives a `path` in `[workspace.dependencies]`.
"""

import tomllib
from collections.abc import Collection, Mapping
from pathlib import PurePosixPath
from typing import Any

from postmono.paths import rebase
from postmono.readers.checkout import ReaderError

MANIFEST = "Cargo.toml"


def manifest_of(directory: str) -> str:
    """The `Cargo.toml` of a crate directory, where `""` is the repo root."""
    return f"{directory}/{MANIFEST}" if directory else MANIFEST


DEPENDENCY_TABLES = ("dependencies", "dev-dependencies", "build-dependencies")


def dependency_tables(data: dict[str, Any], names: tuple[str, ...]) -> list[dict[str, Any]]:
    """The dependency tables of a parsed manifest that `names` names, the `[target.<cfg>]` ones included."""
    tables = [data.get(name) for name in names]
    targets = data.get("target")
    if isinstance(targets, dict):
        for target in targets.values():
            if isinstance(target, dict):
                tables.extend(target.get(name) for name in names)
    return [table for table in tables if isinstance(table, dict)]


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
        for table in dependency_tables(data, DEPENDENCY_TABLES):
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


CONFIGS = (".cargo/config.toml", ".cargo/config")
# What a build compiles: dev dependencies build only for the crate's own tests.
BUILD_TABLES = ("dependencies", "build-dependencies")
# A workspace root can point dependencies at other directories with these tables, which the build reader does not
# follow.
OVERRIDE_TABLES = ("patch", "replace")


def ancestors(directory: str) -> list[str]:
    """`directory` and each directory above it, the repo root as `""` last."""
    parents = PurePosixPath(directory).parents
    return [directory, *("" if parent == PurePosixPath(".") else parent.as_posix() for parent in parents)]


class CargoBuild:
    """What a build of some package directories compiles from the checkout: every crate among them and each local
    crate they depend on, for build, not dev, and the Cargo files the build reads above those crates.

    Cargo reads each Cargo.toml above a crate until it finds the workspace root, and every .cargo config above it, so
    a change to one of those can change the build too. Unlike the gate checks, this reader refuses what it cannot
    follow, with ReaderError: a manifest that does not parse, a path dependency outside the repo or without a tracked
    Cargo.toml, a workspace dependency with no workspace root above it, and a workspace root with `[patch]` or
    `[replace]`. A caller that admits the paths it returns then never admits less than the build reads.

    `manifests` holds every tracked Cargo.toml, and `tracked` every tracked file, for the .cargo configs.
    """

    def __init__(self, manifests: CargoManifests, tracked: Collection[str]) -> None:
        self.manifests = manifests
        self.tracked = tracked

    def _has_manifest(self, directory: str) -> bool:
        return manifest_of(directory) in self.manifests.manifests

    def _manifest(self, directory: str) -> dict[str, Any]:
        path = manifest_of(directory)
        if path in self.manifests.unreadable:
            raise ReaderError(f"cannot parse {path}")
        return self.manifests.manifests[path]

    def _refuse_overrides(self, directory: str) -> None:
        overrides = sorted(set(OVERRIDE_TABLES) & set(self._manifest(directory)))
        if overrides:
            raise ReaderError(f"{manifest_of(directory)} has [{overrides[0]}], which the reader does not follow")

    def _is_workspace_root(self, directory: str) -> bool:
        if not self._has_manifest(directory):
            return False
        if "workspace" not in self._manifest(directory):
            return False
        self._refuse_overrides(directory)
        return True

    def _workspace_root(self, crate: str) -> str:
        for directory in ancestors(crate):
            if self._is_workspace_root(directory):
                return directory
        raise ReaderError(f"{manifest_of(crate)} inherits from a workspace, but no Cargo.toml above it has one")

    def _resolve(self, where: str, directory: str, path: str) -> str:
        resolved = None if path.startswith("/") else rebase(directory, path)
        if resolved is None:
            raise ReaderError(f"{where} depends on {path}, which is outside the repo")
        if not self._has_manifest(resolved):
            raise ReaderError(f"{where} depends on {path}, which holds no tracked {MANIFEST}")
        return resolved

    def _path_dependencies(self, crate: str) -> list[str]:
        where = manifest_of(crate)
        dependencies: list[str] = []
        for table in dependency_tables(self._manifest(crate), BUILD_TABLES):
            for name, spec in table.items():
                if not isinstance(spec, dict):
                    continue
                if "path" in spec:
                    dependencies.append(self._resolve(where, crate, spec["path"]))
                elif spec.get("workspace") is True:
                    root = self._workspace_root(crate)
                    inherited = self._manifest(root)["workspace"].get("dependencies", {}).get(name)
                    if isinstance(inherited, dict) and "path" in inherited:
                        dependencies.append(self._resolve(manifest_of(root), root, inherited["path"]))
        return dependencies

    def _crates(self, packages: list[str]) -> list[str]:
        # A workflow spells the repo root `.`, and a uv project `""`.
        directories = ["" if package == "." else package for package in packages]
        pending = [directory for directory in directories if self._has_manifest(directory)]
        found: list[str] = []
        while pending:
            crate = pending.pop(0)
            if crate in found:
                continue
            found.append(crate)
            # A package outside any workspace is its own root, where Cargo applies its overrides too.
            self._refuse_overrides(crate)
            pending.extend(self._path_dependencies(crate))
        return sorted(found)

    def _manifests_above(self, crate: str) -> list[str]:
        """Each Cargo.toml above the crate up to its workspace root. Without a workspace root Cargo reads every one."""
        manifests: list[str] = []
        for directory in ancestors(crate):
            if directory != crate and self._has_manifest(directory):
                manifests.append(manifest_of(directory))
            if self._is_workspace_root(directory):
                break
        return manifests

    def _configs_above(self, crate: str) -> list[str]:
        candidates = [
            f"{directory}/{config}" if directory else config for directory in ancestors(crate) for config in CONFIGS
        ]
        return [path for path in candidates if path in self.tracked]

    def paths(self, packages: list[str]) -> list[str]:
        """`<crate>/**` for every crate the packages compile, then the Cargo files the build reads above them. A
        package directory without a Cargo.toml compiles no crate."""
        crates = self._crates(packages)
        files: set[str] = set()
        for crate in crates:
            files.update(self._manifests_above(crate))
            files.update(self._configs_above(crate))
        return [*(f"{crate}/**" if crate else "**" for crate in crates), *sorted(files)]
