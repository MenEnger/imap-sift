---
name: imap-sift-label-eml
description: Prepare private EML exports for human labeling with imap-sift, organize samples and manifests, launch the local review interface, and summarize confirmed labels for training or evaluation.
license: Apache-2.0
---

# Label exported EML files

Prepare a traceable collection of human-confirmed labels without changing the user's mailbox or sending email content to a model service.

## Inputs

- Local EML export directory or an existing sample manifest and review database.
- Desired scope (all exported mail or selected folders, dates or sample counts) and the dataset's intended role (training, calibration, or evaluation).
- A private output location for manifests and label results. Ask the user whether source-folder labels should be treated as suggestions or already confirmed by their own review.

Example request: "I exported EMLs from two folders and want to label them for training in the browser."

## Workflow

1. Locate the imap-sift checkout (https://github.com/MenEnger/imap-sift). If absent, obtain the public source in the working environment as needed. Project paths are checkout-relative, including when the skill was installed elsewhere. Read `README.md` (EML inventory and Local LLM classification and review), `tools/eml_inventory.py`, `tools/pilot_review.py`, and `tools/pilot_review_app.py` as needed. Use the inventory tool for aggregate folder and date counts, missing dates, and potential Message-ID duplicates. Preserve original exports and treat folder names as private metadata.
2. Select samples according to the intended dataset role. Use distinct, stable sample identifiers, record inclusion criteria, and check duplicate EML bytes and possible Message-ID duplicates. Keep related duplicates in the same dataset partition when making splits. Source folders can inform selection, while labels reflect the user's actual review.
3. Prepare manifests with `source_directory` set to a child directory relative to the manifest's parent, and `files` containing `sample_id` and `relative_path` under that source directory. The current CLI supports 1–50 entries per manifest. IDs are unique within each manifest and use `pilot-` followed by two or three digits, for example `pilot-01`. For larger sets, use multiple batches. See [the minimal manifest and UI example](references/manifest-and-ui.md). Keep manifests and databases outside Git or under its ignored `local/` directory; verify destinations inside any checkout with `git check-ignore -- path` before writing private artifacts.
4. Use the documented review environment and `python tools/pilot_review.py prepare-review MANIFEST RESULTS_DB`, where `RESULTS_DB` has the `.sift-review.sqlite3` suffix and is separate from machine-labeling databases. Launch `python -m streamlit run tools/pilot_review_app.py --server.address=127.0.0.1 --browser.gatherUsageStats=false -- RESULTS_DB --manifest MANIFEST --blind`. Let the user review message data in this local interface. If the user prefers another language, localize the visible controls, help text and label display strings in `tools/pilot_review_app.py`. Preserve the stored label/reason codes, schema and original mail content, and verify the saved label code using a fictional message in a separate temporary review database (see the UI example above). Explain the labels: `ham` for genuine non-marketing mail, `marketing` for genuine first-party promotion, `spam` for suspected impersonation or deceptive solicitation, and `unknown` for insufficient evidence. Preserve uncertainty and deferred decisions; confirm only labels actually reviewed by the user.
5. Summarize progress using `python tools/pilot_review.py summary RESULTS_DB`. When other skills use these records, provide the matching manifest, review database, and source identifier `human-review-only` for a human-first database. Keep raw EML, identifiers, subjects, senders and message content out of chat, logs and shared artifacts.

## Deliverables

- One or more private selection manifests and local review databases matched to them, with the path and instructions to resume labeling.
- Aggregate counts by label, confirmation status, unknown/deferred count and any duplicate or sampling exclusions. Report incomplete labeling honestly.
- The dataset's intended use and the batch references required by the model-building or evaluation skill.
