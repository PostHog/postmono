"""The local packages a package manager installs from the checkout, and the manifest that installs each."""

import re
from typing import Any

from postmono.adapters import UvSources, UvSourcesError
from postmono.paths import is_repo_path, is_under
from postmono.readers.cargo import MANIFEST, CargoBuild, CargoManifests
from postmono.readers.checkout import ReaderError, RepoSources
from postmono.readers.pnpm import importer_dependencies, parse_lockfile, workspace_links

PNPM_LOCKFILE = "pnpm-lock.yaml"
PACKAGE_JSON = "package.json"
PYPROJECT = "pyproject.toml"
# pnpm writes each importer dependency as a nested `specifier` and `version` from lockfile format 6 on. An older
# lockfile writes `name: link:...` on one line, which the importer reader would not see.
NESTED_IMPORTERS_FORMAT = 6
REQUIREMENT_NAME = re.compile(r"\s*([A-Za-z0-9][A-Za-z0-9._-]*)")
NAME_SEPARATORS = re.compile(r"[-_.]+")
# A build backend fills these at build time, so the pyproject.toml does not tell which packages the project needs.
DYNAMIC_DEPENDENCIES = {"dependencies", "optional-dependencies"}


class PackageInstalls:
    """Reads which manifest installs each local directory: the pnpm importers that link it, from the root
    `pnpm-lock.yaml`, and the uv projects whose `[tool.uv.sources]` name it, directly or through another local
    package, for a package the project or that local package depends on. A directory a manifest installs is read when that manifest's project builds, so a change in it is a
    change to what the manifest installs."""

    def __init__(self, sources: RepoSources) -> None:
        self.sources = sources
        self._pyprojects: dict[str, dict[str, Any] | None] = {}

    def _manifest(self, directory: str, name: str) -> str:
        return name if directory in ("", ".") else f"{directory}/{name}"

    def _pnpm(self, consumers: dict[str, list[str]]) -> None:
        if PNPM_LOCKFILE not in self.sources.tracked_set():
            return
        lockfile = parse_lockfile(self.sources.text(PNPM_LOCKFILE))
        importers = lockfile.get("importers") if lockfile else None
        if importers is None or not importers.entries:
            raise ReaderError(f"{PNPM_LOCKFILE} has no importers pnpm would write")
        version = lockfile["lockfileVersion"].scalar.strip("'\"") if "lockfileVersion" in lockfile else ""
        major = version.split(".")[0]
        if not major.isdigit() or int(major) < NESTED_IMPORTERS_FORMAT:
            raise ReaderError(f"{PNPM_LOCKFILE} has lockfile format {version!r}, older than this reader can follow")
        for importer, entry in importers.entries.items():
            # An injected workspace package, or another local directory, is a `file:` dependency, which pnpm copies
            # instead of linking, so the links below would miss it.
            copied = [
                dependency.name for dependency in importer_dependencies(entry) if dependency.version.startswith("file:")
            ]
            if copied:
                raise ReaderError(f"{PNPM_LOCKFILE} importer {importer} installs {copied[0]} as a file: copy")
            links = workspace_links(lockfile, importer) or {}
            for directory in links:
                if not is_repo_path(directory):
                    raise ReaderError(f"{PNPM_LOCKFILE} importer {importer} links {directory}, outside the repo")
                consumers.setdefault(directory, []).append(self._manifest(importer, PACKAGE_JSON))

    def _load_pyproject(self, path: str) -> dict[str, Any] | None:
        """The parsed pyproject.toml at a repo path, or None when none is tracked there. Each is parsed once."""
        if path not in self._pyprojects:
            self._pyprojects[path] = self.sources.toml(path) if path in self.sources.tracked_set() else None
        return self._pyprojects[path]

    @staticmethod
    def _normalized(name: str) -> str:
        """A package name as PEP 503 compares it."""
        return NAME_SEPARATORS.sub("-", name).lower()

    def _requirement_names(self, requirements: Any) -> set[str]:
        if not isinstance(requirements, list):
            return set()
        names = set()
        for requirement in requirements:
            match = REQUIREMENT_NAME.match(requirement) if isinstance(requirement, str) else None
            if match:
                names.add(self._normalized(match.group(1)))
        return names

    def _declared(self, pyproject: dict[str, Any] | None) -> set[str] | None:
        """The packages a project depends on: its dependencies, optional dependencies, dependency groups and build
        requirements. None when a build backend fills them, so the project may depend on any package."""
        if pyproject is None:
            return set()
        project = pyproject.get("project", {})
        project = project if isinstance(project, dict) else {}
        dynamic = project.get("dynamic", [])
        if isinstance(dynamic, list) and DYNAMIC_DEPENDENCIES & set(dynamic):
            return None
        tool = pyproject.get("tool", {})
        uv = tool.get("uv", {}) if isinstance(tool, dict) else {}
        # uv still installs the dev-dependencies of `[tool.uv]`, the list dependency groups replaced.
        build = pyproject.get("build-system", {})
        lists = [project.get("dependencies"), uv.get("dev-dependencies") if isinstance(uv, dict) else None]
        # uv builds the project with its build requirements, from the same sources.
        lists.append(build.get("requires") if isinstance(build, dict) else None)
        for table in (project.get("optional-dependencies"), pyproject.get("dependency-groups")):
            if isinstance(table, dict):
                lists += list(table.values())
        return set().union(*(self._requirement_names(requirements) for requirements in lists))

    def _name(self, directory: str) -> str | None:
        """The normalized project name of a local package, or None when it has no pyproject.toml with a name."""
        pyproject = self._load_pyproject(self._manifest(directory, PYPROJECT))
        project = pyproject.get("project") if pyproject is not None else None
        name = project.get("name") if isinstance(project, dict) else None
        return self._normalized(name) if isinstance(name, str) else None

    def _installed(self, project: str, directories: list[str]) -> list[str]:
        """The directories the project installs: uv applies a source only to a package that the project, or a
        local package it installs, depends on. A directory without a project name may be any package, so it counts,
        and so does every directory once one of them has dependencies a build backend fills."""
        wanted = self._declared(self._load_pyproject(self._manifest(project, PYPROJECT)))
        installed: list[str] = []
        pending = list(directories)
        while True:
            if wanted is None:
                return installed + pending
            found = [directory for directory in pending if self._name(directory) in wanted | {None}]
            if not found:
                return installed
            for directory in found:
                installed.append(directory)
                pending.remove(directory)
                declared = self._declared(self._load_pyproject(self._manifest(directory, PYPROJECT)))
                wanted = None if declared is None or wanted is None else wanted | declared

    def _uv(self, consumers: dict[str, list[str]]) -> None:
        pyprojects = [path for path in self.sources.tracked() if path.rsplit("/", 1)[-1] == PYPROJECT]
        uv = UvSources(self._load_pyproject, pyprojects)
        for pyproject in pyprojects:
            project = pyproject.rpartition("/")[0]
            try:
                directories = uv.directories(project)
            except UvSourcesError as error:
                raise ReaderError(str(error)) from error
            for directory in directories:
                if not is_repo_path(directory):
                    raise ReaderError(f"{pyproject} installs the repo root, which no consumers key can name")
            for directory in self._installed(project, directories):
                consumers.setdefault(directory, []).append(pyproject)

    def consumers(self) -> dict[str, list[str]]:
        """Each installed directory, with the manifests that install it, both sorted."""
        consumers: dict[str, list[str]] = {}
        self._pnpm(consumers)
        self._uv(consumers)
        return {directory: sorted(set(consumers[directory])) for directory in sorted(consumers)}

    def _crates_in(self, directory: str, manifests: CargoManifests) -> list[str]:
        """The crates at or below an installed directory. Below it too, since a package often keeps its crate in a
        subdirectory."""
        crates: list[str] = []
        for path, manifest in manifests.manifests.items():
            crate = path.removesuffix(MANIFEST).rstrip("/")
            if not is_under(crate, directory):
                continue
            if "package" not in manifest:
                raise ReaderError(f"{directory} is installed, but {path} has no [package], so its crates are unknown")
            crates.append(crate)
        return crates

    def consumers_with_crates(self) -> dict[str, list[str]]:
        """`consumers()`, and each local crate that an installed crate is built from with the same manifests. A
        binding crate often wraps a crate outside its own directory, and a change to that one changes the installed
        package too.

        It raises ReaderError when it cannot name every such crate: what `CargoBuild` refuses, an installed Cargo.toml
        without a `[package]`, and a crate in the repo root, which no key can name.
        """
        consumers = {directory: set(manifests) for directory, manifests in self.consumers().items()}
        build = CargoBuild.tracked(self.sources)
        for directory, manifests in list(consumers.items()):
            for crate in build.crates(self._crates_in(directory, build.manifests)):
                if not is_repo_path(crate):
                    raise ReaderError(f"{directory} is built from the repo root, which no consumers key can name")
                consumers.setdefault(crate, set()).update(manifests)
        return {directory: sorted(consumers[directory]) for directory in sorted(consumers)}
