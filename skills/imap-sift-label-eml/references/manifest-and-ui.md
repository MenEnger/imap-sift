# Example manifest and localized label display

Paths in the manifest are relative to its parent directory and the child EML source folder. For example, for two fictional samples:

```text
private-batch/
├── manifest.json
└── eml/
    ├── inbox/meeting.eml
    └── junk/notice.eml
```

`manifest.json`:

```json
{
  "source_directory": "eml",
  "files": [
    {"sample_id": "pilot-01", "relative_path": "inbox/meeting.eml"},
    {"sample_id": "pilot-02", "relative_path": "junk/notice.eml"}
  ]
}
```

Folder membership does not confirm either label. Use the user's real selection criteria, with at most 50 entries per manifest. Store the manifest and the results database privately.

If the selected EMLs must live in a separate private output directory, copy only the selected files into its child source directory, preserving their bytes and folder distinctions. For example, with `SOURCE_EXPORT` and `PRIVATE_BATCH` pointing to the input and a fresh private batch directory:

```sh
mkdir -p "$PRIVATE_BATCH/eml/inbox" "$PRIVATE_BATCH/eml/junk"
cp "$SOURCE_EXPORT/inbox/meeting.eml" "$PRIVATE_BATCH/eml/inbox/meeting.eml"
cp "$SOURCE_EXPORT/junk/notice.eml" "$PRIVATE_BATCH/eml/junk/notice.eml"
```

Save the manifest next to the `eml/` directory as in the example above. When retaining the original EML directory is preferable, create the manifest in its parent instead and reference that child directory. Keep originals unmodified. Set `PRIVATE_BATCH` to the manifest's parent, then prepare and launch the review from the imap-sift checkout in the review environment:

```sh
python tools/pilot_review.py prepare-review "$PRIVATE_BATCH/manifest.json" "$PRIVATE_BATCH/human.sift-review.sqlite3"
python -m streamlit run tools/pilot_review_app.py --server.address=127.0.0.1 --browser.gatherUsageStats=false -- "$PRIVATE_BATCH/human.sift-review.sqlite3" --manifest "$PRIVATE_BATCH/manifest.json" --blind
```

## Example: translate a label selector

In `tools/pilot_review_app.py`, keep the options as the original label codes and translate their presentation with `format_func`. For a Japanese UI, one part of the translation might use this mapping:

```python
label_display = {
    "ham": "通常の連絡",
    "marketing": "正規の自社販促",
    "spam": "迷惑メール",
    "unknown": "判断材料不足",
}
selected_label = st.selectbox(
    "ラベルを選択", labels, format_func=label_display.get,
    index=None, key=f"label-{sample_id}",
)
```

Apply display translations consistently to bulk radio buttons, direct label buttons, reasons, errors and actions. Retain the original codes in saved selections and existing widget keys. For instance, the label displayed as `正規の自社販促` must still save as `marketing`.

The existing Streamlit AppTest examples in `tests/test_pilot_review.py` use a temporary manifest, fictional EML and a separate review database. To verify localization with that setup, use the original control keys and code values:

```python
app.selectbox(key="label-pilot-01").select("marketing").run()
app.button(key="correct-pilot-01").click().run()
assert db.execute(
    "SELECT reviewed_label FROM result WHERE sample_id = ?", ("pilot-01",)
).fetchone() == ("marketing",)
```

Here `app` is an AppTest instance in human-first mode and `db` is the connection to its temporary test review database. Verify translated display strings in the UI as well. Keep the user's actual labeling database out of these checks.
