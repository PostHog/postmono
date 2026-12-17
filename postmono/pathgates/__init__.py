"""Path gates: the path lists that decide whether a CI job starts, read in the glob dialects CI runs them in, and
checks that keep them pointed at the code they gate.

`postmono gates` runs these checks from the policy's `[gates]` table, and an adapter may call them alone. The package
reads the CI syntaxes it checks, so it may name a CI system, but never a repo. The planner does not use it.

The names in `__all__` are public, as those of `postmono.adapters` are: a minor release keeps them and what they
answer. REFERENCE.md lists them under "Path gate helpers".
"""

from postmono.pathgates.cargo import ClosureGap, CrateClosure
from postmono.pathgates.checks import Finding, GateChecks, GateInputs
from postmono.pathgates.coverage import Coverage, FilterCoverage, MissedFile
from postmono.pathgates.dead_globs import DeadGlob, DeadGlobs, UnreadableGlob
from postmono.pathgates.dialects import Braces, GithubGlob, PicomatchGlob, RustGlob, anchor, is_negated
from postmono.pathgates.expressions import ExpressionError, OutputExpression, StepOutput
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
from postmono.pathgates.settings import CHECKS, CoverageRule, GateSettings, GateSettingsReader, GlobFile, SparseRule
from postmono.pathgates.sources import GateSources, JobCheckouts
from postmono.pathgates.sparse import (
    CheckoutReader,
    FullCheckout,
    LooseEntry,
    SparseCheckout,
    SparseCoverage,
    SparseEntry,
    SparseIndex,
    UnstartedEntry,
)
from postmono.pathgates.sparse_suggestion import SparseSuggestion, SuggestedEntry
from postmono.pathgates.tracked import TrackedPaths
from postmono.pathgates.workflows import (
    DORNY,
    ActionReader,
    FilterAction,
    FilterFile,
    FilterStep,
    GateSyntax,
    WorkflowReader,
)
from postmono.paths import rebase
from postmono.readers.cargo import CargoManifests, CrateGraph

__all__ = [
    "CHANGE_TYPES",
    "CHECKS",
    "DORNY",
    "EVERY",
    "QUANTIFIERS",
    "SOME",
    "VETO",
    "ActionReader",
    "Braces",
    "CargoManifests",
    "CheckoutReader",
    "ClosureGap",
    "Coverage",
    "CoverageRule",
    "CrateClosure",
    "CrateGraph",
    "DeadGlob",
    "DeadGlobs",
    "ExpressionError",
    "FilterAction",
    "FilterCoverage",
    "FilterFile",
    "FilterOutput",
    "FilterRule",
    "FilterStep",
    "Finding",
    "FullCheckout",
    "GateChecks",
    "GateInputs",
    "GateSettings",
    "GateSettingsReader",
    "GateSources",
    "GateSyntax",
    "GithubGlob",
    "GlobFile",
    "JobCheckouts",
    "LocatedGate",
    "LooseEntry",
    "MissedFile",
    "OutputExpression",
    "PathGate",
    "PathGlob",
    "PicomatchGlob",
    "RustGlob",
    "SparseCheckout",
    "SparseCoverage",
    "SparseEntry",
    "SparseIndex",
    "SparseRule",
    "SparseSuggestion",
    "StepOutput",
    "SuggestedEntry",
    "TrackedPaths",
    "TriggerPaths",
    "UnreadableGlob",
    "UnstartedEntry",
    "WorkflowReader",
    "anchor",
    "is_negated",
    "rebase",
]
