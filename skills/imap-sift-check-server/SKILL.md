---
name: imap-sift-check-server
description: Check whether a specific IMAP server is compatible with imap-sift, including TLS, authentication, read-only polling, UIDPLUS and MOVE. Use before choosing a deployment or server-specific adaptation.
license: Apache-2.0
---

# Check an IMAP server

Determine which imap-sift operations the user's mail server supports and what still needs verification.

## Inputs

- Mail provider or server hostname, IMAP port, and authentication mechanism, if known.
- Intended use: read-only polling, quarantine, or native IMAP MOVE (optional).
- Server specification or permission to inspect a test mailbox (optional). For a live check, use credentials supplied through a private local mechanism; request only missing settings needed for the check.

Example request: "Can I use imap-sift with my mail server on port 993?"

## Workflow

1. Locate the imap-sift checkout (https://github.com/MenEnger/imap-sift). If absent, obtain the public source in the working environment as needed. All project paths below are relative to that checkout, even when this skill was installed elsewhere. Read `README.md` (Status and compatibility), `sift/mailbox.py`, and `infra/aws/README.md` (Polling and recovery).
2. Check the provider's IMAP documentation for implicit TLS, authentication, `UIDPLUS`, `MOVE`, and folder naming. If the user supplies a specification and requests a documents-only assessment, use that specification and identify missing or unverified claims; no credentials or live connection are needed for this assessment. For a current compatibility check, consult current provider documentation and distinguish its claims from observations. The supplied implementation uses polling, TLS with certificate and hostname verification, password-based `LOGIN`, and a top-level folder named `imap-sift` for quarantine.
3. If the user authorizes a live read-only check, establish a verifying TLS connection to the specified host, inspect the greeting and capabilities before and after authentication, and use `EXAMINE` for the inbox and `LIST` to check for the quarantine folder. If read-only destination selection is needed, use the confirming IMAP client directly; the supplied mailbox adapter only selects the destination during writable mode. Check whether UID metadata and `INTERNALDATE` are available. Use fictional messages for any body retrieval test. Keep credentials, mail content and identifiers out of chat and diagnostic output. Never weaken certificate or hostname verification to make the probe pass.
4. Assess ordinary read-only polling separately from quarantine. Read-only mode samples message bodies without using `INTERNALDATE` as a cutoff; `INTERNALDATE` is important for quarantine and restoration. `UIDPLUS` is required by the supplied quarantine implementation. A server advertising `MOVE` may support an adapted workflow; the supplied worker uses COPY, verification, STORE and UID EXPUNGE. COPYUID behavior, preserved internal dates on copy, and recovery after interrupted writes require additional evidence or synthetic write trials authorized by the user. Record unknowns instead of assuming compatibility.

## Deliverables

- A compatibility table with requirement, observed or documented support, evidence, and any unverified condition.
- A recommendation for the user's server: usable with the supplied implementation, requires adaptation, or needs further verification. Identify concrete blockers and whether read-only use is possible. Keep reports containing private server settings outside Git or at a verified ignored path.
- If adaptation is required, summarize the relevant requirements for `imap-sift-plan-adaptation`.
