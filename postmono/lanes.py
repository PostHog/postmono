from dataclasses import dataclass
from functools import cached_property
from pathlib import PurePosixPath

from postmono.inputs import ImportGraph, Inventory
from postmono.lane_facts import Crate, LaneFacts
from postmono.lanes_model import DOMAIN_PREFIX, SEGMENT_TEMPLATE, UNIT_TEMPLATE, Domain, LaneModel, LaneRule
from postmono.paths import is_under

# An internal mark, never part of an answer. A domain whose crate radius only the closure answer can state resolves
# to CLOSURE. It stays in the resolved set, so an exclude can still remove it, until the run claims the set.
CLOSURE = "\0closure"
# How deep consumer claims may nest. Each level recurses through the rule chain, so a long chain of consumers would
# run out of stack; past this depth the claim widens.
MAX_CONSUMER_DEPTH = 32
# How tripwire_claim spells a languages domain that names no single ref for the file.
WIDENING_REF = "widen"
# How tripwire_claim spells what a tripwire claims from a consumers fact: this prefix and the fact's name.
CONSUMERS_REF = "consumers:"


def segment_lane(ref: str, file: str) -> str | None:
    """The lane a ref such as `svc:{1}` names for the file, with each `{n}` replaced by the file's path segment n, or
    None when the file has no such segment."""
    segments = file.split("/")
    indexes = [int(match.group(1)) for match in SEGMENT_TEMPLATE.finditer(ref)]
    if any(index >= len(segments) for index in indexes):
        return None
    return SEGMENT_TEMPLATE.sub(lambda match: segments[int(match.group(1))], ref)


class Outcome:
    """What one file did to the run. WIDEN ends it: the answer becomes the universe, or unknown without one."""

    DONE = "done"
    INERT = "inert"
    WIDEN = "widen"
    NEXT = "next"


class LaneRun:
    """The state of one run: the lanes claimed so far, the units whose importers the cascade names, whether a claim
    needs the crate closure, and how many files were inert."""

    def __init__(self, deleted: frozenset[str]) -> None:
        self.deleted = deleted
        self.targets: set[str] = set()
        self.seeds: set[str] = set()
        self.needs_closure = False
        self.inert = 0

    def claim(self, lanes: set[str]) -> None:
        """Adds resolved lanes. CLOSURE among them leaves the crate radius to the end of the run."""
        if CLOSURE in lanes:
            self.needs_closure = True
        self.targets |= lanes - {CLOSURE}


@dataclass(frozen=True)
class LaneAnswer:
    """The targets of a change, or None when the change widens to every lane."""

    targets: tuple[str, ...] | None
    reason: str


class LaneEngine:
    """Maps changed files to lanes: two changes may run in parallel only when their lanes are disjoint.

    Every rule leans towards claiming more. A file no rule claims, a lane that cannot be named, and evidence that is
    unknown all widen, never narrow.
    """

    def __init__(self, model: LaneModel, facts: LaneFacts, inventory: Inventory) -> None:
        self.model = model
        self.facts = facts
        self.inventory = inventory
        self.unit_ids = frozenset(inventory.ids)
        self.unit_directories = {unit.id: unit.directory for unit in inventory.units}
        # Domains can share subdomains, so each (domain, file) pair resolves once rather than once per path to it.
        self._domains: dict[tuple[str, str], frozenset[str] | None] = {}
        # The claim of each consumer path, and the paths whose claim is being worked out, to stop at a cycle.
        self._consumer_claims: dict[str, frozenset[str] | None] = {}
        self._claiming: set[str] = set()

    # --- Inventories and refs ---

    def _members(self, family: str) -> frozenset[str] | None:
        name = self.model.families[family].evidence
        if name is None:
            return self.unit_ids
        kind = self.model.evidence[name].kind
        if kind == "crates":
            crates = self.facts.crates(name)
            return None if crates is None else frozenset(crate.name for crate in crates)
        names = self.facts.names(name)
        return None if names is None else frozenset(names)

    def _present(self, target: str) -> bool:
        conditional = self.model.conditional(target)
        return conditional is not None and conditional.requires_unit in self.unit_ids

    @cached_property
    def _universe(self) -> tuple[str, ...] | None:
        """Read once, since the facts do not change while the engine lasts."""
        targets = set(self.model.targets)
        targets.update(target.name for target in self.model.conditional_targets if self._present(target.name))
        for family in self.model.families:
            members = self._members(family)
            if members is None:
                return None
            targets.update(family + member for member in members)
        return tuple(sorted(targets))

    def universe(self) -> list[str] | None:
        """Every target a rule can claim, or None when an inventory that names targets is unknown."""
        return None if self._universe is None else list(self._universe)

    def _listed(self, lane: str) -> set[str] | None:
        """A target, or a family member its inventory holds. Any other lane is one no other change can claim."""
        if lane in self.model.targets:
            return {lane}
        if self.model.conditional(lane) is not None:
            return {lane} if self._present(lane) else set()
        family = self.model.family_of(lane)
        members = None if family is None else self._members(family)
        if family is None or members is None or lane[len(family) :] not in members:
            return None
        return {lane}

    def _resolve_all(self, refs: tuple[str, ...], file: str) -> set[str] | None:
        lanes: set[str] = set()
        for ref in refs:
            resolved = self._resolve(ref, file)
            if resolved is None:
                return None
            lanes |= resolved
        return lanes

    def _resolve(self, ref: str, file: str) -> set[str] | None:
        """The lanes a ref names for this file, or None when they cannot be named in full."""
        if ref.startswith(DOMAIN_PREFIX):
            return self._cached_domain(ref[len(DOMAIN_PREFIX) :], file)
        if SEGMENT_TEMPLATE.search(ref):
            return self._segment_lane(ref, file)
        family = self.model.wildcard_family(ref)
        if family is not None:
            members = self._members(family)
            return None if members is None else {family + member for member in members}
        return self._listed(ref)

    def _cached_domain(self, name: str, file: str) -> set[str] | None:
        key = (name, file)
        if key not in self._domains:
            lanes = self._domain(self.model.domains[name], file)
            self._domains[key] = None if lanes is None else frozenset(lanes)
        cached = self._domains[key]
        return None if cached is None else set(cached)

    def _segment_lane(self, ref: str, file: str) -> set[str] | None:
        lane = segment_lane(ref, file)
        return None if lane is None else self._listed(lane)

    # --- Domains ---

    def _domain(self, domain: Domain, file: str) -> set[str] | None:
        if domain.kind == "widen":
            return None
        if domain.kind == "universe":
            universe = self.universe()
            return None if universe is None else self._without(set(universe), domain, file)
        if domain.kind == "crate-closure":
            return None if self.facts.crates(self.model.crates.evidence) is None else {CLOSURE}
        if domain.kind == "trees":
            return self._trees(file)
        if domain.kind == "languages":
            return self._languages(domain, file)
        lanes = self._resolve_all(domain.lanes, file)
        if lanes is None:
            return None
        if domain.kind == "narrow":
            return self._narrow(domain, lanes, file)
        return self._without(lanes, domain, file)

    def _without(self, lanes: set[str], domain: Domain, file: str) -> set[str] | None:
        excluded = self._resolve_all(domain.exclude, file)
        return None if excluded is None else lanes - excluded

    def _narrow(self, domain: Domain, lanes: set[str], file: str) -> set[str] | None:
        """Drops each narrowable lane the evidence did not reach. Unknown evidence narrows nothing, and so does evidence
        that names a lane outside the universe, since its producer read another model than this one."""
        name = domain.evidence or ""
        reached = self.facts.reached(name)
        if reached is None:
            return lanes
        universe = self.universe()
        if universe is None:
            return lanes
        strangers = sorted(reached - set(universe))
        if strangers:
            self.facts.distrust(name, f"it names {', '.join(strangers)}, which no rule can claim")
            return lanes
        narrowable = self._resolve_all(domain.narrowable, file)
        if narrowable is None:
            return None
        return lanes - (narrowable - reached)

    def _under_trees_root(self, path: str) -> str | None:
        """The path relative to the trees root, or None when it is not inside the root."""
        prefix = self.model.trees_root + "/"
        return path[len(prefix) :] if path.startswith(prefix) else None

    def _tree_names(self) -> set[str] | None:
        """The trees the policy declares, and each directory under the root that the consumers fact names a path in. A
        path directly under the root names a tree."""
        names = set(self.model.trees)
        if self.model.trees_consumers is None:
            return names
        consumers = self.facts.consumers(self.model.trees_consumers)
        if consumers is None:
            return None
        for path in consumers:
            relative = self._under_trees_root(path)
            if relative is not None:
                names.add(relative.split("/")[0])
        return names

    def _tree_lanes(self, name: str, file: str) -> set[str] | None:
        """The tree's declared lanes plus what a change to each consumer of a path in it claims. A tree that declares no
        lane and has no consumer has unknown readers."""
        tree = self.model.trees.get(name)
        lanes = set() if tree is None else self._resolve_all(tree.lanes, file)
        if lanes is None or self.model.trees_consumers is None:
            return None if tree is None else lanes
        consumers = self.facts.consumers(self.model.trees_consumers)
        if consumers is None:
            return None
        directory = f"{self.model.trees_root}/{name}"
        paths = [
            consumer
            for path, listed in consumers.items()
            if is_under(path, directory) or is_under(directory, path)
            for consumer in listed
        ]
        if not paths and (tree is None or not tree.lanes):
            return None
        claimed = self._consumers_claim(paths)
        return None if claimed is None else lanes | claimed

    def _trees(self, file: str) -> set[str] | None:
        """A file inside one tree claims that tree's lanes. A file directly in the root, or outside it, claims every
        tree's. A tree the model does not name and no consumer reads has unknown readers and widens."""
        known = self._tree_names()
        if known is None or self.facts.crates(self.model.crates.evidence) is None:
            return None
        relative = self._under_trees_root(file)
        if relative is None or "/" not in relative:
            names = sorted(known)
        else:
            tree = relative.split("/")[0]
            names = [tree] if tree in known else []
        if not names:
            return None
        lanes: set[str] = set()
        for name in names:
            resolved = self._tree_lanes(name, file)
            if resolved is None:
                return None
            lanes |= resolved
        return lanes

    def _language_ref(self, domain: Domain, file: str) -> str | None:
        """The one ref a rule file's languages map to, or None when it declares none, an unmapped one, or two refs."""
        files = self.facts.languages(domain.evidence or "")
        languages = None if files is None else files.get(file)
        if not languages:
            return None
        refs = set()
        for language in languages:
            if language not in domain.mapping:
                return None
            refs.add(domain.mapping[language])
        if len(refs) != 1:
            return None
        return refs.pop()

    def _languages(self, domain: Domain, file: str) -> set[str] | None:
        """A rule file holds to one domain only when every language it declares maps to that same domain."""
        ref = self._language_ref(domain, file)
        return None if ref is None else self._resolve(ref, file)

    # --- Rules ---

    def _consumers_of(self, file: str, consumers: dict[str, tuple[str, ...]]) -> list[str]:
        """The consumers a consumers fact lists for the file, or for a path the aliases read as the same file, at the
        path or at a directory above it."""
        equivalents = self.model.equivalents(file)
        found = [
            consumer
            for path, listed in consumers.items()
            if any(is_under(equivalent, path) for equivalent in equivalents)
            for consumer in listed
        ]
        return list(dict.fromkeys(found))

    def _tripwire(self, file: str) -> LaneRule | None:
        """The first tripwire that decides the file. A tripwire that claims only consumers passes over a file its fact
        lists no consumer for, so the next tripwire decides it. Its fact unknown, it decides, and widens."""
        for rule in self.model.tripwires_matching(file):
            if rule.consumers is None or rule.lanes:
                return rule
            consumers = self.facts.consumers(rule.consumers)
            if consumers is None or self._consumers_of(file, consumers):
                return rule
        return None

    def tripwire_claim(self, file: str) -> tuple[str, ...] | None:
        """The refs of the tripwire that claims the file, or None when no tripwire does. A languages domain is replaced
        by the ref the file's languages map to, or by WIDENING_REF when they map to none."""
        rule = self._tripwire(file)
        if rule is None or rule.kind != "claim":
            return None
        refs = []
        if rule.consumers is not None and self.facts.consumers(rule.consumers) is None:
            return (WIDENING_REF,)
        for ref in rule.lanes:
            domain = self.model.domains.get(ref[len(DOMAIN_PREFIX) :]) if ref.startswith(DOMAIN_PREFIX) else None
            if domain is not None and domain.kind == "languages":
                refs.append(self._language_ref(domain, file) or WIDENING_REF)
            else:
                refs.append(ref)
        if rule.consumers is not None:
            refs.append(CONSUMERS_REF + rule.consumers)
        return tuple(refs)

    def _applies(self, rule: LaneRule, file: str) -> bool:
        if not rule.paths.match(file):
            return False
        if rule.if_target is not None and not self._present(rule.if_target):
            return False
        if rule.evidence is None or rule.kind not in ("claim", "add"):
            return True
        files = self.facts.files(rule.evidence)
        if files is None:
            return rule.fallback_paths is None or rule.fallback_paths.match(file)
        return file in files

    def _unknown_membership(self, rule: LaneRule) -> bool:
        """Whether the rule is limited to the files of a fact that is unknown, with no fallback_paths to decide."""
        if rule.evidence is None or rule.kind not in ("claim", "add") or rule.fallback_paths is not None:
            return False
        return self.facts.files(rule.evidence) is None

    def _apply(self, rule: LaneRule, file: str, run: LaneRun) -> str:
        if rule.kind == "inert":
            return Outcome.INERT
        if rule.kind == "linked":
            run.targets |= self._linked(rule, file)
            return Outcome.NEXT
        if rule.kind == "partition":
            run.targets |= self._partition(file, run.deleted)
            return Outcome.DONE
        if rule.kind == "crate":
            return self._crate(file, run)
        if rule.kind == "unit":
            return self._unit(file, run)
        claimed = self._resolve_all(rule.lanes, file)
        if claimed is None:
            return Outcome.NEXT if rule.unavailable == "next" else Outcome.WIDEN
        run.claim(claimed)
        return Outcome.NEXT if rule.kind == "add" else Outcome.DONE

    def _tripwire_lanes(self, rule: LaneRule, file: str) -> set[str] | None:
        """The tripwire's lanes, plus what a change to each consumer its fact lists for the file claims."""
        lanes = self._resolve_all(rule.lanes, file)
        if lanes is None or rule.consumers is None:
            return lanes
        consumers = self.facts.consumers(rule.consumers)
        if consumers is None:
            return None
        claimed = self._consumers_claim(self._consumers_of(file, consumers))
        return None if claimed is None else lanes | claimed

    def _file(self, file: str, run: LaneRun) -> str:
        tripwire = self._tripwire(file)
        if tripwire is not None and tripwire.kind == "claim":
            claimed = self._tripwire_lanes(tripwire, file)
            if claimed is None:
                return Outcome.WIDEN
            run.claim(claimed)
            return Outcome.DONE
        for rule in self.model.rules:
            if not self._applies(rule, file):
                continue
            outcome = self._apply(rule, file, run)
            # The fact may or may not list the file, so it claims the rule's lanes and what the next rules claim.
            if outcome == Outcome.DONE and self._unknown_membership(rule):
                continue
            if outcome != Outcome.NEXT:
                return outcome
        # A file no rule claimed would read as "parallel with everything", which is how conflicts land together.
        return Outcome.WIDEN

    # --- Consumers ---

    def _consumer_claim(self, path: str) -> frozenset[str] | None:
        """What a change to `path` alone claims, with the importer cascade and the crate closure it needs, or None
        when it widens. A consumer whose claim reads its own consumers again widens, and so does one deeper than
        MAX_CONSUMER_DEPTH consumers, and one that claims no lane unless it is inert, as a change to it alone would."""
        if path in self._consumer_claims:
            return self._consumer_claims[path]
        if path in self._claiming or len(self._claiming) >= MAX_CONSUMER_DEPTH:
            return None
        self._claiming.add(path)
        run = LaneRun(deleted=frozenset())
        outcome = self._file(path, run)
        inert = outcome == Outcome.INERT
        if outcome != Outcome.WIDEN:
            outcome = self._cascade(run)
        if outcome != Outcome.WIDEN:
            outcome = self._close_crates(run)
        self._claiming.discard(path)
        unclaimed = not inert and not run.targets
        claim = None if outcome == Outcome.WIDEN or unclaimed else frozenset(run.targets)
        self._consumer_claims[path] = claim
        return claim

    def _consumers_claim(self, paths: list[str]) -> set[str] | None:
        lanes: set[str] = set()
        for path in paths:
            claim = self._consumer_claim(path)
            if claim is None:
                return None
            lanes |= claim
        return lanes

    # --- Partition and linked packages ---

    def _package_lanes(self, name: str) -> set[str]:
        lane_map = self.facts.lane_map(self.model.partition.evidence)
        lanes = None if lane_map is None else lane_map.packages.get(name)
        return set(self.model.partition.lanes) if lanes is None else set(lanes)

    def _linked(self, rule: LaneRule, file: str) -> set[str]:
        """A file in a package the partition's importer links claims the lanes whose files import that package."""
        dirs = self.facts.linked(rule.evidence or "")
        if dirs is None:
            fallback = rule.fallback_paths
            return set(self.model.partition.lanes) if fallback is not None and fallback.match(file) else set()
        lanes: set[str] = set()
        for directory, names in dirs.items():
            if file.startswith(f"{directory}/"):
                for name in names:
                    lanes |= self._package_lanes(name)
        return lanes

    def _partition(self, file: str, deleted: frozenset[str]) -> set[str]:
        """A source file claims the lanes whose owned files import it. Everything the map cannot place claims all."""
        partition = self.model.partition
        every = set(partition.lanes)
        lane_map = self.facts.lane_map(partition.evidence)
        if lane_map is None or not file.startswith(f"{partition.root}/") or partition.unmapped.match(file):
            return every
        if file in deleted:
            return every
        owner = partition.owner(file)
        if owner is None:
            return every
        lanes = lane_map.files.get(file)
        return {owner} if lanes is None else set(lanes)

    # --- Crates ---

    @cached_property
    def crates_deepest_first(self) -> list[Crate] | None:
        """The crate inventory, longest directory first, so a nested crate places its files before its parent."""
        crates = self.facts.crates(self.model.crates.evidence)
        return None if crates is None else sorted(crates, key=lambda crate: len(crate.dir), reverse=True)

    def _crate(self, file: str, run: LaneRun) -> str:
        crates = self.crates_deepest_first
        if crates is None:
            return Outcome.WIDEN
        root = self.model.crates.root
        for crate in crates:
            if file.startswith(f"{root}/{crate.dir}/") or file == f"{root}/{crate.dir}":
                run.targets.add(self.model.crates.family + crate.name)
                return Outcome.DONE
        return Outcome.NEXT

    def _affected(self, names: frozenset[str]) -> tuple[str, ...] | None:
        """The closure answer, or None when it is missing or names a crate the inventory does not hold."""
        name = self.model.crates.affected
        answer = self.facts.crates_affected(name)
        if answer is None:
            return None
        strangers = sorted(crate for crate in answer if crate not in names)
        if strangers:
            self.facts.distrust(name, f"it names {', '.join(strangers)}, which the crate inventory does not hold")
            return None
        return answer

    def _claim_crate_consumers(self, run: LaneRun, reached: list[Crate]) -> str:
        """Each crate in the closure also claims what a change to each file that consumes it claims, such as the
        manifest that installs it."""
        name = self.model.crates.consumers
        if name is None:
            return Outcome.DONE
        consumers = self.facts.consumers(name)
        if consumers is None:
            return Outcome.WIDEN
        root = self.model.crates.root
        paths = [
            consumer
            for crate in reached
            for path, listed in consumers.items()
            if is_under(f"{root}/{crate.dir}", path)
            for consumer in listed
        ]
        claimed = self._consumers_claim(paths)
        if claimed is None:
            return Outcome.WIDEN
        run.targets |= claimed
        return Outcome.DONE

    def _close_crates(self, run: LaneRun) -> str:
        """Claimed crates are seeds; the closure answer names what they reach. A missing answer, or one that omits a
        seed, claims every crate."""
        family = self.model.crates.family
        seeds = [target[len(family) :] for target in run.targets if target.startswith(family)]
        if not run.needs_closure and not seeds:
            return Outcome.DONE
        crates = self.facts.crates(self.model.crates.evidence)
        if crates is None:
            return Outcome.WIDEN
        names = frozenset(crate.name for crate in crates)
        answer = self._affected(names)
        affected = list(answer) if answer and all(seed in answer for seed in seeds) else names
        run.targets.update(family + name for name in affected)
        reached = set(affected)
        bindings = [crate for crate in crates if crate.binding and crate.name in reached]
        refs = tuple(dict.fromkeys(ref for crate in bindings for ref in self.model.crates.binding_refs(crate.binds)))
        if refs:
            lanes = self._resolve_all(refs, "")
            if lanes is None:
                return Outcome.WIDEN
            # The closure is already claimed above, so a binding lane that names it adds no lane.
            run.targets |= lanes - {CLOSURE}
        return self._claim_crate_consumers(run, [crate for crate in crates if crate.name in reached])

    # --- Units ---

    def _in_workspace(self, unit: str, relative: str) -> bool:
        workspaces = self.facts.globs(self.model.units.workspace_evidence)
        globs = None if workspaces is None else workspaces.get(unit)
        if globs is None or not globs.include:
            return False
        if relative in self.model.units.workspace_own_files:
            return True
        segments = relative.split("/")
        for depth in range(1, len(segments)):
            directory = PurePosixPath("/".join(segments[:depth]))
            included = any(directory.full_match(glob) for glob in globs.include)
            if included and not any(directory.full_match(glob) for glob in globs.exclude):
                return True
        return False

    def _touches_contract(self, unit: str, file: str, relative: str) -> bool:
        if relative in self.model.units.contract:
            return True
        watched = self.facts.graph(self.model.units.graph).watched
        files = None if watched is None else watched.watched.get(unit)
        return files is None or file in files

    def _detached(self, unit: str) -> bool:
        """No suite covers the unit and no module imports it: it is ignored by the suite and absent from the graph."""
        imports = self.facts.graph(self.model.units.graph).imports
        if imports is None:
            return False
        ignored = self.facts.files(self.model.units.detached)
        if ignored is None or self.unit_directories[unit] not in ignored or unit in imports:
            return False
        return not any(unit in imported for imported in imports.values())

    def _backend_claim(self, unit: str, file: str, relative: str, run: LaneRun) -> str:
        units = self.model.units
        lane = units.backend_lane.replace(UNIT_TEMPLATE, unit)
        for ref in units.extra_backend.get(unit, ()):
            resolved = self._resolve(ref, file)
            if resolved is None:
                return Outcome.WIDEN
            run.claim(resolved)
        if file in run.deleted:
            # The graph is read from the head tree, so a deleted file's importers are unknown.
            return self._claim_all_backend(file, run)
        graph = self.facts.graph(units.graph)
        if graph.watched is not None and unit in graph.watched.isolated:
            run.targets.add(lane)
            if self._touches_contract(unit, file, relative):
                run.seeds.add(unit)
            return Outcome.DONE
        if self._detached(unit):
            run.targets.add(lane)
            return Outcome.DONE
        # A unit the graph leaves out has unknown importers, even for a change to its contract.
        if graph.imports is not None and unit in graph.imports:
            run.targets.add(lane)
            run.seeds.add(unit)
            return Outcome.DONE
        return self._claim_all_backend(file, run)

    def _claim_all_backend(self, file: str, run: LaneRun) -> str:
        lanes = self._resolve(self.model.units.all_backend, file)
        if lanes is None:
            return Outcome.WIDEN
        run.claim(lanes)
        return Outcome.DONE

    def _unit(self, file: str, run: LaneRun) -> str:
        """A unit file claims its own lanes. A backend change also seeds the cascade to the units that import the unit,
        unless the unit is isolated and the file is outside its contract."""
        units = self.model.units
        unit = self.inventory.owner_of(file)
        if unit is None:
            return Outcome.WIDEN
        relative = file[len(self.unit_directories[unit]) + 1 :]
        is_backend = units.backend.match(file)
        is_frontend = units.frontend.match(file)
        neither = not is_backend and not is_frontend
        is_workspace_only = neither and self._in_workspace(unit, relative)
        is_markdown = units.markdown.match(file)
        if is_frontend or (neither and not is_markdown):
            run.targets.add(units.frontend_lane.replace(UNIT_TEMPLATE, unit))
        if is_backend or (neither and not is_workspace_only):
            return self._backend_claim(unit, file, relative, run)
        return Outcome.DONE

    @cached_property
    def import_graph(self) -> ImportGraph | None:
        """The graph's imports, indexed once: the facts do not change while the engine lasts."""
        imports = self.facts.graph(self.model.units.graph).imports
        return None if imports is None else ImportGraph(imports)

    def _cascade(self, run: LaneRun) -> str:
        """Names every unit that imports a seed, directly or through other units.

        A changed unit can change what an importer does without the importer naming any changed symbol, and that
        change reaches the importer's own importers in turn. Two changes whose claims miss such a chain are tested
        apart and merged together untested, so the claim covers the whole chain.
        """
        if not run.seeds:
            return Outcome.DONE
        import_graph = self.import_graph
        if import_graph is None:
            return self._claim_all_backend("", run)
        importers = import_graph.importers(run.seeds)
        # A graph that names a unit the inventory lacks disagrees with it, so it is read as no graph.
        if not importers.keys() <= self.unit_ids:
            return self._claim_all_backend("", run)
        lane = self.model.units.backend_lane
        for unit in importers:
            run.targets.add(lane.replace(UNIT_TEMPLATE, unit))
        return Outcome.DONE

    # --- The run ---

    def answer(self, files: list[str], deleted: frozenset[str]) -> LaneAnswer:
        run = LaneRun(deleted=deleted)
        for file in files:
            outcome = self._file(file, run)
            if outcome == Outcome.WIDEN:
                return LaneAnswer(None, f"{file} widens")
            if outcome == Outcome.INERT:
                run.inert += 1
        if self._cascade(run) == Outcome.WIDEN or self._close_crates(run) == Outcome.WIDEN:
            return LaneAnswer(None, "a claimed lane cannot be named")
        if not run.targets:
            # Only a change of nothing but inert files may claim the inert lane alone.
            if run.inert == len(files):
                return LaneAnswer((self.model.only_inert,), "")
            return LaneAnswer(None, "no lane claimed")
        return LaneAnswer(tuple(sorted(run.targets)), "")
