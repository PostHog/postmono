"""Path globs in the dialects that CI path filters read them in, one class per dialect.

- `PicomatchGlob`: picomatch with `dot: true`, which `dorny/paths-filter` and its copies run. `*`, `**`, `?`, `[...]`,
  `{a,b}` and the extglob groups `!(...)`, `@(...)`, `?(...)`, `*(...)` and `+(...)`. A brace group without a comma,
  such as `{app}`, is literal text. So is a range such as `{1..3}`, which picomatch reads as a class, so such a glob
  matches less here than in the action.
- `GithubGlob`: GitHub's filter pattern syntax for workflow trigger `paths` and `paths-ignore`. `*`, `**`, `[...]`, `?`
  and `+`, where `?` makes the character before it optional and `+` repeats it, and braces and parentheses are literal
  characters. So a trigger glob such as `a/{b,c}/**` matches no real path. See
  https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-syntax#filter-pattern-cheat-sheet
- `RustGlob`: the Rust `globset` crate with its default options. `*` and `?` also match `/`, `**` is recursive at a
  segment boundary, `{a,b}` does not nest, and a backslash escapes the next character.

The policy's own globs read as `postmono.globs.GlobSet` reads them, which is none of these.
"""

import re
import math
import itertools
from functools import lru_cache
from pathlib import PurePosixPath

from postmono.inputs import InputError

# Characters that make a segment a wildcard in some dialect. `anchor` stops at any of them, so it never takes a
# character that one dialect reads literally for part of a fixed path.
SPECIAL_CHARACTERS = frozenset("*?[]{}()+")
EXTGLOB_PREFIXES = frozenset("!@?*+")
BRACE_GROUP = re.compile(r"\{([^{}]*,[^{}]*)\}")
EXTGLOB_GROUP = re.compile(r"[!@?*+]\(")
# Picomatch's test for a class that only a regex can read, which then does not also match its own text.
REGEX_CHARACTERS = re.compile(r"(?:^|[^\\])[-*+?.^${}(|)[\]]")
# A glob can come from the change under check, so brace expansion has a budget of generated alternatives.
MAX_BRACE_EXPANSIONS = 256


def is_negated(glob: str) -> bool:
    """A leading `!` that negates the whole glob, not an extglob group such as `!(a|b)`."""
    return glob.startswith("!") and not glob.startswith("!(")


def anchor(glob: str) -> str:
    """The fixed leading path of `glob`, up to its first segment with a special character, or `""` when its first
    segment already has one. Every dialect reads a segment without a special character as a literal name."""
    literal: list[str] = []
    for segment in glob.removeprefix("./").strip("/").split("/"):
        if any(character in SPECIAL_CHARACTERS for character in segment):
            break
        literal.append(segment)
    return "/".join(literal)


def rebase(base: str, glob: str) -> str | None:
    """`glob`, written relative to the directory `base`, as a repo path. None when it leaves the repo."""
    parts: list[str] = []
    for part in PurePosixPath(base, glob).parts:
        if part == "..":
            if not parts:
                return None
            parts.pop()
        elif part != ".":
            parts.append(part)
    return "/".join(parts)


class Braces:
    """The `{a,b}` groups of one glob, as picomatch and globset expand them."""

    def __init__(self, glob: str) -> None:
        self.glob = glob

    def expand(self) -> list[str]:
        """`a/{b,c}/**` as `a/b/**` and `a/c/**`, innermost groups first, so nested groups work.

        All groups share one budget of generated alternatives, duplicates included. A glob over it comes back whole.
        """
        pending = [self.glob]
        expanded: list[str] = []
        generated = 0
        while pending:
            current = pending.pop()
            match = BRACE_GROUP.search(current)
            if match is None:
                if current not in expanded:
                    expanded.append(current)
                continue
            options = match.group(1).split(",")
            generated += len(options)
            if generated > MAX_BRACE_EXPANSIONS:
                return [self.glob]
            head, tail = current[: match.start()], current[match.end() :]
            pending.extend(head + option + tail for option in reversed(options))
        return expanded

    def matrix(self) -> list[tuple[tuple[str, ...], str]]:
        """Every combination of the glob's brace options, each with the option it picked from each group.

        A glob without groups, with nested groups or with more combinations than the budget comes back whole, with no
        picks.
        """
        whole: list[tuple[tuple[str, ...], str]] = [((), self.glob)]
        groups = list(BRACE_GROUP.finditer(self.glob))
        if not groups:
            return whole
        options = [group.group(1).split(",") for group in groups]
        if math.prod(len(choices) for choices in options) > MAX_BRACE_EXPANSIONS:
            return whole
        matrix: list[tuple[tuple[str, ...], str]] = []
        for picks in itertools.product(*options):
            parts: list[str] = []
            end = 0
            for group, pick in zip(groups, picks):
                parts += [self.glob[end : group.start()], pick]
                end = group.end()
            text = "".join([*parts, self.glob[end:]])
            if BRACE_GROUP.search(text) is not None:
                return whole
            matrix.append((picks, text))
        return matrix


class _PicomatchTranslator:
    """Turns one picomatch glob into a regex, one character at a time. `stop` holds the characters that end the
    group being read, such as `}` and `,` inside braces."""

    def __init__(self, glob: str) -> None:
        self.glob = glob
        self.pos = 0

    def _ends_segment(self, index: int, stop: str) -> bool:
        return index >= len(self.glob) or self.glob[index] == "/" or self.glob[index] in stop

    def _globstar(self, stop: str) -> str:
        # Picomatch reads a `**` after the `|` of a group, as in `@(a|**)`, as a `*` that stays inside one directory.
        at_segment_start = self.pos == 0 or self.glob[self.pos - 1] in "/{,("
        self.pos += 2
        # A `**` that is not a whole segment, as in `src/**.py`, stays inside one directory.
        if not at_segment_start or not self._ends_segment(self.pos, stop):
            return "[^/]*"
        if self.glob[self.pos : self.pos + 1] == "/":
            # `**/` matches zero or more whole directories.
            self.pos += 1
            return "(?:[^/]+/)*"
        return ".*"

    def _char_class(self) -> str:
        end = self.glob.find("]", self.pos + 2)
        if end == -1:
            self.pos += 1
            return re.escape("[")
        # Picomatch negates a class with `^` only; a leading `!` is one more character of the class, as in a regex.
        body = self.glob[self.pos + 1 : end]
        self.pos = end + 1
        if REGEX_CHARACTERS.search(body):
            return f"[{body}]"
        # A class of plain characters, such as the `[id]` of a route directory, also matches its own text.
        return f"(?:{re.escape(f'[{body}]')}|[{body}])"

    def _alternation(self, open_char: str, close_char: str, separator: str) -> str:
        start = self.pos
        self.pos += 1
        options: list[str] = []
        while True:
            options.append(self.translate(stop=close_char + separator))
            if self.pos >= len(self.glob):
                # No closing bracket, so the opening one was a literal character.
                self.pos = start + 1
                return re.escape(open_char)
            if self.glob[self.pos] == close_char and open_char == "{" and len(options) == 1:
                # Picomatch reads a brace group without a comma, such as `{app}`, as literal text.
                self.pos = start + 1
                return re.escape(open_char)
            if self.glob[self.pos] == close_char:
                self.pos += 1
                return f"(?:{'|'.join(options)})"
            self.pos += 1

    def _negated_extglob(self, group: str, inner: str) -> str:
        """`!(inner)` as picomatch reads it. It excludes any text at its place that starts with a match of `inner`.
        At the end of the glob, or when `inner` crosses a `/`, it excludes only a match that runs to the end of the
        path. When `inner` has a `*` and only an extension such as `.js` follows, it excludes a match followed by
        that extension."""
        rest = self.glob[self.pos :]
        crosses = len(inner) > 1 and "/" in inner
        star = ".*?" if crosses else "[^/]*?"
        if crosses or not rest.strip(")"):
            return f"(?:(?!(?:{group})\\Z){star})"
        if "*" in inner and re.fullmatch(r"\.[^\\/.]+", rest):
            return f"(?:(?!(?:{group}){re.escape(rest)}){star})"
        return f"(?:(?!(?:{group})){star})"

    def _extglob(self, kind: str) -> str:
        start = self.pos
        self.pos += 1
        group = self._alternation("(", ")", "|")
        if group == re.escape("("):
            return re.escape(kind) + group
        if kind == "@":
            return group
        if kind in "?*+":
            return f"{group}{kind}"
        return self._negated_extglob(group, self.glob[start + 1 : self.pos - 1])

    def translate(self, stop: str = "") -> str:
        out: list[str] = []
        after_star = False
        while self.pos < len(self.glob):
            char = self.glob[self.pos]
            if char in stop:
                return "".join(out)
            next_char = self.glob[self.pos + 1] if self.pos + 1 < len(self.glob) else ""
            if char in EXTGLOB_PREFIXES and next_char == "(":
                out.append(self._extglob(char))
            elif char == "/" and not stop and self.glob[self.pos :] == "/**" and not after_star:
                # A trailing `/**` also matches the directory it hangs from, as in picomatch, unless a `*` stands right
                # before it: picomatch's `src/*/**` needs a file inside a directory of `src`.
                out.append("(?:/.*)?")
                self.pos += 3
            elif char == "*" and next_char == "*":
                out.append(self._globstar(stop))
            elif char == "*":
                out.append("[^/]*")
                self.pos += 1
            elif char == "?":
                out.append("[^/]")
                self.pos += 1
            elif char == "\\" and next_char:
                out.append(re.escape(next_char))
                self.pos += 2
            elif char == "[":
                out.append(self._char_class())
            elif char == "{":
                out.append(self._alternation("{", "}", ","))
            elif char == "(":
                # A bare group reads as `@(...)`; one that does not close is a literal `(`.
                out.append(self._alternation("(", ")", "|"))
            else:
                out.append(re.escape(char))
                self.pos += 1
            after_star = char == "*" and next_char != "("
        return "".join(out)


class _GithubTranslator:
    """Turns one GitHub filter pattern into a regex. `?` and `+` apply to the token before them."""

    def __init__(self, glob: str) -> None:
        self.glob = glob
        self.pos = 0

    def _globstar(self) -> str:
        at_segment_start = self.pos == 0 or self.glob[self.pos - 1] == "/"
        self.pos += 2
        if at_segment_start and self.glob[self.pos : self.pos + 1] == "/":
            self.pos += 1
            return "(?:.*/)?"
        return ".*"

    def translate(self) -> str:
        tokens: list[str] = []
        while self.pos < len(self.glob):
            char = self.glob[self.pos]
            next_char = self.glob[self.pos + 1] if self.pos + 1 < len(self.glob) else ""
            if char in "?+" and tokens:
                tokens[-1] = f"(?:{tokens[-1]}){char}"
                self.pos += 1
            elif char == "\\" and next_char:
                tokens.append(re.escape(next_char))
                self.pos += 2
            elif char == "*" and next_char == "*":
                tokens.append(self._globstar())
            elif char == "*":
                tokens.append("[^/]*")
                self.pos += 1
            elif char == "[" and "]" in self.glob[self.pos + 2 :]:
                end = self.glob.index("]", self.pos + 2)
                tokens.append(f"[{self.glob[self.pos + 1 : end]}]")
                self.pos = end + 1
            else:
                tokens.append(re.escape(char))
                self.pos += 1
        return "".join(tokens)


class _RustTranslator:
    """Turns one globset pattern into a regex, with `literal_separator` off as in `Glob::new`."""

    def __init__(self, glob: str) -> None:
        self.glob = glob
        self.pos = 0

    def _globstar(self) -> str:
        at_segment_start = self.pos == 0 or self.glob[self.pos - 1] == "/"
        self.pos += 2
        if at_segment_start and self.glob[self.pos : self.pos + 1] == "/":
            self.pos += 1
            return "(?:.*/)?"
        return ".*"

    def translate(self) -> str:
        out: list[str] = []
        in_braces = False
        while self.pos < len(self.glob):
            char = self.glob[self.pos]
            next_char = self.glob[self.pos + 1] if self.pos + 1 < len(self.glob) else ""
            if char == "\\" and next_char:
                out.append(re.escape(next_char))
                self.pos += 2
            elif char == "*" and next_char == "*":
                out.append(self._globstar())
            elif char == "*":
                out.append(".*")
                self.pos += 1
            elif char == "?":
                out.append(".")
                self.pos += 1
            elif char == "[" and "]" in self.glob[self.pos + 2 :]:
                end = self.glob.index("]", self.pos + 2)
                body = self.glob[self.pos + 1 : end]
                out.append(f"[^{body[1:]}]" if body.startswith("!") else f"[{body}]")
                self.pos = end + 1
            elif char == "{" and not in_braces:
                in_braces = True
                out.append("(?:")
                self.pos += 1
            elif char == "," and in_braces:
                out.append("|")
                self.pos += 1
            elif char == "}" and in_braces:
                in_braces = False
                out.append(")")
                self.pos += 1
            else:
                out.append(re.escape(char))
                self.pos += 1
        return "".join(out)


def _compiled(glob: str, regex: str) -> re.Pattern[str]:
    """The regex of `glob`. A glob such as `src/[z-a]/**`, whose class has no valid range, is an input error: the
    action matches no path with it, so it would gate nothing."""
    try:
        return re.compile(regex)
    except re.error as error:
        raise InputError(f"cannot read the glob {glob!r}: {error}") from error


@lru_cache(maxsize=4096)
def _picomatch_regex(glob: str) -> re.Pattern[str]:
    return _compiled(glob, _PicomatchTranslator(glob).translate())


@lru_cache(maxsize=4096)
def _github_regex(glob: str) -> re.Pattern[str]:
    return _compiled(glob, _GithubTranslator(glob).translate())


@lru_cache(maxsize=4096)
def _rust_regex(glob: str) -> re.Pattern[str]:
    return _compiled(glob, _RustTranslator(glob).translate())


class PicomatchGlob:
    """One glob as a paths-filter action reads it."""

    def __init__(self, glob: str) -> None:
        self.glob = glob

    def match(self, path: str) -> bool:
        """Whether the glob matches the repo path. A `!` negation matches nothing: the caller decides what it removes."""
        if is_negated(self.glob):
            return False
        glob = self.glob.removeprefix("./")
        # Picomatch matches a path that spells the glob exactly before it reads any special character.
        if path == glob:
            return True
        return _picomatch_regex(glob).fullmatch(path) is not None

    def reads_as_globset(self) -> bool:
        """Whether `postmono.globs.GlobSet` reads the glob as picomatch does: no class, escape, brace, group or
        negation, and no empty segment, such as a trailing `/`, which picomatch matches with no file. Only such a glob
        can be compared with the policy's globs by their text. Picomatch still matches more with a trailing `/**`,
        which also matches its directory."""
        if is_negated(self.glob) or "" in self.glob.split("/"):
            return False
        return not any(character in self.glob for character in "[]{}()\\")


class GithubGlob:
    """One workflow trigger glob as GitHub reads it."""

    def __init__(self, glob: str) -> None:
        self.glob = glob

    def match(self, path: str) -> bool:
        """Whether the glob matches the repo path. A `!` negation matches nothing: the caller decides what it removes."""
        if self.glob.startswith("!"):
            return False
        return _github_regex(self.glob).fullmatch(path) is not None

    def unsupported(self) -> str | None:
        """Why GitHub cannot read the glob the way picomatch does, or None when it can."""
        if BRACE_GROUP.search(self.glob):
            return "GitHub trigger paths do not expand braces; list each path"
        if EXTGLOB_GROUP.search(self.glob):
            return "GitHub trigger paths have no extglob groups; list each path"
        return None


class RustGlob:
    """One glob as the Rust `globset` crate's `Glob::new` reads it."""

    def __init__(self, glob: str) -> None:
        self.glob = glob

    def match(self, path: str) -> bool:
        return _rust_regex(self.glob).fullmatch(path) is not None
