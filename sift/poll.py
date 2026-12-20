"""Bounded polling and restartable, verified, single-UID quarantine."""

from hashlib import sha256
import json
import re
import time
from uuid import uuid4

from .classifier import Classification, MODEL_ID, SpamClassifier, UnclassifiableMessage, finite, validate_classifier
from .ledger import Ledger, PENDING, StateStore
from .mailbox import DEST, INBOX, FetchFailed, Rejected, Unclear, UnclearDate, UnsafeMailbox

MAX_MESSAGES = 10
SEARCH_SPAN = 1000
MAX_CANDIDATES = 10
RESULTS = {"keep", "skipped", "quarantined", "needs_review", "would_quarantine"}
CODES = {
    "below_threshold", "above_threshold", "older_than_scan", "deleted", "oversize", "parse_failed",
    "unclear_fetch", "internaldate_unavailable", "copy_identity", "copy_unverified", "source_changed", "source_deleted",
    "store_uncertain", "expunge_uncertain", "verified", "missing", "write_rejected",
}


class Pause(Exception):
    """Resume next poll when the time budget is low."""


def audit_id(item):
    value = item["auditId"]
    if not re.fullmatch("[0-9a-f]{32}", value):
        raise ValueError("invalid audit ID")
    return value


def audit(item):
    # Fixed schema, even for records read back after an interruption.
    phase = item["phase"]
    score = float(item["score"]) if "score" in item else None
    if (not MODEL_ID.fullmatch(item["modelId"])
            or item["decision"] not in {"keep", "isolate", "skip"}
            or phase not in PENDING | {"classify"}
            or item["state"] not in RESULTS
            or item["code"] not in CODES
            or (score is not None and not finite(score))):
        raise ValueError("invalid audit data")
    print(json.dumps(dict(auditId=audit_id(item), modelId=item["modelId"], phase=phase,
                          decision=item["decision"], score=score, result=item["state"], code=item["code"])),
          flush=True)


class Poll:
    def __init__(self, mailbox, model: SpamClassifier, store: StateStore | None = None):
        self.mail = mailbox
        self.model_id = validate_classifier(model)
        self.model = model
        # No state-store operations in read-only mode, including cursor initialization.
        self.ledger = Ledger(store) if store is not None else None
        if mailbox.writable != (self.ledger is not None):
            raise UnsafeMailbox
        self.count = 0

    def run(self):
        start = time.monotonic()
        summary = {"result": "failed"}
        try:
            self._run()
            summary["result"] = "ok"
        except Pause:
            summary["result"] = "time_limit"
        except FetchFailed as error:
            summary["code"] = str(error)
            raise
        finally:
            print(json.dumps(dict(summary, processed=self.count,
                                  elapsedMs=int((time.monotonic() - start) * 1000))), flush=True)

    def _run(self):
        if self.ledger:
            self.mail.select(DEST)
        scan_started_at = int(time.time())
        inbox = self.mail.select(INBOX)
        snapshot_high = inbox.next_uid - 1
        high = snapshot_high
        if self.ledger:
            if self.ledger.start(inbox, scan_started_at):
                return
            active = self.ledger.active()
            if active:
                if active[0] > high:
                    raise UnsafeMailbox
                print(json.dumps(dict(event="resume_pending", auditId=audit_id(active[1]),
                                      phase=active[1]["state"])), flush=True)
                self.reconcile(*active)
                self.select_source()
            low = self.ledger.state["lastUid"] + 1
            high = min(high, low + SEARCH_SPAN - 1)
        else:
            low = max(1, high - SEARCH_SPAN + 1)
        ids = self.mail.search(low, high)
        if not self.ledger:
            ids = ids[-MAX_MESSAGES:]
        for uid in ids:
            if self.count >= MAX_MESSAGES:
                return
            if self.mail.selected != INBOX:
                self.select_source()
            self.classify(uid)
        if self.ledger:
            self.ledger.complete_range(high, scan_started_at if high == snapshot_high else None)

    def select_source(self):
        selected = self.mail.select(INBOX)
        if selected.generation != self.ledger.state["uidValidity"]:
            raise UnsafeMailbox
        return selected

    def _prepare_write(self, uid, item, phase, **extra):
        # Preserve the last confirmed phase if the budget is already too low.
        # The mailbox adapter checks again immediately before sending the command.
        self.mail.check_time()
        return self.ledger.save_pending(uid, item, phase, **extra)

    def finish(self, uid, item, outcome, code):
        phase = item.get("state", "classify")
        event = dict(item, state=outcome, phase=phase, code=code)
        # Emit the result before discarding pending progress. A failed
        # checkpoint can repeat the log, but cannot repeat an IMAP write.
        audit(event)
        if self.ledger:
            self.ledger.finish(uid, item)
        self.count += 1

    def classify(self, uid):
        item = dict(auditId=uuid4().hex, modelId=self.model_id, decision="skip")
        cutoff = self.ledger.state.get("scanStartedAt") if self.ledger else None
        timings = {}
        try:
            message = self.mail.fetch(uid, arrived_since=cutoff, skip_deleted=True, body_timings=timings)
        except UnclearDate:
            return self.finish(uid, item, "needs_review", "internaldate_unavailable")
        except Unclear:
            return self.finish(uid, item, "needs_review", "unclear_fetch")
        if message is None:
            return self.finish(uid, item, "skipped", "missing")
        if message.deleted:
            return self.finish(uid, item, "skipped", "deleted")
        if message.older_than_cutoff:
            return self.finish(uid, dict(item, decision="keep"), "keep", "older_than_scan")
        if message.raw is None:
            return self.finish(uid, item, "skipped", "oversize")
        if not message.raw:
            return self.finish(uid, item, "skipped", "parse_failed")
        classify_started = time.perf_counter_ns()
        try:
            result = self.model.classify(message.raw)
        except UnclassifiableMessage:
            return self.finish(uid, item, "skipped", "parse_failed")
        if not isinstance(result, Classification):
            raise ValueError("invalid classification")
        result = Classification(result.is_spam, result.score)
        timings["classify_ms"] = round((time.perf_counter_ns() - classify_started) / 1_000_000, 2)
        print(json.dumps({"event": "message_timings", **timings}), flush=True)
        if result.score is not None:
            item["score"] = repr(result.score)
        if not result.is_spam:
            return self.finish(uid, dict(item, decision="keep"), "keep", "below_threshold")
        item["decision"] = "isolate"
        if not self.ledger:
            return self.finish(uid, item, "would_quarantine", "above_threshold")

        dest = self.mail.select(DEST)
        self.select_source()
        try:
            original = self.mail.fetch(uid)
        except Unclear:
            return self.finish(uid, item, "needs_review", "unclear_fetch")
        if original != message:
            return self.finish(uid, item, "needs_review", "source_changed")
        # Every write is preceded by a durable intent. A crash here can cost
        # a missed quarantine, never a retry of an unknown COPY.
        item = self._prepare_write(uid, item, "copy_pending", sha256=sha256(message.raw).hexdigest(),
                                   destUidValidity=dest.generation, destUidNextBeforeCopy=dest.next_uid)
        try:
            copied = self.mail.copy(uid)
        except Rejected:
            return self.finish(uid, item, "needs_review", "write_rejected")
        except Unclear:
            copied = None
            item = self.ledger.save_pending(uid, item, "copy_pending", copyConflict=1)
        if copied is not None:
            generation, new_uid = copied
            if generation != dest.generation or new_uid < dest.next_uid:
                item = self.ledger.save_pending(uid, item, "copy_pending", copyConflict=1)
            else:
                item = self.ledger.save_pending(uid, item, "copy_pending", destUid=new_uid)
        self.reconcile(uid, item)

    def destination(self, item):
        selected = self.mail.select(DEST)
        low = item["destUidNextBeforeCopy"]
        if selected.generation != item["destUidValidity"] or selected.next_uid < low:
            return None
        if "destUid" in item:
            candidates = [item["destUid"]]
            if not low <= candidates[0] < selected.next_uid:
                return None
        else:
            # A COPYUID may have been lost. Search *all* candidates or abstain.
            if selected.next_uid - low > SEARCH_SPAN:
                return None
            candidates = self.mail.search(low, selected.next_uid - 1)
            if len(candidates) > MAX_CANDIDATES:
                return None
        matches = []
        for uid in candidates:
            copy = self.mail.fetch(uid)
            if copy is None:
                return None
            if copy.raw is not None and sha256(copy.raw).hexdigest() == item["sha256"]:
                if copy.deleted:
                    return None
                matches.append(uid)
        return matches[0] if len(matches) == 1 else None

    def reconcile(self, uid, item):
        """Use the same evidence checks after a successful command or restart."""
        while True:
            try:
                copied_uid = self.destination(item)
            except Unclear:
                copied_uid = None
            selected = self.select_source()
            if selected.next_uid <= uid:
                raise UnsafeMailbox
            try:
                original = self.mail.fetch(uid)
            except Unclear:
                return self.finish(uid, item, "needs_review", "unclear_fetch")
            if item.get("copyConflict"):
                return self.finish(uid, item, "needs_review", "copy_identity")
            if copied_uid is None:
                return self.finish(uid, item, "needs_review", "copy_unverified")
            if item["state"] == "copy_pending":
                item = self.ledger.save_pending(uid, item, "copy_verified", destUid=copied_uid)
            if original is None:
                return self.finish(uid, item, "quarantined", "verified")
            if original.raw is None or sha256(original.raw).hexdigest() != item["sha256"]:
                return self.finish(uid, item, "needs_review", "source_changed")

            if item["state"] == "copy_verified":
                if original.deleted:
                    return self.finish(uid, item, "needs_review", "source_deleted")
                item = self._prepare_write(uid, item, "store_pending")
                try:
                    self.mail.mark(uid)
                except Rejected:
                    return self.finish(uid, item, "needs_review", "write_rejected")
            elif item["state"] == "store_pending":
                # The previous check excluded an existing Deleted flag.
                # Assumes the owner is not modifying these two messages.
                if not original.deleted:
                    return self.finish(uid, item, "needs_review", "store_uncertain")
                item = self._prepare_write(uid, item, "expunge_pending")
                try:
                    self.mail.expunge(uid)
                except Rejected:
                    return self.finish(uid, item, "needs_review", "write_rejected")
            elif item["state"] == "expunge_pending":
                return self.finish(uid, item, "needs_review", "expunge_uncertain")
            else:
                raise ValueError("invalid phase")
