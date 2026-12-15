"""`postmono gates`: reads the CI files, the policy and the manifests of a repo, runs the checks `[gates]` turns on,
and prints the findings.

CI files are YAML, which the standard library cannot read, so this command reads them with PyYAML, from the `gates`
extra. It loads PyYAML only when it runs, so the planner and every other command stay on the standard library.
"""

import json
import tomllib
import importlib
from pathlib import Path
from types import ModuleType
from typing import Any, TextIO

from postmono.config import Config, ConfigError, ConfigReader
from postmono.inputs import InputError, TrackedFiles
from postmono.lanes_model import LaneModelReader
from postmono.pathgates.checks import Finding, GateChecks, GateInputs
from postmono.pathgates.settings import CRATE_CLOSURE, GateSettings, GateSettingsReader
from postmono.pathgates.sources import GateSources
from postmono.pathgates.tracked import TrackedPaths

EXIT_FINDINGS = 1
MANIFEST = "Cargo.toml"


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

    def config(self) -> Config:
        reader = ConfigReader(self.path)
        return reader.read_model() if self.model else reader.read()

    def path_globs(self, config: Config) -> tuple[tuple[str, tuple[str, ...]], ...]:
        """The glob lists of the policy and of its `[lanes]` table, each label once."""
        lanes = LaneModelReader(self.path).read_declared(model=self.model)
        lane_globs = lanes.path_globs if lanes is not None else ()
        return tuple(dict.fromkeys((*config.path_globs, *lane_globs)))

    def settings(self, labels: list[str]) -> GateSettings | None:
        return GateSettingsReader(labels).read(self.data())


class YamlReader:
    """Parses YAML with PyYAML, which the `gates` extra installs."""

    def __init__(self) -> None:
        self.yaml = self._module()

    @staticmethod
    def _module() -> ModuleType:
        try:
            return importlib.import_module("yaml")
        except ImportError as error:
            raise InputError("postmono gates reads YAML with PyYAML; install postmono[gates]") from error

    def text(self, text: str) -> object:
        """The parsed text, or None when it is no YAML."""
        try:
            return self.yaml.safe_load(text)
        except self.yaml.YAMLError:
            return None

    def file(self, path: Path) -> object:
        try:
            return self.yaml.safe_load(path.read_text())
        except (OSError, UnicodeDecodeError, self.yaml.YAMLError) as error:
            raise InputError(f"cannot read {path}: {error}") from error


class RepoFiles:
    """Reads the tracked files of the repo under `root`. A file git tracks but the checkout lacks cannot be checked,
    so it is an error, not a file to skip."""

    def __init__(self, root: Path, tracked: TrackedPaths, yaml: YamlReader) -> None:
        self.root = root
        self.tracked = tracked
        self.yaml = yaml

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

    def filters_file(self, path: str) -> object:
        """A filters file a step names, or None when the repo does not track it."""
        return self.parsed(path) if self.tracked.is_file(path) else None


class GatesReport:
    """Prints the findings as text or JSON, and gives the exit code."""

    def __init__(self, checks: tuple[str, ...], findings: list[Finding], warn_only: bool) -> None:
        self.checks = checks
        self.findings = findings
        self.warn_only = warn_only

    def write(self, out: TextIO, as_json: bool) -> None:
        if as_json:
            report = {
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
        suffix = "; warn only, so the exit code is 0" if self.warn_only else ""
        return f"postmono gates: {len(self.findings)} findings ({by_check}){suffix}"

    def exit_code(self) -> int:
        return EXIT_FINDINGS if self.findings and not self.warn_only else 0


class GatesCommand:
    def __init__(self, root: Path, policy: Path, model: bool) -> None:
        self.root = root
        self.policy = PolicyFile(policy, model)

    def _policy_source(self) -> str:
        """The policy file as a repo path when it lies under the root, so a finding names the file to edit."""
        try:
            return self.policy.path.resolve().relative_to(self.root.resolve()).as_posix()
        except ValueError:
            return str(self.policy.path)

    def inputs(self) -> GateInputs:
        config = self.policy.config()
        policy_globs = self.policy.path_globs(config)
        settings = self.policy.settings([label for label, _ in policy_globs])
        if settings is None:
            raise ConfigError(f"{self.policy.path} has no [gates] table")
        listed = TrackedFiles().under(self.root)
        if not listed:
            raise InputError(f"git lists no tracked file under {self.root}, so no path can be checked")
        tracked = TrackedPaths(listed)
        files = RepoFiles(self.root, tracked, YamlReader())
        workflows = {path: files.parsed(path) for path in tracked.files if settings.workflows.match(path)}
        actions = {path: files.parsed(path) for path in tracked.files if settings.actions.match(path)}
        syntax = settings.syntax(files.yaml.text, files.filters_file)
        glob_files = {
            glob_file.path: files.parsed(glob_file.path)
            for glob_file in settings.glob_files
            if tracked.is_file(glob_file.path)
        }
        manifests = {}
        if CRATE_CLOSURE in settings.checks:
            manifests = {path: files.text(path) for path in tracked.files_named(MANIFEST)}
        return GateInputs(
            settings=settings,
            tracked=tracked,
            sources=GateSources(workflows, actions, syntax),
            policy_source=self._policy_source(),
            policy_globs=policy_globs,
            glob_files=glob_files,
            manifests=manifests,
        )

    def run(self, out: TextIO, as_json: bool, warn_only: bool) -> int:
        inputs = self.inputs()
        report = GatesReport(inputs.settings.checks, GateChecks(inputs).findings(), warn_only)
        report.write(out, as_json)
        return report.exit_code()
