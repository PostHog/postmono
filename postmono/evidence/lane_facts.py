"""Writes the lane facts `postmono lanes` reads, with the file name and the kind that `[lanes.evidence]` gives each."""

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

from postmono.config import ConfigError
from postmono.evidence.envelope import EnvelopeError, require_commit_id, write_atomically
from postmono.lane_facts import DIFF_KINDS, FORMAT, LaneFacts
from postmono.lanes_model import LaneEvidence, LaneModelReader
from postmono.readers.checkout import ReaderError


class LaneFactWriter:
    """Writes one producer's lane facts into `out_dir`, stamped with the revisions they describe.

    A fact that cannot be read, or whose data `postmono lanes` would refuse, is written as incomplete, which reads as
    unknown and claims more lanes. A call the policy does not allow for raises EnvelopeError instead, since it is a
    mistake in the producer and not in the checkout.
    """

    def __init__(self, policy: Path, out_dir: Path, *, producer: str, head: str, base: str | None = None) -> None:
        require_commit_id("head", head)
        if base is not None:
            require_commit_id("base", base)
        try:
            self.model = LaneModelReader(policy).read()
        except ConfigError as error:
            raise EnvelopeError(f"the policy names no lane facts: {error}") from error
        self.out_dir = out_dir
        self.producer = producer
        self.head = head
        self.base = base

    def _evidence(self, name: str) -> LaneEvidence:
        evidence = self.model.evidence.get(name)
        if evidence is None:
            raise EnvelopeError(f"[lanes.evidence] has no {name!r}")
        if evidence.kind == "watched":
            raise EnvelopeError(f"lane evidence {name!r} is a watched answer, which has a format of its own")
        if evidence.kind in DIFF_KINDS and self.base is None:
            raise EnvelopeError(f"lane evidence {name!r} compares two commits, so it needs a base")
        return evidence

    def _write(self, evidence: LaneEvidence, data: dict[str, Any] | None, problems: list[str]) -> None:
        envelope = {
            "format": FORMAT,
            "kind": evidence.kind,
            "producer": self.producer,
            "head": self.head,
            # The other kinds describe the head tree alone.
            "base": self.base if evidence.kind in DIFF_KINDS else None,
            "complete": not problems,
            "problems": problems,
            "data": data,
        }
        text = json.dumps(envelope, indent=1, sort_keys=True) + "\n"
        self.out_dir.mkdir(parents=True, exist_ok=True)
        write_atomically(self.out_dir / evidence.file, text)

    def _write_unknown(self, evidence: LaneEvidence, problem: str) -> str:
        self._write(evidence, None, [problem])
        return problem

    def write(self, name: str, read: Callable[[], dict[str, Any]]) -> str:
        """Writes the fact `name` with the data `read` returns. Returns why the fact is unknown, or "" when it is
        known. `read` says with ReaderError that it cannot answer; a file it cannot open or decode counts too."""
        evidence = self._evidence(name)
        try:
            data = read()
        except (ReaderError, OSError, UnicodeDecodeError) as error:
            return self._write_unknown(evidence, str(error) or type(error).__name__)
        try:
            self._write(evidence, data, [])
        except (TypeError, ValueError) as error:
            return self._write_unknown(evidence, f"{evidence.file} data is no JSON: {error}")
        # Read back as `postmono lanes` reads it. Until a refused file is replaced it reads as unknown anyway.
        facts = LaneFacts(self.model, self.out_dir, self.head, self.base, require_stamps=True)
        problem = facts.problem(name)
        return self._write_unknown(evidence, problem) if problem else ""
