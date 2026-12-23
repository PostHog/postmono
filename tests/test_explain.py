import json
from pathlib import Path
from typing import Any

import pytest

from postmono.cli import EXIT_NO_PLAN, Cli
from postmono.explain import LaneRefs
from tests.test_pick import DEFAULT_EVIDENCE, MODEL_REPO, VENDOR_PLAN


def policy(directory: Path, edits: list[tuple[str, str]] | None = None) -> Path:
    """The model policy with its lanes table, in one file, as a repo that uses both commands keeps it. Each `(old, new)`
    edit is applied once, for a case that needs a rule or domain the model lacks."""
    text = (MODEL_REPO / "postmono.toml").read_text() + "\n" + (MODEL_REPO / "lanes.toml").read_text()
    for old, new in edits or []:
        assert old in text, f"policy edit finds no {old!r}"
        text = text.replace(old, new, 1)
    path = directory / "postmono.toml"
    path.write_text(text)
    return path


# Anchors in the model's lanes table for a case that adds a rule or a domain.
LAST_DOMAIN = 'rust = { lanes = ["crate:*"] }'
WEB_LOCK_TRIPWIRE = '{ paths = ["web.lock"], lanes = ["domain:web-lock"] },'
SHARED_RULE = '{ id = "shared", paths = ["shared/**"], lanes = ["domain:back-all"] },'
# The model policy's last stage, for a case that adds a plan after it.
NIGHTLY = 'name = "nightly"\neverything = true\n'


def explain(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    paths: list[str],
    extra: list[str] | None = None,
    edits: list[tuple[str, str]] | None = None,
) -> tuple[int, str]:
    evidence = tmp_path / "evidence"
    evidence.mkdir(exist_ok=True)
    for name, content in DEFAULT_EVIDENCE.items():
        (evidence / name).write_text(json.dumps(content))
    config = policy(tmp_path, edits)
    argv = ["explain", "--root", str(MODEL_REPO), "--config", str(config), "--evidence-dir", str(evidence)]
    code = Cli().run([*argv, *(extra or []), *paths])
    return code, capsys.readouterr().out


def explained(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], path: str, edits: list[tuple[str, str]] | None = None
) -> dict[str, Any]:
    code, out = explain(tmp_path, capsys, [path], ["--json"], edits)
    assert code == 0
    [explanation] = json.loads(out)
    return explanation


def deciding_step(explanation: dict[str, Any]) -> dict[str, Any]:
    [step] = [step for step in explanation["lanes"]["steps"] if step["then"] == "decides"]
    return step


def test_a_tripwire_decides_after_the_alias(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    lanes = explained(tmp_path, capsys, "mirror/back.yml")["lanes"]
    assert lanes["alias"] == {"prefix": "mirror/", "to": "ci/", "path": "ci/back.yml"}
    # A claiming tripwire ends the walk, so no path rule is tried.
    [step] = lanes["steps"]
    assert step["step"] == "tripwires[2]"
    assert step["pattern"] == "ci/back.yml"
    assert step["lanes"] == ["core", "back:*", "extra", "tool:lint"]
    assert lanes["widens"] is None


def test_a_consumers_tripwire_may_go_on_to_the_next_tripwire(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    edits = [
        (
            '{ paths = ["ci/**"], lanes = ["domain:all"] },',
            '{ paths = ["ci/scripts/**"], consumers = "workflows" },\n  { paths = ["ci/**"], lanes = ["domain:all"] },',
        ),
        (
            'graph = { file = "graph.json", kind = "watched" }',
            'graph = { file = "graph.json", kind = "watched" }\nworkflows = { file = "w.json", kind = "consumers" }',
        ),
    ]
    lanes = explained(tmp_path, capsys, "ci/scripts/a.sh", edits)["lanes"]
    # The fact decides whether the first tripwire claims the file, so the walk shows the tripwire after it too.
    assert [(step["step"], step["then"]) for step in lanes["steps"]] == [
        ("tripwires[8]", "may_go_on"),
        ("tripwires[9]", "decides"),
    ]
    assert any("workflows fact lists" in note for note in lanes["steps"][0]["unknown"])


def test_a_path_rule_decides_after_the_rules_that_go_on(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    lanes = explained(tmp_path, capsys, "shared/core.py")["lanes"]
    assert [(step["step"], step["id"], step["then"]) for step in lanes["steps"]] == [
        ("paths[1]", "registry", "may_go_on"),
        ("paths[2]", "queue-links", "goes_on"),
        ("paths[3]", "shared", "decides"),
    ]
    step = deciding_step({"lanes": lanes})
    assert (step["kind"], step["pattern"], step["refs"]) == ("claim", "shared/**", ["domain:back-all"])
    # The registry rule claims only the files its fact lists, which a reader has to know to see why it did not decide.
    assert any("extra_files fact lists" in note for note in lanes["steps"][0]["unknown"])


def test_a_domain_is_spelled_out_less_its_exclusions(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    step = deciding_step(explained(tmp_path, capsys, "ci/web.yml"))
    assert step["refs"] == ["domain:web-only"]
    # web-only is front less queue, and front is front-all, every service and queue.
    assert step["lanes"] == ["web", "front:*", "svc:*"]
    assert "svc:* is one lane per name in the services fact" in step["unknown"]


def test_a_family_wildcard_exclusion_removes_its_members(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    some = '{ lanes = ["svc:api", "svc:reserved", "core"], exclude = ["svc:*"] }'
    edits = [
        ('targets = ["core",', 'targets = ["svc:reserved", "core",'),
        (WEB_LOCK_TRIPWIRE, '{ paths = ["web.lock"], lanes = ["domain:some"] },'),
        (LAST_DOMAIN, LAST_DOMAIN + f"\nsome = {some}"),
    ]
    step = deciding_step(explained(tmp_path, capsys, "web.lock", edits))
    # LaneEngine spells svc:* out to every service before it subtracts, so svc:api goes too. The target svc:reserved
    # only shares the prefix, so it goes only while the services fact happens to name reserved.
    assert step["lanes"] == ["svc:reserved", "core"]
    assert "domain:some leaves out svc:reserved only while the services fact names reserved" in step["unknown"]


def test_a_narrow_domain_of_fixed_targets_decides_while_its_evidence_is_unknown(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Unknown narrowing evidence keeps the domain's lanes, so the claim resolves and never hands the file on.
    narrowed = '{ kind = "narrow", lanes = ["core", "web"], narrowable = ["web"], evidence = "reached" }'
    edits = [
        (
            SHARED_RULE,
            SHARED_RULE
            + '\n  { id = "locks", paths = ["locks/**"], lanes = ["domain:narrowed"], unavailable = "next" },',
        ),
        (LAST_DOMAIN, LAST_DOMAIN + f"\nnarrowed = {narrowed}"),
    ]
    lanes = explained(tmp_path, capsys, "locks/a.txt", edits)["lanes"]
    step = deciding_step({"lanes": lanes})
    assert (step["id"], step["lanes"]) == ("locks", ["core", "web"])
    assert not any("cannot name" in note for note in step["unknown"])
    assert lanes["widens"] is None


def test_a_shared_domain_is_spelled_out_once(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Each domain names its two predecessors, so spelling every reference out again would take about 200,000 expansions.
    chain = ['d0 = { lanes = ["core"] }', 'd1 = { lanes = ["domain:d0", "web"] }']
    chain += [f'd{index} = {{ lanes = ["domain:d{index - 1}", "domain:d{index - 2}"] }}' for index in range(2, 25)]
    edits = [
        (WEB_LOCK_TRIPWIRE, '{ paths = ["web.lock"], lanes = ["domain:d24"] },'),
        (LAST_DOMAIN, "\n".join([LAST_DOMAIN, *chain])),
    ]
    expanded: list[str] = []
    spell = LaneRefs._domain_lanes

    def counting(refs: LaneRefs, domain: Any, name: str) -> list[str]:
        expanded.append(name)
        return spell(refs, domain, name)

    monkeypatch.setattr(LaneRefs, "_domain_lanes", counting)
    step = deciding_step(explained(tmp_path, capsys, "web.lock", edits))
    assert step["lanes"] == ["core", "web"]
    assert len(expanded) == 25


def test_a_domain_cut_short_by_the_crate_closure_is_spelled_out_again(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Spelling a out reaches the closure, whose binding lanes reach b and through it a again, which stays a ref. That
    # partial b must not stand in for b once a is spelled out.
    edits = [
        (WEB_LOCK_TRIPWIRE, '{ paths = ["web.lock"], lanes = ["domain:a", "domain:b"] },'),
        (LAST_DOMAIN, LAST_DOMAIN + '\na = { lanes = ["core", "domain:lock"] }\nb = { lanes = ["domain:a", "web"] }'),
        ('binding_lanes = ["domain:queue"]', 'binding_lanes = ["domain:b"]'),
    ]
    step = deciding_step(explained(tmp_path, capsys, "web.lock", edits))
    assert step["lanes"] == ["core", "domain:lock", "web"]


def test_a_detached_unit_claims_only_its_own_backend_lane(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # LaneEngine checks for a detached unit before it reads a unit the graph leaves out as one with unknown importers.
    step = deciding_step(explained(tmp_path, capsys, "apps/beta/server/a.py"))
    assert (
        "a unit the graph fact leaves out, and that no unit there imports, is detached while the ignores fact lists "
        "apps/beta: its backend file claims back:beta alone"
    ) in step["unknown"]


def test_a_unit_path_that_no_unit_holds_widens(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # The unit comes from the directories [units] glob finds, not from the path, as LaneEngine reads it.
    step = deciding_step(explained(tmp_path, capsys, "apps/epsilon/server/a.py"))
    assert (step["id"], step["lanes"]) == ("units", [])
    assert step["unknown"] == ["no unit that [units] finds holds the path, so it widens the change"]


def test_an_excluded_markdown_file_falls_to_the_unit_rule(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # The prose rule's `!apps/**/guides/**` removes the file, so the walk passes it by.
    step = deciding_step(explained(tmp_path, capsys, "apps/alpha/guides/a.md"))
    assert (step["id"], step["kind"], step["lanes"]) == ("units", "unit", ["back:alpha", "front:alpha"])


def test_a_path_no_rule_decides_widens(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, out = explain(tmp_path, capsys, ["stray.txt"])
    assert code == 0
    assert "- a file that no matching rule claims widens the change to every lane\n" in out
    assert "- not admitted, so alone it starts nothing; matches no rule\n" in out
    assert "- `review`: runs nothing\n" in out


@pytest.mark.parametrize("steps", [False, True], ids=["deciding-step", "every-step"])
def test_text_shows_the_deciding_step_unless_asked_for_every_step(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], steps: bool
) -> None:
    code, out = explain(tmp_path, capsys, ["shared/core.py"], ["--steps"] if steps else [])
    assert code == 0
    lanes = out[out.index("**Lanes**\n") : out.index("**Tests**\n")]
    headlines = [line for line in lanes.splitlines() if line.startswith("- ")]
    if steps:
        assert headlines == [
            "- `paths[1]` (`registry`): kind `claim`, matches `**`, may go on",
            "- `paths[2]` (`queue-links`): kind `linked`, matches `**`, goes on",
            "- `paths[3]` (`shared`): kind `claim`, matches `shared/**`, decides",
        ]
    else:
        assert headlines == [
            "- after 2 rules that go on: `paths[1]` `registry`, `paths[2]` `queue-links` (`--steps` prints them)",
            "- `paths[3]` (`shared`): kind `claim`, matches `shared/**`, decides",
        ]
    # In backticks, `*` renders as written rather than as emphasis.
    assert "  - lanes: `domain:back-all` = `core`, `back:*`\n" in lanes


def test_an_add_rule_that_widens_on_an_unknown_fact_shows_by_default(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # An add rule goes on after it claims, but a lane it cannot name widens the change before a later rule decides.
    edits = [
        (SHARED_RULE, '{ id = "tally", kind = "add", paths = ["shared/**"], lanes = ["svc:api"] },\n  ' + SHARED_RULE)
    ]
    code, out = explain(tmp_path, capsys, ["shared/core.py"], edits=edits)
    assert code == 0
    lanes = out[out.index("**Lanes**\n") : out.index("**Tests**\n")]
    headlines = [line for line in lanes.splitlines() if line.startswith("- ")]
    assert headlines == [
        "- after 2 rules that go on: `paths[1]` `registry`, `paths[2]` `queue-links` (`--steps` prints them)",
        "- `paths[3]` (`tally`): kind `add`, matches `shared/**`, may widen",
        "- `paths[4]` (`shared`): kind `claim`, matches `shared/**`, decides",
    ]
    assert "  - a lane it cannot name widens the change\n" in lanes


def test_a_crate_rule_that_widens_without_the_crate_inventory_shows_by_default(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # The crate rule decides for a file in a crate and widens while the crates fact is unknown, so it is no step to hide.
    code, out = explain(tmp_path, capsys, ["crates/core/src/a.rs"])
    assert code == 0
    lanes = out[out.index("**Lanes**\n") : out.index("**Tests**\n")]
    headlines = [line for line in lanes.splitlines() if line.startswith("- ")]
    assert headlines == [
        "- after 2 rules that go on: `paths[1]` `registry`, `paths[2]` `queue-links` (`--steps` prints them)",
        "- `paths[8]` (`crates`): kind `crate`, matches `crates/**`, may widen",
        "- `paths[10]` (`crates-unplaced`): kind `claim`, matches `crates/**`, decides",
    ]
    assert "an unknown `crates` fact widens the change" in lanes


def test_a_crate_rule_names_the_binding_lanes_of_each_kind(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    edits = [('binding_lanes = ["domain:queue"]', 'binding_lanes = { node = ["q:a"], python = ["domain:queue"] }')]
    code, out = explain(tmp_path, capsys, ["crates/core/src/a.rs"], ["--steps"], edits)
    assert code == 0
    assert (
        "plus, for each binding crate among them, the lanes of each kind it binds (`node`: `q:a`; `python`: `q:a`, "
        "`q:b`), or `q:a`, `q:b` when it names no kind or a kind not listed;"
    ) in out


def test_a_trees_domain_and_a_crate_rule_name_the_consumers_they_read(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    edits = [
        ('root = "schemas"', 'root = "schemas"\nconsumers = "schema_consumers"'),
        ('binding_lanes = ["domain:queue"]', 'consumers = "installs"'),
        (
            'graph = { file = "graph.json", kind = "watched" }',
            'graph = { file = "graph.json", kind = "watched" }\n'
            'schema_consumers = { file = "schema-consumers.json", kind = "consumers" }\n'
            'installs = { file = "installs.json", kind = "consumers" }',
        ),
    ]
    code, out = explain(tmp_path, capsys, ["schemas/events/a.proto", "crates/core/src/a.rs"], ["--steps"], edits)
    assert code == 0
    assert "plus what a change to each file the `schema_consumers` fact lists for a path in the tree claims" in out
    assert "plus what a change to each file the `installs` fact lists for a crate among them claims" in out


def test_a_run_all_path_runs_every_target(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    tests = explained(tmp_path, capsys, "build.lock")["tests"]
    assert tests["matched_rules"] == ["run_all"]
    assert tests["obligations"] == [{"kind": "run_all", "targets": "all"}]
    review = [stage for stage in tests["stages"] if stage["stage"] == "review"]
    assert review == [
        {
            "stage": "review",
            "full_pass": False,
            "passed": False,
            "outcomes": [{"outcome": "run", "later": [], "rows": [], "targets": "all"}],
        }
    ]


def test_a_unit_path_says_which_row_defers_what(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, out = explain(tmp_path, capsys, ["apps/alpha/api.py"])
    assert code == 0
    assert out.startswith("### `apps/alpha/api.py`\n\n**Lanes**\n\n")
    tests = out[out.index("\n\n**Tests**\n") :]
    assert tests.splitlines() == [
        "",
        "",
        "**Tests**",
        "",
        "- admitted by `[admit] paths`; matches `unit:alpha`",
        "- `changed`: `alpha`",
        "- `dependent`: `beta`",
        "- `selected`: `core`",
        "- `unit_cascade`: `beta`, `core`, `delta`, `gamma`",
        "- `local`: run the selector's subset, the rest later by `local.defer[0]`: `core`",
        "- `local`: defer to `gate` by `local.defer[0]`: `delta`, `gamma`",
        "- `local`: defer to `gate`, `review` by `local.defer[0]`, `local.defer[1]`: `beta`",
        "- `local`: defer to `review` by `local.defer[1]`: `alpha`",
        "- `review`: run: `alpha`",
        "- `review`: run, the rest later by `review.defer[3]`: `beta`",
        "- `review`: run the selector's subset, the rest later by `review.defer[3]`: `core`",
        "- `review`: defer to `gate` by `review.defer[3]`: `delta`, `gamma`",
        "- `gate`: run: every target",
        "- `nightly`: run by `nightly.everything`: every target",
        "- `nightly.everything`: the stage runs every unit and every variant",
        "- `review.defer[3]`: the gate runs every cascade before a change lands, so a review runs the chooser's subset",
    ]


def test_a_model_file_names_what_a_full_pass_changes(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # unless_models stops review.defer[3], so only after a full pass does a stage row defer the model cascade.
    stages = explained(tmp_path, capsys, "apps/alpha/models.py")["tests"]["stages"]
    review = [stage for stage in stages if stage["stage"] == "review"]
    assert [stage["full_pass"] for stage in review] == [False, True]
    assert review[0]["outcomes"] == [{"outcome": "run", "later": [], "rows": [], "targets": "all"}]
    assert {
        "outcome": "deferred",
        "later": ["gate"],
        "rows": ["review.after_full_pass[0]"],
        "targets": ["delta", "gamma"],
    } in review[1]["outcomes"]


def test_a_unit_path_names_what_a_passed_target_changes(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # A review row may defer these kinds only when no earlier stage sends them to the review.
    gate, local = '[[stages]]\nname = "gate"', '[[stages.defer]]\ngroups = ["units"]\nkinds = ["*"]\nlater = "review"'
    kinds = 'groups = ["units"]\nkinds = ["changed", "dependent"]\nlater = "gate"\n\n'
    edits = [(gate, f"[[stages.after_pass]]\n{kinds}{gate}"), (local, f"[[stages.defer]]\n{kinds}{local}")]
    code, out = explain(tmp_path, capsys, ["apps/alpha/api.py"], edits=edits)
    assert code == 0
    assert "- `review` for a target that passed: defer to `gate` by `review.after_pass[0]`: `alpha`" in out


def test_without_evidence_the_answer_widens(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    argv = ["explain", "--root", str(MODEL_REPO), "--config", str(policy(tmp_path)), "apps/gamma/internal.py"]
    assert Cli().run(argv) == 0
    out = capsys.readouterr().out
    assert "- evidence `chooser`, `imports`, `links`: no --evidence-dir given\n" in out
    assert "- `uncertain`: every target\n" in out
    assert "- `review`: run: every target\n" in out


def test_json_shape(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, out = explain(tmp_path, capsys, ["apps/gamma/internal.py", "build.lock"], ["--json"])
    assert code == 0
    explanations = json.loads(out)
    assert [explanation["path"] for explanation in explanations] == ["apps/gamma/internal.py", "build.lock"]
    for explanation in explanations:
        assert set(explanation) == {"path", "lanes", "tests"}
        assert set(explanation["lanes"]) == {"alias", "steps", "widens"}
        for step in explanation["lanes"]["steps"]:
            assert set(step) == {"step", "id", "pattern", "kind", "refs", "lanes", "then", "unknown"}
        tests = explanation["tests"]
        keys = {"starts", "admitted_by", "matched_rules", "independent_unit", "evidence", "diagnostics"}
        keys |= {"obligations", "stages", "rows"}
        assert set(tests) == keys
        for stage in tests["stages"]:
            for outcome in stage["outcomes"]:
                assert set(outcome) == {"outcome", "later", "rows", "targets"}
    gamma = explanations[0]["tests"]
    assert gamma["obligations"] == [{"kind": "changed", "targets": ["gamma"]}]
    assert gamma["rows"]["nightly.everything"] == {"why": "the stage runs every unit and every variant"}


def test_without_a_lanes_table_the_lanes_are_null(capsys: pytest.CaptureFixture[str]) -> None:
    argv = ["explain", "--root", str(MODEL_REPO), "--json", "shared/core.py"]
    assert Cli().run(argv) == 0
    [explanation] = json.loads(capsys.readouterr().out)
    assert explanation["lanes"] is None
    assert explanation["tests"]["matched_rules"] == ["shared"]


@pytest.mark.parametrize("path", ["../x", "/a", "./a", "a//b", "a\x7fb"])
def test_a_path_it_would_misread_exits_like_a_bad_input(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], path: str
) -> None:
    code, out = explain(tmp_path, capsys, [path])
    assert code == EXIT_NO_PLAN
    assert out == ""


def test_a_bad_policy_exits_like_check(tmp_path: Path) -> None:
    bad = tmp_path / "postmono.toml"
    bad.write_text("[admit]\npaths = 3\n")
    assert Cli().run(["check", "--config", str(bad)]) == EXIT_NO_PLAN
    assert Cli().run(["explain", "--root", str(MODEL_REPO), "--config", str(bad), "a"]) == EXIT_NO_PLAN


def test_markdown_bounds_every_list_of_names_and_json_keeps_them_all(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Twelve units and no evidence: a shared change without a graph widens every unit, and the suite stays out of it.
    root = tmp_path / "repo"
    units = [f"u{index:02}" for index in range(12)]
    for unit in units:
        (root / "apps" / unit).mkdir(parents=True)
    argv = ["explain", "--root", str(root), "--config", str(MODEL_REPO / "postmono.toml"), "shared/core.py"]
    assert Cli().run(argv) == 0
    out = capsys.readouterr().out
    shown = ", ".join(f"`{unit}`" for unit in units[:8])
    assert f"- widened by `shared_without_graph` (`imports`): adds `uncertain` for {shown} and 4 more\n" in out
    assert f"- `local`: defer to `review` by `local.defer[1]`: {shown} and 4 more\n" in out
    assert Cli().run([*argv[:-1], "--json", "shared/core.py"]) == 0
    [explanation] = json.loads(capsys.readouterr().out)
    [record] = [record for record in explanation["tests"]["diagnostics"] if record["code"] == "shared_without_graph"]
    assert record["targets"] == units


def test_a_plan_explains_its_tests_and_leaves_the_lanes_to_the_main_policy(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    edits = [(NIGHTLY, NIGHTLY + VENDOR_PLAN)]
    code, out = explain(tmp_path, capsys, ["apps/gamma/api.py"], ["--plan", "vendors"], edits)
    assert code == 0
    assert "- plan `vendors` holds no lanes: run without `--plan` to see them" in out
    assert "- `[units] independent`: no other unit imports `gamma`" in out
    assert "- `review`: run: `gamma`" in out
    [explanation] = json.loads(
        explain(tmp_path, capsys, ["apps/gamma/api.py"], ["--plan", "vendors", "--json"], edits)[1]
    )
    assert explanation["lanes"] is None
    assert explanation["tests"]["independent_unit"] == "gamma"
    assert explained(tmp_path, capsys, "apps/gamma/api.py", edits)["tests"]["independent_unit"] is None
    # A start-only file of the unit asks for nothing, so no unit runs for it.
    code, out = explain(tmp_path, capsys, ["apps/gamma/notes.md"], ["--plan", "vendors"], edits)
    assert code == 0 and "independent" not in out
