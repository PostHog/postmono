import re
import json
import hashlib
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from postmono.config import ConfigError
from postmono.globs import GlobSet
from postmono.paths import is_repo_path

DOMAIN_PREFIX = "domain:"
SEGMENT_TEMPLATE = re.compile(r"\{(\d+)\}")
UNIT_TEMPLATE = "{unit}"

RULE_KINDS = ("claim", "pass", "inert", "add", "linked", "partition", "crate", "unit")
TRIPWIRE_KINDS = ("claim", "pass")
DOMAIN_KINDS = ("lanes", "widen", "universe", "crate-closure", "trees", "languages", "narrow")
LANES_KEYS = (
    "targets",
    "conditional_targets",
    "only_inert",
    "aliases",
    "families",
    "evidence",
    "units_evidence",
    "tripwires",
    "paths",
    "domains",
    "trees",
    "partition",
    "crates",
    "units",
)
CONDITIONAL_TARGET_KEYS = ("name", "requires_unit")
EVIDENCE_KEYS = ("file", "kind")
RULE_KEYS = ("id", "kind", "paths", "lanes", "unavailable", "from", "fallback_paths", "if_target")
DOMAIN_KEYS = ("kind", "lanes", "exclude", "narrowable", "evidence", "mapping")
TREES_KEYS = ("root", "trees")
TREE_KEYS = ("lanes",)
PARTITION_KEYS = ("lanes", "root", "owners", "unmapped", "evidence")
OWNER_KEYS = ("paths", "lane")
CRATES_KEYS = ("root", "family", "evidence", "affected", "binding_lanes")
UNITS_KEYS = (
    "root",
    "backend",
    "frontend",
    "markdown",
    "backend_lane",
    "frontend_lane",
    "all_backend",
    "contract",
    "extra_backend",
    "workspace_evidence",
    "workspace_own_files",
    "graph",
    "detached",
)
EVIDENCE_KINDS = (
    "units",
    "names",
    "crates",
    "lane_map",
    "linked",
    "globs",
    "languages",
    "files",
    "reached",
    "crates_affected",
    # Hoglint's format 2 `watched` answer, read as it is written rather than in a lane fact envelope.
    "watched",
)


@dataclass(frozen=True)
class ConditionalTarget:
    name: str
    requires_unit: str


@dataclass(frozen=True)
class LaneEvidence:
    name: str
    file: str
    kind: str


@dataclass(frozen=True)
class Domain:
    """A named set of lanes. `kind` says how the set is built; see README.md, "Lanes"."""

    name: str
    kind: str
    lanes: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()
    narrowable: tuple[str, ...] = ()
    evidence: str | None = None
    mapping: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class LaneRule:
    id: str
    kind: str
    paths: GlobSet
    lanes: tuple[str, ...]
    # "widen" widens the whole change when a claimed lane cannot be named; "next" hands the file to the next rule.
    unavailable: str
    evidence: str | None
    fallback_paths: GlobSet | None
    if_target: str | None


@dataclass(frozen=True)
class Tree:
    name: str
    lanes: tuple[str, ...]


@dataclass(frozen=True)
class PartitionOwner:
    paths: GlobSet
    lane: str | None


@dataclass(frozen=True)
class Partition:
    lanes: tuple[str, ...]
    root: str
    owners: tuple[PartitionOwner, ...]
    unmapped: GlobSet
    evidence: str

    def owner(self, file: str) -> str | None:
        """The lane of the first owner whose paths match, or None when no owner, or an owner without a lane, does."""
        for owner in self.owners:
            if owner.paths.match(file):
                return owner.lane
        return None


@dataclass(frozen=True)
class Crates:
    root: str
    family: str
    evidence: str
    affected: str
    binding_lanes: tuple[str, ...]


@dataclass(frozen=True)
class Units:
    root: str
    backend: GlobSet
    frontend: GlobSet
    markdown: GlobSet
    backend_lane: str
    frontend_lane: str
    all_backend: str
    contract: tuple[str, ...]
    extra_backend: dict[str, tuple[str, ...]]
    workspace_evidence: str
    workspace_own_files: tuple[str, ...]
    graph: str
    detached: str


@dataclass(frozen=True)
class LaneModel:
    digest: str
    targets: tuple[str, ...]
    conditional_targets: tuple[ConditionalTarget, ...]
    only_inert: str
    aliases: dict[str, str]
    families: dict[str, str]
    evidence: dict[str, LaneEvidence]
    units_evidence: str
    tripwires: tuple[LaneRule, ...]
    rules: tuple[LaneRule, ...]
    domains: dict[str, Domain]
    trees_root: str
    trees: dict[str, Tree]
    partition: Partition
    crates: Crates
    units: Units

    def canonical(self, file: str) -> str:
        for prefix, replacement in self.aliases.items():
            if file.startswith(prefix):
                return replacement + file[len(prefix) :]
        return file

    def conditional(self, name: str) -> ConditionalTarget | None:
        for target in self.conditional_targets:
            if target.name == name:
                return target
        return None

    def family_of(self, ref: str) -> str | None:
        """The family prefix a ref belongs to, longest first, or None for a ref outside every family."""
        for prefix in sorted(self.families, key=len, reverse=True):
            if ref.startswith(prefix):
                return prefix
        return None


class LaneModelReader:
    """Reads the [lanes] table of a policy file and refuses a model the engine could not apply.

    Like ConfigReader, it refuses a key it does not know, a value of the wrong type, and a path or glob that is no
    relative path inside the repo: a misspelled key would read as absent, and a glob that leaves the repo matches
    no changed file, so either one could drop a claim.
    """

    def __init__(self, path: Path) -> None:
        self.path = path

    def read(self) -> LaneModel:
        try:
            data = tomllib.loads(self.path.read_bytes().decode())
        except (OSError, tomllib.TOMLDecodeError, UnicodeDecodeError) as error:
            raise ConfigError(f"cannot read {self.path}: {error}") from error
        return self._from(data)

    def declares_lanes(self, model: bool) -> bool:
        """Whether the file has a [lanes] table at all. An unreadable file counts as declaring one, so the read that
        follows reports why."""
        try:
            raw = self.path.read_bytes()
            data = json.loads(raw) if model else tomllib.loads(raw.decode())
        except (OSError, ValueError, UnicodeDecodeError, RecursionError):
            return True
        return not isinstance(data, dict) or "lanes" in data

    def read_model(self) -> LaneModel:
        """Reads the [lanes] table a built model carries over from the policy file. The digest is the same either way,
        since both are the normalized table."""
        try:
            data = json.loads(self.path.read_bytes())
        except (OSError, ValueError, UnicodeDecodeError, RecursionError) as error:
            raise ConfigError(f"cannot read {self.path}: {error}") from error
        if not isinstance(data, dict):
            raise ConfigError(f"{self.path} is not a JSON object")
        return self._from(data)

    def _from(self, data: dict[str, Any]) -> LaneModel:
        lanes = data.get("lanes")
        if not isinstance(lanes, dict):
            raise ConfigError(f"{self.path} has no [lanes] table")
        normalized = json.dumps(lanes, sort_keys=True).encode()
        model = self._build(lanes, "sha256:" + hashlib.sha256(normalized).hexdigest())
        LaneModelChecker(model).check()
        return model

    def _keys(self, table: dict[str, Any], known: tuple[str, ...], where: str) -> None:
        unknown = sorted(set(table) - set(known))
        if unknown:
            raise ConfigError(f"{where} has unknown keys {', '.join(unknown)}")

    def _strings(self, table: dict[str, Any], key: str, where: str) -> tuple[str, ...]:
        value = table.get(key, [])
        if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
            raise ConfigError(f"{where} {key} must be a list of strings")
        return tuple(value)

    def _globs(self, table: dict[str, Any], key: str, where: str) -> tuple[str, ...]:
        """A list of path globs, each of which, less a leading `!`, must be spelled as git spells a repo path."""
        patterns = self._strings(table, key, where)
        for pattern in patterns:
            if not is_repo_path(pattern.removeprefix("!")):
                raise ConfigError(f"{where} {key} names {pattern!r}, which is no relative path inside the repo")
        return patterns

    def _string(self, table: dict[str, Any], key: str, where: str) -> str:
        value = table.get(key)
        if not isinstance(value, str):
            raise ConfigError(f"{where} needs {key} as a string")
        return value

    def _optional_string(self, table: dict[str, Any], key: str, where: str, default: str | None = None) -> str | None:
        value = table.get(key, default)
        if value is not None and not isinstance(value, str):
            raise ConfigError(f"{where} {key} must be a string")
        return value

    def _root(self, table: dict[str, Any], where: str) -> str:
        root = self._string(table, "root", where)
        if not is_repo_path(root):
            raise ConfigError(f"{where} root {root!r} is no relative path inside the repo")
        return root

    def _table(self, data: dict[str, Any], key: str, where: str) -> dict[str, Any]:
        value = data.get(key, {})
        if not isinstance(value, dict):
            raise ConfigError(f"{where} must be a table")
        return value

    def _rows(self, data: dict[str, Any], key: str, where: str) -> list[dict[str, Any]]:
        rows = data.get(key, [])
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise ConfigError(f"{where} must be an array of tables")
        return rows

    def _string_map(self, data: dict[str, Any], key: str, where: str) -> dict[str, str]:
        table = self._table(data, key, where)
        if not all(isinstance(value, str) for value in table.values()):
            raise ConfigError(f"{where} must map names to strings")
        return dict(table)

    def _aliases(self, data: dict[str, Any]) -> dict[str, str]:
        aliases = self._string_map(data, "aliases", "[lanes.aliases]")
        for prefix, replacement in aliases.items():
            for path in (prefix, replacement):
                if not path.endswith("/") or not is_repo_path(path.removesuffix("/")):
                    raise ConfigError(f"[lanes.aliases] names {path!r}, which is no directory prefix inside the repo")
        return aliases

    def _build(self, data: dict[str, Any], digest: str) -> LaneModel:
        self._keys(data, LANES_KEYS, "[lanes]")
        conditional = []
        for entry in self._rows(data, "conditional_targets", "[[lanes.conditional_targets]]"):
            self._keys(entry, CONDITIONAL_TARGET_KEYS, "a conditional target")
            conditional.append(
                ConditionalTarget(
                    name=self._string(entry, "name", "a conditional target"),
                    requires_unit=self._string(entry, "requires_unit", "a conditional target"),
                )
            )
        evidence = {
            name: self._evidence(name, table)
            for name, table in self._table(data, "evidence", "[lanes.evidence]").items()
        }
        trees_table = self._table(data, "trees", "[lanes.trees]")
        self._keys(trees_table, TREES_KEYS, "[lanes.trees]")
        return LaneModel(
            digest=digest,
            targets=self._strings(data, "targets", "[lanes]"),
            conditional_targets=tuple(conditional),
            only_inert=self._string(data, "only_inert", "[lanes]"),
            aliases=self._aliases(data),
            families=self._string_map(data, "families", "[lanes.families]"),
            evidence=evidence,
            units_evidence=self._string(data, "units_evidence", "[lanes]"),
            tripwires=tuple(
                self._rule(entry, f"tripwires[{index}]")
                for index, entry in enumerate(self._rows(data, "tripwires", "[[lanes.tripwires]]"))
            ),
            rules=tuple(
                self._rule(entry, f"paths[{index}]")
                for index, entry in enumerate(self._rows(data, "paths", "[[lanes.paths]]"))
            ),
            domains={
                name: self._domain(name, table)
                for name, table in self._table(data, "domains", "[lanes.domains]").items()
            },
            trees_root=self._root(trees_table, "[lanes.trees]"),
            trees={
                name: self._tree(name, table)
                for name, table in self._table(trees_table, "trees", "[lanes.trees.trees]").items()
            },
            partition=self._partition(self._table(data, "partition", "[lanes.partition]")),
            crates=self._crates(self._table(data, "crates", "[lanes.crates]")),
            units=self._units(self._table(data, "units", "[lanes.units]")),
        )

    def _evidence(self, name: str, table: Any) -> LaneEvidence:
        where = f"lane evidence {name!r}"
        if not isinstance(table, dict):
            raise ConfigError(f"{where} must be a table")
        self._keys(table, EVIDENCE_KEYS, where)
        return LaneEvidence(name=name, file=self._string(table, "file", where), kind=self._string(table, "kind", where))

    def _tree(self, name: str, table: Any) -> Tree:
        where = f"tree {name!r}"
        if not isinstance(table, dict):
            raise ConfigError(f"{where} must be a table")
        self._keys(table, TREE_KEYS, where)
        return Tree(name=name, lanes=self._strings(table, "lanes", where))

    def _rule(self, table: dict[str, Any], where: str) -> LaneRule:
        self._keys(table, RULE_KEYS, where)
        fallback = table.get("fallback_paths")
        return LaneRule(
            id=self._optional_string(table, "id", where, default=where),
            kind=self._optional_string(table, "kind", where, default="claim"),
            paths=GlobSet(self._globs(table, "paths", where)),
            lanes=self._strings(table, "lanes", where),
            unavailable=self._optional_string(table, "unavailable", where, default="widen"),
            evidence=self._optional_string(table, "from", where),
            fallback_paths=None if fallback is None else GlobSet(self._globs(table, "fallback_paths", where)),
            if_target=self._optional_string(table, "if_target", where),
        )

    def _domain(self, name: str, table: Any) -> Domain:
        where = f"domain {name!r}"
        if not isinstance(table, dict):
            raise ConfigError(f"{where} must be a table")
        self._keys(table, DOMAIN_KEYS, where)
        return Domain(
            name=name,
            kind=self._optional_string(table, "kind", where, default="lanes"),
            lanes=self._strings(table, "lanes", where),
            exclude=self._strings(table, "exclude", where),
            narrowable=self._strings(table, "narrowable", where),
            evidence=self._optional_string(table, "evidence", where),
            mapping=self._string_map(table, "mapping", f"{where} mapping"),
        )

    def _partition(self, table: dict[str, Any]) -> Partition:
        where = "[lanes.partition]"
        self._keys(table, PARTITION_KEYS, where)
        owners = []
        for index, entry in enumerate(self._rows(table, "owners", f"{where} owners")):
            owner_where = f"{where} owners[{index}]"
            self._keys(entry, OWNER_KEYS, owner_where)
            owners.append(
                PartitionOwner(
                    paths=GlobSet(self._globs(entry, "paths", owner_where)),
                    lane=self._optional_string(entry, "lane", owner_where),
                )
            )
        return Partition(
            lanes=self._strings(table, "lanes", where),
            root=self._root(table, where),
            owners=tuple(owners),
            unmapped=GlobSet(self._globs(table, "unmapped", where)),
            evidence=self._string(table, "evidence", where),
        )

    def _crates(self, table: dict[str, Any]) -> Crates:
        where = "[lanes.crates]"
        self._keys(table, CRATES_KEYS, where)
        return Crates(
            root=self._root(table, where),
            family=self._string(table, "family", where),
            evidence=self._string(table, "evidence", where),
            affected=self._string(table, "affected", where),
            binding_lanes=self._strings(table, "binding_lanes", where),
        )

    def _units(self, table: dict[str, Any]) -> Units:
        where = "[lanes.units]"
        self._keys(table, UNITS_KEYS, where)
        extra = self._table(table, "extra_backend", f"{where} extra_backend")
        return Units(
            root=self._root(table, where),
            backend=GlobSet(self._globs(table, "backend", where)),
            frontend=GlobSet(self._globs(table, "frontend", where)),
            markdown=GlobSet(self._globs(table, "markdown", where)),
            backend_lane=self._string(table, "backend_lane", where),
            frontend_lane=self._string(table, "frontend_lane", where),
            all_backend=self._string(table, "all_backend", where),
            contract=self._strings(table, "contract", where),
            extra_backend={unit: self._strings(extra, unit, f"{where} extra_backend") for unit in extra},
            workspace_evidence=self._string(table, "workspace_evidence", where),
            workspace_own_files=self._globs(table, "workspace_own_files", where),
            graph=self._string(table, "graph", where),
            detached=self._string(table, "detached", where),
        )


class LaneModelChecker:
    """Refuses names the engine would have to guess at: an undefined target, domain or evidence."""

    def __init__(self, model: LaneModel) -> None:
        self.model = model

    def check(self) -> None:
        self._check_evidence()
        for family, evidence in self.model.families.items():
            self._check_evidence_name(evidence, f"family {family!r}")
        for rule in self.model.tripwires:
            if rule.kind not in TRIPWIRE_KINDS:
                raise ConfigError(f"tripwire {rule.id!r} has kind {rule.kind!r}; a tripwire claims or passes")
            self._check_rule(rule)
        for rule in self.model.rules:
            self._check_rule(rule)
        for domain in self.model.domains.values():
            self._check_domain(domain)
        for tree in self.model.trees.values():
            self._check_refs(tree.lanes, f"tree {tree.name!r}")
        self._check_refs(self.model.crates.binding_lanes, "[lanes.crates] binding_lanes")
        for name in (self.model.crates.evidence, self.model.crates.affected, self.model.partition.evidence):
            self._check_evidence_name(name, "[lanes.crates] or [lanes.partition]")
        units = self.model.units
        for name in (units.workspace_evidence, units.graph, units.detached, self.model.units_evidence):
            self._check_evidence_name(name, "[lanes.units]")
        if self.model.evidence[units.graph].kind != "watched":
            raise ConfigError(f"[lanes.units] graph reads {units.graph!r}, which is not of kind 'watched'")
        self._check_refs((units.all_backend,), "[lanes.units] all_backend")
        for lanes in units.extra_backend.values():
            self._check_refs(lanes, "[lanes.units] extra_backend")
        self._check_unit_lane(units.backend_lane, "[lanes.units] backend_lane")
        self._check_unit_lane(units.frontend_lane, "[lanes.units] frontend_lane")
        self._check_partition()
        crates = self.model.crates
        if self.model.families.get(crates.family) != crates.evidence:
            raise ConfigError(
                f"[lanes.crates] family {crates.family!r} is no family in [lanes.families] that reads {crates.evidence!r}"
            )
        if self.model.only_inert not in self.model.targets:
            raise ConfigError(f"[lanes] only_inert {self.model.only_inert!r} is no target")
        self._check_domain_cycles()

    def _check_evidence(self) -> None:
        for evidence in self.model.evidence.values():
            if evidence.kind not in EVIDENCE_KINDS:
                raise ConfigError(f"lane evidence {evidence.name!r} has unknown kind {evidence.kind!r}")
            if evidence.file in ("", ".", "..") or "/" in evidence.file or "\\" in evidence.file:
                raise ConfigError(f"lane evidence {evidence.name!r} file {evidence.file!r} is not a plain file name")

    def _check_evidence_name(self, name: str | None, where: str) -> None:
        if name is not None and name not in self.model.evidence:
            raise ConfigError(f"{where} reads evidence {name!r}, which [lanes.evidence] does not define")

    def _check_rule(self, rule: LaneRule) -> None:
        if rule.kind not in RULE_KINDS:
            raise ConfigError(f"rule {rule.id!r} has unknown kind {rule.kind!r}")
        if not rule.paths:
            raise ConfigError(f"rule {rule.id!r} names no paths")
        if rule.unavailable not in ("widen", "next"):
            raise ConfigError(f"rule {rule.id!r} unavailable must be widen or next")
        if rule.kind == "claim" and not rule.lanes:
            raise ConfigError(f"rule {rule.id!r} claims no lanes")
        if rule.kind == "linked" and rule.fallback_paths is None:
            raise ConfigError(f"rule {rule.id!r} reads evidence and needs fallback_paths for when it is unknown")
        self._check_evidence_name(rule.evidence, f"rule {rule.id!r}")
        if rule.if_target is not None and self.model.conditional(rule.if_target) is None:
            raise ConfigError(f"rule {rule.id!r} if_target {rule.if_target!r} is no conditional target")
        self._check_refs(rule.lanes, f"rule {rule.id!r}")

    def _check_domain(self, domain: Domain) -> None:
        where = f"domain {domain.name!r}"
        if domain.kind not in DOMAIN_KINDS:
            raise ConfigError(f"{where} has unknown kind {domain.kind!r}")
        self._check_refs(domain.lanes, where)
        self._check_refs(domain.exclude, where)
        self._check_refs(domain.narrowable, where)
        self._check_refs(tuple(domain.mapping.values()), where)
        if domain.kind in ("narrow", "languages"):
            if domain.evidence is None:
                raise ConfigError(f"{where} needs evidence")
            self._check_evidence_name(domain.evidence, where)

    def _check_refs(self, refs: tuple[str, ...], where: str) -> None:
        model = self.model
        for ref in refs:
            if ref.startswith(DOMAIN_PREFIX):
                if ref[len(DOMAIN_PREFIX) :] not in model.domains:
                    raise ConfigError(f"{where} names undefined domain {ref!r}")
                continue
            if SEGMENT_TEMPLATE.search(ref) or UNIT_TEMPLATE in ref:
                continue
            if ref in model.targets or model.conditional(ref) is not None:
                continue
            if model.family_of(ref) is not None:
                continue
            raise ConfigError(f"{where} names undefined target {ref!r}")

    def _check_unit_lane(self, lane: str, where: str) -> None:
        """A unit's lane must be a member of a family over the units. Any other lane is one the universe leaves out,
        so a change that claims every lane would not overlap it."""
        family = lane.removesuffix(UNIT_TEMPLATE)
        if family == lane or UNIT_TEMPLATE in family or self.model.families.get(family) != self.model.units_evidence:
            raise ConfigError(
                f"{where} {lane!r} is not a family prefix followed by {UNIT_TEMPLATE}, for a family that reads "
                f"{self.model.units_evidence!r}"
            )

    def _check_partition(self) -> None:
        """The partition claims its lanes and owner lanes as written, so each must be a target the universe holds."""
        partition = self.model.partition
        for lane in partition.lanes:
            if lane not in self.model.targets:
                raise ConfigError(f"[lanes.partition] lanes names {lane!r}, which is no target")
        for owner in partition.owners:
            if owner.lane is not None and owner.lane not in partition.lanes:
                raise ConfigError(f"[lanes.partition] owner lane {owner.lane!r} is outside the partition lanes")

    def _check_domain_cycles(self) -> None:
        # A domain checked once has no cycle below it. Walking it again for each domain that names it takes
        # exponential time when domains share the ones they name.
        finished: set[str] = set()

        def visit(name: str, path: tuple[str, ...]) -> None:
            if name in path:
                raise ConfigError(f"domains form a cycle: {' -> '.join((*path, name))}")
            if name in finished:
                return
            domain = self.model.domains[name]
            refs = (*domain.lanes, *domain.exclude, *domain.narrowable, *domain.mapping.values())
            for ref in refs:
                if ref.startswith(DOMAIN_PREFIX):
                    visit(ref[len(DOMAIN_PREFIX) :], (*path, name))
            finished.add(name)

        for name in self.model.domains:
            visit(name, ())
