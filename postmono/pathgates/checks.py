"""Runs the path gate checks that `[gates]` turns on, over values the shell read, and says what each finding means.

- `dead_globs`: every glob of the CI files, sparse set entries included, of the policy and of the `[[gates.globs]]`
  files anchors on a tracked path.
- `crate_closure`: a gate that names a Cargo crate starts for the local crates it depends on.
- `filter_coverage`: the paths-filter outputs a `[[gates.coverage]]` rule names start every file its policy globs admit.
- `sparse_anchors`: a sparse set entry without a leading or middle slash checks out no tracked path below the root.
"""

from collections.abc import Mapping
from dataclasses import asdict, dataclass

from postmono.pathgates.cargo import ClosureGap, CrateClosure
from postmono.pathgates.coverage import FilterCoverage
from postmono.pathgates.dead_globs import DeadGlob, DeadGlobs, UnreadableGlob
from postmono.pathgates.expressions import ExpressionError
from postmono.pathgates.gates import CHANGE_TYPES, FilterOutput, PathGlob
from postmono.pathgates.settings import (
    CRATE_CLOSURE,
    DEAD_GLOBS,
    FILTER_COVERAGE,
    SPARSE_ANCHORS,
    CoverageRule,
    GateSettings,
    GlobFile,
)
from postmono.pathgates.sources import GateSources
from postmono.pathgates.sparse import LooseEntry, SparseIndex
from postmono.pathgates.tracked import TrackedPaths
from postmono.readers.cargo import CargoManifests


@dataclass(frozen=True)
class Finding:
    """One thing a check found: the check, the file and the place in it, and what to do about it."""

    check: str
    source: str
    location: str
    message: str

    def as_dict(self) -> dict[str, str]:
        return asdict(self)

    def line(self) -> str:
        return f"{self.source}: {self.location}: {self.message}"


@dataclass(frozen=True)
class GateInputs:
    """What the checks read, as values.

    `policy_globs` are the glob lists of the parsed policy, as `Config.path_globs` and `LaneModel.path_globs` give
    them, and `policy_source` names the file they came from. `glob_files` holds each `[[gates.globs]]` file the repo
    tracks, parsed. `manifests` holds the text of every tracked Cargo.toml by path.
    """

    settings: GateSettings
    tracked: TrackedPaths
    sources: GateSources
    policy_source: str
    policy_globs: tuple[tuple[str, tuple[str, ...]], ...]
    glob_files: Mapping[str, object]
    manifests: Mapping[str, str]


class GlobFileReader:
    """The globs a `[[gates.globs]]` file holds under its keys, as `PathGlob`s, and what keeps it from being read."""

    def __init__(self, glob_file: GlobFile, data: object) -> None:
        self.glob_file = glob_file
        self.data = data

    def _strings(self, node: object, location: str) -> list[tuple[str, str]]:
        if isinstance(node, str):
            return [(location, node)]
        if isinstance(node, list):
            return [found for index, item in enumerate(node) for found in self._strings(item, f"{location}[{index}]")]
        return []

    def _walk(self, node: object, keys: list[str], location: str) -> list[tuple[str, str]]:
        if not keys:
            return self._strings(node, location)
        if isinstance(node, list):
            return [
                found for index, item in enumerate(node) for found in self._walk(item, keys, f"{location}[{index}]")
            ]
        if isinstance(node, dict) and keys[0] in node:
            child = f"{location}.{keys[0]}" if location else keys[0]
            return self._walk(node[keys[0]], keys[1:], child)
        return []

    def path_globs(self) -> tuple[list[PathGlob], list[Finding]]:
        path, base = self.glob_file.path, self.glob_file.base
        globs: list[PathGlob] = []
        problems: list[Finding] = []
        for key in self.glob_file.keys:
            found = self._walk(self.data, key.split("."), "")
            if not found:
                problems.append(
                    Finding(DEAD_GLOBS, path, key, "holds no glob; fix the key in [[gates.globs]], or drop it")
                )
            globs += [PathGlob(path, location, glob, base=base) for location, glob in found]
        return globs, problems


class GateChecks:
    def __init__(self, inputs: GateInputs) -> None:
        self.inputs = inputs

    def _policy_globs(self) -> list[PathGlob]:
        return [
            PathGlob(self.inputs.policy_source, label, pattern)
            for label, patterns in self.inputs.policy_globs
            for pattern in patterns
        ]

    def _glob_file_globs(self) -> tuple[list[PathGlob], list[Finding]]:
        globs: list[PathGlob] = []
        problems: list[Finding] = []
        for glob_file in self.inputs.settings.glob_files:
            if glob_file.path not in self.inputs.glob_files:
                message = "names no tracked file; point [[gates.globs]] at where the file moved, or drop it"
                problems.append(Finding(DEAD_GLOBS, "[[gates.globs]]", glob_file.path, message))
                continue
            file_globs, file_problems = GlobFileReader(glob_file, self.inputs.glob_files[glob_file.path]).path_globs()
            globs += file_globs
            problems += file_problems
        return globs, problems

    @staticmethod
    def _dead_message(finding: DeadGlob | UnreadableGlob) -> str:
        glob = finding.path_glob.glob
        if isinstance(finding, UnreadableGlob):
            return f"'{glob}' never matches as written: {finding.reason}"
        return (
            f"'{glob}' anchors on '{finding.anchor}', which is no tracked path; repoint it to where the code moved, "
            "or delete it"
        )

    def _missing_filters_files(self) -> list[Finding]:
        """A filters file a step names that is no tracked file gives the step no outputs, so nothing checks them."""
        return [
            Finding(
                DEAD_GLOBS,
                reference.source,
                reference.location,
                f"names the filters file '{reference.glob}', which is no tracked file; point it at the file, or drop it",
            )
            for reference in dict.fromkeys(self.inputs.sources.file_references())
            if not self.inputs.tracked.is_file(reference.glob)
        ]

    def _dead_sparse_entries(self) -> list[Finding]:
        """A sparse entry whose literal anchor is no tracked path checks out nothing there. A negation removes paths,
        so it is not checked."""
        found: list[Finding] = []
        for checkout in self.inputs.sources.sparse_checkouts():
            for entry in checkout.entries:
                anchor = entry.anchor()
                if entry.negated or not anchor or anchor in self.inputs.tracked:
                    continue
                message = (
                    f"'{entry.pattern}' anchors on '{anchor}', which is no tracked path; repoint it to where the code "
                    "moved, or delete it"
                )
                found.append(Finding(DEAD_GLOBS, entry.source, entry.location, message))
        return found

    def dead_globs(self) -> list[Finding]:
        file_globs, problems = self._glob_file_globs()
        globs = [*self.inputs.sources.path_globs(), *self._policy_globs(), *file_globs]
        findings = [
            Finding(DEAD_GLOBS, finding.path_glob.source, finding.path_glob.location, self._dead_message(finding))
            for finding in DeadGlobs(self.inputs.tracked).findings(globs)
        ]
        return findings + self._dead_sparse_entries() + self._missing_filters_files() + problems

    @staticmethod
    def _gap_message(gap: ClosureGap) -> str:
        chain = f"{' -> '.join(gap.chain)} via Cargo.toml"
        if gap.excluded:
            return (
                f"covers {gap.root} but a negation excludes its dependency {gap.dependency} ({chain}); drop the "
                "negation or narrow it"
            )
        change_types = "" if gap.missing == CHANGE_TYPES else f" for {'|'.join(gap.missing)} changes"
        return (
            f"covers {gap.root} but not its dependency {gap.dependency}{change_types} ({chain}); add "
            f"'{gap.dependency}/**' or a broader glob"
        )

    def crate_closure(self) -> list[Finding]:
        closure = CrateClosure(CargoManifests(self.inputs.manifests).graph(), self.inputs.tracked)
        return [
            Finding(CRATE_CLOSURE, gate.source, gate.location, self._gap_message(gap))
            for gate in self.inputs.sources.gates()
            for gap in closure.gaps(gate.gate)
        ]

    def _outputs(self, rule: CoverageRule) -> tuple[list[FilterOutput], list[str]]:
        """The filter outputs the rule names, directly or through a job output, and why any of them cannot be read."""
        reader = self.inputs.sources.workflows.get(rule.workflow)
        if reader is None:
            return [], ["names no workflow that [gates] workflows reads"]
        outputs = reader.job_filters(rule.job)
        if outputs is None:
            return [], [f"names job '{rule.job}', which has no paths-filter step"]
        missing = [name for name in rule.outputs if name not in outputs]
        problems = [f"names output '{name}', which no paths-filter step of job '{rule.job}' has" for name in missing]
        found = [outputs[name] for name in rule.outputs if name in outputs]
        for name in rule.job_outputs:
            try:
                found += reader.job_output_filters(rule.job, name).values()
            except ExpressionError as error:
                problems.append(f"names job output '{name}', which {error}")
        return found, problems

    def _covered_globs(self, rule: CoverageRule) -> list[tuple[str, tuple[str, ...]]]:
        lists: dict[str, tuple[str, ...]] = {}
        for label, patterns in self.inputs.policy_globs:
            if label in rule.covers:
                lists[label] = (*lists.get(label, ()), *patterns)
        named = [(label, lists.get(label, ())) for label in rule.covers]
        return named + ([("[[gates.coverage]] paths", rule.paths)] if rule.paths else [])

    def filter_coverage(self) -> list[Finding]:
        findings: list[Finding] = []
        coverage = FilterCoverage(self.inputs.tracked.files)
        for rule in self.inputs.settings.coverage:
            location = rule.location()
            outputs, problems = self._outputs(rule)
            findings += [Finding(FILTER_COVERAGE, rule.workflow, location, problem) for problem in problems]
            if problems:
                continue
            for label, globs in self._covered_globs(rule):
                for missed in coverage.check(globs, outputs).missed:
                    message = (
                        f"{missed.file} is admitted by {label} '{missed.glob}', but no output starts for "
                        f"{'|'.join(missed.change_types)} changes to it; add it to an output, or widen a glob there"
                    )
                    findings.append(Finding(FILTER_COVERAGE, rule.workflow, location, message))
        return findings

    @staticmethod
    def _loose_message(loose: LooseEntry) -> str:
        entry = loose.entry
        paths = f"{loose.count} tracked paths" if loose.count > 1 else "a tracked path"
        every_depth = "**/" + entry.body.strip("/") + ("/" if entry.directory_only else "")
        return (
            f"'{entry.pattern}' has no leading or middle slash, so git matches it at any depth and checks out {paths} "
            f"below the root, such as {loose.example}; write '/{entry.body}' for the root only, or '{every_depth}' for "
            "every depth"
        )

    def sparse_anchors(self) -> list[Finding]:
        index = SparseIndex(self.inputs.tracked)
        return [
            Finding(SPARSE_ANCHORS, loose.entry.source, loose.entry.location, self._loose_message(loose))
            for checkout in self.inputs.sources.sparse_checkouts()
            for loose in index.loose_entries(checkout)
        ]

    def findings(self) -> list[Finding]:
        """The findings of every check `[gates] checks` turns on, in the order of `CHECKS`, each once."""
        runs = {
            DEAD_GLOBS: self.dead_globs,
            CRATE_CLOSURE: self.crate_closure,
            FILTER_COVERAGE: self.filter_coverage,
            SPARSE_ANCHORS: self.sparse_anchors,
        }
        found = [finding for check in self.inputs.settings.checks for finding in runs[check]()]
        return list(dict.fromkeys(found))
