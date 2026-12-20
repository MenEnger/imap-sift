"""DynamoDB implementation of the mailbox state store."""

import re

from sift.ledger import StateStore

MAILBOX_ID = "spmode_mail"
MAILBOX_ID_PATTERN = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,47}")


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


class Dynamo(StateStore):
    def __init__(self, client, table, mailbox_id=MAILBOX_ID):
        if not MAILBOX_ID_PATTERN.fullmatch(mailbox_id):
            raise ValueError("invalid mailbox ID")
        self.client = client
        self.table = table
        self.mailbox_id = mailbox_id

    def read(self) -> dict | None:
        response = self.client.get_item(TableName=self.table, ConsistentRead=True,
                                        Key=attributes(dict(mailboxId=self.mailbox_id)))
        if "Item" not in response:
            return None
        return decode({key: value for key, value in response["Item"].items() if key != "mailboxId"})

    def commit(self, row: dict, expected: int | None) -> None:
        put = dict(TableName=self.table, Item=attributes({**row, "mailboxId": self.mailbox_id}))
        if expected is None:
            put["ConditionExpression"] = "attribute_not_exists(mailboxId)"
        else:
            put["ConditionExpression"] = "#rev = :rev"
            put["ExpressionAttributeNames"] = {"#rev": "revision"}
            put["ExpressionAttributeValues"] = attributes({":rev": expected})
        self.client.put_item(**put)
