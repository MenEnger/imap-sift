# Evaluate one labeled split at a time

The bundled `scripts/evaluate.py` accepts a verified NB-SVM model directory or a trusted single-file Python adapter with `load_classifier()`. It uses the imap-sift label reader, validates returned classifications, rejects exact duplicate readable EML among eligible samples in an evaluation split, and prints only aggregate results. Prepare a separate training, calibration and independent final evaluation split first, including checks for cross-split duplicates and grouped samples. Keep records private.

## Setup

Run in the imap-sift checkout with Python 3.15. The label reader is part of the training utilities and requires their dependencies, even when the classifier itself uses only the standard library.

```sh
python3.15 -m venv local/.venv-eval
local/.venv-eval/bin/python -m pip install -r requirements-train.txt
```

Set `EVALUATOR` to the absolute path of `scripts/evaluate.py` in this skill folder (from the installed skill or this checkout). Replace the other uppercase placeholders with the private manifest, review database, source identifier and model or classifier path. Use `--batch` repeatedly for additional batches in the **same split**. Human-first databases use `human-review-only` as their source identifier.

## Evaluate the current decisions

For the built-in NB-SVM, run:

```sh
local/.venv-eval/bin/python "$EVALUATOR" --checkout . --model-dir MODEL_DIR \
  --batch EVALUATION_MANIFEST EVALUATION_REVIEWS human-review-only
```

For a custom, trusted Python classifier, substitute `--classifier CLASSIFIER_PY` for `--model-dir MODEL_DIR`. The script uses the same `Classification.is_spam` decision as polling. It supports adapters using relative imports from `sift.classifier` in the packaged module context; supply additional intended dependencies in the evaluation environment if needed. Mock or avoid external API calls unless the user has authorized them.

## Calibrate a score rule and then evaluate it

If the user requires `score > threshold`, and has chosen a zero-false-positive budget for calibration, run the following on calibration batches only. Change the budget according to the user's chosen error tolerance. The script requires scores for all eligible samples and both binary classes for calibration, and selects the lowest cutoff respecting the keep-class false-positive budget.

```sh
local/.venv-eval/bin/python "$EVALUATOR" --checkout . --classifier CLASSIFIER_PY \
  --batch CALIBRATION_MANIFEST CALIBRATION_REVIEWS human-review-only \
  --calibrate-max-fp 0
```

Record the resulting numeric `threshold`. Freeze that value and evaluate on the independent final set. For example, if **your** calibration produced `0.55`:

```sh
local/.venv-eval/bin/python "$EVALUATOR" --checkout . --classifier CLASSIFIER_PY \
  --batch EVALUATION_MANIFEST EVALUATION_REVIEWS human-review-only \
  --threshold 0.55
```

At equal scores, this rule returns keep. Use the classifier's actual comparator when evaluating another decision rule. The script does not change the model or its threshold; update/version any chosen deployment artifact separately and verify that it matches the evaluated rule.

## Interpret the output

The JSON includes model ID, applied decision rule, initial label counts, excluded unknowns, errors, missing scores, TP/FP/FN/TN, and rates with explicit numerators and denominators. A missing metric has a null rate, not an assumed zero. Decision coverage counts successful decisions over all eligible samples; read errors, implementation failures, unclassifiable messages, and absent scores in score-based modes are unscored.

For example, a calibration with three keep and three spam samples might yield TP2/FP0/FN1/TN3. This would not establish zero false positives on real mail or an independent evaluation set. Report the calibration and independent evaluation results separately, along with limitations of label quality, duplicates, sampling and split independence. This example never trains or deploys a model.
