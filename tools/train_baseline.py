"""Fit the IMAP-SIFT character n-gram baseline offline from human labels."""

import argparse
from collections import Counter
from contextlib import closing
from hashlib import sha256
import json
import os
from pathlib import Path
import sys
from tempfile import NamedTemporaryFile
from unicodedata import normalize

import joblib
import numpy as np
import sklearn
from sklearn.compose import ColumnTransformer
from sklearn.feature_extraction import DictVectorizer
from sklearn.feature_extraction.text import CountVectorizer
from sklearn.naive_bayes import MultinomialNB
from sklearn.pipeline import Pipeline

from .pilot_review import (
    BODY_LIMIT, HTMLText, PilotError, REASONS, WEB_URL, body_text, header_evidence, inline_text,
    open_results, parse_mail, read_mail_bytes, read_manifest, render_html, source_matches,
    structured_header_facts, web_host,
)


FIELDS = ("sender", "subject", "body")
MAX_FEATURES = (4096, 8192, 32768)
NGRAM_RANGE = (2, 4)
HEADER_TEXT_LIMIT = 512
MODEL_SUFFIX = ".sift-model.joblib"
CLASSES = {"ham": "keep", "marketing": "keep", "spam": "spam"}
PLAIN_FIRST = 1
HTML_FIRST = 2
STRUCTURED = 3
STRUCTURED_FIELD = "header_link"
MessageFeatures = tuple[str, str, str] | tuple[str, str, str, dict[str, str]]


class TrainingError(Exception):
    """A diagnostic that contains no message data."""


def read_training_labels(batches: list[tuple[str, str, str]]) -> dict[Path, str]:
    labels = {}
    for manifest, reviews, model in batches:
        samples, fingerprint = read_manifest(Path(manifest))
        with closing(open_results(Path(reviews))) as db:
            if not source_matches(db, fingerprint, model):
                raise TrainingError("The manifest does not match the label source.")
            confirmed = dict(db.execute("SELECT sample_id, reviewed_label FROM result"))
        if confirmed.keys() != {sample_id for sample_id, _ in samples}:
            raise TrainingError("The manifest and review result counts differ.")
        if any(label not in REASONS for label in confirmed.values()):
            raise TrainingError("Some labels are unconfirmed.")
        for sample_id, path in samples:
            if path in labels:
                raise TrainingError("The same EML appears in multiple manifests.")
            labels[path] = confirmed[sample_id]
    return labels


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


def message_features(raw: bytes, *, preprocessing_version: int = PLAIN_FIRST) -> tuple[MessageFeatures, int]:
    message = parse_mail(raw)
    sender = normalize("NFKC", str(message["From"] or "")).strip()
    subject = normalize("NFKC", str(message["Subject"] or "")).strip()
    if preprocessing_version == STRUCTURED:
        html = LinkComparisonHTML()
        html.feed(inline_text(message, "html"))
        html.close()
        html.finish_anchor()
        text = html.readable_text() or inline_text(message, "plain")
    elif preprocessing_version == HTML_FIRST:
        text = render_html(inline_text(message, "html")).readable_text() or inline_text(message, "plain")
    elif preprocessing_version == PLAIN_FIRST:
        text = body_text(message)
    else:
        raise ValueError("unsupported preprocessing version")
    body = normalize("NFKC", text).strip()
    fields = (sender[:HEADER_TEXT_LIMIT], subject[:HEADER_TEXT_LIMIT], body[:BODY_LIMIT])
    if preprocessing_version == STRUCTURED:
        return (*fields, header_link_features(message, html)), len(body)
    return fields, len(body)


def fit_baseline(labels: dict[Path, str], expected_count: int | None = None, *,
                 preprocessing_version: int = PLAIN_FIRST) -> dict:
    selected = [(path, CLASSES[label]) for path, label in labels.items() if label in CLASSES]
    if expected_count is not None and len(selected) != expected_count:
        raise TrainingError("The training count does not match the expected count.")
    class_counts = Counter(label for _, label in selected)
    if set(class_counts) != set(CLASSES.values()):
        raise TrainingError("Training requires both keep and spam messages.")

    features = []
    classes = []
    fingerprints = set()
    missing_body = truncated_body = 0
    for path, label in selected:
        try:
            raw = read_mail_bytes(path)
            fingerprint = sha256(raw).digest()
            if fingerprint in fingerprints:
                raise TrainingError("The training set contains duplicate EML content.")
            fields, body_length = message_features(raw, preprocessing_version=preprocessing_version)
        except TrainingError:
            raise
        except (OSError, ValueError, TypeError, AttributeError, IndexError, LookupError, RecursionError):
            raise TrainingError(f"Unable to parse training message {len(features) + 1}.") from None
        if not any(len(field) >= NGRAM_RANGE[0] for field in fields[:len(FIELDS)]):
            raise TrainingError(f"Training message {len(features) + 1} has no usable text.")
        fingerprints.add(fingerprint)
        features.append(fields)
        classes.append(label)
        missing_body += body_length == 0
        truncated_body += body_length > BODY_LIMIT

    matrix = np.asarray(features, dtype=object)
    vectorizers = [
        (field, CountVectorizer(analyzer="char", ngram_range=NGRAM_RANGE, max_features=limit), column)
        for column, (field, limit) in enumerate(zip(FIELDS, MAX_FEATURES))
        if any(len(value) >= NGRAM_RANGE[0] for value in matrix[:, column])
    ]
    input_fields = FIELDS
    if preprocessing_version == STRUCTURED:
        vectorizers.append((STRUCTURED_FIELD, DictVectorizer(), len(FIELDS)))
        input_fields = (*FIELDS, STRUCTURED_FIELD)
    pipeline = Pipeline([
        ("features", ColumnTransformer(vectorizers, sparse_threshold=1.0)),
        ("classifier", MultinomialNB(alpha=1.0, fit_prior=False)),
    ])
    pipeline.fit(matrix, classes)
    report = {
        "confirmed_labels": dict(Counter(labels.values())),
        "trained": len(features), "class_counts": dict(class_counts),
        "excluded_unknown": len(labels) - len(features),
        "missing_body": missing_body, "truncated_body": truncated_body,
        "fields": [field for field, _, _ in vectorizers],
        "feature_count": int(pipeline.named_steps["classifier"].n_features_in_),
        "scikit_learn_version": sklearn.__version__,
    }
    return {"format_version": 1, "preprocessing_version": preprocessing_version, "input_fields": input_fields,
            "report": report, "pipeline": pipeline}


def save_baseline(path: Path, artifact: dict):
    if not path.name.endswith(MODEL_SUFFIX):
        raise TrainingError(f"The model filename must end with {MODEL_SUFFIX}.")
    with NamedTemporaryFile(dir=path.parent, prefix=".baseline-", suffix=MODEL_SUFFIX) as output:
        joblib.dump(artifact, output, compress=3)
        output.flush()
        os.fsync(output.fileno())
        try:
            os.link(output.name, path)
        except FileExistsError:
            raise TrainingError("A model already exists. Choose a different output path.") from None


def main() -> int:
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("output", type=Path)
    cli.add_argument("--batch", action="append", nargs=3, metavar=("MANIFEST", "REVIEWS", "MODEL_ID"), required=True)
    cli.add_argument("--expected-count", type=int)
    preprocessing = cli.add_mutually_exclusive_group()
    preprocessing.add_argument("--html-first", action="store_true", help="prefer text extracted from inline HTML")
    preprocessing.add_argument("--structured-features", action="store_true",
                               help="use HTML-first text and separate header/link observations")
    args = cli.parse_args()
    os.umask(0o077)
    try:
        if not args.output.name.endswith(MODEL_SUFFIX) or not args.output.parent.is_dir():
            raise TrainingError(f"Specify an output path ending in {MODEL_SUFFIX} in an existing directory.")
        if args.output.exists() or args.output.is_symlink():
            raise TrainingError("A model already exists. Choose a different output path.")
        labels = read_training_labels(args.batch)
        version = STRUCTURED if args.structured_features else HTML_FIRST if args.html_first else PLAIN_FIRST
        artifact = fit_baseline(labels, args.expected_count, preprocessing_version=version)
        save_baseline(args.output, artifact)
        print(json.dumps(artifact["report"], ensure_ascii=False, sort_keys=True))
        return 0
    except (TrainingError, PilotError) as error:
        print(error, file=sys.stderr)
    except Exception:
        print("Local training or model export failed.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
