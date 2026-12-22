import re
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from postmono.inputs import EvidenceFields, MalformedEvidence, Revisions, WatchedAnswerReader
from postmono.lanes_model import LaneModel
from postmono.paths import is_repo_path

FORMAT = 1
# Hoglint's own `watched` answer, which pick reads too.
WATCHED_FORMAT = 2
# The kinds whose producer reads the base as well as the head. Their answer holds for one diff only.
DIFF_KINDS = ("reached", "crates_affected")
# Each `*`, `**` or `?` is a point where matching can retry a path that does not match, so the work grows by a power of
# the path length per wildcard. A workspace glob with more reads as unknown, which widens.
MAX_GLOB_WILDCARDS = 2
WILDCARD = re.compile(r"\*\*?|\?")


@dataclass(frozen=True)
class Crate:
    name: str
    dir: str
    binding: bool
    # The kinds of binding the crate builds, such as a package for one runtime. Empty reads as every kind.
    binds: tuple[str, ...] = ()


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


class BadFact(MalformedEvidence):
    pass


class FactData(EvidenceFields):
    """Typed reads from a fact's `data`. A wrong type raises MalformedEvidence, so the fact reads as unknown.

    Unlike pick's evidence, every field a fact names is required: a missing list or table reads as unknown, not empty.
    """

    def strings(self, key: str) -> list[str]:
        self.require(key)
        return super().strings(key)

    def optional_strings(self, key: str) -> tuple[str, ...]:
        """A list the fact may leave out, for a field added after the fact's format. Left out, it reads as empty."""
        return tuple(super().strings(key))

    def table(self, key: str) -> dict[str, Any]:
        self.require(key)
        return super().table(key)

    def string_sets(self, key: str) -> dict[str, frozenset[str]]:
        return {name: frozenset(value) for name, value in self.string_lists(key).items()}


class LaneFacts:
    """The fact files one lanes run reads, each loaded on first use.

    A missing, unreadable or mistyped file, a stale stamp, or a file that says it is incomplete reads as unknown, and
    the engine widens on unknown exactly as it would without the fact. With `require_stamps`, a fact without a head
    stamp, or a diff fact without a base stamp, reads as unknown too. `read` and `missing` name what the run consulted.
    """

    def __init__(
        self,
        model: LaneModel,
        directory: Path | None,
        head: str | None,
        base: str | None,
        require_stamps: bool = False,
    ) -> None:
        self.model = model
        self.directory = directory
        self.head = head
        self.revisions = Revisions(base=base, head=head)
        self.require_stamps = require_stamps
        self.read: set[str] = set()
        self.missing: set[str] = set()
        self.problems: dict[str, str] = {}
        self._cache: dict[str, Any] = {}

    def _json(self, file: str) -> Any:
        if self.directory is None:
            raise BadFact("no --evidence-dir given")
        try:
            return json.loads((self.directory / file).read_bytes())
        except FileNotFoundError:
            raise BadFact(f"{file} is missing") from None
        except (OSError, ValueError, RecursionError) as error:
            raise BadFact(f"{file} is unreadable: {error}") from error

    def _envelope(self, name: str) -> Any:
        evidence = self.model.evidence[name]
        raw = self._json(evidence.file)
        if not isinstance(raw, dict) or raw.get("format") != FORMAT:
            raise BadFact(f"{evidence.file} is not format {FORMAT}")
        if raw.get("kind") != evidence.kind:
            raise BadFact(f"{evidence.file} has kind {raw.get('kind')!r}, not {evidence.kind!r}")
        if raw.get("complete") is not True:
            raise BadFact(f"{evidence.file} says it is incomplete")
        problem = self.revisions.stamp_problem(evidence.file, raw, self.require_stamps, evidence.kind in DIFF_KINDS)
        if problem:
            raise BadFact(problem)
        return raw.get("data")

    def _get(self, name: str, parse: Any) -> Any:
        if name in self._cache:
            return self._cache[name]
        self.read.add(name)
        try:
            value = parse(FactData(self._envelope(name), self.model.evidence[name].file))
        except MalformedEvidence as error:
            self.problems[name] = str(error)
            self.missing.add(name)
            value = None
        self._cache[name] = value
        return value

    def distrust(self, name: str, problem: str) -> None:
        """Counts a fact that read fine but that the engine found wrong against the model as missing."""
        self.problems[name] = problem
        self.missing.add(name)

    def names(self, name: str) -> tuple[str, ...] | None:
        return self._get(name, lambda data: tuple(data.strings("names")))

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
                binds = FactData(entry, f"{data.where} crate {entry['name']}").optional_strings("binds")
                if binds and not entry["binding"]:
                    raise BadFact(f"{data.where} crate {entry['name']} names binds but is no binding")
                crates.append(Crate(name=entry["name"], dir=entry["dir"], binding=entry["binding"], binds=binds))
            # An inventory that found no crate cannot place a crate path either.
            if not crates:
                raise BadFact(f"{data.where} names no crate")
            return tuple(crates)

        return self._get(name, parse)

    def lane_map(self, name: str) -> LaneMap | None:
        """The partition's map. A file the map leaves out claims only its owner, so the map must be right in full: an
        empty lane set, a lane outside the partition, or an owned file without its owner's lane makes it unknown."""

        def parse(data: FactData) -> LaneMap:
            partition = self.model.partition
            partition_lanes = set(partition.lanes)
            lane_map = LaneMap(data.string_sets("files"), data.string_sets("packages"))
            for key, entries in (("files", lane_map.files), ("packages", lane_map.packages)):
                for entry, lanes in entries.items():
                    if not lanes:
                        raise BadFact(f"{data.where} {key}.{entry} names no lane")
                    strangers = sorted(lanes - partition_lanes)
                    if strangers:
                        raise BadFact(f"{data.where} {key}.{entry} names {', '.join(strangers)}, outside the partition")
            for file, lanes in lane_map.files.items():
                owner = partition.owner(file)
                if owner is not None and owner not in lanes:
                    raise BadFact(f"{data.where} files.{file} leaves out its owner lane {owner}")
            return lane_map

        return self._get(name, parse)

    def linked(self, name: str) -> dict[str, frozenset[str]] | None:
        return self._get(name, lambda data: data.string_sets("dirs"))

    def globs(self, name: str) -> dict[str, WorkspaceGlobs] | None:
        def parse(data: FactData) -> dict[str, WorkspaceGlobs]:
            globs = {}
            for unit, entry in data.table("units").items():
                fields = FactData(entry, f"{data.where} unit {unit}")
                unit_globs = WorkspaceGlobs(tuple(fields.strings("include")), tuple(fields.strings("exclude")))
                for glob in (*unit_globs.include, *unit_globs.exclude):
                    if len(WILDCARD.findall(glob)) > MAX_GLOB_WILDCARDS:
                        raise BadFact(f"{fields.where} glob {glob!r} has more than {MAX_GLOB_WILDCARDS} wildcards")
                globs[unit] = unit_globs
            return globs

        return self._get(name, parse)

    def languages(self, name: str) -> dict[str, frozenset[str]] | None:
        return self._get(name, lambda data: data.string_sets("files"))

    def files(self, name: str) -> frozenset[str] | None:
        return self._get(name, lambda data: frozenset(data.strings("files")))

    def consumers(self, name: str) -> dict[str, tuple[str, ...]] | None:
        """Each path with the files that consume it. A key or a consumer that is no repo path makes it unknown, since
        it would match no file and drop a claim."""

        def parse(data: FactData) -> dict[str, tuple[str, ...]]:
            consumers = {}
            for path, files in data.string_lists("consumers").items():
                for entry in (path, *files):
                    if not is_repo_path(entry):
                        raise BadFact(f"{data.where} consumers names {entry!r}, which is no repo path")
                consumers[path] = tuple(files)
            return consumers

        return self._get(name, parse)

    def reached(self, name: str) -> frozenset[str] | None:
        return self._get(name, lambda data: frozenset(data.strings("lanes")))

    def crates_affected(self, name: str) -> tuple[str, ...] | None:
        return self._get(name, lambda data: tuple(data.strings("crates")))

    def problem(self, name: str) -> str:
        """Why the fact reads as unknown to the reader of its kind, or "" when it is known. For a fact in the
        envelope, so not for a `watched` answer, whose halves are known or unknown each on its own."""
        readers = {
            "names": self.names,
            "crates": self.crates,
            "lane_map": self.lane_map,
            "linked": self.linked,
            "globs": self.globs,
            "languages": self.languages,
            "files": self.files,
            "consumers": self.consumers,
            "reached": self.reached,
            "crates_affected": self.crates_affected,
        }
        readers[self.model.evidence[name].kind](name)
        return self.problems.get(name, "")

    def graph(self, name: str) -> Graph:
        """The graph and the watched sets of Hoglint's answer, each None when unknown. The evidence counts as missing
        only when neither half could be read."""
        if name in self._cache:
            return self._cache[name]
        self.read.add(name)
        try:
            graph = self._watched_answer(self.model.evidence[name].file)
        except BadFact as error:
            self.problems[name] = str(error)
            graph = Graph(imports=None, watched=None)
        if graph.imports is None and graph.watched is None:
            self.missing.add(name)
        self._cache[name] = graph
        return graph

    def _watched_answer(self, file: str) -> Graph:
        raw = self._json(file)
        if not isinstance(raw, dict) or raw.get("format") != WATCHED_FORMAT:
            raise BadFact(f"{file} is not format {WATCHED_FORMAT}")
        stamp = raw.get("head")
        if self.head is not None and isinstance(stamp, str) and stamp != self.head:
            raise BadFact(f"{file} describes head {stamp}, not {self.head}")
        halves = WatchedAnswerReader(file, raw).halves()
        imports = None
        if halves.imports is not None:
            imports = {unit: tuple(sorted(imported)) for unit, imported in halves.imports.items()}
        watched = None
        if halves.sets is not None:
            watched = Watched(isolated=halves.sets.isolated, watched=halves.sets.closures)
        return Graph(imports=imports, watched=watched)
