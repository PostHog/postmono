"""The parts of JavaScript's string and path semantics that a reader ported from JavaScript keeps.

A reader ported from a JavaScript producer keeps the semantics its answers were checked against, since a reader that
parses "more correctly" can answer less, and a narrower answer is a rule change that needs its own review. So each
regular expression keeps JavaScript's meaning: `\\s` is JavaScript's whitespace set,
`.` stops at every line terminator, `^` and `$` with the m flag also break at `\\r`, U+2028 and U+2029, and `\\b`
and `\\w` are ASCII. Patterns are compiled with re.ASCII and spell the Unicode parts out.
"""

import os
import re
import json
from pathlib import Path
from typing import Any

# JavaScript's WhiteSpace and LineTerminator code points, which `\s`, trim() and trimEnd() use.
JS_SPACE_CHARS = "\t\n\v\f\r    -     　﻿"
WS = f"[{JS_SPACE_CHARS}]"
NOT_WS = f"[^{JS_SPACE_CHARS}]"
LINE_TERMINATORS = "\n\r  "
# `.` without the s flag.
DOT = f"[^{LINE_TERMINATORS}]"
# `^` and `$` under the m flag.
LINE_START = f"(?:\\A|(?<=[{LINE_TERMINATORS}]))"

# The same set as single characters, with the U+2000 to U+200A range spelled out, for str.strip. A regex trim
# retries the trailing whitespace run from every space in it, which is quadratic on long interior padding.
JS_SPACE_SET = (
    "\t\n\v\f\r \u00a0\u1680" + "".join(map(chr, range(0x2000, 0x200B))) + "\u2028\u2029\u202f\u205f\u3000\ufeff"
)
# A canonical JavaScript array index: ASCII digits without a leading zero. str.isdigit also takes digits such as
# "²", which int() refuses.
_ARRAY_INDEX = re.compile(r"0|[1-9][0-9]*", re.ASCII)
_GLOB_ESCAPE = re.compile(r"[.+^${}()|[\]\\]")
_GLOBSTAR_SLASH = "\0"
_GLOBSTAR = "\1"


def js_regex(pattern: str) -> re.Pattern[str]:
    return re.compile(pattern, re.ASCII)


TRAILING_COMMENT = js_regex(rf"#{DOT}*\Z")
EDGE_QUOTES = js_regex(r"\A['\"]|['\"]\Z")


def entries(directory: Path) -> list[os.DirEntry[str]]:
    """readdirSync's order: libuv sorts entries by their bytes."""
    with os.scandir(directory) as scan:
        return sorted(scan, key=lambda entry: entry.name.encode())


def read_text(path: Path) -> str:
    """readFileSync(path, "utf8"): invalid bytes read as U+FFFD instead of failing."""
    return path.read_bytes().decode("utf-8", errors="replace")


def trim(text: str) -> str:
    return text.strip(JS_SPACE_SET)


def trim_end(text: str) -> str:
    return text.rstrip(JS_SPACE_SET)


def sort_key(text: str) -> bytes:
    """Array.prototype.sort's default order: UTF-16 code units."""
    return text.encode("utf-16-be", "surrogatepass")


def js_sorted(values: object) -> list[str]:
    return sorted(values, key=sort_key)  # type: ignore[call-overload]


def glob_regex(glob: str) -> re.Pattern[str]:
    """A workspace glob as a regex: `**/`, `**` and `*` are wildcards, and every other regex metacharacter but `?` is
    escaped. `?` keeps its regex meaning, because escaping it would change which paths the existing globs match."""
    body = _GLOB_ESCAPE.sub(lambda match: "\\" + match.group(0), glob)
    body = body.replace("**/", _GLOBSTAR_SLASH).replace("**", _GLOBSTAR).replace("*", "[^/]*")
    body = body.replace(_GLOBSTAR_SLASH, f"(?:{DOT}*/)?").replace(_GLOBSTAR, f"{DOT}*")
    return js_regex(f"\\A{body}\\Z")


class NodePath:
    """node:path's posix normalize, join and dirname, which differ from posixpath on trailing slashes and `//`."""

    @staticmethod
    def _normalize_string(path: str, allow_above_root: bool) -> str:
        result = ""
        last_segment_length = 0
        last_slash = -1
        dots = 0
        code = ""
        for index in range(len(path) + 1):
            if index < len(path):
                code = path[index]
            elif code == "/":
                break
            else:
                code = "/"
            if code == "/":
                if last_slash == index - 1 or dots == 1:
                    pass
                elif dots == 2:
                    if len(result) < 2 or last_segment_length != 2 or not result.endswith(".."):
                        if len(result) > 2:
                            last_slash_index = result.rfind("/")
                            if last_slash_index == -1:
                                result = ""
                                last_segment_length = 0
                            else:
                                result = result[:last_slash_index]
                                last_segment_length = len(result) - 1 - result.rfind("/")
                            last_slash = index
                            dots = 0
                            continue
                        if len(result) != 0:
                            result = ""
                            last_segment_length = 0
                            last_slash = index
                            dots = 0
                            continue
                    if allow_above_root:
                        result = f"{result}/.." if result else ".."
                        last_segment_length = 2
                else:
                    segment = path[last_slash + 1 : index]
                    result = f"{result}/{segment}" if result else segment
                    last_segment_length = index - last_slash - 1
                last_slash = index
                dots = 0
            elif code == "." and dots != -1:
                dots += 1
            else:
                dots = -1
        return result

    @classmethod
    def normalize(cls, path: str) -> str:
        if path == "":
            return "."
        is_absolute = path.startswith("/")
        trailing_separator = path.endswith("/")
        result = cls._normalize_string(path, not is_absolute)
        if result == "":
            if is_absolute:
                return "/"
            return "./" if trailing_separator else "."
        if trailing_separator:
            result += "/"
        return f"/{result}" if is_absolute else result

    @classmethod
    def join(cls, *parts: str) -> str:
        joined = "/".join(part for part in parts if part)
        return cls.normalize(joined) if joined else "."

    @staticmethod
    def dirname(path: str) -> str:
        if path == "":
            return "."
        has_root = path.startswith("/")
        end = -1
        matched_slash = True
        for index in range(len(path) - 1, 0, -1):
            if path[index] == "/":
                if not matched_slash:
                    end = index
                    break
            else:
                matched_slash = False
        if end == -1:
            return "/" if has_root else "."
        if has_root and end == 1:
            return "//"
        return path[:end]


def js_object(mapping: dict[str, Any]) -> dict[str, Any]:
    """A dict in the key order JSON.stringify writes a JavaScript object: array-index keys first, ascending."""
    index_keys = sorted((key for key in mapping if _ARRAY_INDEX.fullmatch(key) and int(key) < 2**32 - 1), key=int)
    return {
        **{key: mapping[key] for key in index_keys},
        **{key: value for key, value in mapping.items() if key not in index_keys},
    }


def stringify(value: Any) -> str:
    """JSON.stringify's bytes: no spaces, non-ASCII characters as they are."""
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False)
