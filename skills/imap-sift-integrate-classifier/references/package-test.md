# Test a packaged classifier

Run from the imap-sift checkout. Replace `SOURCE` with the adapter source. Use fictional messages only and mock any external API. The example assumes the adapter needs only the standard library, as does the keep-all example.

```sh
tmp=$(mktemp -d)
python3.15 -m tools.build_worker package-classifier SOURCE --output "$tmp/worker.zip"
python3.15 -m zipfile -e "$tmp/worker.zip" "$tmp/unpacked"

python3.15 -I -S - "$tmp/unpacked" <<'PY'
import sys
sys.path.insert(0, sys.argv[1])
from sift.classifier import Classification, validate_classifier
from sift.custom_classifier import load_classifier

classifier = load_classifier()
print(validate_classifier(classifier))
raw = b"From: sender@example.test\r\nSubject: Fixture\r\n\r\nFictional message"
result = classifier.classify(raw)
assert isinstance(result, Classification)
Classification(result.is_spam, result.score)
print("Packaged classifier loaded and returned a valid decision")
PY
```

Run the classifier-specific fixture assertions against this extracted package as well. The isolated interpreter prevents the source checkout and installed training libraries from masking missing ZIP dependencies. For classifiers requiring additional packaged dependencies, run the same checks with the intended runtime's libraries available. This example verifies loading and a valid result; use representative labeled samples to evaluate decisions separately.

## Example for an existing score function

For a single-file package, include the user's reviewed score function in that source or explicitly extend the package to include its module and dependencies. A sibling Python file in the checkout is outside the supplied single-file builder's allowlist. This fictional adapter illustrates the pattern for a user-selected threshold of `0.6`:

```python
from email import policy
from email.parser import BytesParser
from .classifier import Classification


def score_message(raw_email):
    # Fictional fixture function; substitute the user's reviewed implementation.
    message = BytesParser(policy=policy.default).parsebytes(raw_email)
    return float(message["X-Fixture-Score"])


class Adapter:
    model_id = "fixture-score-v1"

    def classify(self, raw_email):
        score = score_message(raw_email)
        return Classification(score > 0.6, score)


def load_classifier():
    return Adapter()
```

For this particular fictional decision rule, replace the generic package check's `raw = ...`, `result = ...`, and `Classification(...)` lines (including the result-type assertion) with these two boundary fixtures. Keep the isolated interpreter setup and `classifier = load_classifier()` above them.

```python
assert not classifier.classify(b"X-Fixture-Score: 0.6\r\n\r\nFixture").is_spam
assert classifier.classify(b"X-Fixture-Score: 0.61\r\n\r\nFixture").is_spam
```

The threshold and comparison here are part of the fictional user's rule. Use the real classifier's specified decision rule in the adapter and its tests.
