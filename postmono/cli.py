import os
import sys
import json
import argparse
import subprocess
from importlib import metadata
from pathlib import Path
from typing import Any

from postmono.compare import EXIT_DIFFERS, Engine, EngineComparison
from postmono.config import Config, ConfigChecker, ConfigError, ConfigReader
from postmono.explain import LaneExplainer, NameStyle, PathExplainer, StageExplainer
from postmono.inputs import (
    ChangeReader,
    EvidenceDirectory,
    EvidenceReader,
    FactsReader,
    InputError,
    Inventory,
    RevisionReader,
    Revisions,
    TrackedFiles,
)
from postmono.lane_facts import LaneFacts
from postmono.lanes import LaneEngine
from postmono.lanes_model import LaneModel, LaneModelReader
from postmono.pathgates.command import EXIT_FINDINGS, GatesCommand, PolicyFile
from postmono.paths import is_repo_path
from postmono.planner import Planner
from postmono.stale import CheckSettings, CheckSettingsReader, ShadowedRows, UnmatchedGlobs

# A failure writes no plan, so the caller falls back to its full run.
EXIT_NO_PLAN = 2


def positive(value: str) -> int:
    """A command line count of at least one."""
    try:
        number = int(value)
    except ValueError:
        number = 0
    if number < 1:
        raise argparse.ArgumentTypeError(f"{value!r} is not a whole number of at least 1")
    return number


class PlanExplainer:
    """Renders a written plan, one line per target. It never recomputes anything."""

    def __init__(self, plan: dict[str, Any]) -> None:
        self.plan = plan

    def lines(self) -> list[str]:
        lines = [f"stage {self.plan['stage']} (full_pass={str(self.plan['full_pass']).lower()})"]
        if not self.plan["admission"]["started"]:
            lines.append("no admitted file: nothing starts")
        for file in self.plan["admission"]["uncertain"]:
            lines.append(f"admitted but claimed by no rule: {file}")
        for file in self.plan["admission"]["ignored"]:
            lines.append(f"ignored, not admitted: {file}")
        for record in self.plan["diagnostics"]:
            lines.append(self._diagnostic(record))
        for target, entry in self.plan["targets"].items():
            if entry["verdict"] == "unaffected":
                continue
            lines.append(self._headline(target, entry))
            for obligation in entry.get("obligations", []):
                lines.append(f"    {obligation['kind']}: {', '.join(obligation['witness'])}")
            for decision in entry.get("decisions", []):
                why = self.plan["decisions"].get(decision, {}).get("why", "")
                lines.append(f"    {decision}: {why}" if why else f"    {decision}")
        return lines

    def _diagnostic(self, record: dict[str, Any]) -> str:
        targets = "every target" if record["targets"] == "all" else ", ".join(record["targets"])
        if "from_kind" in record:
            change = f"turns {record['from_kind']} into {record['to_kind']}"
        else:
            change = f"adds {record['to_kind']}"
        return f"widened by {record['code']} ({record['source']}): {change} for {targets}"

    def _headline(self, target: str, entry: dict[str, Any]) -> str:
        verdict = entry["verdict"]
        if verdict == "deferred":
            return f"{target}: deferred to {', '.join(entry['later'])}"
        if verdict == "skipped":
            return f"{target}: skipped ({entry['reason']})"
        if "variants" not in entry:
            return f"{target}: run"
        parts = []
        for variant, decision in entry["variants"].items():
            if decision["run"] == "subset":
                parts.append(f"{variant} {len(decision['files'])} files")
            else:
                parts.append(f"{variant} {decision['run']}")
        return f"{target}: run ({'; '.join(parts)})"


class ExplainMarkdown:
    """Renders what `explain` found for one path as Markdown, which reads raw in a terminal and renders in a Markdown
    viewer. Names go in backticks, so a `*` or `<crate>` in them renders as written. It computes nothing itself."""

    OUTCOME_WORDS = {"run": "run", "run_subset": "run the selector's subset", "deferred": "defer", "skipped": "skip"}
    THEN_WORDS = {
        "decides": "decides",
        "goes_on": "goes on",
        "may_go_on": "may go on",
        "may_widen": "may widen",
    }
    # The steps shown without `--steps`: each can decide the lanes alone, a widening step while a fact is unknown.
    SHOWN = ("decides", "may_widen")

    def __init__(self, explanation: dict[str, Any], steps: bool, plan: str | None = None) -> None:
        self.explanation = explanation
        # Print every lane step the path matched, not only the one that decides.
        self.steps = steps
        # The plan the tests come from, whose policy holds no lanes.
        self.plan = plan
        self.style = NameStyle(markdown=True)

    def _targets(self, targets: str | list[str]) -> str:
        return "every target" if targets == "all" else self.style.names(targets)

    def _step(self, step: dict[str, Any]) -> list[str]:
        name, names = self.style.name, self.style.names
        title = name(step["step"]) if step["id"] is None else f"{name(step['step'])} ({name(step['id'])})"
        lines = [
            f"- {title}: kind {name(step['kind'])}, matches {name(step['pattern'])}, {self.THEN_WORDS[step['then']]}"
        ]
        if step["lanes"]:
            refs = f"{names(step['refs'])} = " if step["refs"] and step["refs"] != step["lanes"] else ""
            lines.append(f"  - lanes: {refs}{names(step['lanes'])}")
        return lines + [f"  - {note}" for note in step["unknown"]]

    def _passed_on(self, steps: list[dict[str, Any]]) -> str:
        """One line naming the steps that matched the path and handed it on, in place of their full text."""
        name = self.style.name
        titles = self.style.bounded(
            [name(step["step"]) if step["id"] is None else f"{name(step['step'])} {name(step['id'])}" for step in steps]
        )
        rules = "rule that goes on" if len(steps) == 1 else "rules that go on"
        return f"- after {len(steps)} {rules}: {titles} ({name('--steps')} prints them)"

    def _lanes(self, lanes: dict[str, Any] | None) -> list[str]:
        name = self.style.name
        lines = ["**Lanes**", ""]
        if self.plan is not None:
            return [*lines, f"- plan {name(self.plan)} holds no lanes: run without {name('--plan')} to see them"]
        if lanes is None:
            return [*lines, f"- the policy has no {name('[lanes]')} table"]
        alias = lanes["alias"]
        if alias is not None:
            lines.append(f"- alias {name(alias['prefix'])} -> {name(alias['to'])}: read as {name(alias['path'])}")
        shown = lanes["steps"]
        if not self.steps:
            passed_on = [step for step in shown if step["then"] not in self.SHOWN]
            if passed_on:
                lines.append(self._passed_on(passed_on))
            shown = [step for step in shown if step["then"] in self.SHOWN]
        for step in shown:
            lines += self._step(step)
        if lanes["widens"] is not None:
            lines.append(f"- {lanes['widens']}")
        return lines

    def _admission(self, tests: dict[str, Any]) -> str:
        name = self.style.name
        admitted_by = tests["admitted_by"]
        if admitted_by == "start_only":
            admission = f"starts the plan but asks for nothing ({name('[admit] start_only')})"
        elif admitted_by is not None:
            admission = f"admitted by {name(f'[admit] {admitted_by}')}"
        else:
            admission = "not admitted, so alone it starts nothing"
        rules = self.style.names(tests["matched_rules"]) or "no rule"
        return f"- {admission}; matches {rules}"

    def _evidence(self, evidence: dict[str, Any]) -> list[str]:
        """One line per reason an evidence source was not used, with the sources it holds for."""
        by_reason: dict[str, list[str]] = {}
        for source, entry in evidence.items():
            if entry.get("triggered") is False or not entry.get("reason"):
                continue
            by_reason.setdefault(entry["reason"], []).append(source)
        return [f"- evidence {self.style.names(sources)}: {reason}" for reason, sources in by_reason.items()]

    def _diagnostic(self, record: dict[str, Any]) -> str:
        name = self.style.name
        targets = self._targets(record["targets"])
        if "from_kind" in record:
            change = f"turns {name(record['from_kind'])} into {name(record['to_kind'])}"
        else:
            change = f"adds {name(record['to_kind'])}"
        return f"- widened by {name(record['code'])} ({name(record['source'])}): {change} for {targets}"

    def _stage_name(self, stage: dict[str, Any]) -> str:
        name = self.style.name(stage["stage"])
        if stage["passed"]:
            return f"{name} for a target that passed"
        return f"{name} after a full pass" if stage["full_pass"] else name

    def _outcome(self, stage: dict[str, Any], outcome: dict[str, Any]) -> str:
        names = self.style.names
        words = self.OUTCOME_WORDS[outcome["outcome"]]
        if outcome["later"]:
            words += f" to {names(outcome['later'])}" if outcome["outcome"] == "deferred" else ", the rest later"
        if outcome["rows"]:
            words += f" by {names(outcome['rows'])}"
        return f"- {self._stage_name(stage)}: {words}: {self._targets(outcome['targets'])}"

    def _tests(self, tests: dict[str, Any]) -> list[str]:
        name = self.style.name
        lines = ["**Tests**", "", self._admission(tests)]
        if tests["independent_unit"] is not None:
            independent = name("[units] independent")
            lines.append(f"- {independent}: no other unit imports {name(tests['independent_unit'])}")
        lines += self._evidence(tests["evidence"])
        lines += [self._diagnostic(record) for record in tests["diagnostics"]]
        for obligation in tests["obligations"]:
            lines.append(f"- {name(obligation['kind'])}: {self._targets(obligation['targets'])}")
        for stage in tests["stages"]:
            if not stage["outcomes"]:
                lines.append(f"- {self._stage_name(stage)}: runs nothing")
            lines += [self._outcome(stage, outcome) for outcome in stage["outcomes"]]
        for row, decision in tests["rows"].items():
            if decision["why"]:
                lines.append(f"- {name(row)}: {decision['why']}")
        return lines

    def lines(self) -> list[str]:
        heading = f"### {self.style.name(self.explanation['path'])}"
        return [heading, "", *self._lanes(self.explanation["lanes"]), "", *self._tests(self.explanation["tests"])]


class LanesReport:
    """Builds lanes.json: the same inputs give the same bytes."""

    def __init__(
        self, engine: LaneEngine, facts: LaneFacts, head: str | None, digest: str, version: str | None
    ) -> None:
        self.engine = engine
        self.facts = facts
        self.head = head
        self.digest = digest
        # The postmono version that wrote the file, for audits. No decision reads it.
        self.version = version

    def build(self, files: list[str], deleted: frozenset[str], per_file: bool) -> dict[str, Any]:
        answer = self.engine.answer(files, deleted)
        universe = self.engine.universe()
        # The evidence the change and its universe consulted, before the per-file runs consult more.
        read, missing = sorted(self.facts.read), sorted(self.facts.missing)
        # A widened answer claims the universe. Without a universe it is unknown, which is not the same claim.
        targets = list(answer.targets) if answer.targets is not None else universe
        report: dict[str, Any] = {
            "format": 1,
            "head": self.head,
            "policy_digest": self.digest,
            "postmono_version": self.version,
            "status": "enumerated" if targets is not None else "unknown",
            "targets": targets,
            "universe": universe,
            "widened": answer.targets is None,
            "unknown_reason": None if targets is not None else f"{answer.reason}; the universe cannot be enumerated",
            "evidence_read": read,
            "evidence_missing": missing,
            "tripwires": self._tripwires(files),
        }
        if per_file:
            report["files"] = [self._claim(file, deleted, universe) for file in files]
            report["per_file_evidence_missing"] = sorted(self.facts.missing)
        return report

    def _tripwires(self, files: list[str]) -> list[dict[str, Any]]:
        claims = []
        for file in files:
            claim = self.engine.tripwire_claim(file)
            if claim is not None:
                claims.append({"file": file, "claim": list(claim)})
        return claims

    def _claim(self, file: str, deleted: frozenset[str], universe: list[str] | None) -> dict[str, Any]:
        answer = self.engine.answer([file], deleted)
        claim: list[str] | str
        if answer.targets is not None:
            claim = list(answer.targets)
        else:
            claim = universe if universe is not None else "unknown"
        return {"file": file, "claim": claim, "widened": answer.targets is None}


class Cli:
    def __init__(self) -> None:
        self.parser = self._parser()

    def _parser(self) -> argparse.ArgumentParser:
        parser = argparse.ArgumentParser(prog="postmono", description="Plans which test suites a change needs.")
        commands = parser.add_subparsers(dest="command", required=True)
        pick = commands.add_parser("pick", help="write the test plan for a change")
        pick.add_argument("--root", type=Path, default=Path("."), help="repository root (default: .)")
        self._policy_arguments(pick)
        self._plan_argument(pick)
        pick.add_argument(
            "--evidence-dir",
            type=Path,
            help="where the evidence files sit, outside --root; without it every evidence file reads as missing",
        )
        pick.add_argument(
            "--require-stamps",
            action="store_true",
            help="read an evidence file without a head stamp as missing; needs --base and --head",
        )
        changes = pick.add_mutually_exclusive_group(required=True)
        changes.add_argument("--base", help="base revision; needs --head")
        changes.add_argument("--diff-file", type=Path, help="`git diff --name-status --no-renames` output")
        pick.add_argument("--head", help="head revision")
        stage = pick.add_mutually_exclusive_group(required=True)
        stage.add_argument("--facts", type=Path, help="facts.json from the job that resolves the stage")
        stage.add_argument("--stage", help="plan for this stage with full_pass false, for local runs")
        pick.add_argument("--out", type=Path, required=True, help="where to write plan.json")
        pick.add_argument("--explain", action="store_true", help="print the written plan")
        lanes = commands.add_parser("lanes", help="write the merge-queue lanes a change claims")
        lanes.add_argument("--root", type=Path, default=Path("."), help="repository root (default: .)")
        self._policy_arguments(lanes)
        lanes.add_argument("--files", type=Path, required=True, help="changed paths, one per line")
        lanes.add_argument("--evidence-dir", type=Path, help="where the lane fact files sit")
        lanes.add_argument("--head", help="read a fact stamped with another head as unknown")
        lanes.add_argument("--base", help="read a fact stamped with another base as unknown")
        lanes.add_argument(
            "--require-stamps",
            action="store_true",
            help="read a fact without a head stamp, or a diff fact without a base stamp, as unknown; needs --base and "
            "--head",
        )
        lanes.add_argument("--out", type=Path, required=True, help="where to write lanes.json")
        lanes.add_argument("--per-file", action="store_true", help="also write each file's claim alone")
        explain = commands.add_parser("explain", help="say which rules decide each path, and what each stage does")
        explain.add_argument("--root", type=Path, default=Path("."), help="repository root (default: .)")
        self._policy_arguments(explain)
        self._plan_argument(explain)
        explain.add_argument(
            "--evidence-dir",
            type=Path,
            help="where pick's evidence files sit, outside --root; without it every evidence file reads as missing",
        )
        explain.add_argument("--json", action="store_true", help="print JSON instead of text")
        explain.add_argument(
            "--steps", action="store_true", help="print every lane rule the path matched, not only the one that decides"
        )
        explain.add_argument("paths", nargs="+", metavar="path", help="a repo path, as git spells it")
        check = commands.add_parser("check", help="check the policy file")
        check.add_argument(
            "--root", type=Path, help="repository root; also checks that units exist and that globs match tracked files"
        )
        self._policy_arguments(check)
        self._plan_argument(check)
        compare = commands.add_parser(
            "compare", help="plan a branch's recent commits with two engines and report every plan that differs"
        )
        compare.add_argument("--root", type=Path, default=Path("."), help="the checkout whose history is replayed")
        compare.add_argument("--base", required=True, help="the newest commit to replay")
        compare.add_argument("--commits", type=positive, default=50, help="how many first-parent commits to replay")
        compare.add_argument("--old-engine", type=Path, required=True, help="the old postmono executable")
        compare.add_argument("--old-root", type=Path, required=True, help="the checkout the old engine plans in")
        compare.add_argument("--new-engine", type=Path, required=True, help="the new postmono executable")
        for side in ("old", "new"):
            policy = compare.add_mutually_exclusive_group(required=True)
            policy.add_argument(f"--{side}-model", type=Path, help=f"the model the {side} engine plans with")
            policy.add_argument(f"--{side}-config", type=Path, help=f"the policy file the {side} engine plans with")
        self._plan_argument(compare)
        compare.add_argument(
            "--jobs", type=positive, default=os.cpu_count() or 4, help="picks to run at once (default: the CPUs)"
        )
        gates = commands.add_parser("gates", help="check the CI path gates that [gates] names against the repo")
        gates.add_argument("--root", type=Path, default=Path("."), help="repository root (default: .)")
        self._policy_arguments(gates)
        gates.add_argument("--json", action="store_true", help="print JSON instead of text")
        gates.add_argument("--warn-only", action="store_true", help="print the findings but exit 0")
        instead = gates.add_mutually_exclusive_group()
        instead.add_argument(
            "--list-inputs",
            action="store_true",
            help="print the paths and globs of the files the command reads, and check nothing",
        )
        instead.add_argument(
            "--sparse",
            metavar="WORKFLOW:JOB",
            help="print a non-cone sparse set from the gate of the job's [[gates.sparse]] rule, and check nothing",
        )
        return parser

    def _policy_arguments(self, command: argparse.ArgumentParser) -> None:
        policy = command.add_mutually_exclusive_group()
        policy.add_argument("--config", type=Path, help="policy file (default: <root>/postmono.toml)")
        policy.add_argument("--model", type=Path, help="a model built from the policy file, as JSON")

    def _plan_argument(self, command: argparse.ArgumentParser) -> None:
        command.add_argument("--plan", help="plan with the [plans.<id>] table of the policy instead of its main tables")

    def _policy_path(self, args: argparse.Namespace) -> Path:
        return args.model or args.config or (args.root or Path(".")) / "postmono.toml"

    def _config(self, args: argparse.Namespace) -> Config:
        plan = getattr(args, "plan", None)
        if args.model is not None:
            return ConfigReader(args.model).read_model(plan)
        return ConfigReader(self._policy_path(args)).read(plan)

    def _lane_model(self, args: argparse.Namespace) -> LaneModel | None:
        """The [lanes] table, or None when the policy has none."""
        return LaneModelReader(self._policy_path(args)).read_declared(model=args.model is not None)

    def _version(self) -> str | None:
        """The installed postmono version, or None when the package metadata is not there to read."""
        try:
            return metadata.version("postmono")
        except metadata.PackageNotFoundError:
            return None

    def _check_units(self, config: Config, root: Path, where: str) -> None:
        """Refuses a row that names a unit with no directory. `where` names the plan first, as its parse errors do."""
        checker = ConfigChecker(config)
        try:
            inventory = Inventory.scan(root, config)
            checker.check_units(inventory.ids)
            checker.check_unit_ids([unit.directory for unit in inventory.units])
        except ConfigError as error:
            raise ConfigError(f"{where}{error}") from error

    def _stale_findings(
        self, configs: dict[str, Config], lanes: LaneModel | None, settings: CheckSettings, root: Path, whole: bool
    ) -> list[str]:
        """What the policies, by the label of their plan, and the lanes name that no tracked file needs."""
        tracked = TrackedFiles().under(root)
        if tracked is None:
            message = f"could not list the files git tracks under {root}, so no glob was matched against them"
            if settings.blocking:
                raise InputError(message)
            return [message]
        globs = UnmatchedGlobs(tracked, settings.unmatched_ok)
        found = [f"{where}{finding}" for where, config in configs.items() for finding in globs.planner(config)]
        if lanes is not None:
            found += globs.lanes(lanes) + ShadowedRows(lanes).findings()
        return found + globs.unneeded(whole)

    def _check(self, args: argparse.Namespace) -> int:
        config = self._config(args)
        where = "" if args.plan is None else f"[plans.{args.plan}] "
        configs = {where: config}
        policy = PolicyFile(self._policy_path(args), model=args.model is not None)
        settings = CheckSettingsReader().read(policy.data())
        lanes: LaneModel | None = None
        whole = False
        # A plan holds neither lanes nor gates: those are the main policy's, which a run without --plan checks.
        if args.plan is None:
            # A broken [lanes] table makes `lanes` exit 2 and the merge queue claim every lane, so check refuses it.
            lanes = self._lane_model(args)
            # A broken [gates] table makes `gates` exit 2, so check refuses it too. Its labels name each plan's glob
            # lists, so this reads every plan that names no builder of its own, and checks those plans as well.
            policy.settings([label for label, _ in policy.path_globs(config)])
            plans = policy.plans()
            configs.update({f"[plans.{plan_id}] ": plan for plan_id, plan in plans.items()})
            # The globs of a plan with a builder of its own are not all in this file.
            whole = len(plans) == len(policy.data().get("plans", {}))
        findings: list[str] = []
        if args.root is not None:
            for label, checked in configs.items():
                self._check_units(checked, args.root, label)
            findings = self._stale_findings(configs, lanes, settings, args.root, whole)
        prefix = "postmono: " if settings.blocking else "postmono: warning: "
        for finding in findings:
            sys.stderr.write(f"{prefix}{finding}\n")
        checked_policy = f"{self._policy_path(args)} {where}".rstrip()
        if findings and settings.blocking:
            sys.stdout.write(f"{checked_policy}: failed by [check] blocking, findings: {len(findings)}\n")
            return EXIT_FINDINGS
        sys.stdout.write(f"{checked_policy}: ok\n")
        return 0

    def _compare(self, args: argparse.Namespace) -> int:
        old_policy = args.old_model or args.old_config
        new_policy = args.new_model or args.new_config
        old = Engine(
            args.old_engine.resolve(),
            old_policy.resolve(),
            args.old_root.resolve(),
            args.old_model is not None,
            args.plan,
        )
        new = Engine(
            args.new_engine.resolve(), new_policy.resolve(), args.root.resolve(), args.new_model is not None, args.plan
        )
        try:
            report = EngineComparison(args.root, args.base, args.commits, old, new, args.jobs).compare()
        except subprocess.CalledProcessError as error:
            raise InputError(f"git failed: {error.stderr.strip()}") from error
        sys.stdout.write("\n".join(report.lines()) + "\n")
        return 0 if report.passed() else EXIT_DIFFERS

    def run(self, argv: list[str]) -> int:
        args = self.parser.parse_args(argv)
        try:
            if args.command == "check":
                return self._check(args)
            if args.command == "lanes":
                return self._lanes(args)
            if args.command == "explain":
                return self._explain(args)
            if args.command == "compare":
                return self._compare(args)
            if args.command == "gates":
                command = GatesCommand(args.root, self._policy_path(args), args.model is not None)
                if args.list_inputs:
                    return command.list_inputs(sys.stdout, args.json)
                if args.sparse is not None:
                    return command.suggest_sparse(args.sparse, sys.stdout, args.json)
                return command.run(sys.stdout, args.json, args.warn_only)
            return self._pick(args)
        except (ConfigError, InputError) as error:
            sys.stderr.write(f"postmono: {error}\n")
            return EXIT_NO_PLAN

    def _stamped_revisions(self, root: Path, head: str | None, base: str | None) -> tuple[str, str]:
        """The full SHAs of --head and --base, for a run that requires stamps."""
        if head is None or base is None:
            raise InputError("--require-stamps needs --base and --head, since the file list names no revision")
        revision_reader = RevisionReader()
        head_sha, base_sha = revision_reader.sha(root, head), revision_reader.sha(root, base)
        # Deletions are read from the tree under --root, so a checkout of another commit would claim for another tree.
        if revision_reader.sha(root, "HEAD") != head_sha:
            raise InputError(f"--root has not checked out --head {head_sha}, so its files are another tree's")
        return head_sha, base_sha

    def _lane_inventory(self, root: Path, model: LaneModel) -> Inventory:
        """The units `[units] glob` finds under `root`, as `pick` lists them. Unlike `pick`, lanes never falls back to
        the directories on disk: a queue decision needs git's word on which units the tree holds."""
        tracked = TrackedFiles().under(root)
        if not tracked:
            raise InputError(f"git lists no tracked file under {root}, so the units of [units] cannot be listed")
        return Inventory.discover(Inventory.directories(root, model.unit_globs), tracked, frozenset(), model.unit_ids)

    def _lanes(self, args: argparse.Namespace) -> int:
        root: Path = args.root
        head, base = args.head, args.base
        if args.require_stamps:
            head, base = self._stamped_revisions(root, head, base)
        model = self._lane_model(args)
        if model is None:
            raise ConfigError("the policy has no [lanes] table")
        files = ChangeReader().from_paths(args.files)
        facts = LaneFacts(model, args.evidence_dir, head, base, args.require_stamps)
        engine = LaneEngine(model, facts, self._lane_inventory(root, model))
        # A path the head tree no longer holds was deleted or renamed away.
        deleted = frozenset(file for file in files if not (root / file).exists())
        report = LanesReport(engine, facts, head, model.digest, self._version()).build(files, deleted, args.per_file)
        args.out.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")
        return 0

    def _explain(self, args: argparse.Namespace) -> int:
        for path in args.paths:
            # The same paths `lanes --files` refuses: any other spelling would match no rule.
            if not is_repo_path(path) or any(ord(char) < 32 or ord(char) == 127 for char in path):
                raise InputError(f"path {path!r} is no relative path inside the repo")
        root: Path = args.root
        config = self._config(args)
        # The lanes cover the whole repo, so they belong to the main policy and not to a plan.
        model = self._lane_model(args) if args.plan is None else None
        inventory = Inventory.scan(root, config)
        lanes = None if model is None else LaneExplainer(model, NameStyle(markdown=not args.json), inventory)
        files = EvidenceDirectory(args.evidence_dir, root).read(config)
        reader = EvidenceReader(files, Revisions(base=None, head=None), require_stamps=False)
        stages = StageExplainer(config, inventory, reader)
        explainer = PathExplainer(lanes, stages)
        explanations = [explainer.explain(path) for path in args.paths]
        if args.json:
            sys.stdout.write(json.dumps(explanations, indent=2, sort_keys=True) + "\n")
            return 0
        blocks = [
            "\n".join(ExplainMarkdown(explanation, args.steps, args.plan).lines()) for explanation in explanations
        ]
        sys.stdout.write("\n\n".join(blocks) + "\n")
        return 0

    def _pick(self, args: argparse.Namespace) -> int:
        root: Path = args.root
        if args.require_stamps and args.base is None:
            raise InputError("--require-stamps needs --base and --head, since a diff file names no revision")
        config = self._config(args)
        revisions = Revisions(base=None, head=None)
        if args.base is not None:
            if args.head is None:
                raise InputError("--base needs --head")
            # Resolved first, so git diff only ever gets full SHAs and never a value it would read as an option.
            revision_reader = RevisionReader()
            base, head = revision_reader.sha(root, args.base), revision_reader.sha(root, args.head)
            # Units come from the directories under --root, so a checkout of another commit would plan another tree.
            if args.require_stamps and revision_reader.sha(root, "HEAD") != head:
                raise InputError(f"--root has not checked out --head {head}, so its units are another tree's")
            changes = ChangeReader().from_git(root, base, head)
            revisions = Revisions(base=base, head=head)
        else:
            changes = ChangeReader().from_file(args.diff_file)
        if args.facts:
            facts_reader = FactsReader()
            facts = facts_reader.from_file(args.facts)
            facts_reader.check_head(facts, revisions, args.require_stamps)
        else:
            facts = FactsReader().for_stage(args.stage)
        files = EvidenceDirectory(args.evidence_dir, root).read(config)
        evidence = EvidenceReader(files, revisions, args.require_stamps).read(config, changes)
        plan = Planner(config, Inventory.scan(root, config), changes, evidence, facts).plan()
        args.out.write_text(Planner.text(plan))
        if args.explain:
            sys.stdout.write("\n".join(PlanExplainer(plan).lines()) + "\n")
        return 0


def main() -> None:
    sys.exit(Cli().run(sys.argv[1:]))
