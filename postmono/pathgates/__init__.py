"""Path gates: the path lists that decide whether a CI job starts, read in the glob dialects CI runs them in, and
checks that keep them pointed at the code they gate.

This package helps a repo's adapter check its CI files. It reads the CI syntaxes it checks, so it may name a CI system,
but never a repo. The planner does not use it.

The names in `__all__` are public, as those of `postmono.adapters` are: a minor release keeps them and what they
answer. REFERENCE.md lists them under "Path gates".
"""

from postmono.pathgates.cargo import CargoManifests, ClosureGap, CrateClosure, CrateGraph
from postmono.pathgates.contracts import (
    Contract,
    ContractChecker,
    ContractRegistry,
    ContractResult,
    GateError,
    GateKind,
    Producer,
    ProducerResolver,
    Registry,
    WorkflowGateKind,
)
from postmono.pathgates.coverage import Coverage, FilterCoverage, MissedFile
from postmono.pathgates.dead_globs import DeadGlob, DeadGlobs, UnreadableGlob
from postmono.pathgates.dialects import Braces, GithubGlob, PicomatchGlob, RustGlob, anchor, is_negated, rebase
from postmono.pathgates.gates import (
    CHANGE_TYPES,
    EVERY,
    QUANTIFIERS,
    SOME,
    VETO,
    FilterOutput,
    FilterRule,
    LocatedGate,
    PathGate,
    PathGlob,
    TriggerPaths,
)
from postmono.pathgates.tracked import TrackedPaths
from postmono.pathgates.workflows import ActionReader, FilterStep, WorkflowReader, is_paths_filter

__all__ = [
    "CHANGE_TYPES",
    "EVERY",
    "QUANTIFIERS",
    "SOME",
    "VETO",
    "ActionReader",
    "Braces",
    "CargoManifests",
    "ClosureGap",
    "Contract",
    "ContractChecker",
    "ContractRegistry",
    "ContractResult",
    "Coverage",
    "CrateClosure",
    "CrateGraph",
    "DeadGlob",
    "DeadGlobs",
    "FilterCoverage",
    "FilterOutput",
    "FilterRule",
    "FilterStep",
    "GateError",
    "GateKind",
    "GithubGlob",
    "LocatedGate",
    "MissedFile",
    "PathGate",
    "PathGlob",
    "PicomatchGlob",
    "Producer",
    "ProducerResolver",
    "Registry",
    "RustGlob",
    "TrackedPaths",
    "TriggerPaths",
    "UnreadableGlob",
    "WorkflowGateKind",
    "WorkflowReader",
    "anchor",
    "is_negated",
    "is_paths_filter",
    "rebase",
]
