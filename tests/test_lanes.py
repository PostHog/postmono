import json
import tomllib
from importlib import metadata
from pathlib import Path
from typing import Any

import pytest

from postmono.cli import EXIT_NO_PLAN, Cli, LanesReport
from postmono.config import ConfigError
from postmono.inputs import Inventory
from postmono.lane_facts import LaneFacts
from postmono.lanes import LaneEngine
from postmono.lanes_model import LaneModel, LaneModelReader
from tests.helpers import git

MODEL_REPO = Path(__file__).parent / "model_monorepo"
LANES_TOML = MODEL_REPO / "lanes.toml"
# The model policy in one file, as a repo that uses both commands keeps it: the lanes read its [units] glob.
POLICY = (MODEL_REPO / "postmono.toml").read_text() + "\n" + LANES_TOML.read_text()
UNIVERSE = "universe"
UNKNOWN = "unknown"

# The units of every case, each a directory under apps/ that [units] glob finds.
UNITS = ["alpha", "beta", "gamma", "delta", "epsilon", "zeta"]
BACK_ALL = {"core", *(f"back:{unit}" for unit in UNITS)}
FRONT_ALL = {"web", *(f"front:{unit}" for unit in UNITS)}
QUEUE = {"q:a", "q:b"}
CRATES = {"crate:events-proto", "crate:users-proto", "crate:core-lib", "crate:core-sub"}
BACK = BACK_ALL | {"extra", "tool:lint"}
FRONT = FRONT_ALL | {"svc:api"} | QUEUE
ALL_TARGETS = BACK | FRONT | {"notes"} | CRATES


def watched_fact(graph: Any, isolated: dict[str, list[str]], **change: Any) -> tuple[str, dict[str, Any]]:
    """Hoglint's format 2 answer: every unit in the graph is a group, and each key of `isolated` passes the level with
    that closure."""
    units = sorted({*(graph if isinstance(graph, dict) else {}), *isolated})
    groups = {unit: {"claimed": None, "passes": unit in isolated, "closure": isolated.get(unit, [])} for unit in units}
    answer = {"format": 2, "head": "0" * 40, "dirty": False, "complete": True, "problems": [], "groups": groups}
    return "watched", {**answer, "graph": graph, **change}


# A case names only the facts it changes. Every other file takes this default, and null makes it unknown. The key
# UNITS_KEY is no fact: it lists the units, when a case has other units than UNITS.
UNITS_KEY = "units"
# IDS_KEY is no fact either: it is the policy's `[units] ids`, when a case gives a unit directory another id.
IDS_KEY = "ids"
DEFAULT_FACTS: dict[str, tuple[str, Any]] = {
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
    "graph.json": watched_fact(
        {"alpha": ["delta"], "beta": ["alpha", "gamma"], "gamma": [], "delta": []},
        {"gamma": ["apps/gamma/server/api.py"]},
    ),
}
WITHOUT_GAMMA = {UNITS_KEY: [unit for unit in UNITS if unit != "gamma"]}


def queue_map(files: dict[str, list[str]], packages: dict[str, list[str]] | None = None) -> dict[str, Any]:
    return {"queue-map.json": ("lane_map", {"files": files, "packages": packages or {"@m/shared": ["q:b"]}})}


def write_facts(directory: Path, overrides: dict[str, Any], head: str | None = None, base: str | None = None) -> None:
    """Writes every fact. `head` stamps each envelope, and `base` stamps the facts that describe one diff."""
    directory.mkdir(parents=True, exist_ok=True)
    for file, entry in {**DEFAULT_FACTS, **overrides}.items():
        if entry is None or file in (UNITS_KEY, IDS_KEY):
            continue
        kind, data = entry
        diff_base = base if kind in ("reached", "crates_affected") else None
        envelope = {"format": 1, "kind": kind, "head": head, "base": diff_base, "complete": True, "data": data}
        (directory / file).write_text(json.dumps(data if kind == "watched" else envelope))


def policy_file(directory: Path, text: str = POLICY) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "postmono.toml"
    path.write_text(text)
    return path


def lane_model(directory: Path, text: str = POLICY) -> LaneModel:
    return LaneModelReader(policy_file(directory, text)).read()


def test_the_lanes_table_records_its_repo_paths_and_not_the_paths_inside_a_unit(tmp_path: Path) -> None:
    labels = dict(lane_model(tmp_path).path_globs)
    assert labels["[lanes.aliases] 'mirror/'"] == ("mirror/", "ci/")
    assert labels["[lanes.crates] root"] == ("crates",)
    assert labels["[lanes] paths[2] fallback_paths"] == ("shared/queue-*/**",)
    assert labels["[lanes.units] backend"] == ("apps/*/server/**", "apps/**/*.py")
    assert not any("workspace_own_files" in label or "contract" in label for label in labels)


def inventory(overrides: dict[str, Any], ids: dict[str, str]) -> Inventory:
    units = overrides.get(UNITS_KEY, UNITS)
    return Inventory.discover([f"apps/{unit}" for unit in units], None, frozenset(), ids)


def with_ids(text: str, overrides: dict[str, Any]) -> str:
    """The policy with the case's `[units] ids`, written after the unit globs."""
    if IDS_KEY not in overrides:
        return text
    entries = ", ".join(f'"{directory}" = "{unit_id}"' for directory, unit_id in overrides[IDS_KEY].items())
    globs = 'glob = ["apps/*", "libs/*"]'
    return text.replace(globs, f"{globs}\nids = {{ {entries} }}", 1)


def unit_root(root: Path, overrides: dict[str, Any]) -> None:
    """Makes `root` a repository that tracks a file in each unit directory, since lanes list only tracked units."""
    for unit in overrides.get(UNITS_KEY, UNITS):
        (root / "apps" / unit).mkdir(parents=True, exist_ok=True)
        (root / "apps" / unit / "owners.yaml").write_text("")
    git(root, "init", "--quiet")
    git(root, "add", "apps")
    git(root, "commit", "--quiet", "-m", "units")


def answer(tmp_path: Path, files: list[str], deleted: list[str], overrides: dict[str, Any], text: str = POLICY) -> Any:
    model = lane_model(tmp_path / "policy", with_ids(text, overrides))
    write_facts(tmp_path, overrides)
    engine = LaneEngine(model, LaneFacts(model, tmp_path, None, None), inventory(overrides, model.unit_ids))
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
    (
        "narrow-reads-a-reached-lane-the-model-lacks-as-unknown",
        ["web.lock"],
        [],
        {"reached.json": ("reached", {"lanes": ["q:typo"]})},
        FRONT,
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
    ("segment-lane-outside-the-inventory-widens", ["svc/new/main.go"], [], {}, UNIVERSE),
    ("unavailable-next-hands-to-next-rule", ["web/agent/a.js"], [], WITHOUT_GAMMA, FRONT_ALL - {"front:gamma"}),
    ("unavailable-next-claims-while-available", ["web/agent/a.js"], [], {}, {"back:gamma", "front:gamma"}),
    ("evidence-rule-claims-its-files", ["shared/registry.json"], [], {}, {"extra"}),
    (
        "evidence-rule-without-its-fact-claims-and-goes-on",
        ["shared/registry.json"],
        [],
        {"extra-files.json": None},
        BACK_ALL | {"extra"},
    ),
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
        "partition-map-with-an-empty-lane-set-is-unknown",
        ["queue/src/a/x.ts", "queue/src/b/y.ts"],
        [],
        queue_map({"queue/src/a/x.ts": []}),
        QUEUE,
    ),
    (
        "partition-map-naming-a-stray-lane-is-unknown",
        ["queue/src/a/x.ts"],
        [],
        queue_map({"queue/src/a/x.ts": ["q:z"]}),
        QUEUE,
    ),
    (
        "partition-map-without-the-owner-is-unknown",
        ["queue/src/a/x.ts"],
        [],
        queue_map({"queue/src/a/x.ts": ["q:b"]}),
        QUEUE,
    ),
    (
        "partition-package-with-an-empty-lane-set-is-unknown",
        ["shared/queue-lib/a.ts"],
        [],
        queue_map({}, {"@m/shared": []}),
        BACK_ALL | QUEUE,
    ),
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
    (
        "unit-backend-cascades-to-importers-of-importers",
        ["apps/delta/server/a.py"],
        [],
        {},
        {"back:delta", "back:alpha", "back:beta"},
    ),
    (
        "importer-outside-the-units-claims-all-backend",
        ["apps/delta/server/a.py"],
        [],
        {"graph.json": watched_fact({"alpha": ["delta"], "omega": ["delta"], "delta": []}, {})},
        BACK_ALL,
    ),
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
        "isolated-unit-outside-its-closure-keeps-own-lane",
        ["apps/gamma/server/internal.py"],
        [],
        {},
        {"back:gamma", "extra"},
    ),
    ("isolated-unit-closure-file-cascades", ["apps/gamma/server/api.py"], [], {}, {"back:gamma", "back:beta", "extra"}),
    (
        "incomplete-answer-isolates-nothing-and-keeps-the-graph",
        ["apps/gamma/server/internal.py"],
        [],
        {"graph.json": watched_fact({"beta": ["gamma"], "gamma": []}, {"gamma": []}, complete=False)},
        {"back:gamma", "back:beta", "extra"},
    ),
    (
        "ignored-unit-with-an-importer-is-not-detached",
        ["apps/epsilon/server/a.py"],
        [],
        {"graph.json": watched_fact({"beta": ["epsilon"]}, {})},
        BACK_ALL,
    ),
    (
        "dirty-answer-reads-as-no-graph",
        ["apps/alpha/server/a.py"],
        [],
        {"graph.json": watched_fact({"alpha": []}, {}, dirty=True)},
        BACK_ALL,
    ),
    ("detached-unit-keeps-own-lane", ["apps/epsilon/server/a.py"], [], {}, {"back:epsilon"}),
    ("unmapped-unit-claims-all-backend", ["apps/zeta/server/a.py"], [], {}, BACK_ALL),
    ("unmapped-unit-contract-claims-all-backend", ["apps/zeta/build.json"], [], {}, BACK_ALL | {"front:zeta"}),
    ("deleted-backend-file-claims-all-backend", ["apps/alpha/server/a.py"], ["apps/alpha/server/a.py"], {}, BACK_ALL),
    (
        "deleted-other-unit-file-claims-all-backend",
        ["apps/gamma/config.json"],
        ["apps/gamma/config.json"],
        {},
        BACK_ALL | {"front:gamma", "extra"},
    ),
    ("unknown-graph-claims-all-backend", ["apps/alpha/server/a.py"], [], {"graph.json": None}, BACK_ALL),
    (
        "seeded-cascade-without-imports-claims-all-backend",
        ["apps/gamma/server/api.py"],
        [],
        {"graph.json": watched_fact({"beta": "gamma"}, {"gamma": ["apps/gamma/server/api.py"]})},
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
    (
        "workspace-glob-with-two-wildcards-is-read",
        ["apps/gamma/pkgs/ui/logo.svg"],
        [],
        {"workspaces.json": ("globs", {"units": {"gamma": {"include": ["pkgs/**/*"], "exclude": []}}})},
        {"front:gamma"},
    ),
    (
        "workspace-glob-with-three-wildcards-is-unknown",
        ["apps/gamma/pkgs/ui/logo.svg"],
        [],
        {"workspaces.json": ("globs", {"units": {"gamma": {"include": ["pkgs/*", "x/**/y?/*"], "exclude": []}}})},
        {"front:gamma", "back:gamma", "extra"},
    ),
    ("unit-markdown-claims-backend-only", ["apps/alpha/guides/a.md"], [], {}, {"back:alpha", "back:beta"}),
    ("file-claiming-nothing-widens", ["apps/gamma/pkgs/ui/guides/a.md"], [], {}, UNIVERSE),
    (
        "renamed-unit-claims-under-its-id",
        ["apps/zeta/server/a.py"],
        [],
        {IDS_KEY: {"apps/zeta": "zeta-app"}},
        BACK_ALL - {"back:zeta"} | {"back:zeta-app"},
    ),
    (
        "renamed-unit-reaches-the-importers-the-graph-names-by-its-id",
        ["apps/delta/server/a.py"],
        [],
        {
            IDS_KEY: {"apps/delta": "delta-app"},
            "graph.json": watched_fact(
                {"alpha": ["delta-app"], "beta": ["alpha", "gamma"], "gamma": [], "delta-app": []},
                {"gamma": ["apps/gamma/server/api.py"]},
            ),
        },
        {"back:alpha", "back:beta", "back:delta-app"},
    ),
    (
        "nested-unit-claims-its-own-lanes",
        ["apps/delta/plugin/server/a.py"],
        [],
        {
            UNITS_KEY: [*UNITS, "delta/plugin"],
            "graph.json": watched_fact(
                {"alpha": ["delta"], "beta": ["alpha", "gamma", "plugin"], "gamma": [], "delta": [], "plugin": []},
                {"gamma": ["apps/gamma/server/api.py"]},
            ),
        },
        {"back:beta", "back:plugin"},
    ),
]


@pytest.mark.parametrize(
    ("files", "deleted", "overrides", "expected"), [case[1:] for case in CASES], ids=[case[0] for case in CASES]
)
def test_lanes_claim(
    tmp_path: Path, files: list[str], deleted: list[str], overrides: dict[str, Any], expected: Any
) -> None:
    assert answer(tmp_path, files, deleted, overrides) == expected


BINDING_KINDS_POLICY = POLICY.replace(
    'binding_lanes = ["domain:queue"]', 'binding_lanes = { node = ["q:a"], python = ["q:b"] }', 1
)


def core_lib(**change: Any) -> dict[str, Any]:
    """The default crate inventory, with `change` applied to the binding crate core-lib."""
    crates = DEFAULT_FACTS["crates.json"][1]["crates"]
    changed = [{**crate, **change} if crate["name"] == "core-lib" else crate for crate in crates]
    return {"crates.json": ("crates", {"crates": changed})}


@pytest.mark.parametrize(
    ("text", "overrides", "expected"),
    [
        (BINDING_KINDS_POLICY, core_lib(binds=["node"]), CRATES | {"q:a"}),
        (BINDING_KINDS_POLICY, core_lib(binds=["python", "node"]), CRATES | QUEUE),
        (BINDING_KINDS_POLICY, core_lib(binds=["node", "wasm"]), CRATES | QUEUE),
        (BINDING_KINDS_POLICY, core_lib(), CRATES | QUEUE),
        (POLICY, core_lib(binds=["node"]), CRATES | QUEUE),
        (BINDING_KINDS_POLICY, core_lib(binding=False, binds=["node"]), UNKNOWN),
    ],
    ids=["one-kind", "both-kinds", "kind-not-listed", "no-kinds", "binding-lanes-list", "binds-without-binding"],
)
def test_a_binding_crate_claims_the_lanes_of_the_kinds_it_binds(
    tmp_path: Path, text: str, overrides: dict[str, Any], expected: Any
) -> None:
    assert answer(tmp_path, ["crates/core/lib.rs"], [], overrides, text) == expected


# The trees and the crates also claim what a change to their consumers claims. The policy drops the binding lanes, so
# what a binding crate claims comes from the installs fact alone.
CONSUMERS_POLICY = (
    POLICY.replace(
        '[lanes.trees]\nroot = "schemas"', '[lanes.trees]\nroot = "schemas"\nconsumers = "schema_consumers"', 1
    )
    .replace('binding_lanes = ["domain:queue"]', 'consumers = "installs"', 1)
    .replace(
        'graph = { file = "graph.json", kind = "watched" }',
        'graph = { file = "graph.json", kind = "watched" }\n'
        'schema_consumers = { file = "schema-consumers.json", kind = "consumers" }\n'
        'installs = { file = "installs.json", kind = "consumers" }',
        1,
    )
)
STUBS = {"schemas/events/a.proto": ["web/gen/a.js"], "schemas/orders": ["crates/users/build.rs"]}


def consumer_facts(schemas: dict[str, list[str]] | None, installs: dict[str, list[str]] | None) -> dict[str, Any]:
    """The two consumers facts, each unknown when None."""
    return {
        "schema-consumers.json": None if schemas is None else ("consumers", {"consumers": schemas}),
        "installs.json": None if installs is None else ("consumers", {"consumers": installs}),
    }


def affected(*crates: str) -> dict[str, Any]:
    return {"affected.json": ("crates_affected", {"crates": list(crates)})}


@pytest.mark.parametrize(
    ("files", "overrides", "expected"),
    [
        (
            ["schemas/events/a.proto"],
            {**consumer_facts(STUBS, {}), **affected("events-proto")},
            {"crate:events-proto"} | QUEUE | FRONT_ALL,
        ),
        (["schemas/orders/a.proto"], {**consumer_facts(STUBS, {}), **affected("users-proto")}, {"crate:users-proto"}),
        (["schemas/orders/a.proto"], {**consumer_facts(STUBS, {}), **affected("events-proto")}, CRATES),
        (
            ["schemas/buf.yaml"],
            {**consumer_facts(STUBS, {}), **affected("events-proto", "users-proto")},
            CRATES - {"crate:core-lib", "crate:core-sub"} | QUEUE | FRONT_ALL,
        ),
        (["schemas/users/a.proto"], {**consumer_facts(None, {}), **affected("users-proto")}, UNIVERSE),
        (
            ["schemas/users/a.proto"],
            {**consumer_facts({"schemas/users": ["stray.txt"]}, {}), **affected("users-proto")},
            UNIVERSE,
        ),
        (
            ["schemas/orders/a.proto"],
            {**consumer_facts({"schemas/orders": ["schemas/buf.yaml"]}, {}), **affected("users-proto")},
            UNIVERSE,
        ),
        (
            ["schemas/users/a.proto"],
            {**consumer_facts({"schemas/users": ["apps/delta/server/a.py"]}, {}), **affected("users-proto")},
            {"crate:users-proto", "back:delta", "back:alpha", "back:beta"},
        ),
        (
            ["schemas/users/a.proto"],
            {
                **consumer_facts({"schemas/users": ["apps/delta/server/a.py"]}, {}),
                **affected("users-proto"),
                "graph.json": None,
            },
            {"crate:users-proto"} | BACK_ALL,
        ),
        (
            ["schemas/users/a.proto"],
            {**consumer_facts({"schemas/users": ["README.md"]}, {}), **affected("users-proto")},
            {"crate:users-proto"},
        ),
        (["schemas/new/a.proto"], {**consumer_facts({"schemas/new/x.proto": []}, {})}, UNIVERSE),
        (["schemas/users/a.proto"], {**consumer_facts({"../schemas/users": ["web/gen/a.js"]}, {})}, UNIVERSE),
        (
            ["crates/core/lib.rs"],
            {**consumer_facts({}, {"crates/core": ["web/package.json"]}), **affected("core-lib")},
            {"crate:core-lib"} | FRONT_ALL,
        ),
        (
            ["crates/core/sub/lib.rs"],
            {**consumer_facts({}, {"crates/core": ["web/package.json"]}), **affected("core-sub")},
            {"crate:core-sub"} | FRONT_ALL,
        ),
        (
            ["crates/users/lib.rs"],
            {**consumer_facts({}, {"crates/core": ["web/package.json"]}), **affected("users-proto")},
            {"crate:users-proto"},
        ),
        (["crates/core/lib.rs"], {**consumer_facts({}, None), **affected("core-lib")}, UNIVERSE),
        (
            ["crates/core/lib.rs"],
            {**consumer_facts({}, {"crates/core": ["crates/users/build.rs"]}), **affected("core-lib")},
            UNIVERSE,
        ),
        (
            ["crates/core/lib.rs"],
            {**consumer_facts({}, {"crates": ["web/package.json"]}), **affected("core-lib")},
            {"crate:core-lib"} | FRONT_ALL,
        ),
    ],
    ids=[
        "tree-claims-declared-lanes-and-its-consumers",
        "tree-only-a-consumer-reads",
        "consumer-crate-takes-the-closure",
        "root-file-claims-every-tree-with-the-consumers",
        "unknown-consumers-widen-a-declared-tree",
        "consumer-that-widens-widens",
        "consumer-that-reads-the-trees-again-widens",
        "consumer-takes-its-importer-cascade",
        "consumer-without-the-graph-claims-every-backend-lane",
        "inert-consumer-adds-nothing",
        "tree-whose-only-path-has-no-consumer-widens",
        "consumers-fact-with-a-path-outside-the-repo-is-unknown",
        "crate-in-the-closure-claims-its-consumers",
        "nested-crate-in-an-installed-directory-claims-its-consumers",
        "crate-outside-the-closure-claims-none",
        "unknown-installs-widen-a-closure",
        "consumer-whose-closure-reads-the-same-consumers-widens",
        "installed-parent-directory-covers-the-crate",
    ],
)
def test_trees_and_crates_claim_what_their_consumers_claim(
    tmp_path: Path, files: list[str], overrides: dict[str, Any], expected: Any
) -> None:
    assert answer(tmp_path, files, [], overrides, CONSUMERS_POLICY) == expected


def test_trees_under_a_nested_root_take_their_name_from_the_path_below_it(tmp_path: Path) -> None:
    text = CONSUMERS_POLICY.replace('root = "schemas"', 'root = "api/schemas"', 1).replace(
        '{ paths = ["schemas/**"], lanes = ["domain:schemas"] }',
        '{ paths = ["api/schemas/**"], lanes = ["domain:schemas"] }',
        1,
    )
    overrides = {**consumer_facts({"api/schemas/orders": ["crates/users/build.rs"]}, {}), **affected("users-proto")}
    assert answer(tmp_path, ["api/schemas/orders/a.proto"], [], overrides, text) == {"crate:users-proto"}


def test_a_declared_tree_without_lanes_or_consumers_widens(tmp_path: Path) -> None:
    text = CONSUMERS_POLICY.replace("[lanes.trees.trees]\n", "[lanes.trees.trees]\norders = { lanes = [] }\n", 1)
    files = ["schemas/orders/a.proto", "web/a.js"]
    assert answer(tmp_path, files, [], {**consumer_facts({}, {}), **affected("users-proto")}, text) == UNIVERSE


def test_a_consumer_that_claims_no_lane_widens(tmp_path: Path) -> None:
    text = CONSUMERS_POLICY.replace(
        '{ paths = ["ci/policy.toml"], lanes = ["domain:all"] },',
        '{ paths = ["ci/policy.toml"], lanes = ["domain:all"] },\n  { paths = ["ci/extra.yml"], lanes = ["extra"] },',
        1,
    )
    overrides = {**consumer_facts({"schemas/users": ["ci/extra.yml"]}, {}), **affected("users-proto"), **WITHOUT_GAMMA}
    assert answer(tmp_path, ["schemas/users/a.proto"], [], overrides, text) == UNIVERSE


@pytest.mark.parametrize(("length", "expected"), [(5, FRONT_ALL), (300, UNIVERSE)], ids=["short", "too-deep"])
def test_a_chain_of_consumers_past_the_depth_bound_widens(tmp_path: Path, length: int, expected: Any) -> None:
    # Each tree is read by a file in the next one, and the last by a web file.
    chain = {f"schemas/t{index}": [f"schemas/t{index + 1}/a.proto"] for index in range(length)}
    chain[f"schemas/t{length}"] = ["web/gen/a.js"]
    assert answer(tmp_path, ["schemas/t0/a.proto"], [], consumer_facts(chain, {}), CONSUMERS_POLICY) == expected


def test_lanes_json_names_a_consumers_fact_it_could_not_read(tmp_path: Path) -> None:
    model = lane_model(tmp_path / "policy", CONSUMERS_POLICY)
    write_facts(tmp_path, consumer_facts(None, {}))
    facts = LaneFacts(model, tmp_path, None, None)
    LaneEngine(model, facts, inventory({}, {})).answer(["schemas/users/a.proto"], frozenset())
    assert "schema_consumers" in facts.missing


# A tripwire that claims what the workflows naming a file claim. A file the fact lists no consumer for goes on to the
# tripwires below, here to the one for ci/scripts/*.py; both.sh also keeps lanes of its own.
WORKFLOW_POLICY = POLICY.replace(
    '  { paths = ["ci/**"], lanes = ["domain:all"] },',
    '  { paths = ["ci/scripts/both.sh"], lanes = ["web"], consumers = "workflows" },\n'
    '  { paths = ["ci/scripts/**"], consumers = "workflows" },\n'
    '  { paths = ["ci/scripts/*.py"], lanes = ["tool:lint"] },\n'
    '  { paths = ["ci/**"], lanes = ["domain:all"] },',
    1,
).replace(
    'graph = { file = "graph.json", kind = "watched" }',
    'graph = { file = "graph.json", kind = "watched" }\nworkflows = { file = "workflows.json", kind = "consumers" }',
    1,
)
WORKFLOWS = {
    "ci/scripts/web.sh": ["ci/web.yml"],
    "ci/scripts/both.sh": ["ci/back.yml"],
    "ci/scripts/lib": ["ci/back.yml", "ci/web.yml"],
    "mirror/scripts/copy.sh": ["ci/back.yml"],
    "ci/scripts/chain.sh": ["ci/scripts/web.sh"],
}


def workflows(consumers: dict[str, list[str]] | None) -> dict[str, Any]:
    return {"workflows.json": None if consumers is None else ("consumers", {"consumers": consumers})}


@pytest.mark.parametrize(
    ("files", "consumers", "expected"),
    [
        (["ci/scripts/web.sh"], WORKFLOWS, FRONT - QUEUE),
        (["ci/scripts/lib/a.sh"], WORKFLOWS, BACK | FRONT - QUEUE),
        (["ci/scripts/chain.sh"], WORKFLOWS, FRONT - QUEUE),
        (["ci/scripts/both.sh"], WORKFLOWS, {"web"} | BACK),
        (["ci/scripts/check.py"], WORKFLOWS, {"tool:lint"}),
        (["ci/scripts/other.sh"], WORKFLOWS, UNIVERSE),
        (["ci/scripts/copy.sh"], WORKFLOWS, BACK),
        (["mirror/scripts/web.sh"], WORKFLOWS, FRONT - QUEUE),
        (["ci/scripts/check.py"], None, UNIVERSE),
        (["ci/scripts/both.sh"], None, UNIVERSE),
    ],
    ids=[
        "claims-what-its-workflow-claims",
        "directory-key-covers-its-files-and-each-consumer-adds",
        "consumer-decided-by-the-same-tripwire",
        "declared-lanes-and-consumers-add-up",
        "unlisted-file-goes-on-to-the-next-tripwire",
        "unlisted-file-reaches-the-blanket-tripwire",
        "consumers-of-an-aliased-copy-count",
        "aliased-file-takes-the-canonical-consumers",
        "unknown-fact-widens-a-file-it-could-list",
        "unknown-fact-widens-despite-declared-lanes",
    ],
)
def test_a_tripwire_claims_what_the_consumers_of_a_file_claim(
    tmp_path: Path, files: list[str], consumers: dict[str, list[str]] | None, expected: Any
) -> None:
    assert answer(tmp_path, files, [], workflows(consumers), WORKFLOW_POLICY) == expected


@pytest.mark.parametrize(
    ("file", "consumers", "claim"),
    [
        ("ci/scripts/both.sh", WORKFLOWS, ("web", "consumers:workflows")),
        ("ci/scripts/web.sh", WORKFLOWS, ("consumers:workflows",)),
        ("ci/scripts/check.py", WORKFLOWS, ("tool:lint",)),
        ("ci/scripts/web.sh", None, ("widen",)),
    ],
    ids=["lanes-and-fact", "fact-only", "unlisted-file-names-the-next-tripwire", "unknown-fact"],
)
def test_lanes_json_names_the_consumers_fact_a_tripwire_claims_from(
    tmp_path: Path, file: str, consumers: dict[str, list[str]] | None, claim: tuple[str, ...]
) -> None:
    model = lane_model(tmp_path / "policy", WORKFLOW_POLICY)
    write_facts(tmp_path, workflows(consumers))
    engine = LaneEngine(model, LaneFacts(model, tmp_path, None, None), inventory({}, {}))
    assert engine.tripwire_claim(file) == claim


def lanes_cli(tmp_path: Path, files: list[str], extra: list[str] | None = None) -> tuple[int, Path]:
    """Runs `lanes` on the facts already written under tmp_path/facts, with tmp_path as the root."""
    facts = tmp_path / "facts"
    changed = tmp_path / "changed.txt"
    changed.write_text("".join(f"{file}\n" for file in files))
    out = tmp_path / "lanes.json"
    config = policy_file(tmp_path / "policy")
    argv = ["lanes", "--root", str(tmp_path), "--config", str(config), "--files", str(changed)]
    argv += ["--evidence-dir", str(facts), "--out", str(out), *(extra or [])]
    return Cli().run(argv), out


def run_lanes(
    tmp_path: Path, files: list[str], overrides: dict[str, Any], extra: list[str] | None = None
) -> tuple[int, Path]:
    write_facts(tmp_path / "facts", overrides)
    unit_root(tmp_path, overrides)
    return lanes_cli(tmp_path, files, extra)


def test_lanes_json_names_unknown_and_the_evidence_it_missed(tmp_path: Path) -> None:
    # data.bin is in the tree, so its backend claim reads the graph; a deleted file would skip it.
    (tmp_path / "apps" / "alpha").mkdir(parents=True)
    (tmp_path / "apps" / "alpha" / "data.bin").write_text("")
    files = ["apps/alpha/data.bin", "crates/stray/a.rs"]
    code, out = run_lanes(tmp_path, files, {"graph.json": None, "crates.json": None})
    assert code == 0
    report = json.loads(out.read_text())
    assert report["status"] == "unknown"
    assert report["targets"] is None
    assert report["evidence_missing"] == ["crates", "graph"]


def test_lanes_json_names_a_closure_answer_that_names_an_unknown_crate(tmp_path: Path) -> None:
    affected = {"affected.json": ("crates_affected", {"crates": ["gone"]})}
    code, out = run_lanes(tmp_path, ["crates/users/lib.rs"], affected)
    assert code == 0
    report = json.loads(out.read_text())
    assert set(CRATES) <= set(report["targets"])
    assert "affected" in report["evidence_missing"]


def test_lanes_json_names_the_evidence_the_universe_missed(tmp_path: Path) -> None:
    # The tripwire widens without reading a fact, so only the universe finds the crate inventory missing.
    code, out = run_lanes(tmp_path, ["ci/policy.toml"], {"crates.json": None})
    assert code == 0
    report = json.loads(out.read_text())
    assert report["status"] == "unknown"
    assert report["evidence_missing"] == ["crates"]


def test_lanes_json_names_the_postmono_version_that_wrote_it(tmp_path: Path) -> None:
    code, out = run_lanes(tmp_path, ["web/a.js"], {})
    assert code == 0
    assert json.loads(out.read_text())["postmono_version"] == metadata.version("postmono")


def test_lanes_json_names_a_reached_fact_the_model_lacks_as_missing(tmp_path: Path) -> None:
    code, out = run_lanes(tmp_path, ["web.lock"], {"reached.json": ("reached", {"lanes": ["q:typo"]})})
    assert code == 0
    assert json.loads(out.read_text())["evidence_missing"] == ["reached"]


@pytest.mark.parametrize(
    "changed",
    ["web/../ci/policy.toml", "/ci/policy.toml", "./ci/policy.toml", "web/a\x7f.js"],
    ids=["dot-dot", "absolute", "dot", "control-character"],
)
def test_lanes_refuses_a_changed_path_it_would_misread(tmp_path: Path, changed: str) -> None:
    code, out = run_lanes(tmp_path, [changed], {})
    assert code == EXIT_NO_PLAN
    assert not out.exists()


def test_lanes_keeps_the_changed_path_as_written(tmp_path: Path) -> None:
    # Trimmed, " web/a.js" would read as web/a.js and claim the web lanes instead of widening.
    code, out = run_lanes(tmp_path, [" web/a.js", '"web/caf\\303\\251.js"'], {}, ["--per-file"])
    assert code == 0
    report = json.loads(out.read_text())
    assert [entry["file"] for entry in report["files"]] == [" web/a.js", "web/café.js"]
    assert [entry["widened"] for entry in report["files"]] == [True, False]


def test_lanes_json_writes_per_file_claims_and_reads_deletions_from_the_tree(tmp_path: Path) -> None:
    (tmp_path / "queue" / "src" / "a").mkdir(parents=True)
    (tmp_path / "queue" / "src" / "a" / "shared.ts").write_text("")
    code, out = run_lanes(tmp_path, ["queue/src/a/shared.ts", "queue/src/a/x.ts"], {}, ["--per-file"])
    assert code == 0
    report = json.loads(out.read_text())
    assert report["status"] == "enumerated"
    # x.ts is absent from the tree, so it reads as deleted and claims every queue lane.
    assert report["files"] == [
        {"file": "queue/src/a/shared.ts", "claim": ["q:a", "q:b"], "widened": False},
        {"file": "queue/src/a/x.ts", "claim": ["q:a", "q:b"], "widened": False},
    ]


def test_lanes_json_keeps_evidence_only_the_per_file_claims_read_apart(tmp_path: Path) -> None:
    # The tripwire widens the change before the unit file is read, so only its claim alone consults the graph.
    (tmp_path / "apps" / "alpha" / "server").mkdir(parents=True)
    (tmp_path / "apps" / "alpha" / "server" / "a.py").write_text("")
    code, out = run_lanes(tmp_path, ["ci/policy.toml", "apps/alpha/server/a.py"], {"graph.json": None}, ["--per-file"])
    assert code == 0
    report = json.loads(out.read_text())
    assert report["evidence_missing"] == []
    assert report["per_file_evidence_missing"] == ["graph"]
    assert [entry["widened"] for entry in report["files"]] == [True, False]


def test_lanes_json_names_each_tripwire_claim_with_languages_resolved(tmp_path: Path) -> None:
    files = ["ci/checks/py.yaml", "ci/checks/odd.yaml", "ci/full.yml", "ci/notes.md", "web/a.js"]
    code, out = run_lanes(tmp_path, files, {})
    assert code == 0
    assert json.loads(out.read_text())["tripwires"] == [
        {"file": "ci/checks/py.yaml", "claim": ["domain:back"]},
        {"file": "ci/checks/odd.yaml", "claim": ["widen"]},
        {"file": "ci/full.yml", "claim": ["domain:back", "domain:front"]},
    ]


@pytest.mark.parametrize("as_model", [False, True], ids=["policy", "model"])
@pytest.mark.parametrize("broken", [False, True], ids=["sound", "broken"])
def test_check_refuses_a_broken_lanes_table(tmp_path: Path, as_model: bool, broken: bool) -> None:
    policy_text = POLICY
    if broken:
        policy_text = policy_text.replace('lanes = ["domain:back-all"] }', 'lanes = ["domain:nowhere"] }', 1)
    policy = tmp_path / "postmono.toml"
    policy.write_text(policy_text)
    argv = ["check", "--config", str(policy)]
    if as_model:
        model = tmp_path / "model.json"
        model.write_text(json.dumps(tomllib.loads(policy_text)))
        argv = ["check", "--model", str(model)]
    assert Cli().run(argv) == (EXIT_NO_PLAN if broken else 0)


def test_stale_head_stamp_reads_as_unknown(tmp_path: Path) -> None:
    facts = tmp_path / "facts"
    write_facts(facts, {})
    envelope = json.loads((facts / "queue-map.json").read_text())
    (facts / "queue-map.json").write_text(json.dumps({**envelope, "head": "old"}))
    model = lane_model(tmp_path / "policy")
    engine = LaneEngine(model, LaneFacts(model, facts, "new", None), inventory({}, {}))
    assert engine.answer(["queue/src/a/x.ts"], frozenset()).targets == ("q:a", "q:b")


def committed_root(root: Path) -> tuple[str, str]:
    """A repo of the units with two commits, so HEAD~1 and HEAD resolve. Returns the base and head SHAs."""
    unit_root(root, {})
    (root / "a.txt").write_text("base\n")
    git(root, "add", "a.txt")
    git(root, "commit", "--quiet", "-m", "base")
    (root / "a.txt").write_text("head\n")
    git(root, "commit", "--quiet", "-am", "head")
    return git(root, "rev-parse", "HEAD~1"), git(root, "rev-parse", "HEAD")


@pytest.mark.parametrize(
    ("unstamped", "require", "missing"),
    [
        (None, True, []),
        (("affected.json", "base"), False, []),
        (("affected.json", "base"), True, ["affected"]),
        (("affected.json", "head"), True, ["affected"]),
        (("crates.json", "head"), True, ["crates"]),
    ],
    ids=[
        "stamps-match",
        "missing-stamp-not-required",
        "diff-fact-needs-a-base-stamp",
        "diff-fact-needs-a-head-stamp",
        "tree-fact-needs-a-head-stamp",
    ],
)
def test_require_stamps_reads_an_unstamped_fact_as_unknown(
    tmp_path: Path, unstamped: tuple[str, str] | None, require: bool, missing: list[str]
) -> None:
    base, head = "b" * 40, "c" * 40
    # The crate closure reads the crate inventory, a tree fact, and the closure answer, a diff fact.
    write_facts(tmp_path / "facts", {"affected.json": ("crates_affected", {"crates": ["users-proto"]})}, head, base)
    if unstamped is not None:
        file, key = unstamped
        path = tmp_path / "facts" / file
        path.write_text(json.dumps({**json.loads(path.read_text()), key: None}))
    model = lane_model(tmp_path / "policy")
    facts = LaneFacts(model, tmp_path / "facts", head, base, require)
    report = LanesReport(LaneEngine(model, facts, inventory({}, {})), facts, head, model.digest, None).build(
        ["crates.lock"], frozenset({"crates.lock"}), per_file=False
    )
    assert report["evidence_missing"] == missing
    assert report["head"] == head


def test_require_stamps_reads_facts_stamped_with_the_resolved_revisions(tmp_path: Path) -> None:
    base, head = committed_root(tmp_path)
    write_facts(tmp_path / "facts", {"affected.json": ("crates_affected", {"crates": ["users-proto"]})}, head, base)
    extra = ["--head", "HEAD", "--base", "HEAD~1", "--require-stamps"]
    code, out = lanes_cli(tmp_path, ["crates.lock"], extra)
    assert code == 0
    report = json.loads(out.read_text())
    assert report["evidence_missing"] == []
    assert report["head"] == head


@pytest.mark.parametrize("problem", ["no-base", "another-checkout"])
def test_require_stamps_writes_nothing_without_the_revisions_checked_out(tmp_path: Path, problem: str) -> None:
    base, head = committed_root(tmp_path)
    write_facts(tmp_path / "facts", {}, head, base)
    extra = ["--head", head, "--require-stamps"]
    if problem == "another-checkout":
        git(tmp_path, "checkout", "--quiet", base)
        extra += ["--base", base]
    code, out = lanes_cli(tmp_path, ["web/a.js"], extra)
    assert code == EXIT_NO_PLAN
    assert not out.exists()


def test_lanes_writes_nothing_without_a_changed_file(tmp_path: Path) -> None:
    code, out = run_lanes(tmp_path, [], {})
    assert code == EXIT_NO_PLAN
    assert not out.exists()


@pytest.mark.parametrize("repository", [False, True], ids=["not-a-repository", "nothing-tracked"])
def test_lanes_writes_nothing_while_git_lists_no_unit(tmp_path: Path, repository: bool) -> None:
    # pick falls back to the directories on disk here; a queue decision must not, so the change claims every lane.
    for unit in UNITS:
        (tmp_path / "apps" / unit).mkdir(parents=True)
    if repository:
        git(tmp_path, "init", "--quiet")
    write_facts(tmp_path / "facts", {})
    code, out = lanes_cli(tmp_path, ["web/a.js"])
    assert code == EXIT_NO_PLAN
    assert not out.exists()


def test_model_checks_shared_domains_once(tmp_path: Path) -> None:
    # Each domain names the two before it, so walking every path again would take about 2^40 steps.
    chain = ['d0 = { lanes = ["core"] }', 'd1 = { lanes = ["domain:d0"] }']
    chain += [f'd{index} = {{ lanes = ["domain:d{index - 1}", "domain:d{index - 2}"] }}' for index in range(2, 40)]
    domains = "[lanes.domains]\n" + "\n".join(chain) + "\n"
    assert "d39" in lane_model(tmp_path, POLICY.replace("[lanes.domains]\n", domains)).domains


@pytest.mark.parametrize(
    ("old", "new", "message"),
    [
        ('lanes = ["domain:back-all"] }', 'lanes = ["domain:nowhere"] }', "undefined domain"),
        ('lanes = ["domain:back-all"] }', 'lanes = ["undeclared"] }', "undefined target"),
        ('queue = { lanes = ["q:a", "q:b"] }', 'queue = { lanes = ["q:a", "domain:web-only"] }', "cycle"),
        ('from = "extra_files"', 'from = "nothing"', "does not define"),
        ('{ id = "prose", kind', '{ id = "prose", knd = "inert", kind', "unknown keys knd"),
        ('"!apps/**/guides/**"', '"!../apps/**/guides/**"', "no relative path inside the repo"),
        ('root = "schemas"', 'root = "/schemas"', "no relative path inside the repo"),
        ('"mirror/" = "ci/"', '"mirror/" = "../ci/"', "no directory prefix inside the repo"),
        ('backend_lane = "back:{unit}"', 'backend_lane = "bak:{unit}"', "backend_lane"),
        ('frontend_lane = "front:{unit}"', 'frontend_lane = "front:{unit}:x"', "frontend_lane"),
        ('backend_lane = "back:{unit}"', 'backend_lane = "svc:{unit}"', "backend_lane"),
        ('lane = "q:b" }', 'lane = "q:c" }', "outside the partition"),
        ('lanes = ["q:a", "q:b"]\nroot', 'lanes = ["q:a", "q:z"]\nroot', "no target"),
        ('family = "crate:"', 'family = "crat:"', "family"),
        ('family = "crate:"', 'family = "svc:"', "family"),
        ('only_inert = "notes"', 'only_inert = "note"', "only_inert"),
        ('"svc:" = { evidence = "services" }', '"svc:" = "services"', "must be a table"),
        ('"back:" = { inventory = "units" }', '"back:" = { inventory = "crates" }', "names inventory 'crates'"),
        (
            '"svc:" = { evidence = "services" }',
            '"svc:" = { evidence = "services", inventory = "units" }',
            "exactly one",
        ),
        ('"back:" = { inventory = "units" }', '"back:" = { evidence = "services" }', "backend_lane"),
        ('glob = ["apps/*", "libs/*"]', "glob = []", "names no unit directories"),
        ('root = "schemas"', 'root = "schemas"\nconsumers = "nowhere"', "does not define"),
        ('root = "schemas"', 'root = "schemas"\nconsumers = "services"', "not of kind 'consumers'"),
        ('binding_lanes = ["domain:queue"]', 'consumers = "crates"', "not of kind 'consumers'"),
        ('{ paths = ["ci/back.yml"], lanes', '{ paths = ["ci/back.yml"], consumers = "services", lanes', "not of kind"),
        (
            '{ kind = "pass", paths = ["ci/**/*.md"] }',
            '{ kind = "pass", paths = ["ci/**/*.md"], consumers = "x" }',
            "pass",
        ),
        ('{ id = "shared", paths', '{ id = "shared", consumers = "services", paths', "only a tripwire"),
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
        "backend-lane-outside-the-unit-families",
        "frontend-lane-with-text-after-the-unit",
        "backend-lane-in-a-family-of-other-members",
        "owner-lane-outside-the-partition",
        "partition-lane-that-is-no-target",
        "crate-family-not-declared",
        "crate-family-of-other-members",
        "only-inert-that-is-no-target",
        "family-as-a-bare-name",
        "family-of-an-unknown-inventory",
        "family-of-two-sources",
        "unit-family-over-a-fact",
        "no-unit-glob",
        "trees-consumers-undefined",
        "trees-consumers-of-another-kind",
        "crates-consumers-of-another-kind",
        "tripwire-consumers-of-another-kind",
        "passing-tripwire-with-consumers",
        "path-rule-with-consumers",
    ],
)
def test_model_refuses_names_it_cannot_resolve(tmp_path: Path, old: str, new: str, message: str) -> None:
    assert old in POLICY
    with pytest.raises(ConfigError, match=message):
        lane_model(tmp_path, POLICY.replace(old, new, 1))


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ('glob = ["apps/*", "libs/*"]', 'glob = ["apps/*"]'),
        ('backend = ["apps/*/server/**"', 'backend = ["apps/*/api/**"'),
        ('glob = ["apps/*", "libs/*"]', 'glob = ["apps/*", "libs/*"]\nids = { "apps/zeta" = "zeta-app" }'),
    ],
    ids=["units-glob", "lanes-table", "unit-ids"],
)
def test_policy_digest_covers_every_table_lanes_read(tmp_path: Path, old: str, new: str) -> None:
    digest = lane_model(tmp_path / "policy").digest
    assert lane_model(tmp_path / "edited", POLICY.replace(old, new, 1)).digest != digest
    # A model built from the policy carries the same values, so it gives the same digest.
    model = tmp_path / "model.json"
    model.write_text(json.dumps(tomllib.loads(POLICY)))
    assert LaneModelReader(model).read_declared(model=True).digest == digest


def test_a_unit_takes_its_lanes_from_the_id_the_ids_table_gives_it(tmp_path: Path) -> None:
    text = POLICY.replace(
        'glob = ["apps/*", "libs/*"]', 'glob = ["apps/*", "libs/*"]\nids = { "apps/zeta" = "zeta-app" }', 1
    )
    config = policy_file(tmp_path / "policy", text)
    write_facts(tmp_path / "facts", {})
    unit_root(tmp_path, {})
    changed = tmp_path / "changed.txt"
    changed.write_text("apps/zeta/server/a.py\nweb/a.js\n")
    out = tmp_path / "lanes.json"
    argv = ["lanes", "--root", str(tmp_path), "--config", str(config), "--files", str(changed)]
    argv += ["--evidence-dir", str(tmp_path / "facts"), "--out", str(out)]
    assert Cli().run(argv) == 0
    targets = json.loads(out.read_text())["targets"]
    assert "back:zeta-app" in targets
    assert "front:zeta-app" in targets
    assert not [target for target in targets if target.endswith(":zeta")]


def test_binding_lanes_that_name_the_crate_closure_claim_no_mark(tmp_path: Path) -> None:
    config = policy_file(
        tmp_path, POLICY.replace('binding_lanes = ["domain:queue"]', 'binding_lanes = ["domain:lock"]', 1)
    )
    write_facts(tmp_path / "facts", {})
    unit_root(tmp_path, {})
    changed = tmp_path / "changed.txt"
    changed.write_text("crates/core/lib.rs\n")
    out = tmp_path / "lanes.json"
    argv = ["lanes", "--root", str(tmp_path), "--config", str(config), "--files", str(changed)]
    argv += ["--evidence-dir", str(tmp_path / "facts"), "--out", str(out)]
    assert Cli().run(argv) == 0
    targets = json.loads(out.read_text())["targets"]
    assert "crate:core-lib" in targets
    assert not [target for target in targets if target.startswith("\0")]


def test_lanes_resolve_shared_domains_once(tmp_path: Path) -> None:
    # Each domain names the two before it, so resolving every path again would take about 2^40 steps.
    chain = ['d0 = { lanes = ["core"] }', 'd1 = { lanes = ["domain:d0"] }']
    chain += [f'd{index} = {{ lanes = ["domain:d{index - 1}", "domain:d{index - 2}"] }}' for index in range(2, 40)]
    text = POLICY.replace("[lanes.domains]\n", "[lanes.domains]\n" + "\n".join(chain) + "\n")
    text = text.replace(
        'paths = ["shared/**"], lanes = ["domain:back-all"] }', 'paths = ["shared/**"], lanes = ["domain:d39"] }', 1
    )
    config = policy_file(tmp_path, text)
    write_facts(tmp_path / "facts", {})
    unit_root(tmp_path, {})
    changed = tmp_path / "changed.txt"
    changed.write_text("shared/a.py\n")
    out = tmp_path / "lanes.json"
    argv = ["lanes", "--root", str(tmp_path), "--config", str(config), "--files", str(changed)]
    argv += ["--evidence-dir", str(tmp_path / "facts"), "--out", str(out)]
    assert Cli().run(argv) == 0
    assert json.loads(out.read_text())["targets"] == ["core"]
