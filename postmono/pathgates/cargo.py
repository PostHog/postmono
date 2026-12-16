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

from dataclasses import dataclass
from pathlib import PurePosixPath

from postmono.pathgates.dialects import anchor
from postmono.pathgates.gates import CHANGE_TYPES, PathGate
from postmono.pathgates.tracked import TrackedPaths
from postmono.readers.cargo import MANIFEST, CrateGraph, manifest_of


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
