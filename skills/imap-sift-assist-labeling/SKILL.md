---
name: imap-sift-assist-labeling
description: Reduce manual EML labeling effort with local LLM suggestions, confidence-based audit sampling, blind review or bulk labeling in imap-sift. Preserve human confirmation of the final labels.
license: Apache-2.0
---

# Assist EML labeling

Provide draft labels and a focused review workflow so the user can spend more time on uncertain or conflicting messages.

## Inputs

- Private EML manifest(s) or an export directory from which to create them, and any existing human labels or review database.
- Local model identifier and API port in LM Studio, or the user's preferred permitted labeling method. Confirm whether the input language is suitable for the repository's Japanese-language prompts.
- The desired labeling volume and review approach: review all suggestions, prioritize uncertain results, bulk review, or blind human review with hints.

Example request: "Can a local LLM give me draft labels for these EMLs so I only need to review them?"

## Workflow

1. Locate the imap-sift checkout (https://github.com/MenEnger/imap-sift). If absent, obtain the public source in the working environment as needed. Project paths are checkout-relative, including when the skill was installed elsewhere. Read `README.md` (Local LLM classification and review), `tools/pilot_review.py`, and `tools/pilot_review_app.py`. Use `imap-sift-label-eml` as a reference for creating a private manifest and a human-first database when they do not exist.
2. Confirm the local model is loaded in LM Studio and the API is available on `127.0.0.1` at the intended port. Disable LM Link before using real messages because requests can otherwise be routed to another device. Use a fictional demo to check the requested model and output format. If the user wants an external model or other network transfer, clarify what data would leave their environment and obtain their authorization before submitting it.
3. Run `python tools/pilot_review.py run MANIFEST RESULTS_DB --model LOCAL_MODEL_ID --port PORT` in the documented review environment. Use a `.sift-review.sqlite3` path separate from any human-first database, with the same manifest's `pilot-` sample IDs. Verify any destination inside a Git checkout is ignored (`git check-ignore -- path`) or use a private directory outside Git. Use `--confidence` when the user wants confidence-based prioritization and `--reasoning-off` only when appropriate to the chosen model. The current prompts and demo are Japanese-language. Model outputs are draft labels and reasons; confidence is a self-assessment rather than a measured probability. Resume the matching result database if interrupted instead of replacing completed work. See [the command and response examples](references/local-review.md) for exact commands, output schemas and `invalid_response` troubleshooting.
4. Launch the local review UI with the matching database, `--manifest` and `--model`. If the user prefers another language, localize its visible controls, help text, label and reason display strings in `tools/pilot_review_app.py`, preserving stored codes, schemas, model prompts and original mail content. Verify the saved label code using a fictional message in a separate temporary review database. If confidence was collected, `prepare-audit` and the UI's `--audit` option prioritize unknown and lower-confidence cases plus a sample of other label/confidence groups. Before an audit of the full batch, compare `summary`'s processed and successful classification counts with the manifest size; resolve interrupted or failed classifications, or explicitly report a partial audit. Run `prepare-audit` again after resuming classification. Check aggregate results, let the user approve, correct or defer individual labels, and report the remaining workload. For human-first bulk review with preliminary suggestions, use the documented `--blind --bulk --suggestions SUGGESTIONS_JSON` workflow with a separate human-first database. The suggestions JSON contains `manifest_sha256` and a `suggestions` object keyed by sample ID, each with a `label` and one to three `highlights`; it must be prepared separately from the model results database. Bulk save confirms every selected label, including preselected suggestions: the user must review all selected rows before saving. Use blind review without suggestions or hints when independent labels are required for evaluation. Keep model suggestions distinct from final labels.
5. Summarize confirmed, deferred, unreviewed, corrected and failed classifications with denominators using the existing local tools. The `summary` command's pending count includes deferred messages, so report deferred as a subset of pending. An audit subset measures only the reviewed subset; preserve the sampling context when reporting its results. The standard training/evaluation label reader requires a confirmed label for every sample in a batch. Complete the remaining review or prepare a separate, traceable manifest and matching confirmed-label database for the intended subset. A confirmed `unknown` label is excluded from binary training and evaluation. Keep raw mail and individual label details private.

## Deliverables

- A private draft-label database including available reason codes and confidence values, with local review UI instructions and any prepared audit subset.
- An aggregate report of suggested, reviewed, corrected, deferred, failed and remaining labels, plus the final confirmed-label database and matching manifest when available.
- A clear status of which batches are ready for training or evaluation and which still need human confirmation.
