"""Exercise the real IMAP and Dynamo adapters against synthetic transports."""

from collections import Counter
from contextlib import redirect_stdout
from copy import deepcopy
from datetime import datetime, timezone
from hashlib import sha256
import imaplib
import io
import json
import os
from pathlib import Path
import socket
import ssl
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from infra.aws import worker
from infra.aws.dynamo import Dynamo
from sift.classifier import Classification, UnclassifiableMessage
from sift.ledger import Ledger, StateStore
from sift.mailbox import DEST, INBOX, MAX_BYTES, FetchFailed, Folder, ImapConnectFailed, Mailbox, UnsafeMailbox
from sift.model import Model
from sift.poll import MAX_MESSAGES, Pause, Poll

RAW = b"Subject: fictional-private\r\n\r\nzzzz"
UID = 300001
TEST_MAILBOX_ID = "example-mailbox"
MODEL = Model("synthetic-v1", 0.5, 0.0, dict(sender={}, subject={}, body={"zz": 1.0}, header_link={}))


class FakeDynamo:
    def __init__(self):
        self.item = None
        self.history = []
        self.fail_after = None

    def get_item(self, TableName, ConsistentRead, Key):
        assert TableName == "local" and ConsistentRead
        assert Key == {"mailboxId": {"S": TEST_MAILBOX_ID}}
        return {"Item": self.item} if self.item is not None else {}

    def put_item(self, TableName, Item, ConditionExpression, **condition):
        assert TableName == "local"
        assert Item["mailboxId"] == {"S": TEST_MAILBOX_ID}
        assert set(Item) <= {"mailboxId", "uidValidity", "lastUid", "scanStartedAt", "revision", "pending"}
        if ConditionExpression == "attribute_not_exists(mailboxId)":
            if self.item is not None:
                raise ValueError("conflict")
        else:
            assert ConditionExpression == "#rev = :rev"
            assert condition["ExpressionAttributeNames"] == {"#rev": "revision"}
            if self.item["revision"] != condition["ExpressionAttributeValues"][":rev"]:
                raise ValueError("conflict")
        finished = self.item is not None and "pending" in self.item and "pending" not in Item
        self.item = Item
        self.history.append(Item)
        phase = "finish" if finished else Item.get("pending", {}).get("M", {}).get("state", {}).get("S")
        if self.fail_after is not None and self.fail_after == phase:
            self.fail_after = None
            raise TimeoutError("private AWS response")


class FakeIMAP:
    def __init__(self):
        self.generation = {INBOX: 11, DEST: 22}
        self.next = {INBOX: UID, DEST: 900001}
        self.messages = {INBOX: {}, DEST: {}}
        self.dates = {INBOX: {}, DEST: {}}
        self.log = []
        self.responses = {}
        self.interrupt = None
        self.reject = None
        self.copyuid = True
        self.after = {}
        self.selected = None
        self.partial = False

    def add(self, raw=RAW, folder=INBOX, deleted=False, internaldate=None):
        uid = self.next[folder]
        self.next[folder] += 1
        self.messages[folder][uid] = [raw, deleted]
        if internaldate is None:
            internaldate = datetime.now(timezone.utc).strftime("%d-%b-%Y %H:%M:%S %z")
        self.dates[folder][uid] = internaldate
        return uid

    def select(self, folder, readonly):
        assert folder == INBOX or (folder == DEST and readonly)
        self.selected = folder
        self.readonly = readonly
        self.log.append(("EXAMINE" if readonly else "SELECT", folder))
        self.responses = {"UIDVALIDITY": str(self.generation[folder]).encode(),
                          "UIDNEXT": str(self.next[folder]).encode()}
        return "OK", [b"1"]

    def response(self, key):
        return key, [self.responses.pop(key, None)]

    def uid(self, command, key, *args):
        folder = self.selected
        self.log.append((command, folder, key, *args))
        rows = self.messages[folder]
        if command == "SEARCH":
            assert key is None and args[0] == "UID" and "*" not in args[1]
            low, high = map(int, args[1].split(":"))
            assert 1 <= low <= high
            return "OK", [b" ".join(str(uid).encode() for uid in reversed(rows) if low <= uid <= high)]
        uid = int(key)
        if command == "FETCH":
            if uid not in rows:
                return "OK", [None]
            raw, deleted = rows[uid]
            flags = b"\\Deleted" if deleted else b""
            if args[0] in ("(UID FLAGS RFC822.SIZE)", "(UID FLAGS RFC822.SIZE INTERNALDATE)"):
                stamp = self.dates[folder][uid]
                date = f' INTERNALDATE "{stamp}"'.encode() if "INTERNALDATE" in args[0] and stamp else b""
                return "OK", [b"1 (UID %d FLAGS (%s) RFC822.SIZE %d%s)" % (uid, flags, len(raw), date)]
            assert args == ("(UID FLAGS BODY.PEEK[])",)
            trailer = b" UID %d FLAGS (%s))" % (uid, flags)
            return "OK", [(b"1 (BODY[] {%d}" % len(raw), raw[:-1] if self.partial else raw), trailer]
        assert not self.readonly and folder == INBOX
        if self.reject == command:
            return "NO", [b"fictional-private"]
        if self.interrupt == (command, "before"):
            self.interrupt = None
            raise TimeoutError("fictional-private")
        if command == "COPY":
            assert args == (DEST,)
            dest = self.add(rows[uid][0], folder=DEST, internaldate=self.dates[folder][uid])
            if self.copyuid:
                self.responses["COPYUID"] = b"%d %d %d" % (self.generation[DEST], uid, dest)
        elif command == "STORE":
            assert args == ("+FLAGS.SILENT", r"(\Deleted)")
            rows[uid][1] = True
        elif command == "EXPUNGE":
            assert not args and rows[uid][1]
            del rows[uid]
            del self.dates[folder][uid]
        else:
            raise AssertionError("unexpected command")
        if hook := self.after.pop(command, None):
            hook()
        if self.interrupt == (command, "after"):
            self.interrupt = None
            raise TimeoutError("fictional-private")
        return "OK", [None]

    def writes(self):
        return Counter(cmd[0] for cmd in self.log if cmd[0] in {"COPY", "STORE", "EXPUNGE"})


class WorkerTest(unittest.TestCase):
    def setUp(self):
        self.imap = FakeIMAP()
        self.ddb = FakeDynamo()
        self.db = Dynamo(self.ddb, "local", TEST_MAILBOX_ID)
        self.output = io.StringIO()
        redir = redirect_stdout(self.output)
        redir.__enter__()
        self.addCleanup(redir.__exit__, None, None, None)

    def poll(self, writable=True, model=MODEL, check=lambda: None):
        client = Mailbox(self.imap, writable, check)
        Poll(client, model, self.db if writable else None).run()

    def logs(self):
        return [json.loads(line) for line in self.output.getvalue().splitlines()]

    def events(self):
        return [event for event in self.logs() if "decision" in event]

    def start(self):
        self.output.seek(0)
        self.output.truncate()
        self.poll()
        self.imap.add()

    def test_trial_uses_only_examine_search_peek_and_no_state(self):
        self.imap.add()
        self.poll(writable=False)
        self.assertEqual(set(c[0] for c in self.imap.log), {"EXAMINE", "SEARCH", "FETCH"})
        self.assertIn(("FETCH", INBOX, str(UID), "(UID FLAGS BODY.PEEK[])"), self.imap.log)
        self.assertIsNone(self.ddb.item)
        self.assertIn("would_quarantine", self.output.getvalue())

    def test_quarantine_with_a_non_aws_state_store(self):
        class MemoryStore(StateStore):
            def __init__(self):
                self.row = None
                self.phases = []

            def read(self):
                return deepcopy(self.row)

            def commit(self, row, expected):
                actual = None if self.row is None else self.row["revision"]
                if actual != expected:
                    raise ValueError("revision conflict")
                self.row = deepcopy(row)
                self.phases.append(row.get("pending", {}).get("state"))

        store = MemoryStore()
        self.db = store
        with patch("sift.poll.time.time", return_value=100):
            self.start()
            self.poll()
        self.assertIsNone(self.ddb.item)
        self.assertEqual(self.imap.writes(), {"COPY": 1, "STORE": 1, "EXPUNGE": 1})
        self.assertEqual(store.phases, [None, "copy_pending", "copy_pending", "copy_verified",
                                        "store_pending", "expunge_pending", None])
        self.assertEqual(store.read()["lastUid"], UID)
        self.assertNotIn("pending", store.read())

    def test_state_store_requires_both_methods(self):
        class MissingRead(StateStore):
            def commit(self, row, expected):
                pass

        class MissingCommit(StateStore):
            def read(self):
                return None

        for store in (MissingRead, MissingCommit):
            with self.subTest(store=store), self.assertRaises(TypeError):
                store()
        self.assertFalse(self.imap.writes())

    def test_state_store_must_confirm_commit_before_imap_writes(self):
        class ResultStore(StateStore):
            def __init__(self, row, result):
                self.row = row
                self.result = result

            def read(self):
                return deepcopy(self.row)

            def commit(self, row, expected):
                return self.result

        self.start()
        initial = self.db.read()
        for row in (None, initial):
            for result in (False, True):
                with self.subTest(initialized=row is not None, result=result):
                    store = ResultStore(row, result)
                    client = Mailbox(self.imap, True, lambda: None)
                    with self.assertRaisesRegex(ValueError, "state commit must return None"):
                        Poll(client, MODEL, store).run()
                    self.assertFalse(self.imap.writes())

    def test_message_timings_cover_the_classification_fetch_once(self):
        self.start()
        with (patch("sift.mailbox.perf_counter_ns", side_effect=[0, 12_500_000]) as body_clock,
              patch("sift.poll.time.perf_counter_ns", side_effect=[15_000_000, 18_250_000])):
            self.poll()
        timings = [line for line in self.logs() if line.get("event") == "message_timings"]
        self.assertEqual(timings, [{"event": "message_timings", "body_fetch_ms": 12.5, "classify_ms": 3.25}])
        self.assertEqual(body_clock.call_count, 2)
        self.assertEqual(self.imap.writes(), {"COPY": 1, "STORE": 1, "EXPUNGE": 1})
        self.assertNotIn("fictional-private", self.output.getvalue())

    def test_custom_classifier_can_quarantine_without_a_score(self):
        class ExampleClassifier:
            model_id = "example-v1"

            def classify(self, raw_email):
                return Classification(is_spam=True)

        self.start()
        self.poll(model=ExampleClassifier())
        event, = self.events()
        self.assertEqual(event["result"], "quarantined")
        self.assertEqual(event["modelId"], "example-v1")
        self.assertIsNone(event["score"])
        self.assertEqual(self.imap.writes(), {"COPY": 1, "STORE": 1, "EXPUNGE": 1})

    def test_invalid_classifier_result_does_not_quarantine(self):
        class InvalidClassifier:
            model_id = "example-v1"

            def classify(self, raw_email):
                return Classification(is_spam="yes")

        self.start()
        with self.assertRaises(ValueError):
            self.poll(model=InvalidClassifier())
        self.assertEqual(self.events(), [])
        self.assertEqual(self.db.read()["lastUid"], UID - 1)
        self.assertEqual(self.imap.writes(), {})

    def test_classifier_can_report_an_unusable_message(self):
        class NoResultClassifier:
            model_id = "example-v1"

            def classify(self, raw_email):
                raise UnclassifiableMessage

        self.start()
        self.poll(model=NoResultClassifier())
        self.assertEqual([event["result"] for event in self.events()], ["skipped"])
        self.assertEqual(self.db.read()["lastUid"], UID)
        self.assertEqual(self.imap.writes(), {})

    def test_classifier_result_subclass_cannot_bypass_decision_validation(self):
        class InvalidDecision(Classification):
            def __post_init__(self):
                pass

        class InvalidClassifier:
            model_id = "example-v1"

            def classify(self, raw_email):
                return InvalidDecision(is_spam="false")

        self.start()
        with self.assertRaises(ValueError):
            self.poll(model=InvalidClassifier())
        self.assertEqual(self.db.read()["lastUid"], UID - 1)
        self.assertEqual(self.imap.writes(), {})

    def test_explicit_mailbox_id_controls_state_key(self):
        client = Mock()
        client.get_item.return_value = {}
        with self.assertRaises(TypeError):
            Dynamo(client, "local")
        self.assertEqual(client.mock_calls, [])
        store = Dynamo(client, "local", "another-mailbox")
        self.assertIsNone(store.read())
        self.assertEqual(client.get_item.call_args.kwargs["Key"], {"mailboxId": {"S": "another-mailbox"}})
        store.commit({"revision": 1}, None)
        self.assertEqual(client.put_item.call_args.kwargs["Item"]["mailboxId"], {"S": "another-mailbox"})

    def test_initial_cursor_excludes_existing_and_duplicate_delivery(self):
        self.imap.add()
        self.poll()
        self.poll()
        self.assertEqual(self.db.read()["lastUid"], UID)
        self.assertEqual(self.imap.writes(), {})
        self.assertEqual(self.events(), [])
        self.imap.add()
        self.poll()
        self.poll()
        self.assertEqual(list(self.imap.messages[INBOX]), [UID])
        self.assertEqual(self.imap.writes(), {"COPY": 1, "STORE": 1, "EXPUNGE": 1})
        self.assertEqual([event["result"] for event in self.events()], ["quarantined"])
        self.assertEqual(self.db.read()["lastUid"], UID + 1)
        self.assertEqual(set(self.ddb.item), {"mailboxId", "uidValidity", "lastUid", "scanStartedAt", "revision"})
        self.assertNotIn("fictional-private", json.dumps(self.ddb.item))

    def test_lost_responses_are_reconciled_with_both_folders_before_next_write(self):
        for command in ("COPY", "STORE", "EXPUNGE"):
            with self.subTest(command=command):
                self.imap, self.ddb = FakeIMAP(), FakeDynamo()
                self.db = Dynamo(self.ddb, "local", TEST_MAILBOX_ID)
                self.start()
                self.imap.interrupt = command, "after"
                with self.assertRaises(TimeoutError):
                    self.poll()
                state = self.db.read()
                self.assertEqual(state["lastUid"], UID - 1)
                self.assertEqual(state["pending"]["uid"], UID)
                self.assertEqual(state["pending"]["state"], command.lower() + "_pending")
                boundary = len(self.imap.log)
                self.poll()
                resumed = self.imap.log[boundary:]
                checked = set()
                for row in resumed:
                    if row[0] == "FETCH":
                        checked.add(row[1])
                    elif row[0] in ("STORE", "EXPUNGE"):
                        break
                self.assertEqual(checked, {INBOX, DEST})
                self.assertEqual(self.events()[-1]["result"], "quarantined")
                resume, = [event for event in self.logs() if event.get("event") == "resume_pending"]
                self.assertEqual(resume, {
                    "event": "resume_pending",
                    "auditId": self.events()[-1]["auditId"],
                    "phase": command.lower() + "_pending",
                })
                self.assertEqual(self.imap.writes(), {"COPY": 1, "STORE": 1, "EXPUNGE": 1})

    def test_invalid_pending_state_stops_before_additional_writes(self):
        cases = (
            ("decision", {"S": "keep"}),
            ("sha256", {"S": "invalid"}),
            ("auditId", {"S": "invalid"}),
            ("destUidValidity", {"N": "0"}),
        )
        for key, value in cases:
            with self.subTest(key=key):
                self.imap, self.ddb = FakeIMAP(), FakeDynamo()
                self.db = Dynamo(self.ddb, "local", TEST_MAILBOX_ID)
                self.start()
                self.imap.interrupt = ("COPY", "after")
                with self.assertRaises(TimeoutError):
                    self.poll()
                self.ddb.item["pending"]["M"][key] = value
                with self.assertRaises((ValueError, UnsafeMailbox)):
                    self.poll()
                self.assertEqual(self.imap.writes(), {"COPY": 1})
                self.assertEqual(self.db.read()["lastUid"], UID - 1)
                self.assertIn("pending", self.db.read())

    def test_unresolved_writes_never_repeat_and_next_uid_runs(self):
        for command in ("COPY", "STORE", "EXPUNGE"):
            with self.subTest(command=command):
                self.imap, self.ddb = FakeIMAP(), FakeDynamo()
                self.db = Dynamo(self.ddb, "local", TEST_MAILBOX_ID)
                self.start()
                self.imap.add(b"Subject: meeting\r\n\r\nhello")
                self.imap.interrupt = command, "before"
                with self.assertRaises(TimeoutError):
                    self.poll()
                self.poll()
                self.poll()
                self.assertEqual([event["result"] for event in self.events()], ["needs_review", "keep"])
                self.assertIn(UID, self.imap.messages[INBOX])
                self.assertEqual(self.imap.writes()[command], 1)
                self.assertNotIn("pending", self.db.read())
                self.assertEqual(self.db.read()["lastUid"], UID + 1)
                review = self.events()[0]
                self.assertEqual(review["result"], "needs_review")
                self.assertEqual(review["phase"], command.lower() + "_pending")
                self.assertIn("code", review)

    def test_duplicate_destination_without_copyuid_abstains_and_ignores_old_uids(self):
        self.imap.add(folder=DEST)
        self.start()
        self.imap.copyuid = False
        self.imap.after["COPY"] = lambda: self.imap.add(folder=DEST)
        self.poll()
        self.assertEqual(self.imap.writes(), {"COPY": 1})
        self.assertEqual(self.events()[-1]["result"], "needs_review")
        self.assertNotIn(("FETCH", DEST, "900001", "(UID FLAGS RFC822.SIZE)"), self.imap.log)

    def test_missing_copyuid_resolves_only_one_matching_new_candidate(self):
        self.imap.add(folder=DEST)
        self.start()
        self.imap.copyuid = False
        self.imap.after["COPY"] = lambda: self.imap.add(b"unrelated", DEST)
        self.poll()
        self.assertEqual(self.events()[-1]["result"], "quarantined")
        pending = [row["pending"]["M"] for row in self.ddb.history if "pending" in row]
        verified = next(row for row in pending if row["state"] == {"S": "copy_verified"})
        self.assertEqual(verified["destUid"], {"N": "900002"})

    def test_conflicting_copyuid_rechecks_both_but_never_authorizes_delete(self):
        self.start()
        self.imap.after["COPY"] = lambda: self.imap.responses.update(COPYUID=b"22 99 900001")
        self.poll()
        self.assertEqual(self.events()[-1]["code"], "copy_identity")
        self.assertEqual(self.imap.writes(), {"COPY": 1})
        after = self.imap.log[self.imap.log.index(("COPY", INBOX, str(UID), DEST)) + 1:]
        self.assertEqual({cmd[1] for cmd in after if cmd[0] == "FETCH"}, {INBOX, DEST})

    def test_review_audit_precedes_lost_commit_response_and_rejected_copy_is_not_retried(self):
        self.start()
        self.imap.reject = "COPY"
        self.ddb.fail_after = "finish"
        with self.assertRaises(TimeoutError):
            self.poll()
        self.poll()
        self.assertEqual(self.events()[-1]["code"], "write_rejected")
        self.assertEqual(self.imap.writes(), {"COPY": 1})
        self.assertIn(UID, self.imap.messages[INBOX])
        self.assertNotIn("fictional-private", self.output.getvalue())
        self.assertEqual([e["result"] for e in self.events()], ["needs_review"])
        self.assertNotIn("pending", self.db.read())

    def test_revalidate_copy_before_each_delete_and_after_expunge(self):
        for stage in ("COPY", "STORE", "EXPUNGE"):
            with self.subTest(stage=stage):
                self.imap, self.ddb = FakeIMAP(), FakeDynamo()
                self.db = Dynamo(self.ddb, "local", TEST_MAILBOX_ID)
                self.start()
                self.imap.after[stage] = lambda: self.imap.messages[DEST].clear()
                self.poll()
                self.assertEqual(self.events()[-1]["result"], "needs_review")
                self.assertEqual(self.imap.writes()["EXPUNGE"], int(stage == "EXPUNGE"))
                if stage == "COPY":
                    self.assertFalse(self.imap.messages[INBOX][UID][1])

    def test_deleted_destination_or_source_flags_never_authorize_store(self):
        for folder in (INBOX, DEST):
            with self.subTest(folder=folder):
                self.imap, self.ddb = FakeIMAP(), FakeDynamo()
                self.db = Dynamo(self.ddb, "local", TEST_MAILBOX_ID)
                self.start()

                def mark():
                    next(iter(self.imap.messages[folder].values()))[1] = True

                self.imap.after["COPY"] = mark
                self.poll()
                self.assertEqual(self.events()[-1]["result"], "needs_review")
                self.assertEqual(self.imap.writes(), {"COPY": 1})

    def test_destination_generation_or_content_mismatch_does_not_delete(self):
        for change in ("generation", "content"):
            with self.subTest(change=change):
                self.imap, self.ddb = FakeIMAP(), FakeDynamo()
                self.db = Dynamo(self.ddb, "local", TEST_MAILBOX_ID)
                self.start()

                def mutate():
                    if change == "generation":
                        self.imap.generation[DEST] += 1
                    else:
                        self.imap.messages[DEST][900001][0] += b"changed"

                self.imap.after["COPY"] = mutate
                self.poll()
                self.assertEqual(self.events()[-1]["result"], "needs_review")
                self.assertEqual(self.imap.writes(), {"COPY": 1})

    def test_uidvalidity_change_after_copy_freezes_all_progress(self):
        self.start()
        self.imap.add()
        self.imap.after["COPY"] = lambda: self.imap.generation.update(INBOX=33)
        with self.assertRaises(UnsafeMailbox):
            self.poll()
        with self.assertRaises(ValueError):
            self.poll()
        self.assertEqual(self.db.read()["lastUid"], UID - 1)
        self.assertEqual(self.imap.writes(), {"COPY": 1})

    def test_restored_old_mail_is_kept_and_fresh_identical_mail_is_scored(self):
        start = 1797130800  # 12:00 JST on the synthetic test day.
        with patch("sift.poll.time.time", return_value=start):
            self.poll()
        self.imap.add(internaldate="13-Dec-2026 12:04:00 +0900")
        with patch("sift.poll.time.time", return_value=start + 600):
            self.poll()
        raw, _ = self.imap.messages[DEST].pop(900001)
        self.imap.add(raw + b"changed", internaldate=self.imap.dates[DEST].pop(900001))
        # A new delivery exactly at the preceding cutoff should still be scored.
        self.imap.add(raw, internaldate="13-Dec-2026 03:10:00 +0000")
        with patch("sift.poll.time.time", return_value=start + 1200):
            self.poll()
        kept = self.events()[-2]
        self.assertEqual((kept["result"], kept["code"]), ("keep", "older_than_scan"))
        self.assertIsNone(kept["score"])
        self.assertNotIn(("FETCH", INBOX, str(UID + 1), "(UID FLAGS BODY.PEEK[])"), self.imap.log)
        self.assertEqual(self.events()[-1]["result"], "quarantined")
        self.assertEqual(list(self.imap.messages[INBOX]), [UID + 1])
        self.assertNotIn("pending", self.db.read())

    def test_inbox_restore_before_scan_cutoff_advances_can_be_quarantined_again(self):
        start = 1797130800
        with patch("sift.poll.time.time", return_value=start):
            self.poll()
        self.imap.add(internaldate="13-Dec-2026 12:04:00 +0900")
        for _ in range(MAX_MESSAGES):
            self.imap.add(b"Subject: normal\r\n\r\nhello",
                          internaldate="13-Dec-2026 12:04:00 +0900")
        with patch("sift.poll.time.time", return_value=start + 600):
            self.poll()
        self.assertEqual(self.db.read()["scanStartedAt"], start)
        raw, _ = self.imap.messages[DEST].pop(900001)
        self.imap.add(raw, internaldate=self.imap.dates[DEST].pop(900001))
        with patch("sift.poll.time.time", return_value=start + 1200):
            self.poll()
        self.assertEqual(self.imap.writes(), {"COPY": 2, "STORE": 2, "EXPUNGE": 2})

    def test_unavailable_date_keeps_mail_for_review_and_advances_cursor(self):
        self.poll()
        self.imap.add(internaldate="")
        self.imap.add(internaldate="31-Feb-2026 00:00:00 +0900")
        self.imap.add()
        self.poll()
        events = self.events()
        self.assertEqual([(e["result"], e["code"]) for e in events],
                         [("needs_review", "internaldate_unavailable")] * 2 + [("quarantined", "verified")])
        for uid in (UID, UID + 1):
            self.assertNotIn(("FETCH", INBOX, str(uid), "(UID FLAGS BODY.PEEK[])"), self.imap.log)

    def test_delivery_during_poll_is_scored_on_the_next_poll(self):
        start = 1797130800  # 12:00 JST on the synthetic test day.
        with patch("sift.poll.time.time", return_value=start):
            self.poll()
        self.imap.add(b"Subject: normal\r\n\r\nhello", internaldate="13-Dec-2026 12:05:00 +0900")
        original_uid_command = self.imap.uid
        with patch("sift.poll.time.time", return_value=start + 600) as clock:
            def command_with_delivery(command, key, *args):
                result = original_uid_command(command, key, *args)
                if command == "SEARCH":
                    self.imap.add(internaldate="13-Dec-2026 12:10:10 +0900")
                    clock.return_value = start + 620
                return result

            with patch.object(self.imap, "uid", side_effect=command_with_delivery):
                self.poll()
        state = self.db.read()
        self.assertEqual((state["lastUid"], state["scanStartedAt"]), (UID, start + 600))
        with patch("sift.poll.time.time", return_value=start + 1200):
            self.poll()
        self.assertEqual(self.events()[-1]["result"], "quarantined")

    def test_legacy_cursor_bootstraps_cutoff_without_skipping_existing_work(self):
        self.poll()
        self.ddb.item.pop("scanStartedAt")
        self.imap.add(internaldate="")
        self.poll()
        self.assertEqual(self.events()[-1]["result"], "quarantined")
        self.assertIn("scanStartedAt", self.db.read())

    def test_oversize_deleted_and_truncated_bodies(self):
        self.poll()
        self.imap.add(b"a" * (MAX_BYTES + 1))
        self.imap.add(deleted=True, internaldate="01-Jan-2000 00:00:00 +0000")
        self.poll()
        self.assertNotIn(("FETCH", INBOX, str(UID), "(UID FLAGS BODY.PEEK[])"), self.imap.log)
        self.assertNotIn(("FETCH", INBOX, str(UID + 1), "(UID FLAGS BODY.PEEK[])"), self.imap.log)
        self.assertEqual([e["code"] for e in self.events()], ["oversize", "deleted"])
        self.imap.partial = True
        self.imap.add()
        self.poll()
        self.assertEqual(self.events()[-1]["result"], "needs_review")
        self.assertEqual(self.imap.writes(), {})

    def test_fetch_failure_logs_stop_reason_without_advancing_cursor(self):
        for failure, code in ((TimeoutError, "imap_fetch_timeout"), (OSError, "imap_fetch_error"),
                              (None, "imap_fetch_rejected")):
            with self.subTest(code=code):
                self.imap, self.ddb = FakeIMAP(), FakeDynamo()
                self.db = Dynamo(self.ddb, "local", TEST_MAILBOX_ID)
                self.start()
                original_uid_command = self.imap.uid

                def fail_fetch(command, key, *args):
                    if command == "FETCH":
                        if failure is not None:
                            raise failure("fictional-private")
                        return "NO", [b"fictional-private"]
                    return original_uid_command(command, key, *args)

                with patch.object(self.imap, "uid", side_effect=fail_fetch):
                    with self.assertRaisesRegex(FetchFailed, f"^{code}$"):
                        self.poll()
                self.assertEqual(self.db.read()["lastUid"], UID - 1)
                self.assertEqual(self.logs()[-1]["result"], "failed")
                self.assertEqual(self.logs()[-1]["code"], code)
                self.assertEqual(self.events(), [])
                self.assertNotIn("fictional-private", self.output.getvalue())
                self.poll()
                self.assertEqual(self.events()[-1]["result"], "quarantined")

    def test_lost_dynamo_commit_before_copy_and_after_copy_verified(self):
        for phase in ("copy_pending", "copy_verified", "finish"):
            with self.subTest(phase=phase):
                self.imap, self.ddb = FakeIMAP(), FakeDynamo()
                self.db = Dynamo(self.ddb, "local", TEST_MAILBOX_ID)
                self.start()
                self.ddb.fail_after = phase
                with self.assertRaises(TimeoutError):
                    self.poll()
                self.poll()
                if phase == "copy_pending":
                    self.assertEqual(self.events()[-1]["result"], "needs_review")
                    self.assertEqual(self.imap.writes(), {})
                else:
                    self.assertEqual(self.events()[-1]["result"], "quarantined")
                    self.assertEqual(self.imap.writes(), {"COPY": 1, "STORE": 1, "EXPUNGE": 1})

    def test_stale_cursor_cannot_overwrite_newer_state(self):
        self.start()
        stale = Ledger(self.db)
        self.poll()
        with self.assertRaises(ValueError):
            stale.complete_range(UID + 1)
        with self.assertRaises(ValueError):
            Ledger(self.db).start(Folder(11, UID), int(time.time()))
        self.assertEqual(self.db.read()["lastUid"], UID)

    def test_failed_final_put_keeps_pending_and_retry_only_repeats_log(self):
        self.start()
        put_item = self.ddb.put_item

        def fail_before_finish(**request):
            if "pending" in self.ddb.item and "pending" not in request["Item"]:
                raise TimeoutError("final state not written")
            put_item(**request)

        with patch.object(self.ddb, "put_item", side_effect=fail_before_finish):
            with self.assertRaises(TimeoutError):
                self.poll()
        state = self.db.read()
        self.assertEqual(state["lastUid"], UID - 1)
        self.assertEqual(state["pending"]["state"], "expunge_pending")
        self.assertEqual([e["result"] for e in self.events()], ["quarantined"])
        self.poll()
        self.assertEqual(self.imap.writes(), {"COPY": 1, "STORE": 1, "EXPUNGE": 1})
        self.assertEqual(self.db.read()["lastUid"], UID)
        self.assertNotIn("pending", self.db.read())
        self.assertEqual([e["result"] for e in self.events()], ["quarantined", "quarantined"])
        self.assertEqual(len({e["auditId"] for e in self.events()}), 1)

    def test_low_time_before_write_preserves_last_confirmed_phase(self):
        cases = (
            ("COPY", None, None, {}),
            ("STORE", "copy_pending", "copy_verified", {"COPY": 1}),
            ("EXPUNGE", "store_pending", "store_pending", {"COPY": 1, "STORE": 1}),
        )
        for command, phase_at_fetch, retained_phase, writes_before_pause in cases:
            with self.subTest(command=command):
                self.imap, self.ddb = FakeIMAP(), FakeDynamo()
                self.db = Dynamo(self.ddb, "local", TEST_MAILBOX_ID)
                self.start()
                low_time = False
                real_fetch = Mailbox.fetch

                def fetch_then_drop_budget(mailbox, uid, **options):
                    nonlocal low_time
                    result = real_fetch(mailbox, uid, **options)
                    pending = self.db.read().get("pending", {})
                    if mailbox.selected == INBOX and not options and pending.get("state") == phase_at_fetch:
                        low_time = True
                    return result

                def check_time():
                    if low_time:
                        raise Pause

                with patch.object(Mailbox, "fetch", fetch_then_drop_budget):
                    self.poll(check=check_time)
                state = self.db.read()
                self.assertEqual(state.get("pending", {}).get("state"), retained_phase)
                self.assertEqual(state["lastUid"], UID - 1)
                self.assertEqual(self.imap.writes(), writes_before_pause)
                self.assertEqual(self.logs()[-1]["result"], "time_limit")
                self.poll()
                self.assertEqual(self.imap.writes(), {"COPY": 1, "STORE": 1, "EXPUNGE": 1})
                self.assertEqual(self.events()[-1]["result"], "quarantined")

    def test_count_time_and_empty_numeric_range(self):
        with patch("sift.poll.time.time", return_value=100):
            self.poll()
        self.imap.next[INBOX] += 1001
        for i in range(MAX_MESSAGES + 1):
            self.imap.add(b"short")
        with patch("sift.poll.time.time", return_value=700):
            self.poll()
        self.assertEqual(self.db.read()["lastUid"], UID + 999)
        self.assertEqual(self.db.read()["scanStartedAt"], 100)
        self.poll(check=Mock(side_effect=Pause()))
        self.assertEqual(self.db.read()["lastUid"], UID + 999)
        with patch("sift.poll.time.time", return_value=1300):
            self.poll()
        self.assertEqual(self.db.read()["lastUid"], UID + 1000 + MAX_MESSAGES)
        self.assertEqual(self.db.read()["scanStartedAt"], 100)
        with patch("sift.poll.time.time", return_value=1900):
            self.poll()
        self.assertEqual(self.db.read()["lastUid"], UID + 1001 + MAX_MESSAGES)
        self.assertEqual(self.db.read()["scanStartedAt"], 1900)

    def test_logs_omit_uid_fingerprint_and_message(self):
        self.start()
        self.poll()
        for secret in (str(UID), sha256(RAW).hexdigest(), "fictional-private"):
            self.assertNotIn(secret, self.output.getvalue())

    def test_ssl_uidplus_and_fixed_server(self):
        with patch("sift.mailbox.ImapSSL") as connect:
            client = connect.return_value
            client.login.return_value = "OK", []
            client.capability.return_value = "OK", [b"IMAP4rev1"]
            with self.assertRaises(UnsafeMailbox):
                Mailbox.connect("example", "secret", True, lambda: None, host="imap.spmode.ne.jp")
            self.assertEqual(connect.call_args.args, ("imap.spmode.ne.jp", 993))
            self.assertTrue(connect.call_args.kwargs["ssl_context"].check_hostname)
            client.capability.return_value = "OK", [b"IMAP4rev1 UIDPLUS"]
            Mailbox.connect("example", "secret", True, lambda: None, host="imap.spmode.ne.jp")
            client.login.assert_called_with('"example"', "secret")

    def test_securestring_shape(self):
        param = dict(Name="/test", Type="SecureString", Value='{"username":"fake","password":"secret"}')
        legacy = ("imap.spmode.ne.jp", 993, "spmode_mail")
        self.assertEqual(worker.credentials(param, "/test", *legacy), ("fake", "secret"))
        for updates in ({"Name": "/other"}, {"Type": "String"}, {"Value": "{}"}, {"Value": "[]"},
                        {"Value": '{"username":"x","password":"bad\\r\\n"}'}):
            with self.assertRaises(ValueError):
                worker.credentials({**param, **updates}, "/test", *legacy)

    def test_credentials_are_bound_to_imap_destination_and_mailbox(self):
        generic = ("imap.example.test", 1993, "example-mailbox")
        pair = dict(username="fake", password="secret", host=generic[0], port=generic[1], mailbox_id=generic[2])
        parameter = dict(Name="/test", Type="SecureString", Value=json.dumps(pair))
        self.assertEqual(worker.credentials(parameter, "/test", *generic), ("fake", "secret"))
        for mismatch in (("other.example.test", 1993, generic[2]), (generic[0], 993, generic[2]),
                         (generic[0], generic[1], "other-mailbox")):
            with self.assertRaises(ValueError):
                worker.credentials(parameter, "/test", *mismatch)
        older = {**parameter, "Value": '{"username":"fake","password":"secret"}'}
        with self.assertRaises(ValueError):
            worker.credentials(older, "/test", *generic)

    def test_worker_rejects_old_credentials_before_connecting_to_a_generic_host(self):
        env = dict(IMAP_PARAMETER_NAME="/test", STATE_TABLE="local", WORKER_MODE="read_only",
                   IMAP_HOST="imap.example.test", IMAP_PORT="1993", MAILBOX_ID="example-mailbox")
        boto3 = Mock()
        boto3.client.return_value.get_parameter.return_value = {
            "Parameter": dict(Name="/test", Type="SecureString", Value='{"username":"fake","password":"secret"}')}
        modules = {"boto3": boto3, "botocore": Mock(), "botocore.config": Mock()}
        with (patch.dict(os.environ, env), patch.dict(sys.modules, modules),
              patch.object(Model, "load", return_value=MODEL), patch.object(Mailbox, "connect") as connect):
            with self.assertRaisesRegex(RuntimeError, "credentials_invalid"):
                worker.handler({}, Mock())
            connect.assert_not_called()
        self.assertNotIn("secret", self.output.getvalue())

    def test_startup_failures_log_only_fixed_codes(self):
        env = dict(IMAP_PARAMETER_NAME="/test", STATE_TABLE="local", WORKER_MODE="read_only",
                   IMAP_HOST="imap.spmode.ne.jp", IMAP_PORT="993", MAILBOX_ID="spmode_mail")
        for expected in ("model_load_failed", "ssm_get_failed", "credentials_invalid",
                         "imap_initial_response_failed", "imap_login_failed"):
            with self.subTest(expected=expected):
                boto3 = Mock()
                get_parameter = boto3.client.return_value.get_parameter
                parameter = dict(Name="/test", Type="SecureString",
                                 Value='{"username":"dummy-user","password":"dummy-password"}')
                get_parameter.return_value = {"Parameter": parameter}
                modules = {"boto3": boto3, "botocore": Mock(), "botocore.config": Mock()}
                with (patch.dict(os.environ, env), patch.dict(sys.modules, modules),
                      patch.object(Model, "load", return_value=MODEL) as load,
                      patch("sift.mailbox.ImapSSL") as connect):
                    connect.return_value.login.return_value = "OK", []
                    provider_error = RuntimeError("fictional-private")
                    if expected == "model_load_failed":
                        load.side_effect = provider_error
                    elif expected == "ssm_get_failed":
                        get_parameter.side_effect = provider_error
                    elif expected == "credentials_invalid":
                        parameter["Value"] = '{"username":"fictional-private"'
                    elif expected == "imap_initial_response_failed":
                        connect.side_effect = provider_error
                    else:
                        connect.return_value.login.return_value = "NO", [b"fictional-private"]
                        connect.return_value.shutdown.side_effect = RuntimeError("private-cleanup")
                    self.output.seek(0)
                    self.output.truncate()
                    context = Mock(get_remaining_time_in_millis=Mock(return_value=120000))
                    with self.assertRaisesRegex(RuntimeError, f"^{expected}$") as exc:
                        worker.handler({}, context)
                    self.assertIsNone(exc.exception.__context__)
                    timings, failure = self.logs()
                    self.assertEqual(failure, {"result": "failed", "code": expected})
                    fields = {"event", "model_load_ms"}
                    if expected != "model_load_failed":
                        fields.update(("ssm_client_setup_ms", "ssm_get_ms"))
                    if expected in {"imap_initial_response_failed", "imap_login_failed"}:
                        fields.add("imap_connect_login_ms")
                    self.assertEqual(set(timings), fields)
                    self.assertEqual(timings["event"], "startup_timings")
                    self.assertTrue(all(type(timings[key]) is float and timings[key] >= 0
                                        for key in fields - {"event"}))
                    for private in ("dummy-user", "dummy-password", "fictional-private", "private-cleanup", "/test"):
                        self.assertNotIn(private, self.output.getvalue())
                    if expected == "model_load_failed":
                        get_parameter.assert_not_called()
                    else:
                        get_parameter.assert_called_once_with(Name="/test", WithDecryption=True)
                    if expected in {"model_load_failed", "ssm_get_failed", "credentials_invalid"}:
                        connect.assert_not_called()
                    if expected == "imap_login_failed":
                        connect.return_value.shutdown.assert_called_once()

    def test_connection_failures_identify_the_stopping_point(self):
        env = dict(IMAP_PARAMETER_NAME="/test", STATE_TABLE="local", WORKER_MODE="read_only",
                   IMAP_HOST="imap.spmode.ne.jp", IMAP_PORT="993", MAILBOX_ID="spmode_mail")
        param = dict(Name="/test", Type="SecureString", Value='{"username":"fake","password":"secret"}')
        boto3 = Mock()
        boto3.client.return_value.get_parameter.return_value = {"Parameter": param}
        modules = {"boto3": boto3, "botocore": Mock(), "botocore.config": Mock()}
        cert_error = ssl.SSLCertVerificationError("private-peer")
        cert_error.verify_code = 20
        other_tls = ssl.SSLError("private-peer")
        other_tls.reason = "private-provider-reason"
        cases = (
            ("transport", socket.gaierror(socket.EAI_NONAME, "private-dns"),
             {"code": "imap_dns_failed", "reason": "name_not_found"}),
            ("transport", TimeoutError("private-address"), {"code": "imap_tcp_failed", "reason": "timeout"}),
            ("tls", ssl.SSLEOFError("private-peer"), {"code": "imap_tls_failed", "reason": "peer_closed"}),
            ("tls", cert_error, {"code": "imap_tls_failed", "reason": "certificate_verification_failed",
                                 "verify_code": 20}),
            ("tls", other_tls, {"code": "imap_tls_failed"}),
            ("initial", imaplib.IMAP4.error("private-greeting"), {"code": "imap_initial_response_failed"}),
        )
        for stage, error, expected in cases:
            with (self.subTest(expected=expected), patch.dict(os.environ, env), patch.dict(sys.modules, modules),
                  patch.object(Model, "load", return_value=MODEL),
                  patch.object(imaplib.IMAP4, "_create_socket") as transport,
                  patch("ssl.create_default_context") as context,
                  patch.object(imaplib.IMAP4, "_connect") as initial,
                  patch.object(imaplib.IMAP4, "login") as login):
                wrap = context.return_value.wrap_socket
                {"transport": transport, "tls": wrap, "initial": initial}[stage].side_effect = error
                self.output.seek(0)
                self.output.truncate()
                runtime = Mock(get_remaining_time_in_millis=Mock(return_value=120000))
                with self.assertRaisesRegex(RuntimeError, f"^{expected['code']}$") as exc:
                    worker.handler({}, runtime)
                self.assertIsNone(exc.exception.__context__)
                self.assertEqual(self.logs()[-1], {"result": "failed", **expected})
                login.assert_not_called()
                if stage == "transport":
                    wrap.assert_not_called()
                else:
                    wrap.assert_called_once_with(transport.return_value, server_hostname="imap.spmode.ne.jp")
                if stage == "tls":
                    transport.return_value.close.assert_called_once()
                if stage != "initial":
                    initial.assert_not_called()
                context.assert_called_once_with()

    def test_startup_timings_on_success(self):
        env = dict(IMAP_PARAMETER_NAME="/test", STATE_TABLE="local", WORKER_MODE="read_only",
                   IMAP_HOST="imap.spmode.ne.jp", IMAP_PORT="993", MAILBOX_ID="spmode_mail",
                   AWS_REGION="us-west-2", AWS_DEFAULT_REGION="us-west-2")
        param = dict(Name="/test", Type="SecureString",
                     Value='{"username":"dummy-user","password":"dummy-password"}')
        boto3 = Mock()
        boto3.client.return_value.get_parameter.return_value = {"Parameter": param}
        modules = {"boto3": boto3, "botocore": Mock(), "botocore.config": Mock()}
        with (patch.dict(os.environ, env), patch.dict(sys.modules, modules),
              patch.object(Model, "load", return_value=MODEL),
              patch.object(Mailbox, "connect") as connect,
              patch.object(worker, "Poll") as poll,
              patch.object(worker, "perf_counter_ns",
                           side_effect=[0, 1_250_000, 2_000_000, 9_000_000,
                                        10_000_000, 22_000_000, 25_000_000, 70_000_000])):
            self.assertIsNone(worker.handler({}, Mock()))
        modules["botocore.config"].Config.assert_called_once_with(
            connect_timeout=2, read_timeout=3, retries={"total_max_attempts": 1})
        poll.return_value.run.assert_called_once_with()
        connect.return_value.logout.assert_called_once_with()
        self.assertEqual(self.logs(), [{"event": "startup_timings", "model_load_ms": 1.25,
                                        "ssm_client_setup_ms": 7.0, "ssm_get_ms": 12.0,
                                        "imap_connect_login_ms": 45.0}])

    def test_docomo_legacy_retry_uses_a_fresh_verifying_context(self):
        initial_context = ssl.create_default_context()
        legacy_context = ssl.create_default_context()
        original_options = initial_context.options
        initial_socket, retry_socket = Mock(), Mock()
        legacy_renegotiation = ssl.SSLError("private-peer")
        legacy_renegotiation.reason = "UNSAFE_LEGACY_RENEGOTIATION_DISABLED"
        with (patch("ssl.create_default_context", side_effect=[initial_context, legacy_context]) as create_context,
              patch.object(initial_context, "wrap_socket", side_effect=legacy_renegotiation) as default_wrap,
              patch.object(legacy_context, "wrap_socket") as legacy_wrap,
              patch.object(imaplib.IMAP4, "_create_socket", side_effect=[initial_socket, retry_socket]),
              patch.object(imaplib.IMAP4, "_connect") as imap_start,
              patch.object(imaplib.IMAP4, "login", return_value=("OK", [])) as login):
            Mailbox.connect("dummy-user", "dummy-password", False, lambda: None, host="imap.spmode.ne.jp")
        self.assertEqual(create_context.call_count, 2)
        default_wrap.assert_called_once_with(initial_socket, server_hostname="imap.spmode.ne.jp")
        legacy_wrap.assert_called_once_with(retry_socket, server_hostname="imap.spmode.ne.jp")
        initial_socket.close.assert_called_once()
        retry_socket.close.assert_not_called()
        self.assertEqual(initial_context.options, original_options)
        self.assertEqual(legacy_context.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(legacy_context.check_hostname)
        self.assertGreaterEqual(legacy_context.minimum_version, ssl.TLSVersion.TLSv1_2)
        flags = ssl.OP_LEGACY_SERVER_CONNECT | ssl.OP_NO_RENEGOTIATION
        self.assertEqual(legacy_context.options & flags, flags)
        imap_start.assert_called_once()
        login.assert_called_once_with('"dummy-user"', "dummy-password")
        self.assertEqual(self.logs(), [{"event": "imap_tls_legacy_server_connect"}])

    def test_docomo_legacy_retry_checks_time_and_never_retries_twice(self):
        failure = ImapConnectFailed("imap_tls_failed", "legacy_renegotiation_disabled")
        with patch("sift.mailbox.ImapSSL", side_effect=failure) as connect:
            with self.assertRaises(ImapConnectFailed):
                Mailbox.connect("dummy-user", "dummy-password", False, lambda: None, host="imap.spmode.ne.jp")
            self.assertEqual([c.args for c in connect.call_args_list], [("imap.spmode.ne.jp", 993)] * 2)
        check_time = Mock(side_effect=[None, Pause()])
        with patch("sift.mailbox.ImapSSL", side_effect=failure) as connect:
            with self.assertRaises(Pause):
                Mailbox.connect("dummy-user", "dummy-password", False, check_time, host="imap.spmode.ne.jp")
            self.assertEqual(connect.call_count, 1)
        self.assertEqual(self.logs(), [])

    def test_generic_imap_endpoint_uses_strict_tls_and_never_retries_with_legacy(self):
        host, port = "imap.example.test", 1993
        with patch("sift.mailbox.ImapSSL") as connect:
            connect.return_value.login.return_value = "OK", []
            Mailbox.connect("dummy-user", "dummy-password", False, lambda: None, host=host, port=port)
            self.assertEqual(connect.call_args.args, (host, port))
            context = connect.call_args.kwargs["ssl_context"]
            self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
            self.assertTrue(context.check_hostname)
            self.assertFalse(context.options & ssl.OP_LEGACY_SERVER_CONNECT)
        failure = ImapConnectFailed("imap_tls_failed", "legacy_renegotiation_disabled")
        with patch("sift.mailbox.ImapSSL", side_effect=failure) as connect:
            with self.assertRaises(ImapConnectFailed):
                Mailbox.connect("dummy-user", "dummy-password", False, lambda: None, host=host, port=port)
            self.assertEqual(connect.call_count, 1)

    def test_event_and_invalid_configuration_or_model_fail_before_connection(self):
        env = dict(IMAP_PARAMETER_NAME="/test", STATE_TABLE="local", WORKER_MODE="read_only",
                   IMAP_HOST="imap.spmode.ne.jp", IMAP_PORT="993", MAILBOX_ID="spmode_mail")
        with patch.object(Mailbox, "connect") as connect, patch.dict(os.environ, env):
            with self.assertRaises(RuntimeError):
                worker.handler({"mode": "quarantine"}, Mock())
            os.environ["WORKER_MODE"] = "typo"
            with self.assertRaises(RuntimeError):
                worker.handler({}, Mock())
            os.environ["WORKER_MODE"] = "read_only"
            with tempfile.TemporaryDirectory() as directory:
                with patch.object(worker, "__file__", str(Path(directory) / "worker.py")):
                    with self.assertRaises(RuntimeError):
                        worker.handler({}, Mock())
            connect.assert_not_called()

    def test_handler_hides_raw_exception_and_still_reports_failure(self):
        with patch.object(worker, "execute", side_effect=TimeoutError("fictional-private")):
            with self.assertRaisesRegex(RuntimeError, "^poll_failed$") as exc:
                worker.handler({}, Mock())
            self.assertIsNone(exc.exception.__context__)
            self.assertNotIn("fictional-private", self.output.getvalue())


if __name__ == "__main__":
    unittest.main()
