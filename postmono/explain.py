from dataclasses import replace
from typing import Any

from postmono.config import KINDS, Config
from postmono.inputs import ChangeSet, EvidenceReader, FactsReader, Inventory
from postmono.lanes import segment_lane
from postmono.lanes_model import DOMAIN_PREFIX, SEGMENT_TEMPLATE, UNIT_TEMPLATE, Domain, LaneModel, LaneRule
from postmono.planner import Obligations, Planner

# How the walk over the lane rules goes on after a step that matched.
DECIDES = "decides"
GOES_ON = "goes_on"
MAY_GO_ON = "may_go_on"
# A step that widens the whole change while a fact is unknown, though the walk goes on past it otherwise: an add rule
# whose lane cannot be named, or a crate rule without the crate inventory.
MAY_WIDEN = "may_widen"
# The order in which a stage's outcomes are listed.
OUTCOMES = ("run", "run_subset", "deferred", "skipped")
# How many target names a line of `explain` Markdown lists before it counts the rest.
NAMES_SHOWN = 8


class NameStyle:
    """How a note spells the names in it: as the policy writes them and in full for JSON, or for Markdown in
    backticks, where a bare `*` or `<crate>` would render as emphasis or HTML, and bounded, so a list of a hundred
    units stays one readable line."""

    def __init__(self, markdown: bool) -> None:
        self.markdown = markdown

    def name(self, name: str) -> str:
        return f"`{name}`" if self.markdown else name

    def bounded(self, items: list[str]) -> str:
        """Joins items already spelled. Markdown shows the first NAMES_SHOWN and counts the rest; JSON shows all."""
        if not self.markdown or len(items) <= NAMES_SHOWN:
            return ", ".join(items)
        return f"{', '.join(items[:NAMES_SHOWN])} and {len(items) - NAMES_SHOWN} more"

    def names(self, names: list[str] | tuple[str, ...]) -> str:
        return self.bounded([self.name(name) for name in names])


class LaneRefs:
    """Spells out lane refs for one path, the way LaneEngine resolves them, without reading a lane fact.

    A `domain:` ref of kind `lanes` becomes the lanes it names. A ref whose lanes only a fact can name stays as
    written, and a note says what decides it. `needs_facts` says whether any ref depends on a fact to be named at
    all, so it may not be named. Evidence that only narrows named lanes, as a `narrow` domain's does, leaves the refs
    resolvable while it is unknown, so it shows in a note and not in `needs_facts`.
    """

    def __init__(self, model: LaneModel, path: str, style: NameStyle) -> None:
        self.model = model
        self.path = path
        self.style = style
        self.notes: list[str] = []
        self.needs_facts = False
        # The domains being spelled out, so a domain whose note names itself, such as a crate closure among the
        # binding lanes, stays a ref.
        self.open: set[str] = set()
        # Domains can share subdomains, so each one is spelled out once, as LaneEngine resolves it once per file. Its
        # notes and needs_facts were recorded the first time, so the lanes are all a later reference needs.
        self.spelled: dict[str, list[str]] = {}
        # Every domain the guard on `open` left as a ref, in order. An expansion that left a domain other than its own
        # as a ref is cut short, so it is not cached: spelled out later, after that domain closes, it differs.
        self.cut: list[str] = []

    def _note(self, text: str) -> None:
        if text not in self.notes:
            self.notes.append(text)

    def _member_note(self, lane: str) -> None:
        name = self.style.name
        conditional = self.model.conditional(lane)
        if conditional is not None:
            self._note(
                f"{name(lane)} is a lane only while {name('[units]')} finds the unit {name(conditional.requires_unit)}"
            )
            return
        if lane in self.model.targets:
            return
        wildcard = self.model.wildcard_family(lane)
        if wildcard is not None:
            fact = self.model.families[wildcard].evidence
            # The units are always listed, so only a family's fact can leave a wildcard unnamed.
            if fact is None:
                self._note(f"{name(lane)} is one lane per unit that {name('[units]')} finds")
                return
            self._note(f"{name(lane)} is one lane per name in the {name(fact)} fact")
            self.needs_facts = True
            return
        family = self.model.family_of(lane)
        if family is None:
            return
        fact = self.model.families[family].evidence
        member = name(lane[len(family) :])
        self.needs_facts = True
        if fact is None:
            self._note(f"{name(lane)} is a lane only while {name('[units]')} finds the unit {member}")
            return
        self._note(f"{name(lane)} is a lane only while the {name(fact)} fact names {member}")

    def binding_note(self) -> str:
        """What the binding crates among a crate closure add to it."""
        name, names = self.style.name, self.style.names
        crates = self.model.crates
        every = names(self.expand(crates.binding_lanes))
        consumers = ""
        if crates.consumers is not None:
            consumers = (
                f", plus what a change to each file the {name(crates.consumers)} fact lists for a crate among them "
                "claims (every lane while that fact is unknown)"
            )
        if not crates.binding_lanes:
            return consumers.removeprefix(", ") or "and nothing more"
        if not crates.binding_kinds:
            return f"plus {every} when a binding crate is among them{consumers}"
        kinds = "; ".join(f"{name(kind)}: {names(self.expand(refs))}" for kind, refs in crates.binding_kinds.items())
        return (
            f"plus, for each binding crate among them, the lanes of each kind it binds ({kinds}), or {every} when it "
            f"names no kind or a kind not listed{consumers}"
        )

    def _closure_note(self, domain: str) -> str:
        name = self.style.name
        crates = self.model.crates
        return (
            f"{name(domain)} is the crate closure: every crate the {name(crates.affected)} fact names, or every "
            f"{name(crates.family + '*')} lane while that fact is unknown, empty, names a crate the "
            f"{name(crates.evidence)} fact lacks, or leaves out a claimed crate, {self.binding_note()}; while the "
            f"{name(crates.evidence)} fact is unknown it cannot be named"
        )

    def _trees_note(self, domain: str) -> str:
        name, names = self.style.name, self.style.names
        root = self.model.trees_root + "/"
        trees = "; ".join(f"{name(tree.name)}: {names(self.expand(tree.lanes))}" for tree in self.model.trees.values())
        declared = f" ({trees})" if trees else ""
        consumers = self.model.trees_consumers
        if consumers is None:
            return (
                f"{name(domain)}: a file in one tree under {name(root)} claims that tree's lanes, and a file directly "
                f"in {name(root)} or outside it claims every tree's{declared}; a tree the policy does not name, or an "
                f"unknown {name(self.model.crates.evidence)} fact, cannot be named"
            )
        return (
            f"{name(domain)}: a file in one tree under {name(root)} claims that tree's lanes, and a file directly in "
            f"{name(root)} or outside it claims every tree's; a tree's lanes are those the policy declares{declared} "
            f"plus what a change to each file the {name(consumers)} fact lists for a path in the tree claims; a tree "
            f"with neither, or an unknown {name(consumers)} or {name(self.model.crates.evidence)} fact, cannot be named"
        )

    def _languages_note(self, domain: Domain, name_of_domain: str) -> str:
        name, names = self.style.name, self.style.names
        mapping = "; ".join(
            f"{name(language)}: {names(self.expand((ref,)))}" for language, ref in sorted(domain.mapping.items())
        )
        return (
            f"{name(name_of_domain)} is the one domain the {name(domain.evidence or '')} fact maps every language of "
            f"the file to ({mapping}); an unknown fact, a file without languages there, an unmapped language or two "
            "domains cannot be named"
        )

    def _covers(self, excluded: str, lane: str) -> bool:
        """Whether an excluded lane can take this one out. LaneEngine spells a family wildcard out to every member
        before it subtracts, so `svc:*` takes out `svc:api`."""
        family = self.model.wildcard_family(excluded)
        return excluded == lane or (family is not None and lane.startswith(family))

    def _kept(self, lane: str, excluded: list[str], name: str) -> bool:
        """Whether the domain keeps a lane after its exclusions. A target that only shares a family's prefix is no
        member of it, so a wildcard takes it out only while the family's fact happens to name it, which explain
        cannot read: it keeps the target and says so."""
        covering = [out for out in excluded if self._covers(out, lane)]
        if not covering:
            return True
        if lane in covering:
            return False
        if lane not in self.model.targets and self.model.conditional(lane) is None:
            return False
        family = self.model.wildcard_family(covering[0]) or ""
        style = self.style
        fact = self.model.families[family].evidence
        source = f"{style.name('[units]')} finds" if fact is None else f"the {style.name(fact)} fact names"
        self._note(
            f"{style.name(name)} leaves out {style.name(lane)} only while {source} {style.name(lane[len(family) :])}"
        )
        return True

    def _lanes_domain(self, domain: Domain, name: str) -> list[str]:
        lanes = self.expand(domain.lanes)
        excluded = self.expand(domain.exclude)
        unmatched = [out for out in excluded if not any(self._covers(out, lane) for lane in lanes)]
        if unmatched:
            self._note(f"{self.style.name(name)} leaves out {self.style.names(unmatched)}")
        return [lane for lane in lanes if self._kept(lane, excluded, name)]

    def _domain_lanes(self, domain: Domain, name: str) -> list[str]:
        if domain.kind == "lanes":
            return self._lanes_domain(domain, name)
        style = self.style
        if domain.kind == "narrow":
            # Unknown narrowing evidence keeps the lanes, so only refs that need a fact can fail to be named.
            lanes = self.expand(domain.lanes)
            narrowable = style.names(self.expand(domain.narrowable))
            self._note(
                f"{style.name(name)} drops each of {narrowable} that the {style.name(domain.evidence or '')} fact does "
                "not name; while that fact is unknown, or names a lane outside the universe, it drops none"
            )
            return lanes
        self.needs_facts = True
        if domain.kind == "widen":
            self._note(f"{style.name(name)} widens the change to every lane")
        elif domain.kind == "universe":
            less = f", less {style.names(self.expand(domain.exclude))}" if domain.exclude else ""
            self._note(
                f"{style.name(name)} is every lane of the universe{less}; while a family's fact is unknown it cannot "
                "be named"
            )
        elif domain.kind == "crate-closure":
            self._note(self._closure_note(name))
        elif domain.kind == "trees":
            self._note(self._trees_note(name))
        elif domain.kind == "languages":
            self._note(self._languages_note(domain, name))
        return [name]

    def _domain(self, domain: Domain) -> list[str]:
        name = DOMAIN_PREFIX + domain.name
        if name in self.spelled:
            return list(self.spelled[name])
        if name in self.open:
            self.cut.append(name)
            return [name]
        self.open.add(name)
        cuts_before = len(self.cut)
        lanes = self._domain_lanes(domain, name)
        self.open.discard(name)
        if all(cut == name for cut in self.cut[cuts_before:]):
            self.spelled[name] = lanes
        return list(lanes)

    def _ref(self, ref: str) -> list[str]:
        if ref.startswith(DOMAIN_PREFIX):
            return self._domain(self.model.domains[ref[len(DOMAIN_PREFIX) :]])
        if not SEGMENT_TEMPLATE.search(ref):
            self._member_note(ref)
            return [ref]
        self.needs_facts = True
        lane = segment_lane(ref, self.path)
        if lane is None:
            self._note(f"{self.style.name(ref)} names a path segment this path lacks, so it names no lane")
            return [ref]
        self._member_note(lane)
        return [lane]

    def expand(self, refs: tuple[str, ...]) -> list[str]:
        lanes: list[str] = []
        for ref in refs:
            for lane in self._ref(ref):
                if lane not in lanes:
                    lanes.append(lane)
        return lanes


class LaneExplainer:
    """Says which `[lanes]` rule decides a path, from the policy alone.

    It matches the path with the model's own rules: the alias, then the tripwires, then the path rules in order, as
    LaneEngine walks them. It reads no lane fact, so where a rule depends on one it says what the fact decides and
    what happens while it is unknown. The walk stops at the first rule that decides for every set of facts.
    """

    def __init__(self, model: LaneModel, style: NameStyle, inventory: Inventory) -> None:
        self.model = model
        self.style = style
        self.inventory = inventory
        self.unit_directories = {unit.id: unit.directory for unit in inventory.units}

    def _step(self, where: str, rule: LaneRule, pattern: str | None) -> dict[str, Any]:
        return {
            "step": where,
            "id": None if rule.id == where else rule.id,
            "pattern": pattern,
            "kind": rule.kind,
            "refs": list(rule.lanes),
            "lanes": [],
            "then": DECIDES,
            "unknown": [],
        }

    def _then(self, rule: LaneRule, needs_facts: bool) -> str:
        if rule.kind == "add" and needs_facts and rule.unavailable != "next":
            return MAY_WIDEN
        if rule.kind in ("add", "linked"):
            return GOES_ON
        if rule.if_target is not None or (rule.evidence is not None and rule.kind == "claim"):
            return MAY_GO_ON
        if rule.kind == "crate":
            return MAY_WIDEN
        if rule.kind in ("inert", "partition", "unit"):
            return DECIDES
        return MAY_GO_ON if needs_facts and rule.unavailable == "next" else DECIDES

    def _conditions(self, rule: LaneRule, refs: LaneRefs) -> list[str]:
        name = self.style.name
        notes: list[str] = []
        if rule.if_target is not None:
            notes.append(f"applies only while {name(rule.if_target)} is a lane")
            # Spelling the target out notes what makes it a lane.
            refs.expand((rule.if_target,))
        if rule.evidence is None or rule.kind not in ("claim", "add"):
            return notes
        if rule.fallback_paths is not None:
            unknown = f"to the files its {name('fallback_paths')} match"
        else:
            unknown = "it claims its lanes and the file goes on to the next rule"
        notes.append(
            f"applies only to the files the {name(rule.evidence)} fact lists; while that fact is unknown, {unknown}"
        )
        return notes

    def _linked_note(self, rule: LaneRule) -> str:
        name = self.style.name
        lane_map = self.model.partition.evidence
        return (
            f"a file under a directory the {name(rule.evidence or '')} fact lists claims the lanes the {name(lane_map)} "
            "fact gives each package linked there, or every partition lane for a package it leaves out or while it is "
            f"unknown; while {name(rule.evidence or '')} is unknown, a file its {name('fallback_paths')} match claims "
            "every partition lane"
        )

    def _partition_note(self) -> str:
        name = self.style.name
        partition = self.model.partition
        root = partition.root + "/"
        return (
            f"a file under {name(root)} claims the lanes the {name(partition.evidence)} fact maps it to, or its owner "
            f"lane when the map leaves it out; a file outside {name(root)}, an unmapped or deleted file, a file no "
            f"owner lane covers, or an unknown {name(partition.evidence)} fact claims every partition lane"
        )

    def _crate_note(self, refs: LaneRefs) -> str:
        name = self.style.name
        crates = self.model.crates
        return (
            f"a file in a crate directory under {name(crates.root + '/')} claims {name(crates.family + '<crate>')} of "
            f"the deepest one, and the crate closure: every crate the {name(crates.affected)} fact names, or every "
            f"crate while that fact is unknown, empty, names a crate the {name(crates.evidence)} fact lacks, or leaves "
            f"out a claimed crate, {refs.binding_note()}; a file in no crate goes on to the next rule; an unknown "
            f"{name(crates.evidence)} fact widens the change"
        )

    def _unit_lanes(self, unit: str) -> list[str]:
        units = self.model.units
        return [lane.replace(UNIT_TEMPLATE, unit) for lane in (units.backend_lane, units.frontend_lane)]

    def _unit_notes(self, unit: str | None, refs: LaneRefs) -> list[str]:
        name, names = self.style.name, self.style.names
        if unit is None:
            return [f"no unit that {name('[units]')} finds holds the path, so it widens the change"]
        units = self.model.units
        directory = self.unit_directories[unit]
        all_backend = names(refs.expand((units.all_backend,)))
        backend_lane, frontend_lane = self._unit_lanes(unit)
        contract = names(units.contract) or "contract"
        notes = [
            f"the unit is {name(unit)}, whose directory {name(directory)} {name('[units]')} finds; a path no unit "
            "holds widens the change",
            f"a backend file claims {name(backend_lane)} and the backend lane of every unit that imports the unit, "
            f"directly or through others, by the {name(units.graph)} fact; a file of an isolated unit outside its "
            f"watched files and {contract} adds no importer; a deleted file, a unit the graph leaves out and that is "
            f"not detached, or an unknown graph claims {all_backend} instead",
            f"a unit the {name(units.graph)} fact leaves out, and that no unit there imports, is detached while the "
            f"{name(units.detached)} fact lists {name(directory)}: its backend file claims "
            f"{name(backend_lane)} alone",
            f"a frontend file claims {name(frontend_lane)}; a file that is neither claims both, less the frontend "
            f"lane for markdown and the backend lane for a file of the unit's {name(units.workspace_evidence)} "
            "packages",
        ]
        extra = units.extra_backend.get(unit)
        if extra:
            notes.append(f"a backend claim of {name(unit)} also claims {names(refs.expand(extra))}")
        return notes

    def _consumers_note(self, rule: LaneRule) -> str:
        name = self.style.name
        fact = name(rule.consumers or "")
        if rule.lanes:
            listed = "also claims"
            unlisted = "claims only these lanes"
        else:
            listed = "claims"
            unlisted = "goes on to the next tripwire"
        return (
            f"{listed} what a change to each consumer the {fact} fact lists for the file, or for a directory above it, "
            f"claims; a file the fact lists no consumer for {unlisted}; while {fact} is unknown, the file widens the "
            "change to every lane"
        )

    def _tripwire_step(self, index: int, rule: LaneRule, path: str) -> dict[str, Any]:
        step = self._step(f"tripwires[{index}]", rule, rule.paths.matching_pattern(self.model.canonical(path)))
        if rule.kind == "pass":
            step["then"] = GOES_ON
            step["unknown"] = ["passes the file on to the path rules"]
            return step
        refs = LaneRefs(self.model, path, self.style)
        step["lanes"] = refs.expand(rule.lanes)
        if refs.needs_facts:
            step["unknown"].append("a lane it cannot name widens the change to every lane")
        if rule.consumers is not None:
            step["unknown"].append(self._consumers_note(rule))
            if not rule.lanes:
                step["then"] = MAY_GO_ON
        step["unknown"] += refs.notes
        return step

    def _tripwire_steps(self, path: str) -> list[dict[str, Any]]:
        """The matching tripwires up to the first that decides the file or passes it on, as the engine tries them."""
        steps = []
        canonical = self.model.canonical(path)
        for index, rule in enumerate(self.model.tripwires):
            if not rule.paths.match(canonical):
                continue
            step = self._tripwire_step(index, rule, path)
            steps.append(step)
            if step["then"] != MAY_GO_ON:
                break
        return steps

    def _path_step(self, index: int, rule: LaneRule, pattern: str, path: str) -> dict[str, Any]:
        step = self._step(f"paths[{index}]", rule, pattern)
        refs = LaneRefs(self.model, path, self.style)
        notes = self._conditions(rule, refs)
        if rule.kind == "inert":
            step["lanes"] = [self.model.only_inert]
            notes.append(
                "an inert file claims nothing itself; a change of inert files alone claims "
                f"{self.style.name(self.model.only_inert)}"
            )
        elif rule.kind == "linked":
            step["lanes"] = list(self.model.partition.lanes)
            notes.append(self._linked_note(rule))
        elif rule.kind == "partition":
            step["lanes"] = list(self.model.partition.lanes)
            notes.append(self._partition_note())
        elif rule.kind == "crate":
            step["lanes"] = [self.model.crates.family + "*"]
            notes.append(self._crate_note(refs))
        elif rule.kind == "unit":
            unit = self.inventory.owner_of(path)
            step["lanes"] = [] if unit is None else self._unit_lanes(unit)
            notes += self._unit_notes(unit, refs)
        else:
            step["lanes"] = refs.expand(rule.lanes)
            if refs.needs_facts:
                outcome = "hands the file to the next rule" if rule.unavailable == "next" else "widens the change"
                notes.append(f"a lane it cannot name {outcome}")
        step["then"] = self._then(rule, refs.needs_facts)
        step["unknown"] = notes + refs.notes
        return step

    def explain(self, path: str) -> dict[str, Any]:
        steps = self._tripwire_steps(path)
        if not any(step["then"] == DECIDES for step in steps):
            for index, rule in enumerate(self.model.rules):
                pattern = rule.paths.matching_pattern(path)
                if pattern is None:
                    continue
                step = self._path_step(index, rule, pattern, path)
                steps.append(step)
                if step["then"] == DECIDES:
                    break
        decided = any(step["then"] == DECIDES for step in steps)
        alias = self.model.alias(path)
        result: dict[str, Any] = {
            "alias": None
            if alias is None
            else {"prefix": alias[0], "to": alias[1], "path": self.model.canonical(path)},
            "steps": steps,
            "widens": None,
        }
        if not steps:
            result["widens"] = "no rule matches the path, so it widens the change to every lane"
        elif not decided:
            result["widens"] = "a file that no matching rule claims widens the change to every lane"
        return result


class StageExplainer:
    """Says what each stage does with a change to one path alone, by running the planner on that one-file change.

    The path counts as changed, not deleted. Each stage plans with no fact set, again with `full_pass` true, and
    again with every target in `passed`; an answer with a fact is kept only when it differs from the first. Evidence
    comes from the evidence directory, as `pick` reads it, so without one every source reads as missing and the
    answer widens.
    """

    def __init__(self, config: Config, inventory: Inventory, reader: EvidenceReader) -> None:
        self.config = config
        self.inventory = inventory
        self.reader = reader

    def _named(self, plan: dict[str, Any], targets: list[str]) -> str | list[str]:
        return Obligations(list(plan["targets"])).named(set(targets))

    def _obligations(self, plans: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """The targets each kind of obligation reaches. A started plan's obligations do not depend on the stage."""
        if not plans:
            return []
        by_kind: dict[str, set[str]] = {}
        for plan in plans:
            for target, entry in plan["targets"].items():
                for obligation in entry.get("obligations", []):
                    by_kind.setdefault(obligation["kind"], set()).add(target)
        return [
            {"kind": kind, "targets": self._named(plans[0], sorted(by_kind[kind]))} for kind in KINDS if kind in by_kind
        ]

    def _outcome(self, entry: dict[str, Any]) -> str:
        if entry["verdict"] == "run" and entry.get("full", True) is False:
            return "run_subset"
        return entry["verdict"]

    def _outcomes(self, plan: dict[str, Any]) -> list[dict[str, Any]]:
        grouped: dict[tuple[str, tuple[str, ...], tuple[str, ...]], list[str]] = {}
        for target, entry in plan["targets"].items():
            if entry["verdict"] == "unaffected":
                continue
            rows = tuple(entry.get("decisions", []))
            laters = sorted({plan["decisions"][row]["later"] for row in rows if "later" in plan["decisions"][row]})
            grouped.setdefault((self._outcome(entry), tuple(laters), rows), []).append(target)
        ordered = sorted(grouped.items(), key=lambda item: (OUTCOMES.index(item[0][0]), item[0][1:]))
        return [
            {"outcome": outcome, "later": list(laters), "rows": list(rows), "targets": self._named(plan, targets)}
            for (outcome, laters, rows), targets in ordered
        ]

    def _rows(self, plans: list[dict[str, Any]]) -> dict[str, Any]:
        rows: dict[str, Any] = {}
        for plan in plans:
            rows.update(plan["decisions"])
        return dict(sorted(rows.items()))

    def explain(self, path: str) -> dict[str, Any]:
        changes = ChangeSet(files=(path,), deleted=frozenset())
        evidence = self.reader.read(self.config, changes)
        plans: list[dict[str, Any]] = []
        # The plans of stages that do not run everything and that the path started: their obligations are the path's.
        started: list[dict[str, Any]] = []
        stages: list[dict[str, Any]] = []
        for stage in self.config.stages:
            facts = FactsReader().for_stage(stage.name)
            plan = Planner(self.config, self.inventory, changes, evidence, facts).plan()
            with_facts = [
                replace(facts, full_pass=True),
                replace(facts, passed=frozenset(plan["targets"])),
            ]
            others = [Planner(self.config, self.inventory, changes, evidence, other).plan() for other in with_facts]
            plans += [plan, *others]
            if not stage.everything and plan["admission"]["started"]:
                started += [plan, *others]
            outcomes = self._outcomes(plan)
            stages.append({"stage": stage.name, "full_pass": False, "passed": False, "outcomes": outcomes})
            for other_facts, other in zip(with_facts, others, strict=True):
                other_outcomes = self._outcomes(other)
                if other_outcomes != outcomes:
                    stages.append(
                        {
                            "stage": stage.name,
                            "full_pass": other_facts.full_pass,
                            "passed": bool(other_facts.passed),
                            "outcomes": other_outcomes,
                        }
                    )
        record = plans[0]["files"][0]
        owner = self.inventory.owner_of(path)
        return {
            "starts": self.config.starts(path),
            "admitted_by": record["admitted_by"],
            "matched_rules": record["matched_rules"],
            # The unit of an admitted path when `[units] independent` says no other unit imports it. Other rules can
            # still claim the path, so the stages say what runs.
            "independent_unit": owner if self.config.independent and self.config.admits(path) else None,
            "evidence": plans[0]["evidence"],
            "diagnostics": started[0]["diagnostics"] if started else [],
            "obligations": self._obligations(started),
            "stages": stages,
            "rows": self._rows(plans),
        }


class PathExplainer:
    """Explains one path: the lane rule that decides it, and what each stage's test plan does with it alone."""

    def __init__(self, lanes: LaneExplainer | None, stages: StageExplainer) -> None:
        self.lanes = lanes
        self.stages = stages

    def explain(self, path: str) -> dict[str, Any]:
        return {
            "path": path,
            "lanes": None if self.lanes is None else self.lanes.explain(path),
            "tests": self.stages.explain(path),
        }
