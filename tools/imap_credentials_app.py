"""Generate the local JSON value for imap-sift's SecureString parameter."""

import json

import streamlit as st

from infra.aws.worker import MAILBOX_ID_PATTERN, valid_credential_value, valid_imap_host


def take_inputs():
    st.session_state["imap_submission"] = (
        st.session_state["imap_host"],
        st.session_state["imap_port"],
        st.session_state["imap_mailbox_id"],
        st.session_state["imap_username"],
        st.session_state["imap_password"],
    )
    st.session_state["imap_username"] = ""
    st.session_state["imap_password"] = ""


def main():
    st.set_page_config(page_title="imap-sift IMAP credentials")
    st.title("Generate IMAP credentials JSON")
    if st.get_option("server.address") != "127.0.0.1":
        st.error("Launch with --server.address=127.0.0.1.")
        st.stop()

    st.write("Enter the host, port, and mailbox ID configured in SAM.")
    with st.form("imap-credentials"):
        st.text_input("IMAP hostname", key="imap_host")
        st.number_input("IMAP TLS port", min_value=1, max_value=65535, value=993, key="imap_port")
        st.text_input("Mailbox identifier (MailboxId)", key="imap_mailbox_id")
        st.text_input("IMAP username", type="password", key="imap_username")
        st.text_input("IMAP dedicated password", type="password", key="imap_password")
        st.form_submit_button("Show JSON for copying", on_click=take_inputs)

    submitted = st.session_state.pop("imap_submission", None)
    if submitted is None:
        return
    host, port, mailbox_id, username, password = submitted
    if not valid_imap_host(host) or not MAILBOX_ID_PATTERN.fullmatch(mailbox_id):
        st.error("Check the IMAP hostname and mailbox identifier.")
        return
    if not all(valid_credential_value(value) for value in (username, password)):
        st.error("Use nonblank printable ASCII characters in both credential fields.")
        return

    value = json.dumps({"host": host.lower(), "port": port, "mailbox_id": mailbox_id,
                        "username": username, "password": password}, separators=(",", ":"))
    if len(value.encode("utf-8")) > 4096:
        st.error("The generated JSON exceeds the Standard parameter limit of 4 KiB.")
        return

    st.caption("Copy the JSON from the code block and paste it into the Parameter Store value field.")
    st.code(value, language="json", wrap_lines=True)
    st.button("Clear JSON")


if __name__ == "__main__":
    main()
