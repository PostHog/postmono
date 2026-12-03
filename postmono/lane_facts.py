import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from postmono.inputs import InputError
from postmono.lanes_model import LaneModel

FORMAT = 1


@dataclass(frozen=True)
class Crate:
    name: str
    dir: str
    binding: bool


@dataclass(frozen=True)
class LaneMap:
    files: dict[str, frozenset[str]]
    packages: dict[str, frozenset[str]]


@dataclass(frozen=True)
class WorkspaceGlobs:
    include: tuple[str, ...]
    exclude: tuple[str, ...]


@dataclass(frozen=True)
class Watched:
    isolated: frozenset[str]
    watched: dict[str, frozenset[str]]


@dataclass(frozen=True)
class Graph:
    """The unit import graph and the watched sets. Each half is None when unknown, independently of the other."""

    imports: dict[str, tuple[str, ...]] | None
    watched: Watched | None


class BadFact(Exception):
    pass


class FactData:
    """Typed reads from a fact's `data`. A wrong type raises BadFact, so the fact reads as unknown."""

    def __init__(self, data: Any, where: str) -> None:
        if not isinstance(data, dict):
            raise BadFact(f"{where} data is not an object")
        self.data = data
        self.where = where

    def strings(self, key: str, value: Any = None) -> tuple[str, ...]:
        value = self.data.get(key) if value is None else value
        if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
            raise BadFact(f"{self.where} {key} is not a list of strings")
        return tuple(value)

    def table(self, key: str) -> dict[str, Any]:
        value = self.data.get(key)
        if not isinstance(value, dict):
            raise BadFact(f"{self.where} {key} is not an object")
        return value

    def string_sets(self, key: str) -> dict[str, frozenset[str]]:
        return {name: frozenset(self.strings(f"{key}.{name}", value)) for name, value in self.table(key).items()}


class LaneFacts:
    """The fact files one lanes run reads, each loaded on first use.

    A missing, unreadable or mistyped file, a stale stamp, or a file that says it is incomplete reads as unknown, and
    the engine widens on unknown exactly as it would without the fact. `read` and `missing` name what the run consulted.
    """

    def __init__(self, model: LaneModel, directory: Path | None, head: str | None, base: str | None) -> None:
        self.model = model
        self.directory = directory
        self.head = head
        self.base = base
        self.read: set[str] = set()
        self.missing: set[str] = set()
        self.problems: dict[str, str] = {}
        self._cache: dict[str, Any] = {}

    def _envelope(self, name: str) -> Any:
        evidence = self.model.evidence[name]
        if self.directory is None:
            raise BadFact("no --evidence-dir given")
        path = self.directory / evidence.file
        try:
            raw = json.loads(path.read_bytes())
        except FileNotFoundError:
            raise BadFact(f"{evidence.file} is missing") from None
        except (OSError, ValueError) as error:
            raise BadFact(f"{evidence.file} is unreadable: {error}") from error
        if not isinstance(raw, dict) or raw.get("format") != FORMAT:
            raise BadFact(f"{evidence.file} is not format {FORMAT}")
        if raw.get("kind") != evidence.kind:
            raise BadFact(f"{evidence.file} has kind {raw.get('kind')!r}, not {evidence.kind!r}")
        if raw.get("complete") is not True:
            raise BadFact(f"{evidence.file} says it is incomplete")
        for key, expected in (("head", self.head), ("base", self.base)):
            stamp = raw.get(key)
            if expected is not None and stamp is not None and stamp != expected:
                raise BadFact(f"{evidence.file} describes {key} {stamp}, not {expected}")
        return raw.get("data")

    def _get(self, name: str, parse: Any) -> Any:
        if name in self._cache:
            return self._cache[name]
        self.read.add(name)
        try:
            value = parse(FactData(self._envelope(name), self.model.evidence[name].file))
        except BadFact as error:
            self.problems[name] = str(error)
            self.missing.add(name)
            value = None
        self._cache[name] = value
        return value

    def units(self) -> tuple[str, ...]:
        """The units are required: without them no rule can tell a unit file from a stray one."""
        name = self.model.units_evidence
        units = self._get(name, lambda data: data.strings("units"))
        if units is None:
            raise InputError(f"unit evidence {name!r} is unusable: {self.problems[name]}")
        return units

    def names(self, name: str) -> tuple[str, ...] | None:
        return self._get(name, lambda data: data.strings("names"))

    def crates(self, name: str) -> tuple[Crate, ...] | None:
        def parse(data: FactData) -> tuple[Crate, ...] | None:
            entries = data.data.get("crates")
            if not isinstance(entries, list):
                raise BadFact(f"{data.where} crates is not a list")
            crates = []
            for entry in entries:
                if not (
                    isinstance(entry, dict)
                    and isinstance(entry.get("name"), str)
                    and isinstance(entry.get("dir"), str)
                    and isinstance(entry.get("binding"), bool)
                ):
                    raise BadFact(f"{data.where} has a crate without a name, a dir and a binding flag")
                crates.append(Crate(name=entry["name"], dir=entry["dir"], binding=entry["binding"]))
            # An inventory that found no crate cannot place a crate path either.
            if not crates:
                raise BadFact(f"{data.where} names no crate")
            return tuple(crates)

        return self._get(name, parse)

    def lane_map(self, name: str) -> LaneMap | None:
        return self._get(name, lambda data: LaneMap(data.string_sets("files"), data.string_sets("packages")))

    def linked(self, name: str) -> dict[str, frozenset[str]] | None:
        return self._get(name, lambda data: data.string_sets("dirs"))

    def globs(self, name: str) -> dict[str, WorkspaceGlobs] | None:
        def parse(data: FactData) -> dict[str, WorkspaceGlobs]:
            globs = {}
            for unit, entry in data.table("units").items():
                fields = FactData(entry, f"{data.where} unit {unit}")
                globs[unit] = WorkspaceGlobs(fields.strings("include"), fields.strings("exclude"))
            return globs

        return self._get(name, parse)

    def languages(self, name: str) -> dict[str, frozenset[str]] | None:
        return self._get(name, lambda data: data.string_sets("files"))

    def files(self, name: str) -> frozenset[str] | None:
        return self._get(name, lambda data: frozenset(data.strings("files")))

    def reached(self, name: str) -> frozenset[str] | None:
        return self._get(name, lambda data: frozenset(data.strings("lanes")))

    def crates_affected(self, name: str) -> tuple[str, ...] | None:
        return self._get(name, lambda data: data.strings("crates"))

    def graph(self, name: str) -> Graph:
        def parse(data: FactData) -> Graph:
            return Graph(imports=self._imports(data), watched=self._watched(data))

        graph = self._get(name, parse)
        return graph if graph is not None else Graph(imports=None, watched=None)

    def _imports(self, data: FactData) -> dict[str, tuple[str, ...]] | None:
        if data.data.get("imports") is None:
            return None
        try:
            return {unit: tuple(imported) for unit, imported in data.string_sets("imports").items()}
        except BadFact:
            return None

    def _watched(self, data: FactData) -> Watched | None:
        watched = data.data.get("watched")
        if watched is None:
            return None
        try:
            fields = FactData(watched, f"{data.where} watched")
            return Watched(isolated=frozenset(fields.strings("isolated")), watched=fields.string_sets("files"))
        except BadFact:
            return None
