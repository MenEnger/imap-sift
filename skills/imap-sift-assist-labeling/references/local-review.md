# Local suggestions, audit, and review example

From the imap-sift checkout in the review environment, with LM Studio running locally and a private manifest available, choose actual values for the paths, model ID and port used below. Ensure the result database path has the `.sift-review.sqlite3` suffix and is dedicated to this model and run configuration.

```sh
python tools/pilot_review.py run MANIFEST RESULTS_DB --model LOCAL_MODEL_ID --port PORT --confidence
python tools/pilot_review.py summary RESULTS_DB
```

Check `processed`, the manifest's sample count, and `status.ok`. An interruption can leave some samples with no row; a completed but unsuccessful attempt leaves a row with an error status. `prepare-audit` rejects stored error rows, but a truncated run with only successful stored rows can still produce a partial audit selection. If the run stopped or had errors, repeat the same `run` command and settings against the same database. Samples with no row are processed, failed unreviewed rows are retried, and successful or already human-confirmed rows are retained. When the intended audit population is ready, run:

```sh
python tools/pilot_review.py prepare-audit RESULTS_DB
python -m streamlit run tools/pilot_review_app.py --server.address=127.0.0.1 --browser.gatherUsageStats=false -- RESULTS_DB --manifest MANIFEST --model LOCAL_MODEL_ID --audit
```

After resuming classification, repeat `summary` and `prepare-audit` before relying on the audit selection. The UI allows switching from the audit subset to all messages. Use `summary` to report confirmed, pending (including deferred), and corrected labels. Audit sampling alone does not confirm the remaining labels.

## Response formats and troubleshooting

In regular mode the expected structured response contains exactly a `label` and matching `reason`, e.g.:

```json
{"label":"ham","reason":"personal"}
```

If a regular-mode reason is valid but its label is inconsistent, the tool can retry requesting only a reason. In `--confidence` mode, the expected response has exactly `reason` and integer `confidence` (1–5); the tool derives the label from the reason.

```json
{"reason":"personal","confidence":4}
```

If `summary` reports `invalid_response`, test the configured model's structured response against the active schema in `tools/pilot_review.py` using a fictional message. For example, a confidence response that also returns a `label` is invalid. Check the reason enum and confidence range. Distinguish this from an `api_error` (connection or API failure) or an unreadable EML. Keep credentials and real model inputs out of diagnostics. When changing the selected model, confidence mode or reasoning settings, use a new result database; the run signature protects the consistency of resumed classifications.
