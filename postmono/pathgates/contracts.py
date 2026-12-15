"""Checks contracts: edges where code in one language writes what code in another reads, and the gates they need.

No import shows such an edge, so CI states it as path globs in its gates. When the producer moves, the globs keep
naming the old path, and the gate stops starting with no error. A contract names the edge once: the producers, the
Cargo crates that consume it, and the gates that must start when a producer changes.

A registry holds the contracts as TOML `[[contracts]]` tables with `name`, `why`, `producers`, `gates` and an optional
`consumer_crates`. An unknown key is refused, because a misspelled key reads as absent, and an absent gate checks
nothing.

The caller plugs in what PostMono does not know:

- a `ProducerResolver`, which turns a producer reference into the repo files that hold it. PostMono parses no
  application code, so how a reference names a symbol is the resolver's.
- the `GateKind`s a gate reference can name. `WorkflowGateKind` reads a workflow (`<file>`) or one paths-filter
  output of a job (`<file>#<job>.<output>`); a repo adds kinds for its own gates.

A gate must start for a pull request that modifies a producer file alone.
"""

import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Protocol

from postmono.pathgates.gates import FilterOutput
from postmono.pathgates.workflows import PULL_REQUEST_EVENTS, WorkflowReader

REQUIRED_KEYS = ("name", "why", "producers", "gates")
OPTIONAL_KEYS = ("consumer_crates",)
# A contract gate must start when a producer is edited, which a paths-filter reports as `modified`.
MODIFIED = "modified"


class GateError(Exception):
    """A gate reference that names no gate."""


@dataclass(frozen=True)
class Contract:
    name: str
    why: str
    producers: tuple[str, ...]
    consumer_crates: tuple[str, ...]
    gates: tuple[str, ...]


@dataclass(frozen=True)
class Producer:
    """The repo files that hold one producer, and what is wrong with its reference, if anything."""

    files: tuple[str, ...]
    problem: str | None = None


class ProducerResolver(Protocol):
    def resolve(self, reference: str) -> Producer: ...


class GateKind(Protocol):
    # What the kind's references look like, for the message about a reference no kind claims.
    description: str

    def claims(self, reference: str) -> bool:
        """Whether the reference is one of this kind's, even one that names no gate."""
        ...

    def problems(self, reference: str, contract: Contract, files: list[str]) -> list[str]:
        """Why the gate does not start for each producer file that it misses. Raises GateError when the reference
        names no gate. A problem reads after `gate '<reference>' `."""
        ...


@dataclass(frozen=True)
class Registry:
    contracts: tuple[Contract, ...]
    problems: tuple[str, ...]


class ContractRegistry:
    """Reads a registry's TOML text into its contracts, and the problems that kept some from being read."""

    @staticmethod
    def _strings(value: object) -> tuple[str, ...] | None:
        if not isinstance(value, list) or not all(isinstance(item, str) and item for item in value):
            return None
        return tuple(value)

    def _contract(self, index: int, raw: object) -> tuple[Contract | None, list[str]]:
        where = f"contracts[{index}]"
        if not isinstance(raw, dict):
            return None, [f"{where} must be a table"]
        if isinstance(raw.get("name"), str):
            where = f"contract '{raw['name']}'"
        problems = [f"{where} has no '{key}'" for key in REQUIRED_KEYS if key not in raw]
        unknown = sorted(set(raw) - set(REQUIRED_KEYS) - set(OPTIONAL_KEYS))
        if unknown:
            problems.append(f"{where} has unknown keys {', '.join(unknown)}")
        for key in ("name", "why"):
            if key in raw and not (isinstance(raw[key], str) and raw[key]):
                problems.append(f"{where} '{key}' must be a non-empty string")
        lists: dict[str, tuple[str, ...]] = {}
        for key in ("producers", "gates", "consumer_crates"):
            if key not in raw:
                continue
            values = self._strings(raw[key])
            if values is None or (key != "consumer_crates" and not values):
                problems.append(f"{where} '{key}' must be a non-empty list of non-empty strings")
                continue
            lists[key] = values
        if problems:
            return None, problems
        contract = Contract(
            name=raw["name"],
            why=raw["why"],
            producers=lists["producers"],
            consumer_crates=lists.get("consumer_crates", ()),
            gates=lists["gates"],
        )
        return contract, []

    def read(self, text: str) -> Registry:
        try:
            data = tomllib.loads(text)
        except tomllib.TOMLDecodeError as error:
            return Registry((), (f"cannot be parsed: {error}",))
        problems: list[str] = []
        unknown = sorted(set(data) - {"contracts"})
        if unknown:
            problems.append(f"has unknown top-level keys {', '.join(unknown)}; only [[contracts]] tables belong here")
        raw_contracts = data.get("contracts")
        if not isinstance(raw_contracts, list) or not raw_contracts:
            problems.append("must hold at least one [[contracts]] table; add a contract, or delete the file")
            return Registry((), tuple(problems))
        contracts: list[Contract] = []
        for index, raw in enumerate(raw_contracts):
            contract, contract_problems = self._contract(index, raw)
            problems.extend(contract_problems)
            if contract is not None:
                contracts.append(contract)
        return Registry(tuple(contracts), tuple(problems))


class WorkflowGateKind:
    """`<file>` starts when a pull request trigger of the workflow starts for the file. `<file>#<job>.<output>` also
    needs that output of the job's paths-filter steps to start for it."""

    def __init__(
        self, workflows: Mapping[str, WorkflowReader], directories: Sequence[str] = (".github/workflows",)
    ) -> None:
        # Every workflow under `directories`, by repo path.
        self.workflows = workflows
        self.directories = tuple(directories)
        self.description = f"a workflow under {' or '.join(self.directories)}"

    def claims(self, reference: str) -> bool:
        path = reference.partition("#")[0]
        return str(PurePosixPath(path).parent) in self.directories

    def _output(self, workflow: WorkflowReader, selector: str) -> FilterOutput:
        job, _, name = selector.partition(".")
        if not job or not name:
            raise GateError("must name a paths-filter output as '<workflow>#<job>.<output>'")
        if job not in workflow.jobs():
            raise GateError(f"names job '{job}', which the workflow does not have")
        outputs = workflow.job_filters(job)
        if outputs is None or name not in outputs:
            raise GateError(f"names filter '{name}', which no inline paths-filter step of job '{job}' has")
        return outputs[name]

    def problems(self, reference: str, contract: Contract, files: list[str]) -> list[str]:
        path, separator, selector = reference.partition("#")
        workflow = self.workflows.get(path)
        if workflow is None:
            raise GateError("names no workflow file")
        if not any(event in workflow.events() for event in PULL_REQUEST_EVENTS):
            raise GateError("has no pull_request trigger, so no pull request can start it")
        output = self._output(workflow, selector) if separator else None
        return [
            f"does not start for '{file}': add the producer's new path to the gate, or update the contract"
            for file in files
            if not workflow.pull_request_starts(file, MODIFIED)
            or (output is not None and not output.fires(file, MODIFIED))
        ]


@dataclass(frozen=True)
class ContractResult:
    """What is wrong with one contract, and the files whose change the check must see: the producers' files and the
    consumer crates' manifests. A caller makes sure a change to one of them runs the check."""

    problems: tuple[str, ...]
    files: tuple[str, ...]


class ContractChecker:
    """Checks contracts against the repo. `crates` maps each Cargo package name of the workspace in `workspace` to its
    manifest path, as `CargoManifests.members` gives them."""

    def __init__(
        self, resolver: ProducerResolver, kinds: Sequence[GateKind], crates: Mapping[str, str], workspace: str
    ) -> None:
        self.resolver = resolver
        self.kinds = tuple(kinds)
        self.crates = crates
        self.workspace = workspace

    def _gate_problems(self, reference: str, contract: Contract, files: list[str]) -> list[str]:
        kind = next((kind for kind in self.kinds if kind.claims(reference)), None)
        if kind is None:
            return [f"is none of: {', '.join(kind.description for kind in self.kinds)}"]
        try:
            return kind.problems(reference, contract, files)
        except GateError as error:
            return [str(error)]

    def check(self, contract: Contract) -> ContractResult:
        where = f"contract '{contract.name}'"
        problems: list[str] = []
        producer_files: list[str] = []
        for reference in contract.producers:
            producer = self.resolver.resolve(reference)
            if producer.problem:
                problems.append(f"{where}: producer '{reference}' {producer.problem}")
            producer_files.extend(file for file in producer.files if file not in producer_files)
        manifests: list[str] = []
        for crate in contract.consumer_crates:
            if crate not in self.crates:
                problems.append(
                    f"{where}: consumer crate '{crate}' is no member of the {self.workspace}/ workspace; "
                    "use the crate's [package] name, or update the contract"
                )
                continue
            manifests.append(self.crates[crate])
        files = sorted(producer_files)
        for reference in contract.gates:
            problems.extend(
                f"{where}: gate '{reference}' {problem}" for problem in self._gate_problems(reference, contract, files)
            )
        return ContractResult(problems=tuple(problems), files=tuple(sorted({*files, *manifests})))
