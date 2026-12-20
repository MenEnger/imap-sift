"""One DynamoDB item holds the cursor and the current quarantine operation."""

import re

from .classifier import MODEL_ID, finite
from .mailbox import MAX_UID, number

MAILBOX_ID = "spmode_mail"
MAILBOX_ID_PATTERN = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,47}")
PENDING = {"copy_pending", "copy_verified", "store_pending", "expunge_pending"}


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


def attributes(row):
    result = {}
    for key, value in row.items():
        if isinstance(value, str):
            result[key] = {"S": value}
        elif type(value) is int:
            result[key] = {"N": str(value)}
        elif isinstance(value, dict):
            result[key] = {"M": attributes(value)}
        else:
            raise ValueError("bad attribute")
    return result


def decode(row):
    result = {}
    for key, value in row.items():
        if "S" in value:
            result[key] = value["S"]
        elif "N" in value:
            result[key] = int(value["N"])
        else:
            result[key] = decode(value["M"])
    return result


class Dynamo:
    def __init__(self, client, table, mailbox_id=MAILBOX_ID):
        if not MAILBOX_ID_PATTERN.fullmatch(mailbox_id):
            raise ValueError("invalid mailbox ID")
        self.client = client
        self.table = table
        self.mailbox_id = mailbox_id

    def read(self):
        response = self.client.get_item(TableName=self.table, ConsistentRead=True,
                                        Key=attributes(dict(mailboxId=self.mailbox_id)))
        if "Item" not in response:
            return None
        return decode({key: value for key, value in response["Item"].items() if key != "mailboxId"})

    def commit(self, row, expected):
        put = dict(TableName=self.table, Item=attributes({**row, "mailboxId": self.mailbox_id}))
        if expected is None:
            put["ConditionExpression"] = "attribute_not_exists(mailboxId)"
        else:
            put["ConditionExpression"] = "#rev = :rev"
            put["ExpressionAttributeNames"] = {"#rev": "revision"}
            put["ExpressionAttributeValues"] = attributes({":rev": expected})
        self.client.put_item(**put)


class Ledger:
    def __init__(self, db):
        self.db = db
        self.state = db.read()

    def start(self, inbox, scan_started_at):
        if self.state is None:
            row = dict(uidValidity=inbox.generation, lastUid=inbox.next_uid - 1,
                       scanStartedAt=scan_started_at, revision=1)
            self.db.commit(row, None)
            self.state = row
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

    def _commit(self, row):
        rev = self.state["revision"]
        row["revision"] = rev + 1
        self.db.commit(row, rev)
        self.state = row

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
