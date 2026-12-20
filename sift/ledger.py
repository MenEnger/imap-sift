"""Durable cursor and quarantine progress for a single mailbox."""

from abc import abstractmethod
import re
from typing import Protocol

from .classifier import MODEL_ID, finite
from .mailbox import MAX_UID, number

PENDING = {"copy_pending", "copy_verified", "store_pending", "expunge_pending"}


class StateStore(Protocol):
    """Durable state for one mailbox, with atomic revision checks."""

    @abstractmethod
    def read(self) -> dict | None:
        """Read the latest committed state, or None before initialization."""
        raise NotImplementedError

    @abstractmethod
    def commit(self, row: dict, expected: int | None) -> None:
        """Persist the entire state only if its current revision matches expected.

        None as the expected revision requires the state to be absent. Return
        None only after the write is confirmed. Raise on a conflict or an
        unconfirmed write so that the next poll reads the state again.
        """
        raise NotImplementedError


def validate_pending(record):
    if (record["state"] not in PENDING or record["decision"] != "isolate"
            or not re.fullmatch(r"[0-9a-f]{32}", record["auditId"])
            or not MODEL_ID.fullmatch(record["modelId"])
            or not re.fullmatch(r"[0-9a-f]{64}", record["sha256"])
            or ("score" in record and not finite(float(record["score"])))):
        raise ValueError("invalid pending message")
    number(record["uid"])
    number(record["destUidValidity"])
    first_uid = number(record["destUidNextBeforeCopy"])
    if "destUid" in record:
        if number(record["destUid"]) < first_uid:
            raise ValueError("invalid pending destination")
    elif record["state"] != "copy_pending":
        raise ValueError("missing verified destination")
    if "copyConflict" in record and (record["copyConflict"] != 1 or record["state"] != "copy_pending"
                                     or "destUid" in record):
        raise ValueError("invalid pending copy conflict")


class Ledger:
    def __init__(self, store: StateStore):
        self.store = store
        self.state = store.read()

    def start(self, inbox, scan_started_at):
        if self.state is None:
            row = dict(uidValidity=inbox.generation, lastUid=inbox.next_uid - 1,
                       scanStartedAt=scan_started_at, revision=1)
            self._persist(row, None)
            return True
        if (self.state["uidValidity"] != inbox.generation
                or not 0 <= self.state["lastUid"] < inbox.next_uid <= MAX_UID):
            raise ValueError("mailbox changed")
        return False

    def active(self):
        record = self.state.get("pending")
        if record is None:
            return None
        validate_pending(record)
        uid = record["uid"]
        if uid <= self.state["lastUid"]:
            raise ValueError("invalid pending message")
        return uid, record

    def _check_progress(self, uid, record):
        if number(uid) <= self.state["lastUid"]:
            raise ValueError("cursor regression")
        expected = (uid, record) if "uid" in record else None
        if self.active() != expected:
            raise ValueError("stale progress")

    def _persist(self, row, expected):
        if self.store.commit(row, expected) is not None:
            raise ValueError("state commit must return None")
        self.state = row

    def _commit(self, row):
        rev = self.state["revision"]
        row["revision"] = rev + 1
        self._persist(row, rev)

    def save_pending(self, uid, record, phase, **extra):
        """Store progress before each remote write."""
        self._check_progress(uid, record)
        if phase not in PENDING:
            raise ValueError("invalid quarantine phase")
        item = {**record, **extra, "uid": uid, "state": phase}
        validate_pending(item)
        self._commit(dict(self.state, pending=item))
        return item

    def finish(self, uid, record):
        self._check_progress(uid, record)
        row = dict(self.state, lastUid=uid)
        row.pop("pending", None)
        self._commit(row)

    def complete_range(self, high, scan_started_at=None):
        """Commit the cutoff only when the poll covered its full UID snapshot."""
        if "pending" in self.state or high < self.state["lastUid"]:
            raise ValueError("unfinished or stale range")
        row = dict(self.state, lastUid=high)
        if scan_started_at is not None and scan_started_at > row.get("scanStartedAt", -1):
            row["scanStartedAt"] = scan_started_at
        if row != self.state:
            self._commit(row)
