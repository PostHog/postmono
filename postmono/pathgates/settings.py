"""Reads the `[gates]` table of a policy: which CI files `postmono gates` reads, how they spell their gates, and which
checks run.

Like the rest of the policy, a key the reader does not know is refused, since a misspelled key reads as absent and an
absent gate checks nothing.
"""

from collections.abc import Collection, Sequence
from dataclasses import dataclass
from typing import Any

from postmono.config import ConfigError, TableReader
from postmono.globs import GlobSet
from postmono.pathgates.gates import QUANTIFIERS
from postmono.pathgates.workflows import DORNY, FileLoader, FilterAction, GateSyntax, YamlLoader
from postmono.paths import is_repo_path

DEAD_GLOBS = "dead_globs"
CRATE_CLOSURE = "crate_closure"
FILTER_COVERAGE = "filter_coverage"
SPARSE_ANCHORS = "sparse_anchors"
SPARSE_COVERAGE = "sparse_coverage"
CHECKS = (DEAD_GLOBS, CRATE_CLOSURE, FILTER_COVERAGE, SPARSE_ANCHORS, SPARSE_COVERAGE)
# GitHub Actions reads workflows and local actions from .github, Depot CI from .depot. Both run the same syntax.
DEFAULT_WORKFLOWS = (
    ".github/workflows/*.yml",
    ".github/workflows/*.yaml",
    ".depot/workflows/*.yml",
    ".depot/workflows/*.yaml",
)
DEFAULT_ACTIONS = (
    ".github/actions/**/action.yml",
    ".github/actions/**/action.yaml",
    ".depot/actions/**/action.yml",
    ".depot/actions/**/action.yaml",
)
# A `parallel` step runs the steps it lists side by side, on GitHub Actions and Depot CI, and a Depot CI `sequential`
# step inside it runs its own list in order.
DEFAULT_STEP_LISTS = ("parallel", "sequential")
GATES_KEYS = ("checks", "blocking", "workflows", "actions", "step_lists", "filters", "globs", "coverage", "sparse")
FILTER_KEYS = ("uses", "quantifier", "filter_files")
GLOB_FILE_KEYS = ("file", "keys", "base")
COVERAGE_KEYS = ("workflow", "job", "outputs", "job_outputs", "covers", "paths")
SPARSE_KEYS = ("workflow", "job", "filter_job", "outputs", "job_outputs", "trigger", "tooling")


@dataclass(frozen=True)
class GlobFile:
    """A repo file of path globs, such as another tool's rules, whose globs must point at tracked paths too.

    Each of `keys` is a dotted path to the globs inside the parsed file, where a list on the way applies the rest of the
    path to each item: `rule.globs` reads `globs` of every `[[rule]]`. `base` is the directory the globs start from.
    """

    path: str
    keys: tuple[str, ...]
    base: str


@dataclass(frozen=True)
class CoverageRule:
    """The outputs of a workflow job's paths-filter steps that must, together, start every file that some policy globs
    admit: each named glob list of the policy in `covers`, and the globs in `paths`.

    `outputs` names filter outputs. `job_outputs` names outputs of the job itself, each read as the filter outputs that
    make it `'true'` (see `OutputExpression`), for a job that later jobs start on.
    """

    workflow: str
    job: str
    outputs: tuple[str, ...]
    covers: tuple[str, ...]
    paths: tuple[str, ...]
    job_outputs: tuple[str, ...] = ()

    def location(self) -> str:
        named = [f"outputs {', '.join(self.outputs)}"] if self.outputs else []
        named += [f"job outputs {', '.join(self.job_outputs)}"] if self.job_outputs else []
        return f"job '{self.job}' {' and '.join(named)}"


@dataclass(frozen=True)
class SparseRule:
    """A workflow job whose sparse sets may check out only files whose change starts the job, and the gate that
    starts it.

    The gate is the outputs of the paths-filter steps of `filter_job`, read as a coverage rule reads them, and with
    `trigger` the path lists of the workflow's own `pull_request` trigger. A file starts the job when one of them
    starts for it. `tooling` are policy globs for files the job checks out to run, such as a local action, whose
    change need not start it.
    """

    workflow: str
    job: str
    filter_job: str
    outputs: tuple[str, ...]
    job_outputs: tuple[str, ...]
    trigger: bool
    tooling: tuple[str, ...]

    def location(self) -> str:
        return f"job '{self.job}' sparse-checkout"


@dataclass(frozen=True)
class GateSettings:
    checks: tuple[str, ...]
    workflows: GlobSet
    actions: GlobSet
    step_lists: tuple[str, ...]
    # The repo's own paths-filter actions first, then `dorny/paths-filter` unless the repo names it.
    filter_actions: tuple[FilterAction, ...]
    glob_files: tuple[GlobFile, ...]
    coverage: tuple[CoverageRule, ...]
    # The checks whose findings fail the run. None: every check that runs.
    blocking: tuple[str, ...] | None = None
    sparse: tuple[SparseRule, ...] = ()

    def blocks(self, check: str) -> bool:
        return self.blocking is None or check in self.blocking

    def syntax(self, load_yaml: YamlLoader, load_file: FileLoader) -> GateSyntax:
        return GateSyntax(load_yaml, load_file, self.filter_actions, self.step_lists)


class GateSettingsReader(TableReader):
    """Reads `[gates]` from the parsed policy. `labels` are the labels of the policy's glob lists, as
    `Config.path_globs` has them, which a coverage rule's `covers` names."""

    def __init__(self, labels: Collection[str]) -> None:
        super().__init__()
        self.labels = labels

    def _strings(self, table: dict[str, Any], key: str, where: str) -> list[str]:
        value = table.get(key, [])
        if not isinstance(value, list) or not all(isinstance(item, str) and item for item in value):
            raise ConfigError(f"{where} {key} must be a list of non-empty strings")
        return value

    def _string(self, table: dict[str, Any], key: str, where: str) -> str:
        value = table.get(key)
        if not isinstance(value, str) or not value:
            raise ConfigError(f"{where} needs {key} as a non-empty string")
        return value

    def _path(self, table: dict[str, Any], key: str, where: str, default: str | None = None) -> str:
        value = table.get(key, default)
        if not isinstance(value, str):
            raise ConfigError(f"{where} {key} must be a relative path inside the repo")
        # The empty string is the repo root, which only a key with a default, such as `base`, may name.
        if value == "" and default is not None:
            return value
        if not is_repo_path(value):
            raise ConfigError(f"{where} {key} must be a relative path inside the repo")
        return value

    def _path_globs(self, table: dict[str, Any], key: str, default: Sequence[str]) -> GlobSet:
        if key not in table:
            return GlobSet(tuple(default))
        return GlobSet(self._globs(table, key, "[gates]", from_root=False))

    def _step_lists(self, gates: dict[str, Any]) -> tuple[str, ...]:
        if "step_lists" not in gates:
            return DEFAULT_STEP_LISTS
        return tuple(self._strings(gates, "step_lists", "[gates]"))

    def _filter_action(self, index: int, table: dict[str, Any]) -> FilterAction:
        where = f"[[gates.filters]] {index}"
        self._keys(table, FILTER_KEYS, where)
        quantifier = table.get("quantifier")
        if quantifier is not None and quantifier not in QUANTIFIERS:
            raise ConfigError(f"{where} quantifier must be one of {', '.join(QUANTIFIERS)}")
        files = self._table(table, "filter_files", f"{where} filter_files")
        if not all(isinstance(key, str) for key in files.values()):
            raise ConfigError(f"{where} filter_files must map each input to the key that holds the filters, or ''")
        return FilterAction(self._string(table, "uses", where), quantifier, tuple(files.items()))

    def _filter_actions(self, gates: dict[str, Any]) -> tuple[FilterAction, ...]:
        rows = self._rows(gates, "filters", "[[gates.filters]]")
        actions = [self._filter_action(index, row) for index, row in enumerate(rows)]
        if not any(action.uses == DORNY.uses for action in actions):
            actions.append(DORNY)
        return tuple(actions)

    def _glob_file(self, index: int, table: dict[str, Any]) -> GlobFile:
        where = f"[[gates.globs]] {index}"
        self._keys(table, GLOB_FILE_KEYS, where)
        keys = self._strings(table, "keys", where)
        if not keys:
            raise ConfigError(f"{where} keys names no key")
        return GlobFile(self._path(table, "file", where), tuple(keys), self._path(table, "base", where, default=""))

    def _coverage(self, index: int, table: dict[str, Any]) -> CoverageRule:
        where = f"[[gates.coverage]] {index}"
        self._keys(table, COVERAGE_KEYS, where)
        outputs = self._strings(table, "outputs", where)
        job_outputs = self._strings(table, "job_outputs", where)
        if not outputs and not job_outputs:
            raise ConfigError(f"{where} names no output in outputs or job_outputs")
        covers = self._strings(table, "covers", where)
        unknown = [label for label in covers if label not in self.labels]
        if unknown:
            raise ConfigError(
                f"{where} covers {', '.join(map(repr, unknown))}, which the policy has no glob list for; a label is a "
                "table and key, such as '[admit] paths'"
            )
        paths = self._globs(table, "paths", where, from_root=False)
        if not covers and not paths:
            raise ConfigError(f"{where} names neither covers nor paths, so it checks nothing")
        return CoverageRule(
            self._path(table, "workflow", where),
            self._string(table, "job", where),
            tuple(outputs),
            tuple(covers),
            paths,
            tuple(job_outputs),
        )

    def _sparse(self, index: int, table: dict[str, Any]) -> SparseRule:
        where = f"[[gates.sparse]] {index}"
        self._keys(table, SPARSE_KEYS, where)
        job = self._string(table, "job", where)
        filter_job = self._string(table, "filter_job", where) if "filter_job" in table else job
        outputs = self._strings(table, "outputs", where)
        job_outputs = self._strings(table, "job_outputs", where)
        trigger = table.get("trigger", False)
        if not isinstance(trigger, bool):
            raise ConfigError(f"{where} trigger must be true or false")
        if not outputs and not job_outputs and not trigger:
            raise ConfigError(f"{where} names no gate; set outputs, job_outputs or trigger = true")
        if "filter_job" in table and not outputs and not job_outputs:
            raise ConfigError(f"{where} names filter_job, but no output of it in outputs or job_outputs")
        return SparseRule(
            self._path(table, "workflow", where),
            job,
            filter_job,
            tuple(outputs),
            tuple(job_outputs),
            trigger,
            self._globs(table, "tooling", where, from_root=False),
        )

    def _sparse_rules(self, gates: dict[str, Any]) -> tuple[SparseRule, ...]:
        rows = self._rows(gates, "sparse", "[[gates.sparse]]")
        rules = [self._sparse(index, row) for index, row in enumerate(rows)]
        seen: set[tuple[str, str]] = set()
        for index, rule in enumerate(rules):
            # `gates --sparse` suggests a set from the one row of a job, so a second row would be ignored there.
            if (rule.workflow, rule.job) in seen:
                raise ConfigError(f"[[gates.sparse]] {index} names job '{rule.job}' of {rule.workflow} again")
            seen.add((rule.workflow, rule.job))
        return tuple(rules)

    def read(self, data: dict[str, Any]) -> GateSettings | None:
        """The settings, or None when the policy has no `[gates]` table."""
        if "gates" not in data:
            return None
        gates = self._table(data, "gates", "[gates]")
        self._keys(gates, GATES_KEYS, "[gates]")
        checks = self._strings(gates, "checks", "[gates]") if "checks" in gates else list(CHECKS)
        unknown = sorted(set(checks) - set(CHECKS))
        if unknown:
            raise ConfigError(f"[gates] checks names {', '.join(unknown)}; the checks are {', '.join(CHECKS)}")
        blocking = self._strings(gates, "blocking", "[gates]") if "blocking" in gates else None
        idle = sorted(set(blocking or ()) - set(checks))
        if idle:
            raise ConfigError(f"[gates] blocking names {', '.join(idle)}, which [gates] checks does not run")
        return GateSettings(
            checks=tuple(check for check in CHECKS if check in checks),
            blocking=None if blocking is None else tuple(check for check in CHECKS if check in blocking),
            workflows=self._path_globs(gates, "workflows", DEFAULT_WORKFLOWS),
            actions=self._path_globs(gates, "actions", DEFAULT_ACTIONS),
            step_lists=self._step_lists(gates),
            filter_actions=self._filter_actions(gates),
            glob_files=tuple(
                self._glob_file(index, row) for index, row in enumerate(self._rows(gates, "globs", "[[gates.globs]]"))
            ),
            coverage=tuple(
                self._coverage(index, row)
                for index, row in enumerate(self._rows(gates, "coverage", "[[gates.coverage]]"))
            ),
            sparse=self._sparse_rules(gates),
        )
