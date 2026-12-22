"""Reads Cargo manifests: the local crates each crate depends on, and what a build of some packages compiles.

The local dependencies come from the manifests alone: `path` dependencies, and `workspace = true` dependencies that
the crate's workspace gives a `path` in `[workspace.dependencies]`.
"""

import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any, Self

from postmono.paths import is_under, rebase
from postmono.readers.checkout import ReaderError, RepoSources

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


@dataclass(frozen=True)
class LocalCrate:
    name: str
    # Relative to the root the caller asked for.
    directory: str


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

    def _refuse_unreadable(self) -> None:
        if self.unreadable:
            raise ReaderError(f"cannot parse {', '.join(sorted(self.unreadable))}")

    @classmethod
    def tracked(cls, sources: RepoSources) -> Self:
        """Every Cargo.toml the checkout tracks. One that cannot be read or parsed raises ReaderError."""
        paths = [path for path in sources.tracked() if PurePosixPath(path).name == MANIFEST]
        manifests = cls({path: sources.text(path) for path in paths})
        manifests._refuse_unreadable()
        return manifests

    def _packages(self) -> list[tuple[str, dict[str, Any]]]:
        """The directory and the manifest of every crate, by manifest path."""
        return [
            (path.removesuffix(MANIFEST).rstrip("/"), data)
            for path, data in sorted(self.manifests.items())
            if PurePosixPath(path).name == MANIFEST and "package" in data
        ]

    def crates(self, root: str) -> list[LocalCrate]:
        """Every crate below the directory `root`, by manifest path.

        It raises ReaderError when the list could lack a crate or name one twice: a manifest that does not parse, a
        `[package]` without a name, two crates with one name, a crate in `root` itself, whose directory no entry can
        name, and a root with no crate below it.
        """
        self._refuse_unreadable()
        found: dict[str, LocalCrate] = {}
        for directory, data in self._packages():
            if not is_under(directory, root):
                continue
            manifest = manifest_of(directory)
            if directory == root:
                raise ReaderError(f"{manifest} is a crate in {root} itself, not below it")
            package = data["package"]
            name = package.get("name") if isinstance(package, dict) else None
            if not isinstance(name, str):
                raise ReaderError(f"{manifest} has a [package] without a name")
            if name in found:
                raise ReaderError(
                    f"{manifest} and {root}/{found[name].directory}/{MANIFEST} both name the crate {name}"
                )
            found[name] = LocalCrate(name, directory.removeprefix(f"{root}/"))
        if not found:
            raise ReaderError(f"no tracked crate below {root}")
        return list(found.values())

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
        for directory, data in self._packages():
            graph.add(directory, self._dependencies(directory, data))
        return graph


CONFIGS = (".cargo/config.toml", ".cargo/config")
# Cargo reads the .cargo configs above the directory it runs in, which a reader of the checkout cannot know, so the
# build reads any of them. A glob, not the tracked files, so that deleting a config, or adding one where none was,
# changes a path of the build too.
CONFIG_GLOB = "**/.cargo/config*"
# What a build compiles: dev dependencies build only for the crate's own tests.
BUILD_TABLES = ("dependencies", "build-dependencies")
# A workspace root can point dependencies at other directories with these tables, which the build reader does not
# follow.
OVERRIDE_TABLES = ("patch", "replace")
# The same for a .cargo config: `paths` overrides dependencies with local crates, and `[patch]` works there too.
CONFIG_OVERRIDE_KEYS = ("paths", "patch")
GLOB_CHARACTERS = frozenset("*?[")


def ancestors(directory: str) -> list[str]:
    """`directory` and each directory above it, the repo root as `""` last."""
    parents = PurePosixPath(directory).parents
    return [directory, *("" if parent == PurePosixPath(".") else parent.as_posix() for parent in parents)]


class CargoBuild:
    """What a build of some package directories compiles from the checkout: every crate among them and each local
    crate they depend on, for build, not dev, and the Cargo files the build reads above those crates.

    Cargo reads each Cargo.toml above a crate until it finds the workspace root, or the root its `[package]
    workspace` key names, and the .cargo configs above the directory Cargo runs in, so a change to one of those can
    change the build too. Since that directory is not in the checkout, the paths name every .cargo config in the repo
    with `CONFIG_GLOB`, which also matches one that a change deletes or adds. A package directory that is a workspace
    root also builds its `default-members`, or every member when it has no package of its own.

    Unlike the gate checks, this reader refuses what it cannot follow, with ReaderError: a manifest or a .cargo config
    above a crate that does not parse, a path dependency or member outside the repo or without a tracked Cargo.toml, a
    workspace dependency with no workspace root above it, a `[package] workspace` key that names no tracked workspace
    root, a workspace root with `[patch]` or `[replace]`, and a .cargo config above a crate with `paths` or `[patch]`.
    A caller that admits the paths it returns then never admits less than the build reads.

    `manifests` holds every tracked Cargo.toml, and `configs` the text of every tracked `.cargo/config.toml` and
    `.cargo/config` by repo path.
    """

    def __init__(self, manifests: CargoManifests, configs: Mapping[str, str]) -> None:
        self.manifests = manifests
        self.configs = configs

    @classmethod
    def tracked(cls, sources: RepoSources) -> Self:
        """The build over every Cargo.toml and `.cargo` config the checkout tracks. A Cargo.toml that cannot be parsed
        raises ReaderError, also one no build reads."""
        paths = [path for path in sources.tracked() if f"/{path}".endswith(tuple(f"/{config}" for config in CONFIGS))]
        return cls(CargoManifests.tracked(sources), {path: sources.text(path) for path in paths})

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

    def _explicit_workspace(self, crate: str) -> str | None:
        """The workspace root that the crate's `[package] workspace` key names, where Cargo looks instead of the
        directories above the crate. None without the key."""
        package = self._manifest(crate).get("package")
        explicit = package.get("workspace") if isinstance(package, dict) else None
        if explicit is None:
            return None
        root = None
        if isinstance(explicit, str) and not explicit.startswith("/"):
            root = rebase(crate, explicit)
        if root is None or not self._is_workspace_root(root):
            raise ReaderError(
                f"{manifest_of(crate)} names the workspace {explicit!r}, which is no tracked workspace root"
            )
        return root

    def _workspace_root(self, crate: str) -> str:
        explicit = self._explicit_workspace(crate)
        if explicit is not None:
            return explicit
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

    def _string_list(self, directory: str, key: str, value: object) -> list[str]:
        if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
            raise ReaderError(f"{manifest_of(directory)} has a workspace {key} that is no list of paths")
        return value

    def _member_patterns(self, directory: str) -> list[str]:
        """The members `cargo build` builds in the workspace root `directory`: its `default-members`, or else every
        member when the root has no package of its own, which builds only that package."""
        manifest = self._manifest(directory)
        settings = manifest.get("workspace")
        if not isinstance(settings, dict):
            return []
        if "default-members" in settings:
            return self._string_list(directory, "default-members", settings["default-members"])
        if "package" in manifest:
            return []
        return self._string_list(directory, "members", settings.get("members", []))

    def _members(self, directory: str) -> list[str]:
        """The crate directories of the members `cargo build` builds in `directory`. A glob member matches the
        directories with a tracked Cargo.toml, less the ones under an `exclude` entry."""
        excluded = self._string_list(directory, "exclude", self._manifest(directory)["workspace"].get("exclude", []))
        excluded_roots = [rebase(directory, path) for path in excluded]
        crates = [path.removesuffix(MANIFEST).rstrip("/") for path in self.manifests.manifests]
        members: list[str] = []
        for pattern in self._member_patterns(directory):
            if not GLOB_CHARACTERS & set(pattern):
                members.append(self._resolve(manifest_of(directory), directory, pattern))
                continue
            full = None if pattern.startswith("/") else rebase(directory, pattern)
            if full is None:
                raise ReaderError(f"{manifest_of(directory)} has the member {pattern}, which is outside the repo")
            members.extend(
                crate
                for crate in crates
                if crate
                and PurePosixPath(crate).full_match(full)
                and not any(root is not None and is_under(crate, root) for root in excluded_roots)
            )
        return members

    def _crates(self, packages: list[str]) -> list[str]:
        # A workflow spells the repo root `.`, and a uv project `""`.
        directories = ["" if package == "." else package for package in packages]
        pending: list[str] = []
        for directory in directories:
            if not self._has_manifest(directory):
                continue
            pending.append(directory)
            if self._is_workspace_root(directory):
                pending.extend(self._members(directory))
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
        explicit = self._explicit_workspace(crate)
        if explicit is not None:
            return [manifest_of(explicit)] if explicit != crate else []
        manifests: list[str] = []
        for directory in ancestors(crate):
            if directory != crate and self._has_manifest(directory):
                manifests.append(manifest_of(directory))
            if self._is_workspace_root(directory):
                break
        return manifests

    def _refuse_config_overrides(self, path: str) -> None:
        try:
            config = tomllib.loads(self.configs[path])
        except tomllib.TOMLDecodeError as error:
            raise ReaderError(f"cannot parse {path}: {error}") from error
        overrides = [key for key in CONFIG_OVERRIDE_KEYS if key in config]
        if overrides:
            raise ReaderError(f"{path} sets {overrides[0]}, which the reader does not follow")

    def _refuse_configs_above(self, crate: str) -> None:
        candidates = [
            f"{directory}/{config}" if directory else config for directory in ancestors(crate) for config in CONFIGS
        ]
        for path in candidates:
            if path in self.configs:
                self._refuse_config_overrides(path)

    def crates(self, packages: list[str]) -> list[str]:
        """The directory of every crate the packages compile, sorted, with `""` for the repo root. It refuses what
        `paths` refuses."""
        crates = self._crates(packages)
        for crate in crates:
            # Read for what it refuses: a workspace root above the crate with [patch] can add crates.
            self._manifests_above(crate)
            self._refuse_configs_above(crate)
        return crates

    def paths(self, packages: list[str]) -> list[str]:
        """`<crate>/**` for every crate the packages compile, then the Cargo.toml files the build reads above them,
        then `CONFIG_GLOB`. A package directory without a Cargo.toml compiles no crate."""
        crates = self.crates(packages)
        files: set[str] = set()
        for crate in crates:
            files.update(self._manifests_above(crate))
        return [*(f"{crate}/**" if crate else "**" for crate in crates), *sorted(files), CONFIG_GLOB]
