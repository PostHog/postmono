import re
from collections.abc import Callable, Iterable
from functools import cache
from pathlib import PurePosixPath

WILDCARDS = ("*", "?", "[")


def is_literal(pattern: str) -> bool:
    return not any(wildcard in pattern for wildcard in WILDCARDS)


@cache
def literal_start(pattern: str) -> str:
    """The text in front of the pattern's first wildcard. Every path the pattern matches starts with it."""
    return re.split(r"[*?[]", pattern, maxsplit=1)[0]


class GlobSet:
    """Repo-relative path globs. `**` spans directories, and the last pattern that matches a path decides, as in
    .gitignore: a `!` pattern removes what earlier ones matched, and a later plain pattern adds it back.

    `literal_paths` are paths, not globs: each matches only itself, even with glob characters in its name, and they
    count as coming after every pattern, so no `!` pattern removes them.
    """

    def __init__(self, patterns: list[str] | tuple[str, ...], literal_paths: Iterable[str] = ()) -> None:
        self.patterns = tuple(patterns)
        self.include = tuple(pattern for pattern in self.patterns if not pattern.startswith("!"))
        self.literal_paths = frozenset(str(PurePosixPath(path)) for path in literal_paths)
        # Matching every pattern is slow for thousands of literal paths. Without a `!` pattern the order of the
        # patterns cannot change the answer, so literal patterns become a set lookup and only wildcards are matched.
        self.ordered = len(self.include) < len(self.patterns)
        # Each literal pattern by its normalized spelling, so a match can name the pattern as the policy wrote it.
        self.literal_patterns = {
            str(PurePosixPath(pattern)): pattern for pattern in self.include if is_literal(pattern)
        }
        self.wildcard_patterns = tuple(pattern for pattern in self.include if not is_literal(pattern))

    def matching_pattern(self, path: str) -> str | None:
        """The pattern that decides that `path` matches, or None when it does not match. A literal path names
        itself."""
        candidate = PurePosixPath(path)
        if str(candidate) in self.literal_paths:
            return str(candidate)
        if not self.ordered:
            if str(candidate) in self.literal_patterns:
                return self.literal_patterns[str(candidate)]
            for pattern in self.wildcard_patterns:
                if candidate.full_match(pattern):
                    return pattern
            return None
        matched = None
        for pattern in self.patterns:
            if pattern.startswith("!"):
                if candidate.full_match(pattern[1:]):
                    matched = None
            elif candidate.full_match(pattern):
                matched = pattern
        return matched

    def match(self, path: str) -> bool:
        return self.matching_pattern(path) is not None

    def __bool__(self) -> bool:
        return bool(self.include or self.literal_paths)


class GlobOverlap:
    """Whether one path can match two globs.

    A `[...]` class counts as any one character, so the answer can be yes when no path fits both, never no when
    one does. That keeps `postmono check` from refusing a glob that some admitted path matches.
    """

    def __init__(self, left: str, right: str) -> None:
        self.left = left
        self.right = right

    def exists(self) -> bool:
        return self._walk(self.left.split("/"), self.right.split("/"), "**", self._names_overlap)

    def _names_overlap(self, left: str, right: str) -> bool:
        return self._walk(self._tokens(left), self._tokens(right), "*", self._characters_overlap)

    def _characters_overlap(self, left: str, right: str) -> bool:
        return left == right or "?" in (left, right)

    def _tokens(self, name: str) -> list[str]:
        tokens: list[str] = []
        index = 0
        while index < len(name):
            end = -1
            if name[index] == "[":
                # As in fnmatch, a `]` right after the opening `[` or `[!` is a member of the class, not its end.
                first = index + 2 if name[index + 1 : index + 2] == "!" else index + 1
                if name[first : first + 1] == "]":
                    first += 1
                end = name.find("]", first)
            if end != -1:
                tokens.append("?")
                index = end + 1
                continue
            tokens.append(name[index])
            index += 1
        return tokens

    def _walk(self, left: list[str], right: list[str], star: str, overlap: Callable[[str, str], bool]) -> bool:
        """Matches two token lists where `star` stands for any run of tokens, like two wildcard patterns."""

        @cache
        def step(i: int, j: int) -> bool:
            if i == len(left) and j == len(right):
                return True
            if i < len(left) and left[i] == star:
                return step(i + 1, j) or (j < len(right) and step(i, j + 1))
            if j < len(right) and right[j] == star:
                return step(i, j + 1) or (i < len(left) and step(i + 1, j))
            if i == len(left) or j == len(right):
                return False
            return overlap(left[i], right[j]) and step(i + 1, j + 1)

        return step(0, 0)


class GlobContainment:
    """Whether every path that `inner` matches, `outer` matches too, with `**` spanning directories as in GlobSet.

    It answers yes only when it can show it, so a no can be wrong but a yes cannot. It does not read a `[...]` class in
    `outer`, nor a `**` inside a name, and answers no for them.
    """

    CLASS = "[]"

    def __init__(self, outer: str, inner: str) -> None:
        self.outer = outer
        self.inner = inner

    def _tokens(self, name: str) -> list[str] | None:
        """The characters of a name, with a `[...]` class as one token. None for a class that does not close."""
        tokens: list[str] = []
        index = 0
        while index < len(name):
            if name[index] != "[":
                tokens.append(name[index])
                index += 1
                continue
            # As in fnmatch, a `]` right after the opening `[` or `[!` is a member of the class, not its end.
            first = index + 2 if name[index + 1 : index + 2] == "!" else index + 1
            if name[first : first + 1] == "]":
                first += 1
            end = name.find("]", first)
            if end == -1:
                return None
            tokens.append(self.CLASS)
            index = end + 1
        return tokens

    def _name_contains(self, outer: str, inner: str) -> bool:
        outer_tokens, inner_tokens = self._tokens(outer), self._tokens(inner)
        if outer_tokens is None or inner_tokens is None or self.CLASS in outer_tokens:
            return False

        @cache
        def step(i: int, j: int) -> bool:
            if i == len(outer_tokens):
                return j == len(inner_tokens)
            if outer_tokens[i] == "*":
                return step(i + 1, j) or (j < len(inner_tokens) and step(i, j + 1))
            if j == len(inner_tokens) or inner_tokens[j] == "*":
                return False
            if outer_tokens[i] == "?":
                return step(i + 1, j + 1)
            return outer_tokens[i] == inner_tokens[j] and step(i + 1, j + 1)

        return step(0, 0)

    def holds(self) -> bool:
        outer, inner = self.outer.split("/"), self.inner.split("/")
        if any("**" in name and name != "**" for name in (*outer, *inner)):
            return False

        @cache
        def step(i: int, j: int) -> bool:
            if i == len(outer):
                return j == len(inner)
            if outer[i] == "**" and i == len(outer) - 1:
                # A trailing `**` matches one or more segments, and so does any rest of `inner` that is not empty.
                return j < len(inner)
            if outer[i] == "**":
                return step(i + 1, j) or (j < len(inner) and step(i, j + 1))
            if j == len(inner) or inner[j] == "**":
                return False
            return self._name_contains(outer[i], inner[j]) and step(i + 1, j + 1)

        return step(0, 0)
