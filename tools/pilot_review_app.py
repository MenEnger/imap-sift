"""Local review screen for the pilot result database."""

import argparse
from contextlib import closing
from email import policy
from email.parser import BytesHeaderParser
from hmac import compare_digest
from ipaddress import IPv4Address, IPv4Network
import json
import os
from pathlib import Path
import sqlite3
import sys

import streamlit as st

from eml_inventory import read_headers
from pilot_review import (
    DEMO_MAILS, HUMAN_REVIEW_MODE, PilotError, REASONS, SAMPLE_ID, STATUSES, demo_hash,
    demo_mail, html_to_markdown, inline_text, open_results, read_mail, read_manifest, source_matches,
)

HOME_NETWORKS = tuple(IPv4Network(network) for network in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))
AUDIT_REASON_LABELS = {
    "source": "From the quarantine folder",
    "low": "Low confidence or inconclusive",
    "auth": "Check authentication results",
    "disagreement": "Differs from confirmed labels for the same sender",
    "sample": "Sampled for review",
}


def allow_review_on_network(lan: bool) -> bool:
    address = st.get_option("server.address")
    if address == "127.0.0.1" and not lan:
        return True
    try:
        private = any(IPv4Address(address) in network for network in HOME_NETWORKS)
    except ValueError:
        private = False
    if not lan or not private:
        st.error("Use 127.0.0.1 for local review, or your computer's private IPv4 address and --lan for home-network review.")
        return False
    expected = os.environ.get("SIFT_REVIEW_ACCESS_CODE")
    if not expected:
        st.error("Set an access code to enable home-network review.")
        return False
    if st.session_state.get("lan-review-authorized"):
        return True
    with st.form("lan-review-login", clear_on_submit=True):
        supplied = st.text_input("Access code", type="password")
        submitted = st.form_submit_button("Open review")
    if submitted:
        if compare_digest(supplied.encode(), expected.encode()):
            st.session_state["lan-review-authorized"] = True
            st.rerun()
        st.error("Incorrect access code.")
    return False


def show_mail(source, sample_id):
    if not st.checkbox("Show subject, sender, and body", value=True, key=f"mail-{sample_id}"):
        return
    try:
        message = source(sample_id)
        for name, header in (
            ("Subject", "Subject"), ("From", "From"), ("Reply-To", "Reply-To"), ("To", "To"),
            ("CC", "Cc"), ("Date", "Date"), ("Authentication results (received header)", "Authentication-Results"),
        ):
            for value in message.get_all(header, []):
                st.text(f"{name}　{value}")
        filenames = [part.get_filename() for part in message.walk() if part.is_attachment() or part.get_filename()]
        if filenames:
            st.text("Attachments " + ", ".join(name or "Unnamed file" for name in filenames))
        plain = inline_text(message, "plain")
        html_text = html_to_markdown(inline_text(message, "html"))
        st.caption("Body (HTML converted to Markdown)" if html_text else "Body")
        st.code(html_text or plain or "No displayable body.", language=None, wrap_lines=True)
        if html_text and plain and html_text.split() != plain.split():
            with st.expander("Plain text version"):
                st.code(plain, language=None, wrap_lines=True)
    except (OSError, ValueError, TypeError, AttributeError, IndexError, KeyError, LookupError, RecursionError):
        st.warning("Unable to display part or all of the selected message.")


def jump_to(sample_id: str | None):
    st.session_state["review-target"] = sample_id
    st.rerun()


def read_bulk_suggestions(path: Path, digest: str, sample_ids) -> dict:
    with path.open("rb") as source:
        raw = source.read(128 * 1024 + 1)
    invalid = "The suggestions file does not match the manifest or has an invalid format."
    if len(raw) > 128 * 1024:
        raise PilotError(invalid)
    try:
        value = json.loads(raw)
    except (ValueError, UnicodeError):
        raise PilotError(invalid) from None
    if not isinstance(value, dict) or value.get("manifest_sha256") != digest:
        raise PilotError(invalid)
    suggestions = value.get("suggestions")
    if not isinstance(suggestions, dict) or not suggestions.keys() <= set(sample_ids):
        raise PilotError(invalid)
    for entry in suggestions.values():
        if not isinstance(entry, dict) or set(entry) != {"label", "highlights"}:
            raise PilotError(invalid)
        label, lines = entry["label"], entry["highlights"]
        if (not isinstance(label, str) or label not in REASONS or not isinstance(lines, list)
                or not 1 <= len(lines) <= 3 or any(not isinstance(line, str) or not line.strip()
                                                     or len(line) > 200 or len(line.splitlines()) != 1
                                                     for line in lines)):
            raise PilotError(invalid)
    return suggestions


def bulk_review_page(db: sqlite3.Connection, paths: dict, source, suggestions: dict):
    saved = dict(db.execute("SELECT sample_id, reviewed_label FROM result"))
    if saved.keys() != paths.keys():
        raise PilotError("The human review count does not match the manifest.")
    if st.session_state.pop("bulk-saved", False):
        st.success("Selected labels saved.")
    revision = st.session_state.get("bulk-revision", 0)
    snapshot = st.session_state.setdefault("bulk-snapshot", saved)
    finished = sum(label in REASONS for label in saved.values())
    st.caption(f"Confirmed {finished} / {len(saved)}")
    if snapshot != saved:
        st.warning("Another view updated the results. Reload the latest labels.")
        if st.button("Reload latest labels"):
            st.session_state["bulk-snapshot"] = saved
            st.session_state["bulk-revision"] = revision + 1
            st.rerun()
        return

    sample = st.selectbox("Message to preview", tuple(paths), index=None)
    if sample is not None:
        show_mail(source, sample)

    labels = tuple(REASONS)
    picks = []
    for column, name in zip(st.columns([3, 4, 3]), ("Message", "Content and suggested label", "Confirmed label")):
        column.markdown(f"**{name}**")
    parser = BytesHeaderParser(policy=policy.default)
    for key, path in paths.items():
        email_column, proposal_column, label_column = st.columns([3, 4, 3])
        email_column.markdown(f"**{key}**")
        try:
            with path.open("rb") as file:
                headers, status = read_headers(file)
            if status == "ok":
                mail = parser.parsebytes(headers)
                email_column.text(str(mail.get("Subject", "")))
                email_column.text(str(mail.get("From", "")))
        except (OSError, ValueError, TypeError, AttributeError, IndexError, RecursionError):
            email_column.caption("Unable to display the headers.")
        proposal = suggestions.get(key)
        if proposal:
            proposal_column.caption(f"Suggested label {proposal['label']}")
            proposal_column.text("\n".join(f"• {line}" for line in proposal["highlights"]))
        default = saved[key] or (proposal["label"] if proposal else None)
        chosen = label_column.radio(f"Label for {key}", labels,
                                    index=labels.index(default) if default in labels else None,
                                    horizontal=True, label_visibility="collapsed", key=f"bulk-{revision}-{key}")
        if chosen in REASONS and chosen != saved[key]:
            picks.append((chosen, key, saved[key]))

    if st.button("Save selected labels", disabled=not picks, key="bulk-save"):
        with db:
            db.execute("BEGIN IMMEDIATE")
            if dict(db.execute("SELECT sample_id, reviewed_label FROM result")) != snapshot:
                st.warning("Another view updated the results. Reload this page.")
                return
            db.executemany("UPDATE result SET reviewed_label = ?, deferred = 0 WHERE sample_id = ? AND reviewed_label IS ?",
                           picks)
        st.session_state["bulk-snapshot"] = saved | {key: label for label, key, _ in picks}
        st.session_state["bulk-revision"] = revision + 1
        st.session_state["bulk-saved"] = True
        st.rerun()


def review_page(db: sqlite3.Connection, source=None, blind: bool = False, reference=None,
                audit: bool = False, label_buttons: bool = False):
    comparing = reference is not None
    if st.session_state.pop("review-saved", False):
        st.success("Review saved.")

    audit_details = {}
    show_all = False
    if audit:
        audit_details = {sample_id: (score, selection) for sample_id, score, selection in db.execute(
            "SELECT sample_id, score, audit_reason FROM confidence"
        )}
        if not any(selection in AUDIT_REASON_LABELS for _, selection in audit_details.values()):
            raise PilotError("Prepare an audit selection first.")
        show_all = st.checkbox("Show all messages", key="audit-show-all")
    rows = {}
    for sample_id, *result in db.execute("""SELECT sample_id, status, label, reason, truncated, reviewed_label, deferred
        FROM result ORDER BY length(sample_id), sample_id"""):
        if not isinstance(sample_id, str) or not SAMPLE_ID.fullmatch(sample_id):
            raise PilotError("The results file contains an invalid sample ID.")
        if not audit or (sample_id in audit_details and (show_all or audit_details[sample_id][1] in AUDIT_REASON_LABELS)):
            rows[sample_id] = result
    sample_ids = tuple(rows)
    if audit and not show_all:
        audit_order = tuple(AUDIT_REASON_LABELS)
        sample_ids = tuple(sorted(sample_ids, key=lambda sample_id: audit_order.index(audit_details[sample_id][1])))
    pending = [sample_id for sample_id in sample_ids if rows[sample_id][-2] is None and not rows[sample_id][-1]]
    held = sum(bool(deferred) for *_, final, deferred in rows.values() if final is None)
    if not comparing:
        completed = len(rows) - len(pending) - held
        if rows:
            st.progress(completed / len(rows))
        st.caption(f"Reviewed {completed} / {len(rows)} · Deferred {held}")
    next_pending = pending[0] if pending else None
    differences = {}
    if comparing:
        if rows.keys() != reference.keys():
            raise PilotError("The model result count does not match the confirmed label count.")
        differences = {sample_id: state != "ok" or label != reference[sample_id]
                       for sample_id, (state, label, *_) in rows.items()}
        st.caption(f"Agreements with confirmed labels {len(rows) - sum(differences.values())} / {len(reference)}")
    first_difference = next((sample_id for sample_id in sample_ids if differences.get(sample_id)), None)
    if "review-target" in st.session_state:
        st.session_state["review-selection"] = st.session_state.pop("review-target")
    elif "review-selection" not in st.session_state or (
        st.session_state["review-selection"] is not None and st.session_state["review-selection"] not in rows
    ):
        st.session_state["review-selection"] = (first_difference or next(iter(sample_ids), None)) if comparing else next_pending

    def display_sample(sample_id):
        *_, final, deferred = rows[sample_id]
        if comparing:
            state = "Disagreement" if differences[sample_id] else "Agreement"
        else:
            state = "Reviewed" if final in REASONS else "Deferred" if deferred else "Unreviewed"
        return f"{sample_id} · {state}"

    selected = None
    if sample_ids:
        selected = st.selectbox("Message to display", sample_ids, index=None, key="review-selection",
                                format_func=display_sample)
        previous, following, resume = st.columns(3)
        resume_target = first_difference if comparing else next_pending
        resume_label = "First disagreement" if comparing else "Resume unreviewed"
        if resume.button(resume_label, disabled=resume_target is None or selected == resume_target, key="resume-review"):
            jump_to(resume_target)
    if selected:
        index = sample_ids.index(selected)
        if previous.button("Previous", disabled=index == 0, key="previous-mail"):
            jump_to(sample_ids[index - 1])
        if following.button("Next", disabled=index == len(sample_ids) - 1, key="next-mail"):
            jump_to(sample_ids[index + 1])
    if selected is None:
        if comparing:
            st.info("Choose a message to compare.")
        elif next_pending:
            st.info("Select Resume unreviewed to continue.")
        elif held:
            st.info("Some messages are deferred.")
            if st.button("Review deferred messages", key="resume-deferred"):
                with db:
                    db.executemany("UPDATE result SET deferred = 0 WHERE sample_id = ? AND reviewed_label IS NULL",
                                   ((sample_id,) for sample_id in sample_ids))
                first = next(sample_id for sample_id in sample_ids if rows[sample_id][-2] is None)
                jump_to(first)
        elif rows:
            st.success("All messages reviewed.")
        else:
            st.info("There are no classification results yet.")
        return

    sample_id = selected
    status, label, reason, truncated, reviewed_label, _ = rows[sample_id]
    if comparing:
        reviewed_label = reference[sample_id]
    suggestion = label if status == "ok" and label in REASONS else None
    st.subheader(sample_id)
    if audit:
        score, selection = audit_details[sample_id]
        st.write(f"Model confidence {score} / 5")
        if selection in AUDIT_REASON_LABELS:
            st.caption(AUDIT_REASON_LABELS[selection])
    if not blind:
        st.write(STATUSES.get(status, "Unknown processing status"))
        if suggestion:
            st.write(f"Model decision `{suggestion}`")
            st.write(f"Reason {REASONS[suggestion].get(reason, 'Unknown')}")
        if truncated:
            st.caption("The model received a truncated body.")
    if reviewed_label in REASONS:
        st.write(f"Confirmed label `{reviewed_label}`")
    if source is not None:
        show_mail(source, sample_id)
    if comparing:
        return

    labels = tuple(REASONS)
    final = None
    if label_buttons:
        for column, choice in zip(st.columns(len(labels)), labels, strict=True):
            if column.button(choice, key=f"direct-label-{sample_id}-{choice}"):
                final = choice
        hold = st.container()
    else:
        label_prompt = "Choose a label" if blind else "Corrected label"
        selected_label = st.selectbox(label_prompt, labels, index=None, key=f"label-{sample_id}")
        if blind:
            correct, hold = st.columns(2)
        else:
            approve, correct, hold = st.columns(3)
            if approve.button("Approve model decision", disabled=suggestion is None, key=f"approve-{sample_id}"):
                final = suggestion
        save_text = "Confirm label" if blind else "Save correction"
        if correct.button(save_text, disabled=selected_label is None, key=f"correct-{sample_id}"):
            final = selected_label
    if final is not None:
        with db:
            changed = db.execute("UPDATE result SET reviewed_label = ?, deferred = 0 WHERE sample_id = ? AND reviewed_label IS ?",
                                 (final, sample_id, reviewed_label))
        if not changed.rowcount:
            st.warning("The results changed. Reload this page.")
            return
        st.session_state["review-saved"] = True
        if reviewed_label is not None:
            st.rerun()
        jump_to(next((item for item in pending if item != sample_id), None))
    if reviewed_label is None and hold.button("Defer and continue", key=f"hold-{sample_id}"):
        with db:
            db.execute("UPDATE result SET deferred = 1 WHERE sample_id = ? AND reviewed_label IS NULL", (sample_id,))
        jump_to(next((item for item in pending if item != sample_id), None))


def page():
    parser = argparse.ArgumentParser()
    parser.add_argument("results", type=Path)
    parser.add_argument("--model")
    parser.add_argument("--lan", action="store_true")
    parser.add_argument("--blind", action="store_true")
    parser.add_argument("--label-buttons", action="store_true")
    parser.add_argument("--audit", action="store_true")
    parser.add_argument("--bulk", action="store_true")
    parser.add_argument("--suggestions", type=Path)
    parser.add_argument("--reference", type=Path)
    source_options = parser.add_mutually_exclusive_group()
    source_options.add_argument("--demo", action="store_true")
    source_options.add_argument("--manifest", type=Path)
    try:
        args = parser.parse_args(sys.argv[1:])
    except SystemExit:
        st.error("Specify the results file and view options after -- in the launch command.")
        return
    st.set_page_config(page_title="imap-sift trial review", layout="wide" if args.blind else "centered")
    st.title("Audit model labels" if args.audit else "Compare with confirmed labels" if args.reference
             else "Human-first labeling" if args.blind else "Trial review")
    if not allow_review_on_network(args.lan):
        return
    try:
        if args.blind and (not args.manifest or args.model):
            raise PilotError("Specify --manifest for human-first labeling.")
        if args.label_buttons and not args.blind:
            raise PilotError("Specify --blind to enable direct label buttons.")
        if (args.bulk or args.suggestions) and not args.blind:
            raise PilotError("Specify --blind and --manifest for bulk labeling.")
        if args.reference and (args.blind or not args.manifest or not args.model):
            raise PilotError("Specify --manifest and --model for comparison.")
        if args.audit and (args.blind or args.reference or not args.manifest or not args.model):
            raise PilotError("Specify --manifest and --model for an audit.")
        model = HUMAN_REVIEW_MODE if args.blind else args.model
        with closing(open_results(args.results, "ro" if args.reference else "rw")) as connection:
            source = None
            if args.demo or args.manifest:
                if not model:
                    raise PilotError("Specify the original --model to display message bodies.")
                if args.demo:
                    source_hash = demo_hash()
                    indexes = {f"pilot-{index + 1:02d}": index for index in range(len(DEMO_MAILS))}

                    def source(sample_id):
                        return demo_mail(indexes[sample_id])
                else:
                    samples, source_hash = read_manifest(args.manifest)
                    paths = dict(samples)

                    def source(sample_id):
                        return read_mail(paths[sample_id])
                if not source_matches(connection, source_hash, model):
                    raise PilotError("The results and source do not match. Specify the original manifest and model.")
            reference = None
            if args.reference:
                with closing(open_results(args.reference)) as frozen:
                    if not source_matches(frozen, source_hash, HUMAN_REVIEW_MODE):
                        raise PilotError("The confirmed labels do not match the manifest.")
                    reference = dict(frozen.execute("SELECT sample_id, reviewed_label FROM result"))
                if reference.keys() != paths.keys() or any(label not in REASONS for label in reference.values()):
                    raise PilotError("Specify a results file in which all labels are confirmed.")
            if args.blind and st.toggle("Bulk labeling", value=args.bulk or args.suggestions is not None):
                suggestions = read_bulk_suggestions(args.suggestions, source_hash, paths) if args.suggestions else {}
                bulk_review_page(connection, paths, source, suggestions)
            else:
                review_page(connection, source, blind=args.blind, reference=reference, audit=args.audit,
                            label_buttons=args.label_buttons)
    except PilotError as error:
        st.error(str(error))
    except (OSError, sqlite3.Error, ValueError, RuntimeError):
        st.error("Unable to open the results. Specify a results file created by the classification CLI.")


page()
