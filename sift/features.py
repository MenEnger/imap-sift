"""Frozen STRUCTURED v3 preprocessing for the dependency-free worker.

The review and training tools are evolving independently. Keep the model's
reader stable. build_worker checks parity with tools.train_baseline on each
training row, and the synthetic tests cover HTML, MIME and header handling.
"""

from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from html.parser import HTMLParser
import re
from unicodedata import normalize
from urllib.parse import urlsplit


STRUCTURED = 3
HEADER_TEXT_LIMIT = 512
BODY_LIMIT = 8000
WEB_URL = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)
HOST = re.compile(r"[a-z0-9][a-z0-9.:-]*", re.IGNORECASE | re.ASCII)
DOMAIN_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", re.ASCII)
AUTH_RESULT = re.compile(r"^\s*(spf|dkim|dmarc|arc)\s*=\s*([a-z]+)\b", re.IGNORECASE | re.ASCII)
AUTH_DOMAIN = re.compile(r'\b(header\.from|header\.d|smtp\.mailfrom)\s*=\s*"?([a-z0-9.!#$%&\'*+/=?^_`{|}~@-]+)', re.IGNORECASE | re.ASCII)
AUTH_OUTCOMES = {"pass", "fail", "softfail", "neutral", "none", "temperror", "permerror", "policy", "hardfail"}


class HTMLText(HTMLParser):
    HIDDEN = {"script", "style", "head", "template"}
    BREAKS = {"br", "p", "div", "li", "tr", "td", "section", "blockquote"}
    TEXT_BREAKS = (BREAKS - {"td"}) | {"h1", "h2", "h3", "h4", "h5", "h6", "hr", "pre"}
    TEXT_SPACES = {"td", "th"}
    HTML_WHITESPACE = re.compile(r"[ \t\r\n\f\xa0]+")

    def __init__(self):
        super().__init__()
        self.parts = []
        self.text_parts = []
        self.hidden = []
        self.pre_depth = 0
        self.link_domains = set()

    def handle_starttag(self, tag, attrs):
        if tag in self.HIDDEN:
            self.hidden.append(tag)
        elif self.hidden:
            return
        elif tag in self.BREAKS:
            self.parts.append("\n")
        elif tag == "a":
            for name, value in attrs:
                if name == "href" and value and (host := web_host(value)):
                    self.link_domains.add(host)
        if not self.hidden:
            self.add_text_boundary(tag)
            if tag == "pre":
                self.pre_depth += 1

    def handle_endtag(self, tag):
        if self.hidden and tag == self.hidden[-1]:
            self.hidden.pop()
        elif not self.hidden and tag in self.BREAKS:
            self.parts.append("\n")
        if not self.hidden:
            self.add_text_boundary(tag)
            if tag == "pre" and self.pre_depth:
                self.pre_depth -= 1

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)
            text = data.replace("\r\n", "\n").replace("\r", "\n") if self.pre_depth else data
            self.text_parts.append(text if self.pre_depth else self.HTML_WHITESPACE.sub(" ", text))

    def add_text_boundary(self, tag: str):
        if tag in self.TEXT_BREAKS:
            self.text_parts.append("\n")
        elif tag in self.TEXT_SPACES:
            self.text_parts.append(" ")

    def readable_text(self) -> str:
        lines = (self.HTML_WHITESPACE.sub(" ", line).strip() for line in "".join(self.text_parts).split("\n"))
        return "\n".join(line for line in lines if line)


def parse_mail(raw: bytes) -> EmailMessage:
    return BytesParser(policy=policy.default).parsebytes(raw)


def inline_text(message: EmailMessage, subtype: str) -> str:
    part = message.get_body((subtype,))
    return part.get_content().strip() if part is not None and not part.get_filename() else ""


def web_host(url: str) -> str | None:
    try:
        parsed = urlsplit(url.strip().rstrip(".,;!?)}、。）」"))
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            return None
        host = parsed.hostname.encode("idna").decode().lower().rstrip(".")
    except (ValueError, UnicodeError):
        return None
    return host if len(host) <= 253 and HOST.fullmatch(host) else None


def header_evidence(message: EmailMessage) -> dict:
    reported = []
    for value in message.get_all("Authentication-Results", [])[:8]:
        authserv, *fields = str(value)[:4096].split(";")
        results = []
        for field in fields:
            match = AUTH_RESULT.match(field.lower())
            if match is None or match[2] not in AUTH_OUTCOMES:
                continue
            domains = {name: value.rsplit("@", 1)[-1] for name, value in AUTH_DOMAIN.findall(field.lower())}
            results.append({"method": match[1], "result": match[2], "domains": domains})
        reported.append({
            "authserv_id": authserv.split()[0][:253] if authserv.split() else "",
            "results": results,
        })
    return {
        "reply_to": str(message["Reply-To"] or "")[:512],
        "return_path": str(message["Return-Path"] or "")[:512],
        "sender_header": str(message["Sender"] or "")[:512],
        "to_present": "To" in message,
        "cc_present": "Cc" in message,
        "date": str(message["Date"] or "")[:128],
        "authentication_reports_unverified": reported,
        "dkim_signature_present": "DKIM-Signature" in message,
        "list_id": str(message["List-ID"] or "")[:256],
        "list_unsubscribe_present": "List-Unsubscribe" in message,
        "list_unsubscribe_one_click": "List-Unsubscribe-Post" in message,
        "in_reply_to_present": "In-Reply-To" in message,
        "references_present": "References" in message,
        "attachment_present": any(part.is_attachment() or part.get_filename() for part in message.walk()),
    }


def header_domain(message: EmailMessage, field: str) -> dict:
    values = message.get_all(field, [])
    if not values:
        return {"status": "missing", "domain": None}
    if len(values) != 1:
        return {"status": "ambiguous", "domain": None}
    header = values[0]
    if field == "Return-Path" and str(header).strip() == "<>":
        return {"status": "null_sender", "domain": None}
    try:
        if field == "Return-Path":
            header = policy.default.header_factory("From", str(header))
        addresses = header.addresses
        if len(addresses) > 1:
            return {"status": "ambiguous", "domain": None}
        if len(addresses) != 1 or not addresses[0].username:
            return {"status": "invalid", "domain": None}
        address = addresses[0]
        # The parser can recover an intact mailbox after an encoded display name.
        if header.defects and not (
            address.display_name
            and all(str(defect) == "missing trailing whitespace after encoded-word" for defect in header.defects)
        ):
            return {"status": "invalid", "domain": None}
        domain = address.domain.rstrip(".").encode("idna").decode().lower()
        if len(domain) <= 253 and all(DOMAIN_LABEL.fullmatch(label) for label in domain.split(".")):
            return {"status": "single", "domain": domain}
    except (ValueError, TypeError, AttributeError, IndexError, RecursionError):
        pass
    return {"status": "invalid", "domain": None}


def structured_header_facts(message: EmailMessage) -> dict:
    domains = {field: header_domain(message, name) for field, name in (
        ("from", "From"), ("reply_to", "Reply-To"), ("return_path", "Return-Path"),
    )}
    sender = domains["from"]["domain"]
    comparisons = {}
    for field in ("reply_to", "return_path"):
        other = domains[field]["domain"]
        comparisons[field] = ("match" if sender == other else "different") if sender and other else "unavailable"
    return {
        "domains": domains,
        "compared_with_from": comparisons,
        "authentication_results_origin": "unverified" if "Authentication-Results" in message else "missing",
    }


class LinkComparisonHTML(HTMLText):
    def __init__(self):
        super().__init__()
        self.anchor_host = None
        self.anchor_text = []
        self.comparisons = set()

    def finish_anchor(self):
        if self.anchor_host:
            for match in WEB_URL.finditer("".join(self.anchor_text)):
                if host := web_host(match.group()):
                    self.comparisons.add("match" if host == self.anchor_host else "different")
        self.anchor_host = None
        self.anchor_text.clear()

    def handle_starttag(self, tag, attrs):
        if tag == "a" and not self.hidden:
            self.finish_anchor()
            self.anchor_host = web_host(dict(attrs).get("href") or "")
        super().handle_starttag(tag, attrs)

    def handle_endtag(self, tag):
        if tag == "a" and not self.hidden:
            self.finish_anchor()
        super().handle_endtag(tag)

    def handle_data(self, data):
        if self.anchor_host and not self.hidden:
            self.anchor_text.append(data)
        super().handle_data(data)


def header_link_features(message, html: LinkComparisonHTML) -> dict[str, str]:
    facts = structured_header_facts(message)
    domains = facts["domains"]
    reply = facts["compared_with_from"]["reply_to"]
    features = {
        "reply_to_relation": domains["reply_to"]["status"] if reply == "unavailable" else reply,
        "auth_origin": facts["authentication_results_origin"],
        "html_link_presence": "present" if html.link_domains else "absent",
        "display_url_relation": "+".join(sorted(html.comparisons)) or "not_comparable",
    }
    reports = header_evidence(message)["authentication_reports_unverified"]
    for method, field in (("spf", "smtp.mailfrom"), ("dkim", "header.d"), ("dmarc", "header.from")):
        observations = set()
        for report in reports:
            for row in report["results"]:
                if row["method"] != method:
                    continue
                domain = row["domains"].get(field)
                if row["result"] == "pass":
                    sender_domain = domains["from"]["domain"]
                    if not sender_domain or not domain:
                        observations.add("pass_without_domain")
                    else:
                        observations.add("aligned_pass" if domain.rstrip(".") == sender_domain else "other_domain_pass")
                elif row["result"] in {"fail", "hardfail", "softfail"}:
                    observations.add("failure")
                else:
                    observations.add("other")
        features[f"{method}_reported"] = "+".join(sorted(observations)) or "missing"
    return features


def extract(raw: bytes) -> tuple[str, str, str, dict[str, str]]:
    message = parse_mail(raw)
    sender = normalize("NFKC", str(message["From"] or "")).strip()
    subject = normalize("NFKC", str(message["Subject"] or "")).strip()
    html = LinkComparisonHTML()
    html.feed(inline_text(message, "html"))
    html.close()
    html.finish_anchor()
    text = html.readable_text() or inline_text(message, "plain")
    body = normalize("NFKC", text).strip()
    return sender[:HEADER_TEXT_LIMIT], subject[:HEADER_TEXT_LIMIT], body[:BODY_LIMIT], header_link_features(message, html)
