import json
import tomllib
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from postmono.cli import EXIT_NO_PLAN, Cli
from postmono.config import ConfigError
from postmono.globs import GlobContainment, GlobSet
from postmono.lanes_model import LaneModel, LaneRule
from postmono.pathgates.command import EXIT_FINDINGS
from postmono.stale import CheckSettingsReader, ShadowedRows, UnmatchedGlobs
from tests.helpers import git
from tests.test_lanes import POLICY, lane_model

PLAN = '\n[plans.lib.admit]\npaths = ["libs/**"]\n\n[plans.lib.units]\nglob = "libs/*"\n\n[[plans.lib.stages]]\nname = "x"\n'
SPARE = "spare/**"


def rule(*paths: str, kind: str = "claim", **change: Any) -> LaneRule:
    lanes = change.pop("lanes", ("core",) if kind in ("claim", "add") else ())
    fields = {"unavailable": "widen", "evidence": None, "fallback_paths": None, "if_target": None, **change}
    return LaneRule(id="", kind=kind, paths=GlobSet(paths), lanes=lanes, **fields)


def lane_findings(model: LaneModel, tracked: list[str], place: str) -> list[str]:
    return [finding for finding in UnmatchedGlobs(tracked, ()).lanes(model) if finding.startswith(f"[lanes{place}")]


@pytest.mark.parametrize(
    ("place", "tracked", "unmatched"),
    [
        ("] tripwires[6]", ["ci/checks/a.yaml"], []),
        ("] tripwires[6]", ["ci/checks/a.yml"], ["ci/checks/*.yaml"]),
        ("] tripwires[6]", ["mirror/checks/a.yaml"], []),
        ("] paths[6]", ["queue/a.ts"], []),
        ("] paths[6]", ["queue"], ["queue/**"]),
        ("] paths[0]", ["docs/a.md"], []),
        ("] paths[2] fallback_paths", ["shared/x.py"], ["shared/queue-*/**"]),
        (".partition] owners[0]", ["queue/src/a/x.ts"], ["queue/src/b/**"]),
        (".units] frontend", ["apps/alpha/x.ts"], ["apps/*/client/**"]),
        (".trees] root", ["schemas/users/a.proto"], []),
        (".trees] root", ["schema/users/a.proto"], ["schemas"]),
        (".trees] root", ["schemas"], ["schemas"]),
        (".aliases]", ["mirror/a.yml"], []),
        (".aliases]", ["ci/a.yml"], ["mirror/"]),
    ],
    ids=[
        "tripwire-matches",
        "tripwire-suffix-gone",
        "tripwire-matches-through-the-alias",
        "directory-name-with-files-below",
        "directory-replaced-by-a-file",
        "exclude-that-matches-nothing",
        "fallback",
        "partition-owner",
        "unit-paths",
        "root",
        "root-moved",
        "root-that-is-a-file",
        "alias-target-that-no-file-names",
        "alias-prefix-gone",
    ],
)
def test_a_lane_path_that_matches_nothing_tracked_is_found(
    tmp_path: Path, place: str, tracked: list[str], unmatched: list[str]
) -> None:
    findings = lane_findings(lane_model(tmp_path), tracked, place)
    assert [finding.split(" names ")[1] for finding in findings] == [
        f"{pattern!r}, which matches no tracked file" for pattern in unmatched
    ]


@pytest.mark.parametrize(
    ("edit", "tracked", "place", "finding"),
    [
        (
            ('"ci/web.yml"', '"mirror/web.yml"'),
            "mirror/web.yml",
            "] tripwires[3]",
            " paths names 'mirror/web.yml', which matches no tracked file once [lanes.aliases] is applied",
        ),
        (
            ('"shared/**"', '"ci/web.yml"'),
            "mirror/web.yml",
            "] paths[3]",
            " paths names 'ci/web.yml', which matches no tracked file",
        ),
        (('"schemas"', '"web[v2]"'), "web[v2]/a.proto", ".trees] root", None),
        (
            ('"schemas"', '"web[v2]"'),
            "web2/a.proto",
            ".trees] root",
            " names 'web[v2]', which matches no tracked file",
        ),
        (('"mirror/"', '"web[v2]/"'), "web[v2]/a.yml", ".aliases] 'web[v2]/'", None),
        (
            ('"mirror/"', '"web[v2]/"'),
            "web2/a.yml",
            ".aliases] 'web[v2]/'",
            " names 'web[v2]/', which matches no tracked file",
        ),
        (('"schemas"', '"!web"'), "!web/a.proto", ".trees] root", None),
        (('"mirror/"', '"!web/"'), "!web/a.yml", ".aliases] '!web/'", None),
    ],
    ids=[
        "tripwire-names-the-aliased-copy",
        "path-rule-names-the-alias-target",
        "root-with-a-wildcard-character",
        "root-is-no-glob",
        "alias-prefix-with-a-wildcard-character",
        "alias-prefix-is-no-glob",
        "root-that-starts-with-an-exclamation-mark",
        "alias-prefix-that-starts-with-an-exclamation-mark",
    ],
)
def test_a_lane_path_is_read_as_the_engine_reads_it(
    tmp_path: Path, edit: tuple[str, str], tracked: str, place: str, finding: str | None
) -> None:
    assert edit[0] in POLICY
    findings = lane_findings(lane_model(tmp_path, POLICY.replace(*edit)), [tracked], place)
    assert findings == ([] if finding is None else [f"[lanes{place}{finding}"])


def test_the_lanes_findings_leave_out_the_unit_globs_the_lanes_read_too(tmp_path: Path) -> None:
    findings = UnmatchedGlobs(["README"], ()).lanes(lane_model(tmp_path))
    assert findings and all(finding.startswith("[lanes") for finding in findings)


TAKEN = "[lanes] paths[1] never decides a file, since rows above it take all its paths: 'lib/a/**' by "
WIDE = rule("lib/**")
NARROW = rule("lib/a/**")


@pytest.mark.parametrize(
    ("tripwires", "rules", "finding"),
    [
        ([], [WIDE, NARROW], TAKEN + "paths[0]"),
        ([], [rule("lib/**", kind="inert"), NARROW], TAKEN + "paths[0]"),
        ([], [rule("lib/**", kind="partition"), NARROW], TAKEN + "paths[0]"),
        ([], [rule("lib/**", kind="unit"), NARROW], TAKEN + "paths[0]"),
        ([], [WIDE, replace(NARROW, kind="add")], TAKEN + "paths[0]"),
        ([], [rule("lib/**", "!lib/b/**"), NARROW], TAKEN + "paths[0]"),
        ([WIDE], [rule("web/**"), NARROW], TAKEN + "tripwires[0]"),
        ([rule("web/**", kind="pass"), WIDE], [rule("web/**"), NARROW], TAKEN + "tripwires[1]"),
        ([WIDE, rule("lib/a/*.md", "web/x", kind="pass")], [rule("web/**"), NARROW], TAKEN + "tripwires[0]"),
        ([WIDE, NARROW], [], TAKEN.replace("paths[1]", "tripwires[1]") + "tripwires[0]"),
        ([rule("lib/**", kind="pass"), NARROW], [], TAKEN.replace("paths[1]", "tripwires[1]") + "tripwires[0]"),
        ([replace(WIDE, consumers="x"), NARROW], [], TAKEN.replace("paths[1]", "tripwires[1]") + "tripwires[0]"),
        ([], [NARROW, WIDE], None),
        ([], [NARROW, rule("lib/b/**"), WIDE], None),
        ([], [WIDE, rule("lib/a/**", "web/**")], None),
        ([], [rule("lib/**", "!lib/a/x/**"), NARROW], None),
        ([], [rule("lib/**", kind="add"), NARROW], None),
        ([], [rule("lib/**", kind="linked"), NARROW], None),
        ([], [rule("lib/**", kind="crate"), NARROW], None),
        ([], [replace(WIDE, evidence="x"), NARROW], None),
        ([], [replace(WIDE, evidence="x", fallback_paths=GlobSet(["lib/**"])), NARROW], None),
        ([], [replace(WIDE, if_target="extra"), NARROW], None),
        ([], [replace(WIDE, kind="inert", if_target="extra"), NARROW], None),
        ([], [replace(WIDE, unavailable="next"), NARROW], None),
        ([replace(WIDE, lanes=(), consumers="x"), NARROW], [], None),
        ([replace(WIDE, lanes=(), consumers="x")], [rule("web/**"), NARROW], None),
        ([rule("lib/**", kind="pass")], [rule("web/**"), NARROW], None),
        ([rule("lib/a/*.md", kind="pass"), WIDE], [rule("web/**"), NARROW], None),
        ([rule("mirror/**")], [rule("mirror/a/**")], None),
        ([rule("copy*/**")], [rule("copy[[]v2]/a/**")], None),
    ],
    ids=[
        "claim",
        "inert",
        "partition",
        "unit",
        "add-below-a-claim",
        "exclude-elsewhere",
        "tripwire-over-path-rule",
        "pass-tripwire-elsewhere",
        "pass-tripwire-below-the-claim",
        "tripwire-over-tripwire",
        "pass-tripwire-over-tripwire",
        "tripwire-with-lanes-and-consumers",
        "narrow-first",
        "last-row-for-files-to-come",
        "one-path-free",
        "exclude-inside",
        "add-goes-on",
        "linked-goes-on",
        "crate-may-go-on",
        "limited-to-a-fact",
        "limited-to-a-fact-with-fallback",
        "only-with-a-target",
        "inert-only-with-a-target",
        "unavailable-goes-on",
        "consumers-may-pass-over-a-tripwire",
        "consumers-may-pass-to-the-rules",
        "pass-tripwire-sends-on",
        "pass-tripwire-above-the-claim",
        "alias-hides-the-path",
        "alias-with-a-wildcard-character-hides-the-path",
    ],
)
def test_a_row_is_shadowed_only_when_no_fact_or_file_can_make_it_decide(
    tmp_path: Path, tripwires: list[LaneRule], rules: list[LaneRule], finding: str | None
) -> None:
    placed = {
        "tripwires": tuple(replace(row, id=f"tripwires[{index}]") for index, row in enumerate(tripwires)),
        "rules": tuple(replace(row, id=f"paths[{index}]") for index, row in enumerate(rules)),
    }
    model = replace(lane_model(tmp_path), aliases={"mirror/": "ci/", "copy[v2]/": "ci/"}, **placed)
    assert ShadowedRows(model).findings() == ([] if finding is None else [finding])


def test_rows_of_many_unrelated_globs_are_not_compared_glob_by_glob(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    compared: list[tuple[str, str]] = []

    class Counted(GlobContainment):
        def __init__(self, outer: str, inner: str) -> None:
            compared.append((outer, inner))
            super().__init__(outer, inner)

    monkeypatch.setattr("postmono.stale.GlobContainment", Counted)
    rows = tuple(rule(*(f"lib/{letter}{index}/**" for index in range(20))) for letter in "ab")
    assert ShadowedRows(replace(lane_model(tmp_path), tripwires=(), rules=rows)).findings() == []
    assert compared == []


def test_no_row_of_the_model_lanes_is_shadowed_and_a_finding_names_the_rows_by_id(tmp_path: Path) -> None:
    assert ShadowedRows(lane_model(tmp_path)).findings() == []
    late = '  { id = "units", kind = "unit", paths = ["apps/*/**"] },\n'
    model = lane_model(
        tmp_path, POLICY.replace(late, late + '  { id = "late", paths = ["web/x"], lanes = ["web"] },\n')
    )
    assert ShadowedRows(model).findings() == [
        "[lanes] paths[12] 'late' never decides a file, since rows above it take all its paths: 'web/x' by paths[5] 'web'"
    ]


@pytest.mark.parametrize(
    ("table", "message"),
    [
        ({"blocks": True}, "[check] has unknown keys blocks"),
        ({"blocking": ["globs"]}, "[check] blocking must be true or false"),
        ({"unmatched_ok": "a/**"}, "[check] unmatched_ok must be a list of strings"),
        ({"unmatched_ok": ["a//"]}, "[check] unmatched_ok names 'a//', which is no relative path inside the repo"),
        ({"unmatched_ok": ["/a/**"]}, "[check] unmatched_ok names '/a/**', which is no relative path inside the repo"),
    ],
)
def test_the_check_table_refuses_what_it_does_not_know(table: dict[str, Any], message: str) -> None:
    with pytest.raises(ConfigError) as error:
        CheckSettingsReader().read({"check": table})
    assert str(error.value) == message


def check(root: Path, text: str, *args: str) -> int:
    (root / "postmono.toml").write_text(text)
    return Cli().run(["check", "--root", str(root), *args])


@pytest.fixture
def small_repo(tmp_path: Path) -> Path:
    """A repo with a file for every glob of SMALL but its spare one."""
    for file in ("libs/parser/a.py", "tests/a.py"):
        (tmp_path / file).parent.mkdir(parents=True)
        (tmp_path / file).write_text("")
    git(tmp_path, "init", "--quiet")
    git(tmp_path, "add", "libs", "tests")
    git(tmp_path, "commit", "--quiet", "-m", "base")
    return tmp_path


SMALL = f"""
[admit]
paths = ["libs/**", "tests/**", "{SPARE}"]

[units]
glob = "libs/*"

[[stages]]
name = "x"
"""
# The first exclusion keeps a tracked file out, the second is left over, and the third may keep out files to come.
EXCLUDING = '[shared]\npaths = ["libs/**", "!libs/parser/a.py", "!libs/old.py", "!libs/**/gen/**"]\n'
UNMATCHED = "[admit] paths names 'spare/**', which matches no tracked file"


@pytest.mark.parametrize(
    ("table", "args", "code", "errors"),
    [
        ("", [], 0, [f"warning: {UNMATCHED}"]),
        ("[check]\nblocking = false\n", [], 0, [f"warning: {UNMATCHED}"]),
        ("[check]\nblocking = true\n", [], EXIT_FINDINGS, [UNMATCHED]),
        (f'[check]\nblocking = true\nunmatched_ok = ["{SPARE}"]\n', [], 0, []),
        (
            f'[check]\nblocking = true\nunmatched_ok = ["{SPARE}", "tests/**"]\n',
            [],
            EXIT_FINDINGS,
            ["[check] unmatched_ok names 'tests/**', which now matches a tracked file"],
        ),
        (
            f'[check]\nblocking = true\nunmatched_ok = ["{SPARE}", "gone/**"]\n',
            [],
            EXIT_FINDINGS,
            ["[check] unmatched_ok names 'gone/**', which no checked glob list holds"],
        ),
        (f'[check]\nblocking = true\nunmatched_ok = ["{SPARE}"]\n', ["--plan", "lib"], 0, []),
        ("[check]\nblock = true\n", ["--plan", "lib"], EXIT_NO_PLAN, ["[check] has unknown keys block"]),
        (
            f'{EXCLUDING}[check]\nblocking = true\nunmatched_ok = ["{SPARE}"]\n',
            [],
            EXIT_FINDINGS,
            ["[shared] paths names '!libs/old.py', which matches no tracked file"],
        ),
        (f'{EXCLUDING}[check]\nblocking = true\nunmatched_ok = ["{SPARE}", "!libs/old.py"]\n', [], 0, []),
    ],
    ids=[
        "default-warns",
        "not-blocking",
        "blocking",
        "excused",
        "excused-glob-matches",
        "excused-glob-gone",
        "a-plan-alone-does-not-judge-the-other-globs",
        "a-plan-reads-the-table",
        "an-exclusion-that-keeps-out-nothing",
        "excused-exclusion",
    ],
)
def test_check_fails_on_a_finding_only_when_the_policy_blocks(
    small_repo: Path, capsys: pytest.CaptureFixture[str], table: str, args: list[str], code: int, errors: list[str]
) -> None:
    assert check(small_repo, f"{SMALL}{table}{PLAN}", *args) == code
    captured = capsys.readouterr()
    assert captured.err.splitlines() == [f"postmono: {error}" for error in errors]
    assert captured.out.endswith(": ok\n") is (code == 0)


def test_an_entry_for_a_plan_with_a_builder_of_its_own_is_not_called_gone(small_repo: Path) -> None:
    table = f'[check]\nblocking = true\nunmatched_ok = ["{SPARE}", "built/**"]\n'
    assert check(small_repo, f"{SMALL}{table}{PLAN}") == EXIT_FINDINGS
    assert check(small_repo, f'{SMALL}{table}{PLAN}\n[plans.built.model]\nbuilder = "make"\n') == 0


def test_check_reports_the_lanes_of_the_policy_and_of_a_built_model(
    small_repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    twice = POLICY.replace(
        '  { paths = ["web.lock"], lanes = ["domain:web-lock"] },\n',
        '  { paths = ["web.lock"], lanes = ["domain:web-lock"] },\n' * 2,
    )
    findings = [
        "[lanes] tripwires[9] paths names 'web.lock', which matches no tracked file",
        "[lanes] tripwires[10] never decides a file, since rows above it take all its paths: 'web.lock' by tripwires[9]",
    ]
    for unit in ("apps/alpha", "apps/beta", "apps/gamma", "libs/delta"):
        (small_repo / unit).mkdir(parents=True)
        (small_repo / unit / "a.py").write_text("")
    git(small_repo, "add", "apps", "libs")
    assert check(small_repo, twice) == 0
    alias = "[lanes.aliases] 'mirror/' names 'mirror/', which matches no tracked file"
    warnings = {f"postmono: warning: {finding}" for finding in [*findings, alias]}
    assert warnings <= set(capsys.readouterr().err.splitlines())

    model = small_repo / "model.json"
    model.write_text(json.dumps({**tomllib.loads(twice), "check": {"blocking": True, "unmatched_ok": ["mirror/"]}}))
    assert Cli().run(["check", "--root", str(small_repo), "--model", str(model)]) == EXIT_FINDINGS
    # The entry is spelled as the finding prints it.
    errors = capsys.readouterr().err
    assert {f"postmono: {finding}" for finding in findings} <= set(errors.splitlines()) and "mirror/" not in errors


def test_a_blocking_check_without_a_list_of_tracked_files_does_not_pass(tmp_path: Path) -> None:
    assert check(tmp_path, SMALL) == 0
    assert check(tmp_path, f"{SMALL}[check]\nblocking = true\n") == EXIT_NO_PLAN
