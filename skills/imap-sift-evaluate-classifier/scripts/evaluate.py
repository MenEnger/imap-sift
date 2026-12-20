"""Evaluate one private, human-reviewed split and print aggregate results."""

import argparse
from collections import Counter
from contextlib import redirect_stderr, redirect_stdout
from hashlib import sha256
import importlib.util
import json
import math
import os
from pathlib import Path
import sys


class EvaluationError(Exception):
    """An error that can be reported without revealing message data."""


def load_classifier(args):
    from sift.model import Model

    if args.model_dir is not None:
        return Model.load(args.model_dir)
    spec = importlib.util.spec_from_file_location("sift.custom_classifier", args.classifier)
    if spec is None or spec.loader is None:
        raise EvaluationError("Expected a Python classifier source file.")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module.load_classifier()


def collect_decisions(labels, classifier):
    from sift.classifier import Classification, UnclassifiableMessage
    from tools.pilot_review import read_mail_bytes
    from tools.train_baseline import CLASSES

    records = []
    seen = set()
    issues = Counter()
    for path, label in labels.items():
        if label not in CLASSES:
            continue
        try:
            raw = read_mail_bytes(path)
        except (OSError, ValueError):
            issues["read_errors"] += 1
            continue
        digest = sha256(raw).digest()
        if digest in seen:
            raise EvaluationError("Duplicate EML bytes in this split. Resolve duplicates before scoring.")
        seen.add(digest)
        try:
            result = classifier.classify(raw)
            if not isinstance(result, Classification):
                raise ValueError("Invalid classification result")
            result = Classification(result.is_spam, result.score)
        except UnclassifiableMessage:
            issues["unclassifiable"] += 1
        except Exception:
            issues["classifier_errors"] += 1
        else:
            records.append((label == "spam", result))
    return records, issues


def calibrate(records, max_fp):
    """Select the lowest score cutoff respecting the keep-class FP budget."""
    if any(result.score is None for _, result in records):
        raise EvaluationError("Calibration requires scores for every eligible sample.")
    keep_scores = sorted(result.score for truth, result in records if not truth)
    if not keep_scores or len(keep_scores) == len(records):
        raise EvaluationError("Calibration requires both keep and spam samples.")
    if max_fp < len(keep_scores):
        return keep_scores[-max_fp - 1]
    lowest = min(result.score for _, result in records)
    below = math.nextafter(lowest, -math.inf)
    return below if math.isfinite(below) else lowest


def confusion_counts(records, threshold=None):
    counts = {name: 0 for name in ("TP", "FP", "FN", "TN")}
    missing_scores = 0
    for truth, result in records:
        if threshold is None:
            prediction = result.is_spam
        else:
            if result.score is None:
                missing_scores += 1
                continue
            prediction = result.score > threshold
        outcome = ("TP" if prediction else "FN") if truth else ("FP" if prediction else "TN")
        counts[outcome] += 1
    return counts, missing_scores


def rate(numerator, denominator):
    return {"numerator": numerator, "denominator": denominator,
            "value": numerator / denominator if denominator else None}


def metrics(counts, eligible):
    tp, fp, fn, tn = (counts[key] for key in ("TP", "FP", "FN", "TN"))
    decided = tp + fp + fn + tn
    return {
        "precision": rate(tp, tp + fp),
        "recall": rate(tp, tp + fn),
        "false_positive_rate": rate(fp, fp + tn),
        "accuracy": rate(tp + tn, decided),
        "decision_coverage": rate(decided, eligible),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--checkout", type=Path, default=Path.cwd(), help="imap-sift repository root")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--model-dir", type=Path, help="NB-SVM model and manifest directory")
    source.add_argument("--classifier", type=Path, help="trusted Python source with load_classifier()")
    parser.add_argument("--batch", nargs=3, action="append", required=True,
                        metavar=("MANIFEST", "REVIEWS", "REVIEW_MODEL_ID"))
    decision = parser.add_mutually_exclusive_group()
    decision.add_argument("--threshold", type=float, help="apply strict score > threshold")
    decision.add_argument("--calibrate-max-fp", type=int, help="false-positive count budget on calibration data")
    args = parser.parse_args()
    if args.threshold is not None and not math.isfinite(args.threshold):
        parser.error("Threshold must be finite.")
    if args.calibrate_max_fp is not None and args.calibrate_max_fp < 0:
        parser.error("False-positive budget must be nonnegative.")
    checkout = args.checkout.resolve()
    if not (checkout / "sift" / "classifier.py").is_file():
        parser.error("Specify the imap-sift checkout with --checkout.")
    sys.path.insert(0, str(checkout))

    try:
        from sift.classifier import validate_classifier
        from tools.pilot_review import PilotError
        from tools.train_baseline import TrainingError, read_training_labels

        try:
            labels = read_training_labels(args.batch)
        except (PilotError, TrainingError) as error:
            raise EvaluationError(str(error)) from None
        counts = Counter(labels.values())
        eligible = counts["ham"] + counts["marketing"] + counts["spam"]
        with open(os.devnull, "w") as sink, redirect_stdout(sink), redirect_stderr(sink):
            classifier = load_classifier(args)
            model_id = validate_classifier(classifier)
            records, issues = collect_decisions(labels, classifier)

        threshold = args.threshold
        calibrating = args.calibrate_max_fp is not None
        if calibrating:
            if len(records) != eligible or any(result.score is None for _, result in records):
                raise EvaluationError("Calibration requires scores for every eligible sample; inspect decision coverage first.")
            threshold = calibrate(records, args.calibrate_max_fp)
        confusion, missing_scores = confusion_counts(records, threshold)
        report = {
            "model_id": model_id,
            "rule": "classifier" if threshold is None else "score > threshold",
            "threshold": threshold,
            "calibration_max_fp": args.calibrate_max_fp,
            "dataset_size": len(labels),
            "label_counts": {key: counts[key] for key in ("ham", "marketing", "spam", "unknown")},
            "eligible": eligible,
            "excluded_unknown": counts["unknown"],
            "issues": {key: issues[key] for key in ("read_errors", "unclassifiable", "classifier_errors")},
            "missing_scores": missing_scores,
            "confusion": confusion,
            "metrics": metrics(confusion, eligible),
        }
        print(json.dumps(report, sort_keys=True, allow_nan=False))
        return 0
    except EvaluationError as error:
        print(str(error), file=sys.stderr)
    except Exception:
        print("Evaluation failed. Check the labeled batches, classifier and local dependencies.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
