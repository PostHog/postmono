"""Checked-in protoc output, and the .proto file each one was generated from."""

import re

from postmono.paths import is_repo_path
from postmono.readers.checkout import ReaderError, RepoSources

# The names protoc plugins give the files that carry a source header: protoc's Python output, protoc-gen-es and
# protoc-gen-js, and protoc-gen-go. Their gRPC and type stub siblings (`_pb2_grpc.py`, `_pb2.pyi`, `_grpc.pb.go`)
# carry no header, and sit in the same directory as a file that does.
OUTPUT_NAME = re.compile(r"(?:_pb2\.py|_pb\.ts|_pb\.js|(?<!_grpc)\.pb\.go)\Z")
SOURCE_HEADER = re.compile(r"^(?:#|//) source: (\S+\.proto)\s*$|@generated from file (\S+\.proto)", re.MULTILINE)
# Each plugin writes the header near the top of the file.
HEADER_LINES = 20


class ProtocOutputs:
    """Reads which tracked files protoc generated from which .proto file, from the header each output carries."""

    def __init__(self, sources: RepoSources) -> None:
        self.sources = sources

    def _source(self, output: str) -> str:
        head = "\n".join(self.sources.text(output).split("\n")[:HEADER_LINES])
        match = SOURCE_HEADER.search(head)
        if match is None:
            raise ReaderError(f"{output} is named as protoc output but names no source .proto in its header")
        return match.group(1) or match.group(2)

    @staticmethod
    def _join(root: str, source: str) -> str:
        """The source under the root, as a repo path. `""` and `.` are the repo root."""
        return source if root in ("", ".") else f"{root}/{source}"

    def _place(self, output: str, source: str, roots: tuple[str, ...]) -> str | None:
        """The source as a repo path, or None when no tracked file has its name, so the checkout does not hold it. A
        generator run with another include path names the source relative to that path, so a source that a tracked
        file ends with but no root holds raises rather than drop the file it generated."""
        tracked = self.sources.tracked_set()
        if not is_repo_path(source):
            raise ReaderError(f"{output} names the source {source}, which is no relative path")
        places = [place for place in (self._join(root, source) for root in roots) if place in tracked]
        if len(places) == 1:
            return places[0]
        if places or any(path == source or path.endswith(f"/{source}") for path in tracked):
            raise ReaderError(f"{output} names the source {source}, which is no tracked file under exactly one root")
        return None

    def by_source(self, roots: tuple[str, ...]) -> dict[str, list[str]]:
        """Each .proto file under `roots` that a tracked output names, with those outputs in git's order. An output whose
        source the checkout does not hold is left out, since no change to the checkout reaches it through a .proto."""
        outputs: dict[str, list[str]] = {}
        for path in self.sources.tracked():
            if not OUTPUT_NAME.search(path):
                continue
            source = self._place(path, self._source(path), roots)
            if source is not None:
                outputs.setdefault(source, []).append(path)
        return outputs
