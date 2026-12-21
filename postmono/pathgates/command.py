"""`postmono gates`: reads the CI files, the policy and the manifests of a repo, runs the checks `[gates]` turns on,
and prints the findings.
"""

import re
import json
import tomllib
from pathlib import Path
from typing import Any, TextIO

import yaml

from postmono.config import TOP_LEVEL_KEYS, Config, ConfigError, ConfigReader
from postmono.inputs import InputError, TrackedFiles
from postmono.lanes_model import LaneModelReader
from postmono.pathgates.checks import Finding, GateChecks, GateInputs
from postmono.pathgates.settings import CRATE_CLOSURE, GateSettings, GateSettingsReader
from postmono.pathgates.sources import GateSources
from postmono.pathgates.sparse_suggestion import SparseSuggestion
from postmono.readers.cargo import CargoManifests
from postmono.tracked import TrackedPaths

EXIT_FINDINGS = 1
MANIFEST = "Cargo.toml"
# The policy file a model is built from, at the repo root.
POLICY_FILE = "postmono.toml"
# The tables that a policy without a main plan may hold: the gates, the settings of `postmono check`, and `[plans]`,
# which holds policies of their own, which the gates read beside the main one.
STANDALONE_TABLES = ("gates", "check", "plans")
# The tables of a policy that the planner reads, and `[model]`, which names the builder of one.
PLANNER_TABLES = (*(key for key in TOP_LEVEL_KEYS if key not in STANDALONE_TABLES), "model")


class PolicyFile:
    """The policy file, or a model built from it, read whole: the planner's tables, the lanes and `[gates]`."""

    def __init__(self, path: Path, model: bool) -> None:
        self.path = path
        self.model = model

    def data(self) -> dict[str, Any]:
        try:
            raw = self.path.read_bytes()
            data = json.loads(raw) if self.model else tomllib.loads(raw.decode())
        except (OSError, ValueError) as error:
            raise ConfigError(f"cannot read {self.path}: {error}") from error
        if not isinstance(data, dict):
            raise ConfigError(f"{self.path} is not a JSON object")
        return data

    def gates_only(self) -> bool:
        """Whether the policy holds no table the planner reads, as for a repo that adopts only the path gates. Such a
        policy has no glob lists of its own, though its plans may, and `pick` and `check` refuse it without `--plan`.
        A key that is no policy table is refused here, since a misspelled `[gates]` would read as absent."""
        data = self.data()
        if any(key in data for key in PLANNER_TABLES):
            return False
        unknown = sorted(key for key in data if key not in STANDALONE_TABLES)
        if unknown:
            raise ConfigError(f"{self.path} has unknown keys {', '.join(unknown)}")
        return True

    def config(self) -> Config:
        reader = ConfigReader(self.path)
        return reader.read_model() if self.model else reader.read()

    def plans(self) -> dict[str, Config]:
        """Each plan by its id. A plan that names a `[model]` builder of its own is left out: its derived lists exist
        only in the model built from it."""
        reader = ConfigReader(self.path)
        data = self.data()
        plans: dict[str, Config] = {}
        for plan_id in reader.plan_ids(data):
            if reader.plan_builder(data, plan_id) is not None:
                continue
            plans[plan_id] = reader.read_model(plan_id) if self.model else reader.read(plan_id)
        return plans

    def plan_globs(self) -> tuple[tuple[str, tuple[str, ...]], ...]:
        """The glob lists of each plan, labeled `[plans.<id>] <label>`."""
        return tuple(labeled for plan in self.plans().values() for labeled in plan.path_globs)

    def path_globs(self, config: Config | None) -> tuple[tuple[str, tuple[str, ...]], ...]:
        """The glob lists of the main policy, of its `[lanes]` table and of its plans, each label once. A gates-only
        policy has no main policy and no lanes."""
        if config is None:
            return self.plan_globs()
        lanes = LaneModelReader(self.path).read_declared(model=self.model)
        lane_globs = lanes.path_globs if lanes is not None else ()
        return tuple(dict.fromkeys((*config.path_globs, *lane_globs, *self.plan_globs())))

    def settings(self, labels: list[str]) -> GateSettings | None:
        return GateSettingsReader(labels).read(self.data())


class YamlReader:
    """Parses YAML with PyYAML.

    PyYAML reads YAML 1.1, where a bare `on`, `off`, `yes` or `no` is a boolean. GitHub Actions, Depot CI and the
    paths-filter actions read them as strings, so a filter output named `off` or a path named `yes` keeps its name: only
    `true` and `false` are booleans here.
    """

    BOOL = "tag:yaml.org,2002:bool"
    YAML_1_2_BOOL = r"^(?:true|True|TRUE|false|False|FALSE)$"

    def __init__(self) -> None:
        self.loader = self._loader()

    def _loader(self) -> type:
        loader = type("CiLoader", (yaml.SafeLoader,), {})
        loader.yaml_implicit_resolvers = {
            first: [(tag, pattern) for tag, pattern in resolvers if tag != self.BOOL]
            for first, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
        }
        loader.add_implicit_resolver(self.BOOL, re.compile(self.YAML_1_2_BOOL), list("tTfF"))
        return loader

    def text(self, text: str) -> object:
        """The parsed text of a `filters: |` block. A block that is no YAML would leave its step unchecked, so it is an
        error, as an unreadable file is."""
        try:
            return yaml.load(text, Loader=self.loader)
        except yaml.YAMLError as error:
            first = text.strip().splitlines()[0] if text.strip() else ""
            raise InputError(f"cannot read the `filters` block that starts {first!r}: {error}") from error

    def file(self, path: Path) -> object:
        try:
            return yaml.load(path.read_text(), Loader=self.loader)
        except (OSError, UnicodeDecodeError, yaml.YAMLError) as error:
            raise InputError(f"cannot read {path}: {error}") from error


class RepoFiles:
    """Reads the tracked files of the repo under `root`. A file git tracks but the checkout lacks cannot be checked,
    so it is an error, not a file to skip."""

    def __init__(self, root: Path, tracked: TrackedPaths, yaml_reader: YamlReader) -> None:
        self.root = root
        self.tracked = tracked
        self.yaml = yaml_reader

    def text(self, path: str) -> str:
        try:
            return (self.root / path).read_text()
        except (OSError, UnicodeDecodeError) as error:
            raise InputError(f"cannot read {path} under {self.root}: {error}") from error

    def parsed(self, path: str) -> object:
        """A tracked TOML, JSON or YAML file, parsed by its suffix."""
        suffix = Path(path).suffix
        if suffix not in (".toml", ".json"):
            return self.yaml.file(self.root / path)
        try:
            text = self.text(path)
            return tomllib.loads(text) if suffix == ".toml" else json.loads(text)
        except ValueError as error:
            raise InputError(f"cannot read {path} under {self.root}: {error}") from error

    def filters_files(self, sources: GateSources) -> dict[str, object]:
        """Each filters file a step of `sources` names that the repo tracks, parsed once. A file it does not track
        gives the step no outputs, and the dead-glob check reports its path."""
        named = {file.path for step in sources.filter_steps() for file, _ in step.files}
        return {path: self.parsed(path) for path in sorted(named) if self.tracked.is_file(path)}

    def manifests(self) -> dict[str, str]:
        """The text of every tracked Cargo.toml. One that does not parse would drop its crate's edges from the graph,
        so the closure check could pass a gate it never checked."""
        texts = {path: self.text(path) for path in self.tracked.files_named(MANIFEST)}
        unreadable = CargoManifests(texts).unreadable
        if unreadable:
            raise InputError(f"cannot parse {', '.join(unreadable)} under {self.root}, so no crate closure is checked")
        return texts


class GatesReport:
    """Prints the findings as text or JSON, and gives the exit code: 1 for a finding of a blocking check, unless the
    run is warn-only."""

    def __init__(self, settings: GateSettings, findings: list[Finding], warn_only: bool) -> None:
        self.checks = settings.checks
        self.blocking = tuple(check for check in self.checks if settings.blocks(check) and not warn_only)
        self.findings = findings
        self.warn_only = warn_only

    def write(self, out: TextIO, as_json: bool) -> None:
        if as_json:
            report = {
                "blocking": list(self.blocking),
                "checks": list(self.checks),
                "findings": [finding.as_dict() for finding in self.findings],
                "warn_only": self.warn_only,
            }
            out.write(json.dumps(report, indent=2, sort_keys=True) + "\n")
            return
        for finding in self.findings:
            out.write(finding.line() + "\n")
        out.write(self.summary() + "\n")

    def summary(self) -> str:
        if not self.findings:
            return f"postmono gates: no findings ({', '.join(self.checks) or 'no check on'})"
        counts = {check: sum(finding.check == check for finding in self.findings) for check in self.checks}
        by_check = ", ".join(f"{check} {count}" for check, count in counts.items() if count)
        warning = [check for check, count in counts.items() if count and check not in self.blocking]
        if self.warn_only:
            suffix = "; warn only, so the exit code is 0"
        elif warning and len(warning) == len([count for count in counts.values() if count]):
            suffix = f"; {', '.join(warning)} only warn, so the exit code is 0"
        elif warning:
            suffix = f"; {', '.join(warning)} only warn"
        else:
            suffix = ""
        noun = "finding" if len(self.findings) == 1 else "findings"
        return f"postmono gates: {len(self.findings)} {noun} ({by_check}){suffix}"

    def exit_code(self) -> int:
        return EXIT_FINDINGS if any(finding.check in self.blocking for finding in self.findings) else 0


class GatesCommand:
    def __init__(self, root: Path, policy: Path, model: bool) -> None:
        self.root = root
        self.policy = PolicyFile(policy, model)

    def _policy_source(self) -> str:
        """The policy file as a repo path when it lies under the root, so a finding names the file to edit.

        A built model is written outside the repo, often to a temporary file, and a finding there names nothing to
        edit. Its globs come from the policy file the model was built from, so a finding names that file.
        """
        path = self.policy.path
        if self.policy.model and (self.root / POLICY_FILE).is_file():
            path = self.root / POLICY_FILE
        try:
            return path.resolve().relative_to(self.root.resolve()).as_posix()
        except ValueError:
            return str(path)

    def _settings(self) -> tuple[tuple[tuple[str, tuple[str, ...]], ...], GateSettings]:
        """The policy's glob lists and its `[gates]` settings."""
        policy_globs = self.policy.path_globs(None if self.policy.gates_only() else self.policy.config())
        settings = self.policy.settings([label for label, _ in policy_globs])
        if settings is None:
            raise ConfigError(f"{self.policy.path} has no [gates] table")
        return policy_globs, settings

    def _ci_files(self, settings: GateSettings) -> tuple[RepoFiles, dict[str, object], dict[str, object]]:
        """The repo's files, and its parsed workflows and actions by path."""
        listed = TrackedFiles().under(self.root)
        if not listed:
            raise InputError(f"git lists no tracked file under {self.root}, so no path can be checked")
        files = RepoFiles(self.root, TrackedPaths(listed), YamlReader())
        workflows = {path: files.parsed(path) for path in files.tracked.files if settings.workflows.match(path)}
        actions = {path: files.parsed(path) for path in files.tracked.files if settings.actions.match(path)}
        return files, workflows, actions

    @staticmethod
    def _unloaded(
        settings: GateSettings, files: RepoFiles, workflows: dict[str, object], actions: dict[str, object]
    ) -> GateSources:
        """The gates read without their filters files, which is enough to find the files the steps name."""
        return GateSources(workflows, actions, settings.syntax(files.yaml.text, lambda path: None))

    def inputs(self) -> GateInputs:
        policy_globs, settings = self._settings()
        files, workflows, actions = self._ci_files(settings)
        tracked = files.tracked
        # The steps name their filters files, so a first read without files finds them, and the checks then read them
        # from memory, each once.
        unloaded = self._unloaded(settings, files, workflows, actions)
        syntax = settings.syntax(files.yaml.text, files.filters_files(unloaded).get)
        glob_files = {
            glob_file.path: files.parsed(glob_file.path)
            for glob_file in settings.glob_files
            if tracked.is_file(glob_file.path)
        }
        manifests = files.manifests() if CRATE_CLOSURE in settings.checks else {}
        return GateInputs(
            settings=settings,
            tracked=tracked,
            sources=GateSources(workflows, actions, syntax),
            policy_source=self._policy_source(),
            policy_globs=policy_globs,
            glob_files=glob_files,
            manifests=manifests,
        )

    def input_paths(self) -> list[str]:
        """The files the command reads, as repo paths and policy globs: the policy file, the workflow and action globs,
        each filters file a step names, each `[[gates.globs]]` file, and every Cargo.toml while `crate_closure` runs. A
        new filters file is named in a workflow, which a glob here already covers. The checks also read which files
        git tracks, so a change that only adds or deletes other files can change a finding without touching these."""
        _, settings = self._settings()
        unloaded = self._unloaded(settings, *self._ci_files(settings))
        filters_files = sorted({file.path for step in unloaded.filter_steps() for file, _ in step.files})
        manifests = [f"**/{MANIFEST}"] if CRATE_CLOSURE in settings.checks else []
        return list(
            dict.fromkeys(
                [
                    self._policy_source(),
                    *settings.workflows.patterns,
                    *settings.actions.patterns,
                    *filters_files,
                    *(glob_file.path for glob_file in settings.glob_files),
                    *manifests,
                ]
            )
        )

    def list_inputs(self, out: TextIO, as_json: bool) -> int:
        paths = self.input_paths()
        if as_json:
            out.write(json.dumps({"inputs": paths}, indent=2) + "\n")
        else:
            out.write("".join(f"{path}\n" for path in paths))
        return 0

    def suggest_sparse(self, target: str, out: TextIO, as_json: bool) -> int:
        """Prints a non-cone sparse set for the job `<workflow>:<job>` names, from the gate its `[[gates.sparse]]` rule
        names, so a job that adopts the check can start from a set that holds."""
        workflow, _, job = target.rpartition(":")
        if not workflow or not job:
            raise ConfigError(
                f"--sparse takes <workflow>:<job>, such as .github/workflows/ci.yml:build, not {target!r}"
            )
        inputs = self.inputs()
        rule = next((rule for rule in inputs.settings.sparse if (rule.workflow, rule.job) == (workflow, job)), None)
        if rule is None:
            raise ConfigError(
                f"[gates] has no [[gates.sparse]] rule for job '{job}' of {workflow}; add one that names the gate "
                "that starts the job"
            )
        gates, problems = GateChecks(inputs).sparse_gates(rule)
        if problems:
            raise ConfigError(f"the [[gates.sparse]] rule for job '{job}' of {workflow} {'; '.join(problems)}")
        actions = inputs.sources.job_checkouts(workflow, job).actions
        lines = SparseSuggestion(gates, rule.tooling, actions).lines()
        if as_json:
            out.write(json.dumps({"workflow": workflow, "job": job, "entries": lines}, indent=2) + "\n")
        else:
            out.write("".join(f"{line}\n" for line in lines))
        return 0

    def run(self, out: TextIO, as_json: bool, warn_only: bool) -> int:
        inputs = self.inputs()
        report = GatesReport(inputs.settings, GateChecks(inputs).findings(), warn_only)
        report.write(out, as_json)
        return report.exit_code()
