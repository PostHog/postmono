"""Properties of the safety rule over every case: less evidence, or one more changed file, never runs less.

The reviewed plans pin each case on its own. These tests compare two plans of the same case at every stage, so they
catch a change that narrows a plan where no reviewed plan shows it.
"""

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from test_pick import CASES, DEFAULT_EVIDENCE, CaseRun, stages

STAGES = {stage["name"]: stage for stage in stages()}
EVIDENCE_FILES = ("graph.json", "chooser.json", "links.json", "schema-reach.json")
# The answers a producer computes from the diff. A plan for a diff with one more file needs new ones, so both runs of
# that comparison read them as missing.
DIFF_EVIDENCE = ("chooser.json", "schema-reach.json")
# A unit code file, a [shared] file, a file [admit] leaves out, and a joining file.
EXTRA_FILES = ("apps/alpha/extra.py", "shared/extra.py", "ci/extra.sh", "apps/gamma/vendor/extra.py")


@dataclass(frozen=True)
class Need:
    """A test set that a plan runs at a stage: a whole unit, or one variant of a suite, in full or as a subset."""

    target: str
    variant: str | None = None
    # None is the full variant.
    files: frozenset[str] | None = None


class PlanCoverage:
    """What one plan runs, and where it explicitly defers what it does not run."""

    def __init__(self, plan: dict[str, Any]) -> None:
        self.targets: dict[str, Any] = plan["targets"]

    def needs(self) -> list[Need]:
        found: list[Need] = []
        for target_id, target in self.targets.items():
            if target["verdict"] != "run":
                continue
            if "variants" not in target:
                found.append(Need(target_id))
                continue
            for variant, decision in target["variants"].items():
                if decision["run"] == "full":
                    found.append(Need(target_id, variant))
                elif decision["run"] == "subset":
                    found.append(Need(target_id, variant, frozenset(decision["files"])))
        return found

    def covers(self, need: Need) -> bool:
        target = self.targets[need.target]
        if target["verdict"] != "run":
            return False
        if need.variant is None:
            return True
        decision = target["variants"][need.variant]
        if decision["run"] == "full":
            return True
        if decision["run"] != "subset" or need.files is None:
            return False
        return need.files <= set(decision["files"])

    def deferred_to(self, need: Need) -> list[str]:
        """The stages that a row of this plan defers the need to."""
        target = self.targets[need.target]
        if target["verdict"] == "deferred":
            return target["later"]
        if target["verdict"] != "run" or need.variant is None:
            return []
        decision = target["variants"][need.variant]
        return decision.get("later", []) + decision.get("rest_later", [])


class CasePlans:
    """One case's plan at every stage of the model monorepo's policy, with the case's own facts."""

    def __init__(self, case: dict[str, Any], workdir: Path) -> None:
        run = CaseRun(case, workdir)
        self.by_stage = {name: PlanCoverage(run.pick(stage=name)[0]) for name in STAGES}


class CoverageCheck:
    """Lists every test set that `before` runs at a stage and `after` neither runs there nor defers by a row to a
    stage of `after` that runs it. Less evidence turns a subset into `uncertain`, which an early stage may defer, so
    such a deferral keeps the test set. A stage with no rows, or one that runs everything, may defer nothing."""

    def __init__(self, before: CasePlans, after: CasePlans) -> None:
        self.before = before
        self.after = after

    def losses(self) -> list[str]:
        lost: list[str] = []
        for stage in STAGES:
            for need in self.before.by_stage[stage].needs():
                if not self._kept(stage, need):
                    lost.append(f"{stage}: {need}")
        return lost

    def _kept(self, stage: str, need: Need) -> bool:
        after = self.after.by_stage[stage]
        if after.covers(need):
            return True
        if is_terminal(STAGES[stage]):
            return False
        return any(self.after.by_stage[later].covers(need) for later in after.deferred_to(need))


def is_terminal(stage: dict[str, Any]) -> bool:
    return bool(stage.get("everything")) or not (stage.get("defer") or stage.get("after_full_pass"))


def evidence_of(case: dict[str, Any]) -> dict[str, Any]:
    return {**DEFAULT_EVIDENCE, **case.get("evidence", {})}


def with_missing(case: dict[str, Any], files: tuple[str, ...]) -> dict[str, Any]:
    return {**case, "evidence": {**case.get("evidence", {}), **dict.fromkeys(files)}}


def degradations(case: dict[str, Any]) -> list[tuple[str, ...]]:
    """Each evidence file the case has, one at a time, then all of them together."""
    present = tuple(file for file in EVIDENCE_FILES if evidence_of(case).get(file) is not None)
    singles = [(file,) for file in present]
    return [*singles, present] if len(present) > 1 else singles


def additions(case: dict[str, Any]) -> list[str]:
    changed = {line.split("\t")[-1] for line in case["diff"]}
    return [file for file in EXTRA_FILES if file not in changed]


@pytest.mark.parametrize("name", sorted(CASES))
def test_missing_evidence_keeps_required_coverage(name: str, tmp_path: Path) -> None:
    case = CASES[name]
    intact = CasePlans(case, tmp_path / "intact")
    losses: dict[str, list[str]] = {}
    for missing in degradations(case):
        degraded = CasePlans(with_missing(case, missing), tmp_path / "-".join(missing))
        lost = CoverageCheck(intact, degraded).losses()
        if lost:
            losses[" and ".join(missing)] = lost
    assert losses == {}


@pytest.mark.parametrize("name", sorted(CASES))
def test_one_more_changed_file_keeps_required_coverage(name: str, tmp_path: Path) -> None:
    base = with_missing(CASES[name], DIFF_EVIDENCE)
    before = CasePlans(base, tmp_path / "base")
    losses: dict[str, list[str]] = {}
    for extra in additions(base):
        after = CasePlans({**base, "diff": [*base["diff"], f"M\t{extra}"]}, tmp_path / extra.replace("/", "-"))
        lost = CoverageCheck(before, after).losses()
        if lost:
            losses[extra] = lost
    assert losses == {}
