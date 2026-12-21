import re
import json
import bisect
import hashlib
import tomllib
import itertools
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath
from typing import Any

from postmono.globs import GlobOverlap, GlobSet, is_literal
from postmono.paths import is_plain_name, is_repo_path

KINDS = (
    "changed",
    "dependent",
    "transitive_dependent",
    "selected",
    "outside_selector",
    "test_cascade",
    "unit_cascade",
    "model_cascade",
    "selector_full",
    "run_all",
    "reach",
    "input",
    "uncertain",
)
ALL_OTHER_KINDS = "*"
# The kinds a trusted selector's subset can stand in for, so they make the selected tests an obligation of their own.
NARROWABLE_KINDS = ("outside_selector", "test_cascade", "unit_cascade", "model_cascade")
UNITS_GROUP = "units"
EVIDENCE_KINDS = ("graph", "selector", "reach", "links")
FULL_PASS_FACT = "full_pass"
ROW_NAME = re.compile(r"[a-z][a-z0-9_-]*")
MODEL_KEYS = ("builder",)
# [lanes] is LaneModelReader's, which checks it as strictly when `postmono lanes` reads it. [gates] is read as
# strictly by `postmono gates`. `postmono check` checks both. [plans] holds named policies of their own, which
# `--plan` reads instead of the tables above.
TOP_LEVEL_KEYS = (
    "admit",
    "units",
    "suites",
    "shared",
    "run_all",
    "inputs",
    "imports",
    "evidence",
    "stages",
    "lanes",
    "gates",
    "plans",
)
# A plan is one policy: the planner's tables, and `[model]` when the repo builds it. The lanes and the gates cover the
# whole repo, so they stay in the main policy, and a plan holds no plans.
PLAN_KEYS = (
    "admit",
    "units",
    "suites",
    "shared",
    "run_all",
    "inputs",
    "imports",
    "evidence",
    "stages",
    "model",
)
ADMIT_KEYS = ("paths", "start_only", "runtime", "joins")
UNITS_KEYS = ("glob", "ids", "independent", "tests", "models", "data", "tests_beside", "subset_from", "testless")
SUITE_KEYS = ("variants", "subset_from", "empty_ok", "empty_ok_beside", "subset_needs")
PATHS_KEYS = ("paths",)
INPUT_KEYS = ("path", "units", "contract")
IMPORT_KEYS = ("unit", "imports")
EVIDENCE_KEYS = ("kind", "file", "triggers", "walk_importers", "covers")
STAGE_KEYS = ("name", "defer", "after_full_pass", "everything")
ROW_KEYS = (
    "id",
    "groups",
    "kinds",
    "later",
    "why",
    "unless_shared",
    "unless_triggered",
    "unless_models",
    "unless_outside_units",
)
# The `unless_outside_units` mode that lets a trusted selector answer for an outside file its `covers` names.
UNSELECTED = "unselected"


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class RowContext:
    """What a row's conditions read: the facts and the shape of the diff."""

    full_pass: bool
    shared_changed: bool
    triggered: frozenset[str]
    models_changed: bool
    outside_units_changed: bool
    # The groups for which such a file changed that the group's own trusted selector does not answer for.
    unselected_outside_groups: frozenset[str]


@dataclass(frozen=True)
class DeferRow:
    id: str
    stage: str
    groups: tuple[str, ...]
    kinds: tuple[str, ...]
    later: str
    why: str
    fact: str | None
    unless_shared: bool
    unless_triggered: tuple[str, ...]
    unless_models: bool
    # False, True, or UNSELECTED, as the policy spells it.
    unless_outside_units: bool | str

    def applies(self, group: str, context: RowContext) -> bool:
        if self.fact is not None and not context.full_pass:
            return False
        if self.unless_shared and context.shared_changed:
            return False
        if self.unless_models and context.models_changed:
            return False
        if self.unless_outside_units is True and context.outside_units_changed:
            return False
        if self.unless_outside_units == UNSELECTED and group in context.unselected_outside_groups:
            return False
        return not set(self.unless_triggered) & context.triggered


@dataclass(frozen=True)
class Stage:
    name: str
    rows: tuple[DeferRow, ...]
    everything: bool

    def rows_for(self, group: str, context: RowContext) -> list[DeferRow]:
        return [row for row in self.rows if group in row.groups and row.applies(group, context)]

    def kinds_listed(self, group: str, skip: DeferRow) -> set[str]:
        listed: set[str] = set()
        for row in self.rows:
            if row is skip or group not in row.groups:
                continue
            listed.update(kind for kind in row.kinds if kind != ALL_OTHER_KINDS)
        return listed

    def row_removing(self, group: str, kind: str, context: RowContext) -> DeferRow | None:
        """The row that defers `kind` for `group` in this stage, or None when the stage keeps it."""
        for row in self.rows_for(group, context):
            if kind in row.kinds:
                return row
            if ALL_OTHER_KINDS in row.kinds and kind not in self.kinds_listed(group, skip=row):
                return row
        return None


@dataclass(frozen=True)
class Suite:
    id: str
    variants: tuple[str, ...]
    subset_from: str | None
    empty_ok: GlobSet
    empty_ok_beside: GlobSet
    # A subset with no test in any of these variants counts as empty.
    subset_needs: tuple[str, ...]


@dataclass(frozen=True)
class InputRule:
    path: str
    paths: GlobSet
    units: tuple[str, ...]
    # The path is part of each reader's contract, so a change to it also reaches the readers' importers.
    contract: bool


@dataclass(frozen=True)
class ImportRule:
    """Import edges the graph evidence cannot see: `unit` imports each of `imports`."""

    unit: str
    imports: tuple[str, ...]


@dataclass(frozen=True)
class EvidenceSource:
    name: str
    file: str
    kind: str
    triggers: GlobSet
    # The files a selector reads and answers for, so a row with `unless_outside_units = "unselected"` can trust its
    # answer for an outside file.
    covers: GlobSet
    # A reach answer that names the units whose build changed, not every unit the change reaches, so the plan walks
    # their importers as for a contract change.
    walk_importers: bool = False


@dataclass(frozen=True)
class Config:
    digest: str
    admit: GlobSet
    start_only: GlobSet
    runtime: GlobSet
    joins: GlobSet
    unit_globs: tuple[str, ...]
    # The id of each unit directory named here, in place of the directory's own name.
    unit_ids: dict[str, str]
    # Every unit is isolated by declaration: a change inside one runs that unit alone and walks no importers.
    independent: bool
    tests: GlobSet
    models: GlobSet
    data: GlobSet
    tests_beside: GlobSet
    units_subset_from: str | None
    # Units whose directory holds no test module, so a runner gives them no job.
    testless: tuple[str, ...]
    suites: tuple[Suite, ...]
    shared: GlobSet
    run_all: GlobSet
    inputs: tuple[InputRule, ...]
    imports: tuple[ImportRule, ...]
    evidence: tuple[EvidenceSource, ...]
    stages: tuple[Stage, ...]
    # Every list of repo path globs the policy holds, as `(label, patterns)`, in the order the reader read them.
    path_globs: tuple[tuple[str, tuple[str, ...]], ...] = ()

    def stage(self, name: str) -> Stage:
        for stage in self.stages:
            if stage.name == name:
                return stage
        raise ConfigError(f"unknown stage {name!r}")

    def stage_names(self) -> list[str]:
        return [stage.name for stage in self.stages]

    def groups(self) -> list[str]:
        return [UNITS_GROUP, *(suite.id for suite in self.suites)]

    def evidence_of_kind(self, kind: str) -> list[EvidenceSource]:
        return [source for source in self.evidence if source.kind == kind]

    def starts(self, file: str) -> bool:
        return self.runtime.match(file) or self.admit.match(file)

    def admits(self, file: str) -> bool:
        if self.runtime.match(file):
            return True
        return self.admit.match(file) and not self.start_only.match(file)

    def may_admit(self, pattern: str) -> bool:
        """Whether some path the pattern matches is admitted. A glob only has to overlap an admitting glob."""
        if is_literal(pattern):
            return self.admits(pattern)
        admitting = [*self.admit.include, *self.runtime.include]
        return any(GlobOverlap(pattern, include).exists() for include in admitting)

    def rule_globs(self) -> list[tuple[str, GlobSet]]:
        """Each glob set that fires a rule, as `(label, globs)`, so it only sees files that `[admit]` admits."""
        named = [("[run_all] paths", self.run_all)]
        named += [("[[inputs]] path", rule.paths) for rule in self.inputs]
        named += [(f"evidence {source.name!r} triggers", source.triggers) for source in self.evidence]
        return named

    def named_globs(self) -> list[tuple[str, GlobSet]]:
        """Each path glob set of the policy, as `(label, globs)`, with the label naming its table and key."""
        named = [
            ("[admit] paths", self.admit),
            ("[admit] start_only", self.start_only),
            ("[admit] runtime", self.runtime),
            ("[admit] joins", self.joins),
            ("[units] tests", self.tests),
            ("[units] models", self.models),
            ("[units] data", self.data),
            ("[units] tests_beside", self.tests_beside),
            ("[shared] paths", self.shared),
        ]
        for suite in self.suites:
            named += [(f"suite {suite.id!r} empty_ok", suite.empty_ok)]
            named += [(f"suite {suite.id!r} empty_ok_beside", suite.empty_ok_beside)]
        named += [(f"evidence {source.name!r} covers", source.covers) for source in self.evidence]
        return named + self.rule_globs()


class TableReader:
    """Typed reads from the tables of a policy file, shared by the readers of its sections.

    A key the reader does not know, or a value of the wrong type, raises ConfigError: a misspelled key would read as
    absent, and an absent rule narrows what it guards.

    `read_globs` records every list of repo paths and globs the reader read, labeled `<where> <key>`, so a check over
    the policy's paths reads them from the parse instead of a list of keys kept by hand.
    """

    def __init__(self) -> None:
        self.read_globs: list[tuple[str, tuple[str, ...]]] = []

    def _record(self, label: str, patterns: tuple[str, ...]) -> None:
        if patterns:
            self.read_globs.append((label, patterns))

    def _keys(self, table: dict[str, Any], known: tuple[str, ...], where: str) -> None:
        unknown = sorted(set(table) - set(known))
        if unknown:
            raise ConfigError(f"{where} has unknown keys {', '.join(unknown)}")

    def _table(self, data: dict[str, Any], key: str, where: str) -> dict[str, Any]:
        table = data.get(key, {})
        if not isinstance(table, dict):
            raise ConfigError(f"{where} must be a table")
        return table

    def _rows(self, data: dict[str, Any], key: str, where: str) -> list[dict[str, Any]]:
        rows = data.get(key, [])
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise ConfigError(f"{where} must be an array of tables")
        return rows

    def _strings(self, table: dict[str, Any], key: str, where: str) -> Sequence[str]:
        """A list of strings. Each reader says whether an empty string is one."""
        raise NotImplementedError

    def _globs(self, table: dict[str, Any], key: str, where: str, from_root: bool = True) -> tuple[str, ...]:
        """A list of path globs. Each one, less a leading `!`, must stay inside the repo and be spelled as git spells
        a path, so that it can match a changed file. `from_root` false marks globs relative to some directory, such as
        a unit's, which `read_globs` leaves out."""
        patterns = tuple(self._strings(table, key, where))
        for pattern in patterns:
            if not is_repo_path(pattern.removeprefix("!")):
                raise ConfigError(f"{where} {key} names {pattern!r}, which is no relative path inside the repo")
        if from_root:
            self._record(f"{where} {key}", patterns)
        return patterns

    def _unit_globs(self, units: dict[str, Any]) -> tuple[str, ...]:
        """The `[units] glob` patterns, which pick and lanes both list the units from."""
        # Inventory.scan globs these from --root, so a pattern that left the repo would name directories outside it.
        if isinstance(units.get("glob"), str):
            units = {**units, "glob": [units["glob"]]}
        patterns = self._globs(units, "glob", "[units]")
        if not patterns:
            raise ConfigError("[units] glob names no unit directories")
        excludes = [pattern for pattern in patterns if pattern.startswith("!")]
        if excludes:
            raise ConfigError(f"[units] glob cannot exclude, but names {', '.join(excludes)}")
        return tuple(patterns)

    def _unit_ids(self, units: dict[str, Any], unit_globs: tuple[str, ...]) -> dict[str, str]:
        """`[units] ids`: the id of each unit directory it names, which pick and lanes both use in place of the
        directory's own name. A directory no unit glob matches is refused, since its entry would name no unit."""
        ids = units.get("ids", {})
        if not isinstance(ids, dict) or not all(isinstance(unit_id, str) for unit_id in ids.values()):
            raise ConfigError("[units] ids must map unit directories to ids")
        globs = GlobSet(unit_globs)
        for directory, unit_id in ids.items():
            if not is_repo_path(directory):
                raise ConfigError(f"[units] ids names {directory!r}, which is no relative path inside the repo")
            if not globs.match(directory):
                raise ConfigError(f"[units] ids names {directory!r}, which no [units] glob matches")
            # An id is a target name in the plan and part of a lane name, so it must be one name.
            if not is_plain_name(unit_id):
                raise ConfigError(f"[units] ids gives {directory!r} the id {unit_id!r}, which is no plain name")
        return dict(ids)


class ConfigReader(TableReader):
    """Reads the policy, postmono.toml or a model built from it, and refuses any policy the planner could not honor.

    A model is the same tables as JSON. A repo whose policy file holds only decisions, with the rest read from the
    repo, names the command that builds the model in a `[model]` table, and `read` refuses that file: planning from
    it would leave every derived list empty.

    `[plans.<id>]` holds a named plan, a policy of its own in the same file. Reading a plan reads its table alone, so
    the main policy's `[model]` does not stop it, and a plan that names its own `[model]` builder is refused the same
    way.

    A key the reader does not know is refused too. A misspelled key would read as absent, and an absent rule or row
    condition narrows the plan.
    """

    def __init__(self, path: Path) -> None:
        super().__init__()
        self.path = path

    def _raw(self) -> bytes:
        try:
            return self.path.read_bytes()
        except OSError as error:
            raise ConfigError(f"cannot read {self.path}: {error}") from error

    def _checked(self, data: dict[str, Any], digest: str) -> Config:
        config = self._build(data, digest)
        ConfigChecker(config).check()
        return config

    def plan_ids(self, data: dict[str, Any]) -> list[str]:
        """The ids of the file's plans. Each must be a table with a plain lowercase id, since a misspelled plan would
        never be read."""
        plans = self._table(data, "plans", "[plans]")
        for plan_id, table in plans.items():
            if not ROW_NAME.fullmatch(plan_id):
                raise ConfigError(f"[plans.{plan_id}] id must be lowercase letters, digits, `-` or `_`")
            if not isinstance(table, dict):
                raise ConfigError(f"[plans.{plan_id}] must be a table")
        return sorted(plans)

    def _refuse_builder(self, table: dict[str, Any], where: str, what: str) -> None:
        """Refuses a policy that names a `[model]` builder: planning from its decisions alone would leave every
        derived list empty."""
        if "model" not in table:
            return
        model = self._table(table, "model", where)
        self._keys(model, MODEL_KEYS, where)
        builder = self._optional_name(model, "builder", where) or "its model builder"
        raise ConfigError(f"{what}: build the model with `{builder}` and pass --model")

    def plan_builder(self, data: dict[str, Any], plan_id: str) -> str | None:
        """The builder that the plan's own `[model]` names, or None when it names none. A key the plan does not know
        is refused, a misspelled builder key too, so a reader that skips built plans never skips a broken one."""
        where = f"[plans.{plan_id}]"
        table = data["plans"][plan_id]
        self._keys(table, PLAN_KEYS, where)
        if "model" not in table:
            return None
        model = self._table(table, "model", f"{where} model")
        self._keys(model, MODEL_KEYS, f"{where} model")
        return self._optional_name(model, "builder", f"{where} model") or "its model builder"

    def _main(self, data: dict[str, Any], raw: bytes) -> Config:
        plan_ids = self.plan_ids(data)
        if plan_ids and "units" not in data:
            raise ConfigError(f"{self.path} holds only plans, so name one with --plan: {', '.join(plan_ids)}")
        return self._checked(data, "sha256:" + hashlib.sha256(raw).hexdigest())

    def _plan(self, data: dict[str, Any], plan_id: str) -> Config:
        """The plan `plan_id` names, read from its table alone and checked as a policy file is."""
        plan_ids = self.plan_ids(data)
        if plan_id not in plan_ids:
            named = ", ".join(plan_ids) or "none"
            raise ConfigError(f"{self.path} has no plan {plan_id!r}; its plans: {named}")
        where = f"[plans.{plan_id}]"
        table = data["plans"][plan_id]
        builder = self.plan_builder(data, plan_id)
        if builder is not None:
            raise ConfigError(
                f"plan {plan_id!r} holds decisions only: build the model with `{builder}` and pass --model"
            )
        # The plan's own tables, so an edit elsewhere in the file leaves its digest, as the lanes' digest does.
        normalized = json.dumps({"plans": {plan_id: table}}, sort_keys=True, default=str).encode()
        try:
            config = self._checked(table, "sha256:" + hashlib.sha256(normalized).hexdigest())
        except ConfigError as error:
            raise ConfigError(f"{where} {error}") from error
        path_globs = tuple((f"{where} {label}", patterns) for label, patterns in config.path_globs)
        return replace(config, path_globs=path_globs)

    def read(self, plan: str | None = None) -> Config:
        """The main policy of the file, or the plan `plan` names."""
        raw = self._raw()
        try:
            data = tomllib.loads(raw.decode())
        except (tomllib.TOMLDecodeError, UnicodeDecodeError) as error:
            raise ConfigError(f"{self.path} is not valid TOML: {error}") from error
        if plan is not None:
            return self._plan(data, plan)
        self._refuse_builder(data, "[model]", f"{self.path} holds decisions only")
        return self._main(data, raw)

    def read_model(self, plan: str | None = None) -> Config:
        """The main policy of a built model, or the plan `plan` names, when the builder carried the plans over."""
        raw = self._raw()
        try:
            data = json.loads(raw)
        except (ValueError, UnicodeDecodeError) as error:
            raise ConfigError(f"{self.path} is not valid JSON: {error}") from error
        if not isinstance(data, dict):
            raise ConfigError(f"{self.path} is not a JSON object")
        if plan is not None:
            return self._plan(data, plan)
        if "model" in data:
            raise ConfigError(f"{self.path} still names a model builder, so it is a policy file, not a built model")
        return self._main(data, raw)

    def _build(self, data: dict[str, Any], digest: str) -> Config:
        self.read_globs = []
        self._keys(data, TOP_LEVEL_KEYS, "the config")
        admit = self._table(data, "admit", "[admit]")
        self._keys(admit, ADMIT_KEYS, "[admit]")
        units = self._table(data, "units", "[units]")
        self._keys(units, UNITS_KEYS, "[units]")
        shared = self._table(data, "shared", "[shared]")
        self._keys(shared, PATHS_KEYS, "[shared]")
        run_all = self._table(data, "run_all", "[run_all]")
        self._keys(run_all, PATHS_KEYS, "[run_all]")
        suites = self._table(data, "suites", "[suites]")
        evidence = self._table(data, "evidence", "[evidence]")
        unit_globs = self._unit_globs(units)
        config = Config(
            digest=digest,
            admit=GlobSet(self._globs(admit, "paths", "[admit]")),
            start_only=GlobSet(self._globs(admit, "start_only", "[admit]")),
            runtime=GlobSet(self._globs(admit, "runtime", "[admit]")),
            joins=GlobSet(self._globs(admit, "joins", "[admit]")),
            unit_globs=unit_globs,
            unit_ids=self._unit_ids(units, unit_globs),
            independent=self._flag(units, "independent", "[units]"),
            tests=GlobSet(self._globs(units, "tests", "[units]")),
            models=GlobSet(self._globs(units, "models", "[units]")),
            data=GlobSet(self._globs(units, "data", "[units]")),
            tests_beside=GlobSet(self._globs(units, "tests_beside", "[units]")),
            units_subset_from=self._optional_name(units, "subset_from", "[units]"),
            testless=tuple(sorted(set(self._strings(units, "testless", "[units]")))),
            suites=tuple(self._suite(suite_id, suites[suite_id]) for suite_id in sorted(suites)),
            shared=GlobSet(self._globs(shared, "paths", "[shared]")),
            run_all=GlobSet(self._globs(run_all, "paths", "[run_all]")),
            inputs=tuple(self._input(table) for table in self._rows(data, "inputs", "[[inputs]]")),
            imports=tuple(self._import(table) for table in self._rows(data, "imports", "[[imports]]")),
            evidence=tuple(self._evidence(name, evidence[name]) for name in sorted(evidence)),
            stages=tuple(self._stage(table) for table in self._rows(data, "stages", "[[stages]]")),
        )
        return replace(config, path_globs=tuple(self.read_globs))

    def _strings(self, table: dict[str, Any], key: str, where: str) -> list[str]:
        value = table.get(key, [])
        if not isinstance(value, list) or not all(isinstance(item, str) and item for item in value):
            raise ConfigError(f"{where} {key} must be a list of non-empty strings")
        return value

    def _optional_name(self, table: dict[str, Any], key: str, where: str) -> str | None:
        value = table.get(key)
        if value is not None and not (isinstance(value, str) and value):
            raise ConfigError(f"{where} {key} must be a non-empty string")
        return value

    def _flag(self, table: dict[str, Any], key: str, where: str) -> bool:
        value = table.get(key, False)
        if not isinstance(value, bool):
            raise ConfigError(f"{where} {key} must be true or false")
        return value

    def _suite(self, suite_id: str, table: Any) -> Suite:
        where = f"suite {suite_id!r}"
        if not isinstance(table, dict):
            raise ConfigError(f"{where} must be a table")
        self._keys(table, SUITE_KEYS, where)
        variants = self._strings(table, "variants", where)
        if not variants:
            raise ConfigError(f"{where} has no variants")
        subset_needs = self._strings(table, "subset_needs", where) if "subset_needs" in table else variants
        if not subset_needs:
            raise ConfigError(f"{where} subset_needs names no variant")
        undeclared = sorted(set(subset_needs) - set(variants))
        if undeclared:
            raise ConfigError(f"{where} subset_needs names {', '.join(undeclared)}, which is no variant of the suite")
        return Suite(
            id=suite_id,
            variants=tuple(variants),
            subset_from=self._optional_name(table, "subset_from", where),
            empty_ok=GlobSet(self._globs(table, "empty_ok", where)),
            empty_ok_beside=GlobSet(self._globs(table, "empty_ok_beside", where)),
            subset_needs=tuple(subset_needs),
        )

    def _input(self, table: dict[str, Any]) -> InputRule:
        self._keys(table, INPUT_KEYS, "an [[inputs]] row")
        path = table.get("path")
        if not isinstance(path, str):
            raise ConfigError("an [[inputs]] row needs a path")
        where = f"[[inputs]] {path!r}"
        paths = self._globs({"path": [path]}, "path", where)
        units = self._strings(table, "units", where)
        if not units:
            raise ConfigError(f"{where} names no units")
        contract = self._flag(table, "contract", where)
        return InputRule(path=path, paths=GlobSet(paths), units=tuple(units), contract=contract)

    def _import(self, table: dict[str, Any]) -> ImportRule:
        self._keys(table, IMPORT_KEYS, "an [[imports]] row")
        unit = table.get("unit")
        if not isinstance(unit, str) or not unit:
            raise ConfigError("an [[imports]] row needs a unit")
        where = f"[[imports]] {unit!r}"
        imports = self._strings(table, "imports", where)
        if not imports:
            raise ConfigError(f"{where} names no imported units")
        return ImportRule(unit=unit, imports=tuple(imports))

    def _evidence(self, name: str, table: Any) -> EvidenceSource:
        where = f"evidence {name!r}"
        if not isinstance(table, dict):
            raise ConfigError(f"{where} must be a table")
        self._keys(table, EVIDENCE_KEYS, where)
        kind = table.get("kind")
        if kind not in EVIDENCE_KINDS:
            raise ConfigError(f"{where} has kind {kind!r}, expected one of {', '.join(EVIDENCE_KINDS)}")
        file = table.get("file")
        if not isinstance(file, str):
            raise ConfigError(f"{where} needs a file")
        # The file is read from the evidence directory, and a path could leave it for a place a change controls.
        if not is_plain_name(file):
            raise ConfigError(f"{where} file {file!r} is not a plain file name")
        triggers = self._globs(table, "triggers", where)
        if kind == "reach" and not triggers:
            raise ConfigError(f"reach {where} needs triggers")
        walk_importers = self._flag(table, "walk_importers", where)
        if walk_importers and kind != "reach":
            raise ConfigError(f"{where} has kind {kind!r}, and only a reach source can walk importers")
        covers = self._globs(table, "covers", where)
        if covers and kind != "selector":
            raise ConfigError(f"{where} has kind {kind!r}, and only a selector source covers files")
        return EvidenceSource(
            name=name,
            file=file,
            kind=kind,
            triggers=GlobSet(triggers),
            covers=GlobSet(covers),
            walk_importers=walk_importers,
        )

    def _stage(self, table: dict[str, Any]) -> Stage:
        name = table.get("name")
        if not isinstance(name, str) or not name:
            raise ConfigError("a [[stages]] row needs a name")
        self._keys(table, STAGE_KEYS, f"stage {name!r}")
        defer = self._rows(table, "defer", f"stage {name!r} defer")
        after_full_pass = self._rows(table, "after_full_pass", f"stage {name!r} after_full_pass")
        rows = [self._row(name, self._row_id(name, "defer", index, row), row, None) for index, row in enumerate(defer)]
        rows += [
            self._row(name, self._row_id(name, "after_full_pass", index, row), row, FULL_PASS_FACT)
            for index, row in enumerate(after_full_pass)
        ]
        seen: set[str] = set()
        for row in rows:
            if row.id in seen:
                raise ConfigError(f"stage {name!r} has more than one row with the id {row.id!r}")
            seen.add(row.id)
        return Stage(name=name, rows=tuple(rows), everything=self._flag(table, "everything", f"stage {name!r}"))

    def _row_id(self, stage: str, kind: str, index: int, table: dict[str, Any]) -> str:
        """The row's own `id` as `<stage>.<id>`, or the generated `<stage>.<kind>[<index>]` when it has none."""
        generated = f"{stage}.{kind}[{index}]"
        if "id" not in table:
            return generated
        row_name = table["id"]
        # The shape rule also keeps a name from spelling a generated id such as `defer[0]`.
        if not isinstance(row_name, str) or not ROW_NAME.fullmatch(row_name):
            raise ConfigError(f"{generated} id must be lowercase letters, digits, `-` or `_`, starting with a letter")
        return f"{stage}.{row_name}"

    def _row(self, stage: str, row_id: str, table: dict[str, Any], fact: str | None) -> DeferRow:
        self._keys(table, ROW_KEYS, row_id)
        later = table.get("later")
        if not isinstance(later, str):
            raise ConfigError(f"{row_id} needs a later stage")
        why = table.get("why", "")
        if not isinstance(why, str):
            raise ConfigError(f"{row_id} why must be a string")
        return DeferRow(
            id=row_id,
            stage=stage,
            groups=tuple(self._strings(table, "groups", row_id)),
            kinds=tuple(self._strings(table, "kinds", row_id)),
            later=later,
            why=why,
            fact=fact,
            unless_shared=self._flag(table, "unless_shared", row_id),
            unless_triggered=tuple(self._strings(table, "unless_triggered", row_id)),
            unless_models=self._flag(table, "unless_models", row_id),
            unless_outside_units=self._outside_units(table, row_id),
        )

    def _outside_units(self, table: dict[str, Any], row_id: str) -> bool | str:
        value = table.get("unless_outside_units", False)
        if isinstance(value, bool) or value == UNSELECTED:
            return value
        raise ConfigError(f'{row_id} unless_outside_units must be true, false or "{UNSELECTED}"')


class ConfigChecker:
    """Proves every deferral lands in a stage that runs what it deferred."""

    def __init__(self, config: Config) -> None:
        self.config = config

    def _check_independent(self) -> None:
        """Refuses what would reach past an independent unit: the policy declares that no unit imports another, so a
        graph, a `[shared]` path, an `[[imports]]` row or a `contract = true` input would be read for nothing, and a
        reader of the policy would think it walks importers."""
        if not self.config.independent:
            return
        where = "[units] independent walks no importers"
        if self.config.evidence_of_kind("graph"):
            raise ConfigError(f"{where}, so the policy cannot read a graph evidence source")
        if self.config.shared.patterns:
            raise ConfigError(f"{where}, so [shared] cannot name code that units import")
        if self.config.imports:
            raise ConfigError(f"{where}, so the policy cannot hold [[imports]] rows")
        contract = [rule.path for rule in self.config.inputs if rule.contract]
        if contract:
            raise ConfigError(f"{where}, so [[inputs]] {contract[0]!r} cannot be a contract input")
        walking = [source.name for source in self.config.evidence_of_kind("reach") if source.walk_importers]
        if walking:
            raise ConfigError(f"{where}, so reach {walking[0]!r} cannot walk importers")

    def check(self) -> None:
        self._check_independent()
        self._check_evidence()
        self._check_suites()
        self._check_admitted()
        self._check_stage_names()
        for stage in self.config.stages:
            self._check_stage(stage)

    def check_units(self, unit_ids: list[str]) -> None:
        """Refuses an [[inputs]] or [[imports]] row that names a unit with no directory. Needs the repo, so
        `check --root` runs it."""
        for rule in self.config.inputs:
            missing = sorted(set(rule.units) - set(unit_ids))
            if missing:
                raise ConfigError(f"[[inputs]] {rule.path!r} names {', '.join(missing)}, which is no unit directory")
        for row in self.config.imports:
            missing = sorted({row.unit, *row.imports} - set(unit_ids))
            if missing:
                raise ConfigError(f"[[imports]] {row.unit!r} names {', '.join(missing)}, which is no unit directory")

    def check_unit_ids(self, unit_directories: list[str]) -> None:
        """Refuses a `[units] ids` entry whose directory is no unit, such as one a move left behind. Needs the repo, so
        `check --root` runs it."""
        stale = sorted(set(self.config.unit_ids) - set(unit_directories))
        if stale:
            raise ConfigError(f"[units] ids names {', '.join(stale)}, which is no unit directory")

    def unmatched_globs(self, tracked: list[str]) -> list[str]:
        """Each policy glob that matches no tracked file, as a warning. Needs the repo, so `check --root` runs it.

        A glob that matches nothing is often a path that a rename or a deletion left behind, and an admitting or
        claiming glob that drifted away from its files stops seeing them. Some globs name paths that do not exist yet,
        so this warns and does not refuse.
        """
        files = sorted(tracked)
        warnings: list[str] = []
        for where, globs in self.config.named_globs():
            for pattern in globs.include:
                if not self._matches_any(pattern, files):
                    warnings.append(f"{where} names {pattern!r}, which matches no tracked file")
        return warnings

    def _matches_any(self, pattern: str, files: list[str]) -> bool:
        """Matches only the files under the pattern's leading directories that hold no wildcard."""
        if is_literal(pattern):
            path = str(PurePosixPath(pattern))
            index = bisect.bisect_left(files, path)
            return index < len(files) and files[index] == path
        directories: list[str] = []
        for segment in pattern.split("/")[:-1]:
            if not is_literal(segment):
                break
            directories.append(segment)
        prefix = "/".join(directories) + "/" if directories else ""
        globs = GlobSet([pattern])
        for file in files[bisect.bisect_left(files, prefix) :]:
            if not file.startswith(prefix):
                return False
            if globs.match(file):
                return True
        return False

    def _check_evidence(self) -> None:
        if len(self.config.evidence_of_kind("graph")) > 1:
            raise ConfigError("only one graph evidence source is allowed")
        if len(self.config.evidence_of_kind("links")) > 1:
            raise ConfigError("only one links evidence source is allowed")
        walking = [source.name for source in self.config.evidence_of_kind("reach") if source.walk_importers]
        if walking and not self.config.evidence_of_kind("graph"):
            raise ConfigError(f"reach {walking[0]!r} walks importers, so the policy needs a graph evidence source")

    def _check_suites(self) -> None:
        selectors = {source.name for source in self.config.evidence_of_kind("selector")}
        read = {self.config.units_subset_from, *(suite.subset_from for suite in self.config.suites)}
        for source in self.config.evidence_of_kind("selector"):
            if source.covers and source.name not in read:
                raise ConfigError(
                    f"selector {source.name!r} has covers, but no target takes its subset from it, so it answers for "
                    "no file"
                )
        if self.config.units_subset_from is not None and self.config.units_subset_from not in selectors:
            raise ConfigError(f"[units] take their subset from {self.config.units_subset_from!r}, no selector evidence")
        for suite in self.config.suites:
            if suite.id == UNITS_GROUP:
                raise ConfigError(f"a suite cannot be named {UNITS_GROUP!r}")
            if suite.subset_from is not None and suite.subset_from not in selectors:
                raise ConfigError(
                    f"suite {suite.id!r} takes its subset from {suite.subset_from!r}, no selector evidence"
                )

    def _check_admitted(self) -> None:
        """A rule only sees admitted files, so a path admission never lets through is a rule that never fires."""
        for where, globs in self.config.rule_globs():
            for pattern in globs.include:
                if not self.config.may_admit(pattern):
                    raise ConfigError(f"{where} names {pattern!r}, which [admit] never admits")

    def _check_stage_names(self) -> None:
        names = self.config.stage_names()
        if not names:
            raise ConfigError("the config defines no stages")
        duplicates = sorted({name for name in names if names.count(name) > 1})
        if duplicates:
            raise ConfigError(f"stages defined twice: {', '.join(duplicates)}")

    def _reach_names(self) -> list[str]:
        return [source.name for source in self.config.evidence_of_kind("reach")]

    def _check_stage(self, stage: Stage) -> None:
        if stage.everything and stage.rows:
            raise ConfigError(f"stage {stage.name!r} runs everything, so it cannot defer")
        groups = set(self.config.groups())
        for row in stage.rows:
            unknown_groups = sorted(set(row.groups) - groups)
            if not row.groups or unknown_groups:
                raise ConfigError(f"{row.id} names unknown groups {unknown_groups or '(none)'}")
            unknown_kinds = sorted(set(row.kinds) - set(KINDS) - {ALL_OTHER_KINDS})
            if not row.kinds or unknown_kinds:
                raise ConfigError(f"{row.id} names unknown kinds {unknown_kinds or '(none)'}")
            if ALL_OTHER_KINDS in row.kinds and len(row.kinds) > 1:
                raise ConfigError(f"{row.id} mixes {ALL_OTHER_KINDS!r} with named kinds")
            if row.later not in self.config.stage_names():
                raise ConfigError(f"{row.id} defers to unknown stage {row.later!r}")
            if row.later == stage.name:
                raise ConfigError(f"{row.id} defers to its own stage")
            unknown_sources = sorted(set(row.unless_triggered) - set(self._reach_names()))
            if unknown_sources:
                raise ConfigError(f"{row.id} unless_triggered names {', '.join(unknown_sources)}, no reach evidence")
            if row.unless_outside_units == UNSELECTED:
                self._check_unselected(row)
            self._check_later_runs(stage, row)

    def _check_unselected(self, row: DeferRow) -> None:
        """An "unselected" row lets a group's selector answer for files outside the units, so each group it names must
        read a selector with `covers`, and it may only defer kinds that the selector's subset stands in for."""
        where = f'{row.id} unless_outside_units is "{UNSELECTED}"'
        others = sorted(set(row.kinds) - set(NARROWABLE_KINDS))
        if others:
            raise ConfigError(
                f"{where}, so it can only defer kinds a selector's subset stands in for "
                f"({', '.join(NARROWABLE_KINDS)}), not {', '.join(others)}"
            )
        covering = {source.name for source in self.config.evidence_of_kind("selector") if source.covers}
        readers = {UNITS_GROUP: self.config.units_subset_from}
        readers.update({suite.id: suite.subset_from for suite in self.config.suites})
        for group in row.groups:
            if readers.get(group) not in covering:
                raise ConfigError(f"{where}, but group {group!r} reads no selector evidence source with covers")

    def _check_later_runs(self, stage: Stage, row: DeferRow) -> None:
        later = self.config.stage(row.later)
        every_trigger = frozenset(self._reach_names())
        flags = (False, True)
        # `unless_models` and `unless_outside_units`, in either mode, can only stop a row, so a diff with neither is
        # where a later row applies most. The other conditions still take both values, since a fact row applies only
        # after a full pass.
        contexts = [
            RowContext(
                full_pass,
                shared_changed,
                triggered,
                models_changed=False,
                outside_units_changed=False,
                unselected_outside_groups=frozenset(),
            )
            for full_pass, shared_changed, triggered in itertools.product(flags, flags, (frozenset(), every_trigger))
        ]
        for group in row.groups:
            for kind in self._row_kinds(stage, row, group):
                for context in contexts:
                    blocker = later.row_removing(group, kind, context)
                    if blocker is not None:
                        raise ConfigError(
                            f"{row.id} defers {kind} for {group} to {later.name!r}, but {blocker.id} defers it again"
                        )

    def _row_kinds(self, stage: Stage, row: DeferRow, group: str) -> list[str]:
        if ALL_OTHER_KINDS not in row.kinds:
            return list(row.kinds)
        listed = stage.kinds_listed(group, skip=row)
        return [kind for kind in KINDS if kind not in listed]
