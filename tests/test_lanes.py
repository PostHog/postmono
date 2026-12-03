import json
from pathlib import Path
from typing import Any

import pytest

from postmono.cli import EXIT_NO_PLAN, Cli
from postmono.config import ConfigError
from postmono.lane_facts import LaneFacts
from postmono.lanes import LaneEngine
from postmono.lanes_model import LaneModelReader

LANES_TOML = Path(__file__).parent / "model_monorepo" / "lanes.toml"
UNIVERSE = "universe"
UNKNOWN = "unknown"

UNITS = ["alpha", "beta", "gamma", "delta", "epsilon", "zeta"]
BACK_ALL = {"core", *(f"back:{unit}" for unit in UNITS)}
FRONT_ALL = {"web", *(f"front:{unit}" for unit in UNITS)}
QUEUE = {"q:a", "q:b"}
CRATES = {"crate:events-proto", "crate:users-proto", "crate:core-lib", "crate:core-sub"}
BACK = BACK_ALL | {"extra", "tool:lint"}
FRONT = FRONT_ALL | {"svc:api"} | QUEUE
ALL_TARGETS = BACK | FRONT | {"notes"} | CRATES

# A case names only the facts it changes. Every other file takes this default, and null makes it unknown.
DEFAULT_FACTS: dict[str, tuple[str, Any]] = {
    "units.json": ("units", {"units": UNITS}),
    "services.json": ("names", {"names": ["api"]}),
    "crates.json": (
        "crates",
        {
            "crates": [
                {"name": "events-proto", "dir": "events/proto", "binding": False},
                {"name": "users-proto", "dir": "users", "binding": False},
                {"name": "core-lib", "dir": "core", "binding": True},
                {"name": "core-sub", "dir": "core/sub", "binding": False},
            ]
        },
    ),
    "queue-map.json": (
        "lane_map",
        {
            "files": {"queue/src/a/x.ts": ["q:a"], "queue/src/a/shared.ts": ["q:a", "q:b"]},
            "packages": {"@m/shared": ["q:b"]},
        },
    ),
    "queue-links.json": ("linked", {"dirs": {"shared/queue-lib": ["@m/shared"]}}),
    "workspaces.json": ("globs", {"units": {"gamma": {"include": ["pkgs/*"], "exclude": ["pkgs/private"]}}}),
    "checks.json": (
        "languages",
        {
            "files": {
                "ci/checks/py.yaml": ["python"],
                "ci/checks/both.yaml": ["python", "ts"],
                "ci/checks/odd.yaml": ["yaml"],
            }
        },
    ),
    "extra-files.json": ("files", {"files": ["shared/registry.json"]}),
    "ignores.json": ("files", {"files": ["apps/epsilon"]}),
    "graph.json": (
        "graph",
        {
            "imports": {"alpha": ["delta"], "beta": ["alpha", "gamma"], "gamma": [], "delta": []},
            "watched": {"isolated": ["gamma"], "files": {"gamma": ["apps/gamma/server/api.py"]}},
        },
    ),
}
WITHOUT_GAMMA = {"units.json": ("units", {"units": [unit for unit in UNITS if unit != "gamma"]})}


def write_facts(directory: Path, overrides: dict[str, Any]) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    for file, entry in {**DEFAULT_FACTS, **overrides}.items():
        if entry is None:
            continue
        kind, data = entry
        envelope = {"format": 1, "kind": kind, "head": None, "base": None, "complete": True, "data": data}
        (directory / file).write_text(json.dumps(envelope))


def answer(tmp_path: Path, files: list[str], deleted: list[str], overrides: dict[str, Any]) -> Any:
    model = LaneModelReader(LANES_TOML).read()
    write_facts(tmp_path, overrides)
    engine = LaneEngine(model, LaneFacts(model, tmp_path, None, None))
    result = engine.answer(files, frozenset(deleted))
    if result.targets is not None:
        return set(result.targets)
    return UNIVERSE if engine.universe() is not None else UNKNOWN


CASES: list[tuple[str, list[str], list[str], dict[str, Any], Any]] = [
    ("universal-tripwire", ["ci/policy.toml"], [], {}, UNIVERSE),
    ("widening-without-universe-is-unknown", ["ci/policy.toml"], [], {"crates.json": None}, UNKNOWN),
    ("unclaimed-file-widens", ["stray.txt", "web/a.js"], [], {}, UNIVERSE),
    ("alias-reaches-canonical-tripwire", ["mirror/back.yml"], [], {}, BACK),
    ("passed-markdown-is-inert", ["ci/notes.md"], [], {}, {"notes"}),
    ("inert-beside-code-adds-nothing", ["README.md", "web/a.js"], [], {}, FRONT_ALL),
    ("domain-list-is-a-union", ["ci/full.yml"], [], {}, BACK | FRONT),
    ("exclude-removes-a-domain", ["ci/web.yml"], [], {}, FRONT - QUEUE),
    ("universe-domain-is-enumerated", ["ci/stack.yml"], [], {}, ALL_TARGETS - {"extra"}),
    ("universe-domain-without-universe", ["ci/stack.yml"], [], {"services.json": None}, UNKNOWN),
    ("language-holds-to-one-domain", ["ci/checks/py.yaml"], [], {}, BACK),
    ("two-language-domains-widen", ["ci/checks/both.yaml"], [], {}, UNIVERSE),
    ("unmapped-language-widens", ["ci/checks/odd.yaml"], [], {}, UNIVERSE),
    ("undeclared-rule-file-widens", ["ci/checks/new.yaml"], [], {}, UNIVERSE),
    ("narrow-without-evidence-keeps-all", ["web.lock"], [], {}, FRONT),
    (
        "narrow-drops-unreached-lanes",
        ["web.lock"],
        [],
        {"reached.json": ("reached", {"lanes": ["q:b"]})},
        FRONT - {"q:a"},
    ),
    ("family-wildcard-needs-its-inventory", ["web.lock"], [], {"services.json": None}, UNKNOWN),
    ("closure-without-answer-claims-every-crate", ["crates.lock"], [], {}, CRATES | QUEUE),
    (
        "closure-takes-the-answer",
        ["crates.lock"],
        [],
        {"affected.json": ("crates_affected", {"crates": ["users-proto"]})},
        {"crate:users-proto"},
    ),
    (
        "closure-answer-naming-an-unknown-crate-is-unknown",
        ["crates.lock"],
        [],
        {"affected.json": ("crates_affected", {"crates": ["users-proto", "gone"]})},
        CRATES | QUEUE,
    ),
    (
        "tree-claims-its-crate-and-domains",
        ["schemas/events/a.proto"],
        [],
        {"affected.json": ("crates_affected", {"crates": ["events-proto"]})},
        {"crate:events-proto"} | QUEUE,
    ),
    (
        "file-at-tree-root-claims-every-tree",
        ["schemas/buf.yaml"],
        [],
        {"affected.json": ("crates_affected", {"crates": ["events-proto", "users-proto"]})},
        {"crate:events-proto", "crate:users-proto"} | QUEUE,
    ),
    ("undeclared-tree-widens", ["schemas/orders/a.proto"], [], {}, UNIVERSE),
    ("family-member-claims-while-it-exists", ["ci/gamma.yml"], [], {}, {"back:gamma", "front:gamma"}),
    ("missing-family-member-widens", ["ci/gamma.yml"], [], WITHOUT_GAMMA, UNIVERSE),
    ("segment-lane-takes-the-directory", ["svc/api/main.go"], [], {}, {"svc:api"}),
    ("segment-lane-is-not-checked-against-the-inventory", ["svc/new/main.go"], [], {}, {"svc:new"}),
    ("unavailable-next-hands-to-next-rule", ["web/agent/a.js"], [], WITHOUT_GAMMA, FRONT_ALL - {"front:gamma"}),
    ("unavailable-next-claims-while-available", ["web/agent/a.js"], [], {}, {"back:gamma", "front:gamma"}),
    ("evidence-rule-claims-its-files", ["shared/registry.json"], [], {}, {"extra"}),
    ("if-target-skips-without-the-target", ["shared/registry.json"], [], WITHOUT_GAMMA, BACK_ALL - {"back:gamma"}),
    ("linked-package-adds-its-importers", ["shared/queue-lib/a.ts"], [], {}, BACK_ALL | {"q:b"}),
    (
        "linked-without-evidence-uses-fallback",
        ["shared/queue-lib/a.ts"],
        [],
        {"queue-links.json": None},
        BACK_ALL | QUEUE,
    ),
    ("partition-file-claims-its-importers", ["queue/src/a/shared.ts"], [], {}, QUEUE),
    ("partition-file-claims-mapped-lane", ["queue/src/a/x.ts"], [], {}, {"q:a"}),
    ("partition-unmapped-file-claims-owner", ["queue/src/b/y.ts"], [], {}, {"q:b"}),
    ("partition-entry-point-claims-all", ["queue/src/main.ts"], [], {}, QUEUE),
    ("partition-declaration-claims-all", ["queue/src/a/x.d.ts"], [], {}, QUEUE),
    ("partition-deleted-file-claims-all", ["queue/src/a/x.ts"], ["queue/src/a/x.ts"], {}, QUEUE),
    ("partition-outside-root-claims-all", ["queue/tests/x.ts"], [], {}, QUEUE),
    ("partition-without-map-claims-all", ["queue/src/a/x.ts"], [], {"queue-map.json": None}, QUEUE),
    (
        "crate-takes-the-longest-directory",
        ["crates/core/sub/lib.rs"],
        [],
        {"affected.json": ("crates_affected", {"crates": ["core-sub"]})},
        {"crate:core-sub"},
    ),
    (
        "answer-omitting-a-seed-claims-every-crate",
        ["crates/core/sub/lib.rs"],
        [],
        {"affected.json": ("crates_affected", {"crates": ["users-proto"]})},
        CRATES | QUEUE,
    ),
    ("crate-file-without-inventory-is-unknown", ["crates/users/lib.rs"], [], {"crates.json": None}, UNKNOWN),
    ("file-in-no-crate-goes-on", ["crates/Cargo.toml"], [], {}, CRATES | QUEUE),
    ("unplaced-crate-directory-widens", ["crates/stray/a.rs"], [], {}, UNIVERSE),
    ("unit-frontend-claims-its-frontend-lane", ["apps/alpha/client/a.ts"], [], {}, {"front:alpha"}),
    ("unit-backend-cascades-one-hop", ["apps/delta/server/a.py"], [], {}, {"back:delta", "back:alpha"}),
    ("unit-other-file-claims-both", ["apps/alpha/data.bin"], [], {}, {"front:alpha", "back:alpha", "back:beta"}),
    ("isolated-internal-file-keeps-own-lane", ["apps/gamma/server/internal.py"], [], {}, {"back:gamma", "extra"}),
    ("isolated-watched-file-cascades", ["apps/gamma/server/api.py"], [], {}, {"back:gamma", "back:beta", "extra"}),
    (
        "contract-declaration-cascades-for-isolated-unit",
        ["apps/gamma/build.json"],
        [],
        {},
        {"front:gamma", "back:gamma", "back:beta", "extra"},
    ),
    (
        "isolated-unit-without-watched-set-cascades",
        ["apps/gamma/server/internal.py"],
        [],
        {"graph.json": ("graph", {"imports": {"beta": ["gamma"]}, "watched": {"isolated": ["gamma"], "files": {}}})},
        {"back:gamma", "back:beta", "extra"},
    ),
    ("detached-unit-keeps-own-lane", ["apps/epsilon/server/a.py"], [], {}, {"back:epsilon"}),
    ("unmapped-unit-claims-all-backend", ["apps/zeta/server/a.py"], [], {}, BACK_ALL),
    ("deleted-backend-file-claims-all-backend", ["apps/alpha/server/a.py"], ["apps/alpha/server/a.py"], {}, BACK_ALL),
    ("unknown-graph-claims-all-backend", ["apps/alpha/server/a.py"], [], {"graph.json": None}, BACK_ALL),
    (
        "seeded-cascade-without-imports-claims-all-backend",
        ["apps/gamma/server/api.py"],
        [],
        {"graph.json": ("graph", {"imports": None, "watched": {"isolated": ["gamma"], "files": {}}})},
        BACK_ALL | {"extra"},
    ),
    ("unknown-unit-widens", ["apps/omega/a.py"], [], {}, UNIVERSE),
    ("workspace-file-claims-frontend-only", ["apps/gamma/pkgs/ui/logo.svg"], [], {}, {"front:gamma"}),
    (
        "excluded-workspace-package-keeps-backend",
        ["apps/gamma/pkgs/private/logo.svg"],
        [],
        {},
        {"front:gamma", "back:gamma", "extra"},
    ),
    ("workspace-own-file-claims-frontend-only", ["apps/gamma/workspace.yaml"], [], {}, {"front:gamma"}),
    ("unit-markdown-claims-backend-only", ["apps/alpha/guides/a.md"], [], {}, {"back:alpha", "back:beta"}),
    ("file-claiming-nothing-widens", ["apps/gamma/pkgs/ui/guides/a.md"], [], {}, UNIVERSE),
]


@pytest.mark.parametrize(
    ("files", "deleted", "overrides", "expected"), [case[1:] for case in CASES], ids=[case[0] for case in CASES]
)
def test_lanes_claim(
    tmp_path: Path, files: list[str], deleted: list[str], overrides: dict[str, Any], expected: Any
) -> None:
    assert answer(tmp_path, files, deleted, overrides) == expected


def run_lanes(
    tmp_path: Path, files: list[str], overrides: dict[str, Any], extra: list[str] | None = None
) -> tuple[int, Path]:
    facts = tmp_path / "facts"
    write_facts(facts, overrides)
    changed = tmp_path / "changed.txt"
    changed.write_text("".join(f"{file}\n" for file in files))
    out = tmp_path / "lanes.json"
    argv = ["lanes", "--root", str(tmp_path), "--config", str(LANES_TOML), "--files", str(changed)]
    argv += ["--evidence-dir", str(facts), "--out", str(out), *(extra or [])]
    return Cli().run(argv), out


def test_lanes_json_names_unknown_and_the_evidence_it_missed(tmp_path: Path) -> None:
    # data.bin is absent from the tree, but only a deleted backend file skips the graph.
    files = ["apps/alpha/data.bin", "crates/stray/a.rs"]
    code, out = run_lanes(tmp_path, files, {"graph.json": None, "crates.json": None})
    assert code == 0
    report = json.loads(out.read_text())
    assert report["status"] == "unknown"
    assert report["targets"] is None
    assert report["evidence_missing"] == ["crates", "graph"]


def test_lanes_json_writes_per_file_claims_and_reads_deletions_from_the_tree(tmp_path: Path) -> None:
    (tmp_path / "queue" / "src" / "a").mkdir(parents=True)
    (tmp_path / "queue" / "src" / "a" / "shared.ts").write_text("")
    code, out = run_lanes(tmp_path, ["queue/src/a/shared.ts", "queue/src/a/x.ts"], {}, ["--per-file"])
    assert code == 0
    report = json.loads(out.read_text())
    assert report["status"] == "enumerated"
    # x.ts is absent from the tree, so it reads as deleted and claims every queue lane.
    assert report["files"] == [
        {"file": "queue/src/a/shared.ts", "claim": ["q:a", "q:b"]},
        {"file": "queue/src/a/x.ts", "claim": ["q:a", "q:b"]},
    ]


def test_stale_head_stamp_reads_as_unknown(tmp_path: Path) -> None:
    facts = tmp_path / "facts"
    write_facts(facts, {})
    envelope = json.loads((facts / "queue-map.json").read_text())
    (facts / "queue-map.json").write_text(json.dumps({**envelope, "head": "old"}))
    model = LaneModelReader(LANES_TOML).read()
    engine = LaneEngine(model, LaneFacts(model, facts, "new", None))
    assert engine.answer(["queue/src/a/x.ts"], frozenset()).targets == ("q:a", "q:b")


@pytest.mark.parametrize(
    ("files", "overrides"),
    [([], {}), (["web/a.js"], {"units.json": None}), (["web/a.js"], {"units.json": ("units", {"units": "alpha"})})],
    ids=["no-changed-file", "units-missing", "units-mistyped"],
)
def test_lanes_writes_nothing_without_files_or_units(
    tmp_path: Path, files: list[str], overrides: dict[str, Any]
) -> None:
    code, out = run_lanes(tmp_path, files, overrides)
    assert code == EXIT_NO_PLAN
    assert not out.exists()


@pytest.mark.parametrize(
    ("old", "new", "message"),
    [
        ('lanes = ["domain:back-all"] }', 'lanes = ["domain:nowhere"] }', "undefined domain"),
        ('lanes = ["domain:back-all"] }', 'lanes = ["undeclared"] }', "undefined target"),
        ('queue = { lanes = ["q:a", "q:b"] }', 'queue = { lanes = ["q:a", "domain:web-only"] }', "cycle"),
        ('from = "extra_files"', 'from = "nothing"', "does not define"),
        ('{ id = "prose", kind', '{ id = "prose", knd = "inert", kind', "unknown keys knd"),
        ('"!apps/**/guides/**"', '"!../apps/**/guides/**"', "no relative path inside the repo"),
        ('root = "apps"', 'root = "/apps"', "no relative path inside the repo"),
        ('"mirror/" = "ci/"', '"mirror/" = "../ci/"', "no directory prefix inside the repo"),
    ],
    ids=[
        "undefined-domain",
        "undefined-target",
        "domain-cycle",
        "undefined-evidence",
        "unknown-key",
        "glob-outside-repo",
        "root-outside-repo",
        "alias-outside-repo",
    ],
)
def test_model_refuses_names_it_cannot_resolve(tmp_path: Path, old: str, new: str, message: str) -> None:
    text = LANES_TOML.read_text()
    assert old in text
    config = tmp_path / "lanes.toml"
    config.write_text(text.replace(old, new, 1))
    with pytest.raises(ConfigError, match=message):
        LaneModelReader(config).read()
