"""Contract between mail polling and a user-supplied spam classifier."""

from dataclasses import dataclass
from math import isfinite
import re
from typing import Protocol

MODEL_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,47}")


def finite(value):
    return type(value) in (int, float) and isfinite(value)


class UnclassifiableMessage(Exception):
    """The classifier cannot parse or score this particular message."""


@dataclass(frozen=True)
class Classification:
    is_spam: bool
    score: float | None = None

    def __post_init__(self):
        if type(self.is_spam) is not bool or (self.score is not None and not finite(self.score)):
            raise ValueError("invalid classification")


class SpamClassifier(Protocol):
    model_id: str

    def classify(self, raw_email: bytes) -> Classification:
        """Return a decision, or raise UnclassifiableMessage for an unusable message."""
        ...


def validate_classifier(classifier):
    model_id = getattr(classifier, "model_id", None)
    if (not isinstance(model_id, str)
            or not MODEL_ID.fullmatch(model_id)
            or not callable(getattr(classifier, "classify", None))):
        raise ValueError("invalid classifier")
    return model_id
