# Check eligible counts and exact duplicates before training or evaluation

Run from the imap-sift checkout in the training environment with the private paths substituted below. The confirmed-label reader verifies that each manifest matches its review database. Repeat batch tuples in a split as necessary.

This example only opens the specified splits. Omit any sealed evaluation files until they may be accessed for final evaluation. Use this count check to audit the intended training count; the model builder refuses a mismatch and duplicate eligible training messages. Resolve duplicate groups and re-create the split manifests and matching label records before evaluating; exact hash checks do not establish independence from near-duplicate templates, shared senders or dates.

```python
from collections import Counter
from hashlib import sha256
import sqlite3
from tools.pilot_review import PilotError, read_mail_bytes
from tools.train_baseline import CLASSES, TrainingError, read_training_labels

batches = {
    "training": [("TRAIN_MANIFEST", "TRAIN_REVIEWS", "human-review-only")],
    "calibration": [("CALIBRATION_MANIFEST", "CALIBRATION_REVIEWS", "human-review-only")],
}

seen = {}
for split, batch in batches.items():
    try:
        labels = read_training_labels(batch)
        counts = Counter(labels.values())
        eligible = {path: label for path, label in labels.items() if label in CLASSES}
        digests = Counter(sha256(read_mail_bytes(path)).digest() for path in eligible)
    except (OSError, ValueError, sqlite3.Error, PilotError, TrainingError):
        raise SystemExit("Unable to read and verify the specified labeled split.") from None
    print(split, "labels", dict(counts), "eligible", len(eligible),
          "exact_duplicate_eligible", sum(n - 1 for n in digests.values()))
    for earlier, previous in seen.items():
        print(earlier, split, "shared_unique_eligible_messages", len(digests.keys() & previous.keys()))
    seen[split] = digests
```

Only aggregate counts are printed. Do not proceed on the assumption that zero exact duplicate bytes means independent datasets; check repeated templates, group-related records and the dates relevant to the intended deployment as well. For a final evaluation, include the earlier splits when checking independence before scoring, without adapting the classifier using final evaluation outcomes.
