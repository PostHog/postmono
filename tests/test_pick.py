import os
import re
import sys
import json
import shutil
import hashlib
import tomllib
import functools
import subprocess
from pathlib import Path, PurePosixPath
from typing import Any

import pytest

from postmono.cli import EXIT_NO_PLAN, Cli, PlanExplainer
from postmono.config import Config, ConfigError, ConfigReader
from postmono.globs import GlobSet
from postmono.inputs import (
    ChangeReader,
    ChangeSet,
    EvidenceFile,
    EvidenceReader,
    FactsReader,
    InputError,
    Inventory,
    Revisions,
    TrackedFiles,
    WatchedAnswerReader,
)
from postmono.planner import Cause, Planner
from tests.helpers import git

TESTS = Path(__file__).parent
MODEL_REPO = TESTS / "model_monorepo"
CASES_FILE = TESTS / "cases.json"
EXPECTED_FILE = TESTS / "expected.json"
CASES: dict[str, dict[str, Any]] = json.loads(CASES_FILE.read_text())
CORE = TESTS.parent / "postmono"
# Listed once: no case changes the model monorepo's tree.
MODEL_TRACKED = TrackedFiles().under(MODEL_REPO)

# A case names only the evidence it changes. Every other file takes this default, and null removes it.
DEFAULT_EVIDENCE: dict[str, Any] = {
    "graph.json": {
        "format": 1,
        "complete": True,
        "covers": ["**/*.py"],
        "units": {
            "alpha": {"isolated": False, "watched": []},
            "beta": {"isolated": False, "watched": []},
            "gamma": {"isolated": True, "watched": ["apps/gamma/api.py"]},
            "delta": {"isolated": True, "watched": ["libs/delta/api.py"]},
        },
        "imports": {"alpha": ["delta"], "beta": ["alpha", "gamma"]},
    },
    "chooser.json": {
        "format": 1,
        "status": "ok",
        "full_run": [],
        "sees_cascades": True,
        "subset": {"fast": ["shared/test_core.py"]},
        "units": [],
    },
    "links.json": {"format": 1, "links": []},
}


# The model policy's unit globs, for a case that adds `[units] ids` after them.
GLOB_WITH = 'glob = ["apps/*", "libs/*"]\n'


def edited_policy(config: Path, edits: list[list[str]], workdir: Path) -> Path:
    """A copy of the policy with each `[old, new]` edit applied once. A case that needs a policy key the model policy
    lacks edits a copy, since any change to the model policy itself moves the config digest of every reviewed plan."""
    text = config.read_text()
    for old, new in edits:
        assert old in text, f"policy edit finds no {old!r}"
        text = text.replace(old, new, 1)
    edited = workdir / "postmono.toml"
    edited.write_text(text)
    return edited


@functools.cache
def model_inventory(
    unit_globs: tuple[str, ...], suite_ids: frozenset[str], ids: tuple[tuple[str, str], ...]
) -> Inventory:
    """The model monorepo's units, listed once per unit globs, suites and ids: no case changes its tree."""
    directories = [
        directory.relative_to(MODEL_REPO).as_posix()
        for pattern in unit_globs
        for directory in sorted(MODEL_REPO.glob(pattern))
        if directory.is_dir()
    ]
    return Inventory.discover(directories, MODEL_TRACKED, suite_ids, dict(ids))


class CaseRun:
    """One case against the model monorepo. `plan` decides in memory, as the core does; `pick` runs the command on
    files, as CI does."""

    def __init__(
        self,
        case: dict[str, Any],
        workdir: Path,
        config: Path = MODEL_REPO / "postmono.toml",
        model_path: Path | None = None,
    ) -> None:
        self.case = case
        self.workdir = workdir
        self.model_path = model_path
        workdir.mkdir(parents=True, exist_ok=True)
        self.config = edited_policy(config, case["policy_edits"], workdir) if "policy_edits" in case else config
        evidence = {**DEFAULT_EVIDENCE, **self.case.get("evidence", {})}
        self.evidence = {name: json.dumps(content) for name, content in evidence.items() if content is not None}
        self.diff = "".join(line + "\n" for line in self.case["diff"])

    def facts(self, stage: str | None = None, full_pass: bool | None = None) -> dict[str, Any]:
        if "facts" in self.case:
            facts = self.case["facts"]
        else:
            facts = {"stage": self.case["stage"], "full_pass": False, "skips": {}, "stage_source": "test"}
        if stage is not None:
            facts = {**facts, "stage": stage}
        if full_pass is not None:
            facts = {**facts, "full_pass": full_pass}
        return facts

    @functools.cached_property
    def policy(self) -> Config:
        plan = self.case.get("plan")
        if self.model_path is not None:
            return ConfigReader(self.model_path).read_model(plan)
        return ConfigReader(self.config).read(plan)

    def stages(self) -> list[dict[str, Any]]:
        """The `[[stages]]` tables of the policy the case plans with: the model's, or those of the plan it names."""
        data = tomllib.loads(self.config.read_text())
        if "plan" in self.case:
            data = data["plans"][self.case["plan"]]
        return data["stages"]

    def plan(
        self,
        stage: str | None = None,
        full_pass: bool | None = None,
        revisions: Revisions | None = None,
        require_stamps: bool = False,
    ) -> tuple[dict[str, Any], str]:
        """The plan and its text, from the case's inputs in memory. Without `revisions` it plans a diff file, which
        names no revision."""
        config = self.policy
        revisions = revisions or Revisions(base=None, head=None)
        facts_reader = FactsReader()
        facts = facts_reader.from_bytes(json.dumps(self.facts(stage, full_pass)).encode(), "facts.json")
        # A case without facts plans as `--stage` does, with no head to compare.
        if "facts" in self.case:
            facts_reader.check_head(facts, revisions, require_stamps)
        files = {name: EvidenceFile(text.encode()) for name, text in self.evidence.items()}
        changes = ChangeReader().from_text(self.diff)
        evidence = EvidenceReader(files, revisions, require_stamps).read(config, changes)
        suite_ids = frozenset(suite.id for suite in config.suites)
        inventory = model_inventory(config.unit_globs, suite_ids, tuple(sorted(config.unit_ids.items())))
        plan = Planner(config, inventory, changes, evidence, facts).plan()
        return plan, Planner.text(plan)

    def pick(self, stage: str | None = None, full_pass: bool | None = None) -> tuple[dict[str, Any], bytes]:
        """The plan `postmono pick` writes from the case's inputs in files."""
        for name, text in self.evidence.items():
            (self.workdir / name).write_text(text)
        (self.workdir / "diff.txt").write_text(self.diff)
        facts = self.facts(stage, full_pass)
        facts_file = self.workdir / f"facts-{facts['stage']}-{facts['full_pass']}.json"
        facts_file.write_text(json.dumps(facts))
        out = self.workdir / f"plan-{facts['stage']}-{facts['full_pass']}.json"
        policy = ["--model", str(self.model_path)] if self.model_path else ["--config", str(self.config)]
        if "plan" in self.case:
            policy += ["--plan", self.case["plan"]]
        argv = ["pick", "--root", str(MODEL_REPO), *policy, "--evidence-dir", str(self.workdir)]
        argv += ["--diff-file", str(self.workdir / "diff.txt"), "--facts", str(facts_file), "--out", str(out)]
        assert Cli().run(argv) == 0
        raw = out.read_bytes()
        return json.loads(raw), raw


def update_expected(name: str, plan: dict[str, Any]) -> None:
    expected = json.loads(EXPECTED_FILE.read_text())
    expected[name] = plan
    EXPECTED_FILE.write_text(json.dumps(dict(sorted(expected.items())), indent=4) + "\n")


@pytest.mark.parametrize("name", sorted(CASES))
def test_case_matches_reviewed_plan(name: str, tmp_path: Path) -> None:
    run = CaseRun(CASES[name], tmp_path)
    plan, raw = run.pick()
    if os.environ.get("POSTMONO_UPDATE_EXPECTED") == "1":
        update_expected(name, plan)
    assert plan == json.loads(EXPECTED_FILE.read_text())[name]
    # The other tests plan in memory, so the core must give the bytes the command writes.
    assert run.plan()[1].encode() == raw


def defers_nothing(stage: dict[str, Any]) -> bool:
    return not (stage.get("defer") or stage.get("after_full_pass") or stage.get("after_pass"))


@pytest.mark.parametrize("name", sorted(CASES))
def test_invariants_hold_on_every_stage(name: str, tmp_path: Path) -> None:
    run = CaseRun(CASES[name], tmp_path)
    by_stage = {stage["name"]: stage for stage in run.stages()}
    plans = {
        (name, full_pass): run.plan(stage=name, full_pass=full_pass) for name in by_stage for full_pass in (False, True)
    }
    selector = {**DEFAULT_EVIDENCE, **run.case.get("evidence", {})}["chooser.json"]
    selector_trusted = selector is not None and selector["status"] == "ok"
    for (name, full_pass), (plan, raw) in plans.items():
        assert run.plan(stage=name, full_pass=full_pass)[1] == raw, "two runs gave different bytes"
        stage = by_stage[name]
        if not plan["admission"]["started"]:
            assert plan["reached"] == [], "a plan that nothing started reached units"
        targets = plan["targets"]
        if stage.get("everything"):
            skips = run.facts().get("skips", {})
            for target_id, target in targets.items():
                assert target["verdict"] == ("skipped" if target_id in skips else "run")
                assert all(variant == {"run": "full"} for variant in target.get("variants", {}).values())
        if defers_nothing(stage):
            for target in targets.values():
                assert target["verdict"] != "deferred"
                assert target.get("full", True) is True
        if not selector_trusted:
            for target in targets.values():
                assert all(variant["run"] != "subset" for variant in target.get("variants", {}).values())
        for target_id, target in targets.items():
            for later, part in deferred_parts(target):
                for later_full_pass in (False, True):
                    later_target = plans[(later, later_full_pass)][0]["targets"][target_id]
                    assert later_target["verdict"] in ("run", "skipped"), f"{name} defers {target_id} to {later}"
                    if part is not None and later_target["verdict"] == "run":
                        assert later_target["variants"][part] == {"run": "full"}


def test_every_diagnostic_code_has_a_reviewed_plan() -> None:
    expected = json.loads(EXPECTED_FILE.read_text())
    recorded = {record["code"] for plan in expected.values() for record in plan["diagnostics"]}
    codes = {value for name, value in vars(Cause).items() if name.isupper() and isinstance(value, str)}
    assert codes == recorded


@pytest.mark.parametrize(
    "name,ignored,file,diagnostic,line",
    [
        (
            "gamma_vendor_beside_shared_review",
            [],
            {
                "path": "apps/gamma/vendor/client.py",
                "admitted_by": "joins",
                "matched_rules": ["unit:gamma", "joins"],
                "targets": ["beta", "gamma"],
            },
            None,
            None,
        ),
        (
            "unclaimed_review",
            [],
            {"path": "apps/loose.py", "admitted_by": "paths", "matched_rules": [], "targets": "all"},
            {"code": "unclaimed_file", "source": "apps/loose.py", "targets": "all", "to_kind": "uncertain"},
            "widened by unclaimed_file (apps/loose.py): adds uncertain for every target",
        ),
        (
            "chooser_blind_alpha_review",
            [],
            {"path": "apps/alpha/api.py", "admitted_by": "paths", "matched_rules": ["unit:alpha"], "targets": "all"},
            {
                "code": "selector_blind",
                "source": "chooser",
                "targets": ["beta", "core", "delta", "gamma"],
                "from_kind": "unit_cascade",
                "to_kind": "uncertain",
            },
            "widened by selector_blind (chooser): turns unit_cascade into uncertain for beta, core, delta, gamma",
        ),
        (
            "alpha_code_selector_names_ignored_web_test_review",
            ["apps/alpha/web/views/test_helper.py"],
            {
                "path": "apps/alpha/web/views/test_helper.py",
                "admitted_by": None,
                "matched_rules": ["unit:alpha", "tests", "tests_beside"],
                "targets": [],
            },
            None,
            "ignored, not admitted: apps/alpha/web/views/test_helper.py",
        ),
        (
            "docs_linked_into_alpha_only_review",
            ["docs/README.md"],
            {
                "path": "docs/README.md",
                "admitted_by": None,
                "matched_rules": ["tests_beside", "empty_ok_beside:core", "link:apps/alpha/GUIDE.md"],
                "targets": [],
            },
            None,
            "ignored, not admitted: docs/README.md",
        ),
        (
            "owners_only_review",
            [],
            {
                "path": "apps/beta/owners.yaml",
                "admitted_by": "start_only",
                "matched_rules": ["unit:beta", "start_only"],
                "targets": [],
            },
            None,
            None,
        ),
    ],
    ids=[
        "joining-file-beside-shared",
        "unclaimed-file",
        "conversion",
        "selected-test-file-witnesses-nothing",
        "link-placement-before-start",
        "start-only-file",
    ],
)
def test_plan_names_ignored_files_each_widening_and_each_files_rules(
    name: str,
    ignored: list[str],
    file: dict[str, Any],
    diagnostic: dict[str, Any] | None,
    line: str | None,
    tmp_path: Path,
) -> None:
    plan, _ = CaseRun(CASES[name], tmp_path).plan()
    assert plan["admission"]["ignored"] == ignored
    assert file in plan["files"]
    assert plan["diagnostics"] == ([diagnostic] if diagnostic else [])
    assert line is None or line in PlanExplainer(plan).lines()


def test_shared_selector_answers_each_suite_only_for_its_own_variants(tmp_path: Path) -> None:
    text = (MODEL_REPO / "postmono.toml").read_text()
    text = text.replace('groups = ["units", "core"]', 'groups = ["units", "core", "edge"]')
    text = text.replace('groups = ["core"]', 'groups = ["core", "edge"]')
    config = tmp_path / "postmono.toml"
    config.write_text(text + '\n[suites.edge]\nvariants = ["wide"]\nsubset_from = "chooser"\n')
    case = {"stage": "review", "diff": ["M\tshared/core.py"]}
    plan, _ = CaseRun(case, tmp_path / "run", config).plan()
    assert plan["targets"]["edge"]["variants"] == {"wide": {"run": "full"}}


@pytest.mark.parametrize(
    "link,target",
    [
        ("apps/gamma/vendor", ""),
        ("apps/gamma/vendor", "/libs/delta"),
        ("apps/gamma/vendor", "libs/delta/"),
        ("apps/gamma/vendor", "libs/./delta"),
        ("apps/gamma/vendor", "libs/../libs/delta"),
        ("apps/gamma/vendor", "libs//delta"),
        ("./apps/gamma/vendor", "libs/delta"),
    ],
    ids=["empty", "absolute", "trailing-slash", "dot", "dot-dot", "double-slash", "dot-in-link"],
)
def test_unnormalized_link_path_widens_every_target(link: str, target: str, tmp_path: Path) -> None:
    links = {"format": 1, "links": [{"link": link, "target": target}]}
    case = {"stage": "review", "diff": ["M\tlibs/delta/impl.py"], "evidence": {"links.json": links}}
    plan, _ = CaseRun(case, tmp_path / "run").plan()
    assert plan["evidence"]["links"]["present"] is False
    assert all(entry["verdict"] == "run" for entry in plan["targets"].values())


@pytest.mark.parametrize(
    "link,target,changed",
    [
        ("shared/schema.json", "libs/delta/schema.json", "libs/delta/schema.json"),
        ("apps/gamma/vendor", "libs/delta", "libs/delta/fixtures/schema.json"),
    ],
    ids=["shared-path", "isolated-unit-outside-its-contract"],
)
def test_reach_evidence_is_read_for_a_trigger_a_link_runs_through(
    link: str, target: str, changed: str, tmp_path: Path
) -> None:
    # Only the link's path matches a trigger of `schema`; the changed file does not.
    links = {"format": 1, "links": [{"link": link, "target": target}]}
    reach = {"format": 1, "complete": True, "targets": ["delta"]}
    evidence = {"links.json": links, "schema-reach.json": reach}
    case = {"stage": "review", "diff": [f"M\t{changed}"], "evidence": evidence}
    plan, _ = CaseRun(case, tmp_path / "run").plan()
    assert plan["evidence"]["schema"]["present"] is True
    assert not any(diagnostic["code"] == "reach_unknown" for diagnostic in plan["diagnostics"])


def deferred_parts(target: dict[str, Any]) -> list[tuple[str, str | None]]:
    parts: list[tuple[str, str | None]] = [(later, None) for later in target.get("later", [])]
    for variant, decision in target.get("variants", {}).items():
        for later in decision.get("later", []) + decision.get("rest_later", []):
            parts.append((later, variant))
    return parts


@pytest.mark.parametrize(
    "old,new,message",
    [
        ('kinds = ["transitive_dependent"]\nlater', 'kinds = ["sideways"]\nlater', "unknown kinds"),
        (
            'groups = ["units"]\nkinds = ["transitive_dependent"]',
            'groups = ["fleet"]\nkinds = ["transitive_dependent"]',
            "unknown groups",
        ),
        (
            'kinds = ["run_all", "reach", "uncertain"]\nlater = "review"',
            'kinds = ["run_all", "reach", "uncertain"]\nlater = "weekly"',
            "unknown stage",
        ),
        (
            'kinds = ["run_all", "reach", "uncertain"]\nlater = "review"',
            'kinds = ["run_all", "reach", "uncertain"]\nlater = "local"',
            "its own stage",
        ),
        (
            '"model_cascade", "selector_full"]\nlater = "gate"',
            '"model_cascade", "selector_full"]\nlater = "review"',
            "defers it again",
        ),
        (
            'name = "nightly"\neverything = true',
            'name = "nightly"\neverything = true\n\n[[stages.defer]]\ngroups = ["units"]\nkinds = ["*"]\nlater = "gate"',
            "cannot defer",
        ),
        ('subset_from = "chooser"\nempty_ok', 'subset_from = "picker"\nempty_ok', "no selector evidence"),
        ('subset_needs = ["fast"]', 'subset_needs = ["fast", "medium"]', "names medium, which is no variant"),
        ('subset_needs = ["fast"]', "subset_needs = []", "subset_needs names no variant"),
        (
            'name = "gate"\n',
            'name = "gate"\n\n[[stages.after_full_pass]]\ngroups = ["core"]\nkinds = ["selector_full"]\nlater = "review"\n',
            r"gate\.after_full_pass\[0\] defers it again",
        ),
        (
            'name = "gate"\n',
            'name = "gate"\n\n[[stages.after_pass]]\ngroups = ["units"]\nkinds = ["transitive_dependent"]\nlater = "review"\n',
            r"gate\.after_pass\[0\] defers it again",
        ),
        (
            'name = "gate"\n',
            'name = "gate"\n\n[[stages.defer]]\ngroups = ["units"]\nkinds = ["transitive_dependent"]\nlater = "nightly"\nunless_shared = true\n',
            r"gate\.defer\[0\] defers it again",
        ),
        (
            'name = "gate"\n',
            'name = "gate"\n\n[[stages.defer]]\ngroups = ["units"]\nkinds = ["test_cascade"]\nlater = "nightly"\nunless_triggered = ["schema"]\n',
            r"gate\.defer\[0\] defers it again",
        ),
        (
            'name = "gate"\n',
            'name = "gate"\n\n[[stages.defer]]\ngroups = ["core"]\nkinds = ["unit_cascade"]\nlater = "nightly"\nunless_models = true\nunless_outside_units = true\n',
            r"gate\.defer\[0\] defers it again",
        ),
        (
            'unless_triggered = ["schema"]\nwhy = "the chooser',
            'unless_triggered = ["imports"]\nwhy = "the chooser',
            "unless_triggered names imports, no reach evidence",
        ),
        ('"build.lock", "postmono.toml"]', '"build.lock", "postmono.toml", "release.sh"]', "never admits"),
        ('path = "apps/alpha/catalog/**"', 'path = "vendor/catalog/**"', "never admits"),
        ('triggers = ["shared/schema.json",', 'triggers = ["schemas/*.json",', "never admits"),
        ('file = "graph.json"', 'file = "../graph.json"', "not a plain file name"),
        ('file = "graph.json"', 'file = "/tmp/graph.json"', "not a plain file name"),
        (
            'links = { kind = "links", file = "links.json" }',
            'links = { kind = "links", file = "links.json" }\nmore_links = { kind = "links", file = "more-links.json" }',
            "only one links evidence source",
        ),
        ('glob = ["apps/*", "libs/*"]', "glob = 123", "glob must be a list"),
        ('glob = ["apps/*", "libs/*"]', 'glob = ["apps/*", 7]', "glob must be a list"),
        ('glob = ["apps/*", "libs/*"]', 'glob = ["../*"]', "no relative path inside the repo"),
        ('glob = ["apps/*", "libs/*"]', 'glob = ["/srv/*"]', "no relative path inside the repo"),
        ('glob = ["apps/*", "libs/*"]', 'glob = ["apps/*", "!apps/alpha"]', "cannot exclude"),
        ('"libs/**", "shared/**"', '"libs/**", "!shared/../**"', "no relative path inside the repo"),
        ('paths = ["shared/**", "templates/**"]', 'paths = ["shared/**", ""]', "list of non-empty strings"),
        ('empty_ok = ["shared/scripts/**"]', 'empty_ok = ["/shared/scripts/**"]', "no relative path inside the repo"),
        ('path = "apps/alpha/catalog/**"', 'path = "apps/alpha/../alpha/catalog/**"', "no relative path"),
        ('triggers = ["shared/schema.json",', 'triggers = ["shared//schema.json",', "no relative path"),
        ('imports = { kind = "graph", file = "graph.json" }', 'imports = "graph.json"', "evidence 'imports' must be a"),
        ("[[inputs]]\npath", "[inputs.catalog]\npath", r"\[\[inputs\]\] must be an array of tables"),
        ("[suites.core]\n", "suites = 1\n[suites_core]\n", "unknown keys suites_core"),
        ('unless_shared = true\nwhy = "reviews', 'unles_shared = true\nwhy = "reviews', "unknown keys unles_shared"),
        ('name = "nightly"\neverything = true', 'name = "nightly"\neverything = "false"', "true or false"),
        ('why = "the chooser\'s subset runs"', "why = 1", "why must be a string"),
        ('name = "nightly"\neverything = true', 'name = "nightly"\ndefer = ["units"]', "defer must be an array"),
        ('subset_from = "chooser"\n\n[suites', "subset_from = 1\n\n[suites", "subset_from must be"),
        (
            'groups = ["units"]\nkinds = ["*"]\nlater = "review"\n',
            'id = "Bad Id"\ngroups = ["units"]\nkinds = ["*"]\nlater = "review"\n',
            "id must be lowercase",
        ),
        (
            'groups = ["units"]\nkinds = ["*"]\nlater = "review"\n',
            'id = "defer[0]"\ngroups = ["units"]\nkinds = ["*"]\nlater = "review"\n',
            "id must be lowercase",
        ),
        (
            'groups = ["units"]\nkinds = ["*"]\nlater = "review"\n',
            'id = 1\ngroups = ["units"]\nkinds = ["*"]\nlater = "review"\n',
            "id must be lowercase",
        ),
        (
            'groups = ["units", "core"]\nkinds = ["transitive_dependent", "outside_selector", "test_cascade", "unit_cascade", "model_cascade", "selector_full"]\nlater = "gate"\n\n[[stages.defer]]\ngroups = ["units"]\nkinds = ["*"]\n',
            'id = "same"\ngroups = ["units", "core"]\nkinds = ["transitive_dependent", "outside_selector", "test_cascade", "unit_cascade", "model_cascade", "selector_full"]\nlater = "gate"\n\n[[stages.defer]]\nid = "same"\ngroups = ["units"]\nkinds = ["*"]\n',
            "more than one row with the id 'local.same'",
        ),
        ('glob = ["apps/*", "libs/*"]', GLOB_WITH + 'ids = ["libs/delta"]', "ids must map unit directories to ids"),
        (
            'glob = ["apps/*", "libs/*"]',
            GLOB_WITH + 'ids = { "vendor/delta" = "delta-lib" }',
            r"'vendor/delta', which no \[units\] glob matches",
        ),
        (
            'glob = ["apps/*", "libs/*"]',
            GLOB_WITH + 'ids = { "libs/../delta" = "delta-lib" }',
            "no relative path inside the repo",
        ),
        (
            'glob = ["apps/*", "libs/*"]',
            GLOB_WITH + 'ids = { "libs/delta" = "delta/lib" }',
            "'delta/lib', which is no plain name",
        ),
        ('units = ["gamma"]', 'units = ["gamma"]\ncontract = "yes"', "contract must be true or false"),
        ("[evidence]\n", '[[imports]]\nimports = ["delta"]\n\n[evidence]\n', "an \\[\\[imports\\]\\] row needs a unit"),
        ("[evidence]\n", '[[imports]]\nunit = "gamma"\nimports = []\n\n[evidence]\n', "names no imported units"),
        ("[evidence]\n", '[[imports]]\nunit = "gamma"\nimport = ["delta"]\n\n[evidence]\n', "unknown keys import"),
        (
            'links = { kind = "links", file = "links.json" }',
            'links = { kind = "links", file = "links.json", walk_importers = true }',
            "only a reach source can walk importers",
        ),
        ('schema-reach.json", triggers', 'schema-reach.json", walk_importers = 1, triggers', "walk_importers must be"),
        (
            "unless_outside_units = true",
            'unless_outside_units = "sometimes"',
            'unless_outside_units must be true, false or "unselected"',
        ),
        ('file = "links.json" }', 'file = "links.json", covers = ["ci/**"] }', "only a selector source covers files"),
        (
            'file = "chooser.json" }',
            'file = "chooser.json", covers = ["../ci/**"] }',
            "no relative path inside the repo",
        ),
    ],
    ids=[
        "unknown-kind",
        "unknown-group",
        "unknown-later",
        "later-is-own-stage",
        "later-defers-again",
        "everything-defers",
        "unknown-selector",
        "subset-needs-undeclared-variant",
        "subset-needs-empty",
        "later-defers-again-after-full-pass",
        "later-defers-again-after-pass",
        "later-defers-again-unless-shared",
        "later-defers-again-unless-triggered",
        "later-defers-again-unless-models-or-outside-units",
        "unless-triggered-names-no-reach-source",
        "run-all-file-never-admitted",
        "inputs-glob-never-admitted",
        "trigger-glob-never-admitted",
        "evidence-file-leaves-its-directory",
        "evidence-file-is-absolute",
        "second-links-source",
        "unit-glob-not-a-list",
        "unit-glob-not-strings",
        "unit-glob-leaves-root",
        "unit-glob-absolute",
        "unit-glob-excludes",
        "admit-glob-leaves-root",
        "shared-glob-empty",
        "suite-glob-absolute",
        "inputs-glob-leaves-root",
        "trigger-glob-double-slash",
        "evidence-entry-not-a-table",
        "inputs-not-an-array",
        "unknown-top-level-key",
        "unknown-row-key",
        "everything-not-a-bool",
        "why-not-a-string",
        "defer-not-an-array",
        "units-subset-from-not-a-string",
        "row-id-not-a-plain-name",
        "row-id-spells-a-generated-id",
        "row-id-not-a-string",
        "row-id-twice-in-a-stage",
        "unit-ids-not-a-table",
        "unit-ids-directory-no-glob-matches",
        "unit-ids-directory-leaves-root",
        "unit-id-not-a-plain-name",
        "inputs-contract-not-a-bool",
        "imports-without-a-unit",
        "imports-names-nothing",
        "imports-unknown-key",
        "walk-importers-not-reach",
        "walk-importers-not-a-bool",
        "unless-outside-units-unknown-mode",
        "covers-on-a-source-that-is-no-selector",
        "selector-covers-leaves-root",
    ],
)
def test_config_check_refuses_unsound_policy(old: str, new: str, message: str, tmp_path: Path) -> None:
    config = edited_policy(MODEL_REPO / "postmono.toml", [[old, new]], tmp_path)
    with pytest.raises(ConfigError, match=message):
        ConfigReader(config).read()


CHOOSER = 'chooser = { kind = "selector", file = "chooser.json" }'


def chooser_covering(covers: list[str]) -> list[str]:
    return [CHOOSER, CHOOSER.removesuffix(" }") + f", covers = {json.dumps(covers)} }}"]


@pytest.mark.parametrize(
    "edits,message",
    [
        (
            [["unless_outside_units = true", 'unless_outside_units = "unselected"']],
            "group 'units' reads no selector evidence source with covers",
        ),
        (
            [
                ["unless_outside_units = true", 'unless_outside_units = "unselected"'],
                [CHOOSER, f'picker = {{ kind = "selector", file = "picker.json" }}\n{CHOOSER}'],
                chooser_covering(["shared/**/*.py"]),
                ['subset_from = "chooser"\nempty_ok', 'subset_from = "picker"\nempty_ok'],
            ],
            "group 'core' reads no selector evidence source with covers",
        ),
        (
            [
                [CHOOSER, f'{CHOOSER}\nscanner = {{ kind = "selector", file = "scanner.json", covers = ["ci/**"] }}'],
            ],
            "selector 'scanner' has covers, but no target takes its subset from it",
        ),
        (
            [
                chooser_covering(["shared/**/*.py"]),
                [
                    'kinds = ["run_all", "reach", "uncertain"]\nlater = "review"\n',
                    'kinds = ["run_all", "reach", "uncertain"]\nlater = "review"\nunless_outside_units = "unselected"\n',
                ],
            ],
            "can only defer kinds a selector's subset stands in for .*, not reach, run_all, uncertain",
        ),
        (
            [
                chooser_covering(["shared/**/*.py"]),
                [
                    'groups = ["units"]\nkinds = ["*"]\nlater = "review"\n',
                    'groups = ["units"]\nkinds = ["*"]\nlater = "review"\nunless_outside_units = "unselected"\n',
                ],
            ],
            r"can only defer kinds a selector's subset stands in for .*, not \*",
        ),
        (
            [
                chooser_covering(["shared/**/*.py"]),
                [
                    'name = "gate"\n',
                    'name = "gate"\n\n[[stages.defer]]\ngroups = ["core"]\nkinds = ["unit_cascade"]\n'
                    'later = "nightly"\nunless_outside_units = "unselected"\n',
                ],
            ],
            r"gate\.defer\[0\] defers it again",
        ),
    ],
    ids=[
        "no-selector-covers",
        "a-group-reads-a-selector-without-covers",
        "covers-on-a-selector-no-target-reads",
        "kinds-no-subset-stands-in-for",
        "all-other-kinds",
        "later-row-defers-again",
    ],
)
def test_config_check_refuses_an_unsound_unselected_row(edits: list[list[str]], message: str, tmp_path: Path) -> None:
    config = edited_policy(MODEL_REPO / "postmono.toml", edits, tmp_path)
    with pytest.raises(ConfigError, match=message):
        ConfigReader(config).read()


TRUSTED_CHOOSER = DEFAULT_EVIDENCE["chooser.json"]
# Each row as its id in the plan and the policy edit that sets its mode.
UNIT_CASCADE_ROW = ("review.defer[3]", ["unless_outside_units = true", 'unless_outside_units = "unselected"'])
BOOL_UNIT_CASCADE_ROW = ("review.defer[3]", ["unless_outside_units = true", "unless_outside_units = true"])
OUTSIDE_SELECTOR_ROW = (
    "review.defer[1]",
    [
        'kinds = ["outside_selector"]\nlater = "gate"\n',
        'kinds = ["outside_selector"]\nlater = "gate"\nunless_outside_units = "unselected"\n',
    ],
)
COVERED = ["M\tapps/alpha/api.py", "M\tshared/core.py"]


# Some cases cannot tell the guard apart from the engine: a failed or missing selector already turns every kind an
# "unselected" row may defer into `uncertain`. They still pin that the targets run. A full-run request keeps the target
# running through `selector_full`, so only the row's decision shows its guard.
@pytest.mark.parametrize(
    "row,covers,chooser,diff,applies,delta",
    [
        (UNIT_CASCADE_ROW, ["shared/**/*.py"], TRUSTED_CHOOSER, COVERED, True, "deferred"),
        (
            UNIT_CASCADE_ROW,
            ["shared/**/*.py"],
            TRUSTED_CHOOSER,
            ["M\tapps/alpha/api.py", "M\tci/release.sh"],
            False,
            "run",
        ),
        (UNIT_CASCADE_ROW, ["shared/**/*.py", "!shared/core.py"], TRUSTED_CHOOSER, COVERED, False, "run"),
        (
            UNIT_CASCADE_ROW,
            ["shared/**/*.py"],
            TRUSTED_CHOOSER,
            ["M\tapps/alpha/api.py", "D\tshared/core.py"],
            False,
            "run",
        ),
        (BOOL_UNIT_CASCADE_ROW, ["shared/**/*.py"], TRUSTED_CHOOSER, COVERED, False, "run"),
        (
            UNIT_CASCADE_ROW,
            ["shared/**/*.py"],
            {**TRUSTED_CHOOSER, "full_run": ["too many files"]},
            COVERED,
            False,
            "run",
        ),
        (
            UNIT_CASCADE_ROW,
            ["shared/**/*.py"],
            {"format": 1, "status": "failed", "reason": "crashed"},
            COVERED,
            False,
            "run",
        ),
        (UNIT_CASCADE_ROW, ["shared/**/*.py"], None, COVERED, False, "run"),
        (OUTSIDE_SELECTOR_ROW, ["shared/**/*.py"], TRUSTED_CHOOSER, ["M\tshared/core.py"], True, "deferred"),
        (
            OUTSIDE_SELECTOR_ROW,
            ["shared/**/*.py"],
            {**TRUSTED_CHOOSER, "sees_cascades": False},
            ["M\tshared/core.py"],
            False,
            "run",
        ),
        (
            OUTSIDE_SELECTOR_ROW,
            ["shared/**/*.py"],
            {"format": 1, "status": "not_run"},
            ["M\tshared/scripts/run.py"],
            False,
            "run",
        ),
    ],
    ids=[
        "covered-and-trusted",
        "not-covered",
        "covers-excludes-it",
        "deleted",
        "bool-mode-ignores-the-selector",
        "selector-full-run",
        "selector-failed",
        "selector-missing",
        "outside-selector-covered-and-trusted",
        "outside-selector-blind",
        "outside-selector-not-run",
    ],
)
def test_unselected_outside_units_trusts_a_selector_only_for_a_file_it_answers_for(
    row: tuple[str, list[str]],
    covers: list[str],
    chooser: dict[str, Any] | None,
    diff: list[str],
    applies: bool,
    delta: str,
    tmp_path: Path,
) -> None:
    case = {
        "stage": "review",
        "diff": diff,
        "policy_edits": [row[1], chooser_covering(covers)],
        "evidence": {"chooser.json": chooser},
    }
    plan, _ = CaseRun(case, tmp_path).plan()
    assert (row[0] in plan["decisions"]) is applies
    assert plan["targets"]["delta"]["verdict"] == delta


def test_unselected_outside_units_trusts_only_the_selector_a_group_reads(tmp_path: Path) -> None:
    # Units read the chooser, which covers shared code. The core suite reads a picker that covers templates only, so
    # the shared file keeps the core cascade, while the units defer theirs.
    case = {
        "stage": "review",
        "diff": COVERED,
        "policy_edits": [
            UNIT_CASCADE_ROW[1],
            [CHOOSER, f'picker = {{ kind = "selector", file = "picker.json", covers = ["templates/**"] }}\n{CHOOSER}'],
            chooser_covering(["shared/**/*.py"]),
            ['subset_from = "chooser"\nempty_ok', 'subset_from = "picker"\nempty_ok'],
        ],
        # The chooser now answers for the units alone, so it lists no test files.
        "evidence": {"picker.json": TRUSTED_CHOOSER, "chooser.json": {**TRUSTED_CHOOSER, "subset": {}}},
    }
    plan, _ = CaseRun(case, tmp_path).plan()
    assert plan["targets"]["delta"]["verdict"] == "deferred"
    assert "review.defer[3]" in plan["targets"]["delta"]["decisions"]
    assert "review.defer[3]" not in plan["targets"]["core"]["decisions"]


def test_a_row_id_names_the_row_in_the_plan(tmp_path: Path) -> None:
    old = 'groups = ["units", "core"]\nkinds = ["unit_cascade"]'
    config = edited_policy(MODEL_REPO / "postmono.toml", [[old, f'id = "cascade-waits"\n{old}']], tmp_path)
    write_evidence(tmp_path, {})
    (tmp_path / "diff.txt").write_text("M\tapps/alpha/api.py\n")
    out = tmp_path / "plan.json"
    argv = ["pick", "--root", str(MODEL_REPO), "--config", str(config), "--evidence-dir", str(tmp_path)]
    argv += ["--diff-file", str(tmp_path / "diff.txt")]
    assert Cli().run([*argv, "--stage", "review", "--out", str(out)]) == 0
    decisions = json.loads(out.read_text())["decisions"]
    assert "review.cascade-waits" in decisions
    assert "review.defer[3]" not in decisions


@pytest.mark.parametrize(
    "facts,diff",
    [
        (None, "M\tapps/alpha/api.py\n"),
        ({"stage": "weekly"}, "M\tapps/alpha/api.py\n"),
        ({"stage": "review", "skips": {"omega": "operator"}}, "M\tapps/alpha/api.py\n"),
        ({"stage": "review", "passed": "alpha"}, "M\tapps/alpha/api.py\n"),
        ({"stage": "review"}, "apps/alpha/api.py\n"),
        ({"stage": "review"}, 'M\t"apps/alpha/api.py\n'),
        ({"stage": "review"}, 'M\t"apps/alpha/\\q.py"\n'),
        ({"stage": "review"}, 'M\t"apps/alpha/\\377.py"\n'),
        ({"stage": "review"}, "R100\tlibs/delta/api.py\tlibs/delta/new.py\n"),
        ({"stage": "review"}, "C\tlibs/delta/api.py\n"),
        ({"stage": "review"}, "\tlibs/delta/api.py\n"),
        ({"stage": "review"}, "M\tlibs/delta/a\x01pi.py\n"),
        ({"stage": "review"}, "M\t/libs/delta/api.py\n"),
        ({"stage": "review"}, "M\tlibs/delta/../delta/api.py\n"),
        ({"stage": "review"}, 'M\t"libs/delta/./api.py"\n'),
        ("[" * 100_000, "M\tapps/alpha/api.py\n"),
    ],
    ids=[
        "facts-missing",
        "unknown-stage",
        "unknown-skip",
        "passed-not-a-list",
        "diff-without-status",
        "quoted-path-unclosed",
        "quoted-path-unknown-escape",
        "quoted-path-not-utf8",
        "rename-line-with-two-paths",
        "copy-status",
        "empty-status",
        "raw-control-character",
        "absolute-path",
        "dot-dot-segment",
        "quoted-dot-segment",
        "facts-nested-too-deep",
    ],
)
def test_bad_input_writes_no_plan(facts: dict[str, Any] | str | None, diff: str, tmp_path: Path) -> None:
    facts_file = tmp_path / "facts.json"
    if isinstance(facts, str):
        facts_file.write_text(facts)
    elif facts is not None:
        facts_file.write_text(json.dumps(facts))
    (tmp_path / "diff.txt").write_text(diff)
    out = tmp_path / "plan.json"
    argv = [
        "pick",
        "--root",
        str(MODEL_REPO),
        "--evidence-dir",
        str(tmp_path),
        "--diff-file",
        str(tmp_path / "diff.txt"),
    ]
    assert Cli().run([*argv, "--facts", str(facts_file), "--out", str(out)]) == EXIT_NO_PLAN
    assert not out.exists()


def write_evidence(directory: Path, stamps: dict[str, str]) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    for name, content in DEFAULT_EVIDENCE.items():
        (directory / name).write_text(json.dumps({**content, **stamps}))


@pytest.mark.parametrize(
    "layout,reason",
    [
        ("no-dir", "no --evidence-dir given"),
        ("dir-inside-root", "is inside --root"),
        ("file-links-into-root", "graph.json resolves to"),
    ],
)
def test_evidence_without_a_directory_or_from_inside_root_reads_as_missing(
    layout: str, reason: str, tmp_path: Path
) -> None:
    root = tmp_path / "repo"
    shutil.copytree(MODEL_REPO, root)
    evidence = root / "evidence" if layout == "dir-inside-root" else tmp_path / "evidence"
    write_evidence(evidence, {})
    if layout == "file-links-into-root":
        (evidence / "graph.json").rename(root / "graph.json")
        (evidence / "graph.json").symlink_to(root / "graph.json")
    (tmp_path / "diff.txt").write_text("M\tapps/alpha/api.py\n")
    out = tmp_path / "plan.json"
    argv = ["pick", "--root", str(root), "--diff-file", str(tmp_path / "diff.txt"), "--stage", "review"]
    argv += ["--out", str(out)]
    if layout != "no-dir":
        argv += ["--evidence-dir", str(evidence)]
    assert Cli().run(argv) == 0
    graph = json.loads(out.read_text())["evidence"]["imports"]
    assert graph["present"] is False
    assert reason in graph["reason"]
    assert "sha256" not in graph


@pytest.mark.parametrize(
    "stamps,require,source,reason",
    [
        ({"base": "BASE", "head": "HEAD"}, True, "imports", ""),
        ({}, False, "imports", ""),
        (
            {"head": "0" * 40},
            False,
            "imports",
            "graph.json describes head 0000000000000000000000000000000000000000, not HEAD",
        ),
        (
            {"base": "0" * 40, "head": "HEAD"},
            False,
            "imports",
            "graph.json describes base 0000000000000000000000000000000000000000",
        ),
        ({"base": "BASE"}, True, "imports", "graph.json has no head stamp"),
        ({"head": "HEAD"}, True, "imports", ""),
        ({"head": "HEAD"}, True, "chooser", "chooser.json has no base stamp"),
    ],
    ids=[
        "stamps-match",
        "no-stamp",
        "head-differs",
        "base-differs",
        "no-head-stamp-required",
        "graph-needs-no-base-stamp",
        "selector-needs-a-base-stamp",
    ],
)
def test_a_stamp_for_another_revision_reads_as_missing(
    stamps: dict[str, str], require: bool, source: str, reason: str, tmp_path: Path
) -> None:
    revisions = Revisions(base="b" * 40, head="c" * 40)
    placeholders = {"BASE": revisions.base, "HEAD": revisions.head}
    stamped = {key: placeholders.get(value, value) for key, value in stamps.items()}
    evidence = {name: {**content, **stamped} for name, content in DEFAULT_EVIDENCE.items()}
    run = CaseRun({"stage": "review", "diff": ["M\tapps/alpha/api.py"], "evidence": evidence}, tmp_path)
    plan, _ = run.plan(revisions=revisions, require_stamps=require)
    entry = plan["evidence"][source]
    if source == "imports":
        assert entry["present"] is (reason == "")
    else:
        assert entry["status"] == ("ok" if reason == "" else "not_run")
        assert entry["present"] is (reason == "")
    assert entry["reason"].startswith(reason.replace("HEAD", revisions.head))
    file = "graph.json" if source == "imports" else "chooser.json"
    assert entry["sha256"] == hashlib.sha256(run.evidence[file].encode()).hexdigest()


def committed_repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    shutil.copytree(MODEL_REPO, root)
    git(root, "init", "--quiet")
    git(root, "add", ".")
    git(root, "commit", "--quiet", "-m", "base")
    (root / "apps/alpha/api.py").write_text("changed\n")
    git(root, "commit", "--quiet", "-am", "head")
    return root


def test_require_stamps_compares_evidence_with_the_resolved_revisions(tmp_path: Path) -> None:
    root = committed_repo(tmp_path)
    base, head = git(root, "rev-parse", "HEAD~1"), git(root, "rev-parse", "HEAD")
    write_evidence(tmp_path / "evidence", {"base": base, "head": head})
    (tmp_path / "evidence" / "graph.json").write_text(json.dumps({**DEFAULT_EVIDENCE["graph.json"], "head": base}))
    out = tmp_path / "plan.json"
    argv = ["pick", "--root", str(root), "--evidence-dir", str(tmp_path / "evidence"), "--base", "HEAD~1"]
    argv += ["--head", "HEAD", "--require-stamps", "--stage", "review", "--out", str(out)]
    assert Cli().run(argv) == 0
    evidence = json.loads(out.read_text())["evidence"]
    assert evidence["chooser"]["present"] is True
    assert evidence["imports"]["reason"] == f"graph.json describes head {base}, not {head}"


def test_evidence_nested_too_deep_reads_as_unreadable(tmp_path: Path) -> None:
    run = CaseRun({"stage": "review", "diff": ["M\tapps/alpha/api.py"]}, tmp_path)
    run.evidence["graph.json"] = "[" * 100_000
    plan, _ = run.plan()
    assert "graph.json is unreadable" in plan["evidence"]["imports"]["reason"]


def test_git_diff_of_a_path_that_is_not_utf8_writes_no_plan(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    shutil.copytree(MODEL_REPO, root)
    git(root, "init", "--quiet")
    git(root, "add", ".")
    git(root, "commit", "--quiet", "-m", "base")
    plumbing = {"cwd": root, "capture_output": True, "check": True}
    blob = subprocess.run(["git", "hash-object", "-w", "--stdin"], input=b"", **plumbing).stdout.strip()
    entries = subprocess.run(["git", "ls-tree", "-z", "HEAD"], **plumbing).stdout
    entries += b"100644 blob " + blob + b"\t\xff.py\0"
    tree = subprocess.run(["git", "mktree", "-z"], input=entries, **plumbing).stdout.decode().strip()
    head = git(root, "commit-tree", "-p", "HEAD", "-m", "head", tree)
    out = tmp_path / "plan.json"
    argv = ["pick", "--root", str(root), "--base", "HEAD", "--head", head, "--stage", "review", "--out", str(out)]
    assert Cli().run(argv) == EXIT_NO_PLAN
    assert not out.exists()


def test_require_stamps_with_a_diff_file_writes_no_plan(tmp_path: Path) -> None:
    (tmp_path / "diff.txt").write_text("M\tapps/alpha/api.py\n")
    out = tmp_path / "plan.json"
    argv = [
        "pick",
        "--root",
        str(MODEL_REPO),
        "--evidence-dir",
        str(tmp_path),
        "--diff-file",
        str(tmp_path / "diff.txt"),
    ]
    argv += ["--stage", "review", "--require-stamps", "--out", str(out)]
    assert Cli().run(argv) == EXIT_NO_PLAN
    assert not out.exists()


def test_git_mode_and_a_diff_file_read_a_carriage_return_in_a_path_alike(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "--quiet")
    git(root, "commit", "--quiet", "--allow-empty", "-m", "base")
    (root / "a\rb.py").write_text("changed\n")
    git(root, "add", ".")
    git(root, "commit", "--quiet", "-m", "head")
    diff = tmp_path / "diff.txt"
    diff.write_text(git(root, "diff", "--name-status", "--no-renames", "HEAD~1", "HEAD") + "\n")

    from_git = ChangeReader().from_git(root, "HEAD~1", "HEAD")

    assert from_git == ChangeReader().from_file(diff)
    assert from_git.files == ("a\rb.py",)


def test_diff_file_reads_git_quoted_paths(tmp_path: Path) -> None:
    diff = tmp_path / "diff.txt"
    diff.write_text('M\t"apps/alpha/caf\\303\\251.py"\nD\t"apps/alpha/a\\"b\\\\c\\td.py"\nM\tapps/beta/plain.py\n')
    assert ChangeReader().from_file(diff) == ChangeSet(
        files=('apps/alpha/a"b\\c\td.py', "apps/alpha/café.py", "apps/beta/plain.py"),
        deleted=frozenset({'apps/alpha/a"b\\c\td.py'}),
    )


@pytest.mark.parametrize("command", ["check", "pick"])
def test_a_unit_with_the_id_of_a_suite_writes_no_plan(command: str, tmp_path: Path) -> None:
    root = tmp_path / "repo"
    shutil.copytree(MODEL_REPO, root)
    (root / "libs/core").mkdir()
    (root / "libs/core/api.py").write_text("core\n")
    (tmp_path / "diff.txt").write_text("M\tlibs/core/api.py\n")
    out = tmp_path / "plan.json"
    argv = ["check", "--root", str(root)]
    if command == "pick":
        argv = ["pick", "--root", str(root), "--diff-file", str(tmp_path / "diff.txt"), "--stage", "review"]
        argv += ["--out", str(out)]
    assert Cli().run(argv) == EXIT_NO_PLAN
    assert not out.exists()


@pytest.mark.parametrize("in_git", [True, False], ids=["git-repo", "no-git"])
def test_a_directory_git_does_not_track_is_no_unit(in_git: bool, tmp_path: Path) -> None:
    root = tmp_path / "repo"
    shutil.copytree(MODEL_REPO, root)
    if in_git:
        git(root, "init", "--quiet")
        (root / ".gitignore").write_text("__pycache__/\n")
        git(root, "add", ".")
        git(root, "commit", "--quiet", "-m", "base")
    # A cache git ignores, and a directory nobody added yet.
    for directory in ("apps/__pycache__", "apps/.cache"):
        (root / directory).mkdir()
        (root / directory / "x.pyc").write_text("")
    ids = Inventory.scan(root, ConfigReader(root / "postmono.toml").read()).ids
    # Without git, the directories on disk are all there is to go by.
    extra = [] if in_git else [".cache", "__pycache__"]
    assert ids == sorted(["alpha", "beta", "delta", "gamma", *extra])


@pytest.mark.parametrize("option", ["--base", "--head"])
def test_a_revision_that_reads_as_a_git_option_writes_no_plan_and_no_file(option: str, tmp_path: Path) -> None:
    root = committed_repo(tmp_path)
    planted = tmp_path / "planted"
    revisions = {"--base": "HEAD~1", "--head": "HEAD", option: f"--output={planted}"}
    out = tmp_path / "plan.json"
    argv = ["pick", "--root", str(root), f"--base={revisions['--base']}", f"--head={revisions['--head']}"]
    assert Cli().run([*argv, "--stage", "review", "--out", str(out)]) == EXIT_NO_PLAN
    assert not planted.exists()
    assert not out.exists()


def test_require_stamps_with_another_commit_checked_out_writes_no_plan(tmp_path: Path) -> None:
    root = committed_repo(tmp_path)
    head = git(root, "rev-parse", "HEAD")
    git(root, "checkout", "--quiet", "HEAD~1")
    write_evidence(tmp_path / "evidence", {"base": git(root, "rev-parse", "HEAD"), "head": head})
    out = tmp_path / "plan.json"
    argv = ["pick", "--root", str(root), "--evidence-dir", str(tmp_path / "evidence"), "--base", "HEAD"]
    argv += ["--head", head, "--require-stamps", "--stage", "review", "--out", str(out)]
    assert Cli().run(argv) == EXIT_NO_PLAN
    assert not out.exists()


HEAD_SHA = "c" * 40


@pytest.mark.parametrize(
    "facts_head,head,require,refused",
    [
        ("1" * 40, HEAD_SHA, False, True),
        ("1" * 40, HEAD_SHA, True, True),
        (None, HEAD_SHA, True, True),
        (None, HEAD_SHA, False, False),
        (HEAD_SHA, HEAD_SHA, True, False),
        ("1" * 40, None, False, False),
    ],
    ids=[
        "another-commit",
        "another-commit-require-stamps",
        "no-head-require-stamps",
        "no-head",
        "this-commit-is-recorded",
        "diff-file-names-no-revision",
    ],
)
def test_facts_head_of_another_commit_writes_no_plan(
    facts_head: str | None, head: str | None, require: bool, refused: bool, tmp_path: Path
) -> None:
    facts: dict[str, Any] = {"stage": "review", "full_pass": False, "skips": {}}
    if facts_head is not None:
        facts["head"] = facts_head
    run = CaseRun({"facts": facts, "diff": ["M\tapps/alpha/api.py"]}, tmp_path)
    revisions = Revisions(base=None if head is None else "b" * 40, head=head)
    if refused:
        with pytest.raises(InputError):
            run.plan(revisions=revisions, require_stamps=require)
        return
    plan, _ = run.plan(revisions=revisions, require_stamps=require)
    assert plan["inputs"].get("facts_head") == facts_head


def test_facts_head_that_is_not_a_string_writes_no_plan(tmp_path: Path) -> None:
    facts_file = tmp_path / "facts.json"
    facts_file.write_text(json.dumps({"stage": "review", "head": 7}))
    (tmp_path / "diff.txt").write_text("M\tapps/alpha/api.py\n")
    argv = ["pick", "--root", str(MODEL_REPO), "--diff-file", str(tmp_path / "diff.txt")]
    assert Cli().run([*argv, "--facts", str(facts_file), "--out", str(tmp_path / "plan.json")]) == EXIT_NO_PLAN


def test_pick_compares_the_facts_head_with_the_resolved_head(tmp_path: Path) -> None:
    root = committed_repo(tmp_path)
    head = git(root, "rev-parse", "HEAD")
    write_evidence(tmp_path / "evidence", {"base": git(root, "rev-parse", "HEAD~1"), "head": head})
    out = tmp_path / "plan.json"
    argv = ["pick", "--root", str(root), "--evidence-dir", str(tmp_path / "evidence"), "--base", "HEAD~1"]
    argv += ["--head", "HEAD", "--require-stamps", "--facts", str(tmp_path / "facts.json"), "--out", str(out)]
    for facts_head, code in (("1" * 40, EXIT_NO_PLAN), (head, 0)):
        (tmp_path / "facts.json").write_text(json.dumps({"stage": "review", "head": facts_head}))
        assert Cli().run(argv) == code
        assert out.exists() is (code == 0)
    assert json.loads(out.read_text())["inputs"]["facts_head"] == head


@pytest.mark.parametrize(
    "old,new",
    [
        ('units = ["gamma"]', 'units = ["omega"]'),
        ("[evidence]\n", '[[imports]]\nunit = "gamma"\nimports = ["omega"]\n\n[evidence]\n'),
        ('glob = ["apps/*", "libs/*"]', 'glob = ["apps/*", "libs/*"]\nids = { "libs/omega" = "omega-lib" }'),
    ],
    ids=["inputs-unit", "imports-unit", "unit-ids-directory"],
)
def test_check_with_root_refuses_a_unit_with_no_directory(old: str, new: str, tmp_path: Path) -> None:
    config = edited_policy(MODEL_REPO / "postmono.toml", [[old, new]], tmp_path)
    assert Cli().run(["check", "--root", str(MODEL_REPO)]) == 0
    assert Cli().run(["check", "--root", str(MODEL_REPO), "--config", str(config)]) == EXIT_NO_PLAN


def test_pick_refuses_an_imports_row_that_names_no_unit(tmp_path: Path) -> None:
    edit = ["[evidence]\n", '[[imports]]\nunit = "omega"\nimports = ["delta"]\n\n[evidence]\n']
    config = edited_policy(MODEL_REPO / "postmono.toml", [edit], tmp_path)
    write_evidence(tmp_path, {})
    (tmp_path / "diff.txt").write_text("M\tapps/alpha/api.py\n")
    out = tmp_path / "plan.json"
    argv = ["pick", "--root", str(MODEL_REPO), "--config", str(config), "--evidence-dir", str(tmp_path)]
    argv += ["--diff-file", str(tmp_path / "diff.txt"), "--stage", "review", "--out", str(out)]
    assert Cli().run(argv) == EXIT_NO_PLAN
    assert not out.exists()


@pytest.mark.parametrize(
    "directories,ids,owner",
    [
        (["apps/a", "apps/a/b"], {}, "b"),
        (["libs/parent", "libs/parent/child"], {"libs/parent/child": "z-child"}, "z-child"),
    ],
    ids=["parent-name-sorts-first", "child-id-sorts-last"],
)
def test_the_deepest_unit_directory_owns_a_file(directories: list[str], ids: dict[str, str], owner: str) -> None:
    inventory = Inventory.discover(directories, None, frozenset(), ids)
    assert inventory.owner_of(f"{directories[1]}/code.py") == owner
    assert inventory.owner_of(f"{directories[0]}/code.py") == PurePosixPath(directories[0]).name


def test_an_id_from_the_ids_table_cannot_take_another_directorys_name() -> None:
    with pytest.raises(ConfigError, match="two unit directories share the id 'beta'"):
        Inventory.discover(["apps/alpha", "apps/beta"], None, frozenset(), {"apps/alpha": "beta"})


def test_check_with_root_warns_about_a_glob_that_matches_no_tracked_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = committed_repo(tmp_path)
    edited_policy(root / "postmono.toml", [['"apps/*/vendor/**"', '"apps/*/vendr/**"']], root)
    git(root, "commit", "--quiet", "-am", "rename")

    assert Cli().run(["check", "--root", str(root)]) == 0

    warnings = capsys.readouterr().err
    assert "[admit] joins names 'apps/*/vendr/**', which matches no tracked file" in warnings
    assert "evidence 'schema' triggers names 'shared/schema.json', which matches no tracked file" in warnings
    assert "[admit] paths names 'apps/**'" not in warnings
    assert "[run_all] paths names 'build.lock'" not in warnings


def test_the_policy_records_each_path_glob_list_it_reads_under_its_table_and_key() -> None:
    config = ConfigReader(MODEL_REPO / "postmono.toml").read()
    labels = dict(config.path_globs)
    assert labels["[units] glob"] == ("apps/*", "libs/*")
    assert labels["[admit] paths"] == config.admit.patterns
    assert labels["[[inputs]] 'apps/alpha/catalog/**' path"] == ("apps/alpha/catalog/**",)
    assert labels["evidence 'schema' triggers"] == ("shared/schema.json", "apps/*/vendor/fixtures/schema.json")
    # A key that holds no glob in this policy records nothing.
    assert "[admit] start_only" in labels and "suite 'core' subset_needs" not in labels


def test_core_names_no_repo_and_no_stage() -> None:
    forbidden = re.compile(r"posthog|django|products|snob|trunk", re.IGNORECASE)
    ci_system = re.compile(r"github|depot", re.IGNORECASE)
    stage_literal = re.compile(r"[\"'](draft|ready|queue|recovery|unnarrowed|master|forced)[\"']")
    for source in sorted(CORE.rglob("*.py")):
        name = source.relative_to(CORE).as_posix()
        text = source.read_text()
        assert not forbidden.search(text), f"{name} names a repo or CI system"
        # The path gates check CI files, and the workflow reader reads them as text, so both name GitHub Actions and
        # Depot CI, which run the syntax they read. The planner imports neither.
        if not name.startswith("pathgates/") and name != "readers/workflows.py":
            assert not ci_system.search(text), f"{name} names a CI system"
        assert not stage_literal.search(text), f"{name} names a stage"


def test_planner_never_imports_the_path_gates() -> None:
    # The command line runs `postmono gates` too, so it is the one module outside the package that names it.
    for source in sorted(CORE.glob("*.py")):
        if source.name != "cli.py":
            assert "pathgates" not in source.read_text(), f"{source.name} imports the path gates"
    # PyYAML is for the path gates only, so the planner loads neither them nor any other package outside the standard
    # library. Modules the interpreter loaded at startup, such as an editable install's finder, do not count.
    # An adapter runs the readers and the evidence helpers next to its own pins, so they load no package either.
    code = (
        "import sys; before = set(sys.modules); import postmono.planner, postmono.lanes, postmono.explain; "
        "import postmono.readers, postmono.evidence; "
        "tops = {m.split('.')[0] for m in set(sys.modules) - before}; "
        "print(sorted(m for m in set(sys.modules) - before if 'pathgates' in m) "
        "+ sorted(tops - set(sys.stdlib_module_names) - {'postmono'}))"
    )
    loaded = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True, cwd=CORE.parent)
    assert loaded.stdout.strip() == "[]"


def watched_answer(graph: dict[str, Any]) -> dict[str, Any]:
    """The format 2 answer that states what a format 1 graph states: each isolated unit passes a level no unit claims."""
    groups = {
        unit: {
            "claimed": None,
            "passes": entry["isolated"],
            "closure": entry["watched"],
        }
        for unit, entry in graph["units"].items()
    }
    return {
        "format": 2,
        "head": "0" * 40,
        "dirty": False,
        "inputs": "1" * 64,
        "complete": True,
        "problems": [],
        "covers": graph["covers"],
        "groups": groups,
        "graph": graph["imports"],
    }


def translatable(graph: Any) -> bool:
    """A complete, well-formed format 1 graph whose covers are every Python file, which format 2 always covers."""
    if not isinstance(graph, dict) or graph.get("complete") is not True or graph.get("covers") != ["**/*.py"]:
        return False
    units = graph.get("units")
    if not isinstance(units, dict) or not isinstance(graph.get("imports"), dict):
        return False
    return all(
        isinstance(entry.get("watched"), list) and isinstance(entry.get("isolated"), bool) for entry in units.values()
    )


TRANSLATABLE = [
    name
    for name in sorted(CASES)
    if translatable({**DEFAULT_EVIDENCE, **CASES[name].get("evidence", {})}["graph.json"])
]


@pytest.mark.parametrize("name", TRANSLATABLE)
def test_watched_answer_plans_like_the_graph_it_states(name: str, tmp_path: Path) -> None:
    run = CaseRun(CASES[name], tmp_path / "format1")
    graph = {**DEFAULT_EVIDENCE, **run.case.get("evidence", {})}["graph.json"]
    translated = {**run.case, "evidence": {**run.case.get("evidence", {}), "graph.json": watched_answer(graph)}}

    expected, _ = run.plan()
    plan, _ = CaseRun(translated, tmp_path / "format2").plan()

    for entry in (expected, plan):
        # A policy without a graph source, such as one whose units are independent, reads neither answer.
        entry["evidence"].get("imports", {}).pop("sha256", None)
    assert plan == expected


# Pick reads the whole answer as unknown; the lanes read past it and count alpha as not isolated.
PASSES_NOT_A_FLAG = {
    "groups": {
        **watched_answer(DEFAULT_EVIDENCE["graph.json"])["groups"],
        "alpha": {"claimed": None, "passes": "no", "closure": []},
    }
}


@pytest.mark.parametrize(
    "change",
    [
        {"dirty": True},
        {"dirty": None},
        {"head": None},
        {"complete": False, "problems": ["inputs: cannot read apps/gamma/api.py"]},
        {"graph": {"beta": "alpha"}},
        {"groups": {"gamma": {"claimed": "gamma/product.yaml", "passes": True}}},
        PASSES_NOT_A_FLAG,
        {"covers": "**/*.py"},
        {"covers": ["**/*.py", "!apps/**", "apps/gamma/**"]},
    ],
    ids=[
        "dirty",
        "dirty-null",
        "head-null",
        "incomplete",
        "graph-not-lists",
        "closure-omitted",
        "passes-not-a-flag",
        "covers-not-a-list",
        "covers-include-after-exclusion",
    ],
)
def test_watched_answer_that_cannot_describe_the_tree_reads_as_unknown(change: dict[str, Any], tmp_path: Path) -> None:
    answer = {**watched_answer(DEFAULT_EVIDENCE["graph.json"]), **change}
    case = {"stage": "review", "diff": ["M\tapps/gamma/internal.py"], "evidence": {"graph.json": answer}}
    plan, _ = CaseRun(case, tmp_path / "run").plan()
    assert plan["evidence"]["imports"]["present"] is False
    assert all(entry["verdict"] == "run" for unit, entry in plan["targets"].items() if unit != "fast")


def test_watched_answer_without_covers_reads_as_unknown(tmp_path: Path) -> None:
    answer = watched_answer(DEFAULT_EVIDENCE["graph.json"])
    del answer["covers"]
    case = {"stage": "review", "diff": ["M\tapps/gamma/internal.py"], "evidence": {"graph.json": answer}}
    plan, _ = CaseRun(case, tmp_path / "run").plan()
    assert plan["evidence"]["imports"]["present"] is False
    assert plan["evidence"]["imports"]["reason"].endswith("has no covers")
    assert all(entry["verdict"] == "run" for unit, entry in plan["targets"].items() if unit != "fast")


def test_watched_answer_counts_a_claiming_unit_that_fails_as_not_isolated(tmp_path: Path) -> None:
    answer = watched_answer(DEFAULT_EVIDENCE["graph.json"])
    answer["groups"]["gamma"]["claimed"] = "gamma/product.yaml"
    answer["groups"]["gamma"]["passes"] = False
    case = {"stage": "review", "diff": ["M\tapps/gamma/internal.py"], "evidence": {"graph.json": answer}}
    plan, _ = CaseRun(case, tmp_path / "run").plan()
    assert {"kind": "dependent", "witness": ["apps/gamma/internal.py"]} in plan["targets"]["beta"]["obligations"]


@pytest.mark.parametrize(
    "change, has_imports, has_sets",
    [
        ({}, True, True),
        ({"complete": False, "problems": ["inputs: cannot read apps/gamma/api.py"]}, True, False),
        ({"groups": {"gamma": {"claimed": None, "passes": True}}}, True, False),
        ({"graph": {"beta": "alpha"}}, False, True),
        ({"dirty": True}, False, False),
        ({"head": None}, False, False),
        ({"groups": None}, False, False),
        (PASSES_NOT_A_FLAG, True, True),
    ],
    ids=[
        "clean",
        "incomplete",
        "closure-omitted",
        "graph-not-lists",
        "dirty",
        "head-null",
        "groups-not-a-table",
        "passes-not-a-flag",
    ],
)
def test_watched_answer_halves_fail_apart(change: dict[str, Any], has_imports: bool, has_sets: bool) -> None:
    graph = DEFAULT_EVIDENCE["graph.json"]
    answer = {**watched_answer(graph), **change}
    answer["graph"] = {**answer["graph"], "orphan": []} if isinstance(answer["graph"], dict) else answer["graph"]

    halves = WatchedAnswerReader("graph.json", answer).halves()

    assert (halves.imports is not None, halves.sets is not None) == (has_imports, has_sets)
    if halves.imports is not None:
        assert halves.imports["orphan"] == frozenset()
    if halves.sets is not None:
        assert halves.sets.isolated == {unit for unit, entry in graph["units"].items() if entry["isolated"]}


@pytest.mark.parametrize(
    "globs,path,expected",
    [
        (GlobSet([], literal_paths=["apps/gamma/[ab]*.txt"]), "apps/gamma/[ab]*.txt", True),
        (GlobSet([], literal_paths=["apps/gamma/[ab]*.txt"]), "apps/gamma/a1.txt", False),
        (GlobSet(["apps/*/api.py", "apps/beta/notes.txt"]), "apps/beta/notes.txt", True),
        (GlobSet(["apps/*/api.py", "apps/beta/notes.txt"]), "apps/beta/other.txt", False),
        (GlobSet(["apps/**", "!apps/beta/**", "apps/beta/api.py"]), "apps/beta/api.py", True),
        (GlobSet(["apps/beta/api.py", "!apps/beta/**"]), "apps/beta/api.py", False),
        (GlobSet(["!apps/beta/**"], literal_paths=["apps/beta/api.py"]), "apps/beta/api.py", True),
    ],
    ids=[
        "literal-path-matches-itself",
        "literal-path-is-no-glob",
        "literal-pattern",
        "literal-pattern-only-itself",
        "later-pattern-adds-back",
        "later-exclude-removes",
        "exclude-never-removes-a-literal-path",
    ],
)
def test_glob_set_matches(globs: GlobSet, path: str, expected: bool) -> None:
    assert globs.match(path) is expected


@pytest.mark.parametrize("name", sorted(CASES))
def test_model_plans_like_the_policy_it_was_built_from(name: str, tmp_path: Path) -> None:
    policy_run = CaseRun(CASES[name], tmp_path / "policy")
    model = tmp_path / "model.json"
    model.write_text(json.dumps(tomllib.loads(policy_run.config.read_text())))
    from_policy, _ = policy_run.plan()
    from_model, _ = CaseRun(CASES[name], tmp_path / "model", model_path=model).plan()

    for plan in (from_policy, from_model):
        plan["inputs"].pop("config")
    assert from_model == from_policy


def test_pick_with_model_plans_like_pick_with_the_policy(tmp_path: Path) -> None:
    model = tmp_path / "model.json"
    model.write_text(json.dumps(tomllib.loads((MODEL_REPO / "postmono.toml").read_text())))
    from_policy, _ = CaseRun(CASES["alpha_code_review"], tmp_path / "policy").pick()
    from_model, _ = CaseRun(CASES["alpha_code_review"], tmp_path / "model", model_path=model).pick()
    for plan in (from_policy, from_model):
        plan["inputs"].pop("config")
    assert from_model == from_policy


def test_policy_that_names_a_model_builder_writes_no_plan(tmp_path: Path) -> None:
    config = tmp_path / "postmono.toml"
    config.write_text((MODEL_REPO / "postmono.toml").read_text() + '\n[model]\nbuilder = "build-model"\n')
    out = tmp_path / "plan.json"
    argv = ["pick", "--root", str(MODEL_REPO), "--config", str(config), "--stage", "review"]
    argv += ["--diff-file", str(tmp_path / "diff.txt"), "--out", str(out)]
    (tmp_path / "diff.txt").write_text("M\tshared/core.py\n")
    assert Cli().run(argv) == EXIT_NO_PLAN
    assert not out.exists()


# A plan the way a vendor job keeps one: every unit stands alone, and any other file runs them all.
VENDOR_PLAN = """
[plans.vendors.admit]
paths = ["**"]
start_only = ["**/*.md"]

[plans.vendors.units]
glob = "apps/*"
independent = true

[plans.vendors.run_all]
paths = ["**", "!apps/*/**"]

[[plans.vendors.stages]]
name = "review"
"""
BUILDER = '\n[model]\nbuilder = "build-model"\n'


def policy_with(directory: Path, extra: str, main: str | None = None) -> Path:
    """The model policy, or `main`, with `extra` appended, as one file."""
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "postmono.toml"
    path.write_text((MODEL_REPO / "postmono.toml").read_text() if main is None else main)
    path.write_text(path.read_text() + extra)
    return path


def test_a_plan_plans_without_the_main_policys_model_build(tmp_path: Path) -> None:
    config = policy_with(tmp_path, BUILDER + VENDOR_PLAN)
    (tmp_path / "diff.txt").write_text("M\tapps/gamma/api.py\nD\tapps/gamma/old.py\n")
    out = tmp_path / "plan.json"
    argv = ["pick", "--root", str(MODEL_REPO), "--config", str(config), "--stage", "review"]
    argv += ["--diff-file", str(tmp_path / "diff.txt"), "--out", str(out)]
    assert Cli().run(argv) == EXIT_NO_PLAN
    assert Cli().run([*argv, "--plan", "vendors"]) == 0
    plan = json.loads(out.read_text())
    assert [target for target, entry in plan["targets"].items() if entry["verdict"] != "unaffected"] == ["gamma"]


def test_a_plans_digest_covers_its_own_table_only(tmp_path: Path) -> None:
    plan = ConfigReader(policy_with(tmp_path / "a", VENDOR_PLAN)).read("vendors")
    main_edited = (MODEL_REPO / "postmono.toml").read_text().replace("why = 1", "").replace("# An invented", "# A")
    beside_another_main = ConfigReader(policy_with(tmp_path / "b", VENDOR_PLAN, main_edited)).read("vendors")
    edited_plan = ConfigReader(policy_with(tmp_path / "c", VENDOR_PLAN.replace("**/*.md", "**/*.rst"))).read("vendors")
    assert beside_another_main.digest == plan.digest
    assert edited_plan.digest != plan.digest
    assert ConfigReader(tmp_path / "a" / "postmono.toml").read().digest != plan.digest


@pytest.mark.parametrize(
    "extra,plan,message",
    [
        (VENDOR_PLAN, "rust", "has no plan 'rust'; its plans: vendors"),
        (
            VENDOR_PLAN + '\n[plans.vendors.model]\nbuilder = "build-vendors"\n',
            "vendors",
            "plan 'vendors' holds decisions only: build the model with `build-vendors` and pass --model",
        ),
        (VENDOR_PLAN + "\n[plans.vendors.lanes]\n", "vendors", r"\[plans.vendors\] has unknown keys lanes"),
        (
            VENDOR_PLAN.replace("independent = true", "independent = true\ntests = 1"),
            "vendors",
            r"\[plans.vendors\] \[units\] tests must be a list",
        ),
        ('\n[plans.Vendors.units]\nglob = "apps/*"\n', None, r"\[plans.Vendors\] id must be lowercase"),
        (VENDOR_PLAN + BUILDER, None, "holds decisions only: build the model with `build-model`"),
    ],
    ids=["unknown-plan", "plan-names-a-builder", "plan-holds-lanes", "plan-key-wrong-type", "plan-id", "main-builder"],
)
def test_a_plan_the_planner_could_not_honor_is_refused(
    extra: str, plan: str | None, message: str, tmp_path: Path
) -> None:
    with pytest.raises(ConfigError, match=message):
        ConfigReader(policy_with(tmp_path, extra)).read(plan)


def test_a_file_of_plans_alone_names_them_when_no_plan_is_asked_for(tmp_path: Path) -> None:
    config = policy_with(tmp_path, VENDOR_PLAN, main="")
    with pytest.raises(ConfigError, match="holds only plans, so name one with --plan: vendors"):
        ConfigReader(config).read()
    assert ConfigReader(config).read("vendors").independent


def test_a_built_model_that_carries_the_plans_reads_them(tmp_path: Path) -> None:
    config = policy_with(tmp_path, VENDOR_PLAN)
    model = tmp_path / "model.json"
    model.write_text(json.dumps(tomllib.loads(config.read_text())))
    from_model = ConfigReader(model).read_model("vendors")
    from_policy = ConfigReader(config).read("vendors")
    assert (from_model.digest, from_model.path_globs) == (from_policy.digest, from_policy.path_globs)
    assert dict(from_model.path_globs)["[plans.vendors] [admit] paths"] == ("**",)


def test_check_reads_one_plan_with_plan_and_every_plan_without(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = policy_with(tmp_path / "ok", BUILDER + VENDOR_PLAN)
    assert Cli().run(["check", "--root", str(MODEL_REPO), "--config", str(config), "--plan", "vendors"]) == 0
    assert capsys.readouterr().out == f"{config} [plans.vendors]: ok\n"
    stale = policy_with(tmp_path / "stale", VENDOR_PLAN.replace('"**/*.md"', '"gone/*.md"'))
    assert Cli().run(["check", "--root", str(MODEL_REPO), "--config", str(stale), "--plan", "vendors"]) == 0
    assert "warning: [plans.vendors] [admit] start_only names 'gone/*.md'" in capsys.readouterr().err
    ghost = VENDOR_PLAN + '\n[[plans.vendors.inputs]]\npath = "apps/alpha/data.json"\nunits = ["ghost"]\n'
    ghost_config = policy_with(tmp_path / "ghost", ghost)
    assert Cli().run(["check", "--root", str(MODEL_REPO), "--config", str(ghost_config)]) == EXIT_NO_PLAN
    assert "[plans.vendors] [[inputs]] 'apps/alpha/data.json' names ghost" in capsys.readouterr().err
    for builder, message in [
        ("\n[plans.vendors]\nmodel = false\n", "[plans.vendors] model must be a table"),
        ('\n[plans.vendors.model]\nbiulder = "b"\n', "[plans.vendors] model has unknown keys biulder"),
    ]:
        misspelled = policy_with(tmp_path / "builder", builder)
        assert Cli().run(["check", "--config", str(misspelled)]) == EXIT_NO_PLAN
        assert message in capsys.readouterr().err
    broken = policy_with(tmp_path / "broken", VENDOR_PLAN.replace('"**/*.md"', '"/docs"'))
    assert Cli().run(["check", "--config", str(broken)]) == EXIT_NO_PLAN
    assert "[plans.vendors] [admit] start_only names '/docs'" in capsys.readouterr().err


# Edits that make the model policy one whose units stand alone: no graph and no [shared] code they import.
INDEPENDENT = ['glob = ["apps/*", "libs/*"]', GLOB_WITH + "independent = true"]
NO_SHARED = ['[shared]\npaths = ["shared/**", "templates/**"]\n\n', ""]
NO_GRAPH = ['imports = { kind = "graph", file = "graph.json" }\n', ""]
WALKING_REACH = [
    '"apps/*/vendor/fixtures/schema.json"] }',
    '"apps/*/vendor/fixtures/schema.json"], walk_importers = true }',
]


def test_a_reach_source_that_walks_importers_needs_a_graph(tmp_path: Path) -> None:
    config = edited_policy(MODEL_REPO / "postmono.toml", [NO_GRAPH, WALKING_REACH], tmp_path)
    with pytest.raises(
        ConfigError, match="reach 'schema' walks importers, so the policy needs a graph evidence source"
    ):
        ConfigReader(config).read()


@pytest.mark.parametrize(
    "edits,message",
    [
        ([INDEPENDENT, NO_SHARED], "walks no importers, so the policy cannot read a graph evidence source"),
        ([INDEPENDENT, NO_GRAPH], r"walks no importers, so \[shared\] cannot name code"),
        (
            [
                INDEPENDENT,
                NO_SHARED,
                NO_GRAPH,
                ["[evidence]\n", '[[imports]]\nunit = "gamma"\nimports = ["delta"]\n\n[evidence]\n'],
            ],
            r"cannot hold \[\[imports\]\] rows",
        ),
        (
            [INDEPENDENT, NO_SHARED, NO_GRAPH, ['units = ["gamma"]', 'units = ["gamma"]\ncontract = true']],
            r"\[\[inputs\]\] 'apps/alpha/catalog/\*\*' cannot be a contract input",
        ),
        ([[INDEPENDENT[0], GLOB_WITH + 'independent = "yes"']], "independent must be true or false"),
        ([INDEPENDENT, NO_SHARED, NO_GRAPH, WALKING_REACH], "so reach 'schema' cannot walk importers"),
    ],
    ids=["graph", "shared", "imports", "contract-input", "not-a-bool", "walking-reach"],
)
def test_independent_units_refuse_what_would_reach_past_them(
    edits: list[list[str]], message: str, tmp_path: Path
) -> None:
    with pytest.raises(ConfigError, match=message):
        ConfigReader(edited_policy(MODEL_REPO / "postmono.toml", edits, tmp_path)).read()
