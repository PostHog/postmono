"""Readers for source formats that many repos share, for an adapter that builds its policy from the repo.

Each module reads one format family, and may name that format and its tools, never a repo. The planner does not use
them, and they import no third-party package.

A reader that cannot read its whole source raises ReaderError, or answers None where its docstring says so, so a
caller never goes on with a partial list.

The names in `__all__` are public, as those of `postmono.adapters` are: a minor release keeps them and what they
answer. REFERENCE.md lists them under "Reader helpers".
"""

from postmono.readers.cargo import CargoBuild, CargoManifests, CrateGraph, LocalCrate
from postmono.readers.checkout import ReaderError, RepoSources
from postmono.readers.installs import PackageInstalls
from postmono.readers.pnpm import (
    LockfileReach,
    LockfileSide,
    Section,
    lockfile_reach,
    parse_lockfile,
    parse_workspace_globs,
    readable_globs,
    unchanged_lockfile_reach,
    workspace_links,
)
from postmono.readers.protoc import ProtocOutputs
from postmono.readers.pytest import (
    PytestCommandLines,
    PytestConfig,
    PytestConfigReader,
    PytestTargets,
    TestlessUnits,
    literal_words,
    normal_path,
)
from postmono.readers.python import NOT_ASSIGNED, literal_assignment
from postmono.readers.units import UnitTree, UnitTreeReader
from postmono.readers.workflows import (
    WorkflowConsumers,
    WorkflowInputs,
    WorkflowInputsReader,
    WorkflowText,
    indent_of,
    is_content,
    nested_lines,
)

__all__ = [
    "NOT_ASSIGNED",
    "CargoBuild",
    "CargoManifests",
    "CrateGraph",
    "LocalCrate",
    "LockfileReach",
    "LockfileSide",
    "PackageInstalls",
    "ProtocOutputs",
    "PytestCommandLines",
    "PytestConfig",
    "PytestConfigReader",
    "PytestTargets",
    "ReaderError",
    "RepoSources",
    "Section",
    "TestlessUnits",
    "UnitTree",
    "UnitTreeReader",
    "WorkflowConsumers",
    "WorkflowInputs",
    "WorkflowInputsReader",
    "WorkflowText",
    "indent_of",
    "is_content",
    "literal_assignment",
    "literal_words",
    "lockfile_reach",
    "nested_lines",
    "normal_path",
    "parse_lockfile",
    "parse_workspace_globs",
    "readable_globs",
    "unchanged_lockfile_reach",
    "workspace_links",
]
