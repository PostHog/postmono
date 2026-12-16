"""What an evidence producer shares: the links answer, which reads only git, and the envelope that stamps an answer
with the revisions it describes.

The names in `__all__` are public, as those of `postmono.adapters` are: a minor release keeps them and what they
answer. REFERENCE.md lists them under "Evidence helpers".
"""

from postmono.evidence.envelope import (
    FULL_SHA,
    AnswerStamper,
    EnvelopeError,
    StampedEvidenceWriter,
    write_answer,
    write_atomically,
)
from postmono.evidence.links import LinkReader

__all__ = [
    "FULL_SHA",
    "AnswerStamper",
    "EnvelopeError",
    "LinkReader",
    "StampedEvidenceWriter",
    "write_answer",
    "write_atomically",
]
