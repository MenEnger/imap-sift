"""Minimal example of a custom classifier which always keeps the message."""

from .classifier import Classification


class KeepAll:
    model_id = "example-keep-all-v1"

    def classify(self, raw_email: bytes) -> Classification:
        return Classification(is_spam=False)


def load_classifier():
    return KeepAll()
