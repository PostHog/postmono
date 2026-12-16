"""A line reader for pnpm-lock.yaml and pnpm-workspace.yaml. It uses regular expressions, so it needs no YAML parser,
and keeps the JavaScript semantics of the producer it was ported from (see `postmono.readers.js`).

It reads two things about one importer, a project the lockfile lists under `importers`: which workspace directories
it links, and which of its dependencies a lockfile change reaches. Anything it cannot follow is an error or None, and
the caller reads its answer as unknown.
"""

import re
from dataclasses import dataclass, field

from postmono.readers.js import (
    DOT,
    EDGE_QUOTES,
    NOT_WS,
    TRAILING_COMMENT,
    WS,
    NodePath,
    glob_regex,
    js_regex,
    sort_key,
    trim,
    trim_end,
)

ROOT_IMPORTER = "."
RESOLUTION_SECTIONS = frozenset(("importers", "packages", "snapshots", "catalogs"))
BOOT_SECTION = "---"

# The line terminators that survive text.split("\n").
_SPLIT_LEAVES = ("\r", "\u2028", "\u2029")
_TOP = js_regex(rf"\A([^{WS[1:-1]}#][^:]*):{WS}*({DOT}*)\Z")
_KEY = js_regex(rf"\A {{2}}('[^']*'|\"[^\"]*\"|[^{WS[1:-1]}'\"]{DOT}*?):(?:{WS}+({DOT}*))?\Z")
_IMPORTER_DEPENDENCY = js_regex(rf"\A {{6}}({NOT_WS}{DOT}*?):{WS}*\Z")
_EIGHT_SPACES = js_regex(r"\A {8}")
_VERSION = js_regex(rf"\A {{8}}version:{WS}*({DOT}+)\Z")
_SNAPSHOT_GROUP = js_regex(rf"\A {{4}}({NOT_WS}+):{WS}*\Z")
_SNAPSHOT_DEPENDENCY = js_regex(rf"\A {{6}}({NOT_WS}{DOT}*?):{WS}*({DOT}+)\Z")
_QUOTED = js_regex(rf"\A(['\"])({DOT}*)\1\Z")
_STARTS_NON_SPACE = js_regex(rf"\A{NOT_WS}")
_CATALOG = js_regex(r"\Acatalogs?:")
_PACKAGES = js_regex(rf"\Apackages:{WS}*\Z")
_PACKAGE_ITEM = js_regex(rf"\A{WS}+-{WS}+({DOT}+)\Z")
# Each `*`, `**` or `?` is a point where the regex engine can retry a path that does not match, so the work grows by a
# power of the path length per wildcard. A glob with more than this many is unreadable, so the answer is unknown.
MAX_GLOB_WILDCARDS = 2
_WILDCARD = js_regex(r"\*\*?|\?")


class LockfileWalkError(Exception):
    pass


def unquote_key(key: str) -> str:
    match = _QUOTED.search(key)
    return match.group(2) if match else key


@dataclass
class Entry:
    lines: list[str] = field(default_factory=list)


@dataclass
class Section:
    scalar: str
    entries: dict[str, Entry] = field(default_factory=dict)


@dataclass(frozen=True)
class Dependency:
    name: str
    version: str
    lines: tuple[str, ...] = ()


def parse_lockfile(text: str) -> dict[str, Section] | None:
    # pnpm writes no carriage return or Unicode line separator. On a line that has one, the key patterns retry the
    # rest of the line from every colon, which is quadratic, so such a lockfile is unreadable instead.
    if any(terminator in text for terminator in _SPLIT_LEAVES):
        return None
    # pnpm 12 writes a boot document, which pins pnpm itself, ahead of the project's document. It is kept as one
    # section, so a change to the pnpm version that every importer installs with reaches all of them.
    boot, separator, project = text.rpartition("\n---\n")
    sections: dict[str, Section] = {BOOT_SECTION: Section(scalar=boot)} if separator else {}
    section: Section | None = None
    entry: Entry | None = None
    for line in project.split("\n"):
        if not trim(line):
            continue
        top = _TOP.search(line)
        if top:
            section = Section(scalar=top.group(2))
            sections[top.group(1)] = section
            entry = None
            continue
        if section is None:
            return None
        key = _KEY.search(line)
        if key:
            entry = Entry([trim(key.group(2))] if key.group(2) else [])
            section.entries[unquote_key(key.group(1))] = entry
            continue
        if entry is not None:
            entry.lines.append(line)
        else:
            section.entries[line] = Entry()
    return sections


def importer_dependencies(entry: Entry) -> list[Dependency]:
    dependencies = []
    name: str | None = None
    lines: list[str] = []
    for line in entry.lines:
        dependency = _IMPORTER_DEPENDENCY.search(line)
        if dependency:
            name = unquote_key(dependency.group(1))
            lines = [line]
            continue
        if name is not None and _EIGHT_SPACES.search(line):
            lines.append(line)
            version = _VERSION.search(line)
            if version:
                dependencies.append(Dependency(name, unquote_key(trim(version.group(1))), tuple(lines)))
                name = None
    return dependencies


def snapshot_dependencies(entry: Entry) -> list[Dependency]:
    dependencies = []
    group = None
    for line in entry.lines:
        header = _SNAPSHOT_GROUP.search(line)
        if header:
            group = header.group(1)
            continue
        dependency = _SNAPSHOT_DEPENDENCY.search(line)
        if dependency and group in ("dependencies", "optionalDependencies"):
            dependencies.append(Dependency(unquote_key(dependency.group(1)), unquote_key(trim(dependency.group(2)))))
    return dependencies


def snapshot_key(name: str, version: str) -> str:
    at_index = version.find("@", 1)
    paren_index = version.find("(")
    is_alias = at_index > 0 and (paren_index == -1 or at_index < paren_index)
    return version if is_alias else f"{name}@{version}"


def readable_globs(globs: list[str]) -> bool:
    return all(len(_WILDCARD.findall(glob)) <= MAX_GLOB_WILDCARDS for glob in globs)


def link_target(importer: str, version: str) -> str:
    return NodePath.normalize(NodePath.join(importer, version[len("link:") :]))


def parse_workspace_globs(text: str) -> list[str]:
    """The `packages:` list of a pnpm workspace file, as a block sequence; any other shape, a flow sequence such as
    `packages: [a/*]` included, yields no globs. A walk that then meets a linked directory no glob names cannot be
    followed, so a reach answer reads as unknown."""
    globs = []
    in_packages = False
    for raw_line in text.split("\n"):
        line = trim_end(TRAILING_COMMENT.sub("", raw_line, count=1))
        if not trim(line):
            continue
        if _PACKAGES.search(line):
            in_packages = True
            continue
        if not in_packages:
            continue
        item = _PACKAGE_ITEM.search(line)
        if not item:
            break
        globs.append(EDGE_QUOTES.sub("", trim(item.group(1))))
    return globs


class WorkspaceMatcher:
    """compileWorkspaceMatcher: a path is inside the workspace when an ancestor directory matches an include and no
    exclude."""

    def __init__(self, globs: list[str]) -> None:
        self.include = [glob_regex(glob) for glob in globs if not glob.startswith("!")]
        self.exclude = [glob_regex(glob[1:]) for glob in globs if glob.startswith("!")]

    def contains(self, relative_path: str) -> bool:
        if not self.include:
            return False
        segments = relative_path.split("/")
        for depth in range(1, len(segments)):
            directory = "/".join(segments[:depth])
            included = any(pattern.search(directory) for pattern in self.include)
            if included and not any(pattern.search(directory) for pattern in self.exclude):
                return True
        return False


def workspace_without_catalogs(text: str) -> str:
    kept = []
    in_catalog = False
    for line in text.split("\n"):
        if _STARTS_NON_SPACE.search(line):
            in_catalog = bool(_CATALOG.search(line))
        if not in_catalog and trim(line) and not trim(line).startswith("#"):
            kept.append(trim_end(line))
    return "\n".join(kept)


def queue_resolution(dependency: Dependency, from_importer: str, importers: list[str], snapshots: list[str]) -> None:
    """Queues what a dependency resolves to: the workspace importer it links, or its snapshot."""
    if dependency.version.startswith("link:"):
        importers.append(link_target(from_importer, dependency.version))
        return
    snapshots.append(snapshot_key(dependency.name, dependency.version))


class Fingerprints:
    """Each dependency of an importer with everything it resolves to, so two lockfiles compare per dependency."""

    def __init__(self, lockfile: dict[str, Section], workspace: WorkspaceMatcher) -> None:
        self.lockfile = lockfile
        self.workspace = workspace

    def _is_member(self, importer: str) -> bool:
        return self.workspace.contains(f"{importer}/package.json")

    def _fingerprint(self, dependency: Dependency, from_importer: str) -> str:
        importers = self.lockfile["importers"]
        snapshots = self.lockfile["snapshots"]
        packages = self.lockfile["packages"]
        parts = ["\n".join(dependency.lines)]
        pending_importers: list[str] = []
        pending_snapshots: list[str] = []
        queue_resolution(dependency, from_importer, pending_importers, pending_snapshots)
        seen_importers: set[str] = set()
        seen_snapshots: set[str] = set()
        while pending_importers or pending_snapshots:
            if pending_importers:
                importer = pending_importers.pop()
                if importer in seen_importers:
                    continue
                seen_importers.add(importer)
                entry = importers.entries.get(importer)
                if entry is None:
                    if not self._is_member(importer):
                        raise LockfileWalkError(f"the lockfile links {importer}, which no workspace glob names")
                    parts.append(f"importer:{importer}:")
                    continue
                parts.append(f"importer:{importer}:" + "\n".join(entry.lines))
                for next_dependency in importer_dependencies(entry):
                    queue_resolution(next_dependency, importer, pending_importers, pending_snapshots)
                continue
            key = pending_snapshots.pop()
            if key in seen_snapshots:
                continue
            seen_snapshots.add(key)
            snapshot = snapshots.entries.get(key)
            paren = key.find("(", 1)
            package_entry = packages.entries.get(key[:paren] if paren != -1 else key)
            if snapshot is None or package_entry is None:
                raise LockfileWalkError(f"the lockfile has no entry for {key}")
            parts.append(f"snapshot:{key}:" + "\n".join(snapshot.lines) + "\n" + "\n".join(package_entry.lines))
            for next_dependency in snapshot_dependencies(snapshot):
                if not next_dependency.version.startswith("link:"):
                    pending_snapshots.append(snapshot_key(next_dependency.name, next_dependency.version))
        return "\n\n".join(sorted(parts, key=sort_key))

    def of(self, importer_name: str) -> dict[str, str]:
        entry = self.lockfile["importers"].entries.get(importer_name)
        if entry is None:
            return {}
        return {
            dependency.name: self._fingerprint(dependency, importer_name) for dependency in importer_dependencies(entry)
        }

    def check(self, importer: str) -> None:
        if not all(name in self.lockfile for name in ("importers", "snapshots", "packages")):
            raise LockfileWalkError("the lockfile has no importers, packages or snapshots section")
        if importer not in self.lockfile["importers"].entries:
            raise LockfileWalkError(f"the lockfile has no importer {importer}")


def non_resolution_sections(lockfile: dict[str, Section]) -> list[object]:
    return [
        (name, section.scalar, [(key, entry.lines) for key, entry in section.entries.items()])
        for name, section in lockfile.items()
        if name not in RESOLUTION_SECTIONS
    ]


@dataclass(frozen=True)
class LockfileSide:
    """One revision's pnpm-lock.yaml, parsed, and its pnpm-workspace.yaml text."""

    # None when the text does not parse.
    lockfile: dict[str, Section] | None
    workspace: str


@dataclass(frozen=True)
class ImporterPrints:
    importer: dict[str, str]
    root: dict[str, str]


def importer_prints(lockfile: dict[str, Section], workspace: str, importer: str) -> ImporterPrints:
    """Raises LockfileWalkError when a workspace glob is unreadable, or a dependency of the importer or the root
    importer cannot be followed."""
    globs = parse_workspace_globs(workspace)
    if not readable_globs(globs):
        raise LockfileWalkError(f"a workspace glob has more than {MAX_GLOB_WILDCARDS} wildcards")
    try:
        matcher = WorkspaceMatcher(globs)
    except re.error as error:
        # A `?` keeps its regex meaning, so a valid glob can still be no valid regex.
        raise LockfileWalkError(f"a workspace glob does not compile: {error}") from error
    prints = Fingerprints(lockfile, matcher)
    prints.check(importer)
    return ImporterPrints(importer=prints.of(importer), root=prints.of(ROOT_IMPORTER))


def changed_dependencies(base: dict[str, str], head: dict[str, str]) -> list[str]:
    return [name for name in {**base, **head} if base.get(name) != head.get(name)]


@dataclass(frozen=True)
class LockfileReach:
    """What a lockfile change reaches in one importer: everything that installs from the lockfile, or the importer's
    dependencies whose resolution moved."""

    everything: bool
    packages: tuple[str, ...] = ()


def lockfile_reach(base: LockfileSide, head: LockfileSide, importer: str) -> LockfileReach | None:
    """What the change from `base` to `head` reaches in `importer`, or None when unknown."""
    if workspace_without_catalogs(base.workspace) != workspace_without_catalogs(head.workspace):
        return LockfileReach(everything=True)
    if base.lockfile is None or head.lockfile is None:
        return None
    if non_resolution_sections(base.lockfile) != non_resolution_sections(head.lockfile):
        return LockfileReach(everything=True)
    try:
        base_prints = importer_prints(base.lockfile, base.workspace, importer)
        head_prints = importer_prints(head.lockfile, head.workspace, importer)
    except LockfileWalkError:
        return None
    # A root dependency that the importer also declares is judged by the importer's own entry.
    root_only = [
        name
        for name in changed_dependencies(base_prints.root, head_prints.root)
        if name not in base_prints.importer and name not in head_prints.importer
    ]
    return LockfileReach(
        everything=False,
        packages=tuple(changed_dependencies(base_prints.importer, head_prints.importer) + root_only),
    )


def unchanged_lockfile_reach(head: LockfileSide, importer: str) -> LockfileReach | None:
    """lockfile_reach(head, head, importer) with one walk: for a base with the same bytes nothing moves, but a lockfile that
    cannot be followed is still unknown."""
    if head.lockfile is None:
        return None
    try:
        importer_prints(head.lockfile, head.workspace, importer)
    except LockfileWalkError:
        return None
    return LockfileReach(everything=False)


def workspace_links(lockfile: dict[str, Section] | None, importer: str) -> dict[str, set[str]] | None:
    """Each workspace directory `importer` links, directly or through another linked directory, with the dependency
    names that reach it. None when the lockfile does not parse or lists no such importer."""
    importers = lockfile.get("importers") if lockfile else None
    entry = importers.entries.get(importer) if importers else None
    if importers is None or entry is None:
        return None
    dirs: dict[str, set[str]] = {}
    for dependency in importer_dependencies(entry):
        if not dependency.version.startswith("link:"):
            continue
        pending = [link_target(importer, dependency.version)]
        while pending:
            directory = pending.pop()
            names = dirs.setdefault(directory, set())
            if dependency.name in names:
                continue
            names.add(dependency.name)
            linked = importers.entries.get(directory)
            for next_dependency in importer_dependencies(linked) if linked else []:
                if next_dependency.version.startswith("link:"):
                    pending.append(link_target(directory, next_dependency.version))
    return dirs
