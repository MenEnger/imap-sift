"""Linear CPU inference. Only versioned JSON is accepted, never pickle."""

from collections import Counter
from dataclasses import dataclass
from email.errors import MessageError
from hashlib import sha256
import json
from math import isfinite
from pathlib import Path
import re

from .classifier import Classification, MODEL_ID, UnclassifiableMessage, finite
from .features import STRUCTURED, extract

FORMAT = "nbsvm-char-binary-body-v1"
FIELDS = ("sender", "subject", "body", "header_link")
LIMITS = (4096, 8192, 32768, 1024)
DEPENDENCIES = {"python", "scikit-learn", "scipy", "numpy"}
FILES = ("manifest.json", "nbsvm.json")


def ngrams(text: str):
    # CountVectorizer(analyzer="char") preserves *single* tabs and newlines.
    text = re.sub(r"\s\s+", " ", text.lower())
    for n in range(2, 5):
        for start in range(len(text) - n + 1):
            yield text[start:start + n]


def unique(pairs):
    row = dict(pairs)
    if len(row) != len(pairs):
        raise ValueError("duplicate JSON key")
    return row


@dataclass(frozen=True)
class Model:
    model_id: str
    threshold: float
    intercept: float
    weights: dict[str, dict[str, float]]

    def score(self, raw: bytes) -> float:
        sender, subject, body, headers = extract(raw)
        vectors = (
            Counter(ngrams(sender)), Counter(ngrams(subject)),
            dict.fromkeys(ngrams(body), 1),
            {f"{k}={v}": 1 for k, v in headers.items()},
        )
        # Follow sklearn's column order, including the final intercept addition.
        total = 0.0
        for field, values in zip(FIELDS, vectors):
            weights = self.weights[field]
            for name in sorted(weights.keys() & values.keys()):
                total += weights[name] * values[name]
        total += self.intercept
        if not isfinite(total):
            raise ValueError("non-finite score")
        return total

    def isolate(self, score: float) -> bool:
        return score > self.threshold

    def classify(self, raw_email: bytes) -> Classification:
        try:
            score = self.score(raw_email)
        except (ValueError, TypeError, AttributeError, IndexError, LookupError, RecursionError, MessageError):
            raise UnclassifiableMessage from None
        return Classification(self.isolate(score), score)

    @classmethod
    def load(cls, directory: Path):
        return cls.decode(*((directory / name).read_bytes() for name in FILES))

    @classmethod
    def decode(cls, manifest_json: bytes, model_json: bytes):
        manifest = json.loads(manifest_json, object_pairs_hook=unique)
        common = {"format", "model_id", "preprocessing_version", "threshold"}
        if (set(manifest) != common | {"sha256", "dependencies"}
                or manifest["sha256"] != sha256(model_json).hexdigest()
                or manifest["format"] != FORMAT
                or manifest["preprocessing_version"] != STRUCTURED
                or not MODEL_ID.fullmatch(manifest["model_id"])
                or not finite(manifest["threshold"])
                or set(manifest["dependencies"]) != DEPENDENCIES
                or not all(isinstance(v, str) and v for v in manifest["dependencies"].values())):
            raise ValueError("bad manifest")
        data = json.loads(model_json, object_pairs_hook=unique)
        if (set(data) != common | {"intercept", "weights"}
                or not finite(data["threshold"])
                or any(data[key] != manifest[key] for key in common)
                or not finite(data["intercept"]) or set(data["weights"]) != set(FIELDS)):
            raise ValueError("bad model")
        if not data["weights"]["header_link"] or not any(data["weights"][k] for k in FIELDS[:3]):
            raise ValueError("missing model columns")
        for field, limit in zip(FIELDS, LIMITS):
            column = data["weights"][field]
            if (not isinstance(column, dict) or len(column) > limit
                    or any(not finite(v) or not (2 <= len(k) <= 4 if field != "header_link" else "=" in k)
                           for k, v in column.items())):
                raise ValueError("bad weights")
        return cls(data["model_id"], data["threshold"], data["intercept"], data["weights"])
