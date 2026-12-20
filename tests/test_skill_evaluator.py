"""Synthetic regressions for the evaluation skill's reusable helper."""

from pathlib import Path
import runpy
import unittest

from sift.classifier import Classification


HELPER = Path(__file__).resolve().parents[1] / "skills" / "imap-sift-evaluate-classifier" / "scripts" / "evaluate.py"
evaluator = runpy.run_path(str(HELPER))


def decisions(rows):
    return [(truth, Classification(score > 0.5, score)) for truth, score in rows]


class SkillEvaluatorTest(unittest.TestCase):
    def test_calibration_then_independent_evaluation(self):
        calibration = decisions([(True, .8), (True, .6), (True, .5),
                                 (False, .55), (False, .2), (False, .1)])
        evaluate = decisions([(True, .9), (True, .56), (True, .55),
                              (False, .54), (False, .7), (False, .1)])
        threshold = evaluator["calibrate"](calibration, 0)
        self.assertEqual(threshold, .55)
        self.assertEqual(evaluator["confusion_counts"](calibration, threshold),
                         ({"TP": 2, "FP": 0, "FN": 1, "TN": 3}, 0))
        counts, missing = evaluator["confusion_counts"](evaluate, threshold)
        self.assertEqual(missing, 0)
        self.assertEqual(counts, {"TP": 2, "FP": 1, "FN": 1, "TN": 2})
        self.assertEqual(evaluator["metrics"](counts, 6)["false_positive_rate"],
                         {"numerator": 1, "denominator": 3, "value": 1 / 3})

    def test_calibration_with_tied_keep_scores(self):
        calibration = decisions([(False, .9), (False, .9), (False, .2), (True, .95)])
        threshold = evaluator["calibrate"](calibration, 1)
        self.assertEqual(threshold, .9)
        self.assertEqual(evaluator["confusion_counts"](calibration, threshold)[0]["FP"], 0)

    def test_boolean_and_score_coverage_have_distinct_counts(self):
        records = [(True, Classification(True)), (False, Classification(False, 0.5))]
        self.assertEqual(evaluator["confusion_counts"](records),
                         ({"TP": 1, "FP": 0, "FN": 0, "TN": 1}, 0))
        counts, missing = evaluator["confusion_counts"](records, 0.5)
        self.assertEqual(missing, 1)
        self.assertEqual(counts, {"TP": 0, "FP": 0, "FN": 0, "TN": 1})
        rates = evaluator["metrics"](counts, 3)
        self.assertEqual(rates["decision_coverage"], {"numerator": 1, "denominator": 3, "value": 1 / 3})
        self.assertIsNone(rates["recall"]["value"])

    def test_missing_class_cannot_calibrate(self):
        with self.assertRaises(evaluator["EvaluationError"]):
            evaluator["calibrate"](decisions([(True, .8)]), 0)

    def test_missing_score_cannot_calibrate(self):
        records = [(True, Classification(True)), (False, Classification(False, 0.5))]
        with self.assertRaises(evaluator["EvaluationError"]):
            evaluator["calibrate"](records, 0)
