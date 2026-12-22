"""The envelope around an evidence file: revision stamps and an atomic write.

A producer writes a plain answer, and a stamp step wraps every answer here, so no producer carries stamping code.
`pick` compares `base` and `head` with the revisions it diffed (see Stamps in REFERENCE.md), so a file left from another
revision reads as missing. The file appears only once its bytes are complete, so a stamp step that fails or is killed
while it writes leaves no file, which also reads as missing.
"""

import os
import re
import sys
import json
from pathlib import Path
from typing import Any

# A full commit id: SHA-1 or SHA-256 object format. An abbreviated id or a ref name could match another revision.
FULL_SHA = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
STAMPS = ("base", "head")


class EnvelopeError(ValueError):
    pass


def require_commit_id(name: str, value: str) -> None:
    if not FULL_SHA.fullmatch(value):
        raise EnvelopeError(f"{name} {value!r} is not a full commit id")


def write_atomically(path: Path, text: str) -> None:
    """Writes `text` to `path` through a temporary file in the same directory, since os.replace is atomic only inside
    one filesystem."""
    temporary = path.with_name(f".{path.name}.tmp-{os.getpid()}")
    try:
        with temporary.open("w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def write_answer(path: Path, answer: dict[str, Any]) -> None:
    # A producer killed mid-write leaves a truncated file, which never parses as a JSON object, so the stamp step
    # skips it and the evidence reads as missing.
    path.write_text(json.dumps(answer, indent=2, sort_keys=True) + "\n")


class StampedEvidenceWriter:
    """Writes one producer's evidence file, stamped with the revisions it describes."""

    def __init__(self, base: str, head: str) -> None:
        require_commit_id("base", base)
        require_commit_id("head", head)
        self.base = base
        self.head = head

    def stamped(self, data: dict[str, Any]) -> dict[str, Any]:
        for key in STAMPS:
            if key in data:
                raise EnvelopeError(f"the evidence already sets {key}; only the writer stamps it")
        return {**data, "base": self.base, "head": self.head}

    def write(self, path: Path, data: dict[str, Any]) -> None:
        """Writes the stamped data to `path`. The data is serialized first, so a value JSON cannot hold leaves nothing
        behind."""
        write_atomically(path, json.dumps(self.stamped(data), indent=2, sort_keys=True) + "\n")


class AnswerStamper:
    """Stamps every plain answer in one directory into the evidence directory, under the same file name.

    It removes the evidence file of an answer it skips, but cannot know of an answer a producer never wrote, so the
    evidence directory must be fresh for each run.

    An answer that cannot be stamped is skipped and leaves no evidence file. Missing evidence widens the plan, so a
    skip can only make the plan run more.
    """

    def __init__(self, writer: StampedEvidenceWriter, answers: Path, evidence: Path) -> None:
        self.writer = writer
        self.answers = answers
        self.evidence = evidence

    def _read(self, path: Path) -> dict[str, Any] | None:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            sys.stderr.write(f"stamp: skipping {path.name}, which is no readable JSON: {error}\n")
            return None
        if not isinstance(data, dict):
            sys.stderr.write(f"stamp: skipping {path.name}, which is no JSON object\n")
            return None
        return data

    def stamp_all(self) -> list[str]:
        """Returns the names of the evidence files it wrote."""
        written: list[str] = []
        for path in sorted(self.answers.glob("*.json")):
            target = self.evidence / path.name
            data = self._read(path)
            if data is None:
                target.unlink(missing_ok=True)
                continue
            try:
                self.writer.write(target, data)
            except EnvelopeError as error:
                sys.stderr.write(f"stamp: skipping {path.name}: {error}\n")
                # A file left from an earlier run with the same stamps would read as this run's answer.
                target.unlink(missing_ok=True)
                continue
            written.append(path.name)
        return written
