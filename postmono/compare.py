"""`postmono compare`: plans a branch's recent commits with two engines and reports every plan that differs.

An engine upgrade moves the planner under every run, and a repo's own tests only show that the new engine reads its
policy. The command replays each of the last commits on a branch through both engines, each with the policy its own
checkout has, at every stage both policies name, with and without a full pass. No evidence is read, so an
evidence-gated unit widens the same way under both. A plan that differs, or a pick that fails on either side, fails
the comparison.
"""

import json
import tomllib
import tempfile
import subprocess
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

from postmono.config import ConfigError
from postmono.inputs import InputError

FULL_PASS = (False, True)
EXIT_DIFFERS = 1
# The exit code a pick reports when its engine could not start.
LAUNCH_FAILED = -1
# An upgrade that changes many plans would print thousands of lines, and the first few show what moved.
SHOWN_DIFFERENCES = 10
SHOWN_TARGETS = 10
SHOWN_CHARS = 300


def git(root: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, check=True).stdout


def clipped(value: object) -> str:
    text = value if isinstance(value, str) else json.dumps(value, sort_keys=True)
    return text if len(text) <= SHOWN_CHARS else text[:SHOWN_CHARS] + "..."


@dataclass(frozen=True)
class Pick:
    """One `postmono pick` run. The error text is kept for the report."""

    exit_code: int
    plan: dict | None
    error: str

    def matches(self, other: "Pick") -> bool:
        """Two picks match only when both wrote the same plan. A refusal on both sides compares nothing, so it fails
        as well: otherwise a replay where every pick fails would pass."""
        return self.plan is not None and self.plan == other.plan


@dataclass(frozen=True)
class Engine:
    """One side of the comparison: an engine's executable, its policy, and the checkout it plans in. `model` says the
    policy is a built model, passed with `--model`, and not a policy file, passed with `--config`. `plan` names the
    `[plans.<id>]` table both sides plan with, or None for the main policy."""

    executable: Path
    policy: Path
    root: Path
    model: bool = True
    plan: str | None = None

    def stages(self) -> list[str]:
        try:
            text = self.policy.read_text()
            data = json.loads(text) if self.model else tomllib.loads(text)
            if self.plan is not None:
                data = data["plans"][self.plan]
            return [str(stage["name"]) for stage in data.get("stages", [])]
        except (OSError, ValueError, TypeError, KeyError, AttributeError) as error:
            raise ConfigError(f"cannot read the stages of {self.policy}: {error}") from error

    def pick(self, diff: Path, facts: Path, out: Path) -> Pick:
        argv = [str(self.executable), "pick", "--root", str(self.root)]
        argv += ["--model" if self.model else "--config", str(self.policy)]
        if self.plan is not None:
            argv += ["--plan", self.plan]
        argv += ["--diff-file", str(diff), "--facts", str(facts), "--out", str(out)]
        try:
            done = subprocess.run(argv, cwd=self.root, capture_output=True, text=True)
        except OSError as error:
            return Pick(LAUNCH_FAILED, None, f"cannot run {self.executable}: {error}")
        if done.returncode != 0:
            return Pick(done.returncode, None, done.stderr.strip())
        try:
            plan = json.loads(out.read_text())
        except (OSError, ValueError) as error:
            return Pick(0, None, f"{self.executable} exited 0 but wrote no readable plan: {error}")
        if not isinstance(plan, dict):
            return Pick(0, None, f"{self.executable} exited 0 but its plan is not a JSON object")
        # The report reads both fields as objects, so a plan with another shape is a failed pick, not a crash.
        for field in ("inputs", "targets"):
            if not isinstance(plan.get(field, {}), dict):
                return Pick(0, None, f"{self.executable} exited 0 but its plan's {field} is not a JSON object")
        # The two policies come from two checkouts, so their digests differ even when every table is the same.
        plan.get("inputs", {}).pop("config", None)
        return Pick(0, plan, "")


@dataclass(frozen=True)
class Case:
    """One plan to compare. `stage_index` names the stage in file names, since a stage name may hold a `/`."""

    commit: str
    stage: str
    stage_index: int
    full_pass: bool

    def facts_name(self) -> str:
        return f"stage{self.stage_index}-{'full' if self.full_pass else 'plain'}.json"

    def name(self) -> str:
        return f"{self.commit[:12]}-{self.facts_name().removesuffix('.json')}"


@dataclass(frozen=True)
class Difference:
    case: Case
    old: Pick
    new: Pick

    def target_lines(self) -> list[str]:
        old_targets = self.old.plan.get("targets", {}) if self.old.plan else {}
        new_targets = self.new.plan.get("targets", {}) if self.new.plan else {}
        moved = [
            name
            for name in sorted(set(old_targets) | set(new_targets))
            if old_targets.get(name) != new_targets.get(name)
        ]
        lines = [
            f"    {name}: {clipped(old_targets.get(name))} -> {clipped(new_targets.get(name))}"
            for name in moved[:SHOWN_TARGETS]
        ]
        if len(moved) > SHOWN_TARGETS:
            lines.append(f"    ... and {len(moved) - SHOWN_TARGETS} more targets")
        return lines

    def lines(self) -> list[str]:
        lines = [f"{self.case.commit[:12]} stage={self.case.stage} full_pass={str(self.case.full_pass).lower()}"]
        if self.old.plan is None or self.new.plan is None:
            lines.append(f"  old: exit {self.old.exit_code} {clipped(self.old.error)}")
            lines.append(f"  new: exit {self.new.exit_code} {clipped(self.new.error)}")
            return lines
        for key in sorted(set(self.old.plan) | set(self.new.plan)):
            before = self.old.plan.get(key)
            after = self.new.plan.get(key)
            if before == after:
                continue
            if key == "targets":
                lines.append("  targets:")
                lines += self.target_lines()
                continue
            lines.append(f"  {key}: {clipped(before)} -> {clipped(after)}")
        return lines


@dataclass(frozen=True)
class CompareReport:
    commits: int
    stages: list[str]
    one_sided_stages: list[str]
    compared: int
    differences: list[Difference]

    def passed(self) -> bool:
        return not self.differences and not self.one_sided_stages

    def lines(self) -> list[str]:
        lines = [
            f"{self.commits} commits, stages {', '.join(self.stages)}, {self.compared} plans compared, "
            f"{len(self.differences)} differ"
        ]
        if self.one_sided_stages:
            lines.append(f"stages only one policy has: {', '.join(self.one_sided_stages)}")
        for difference in self.differences[:SHOWN_DIFFERENCES]:
            lines += difference.lines()
        if len(self.differences) > SHOWN_DIFFERENCES:
            lines.append(f"... and {len(self.differences) - SHOWN_DIFFERENCES} more plans differ")
        return lines


class EngineComparison:
    """Replays `commits` first-parent commits of `base`, from the checkout at `root`, through both engines."""

    def __init__(self, root: Path, base: str, commits: int, old: Engine, new: Engine, jobs: int) -> None:
        self.root = root
        self.base = base
        self.commits = commits
        self.old = old
        self.new = new
        self.jobs = jobs

    def history(self) -> list[str]:
        """The base commit and its first parents. Each needs its own parent in the clone, for its diff."""
        return git(self.root, "rev-list", "--first-parent", f"--max-count={self.commits}", self.base).split()

    def write_inputs(self, work: Path, commits: list[str], stages: list[str]) -> None:
        for commit in commits:
            diff = git(self.root, "diff", "--name-status", "--no-renames", f"{commit}^", commit)
            (work / f"{commit}.diff").write_text(diff)
        for index, stage in enumerate(stages):
            for full_pass in FULL_PASS:
                facts = {"stage": stage, "full_pass": full_pass, "skips": {}}
                (work / Case("", stage, index, full_pass).facts_name()).write_text(json.dumps(facts))

    def compare_case(self, work: Path, case: Case) -> Difference | None:
        diff = work / f"{case.commit}.diff"
        facts = work / case.facts_name()
        old = self.old.pick(diff, facts, work / f"{case.name()}-old.json")
        new = self.new.pick(diff, facts, work / f"{case.name()}-new.json")
        if old.matches(new):
            return None
        return Difference(case, old, new)

    def compare(self) -> CompareReport:
        old_stages = self.old.stages()
        new_stages = self.new.stages()
        stages = [stage for stage in old_stages if stage in new_stages]
        one_sided = sorted(set(old_stages) ^ set(new_stages))
        # A comparison that plans nothing would pass without either engine writing a plan.
        if not stages:
            raise ConfigError("the two policies name no stage in common, so no plan can be compared")
        commits = self.history()
        if not commits:
            raise InputError(f"git lists no commit to replay from {self.base}")
        cases = [
            Case(commit, stage, index, full_pass)
            for commit in commits
            for index, stage in enumerate(stages)
            for full_pass in FULL_PASS
        ]
        with tempfile.TemporaryDirectory(prefix="postmono-compare-") as scratch:
            work = Path(scratch)
            self.write_inputs(work, commits, stages)
            with ThreadPoolExecutor(self.jobs) as pool:
                results = list(pool.map(lambda case: self.compare_case(work, case), cases))
        differences = [difference for difference in results if difference is not None]
        return CompareReport(len(commits), stages, one_sided, len(cases), differences)
