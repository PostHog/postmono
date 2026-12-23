import json
from collections.abc import Iterable
from dataclasses import dataclass, replace
from pathlib import PurePosixPath
from typing import Any

from postmono.config import (
    KINDS,
    NARROWABLE_KINDS,
    UNITS_GROUP,
    Config,
    ConfigError,
    DeferRow,
    RowContext,
    Stage,
    Suite,
)
from postmono.globs import GlobSet
from postmono.inputs import ChangeSet, EvidenceSet, Facts, InputError, Inventory, SelectorEvidence

PLAN_FORMAT = 1
REACHED_KINDS = ("changed", "input", "dependent", "transitive_dependent")


class Cause:
    """The codes of the plan's `diagnostics`, one per place that adds `uncertain` or `selector_full` or converts a
    kind. A reader can count and group widenings by code, where the witnesses only hold prose."""

    UNCLAIMED_FILE = "unclaimed_file"
    LINKS_UNKNOWN = "links_unknown"
    GRAPH_UNUSABLE = "graph_unusable"
    UNIT_NOT_IN_GRAPH = "unit_not_in_graph"
    DELETED_UNDER_UNIT = "deleted_under_unit"
    SHARED_WITHOUT_GRAPH = "shared_without_graph"
    SHARED_SELECTS_NOTHING = "shared_selects_nothing"
    REACH_UNKNOWN = "reach_unknown"
    REACH_UNKNOWN_TARGET = "reach_unknown_target"
    CASCADE_SELECTS_NOTHING = "cascade_selects_nothing"
    SELECTOR_UNTRUSTED = "selector_untrusted"
    SELECTOR_BLIND = "selector_blind"
    SELECTOR_FULL_RUN = "selector_full_run"
    # The codes whose source is a path: a changed file, or the path a link makes a change land at.
    FROM_A_PATH = (UNCLAIMED_FILE, DELETED_UNDER_UNIT, SHARED_SELECTS_NOTHING)


class Obligations:
    """What each target must run before any stage defers anything, with the files or reasons behind it."""

    def __init__(self, targets: list[str]) -> None:
        self.targets = targets
        self.all_targets = frozenset(targets)
        self.by_target: dict[str, dict[str, set[str]]] = {target: {} for target in targets}

    def add(self, target: str, kind: str, witnesses: list[str] | tuple[str, ...]) -> None:
        self.by_target[target].setdefault(kind, set()).update(witnesses)

    def add_all(self, kind: str, witnesses: list[str] | tuple[str, ...], skip: str | None = None) -> None:
        for target in self.targets:
            if target != skip:
                self.add(target, kind, witnesses)

    def kinds(self, target: str) -> set[str]:
        return set(self.by_target[target])

    def convert(self, target: str, kinds: tuple[str, ...], into: str, extra: tuple[str, ...] = ()) -> list[str]:
        """Moves the witnesses of each of `kinds` the target has to `into`, and returns the kinds it moved."""
        converted: list[str] = []
        for kind in kinds:
            witnesses = self.by_target[target].pop(kind, None)
            if witnesses is not None:
                self.add(target, into, [*witnesses, *extra])
                converted.append(kind)
        return converted

    def targets_by_witness(self) -> dict[str, set[str]]:
        """The targets each witness stands behind. A `selected` witness is a test file that the selector named, not a
        change, so it stands behind nothing."""
        index: dict[str, set[str]] = {}
        for target, entries in self.by_target.items():
            for kind, witnesses in entries.items():
                if kind == "selected":
                    continue
                for witness in witnesses:
                    index.setdefault(witness, set()).add(target)
        return index

    def named(self, targets: set[str]) -> str | list[str]:
        if targets and targets == self.all_targets:
            return "all"
        return sorted(targets)

    def listed(self, target: str) -> list[dict[str, Any]]:
        entries = self.by_target[target]
        return [{"kind": kind, "witness": sorted(entries[kind])} for kind in KINDS if kind in entries]


@dataclass(frozen=True, order=True)
class Widening:
    """What one diagnostics record is about. Records with the same `Widening` merge."""

    code: str
    source: str
    from_kind: str
    to_kind: str


class Diagnostics:
    """Records each place that widens the obligations, with the targets it widened. Records with the same code,
    source and kinds merge, so a cause that widens many targets one at a time is still one record."""

    def __init__(self) -> None:
        self.widened: dict[Widening, set[str]] = {}

    def record(self, code: str, source: str, targets: list[str], to_kind: str, from_kind: str = "") -> None:
        if not targets:
            return
        self.widened.setdefault(Widening(code, source, from_kind, to_kind), set()).update(targets)

    def listed(self, obligations: Obligations) -> list[dict[str, Any]]:
        records: list[dict[str, Any]] = []
        for widening, targets in sorted(self.widened.items()):
            record: dict[str, Any] = {
                "code": widening.code,
                "source": widening.source,
                "targets": obligations.named(targets),
            }
            if widening.from_kind:
                record["from_kind"] = widening.from_kind
            record["to_kind"] = widening.to_kind
            records.append(record)
        return records

    def by_path(self) -> dict[str, set[str]]:
        """The targets each path widened, from the records whose source is a changed path."""
        widened_by_path: dict[str, set[str]] = {}
        for widening, targets in self.widened.items():
            if widening.code in Cause.FROM_A_PATH:
                widened_by_path.setdefault(widening.source, set()).update(targets)
        return widened_by_path


class ObligationBuilder:
    """Builds the full plan's obligations from the diff, the policy and the evidence."""

    def __init__(self, config: Config, inventory: Inventory, changes: ChangeSet, evidence: EvidenceSet) -> None:
        self.config = config
        self.inventory = inventory
        self.changes = changes
        self.evidence = evidence
        self.suite_ids = [suite.id for suite in config.suites]
        self.unit_ids = frozenset(inventory.ids)
        self.obligations = Obligations([*inventory.ids, *self.suite_ids])
        self.diagnostics = Diagnostics()
        self.admitted: list[str] = []
        self.started = False
        self.unclaimed: list[str] = []
        # The changed paths each placed link path stands for.
        self.link_sources: dict[str, set[str]] = {}
        # The link paths at which each changed path counts as a change.
        self.links_of: dict[str, set[str]] = {}
        # How a changed file that is not admitted was placed: through a joining rule or a link.
        self.placed_by: dict[str, str] = {}
        self.shared_changed = False
        self.triggered: dict[str, list[str]] = {}
        # The changed files each unit reads through a `contract = true` [[inputs]] row, which count as its contract.
        self.contract_inputs: dict[str, list[str]] = {}
        self.importers_walked = False
        # The reach sources whose answer names the units whose build changed, so the plan walks their importers.
        self.walking_reach = {source.name: source.walk_importers for source in config.evidence_of_kind("reach")}
        self.unit_directories = frozenset(unit.directory for unit in inventory.units)
        self.unit_glob_set = GlobSet(config.unit_globs)

    def build(self) -> Obligations:
        self.admitted = [file for file in self.changes.files if self.config.admits(file)]
        self.started = any(self.config.starts(file) for file in self.changes.files)
        unit_files: dict[str, list[str]] = {}
        shared_files: list[str] = []
        for file in self.admitted:
            self._place(file, unit_files, shared_files, data_applies=True)
        self._join(unit_files, shared_files)
        self._links(unit_files, shared_files)
        self._place_contract_inputs(unit_files)
        for file in self.unclaimed:
            self._uncertain_all(Cause.UNCLAIMED_FILE, file, [file])
        tests_only = self._tests_only(unit_files, shared_files)
        for owner, files in sorted(unit_files.items()):
            self._unit_cascade(owner, files, bool(shared_files), tests_only)
        self._shared(shared_files)
        # A reach source can walk importers, which makes a deleted import target matter, so it runs first.
        self._reach()
        self._deleted()
        self._selected()
        self._cascade_selects_nothing()
        self._trust()
        return self.obligations

    def _in_a_deleted_unit(self, file: str) -> bool:
        """Whether the deepest directory above `file` that a unit glob matches is no unit any more, as when a change
        deleted a unit nested in another. Its files would otherwise fall to the outer unit."""
        directory = PurePosixPath(file).parent
        while str(directory) != ".":
            if self.unit_glob_set.match(str(directory)):
                return str(directory) not in self.unit_directories
            directory = directory.parent
        return False

    def _deleted_with_its_unit(self, file: str) -> bool:
        """Whether a policy of independent units lost the unit of this deleted file. Nothing names what read a whole
        unit, so the file widens every target, and it belongs to no unit: not to an outer unit it was nested in."""
        return self.config.independent and file in self.changes.deleted and self._in_a_deleted_unit(file)

    def owner(self, file: str) -> str | None:
        """The unit that owns a changed file, or None."""
        if self._deleted_with_its_unit(file):
            return None
        return self.inventory.owner_of(file)

    def models_changed(self) -> bool:
        """Whether any changed file of the diff, admitted or not, is a model file that `[units] models` names."""
        return any(self._is_model_file(file) for file in self.changes.files)

    def _outside_unit_files(self) -> list[str]:
        """The changed files, admitted or not, that belong to no unit and match neither `[units] data` nor
        `[units] tests_beside`. Such a file can reach any target by a path no evidence names."""
        outside: list[str] = []
        for file in self.changes.files:
            if self.owner(file) is not None:
                continue
            if self.config.data.match(file) or self.config.tests_beside.match(file):
                continue
            outside.append(file)
        return outside

    def outside_units_changed(self) -> bool:
        return bool(self._outside_unit_files())

    def _answered_by(self, name: str | None, file: str) -> bool:
        """Whether the selector `name` followed the imports of the file: its `covers` names the file, and it answered
        `ok`, sees cascades and requests no full run. A deleted file has no imports left to follow."""
        if name is None or file in self.changes.deleted:
            return False
        source = next(source for source in self.config.evidence if source.name == name)
        if not source.covers.match(file):
            return False
        selector = self.evidence.selectors[name]
        return selector.present and selector.status == "ok" and selector.sees_cascades and not selector.full_run

    def groups_with_unselected_outside_files(self) -> frozenset[str]:
        """The groups whose own selector does not answer for every changed file outside the units. Only the selector a
        group takes its subset from counts: the group runs that subset, not another selector's."""
        outside = self._outside_unit_files()
        readers = [(UNITS_GROUP, self.config.units_subset_from)]
        readers += [(suite.id, suite.subset_from) for suite in self.config.suites]
        return frozenset(group for group, name in readers if not all(self._answered_by(name, file) for file in outside))

    def _source_name(self, kind: str) -> str:
        """The name of the policy's evidence source of a kind it has at most one of, or the kind without one."""
        sources = self.config.evidence_of_kind(kind)
        return sources[0].name if sources else kind

    def _widen(
        self, code: str, source: str, targets: list[str], kind: str, witnesses: list[str] | tuple[str, ...]
    ) -> None:
        """Adds `kind` to each of `targets` and records why, so no widening can go without its record."""
        for target in targets:
            self.obligations.add(target, kind, witnesses)
        self.diagnostics.record(code, source, targets, kind)

    def _uncertain_all(self, code: str, source: str, witnesses: list[str]) -> None:
        self._widen(code, source, self.obligations.targets, "uncertain", witnesses)

    def _convert(
        self, target: str, kinds: tuple[str, ...], into: str, witnesses: tuple[str, ...], code: str, source: str
    ) -> None:
        for kind in self.obligations.convert(target, kinds, into, witnesses):
            self.diagnostics.record(code, source, [target], into, from_kind=kind)

    def _is_model_file(self, file: str) -> bool:
        if not self.config.models.match(file):
            return False
        return not (self.config.data.match(file) or self.config.tests_beside.match(file))

    def _place(self, file: str, unit_files: dict[str, list[str]], shared_files: list[str], data_applies: bool) -> None:
        claimed = self._claim_by_rules(file)
        if self._deleted_with_its_unit(file):
            witness = f"{file} is deleted with its unit, and nothing names what read that unit"
            self._uncertain_all(Cause.DELETED_UNDER_UNIT, file, [witness])
            return
        owner = self.owner(file)
        if owner is not None:
            claimed = True
            self.obligations.add(owner, "changed", [file])
            if not (data_applies and self.config.data.match(file)):
                unit_files.setdefault(owner, []).append(file)
        elif self.config.shared.match(file):
            claimed = True
            shared_files.append(file)
        if not claimed:
            self.unclaimed.append(file)

    def _join(self, unit_files: dict[str, list[str]], shared_files: list[str]) -> None:
        """Places each changed `[admit] joins` file like an admitted one, once another file started
        the plan.

        A `[shared]` change in the diff does not stop the placement. If it did, a diff that adds a `[shared]` file to
        a joining file would run less than the same diff without it.
        """
        if not self.started:
            return
        admitted = set(self.admitted)
        for file in self.changes.files:
            if file in admitted:
                continue
            if self.config.joins.match(file):
                self.placed_by[file] = "joins"
                self._place(file, unit_files, shared_files, data_applies=True)

    def _links(self, unit_files: dict[str, list[str]], shared_files: list[str]) -> None:
        """Places each changed path that a tracked link runs through as a change at the link's own path.

        Any changed path counts, an unadmitted one included: the link can run or read it from where the link
        sits. The linked path does not start the plan by itself.
        """
        links = self.evidence.links
        if links is None:
            return
        if not links.present:
            self._uncertain_all(
                Cause.LINKS_UNKNOWN, self._source_name("links"), [f"links evidence is unknown: {links.reason}"]
            )
            return
        graph = self.evidence.graph
        for change in links.linked_changes(self.changes.files):
            self.placed_by.setdefault(change.changed, "link")
            self.links_of.setdefault(change.changed, set()).add(change.path)
            owner = self.inventory.owner_of(change.path)
            outside_contract = owner in graph.isolated and change.path not in graph.watched.get(owner, ())
            # Only a usable graph can say a link stays outside an isolated unit's contract.
            if owner is not None and graph.usable() and outside_contract:
                # An isolated unit's contract is its watched set. The planner this policy replaced lets a link outside
                # that set run the unit and no more. A watched link is a contract change, which the placement below
                # gives it. The policy's own rules still claim the link's path, so a reader that a row names, such as
                # one that builds the path in, is not left out.
                # A rule can place the path as a reader's file, so the test cascade judges it by the paths it stands for.
                self.link_sources.setdefault(change.path, set()).add(change.changed)
                self._claim_by_rules(change.path)
                self.obligations.add(owner, "changed", [change.path])
                continue
            # `data` keeps a file from cascading because only its unit and the [[inputs]] readers read it. That does
            # not hold for the target of a link, which the planner this policy replaced cascades like code.
            self._place(change.path, unit_files, shared_files, data_applies=False)
            self.link_sources.setdefault(change.path, set()).add(change.changed)

    def _claim_by_rules(self, file: str) -> bool:
        claimed = False
        if self.config.run_all.match(file):
            claimed = True
            self.obligations.add_all("run_all", [file])
        for rule in self.config.inputs:
            if not rule.paths.match(file):
                continue
            claimed = True
            for unit in rule.units:
                if unit not in self.unit_ids:
                    raise ConfigError(f"[[inputs]] names {unit!r}, which is no unit directory")
                self.obligations.add(unit, "input", [file])
                if rule.contract:
                    self.contract_inputs.setdefault(unit, []).append(file)
        for source in self.config.evidence_of_kind("reach"):
            if source.triggers.match(file):
                claimed = True
                self.triggered.setdefault(source.name, []).append(file)
        return claimed

    def _place_contract_inputs(self, unit_files: dict[str, list[str]]) -> None:
        """Places each changed file of a `contract = true` [[inputs]] row as a file of each unit that reads it.

        The reader builds the file into what its importers use, as code that embeds it at compile time does, so a
        change to it reaches the importers as a change to the reader's contract does. A file `[units] data` matches
        still cascades from its readers here: the row asks for it, and only its owner skips the cascade.
        """
        for unit, files in sorted(self.contract_inputs.items()):
            placed = unit_files.setdefault(unit, [])
            placed += [file for file in dict.fromkeys(files) if file not in placed]

    def _may_stand_beside_tests(self, unit_file: str) -> bool:
        # A `contract = true` row says its path is built into its readers, so a test-shaped name does not make it a test.
        if any(unit_file in files for files in self.contract_inputs.values()):
            return False
        if self.config.tests.match(unit_file):
            return True
        sources = self.link_sources.get(unit_file, {unit_file})
        return all(self.config.tests_beside.match(source) for source in sources)

    def _tests_only(self, unit_files: dict[str, list[str]], shared_files: list[str]) -> bool:
        """Whether the test files of a non-isolated unit may cascade as tests, which a stage can defer.

        Every changed unit file must be a test file or match `[units] tests_beside`. A link's path is judged by the
        changed files it stands for, because the planner this policy replaced judges the diff's own files and never the
        link's path. A `[shared]` change is a direct edit, which that planner trusts the selector for without judging
        the rest of the diff. Without one, that planner trusts a product cascade only when the diff changed a product
        test, so at least one changed unit file must be a test file. Every other changed file of the diff must then
        also match `[units] data` or `[units] tests_beside`, admitted or not: that planner judges the whole diff, and a
        start-only file such as an owners file still makes it untrusted.
        """
        files = [file for owned in unit_files.values() for file in owned]
        if not all(self._may_stand_beside_tests(file) for file in files):
            return False
        if shared_files:
            return True
        if not any(self.config.tests.match(file) for file in files):
            return False
        for file in self.changes.files:
            if self.owner(file) is not None and self.config.tests.match(file):
                continue
            if self.config.data.match(file) or self.config.tests_beside.match(file):
                continue
            return False
        return True

    def _cascade_kind(self, file: str) -> str:
        return "model_cascade" if self.config.models.match(file) else "unit_cascade"

    def _unit_cascade(self, owner: str, files: list[str], shared_changed: bool, tests_only: bool) -> None:
        if self.config.independent:
            # The policy declares that no unit imports another, so the unit's `changed` is all its files ask for. No
            # graph is read and no importer is walked, so a deleted file widens nothing either (`_deleted`).
            return
        graph = self.evidence.graph
        if not graph.usable():
            self._uncertain_all(Cause.GRAPH_UNUSABLE, self._source_name("graph"), files)
            return
        code = [file for file in files if not self.config.tests.match(file)]
        importers = graph.importers({owner})
        if owner not in graph.watched and any(graph.covers.match(file) for file in files):
            # A unit the units table leaves out reads as non-isolated. When the producer missed an isolated unit, a
            # changed test file there cascades as a `test_cascade`, which a stage can defer, where its watched list
            # could make it a contract change for the suites too. So every target gets the doubt, as without a graph.
            # `watched` has an entry for every unit the table lists.
            witness = f"{owner} is not in the graph's units table, so nothing says whether it is isolated"
            self._uncertain_all(Cause.UNIT_NOT_IN_GRAPH, owner, [witness])
        if owner not in graph.isolated:
            self.importers_walked = True
            # A test file beside code of any other unit, isolated or not, or beside any file `_tests_only` does not
            # let stand beside tests, cascades like code.
            if tests_only:
                self.obligations.add_all("test_cascade", files, skip=owner)
            else:
                for file in files:
                    self.obligations.add_all(self._cascade_kind(file), [file], skip=owner)
            for importer in importers:
                self.obligations.add(importer, "dependent", files)
            return
        watched = graph.watched.get(owner, frozenset())
        # The watched set comes from the head tree, so it cannot name a deleted file. Every deleted file of the unit,
        # a test file included, counts as a contract change, which is what turbo-discover.js does for a product. A
        # watched test file counts too: turbo-discover.js counts any changed file in the watched set, tests included.
        contract_inputs = self.contract_inputs.get(owner, [])
        contract = [
            file
            for file in files
            if file in self.changes.deleted
            or file in watched
            or file in contract_inputs
            or (file in code and not graph.covers.match(file))
        ]
        for file in contract:
            for suite_id in self.suite_ids:
                self.obligations.add(suite_id, self._cascade_kind(file), [file])
        # With a [shared] file in the diff, the planner this policy replaced walks the importers of every unit whose
        # declared inputs changed, isolated or not. The walk here starts from any changed unit file, so for a file that
        # planner did not count as an input, such as a snapshot, it runs more. Skipping the walk for either kind of file
        # narrows the plan, and that narrowing needs its own decision.
        reached = files if shared_changed else contract
        if not reached:
            return
        self.importers_walked = True
        for importer, hops in importers.items():
            self.obligations.add(importer, "dependent" if hops == 1 else "transitive_dependent", reached)

    def _deleted(self) -> None:
        """Makes every unit `uncertain` when the plan walks importers and the diff deleted a file under a unit.

        The graph describes the head tree, where a deleted module has no importer edges left. A unit that imported
        only that module looks unaffected, yet its tests are the ones that fail on the missing import. This holds for
        a deleted file that `[admit]` leaves out, because admitted code can import it. So every deleted file under a
        unit directory counts, placed or not, the directory of a deleted unit included. A plan that walks no importers
        asks nothing of them, so a deletion widens nothing there. Only the unit importers are unknown, so the suites
        keep the obligations the change gives them.
        """
        graph = self.evidence.graph
        if not (self.importers_walked and graph.usable()):
            return
        under_unit = GlobSet([f"{pattern}/**" for pattern in self.config.unit_globs])
        deleted = sorted(
            file for file in self.changes.deleted if under_unit.match(file) and graph.can_be_imported(file)
        )
        if not deleted:
            return
        for file in deleted:
            witness = f"{file} is deleted, so no import edge names its importers"
            self._widen(Cause.DELETED_UNDER_UNIT, file, self.inventory.ids, "uncertain", [witness])

    def _empty_selection_expected(self, suite: Suite, selector: SelectorEvidence) -> bool:
        """Whether the suite's `empty_ok` files explain an empty selection for the whole diff.

        The selector follows imports out of an `empty_ok` file to find the tests that reach it. A deleted file has no
        imports left to follow, and a selector blind to cascades followed none. Every other changed file, admitted or
        not, must belong to a unit or match `empty_ok_beside` without being admitted: any other file can need a test
        that the empty answer left out. A start-only file is not enough either: one such as owners.yaml still makes
        the planner this policy replaced fall back to its full run.
        """
        if not selector.sees_cascades:
            return False
        for file in self.changes.files:
            if suite.empty_ok.match(file):
                if file in self.changes.deleted:
                    return False
                continue
            if self.owner(file) is not None:
                continue
            if suite.empty_ok_beside.match(file) and not self.config.admits(file):
                continue
            return False
        return True

    def _shared(self, files: list[str]) -> None:
        if not files:
            return
        self.shared_changed = True
        # The planner this policy replaced walks the importers of every unit a [shared] diff reached, even when it
        # reached none, so a deleted file widens that walk too (`_deleted`).
        self.importers_walked = True
        for unit in self.inventory.ids:
            self.obligations.add(unit, "outside_selector", files)
        graph = self.evidence.graph
        if not graph.usable():
            # The planner this policy replaced narrows a [shared] diff's units to the ones its import graph reaches, and
            # keeps every unit when that graph is unavailable. So without a usable graph no unit may defer here either.
            witness = f"no usable graph names the units a [shared] change reaches: {graph.reason}"
            self._widen(
                Cause.SHARED_WITHOUT_GRAPH, self._source_name("graph"), self.inventory.ids, "uncertain", [witness]
            )
        for suite in self.config.suites:
            self.obligations.add(suite.id, "outside_selector", files)
            selector = self._selector(suite.subset_from)
            # A selector shared by several suites can select tests for another suite's variants only, which still
            # leaves this suite with an empty selection.
            if selector is None or not selector.trusted() or selector.files(suite.variants):
                continue
            if self._empty_selection_expected(suite, selector):
                continue
            # A shared change that selects no test means the selector had no rule for it. Its answer then says
            # nothing about the units either, so the doubt widens every target, not only the suite.
            for file in files:
                self._uncertain_all(Cause.SHARED_SELECTS_NOTHING, file, [f"{file} selects no test"])

    def _reach(self) -> None:
        for name, files in sorted(self.triggered.items()):
            reach = self.evidence.reach[name]
            if not (reach.present and reach.complete):
                self._uncertain_all(Cause.REACH_UNKNOWN, name, files)
                continue
            for target in sorted(reach.targets):
                if target in self.obligations.targets:
                    self.obligations.add(target, "reach", files)
                else:
                    self._uncertain_all(Cause.REACH_UNKNOWN_TARGET, name, [f"{name} names unknown target {target}"])
            if self.walking_reach.get(name):
                self._reach_importers(reach.targets, files)

    def _reach_importers(self, targets: Iterable[str], files: list[str]) -> None:
        """Reaches the importers of each unit a walking reach source names, as a contract change of that unit does.
        The source names the units whose build changed, so what imports them can change too."""
        units = set(targets) & self.unit_ids
        if not units:
            return
        graph = self.evidence.graph
        if not graph.usable():
            self._uncertain_all(Cause.GRAPH_UNUSABLE, self._source_name("graph"), files)
            return
        self.importers_walked = True
        for importer, hops in graph.importers(units).items():
            self.obligations.add(importer, "dependent" if hops == 1 else "transitive_dependent", files)

    def _selector(self, name: str | None) -> SelectorEvidence | None:
        if name is None:
            return None
        return self.evidence.selectors.get(name)

    def _selected(self) -> None:
        for suite in self.config.suites:
            selector = self._selector(suite.subset_from)
            if selector is None or not selector.trusted():
                continue
            files = selector.files(suite.variants)
            if files and self.obligations.kinds(suite.id) & set(NARROWABLE_KINDS):
                self.obligations.add(suite.id, "selected", files)
        selector = self._selector(self.config.units_subset_from)
        if selector is None or not selector.trusted():
            return
        for unit in sorted(selector.units & set(self.inventory.ids)):
            if self.obligations.kinds(unit) & set(NARROWABLE_KINDS):
                self.obligations.add(unit, "selected", [f"{self.config.units_subset_from} names {unit}"])

    def _cascade_selects_nothing(self) -> None:
        """Turns every `unit_cascade` into `uncertain` when a trusted selector selects no test in the `subset_needs`
        variants of a suite the cascade reaches.

        A stage that defers `unit_cascade` lets the selector's subset stand in for the cascade. An empty subset says
        nothing about the cascade: the selector can answer `ok` without having followed any import, for example when
        no changed file is one it reads. The planner this policy replaced falls back to its full run then.
        """
        for suite in self.config.suites:
            if "unit_cascade" not in self.obligations.kinds(suite.id):
                continue
            selector = self._selector(suite.subset_from)
            if selector is None or not selector.trusted() or selector.files(suite.subset_needs):
                continue
            reason = (
                f"{suite.subset_from} selects no {suite.id} test in {', '.join(suite.subset_needs)} for a unit cascade"
            )
            for target in self.obligations.targets:
                self._convert(
                    target, ("unit_cascade",), "uncertain", (reason,), Cause.CASCADE_SELECTS_NOTHING, suite.subset_from
                )

    def _trust(self) -> None:
        for suite in self.config.suites:
            self._trust_target(suite.id, suite.subset_from)
        for unit in self.inventory.ids:
            self._trust_target(unit, self.config.units_subset_from)

    def _trust_target(self, target: str, name: str | None) -> None:
        selector = self._selector(name)
        if name is None or selector is None:
            return
        if not selector.trusted():
            reason = f"selector {selector.status}: {selector.reason}".rstrip(": ")
            # The selector this policy replaced keeps a missing or failed selection full even after a full pass, so no
            # cascade may stay waivable here.
            kinds = ("selected", *NARROWABLE_KINDS)
            self._convert(target, kinds, "uncertain", (reason,), Cause.SELECTOR_UNTRUSTED, name)
            return
        if not selector.sees_cascades:
            kinds = ("test_cascade", "unit_cascade", "model_cascade")
            witnesses = ("selector is blind to cascades",)
            self._convert(target, kinds, "uncertain", witnesses, Cause.SELECTOR_BLIND, name)
        if selector.full_run:
            # A stage can defer `unit_cascade` so that the subset stands in for the cascade. A full-run request says the
            # subset cannot, so the target also gets `selector_full`, which only a row for that kind waives. The
            # `unit_cascade` stays, so a stage that keeps the cascade still runs it after a full pass.
            if "unit_cascade" in self.obligations.kinds(target):
                self._widen(Cause.SELECTOR_FULL_RUN, name, [target], "selector_full", selector.full_run)
            kinds = ("outside_selector", "test_cascade")
            self._convert(target, kinds, "selector_full", selector.full_run, Cause.SELECTOR_FULL_RUN, name)


class FileReport:
    """Says for each changed file how it got into the plan, which rules match it and which targets it stands behind.

    A link places a file even when nothing started, but then no obligation counts, so only a started plan reads the
    placements and the targets.
    """

    def __init__(self, builder: ObligationBuilder, started: bool) -> None:
        self.builder = builder
        self.config = builder.config
        self.started = started
        # Indexed once: scanning every target or record for every file is quadratic on a large diff.
        self.targets_by_witness = builder.obligations.targets_by_witness() if started else {}
        self.widened_by_path = builder.diagnostics.by_path()
        self.admissions = {file: self.admitted_by(file) for file in builder.changes.files}
        self.file_targets = {file: self.targets(file) for file in builder.changes.files}

    def admitted_by(self, file: str) -> str | None:
        """The `[admit]` key that let the changed file in, or how the plan placed it without one, or None."""
        if self.config.runtime.match(file):
            return "runtime"
        if self.config.admits(file):
            return "paths"
        if self.config.starts(file):
            return "start_only"
        if not self.started:
            return None
        return self.builder.placed_by.get(file)

    def targets(self, file: str) -> set[str]:
        if not self.started:
            return set()
        targets = set(self.widened_by_path.get(file, ()))
        for witness in (file, *self.builder.links_of.get(file, ())):
            targets |= self.targets_by_witness.get(witness, set())
        return targets

    def ignored(self) -> list[str]:
        """The changed files that play no part: not let in, not placed, and behind no target's obligation."""
        return [
            file for file in self.builder.changes.files if self.admissions[file] is None and not self.file_targets[file]
        ]

    def _matched_rules(self, file: str) -> list[str]:
        config = self.config
        rules: list[str] = []
        if config.run_all.match(file):
            rules.append("run_all")
        rules += [f"inputs:{rule.path}" for rule in config.inputs if rule.paths.match(file)]
        if config.shared.match(file):
            rules.append("shared")
        owner = self.builder.owner(file)
        if owner is not None:
            rules.append(f"unit:{owner}")
        named = (
            ("tests", config.tests),
            ("models", config.models),
            ("data", config.data),
            ("tests_beside", config.tests_beside),
            ("start_only", config.start_only),
            ("joins", config.joins),
        )
        rules += [name for name, globs in named if globs.match(file)]
        rules += [f"reach:{source.name}" for source in config.evidence_of_kind("reach") if source.triggers.match(file)]
        for suite in config.suites:
            if suite.empty_ok.match(file):
                rules.append(f"empty_ok:{suite.id}")
            if suite.empty_ok_beside.match(file):
                rules.append(f"empty_ok_beside:{suite.id}")
        rules += [f"link:{path}" for path in sorted(self.builder.links_of.get(file, ()))]
        return rules

    def listed(self) -> list[dict[str, Any]]:
        return [
            {
                "path": file,
                "admitted_by": self.admissions[file],
                "matched_rules": self._matched_rules(file),
                "targets": self.builder.obligations.named(self.file_targets[file]),
            }
            for file in self.builder.changes.files
        ]


class StageApplier:
    """Removes what the current stage defers, and records the row behind every removal."""

    def __init__(
        self,
        config: Config,
        stage: Stage,
        facts: Facts,
        evidence: EvidenceSet,
        context: RowContext,
    ) -> None:
        self.config = config
        self.stage = stage
        self.facts = facts
        self.evidence = evidence
        self.context = context
        self.used_rows: dict[str, DeferRow] = {}

    def unit(self, unit: str, obligations: Obligations) -> dict[str, Any]:
        entry = self._base(unit, obligations)
        # A skip holds on every stage, `everything` ones included: an operator skips a unit to stop running it.
        if unit in self.facts.skips and (self.stage.everything or obligations.kinds(unit)):
            return {**entry, "verdict": "skipped", "reason": self.facts.skips[unit]}
        if self.stage.everything:
            return {**entry, "verdict": "run", "decisions": [self._everything_decision()]}
        if not obligations.kinds(unit):
            return {"verdict": "unaffected"}
        kept, rows = self._split(UNITS_GROUP, unit, obligations.kinds(unit))
        decisions = sorted(row.id for row in rows)
        if not kept:
            return {**entry, "verdict": "deferred", "later": self._laters(rows), "decisions": decisions}
        return {**entry, "verdict": "run", "decisions": decisions}

    def suite(self, suite: Suite, obligations: Obligations) -> dict[str, Any]:
        entry = self._base(suite.id, obligations)
        full_variants = {variant: {"run": "full"} for variant in suite.variants}
        if suite.id in self.facts.skips and (self.stage.everything or obligations.kinds(suite.id)):
            return {**entry, "verdict": "skipped", "reason": self.facts.skips[suite.id]}
        if self.stage.everything:
            decisions = [self._everything_decision()]
            return {**entry, "verdict": "run", "full": True, "variants": full_variants, "decisions": decisions}
        if not obligations.kinds(suite.id):
            return {"verdict": "unaffected"}
        kept, rows = self._split(suite.id, suite.id, obligations.kinds(suite.id))
        decisions = sorted(row.id for row in rows)
        laters = self._laters(rows)
        if not kept:
            return {**entry, "verdict": "deferred", "later": laters, "decisions": decisions}
        if kept - {"selected"}:
            return {**entry, "verdict": "run", "full": True, "variants": full_variants, "decisions": decisions}
        subset = self.evidence.selectors[suite.subset_from].subset if suite.subset_from else {}
        variants: dict[str, Any] = {}
        for variant in suite.variants:
            files = list(subset.get(variant, ()))
            if files:
                variants[variant] = {"run": "subset", "files": files, "rest_later": laters}
            else:
                variants[variant] = {"run": "deferred", "later": laters}
        return {**entry, "verdict": "run", "full": False, "variants": variants, "decisions": decisions}

    def decisions(self) -> dict[str, Any]:
        listed: dict[str, Any] = {}
        for row_id, row in sorted(self.used_rows.items()):
            decision: dict[str, Any] = {"later": row.later, "why": row.why}
            if row.fact is not None:
                decision["fact"] = row.fact
            if row.unless_shared:
                decision["unless_shared"] = True
            if row.unless_triggered:
                decision["unless_triggered"] = list(row.unless_triggered)
            if row.unless_models:
                decision["unless_models"] = True
            if row.unless_outside_units:
                decision["unless_outside_units"] = row.unless_outside_units
            listed[row_id] = decision
        if self.stage.everything:
            listed[f"{self.stage.name}.everything"] = {"why": "the stage runs every unit and every variant"}
        return listed

    def _base(self, target: str, obligations: Obligations) -> dict[str, Any]:
        return {"obligations": obligations.listed(target)}

    def _everything_decision(self) -> str:
        return f"{self.stage.name}.everything"

    def _split(self, group: str, target: str, kinds: set[str]) -> tuple[set[str], list[DeferRow]]:
        context = replace(self.context, target_passed=target in self.facts.passed)
        kept: set[str] = set()
        rows: dict[str, DeferRow] = {}
        for kind in kinds:
            row = self.stage.row_removing(group, kind, context)
            if row is None:
                kept.add(kind)
                continue
            rows[row.id] = row
            self.used_rows[row.id] = row
        return kept, list(rows.values())

    def _laters(self, rows: list[DeferRow]) -> list[str]:
        return sorted({row.later for row in rows})


class Planner:
    def __init__(
        self, config: Config, inventory: Inventory, changes: ChangeSet, evidence: EvidenceSet, facts: Facts
    ) -> None:
        self.config = config
        self.inventory = inventory
        self.changes = changes
        self.evidence = evidence
        self.facts = facts

    @staticmethod
    def text(plan: dict[str, Any]) -> str:
        """plan.json as written: the same plan gives the same bytes."""
        return json.dumps(plan, indent=2, sort_keys=True) + "\n"

    def _bound_to_inventory(self, evidence: EvidenceSet) -> EvidenceSet:
        """Reads evidence that names a unit with no directory as unknown.

        The planner matches evidence to units by name, so a name that is no unit is dropped. A graph that names such a
        unit is the graph of another tree, or of a typo'd unit whose real edges are missing. A selector that names one
        could have meant a unit it left out. Either way the evidence cannot narrow the plan.
        """
        known = set(self.inventory.ids)
        graph = evidence.graph
        named = {*graph.watched, *graph.imports, *(unit for imported in graph.imports.values() for unit in imported)}
        unknown = sorted(named - known)
        if unknown and graph.usable():
            reason = f"the graph names {', '.join(unknown)}, which is no unit directory"
            graph = replace(graph, complete=False, reason=reason)
        selectors: dict[str, SelectorEvidence] = {}
        for name, selector in evidence.selectors.items():
            unknown = sorted(selector.units - known)
            if unknown and selector.trusted():
                reason = f"{name} names {', '.join(unknown)}, which is no unit directory"
                selector = replace(selector, status="failed", reason=reason, sees_cascades=False)
            selectors[name] = selector
        return replace(evidence, graph=graph, selectors=selectors)

    def _with_declared_imports(self, evidence: EvidenceSet) -> EvidenceSet:
        """Adds each [[imports]] edge to the graph's imports, for an importer the graph cannot see.

        The edges only add importers, so they can only add obligations. A row that names a unit with no directory is a
        policy bug, like an [[inputs]] row that does, so it writes no plan.
        """
        if not self.config.imports:
            return evidence
        known = set(self.inventory.ids)
        imports = {unit: set(imported) for unit, imported in evidence.graph.imports.items()}
        for rule in self.config.imports:
            unknown = sorted({rule.unit, *rule.imports} - known)
            if unknown:
                raise ConfigError(f"[[imports]] {rule.unit!r} names {', '.join(unknown)}, which is no unit directory")
            imports.setdefault(rule.unit, set()).update(rule.imports)
        merged = {unit: frozenset(imported) for unit, imported in imports.items()}
        return replace(evidence, graph=replace(evidence.graph, imports=merged))

    def plan(self) -> dict[str, Any]:
        self.evidence = self._with_declared_imports(self._bound_to_inventory(self.evidence))
        try:
            stage = self.config.stage(self.facts.stage)
        except ConfigError as error:
            raise InputError(f"facts name stage {self.facts.stage!r}, which the config does not define") from error
        unit_ids = set(self.inventory.ids)
        suite_ids = {suite.id for suite in self.config.suites}
        for target in self.facts.skips:
            if target not in unit_ids and target not in suite_ids:
                raise InputError(f"facts skip {target!r}, which is no unit or suite")
        builder = ObligationBuilder(self.config, self.inventory, self.changes, self.evidence)
        obligations = builder.build()
        started = stage.everything or builder.started
        file_report = FileReport(builder, started)
        context = RowContext(
            full_pass=self.facts.full_pass,
            target_passed=False,
            shared_changed=builder.shared_changed,
            triggered=frozenset(builder.triggered),
            models_changed=builder.models_changed(),
            outside_units_changed=builder.outside_units_changed(),
            unselected_outside_groups=builder.groups_with_unselected_outside_files(),
        )
        applier = StageApplier(self.config, stage, self.facts, self.evidence, context)
        targets: dict[str, Any] = {}
        for unit in self.inventory.ids:
            targets[unit] = applier.unit(unit, obligations) if started else {"verdict": "unaffected"}
        for suite in self.config.suites:
            targets[suite.id] = applier.suite(suite, obligations) if started else {"verdict": "unaffected"}
        # A link places a changed path even when nothing started, but then every target is unaffected.
        reached = [unit for unit in self.inventory.ids if started and obligations.kinds(unit) & set(REACHED_KINDS)]
        inputs = {"config": self.config.digest, "facts": self.facts.digest}
        if self.facts.head is not None:
            inputs["facts_head"] = self.facts.head
        return {
            "format": PLAN_FORMAT,
            "stage": stage.name,
            "stage_source": self.facts.stage_source,
            "full_pass": self.facts.full_pass,
            "inputs": inputs,
            "evidence": self._evidence_summary(builder),
            "admission": {"started": started, "uncertain": builder.unclaimed, "ignored": file_report.ignored()},
            # With nothing started no obligation counts, so nothing was widened either.
            "diagnostics": builder.diagnostics.listed(obligations) if started else [],
            "files": file_report.listed(),
            "reached": reached,
            # A name with no unit directory drops out: it can take no job away.
            "testless": [unit for unit in self.config.testless if unit in unit_ids],
            "targets": targets,
            "decisions": applier.decisions(),
        }

    def _evidence_summary(self, builder: ObligationBuilder) -> dict[str, Any]:
        graph = self.evidence.graph
        summary: dict[str, Any] = {}
        for source in self.config.evidence:
            if source.kind == "graph":
                summary[source.name] = {"present": graph.present, "complete": graph.complete, "reason": graph.reason}
            elif source.kind == "selector":
                selector = self.evidence.selectors[source.name]
                summary[source.name] = {
                    "present": selector.present,
                    "status": selector.status,
                    "reason": selector.reason,
                    "sees_cascades": selector.sees_cascades,
                    "full_run": list(selector.full_run),
                }
            elif source.kind == "links":
                links = self.evidence.links
                summary[source.name] = {"present": links.present, "reason": links.reason} if links else {}
            else:
                reach = self.evidence.reach[source.name]
                summary[source.name] = {
                    "triggered": source.name in builder.triggered,
                    "present": reach.present,
                    "complete": reach.complete,
                    "reason": reach.reason,
                }
        for source in self.config.evidence:
            digest = self.evidence.digests.get(source.file)
            if digest is not None:
                summary[source.name]["sha256"] = digest
        return summary
