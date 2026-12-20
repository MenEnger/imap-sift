"""Single-account IMAP adapter. Never use CLOSE or unqualified EXPUNGE."""

from contextlib import suppress
from dataclasses import dataclass
from datetime import timezone
from email.utils import parsedate_to_datetime
import imaplib
import re
import socket
import ssl
from time import perf_counter_ns

INBOX = "INBOX"
DEST = "imap-sift"
# Restrict the legacy TLS retry to this exact, known sp-mode mail service.
SPMODE_IMAP_ENDPOINT = ("imap.spmode.ne.jp", 993)
MAX_BYTES = 8 * 1024 * 1024
MAX_UID = 2**32 - 1
SOCKET_TIMEOUT = 4


class UnsafeMailbox(Exception):
    """Selection, generation, search or capabilities cannot be trusted."""


class ImapConnectFailed(Exception):
    """Carries fixed connection diagnostics without socket or server data."""

    def __init__(self, code, reason=None, verify_code=None):
        super().__init__(code)
        self.reason = reason
        self.verify_code = verify_code


class ImapLoginFailed(Exception):
    """The IMAP LOGIN command did not succeed."""


class Unclear(Exception):
    """A successful FETCH did not establish a unique message identity."""


class UnclearDate(Unclear):
    """INTERNALDATE is missing or unusable."""


class FetchFailed(Exception):
    """FETCH did not complete. The reason code contains no server data."""


class Rejected(Exception):
    """A write received an explicit tagged NO (different from a timeout)."""


@dataclass(frozen=True)
class Folder:
    generation: int
    next_uid: int


@dataclass(frozen=True)
class Message:
    raw: bytes | None
    deleted: bool
    older_than_cutoff: bool = False


def number(value):
    if type(value) is not int or not 1 <= value <= MAX_UID:
        raise UnsafeMailbox
    return value


def ok(result):
    status, data = result
    if status != "OK":
        raise imaplib.IMAP4.error("command failed")
    return data


def check_identity(data, uid):
    # FLAGS may contain arbitrary keywords. Do not treat these as attributes.
    flags = re.findall(rb"\bFLAGS \(([^()]*)\)", data, re.I)
    attributes = re.sub(rb"\bFLAGS \([^()]*\)", b"", data, flags=re.I)
    uids = re.findall(rb"\bUID (\d+)\b", attributes, re.I)
    if len(flags) != 1 or uids != [str(uid).encode()]:
        raise Unclear
    return b"\\deleted" in flags[0].lower().split()


def internal_date(data):
    values = re.findall(
        rb'\bINTERNALDATE "( ?\d{1,2}-[A-Za-z]{3}-\d{4} \d{2}:\d{2}:\d{2} [+-](?:[01]\d|2[0-3])[0-5]\d)"',
        data, re.I,
    )
    if len(values) != 1:
        raise UnclearDate
    try:
        date = parsedate_to_datetime(values[0].decode("ascii"))
        # Python returns a naive datetime for -0000, which still denotes UTC on the wire.
        if date.tzinfo is None:
            date = date.replace(tzinfo=timezone.utc)
        return int(date.timestamp())
    except (ValueError, OverflowError):
        raise UnclearDate from None


class ImapSSL(imaplib.IMAP4_SSL):
    def _create_socket(self, timeout):
        # Use imaplib's normal address selection and timeout before wrapping TLS.
        try:
            sock = imaplib.IMAP4._create_socket(self, timeout)
        except socket.gaierror as error:
            reason = "name_not_found" if error.errno == socket.EAI_NONAME else "resolver_failed"
            raise ImapConnectFailed("imap_dns_failed", reason) from None
        except TimeoutError:
            raise ImapConnectFailed("imap_tcp_failed", "timeout") from None
        except ConnectionRefusedError:
            raise ImapConnectFailed("imap_tcp_failed", "connection_refused") from None
        except OSError:
            raise ImapConnectFailed("imap_tcp_failed") from None

        tls_socket = None
        try:
            tls_socket = self.ssl_context.wrap_socket(sock, server_hostname=self.host)
            return tls_socket
        except ssl.SSLCertVerificationError as error:
            code = getattr(error, "verify_code", None)
            raise ImapConnectFailed("imap_tls_failed", "certificate_verification_failed", code) from None
        except TimeoutError:
            raise ImapConnectFailed("imap_tls_failed", "timeout") from None
        except (ssl.SSLEOFError, ssl.SSLZeroReturnError, ConnectionResetError):
            raise ImapConnectFailed("imap_tls_failed", "peer_closed") from None
        except ssl.SSLError as error:
            reason = "legacy_renegotiation_disabled" if error.reason == "UNSAFE_LEGACY_RENEGOTIATION_DISABLED" else None
            raise ImapConnectFailed("imap_tls_failed", reason) from None
        except Exception:
            raise ImapConnectFailed("imap_tls_failed") from None
        finally:
            # wrap_socket takes ownership on success. Close only a failed attempt.
            if tls_socket is None:
                with suppress(OSError):
                    sock.close()


def _open_imap(host, port, *, legacy=False):
    try:
        context = ssl.create_default_context()
        if legacy:
            if context.verify_mode != ssl.CERT_REQUIRED or not context.check_hostname:
                raise ValueError
            context.minimum_version = max(context.minimum_version, ssl.TLSVersion.TLSv1_2)
            context.options |= ssl.OP_LEGACY_SERVER_CONNECT | ssl.OP_NO_RENEGOTIATION
    except Exception:
        raise ImapConnectFailed("imap_tls_failed", "context_setup_failed") from None
    try:
        return ImapSSL(host, port, ssl_context=context, timeout=SOCKET_TIMEOUT)
    except ImapConnectFailed:
        raise
    except TimeoutError:
        raise ImapConnectFailed("imap_initial_response_failed", "timeout") from None
    except Exception:
        raise ImapConnectFailed("imap_initial_response_failed") from None


class Mailbox:
    def __init__(self, client, writable, check_time):
        self.client = client
        self.writable = writable
        self.selected = None
        self.check_time = check_time

    @classmethod
    def connect(cls, username, password, writable, check_time, *, host, port=993):
        check_time()
        try:
            client = _open_imap(host, port)
        except ImapConnectFailed as error:
            if (host, port) != SPMODE_IMAP_ENDPOINT or error.reason != "legacy_renegotiation_disabled":
                raise
            check_time()
            client = _open_imap(host, port, legacy=True)
            print('{"event":"imap_tls_legacy_server_connect"}', flush=True)
        try:
            # Quote the username explicitly to preserve embedded quotes and backslashes.
            user = '"' + username.replace("\\", "\\\\").replace('"', '\\"') + '"'
            try:
                ok(client.login(user, password))
            except Exception:
                raise ImapLoginFailed from None
            if writable:
                capabilities = b" ".join(ok(client.capability())).upper().split()
                if b"UIDPLUS" not in capabilities:
                    raise UnsafeMailbox
            return cls(client, writable, check_time)
        except Exception:
            try:
                client.shutdown()
            except Exception:
                pass
            raise

    def logout(self):
        try:
            self.client.logout()
        except Exception:
            pass

    def select(self, folder):
        if folder not in (INBOX, DEST) or (folder == DEST and not self.writable):
            raise UnsafeMailbox
        self.check_time()
        self.selected = None
        ok(self.client.select(folder, readonly=folder == DEST or not self.writable))
        if self.client.response("UIDNOTSTICKY")[1] != [None]:
            raise UnsafeMailbox
        validity, = self.client.response("UIDVALIDITY")[1]
        next_uid, = self.client.response("UIDNEXT")[1]
        self.selected = folder
        return Folder(number(int(validity)), number(int(next_uid)))

    def search(self, low, high):
        if low > high:
            return []
        self.check_time()
        result, = ok(self.client.uid("SEARCH", None, "UID", f"{number(low)}:{number(high)}"))
        ids = [number(int(item)) for item in result.split()]
        if len(ids) != len(set(ids)) or any(not low <= uid <= high for uid in ids):
            raise UnsafeMailbox
        return sorted(ids)

    def _fetch_response(self, key, fields):
        try:
            status, data = self.client.uid("FETCH", key, fields)
        except TimeoutError:
            raise FetchFailed("imap_fetch_timeout") from None
        except (OSError, imaplib.IMAP4.error):
            raise FetchFailed("imap_fetch_error") from None
        if status != "OK":
            raise FetchFailed("imap_fetch_rejected")
        return data

    def fetch(self, uid, *, arrived_since=None, skip_deleted=False, body_timings=None):
        """None denotes an absent UID. Classification may skip the body."""
        self.check_time()
        key = str(number(uid))
        fields = "(UID FLAGS RFC822.SIZE INTERNALDATE)" if arrived_since is not None else "(UID FLAGS RFC822.SIZE)"
        metadata = self._fetch_response(key, fields)
        if metadata == [None]:
            return None
        if len(metadata) != 1 or not isinstance(metadata[0], bytes):
            raise Unclear
        deleted = check_identity(metadata[0], uid)
        if deleted and skip_deleted:
            return Message(None, deleted)
        sizes = re.findall(rb"\bRFC822\.SIZE (\d+)\b", metadata[0], re.I)
        if len(sizes) != 1:
            raise Unclear
        size = int(sizes[0])
        if not deleted and arrived_since is not None and internal_date(metadata[0]) < arrived_since:
            return Message(None, deleted, older_than_cutoff=True)
        if size > MAX_BYTES:
            return Message(None, deleted)
        self.check_time()
        body_started = perf_counter_ns() if body_timings is not None else None
        data = self._fetch_response(key, "(UID FLAGS BODY.PEEK[])")
        if body_started is not None:
            body_timings["body_fetch_ms"] = round((perf_counter_ns() - body_started) / 1_000_000, 2)
        if data == [None]:
            return None
        if len(data) != 2 or not isinstance(data[0], tuple) or not isinstance(data[1], bytes):
            raise Unclear
        head, raw = data[0]
        # Some servers send UID or FLAGS after the literal.
        deleted = check_identity(head + b" " + data[1], uid) or deleted
        if not re.search(rb"\bBODY\[\] \{\d+\}$", head, re.I) or len(raw) != size:
            raise Unclear
        return Message(raw, deleted)

    def _write(self, command, uid, *args):
        if not self.writable or self.selected != INBOX:
            raise UnsafeMailbox
        self.check_time()
        result = self.client.uid(command, str(number(uid)), *args)
        if result[0] == "NO":
            raise Rejected
        ok(result)

    def copy(self, uid):
        self.client.response("COPYUID")  # discard stale responses
        self._write("COPY", uid, DEST)
        response = self.client.response("COPYUID")[1]
        if response == [None]:
            return None
        if len(response) != 1 or not re.fullmatch(rb"[0-9]+ [0-9]+ [0-9]+", response[0]):
            raise Unclear
        validity, source, dest = map(int, response[0].split())
        if source != uid or not 1 <= validity <= MAX_UID or not 1 <= dest <= MAX_UID:
            raise Unclear
        return validity, dest

    def mark(self, uid):
        self._write("STORE", uid, "+FLAGS.SILENT", r"(\Deleted)")

    def expunge(self, uid):
        self._write("EXPUNGE", uid)
