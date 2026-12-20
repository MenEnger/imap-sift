"""SAM entry point. Event data cannot choose a mailbox, mode or credential."""

from contextlib import contextmanager
from importlib import import_module
import json
import logging
import os
from pathlib import Path
import re
from time import perf_counter_ns
import warnings

if __package__:
    from .sift.classifier import validate_classifier
    from .sift.ledger import Dynamo, MAILBOX_ID, MAILBOX_ID_PATTERN
    from .sift.mailbox import ImapConnectFailed, ImapLoginFailed, Mailbox, SPMODE_IMAP_ENDPOINT
    from .sift.model import Model, unique
    from .sift.poll import Pause, Poll
else:  # Lambda imports worker.py from the ZIP root.
    from sift.classifier import validate_classifier
    from sift.ledger import Dynamo, MAILBOX_ID, MAILBOX_ID_PATTERN
    from sift.mailbox import ImapConnectFailed, ImapLoginFailed, Mailbox, SPMODE_IMAP_ENDPOINT
    from sift.model import Model, unique
    from sift.poll import Pause, Poll


def valid_credential_value(value):
    return isinstance(value, str) and value.isascii() and value.isprintable() and bool(value.strip())


def valid_imap_host(value):
    return isinstance(value, str) and bool(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9.-]{0,252}", value))


def credentials(parameter, path, host, port, mailbox_id):
    if parameter["Type"] != "SecureString" or parameter["Name"] != path:
        raise ValueError
    pair = json.loads(parameter["Value"], object_pairs_hook=unique)
    if not isinstance(pair, dict):
        raise ValueError
    fields = {"username", "password"}
    if set(pair) == fields:
        # Keep compatibility only with the original sp-mode deployment.
        if (host, port, mailbox_id) != (*SPMODE_IMAP_ENDPOINT, MAILBOX_ID):
            raise ValueError
    elif set(pair) == fields | {"host", "port", "mailbox_id"}:
        if (not valid_imap_host(pair["host"]) or type(pair["port"]) is not int
                or (pair["host"].lower(), pair["port"], pair["mailbox_id"]) != (host, port, mailbox_id)):
            raise ValueError
    else:
        raise ValueError
    if not all(valid_credential_value(pair[key]) for key in fields):
        raise ValueError
    return pair["username"], pair["password"]


class StartupFailed(Exception):
    """Carries a fixed failure code from the worker, without provider data."""


@contextmanager
def startup_stage(code):
    try:
        yield
    except Exception:
        raise StartupFailed(code) from None


@contextmanager
def measure(timings, field):
    start = perf_counter_ns()
    try:
        yield
    finally:
        timings[field] = round((perf_counter_ns() - start) / 1_000_000, 2)


@contextmanager
def startup_timings():
    timings = {}
    try:
        yield timings
    finally:
        if timings:
            print(json.dumps({"event": "startup_timings", **timings}), flush=True)


def load_classifier():
    root = Path(__file__).parent
    if (root / "sift" / "custom_classifier.py").is_file():
        module = import_module(f"{__package__ + '.' if __package__ else ''}sift.custom_classifier")
        classifier = module.load_classifier()
    else:
        classifier = Model.load(root / "model")
    validate_classifier(classifier)
    return classifier


def execute(event, context):
    mode = os.environ["WORKER_MODE"]
    path = os.environ["IMAP_PARAMETER_NAME"]
    table = os.environ["STATE_TABLE"]
    host = os.environ["IMAP_HOST"].lower()
    port = int(os.environ.get("IMAP_PORT", "993"))
    mailbox_id = os.environ["MAILBOX_ID"]
    if (event != {} or mode not in {"read_only", "quarantine"} or not table
            or not re.fullmatch(r"(/[a-zA-Z0-9_.-]+){1,15}", path)
            or not valid_imap_host(host)
            or not 1 <= port <= 65535 or not MAILBOX_ID_PATTERN.fullmatch(mailbox_id)):
        raise ValueError
    def check_time():
        if context.get_remaining_time_in_millis() < 12000:
            raise Pause

    with startup_timings() as timings:
        with startup_stage("model_load_failed"), measure(timings, "model_load_ms"):
            model = load_classifier()
        with startup_stage("ssm_get_failed"):
            with measure(timings, "ssm_client_setup_ms"):
                from boto3 import client
                from botocore.config import Config

                config = Config(connect_timeout=2, read_timeout=3,
                                retries={"total_max_attempts": 1})
                ssm = client("ssm", config=config)
            with measure(timings, "ssm_get_ms"):
                response = ssm.get_parameter(Name=path, WithDecryption=True)
        with startup_stage("credentials_invalid"):
            user, password = credentials(response["Parameter"], path, host, port, mailbox_id)
        writable = mode == "quarantine"
        db = Dynamo(client("dynamodb", config=config), table, mailbox_id) if writable else None

        with measure(timings, "imap_connect_login_ms"):
            mail = Mailbox.connect(user, password, writable, check_time, host=host, port=port)
    try:
        Poll(mail, model, db).run()
    finally:
        mail.logout()


def handler(event, context):
    # SDK, parser warnings and IMAP errors can contain untrusted message data.
    previous = logging.root.manager.disable
    details = {}
    try:
        logging.disable(logging.CRITICAL)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            execute(event, context)
        return None
    except StartupFailed as error:
        code, = error.args
    except ImapConnectFailed as error:
        code, = error.args
        if error.reason is not None:
            details["reason"] = error.reason
        if type(error.verify_code) is int:
            details["verify_code"] = error.verify_code
    except ImapLoginFailed:
        code = "imap_login_failed"
    except Exception:
        code = "poll_failed"
    finally:
        logging.disable(previous)
    # Report a failed invocation (allow async retry) without exception context.
    print(json.dumps({"result": "failed", "code": code, **details}), flush=True)
    raise RuntimeError(code) from None
