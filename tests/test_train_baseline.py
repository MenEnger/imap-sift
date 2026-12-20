from email.message import EmailMessage
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

try:
    from tools import train_baseline as baseline
except ModuleNotFoundError as error:
    if error.name not in {"sklearn", "numpy", "joblib"}:
        raise
    baseline = None

from tools.pilot_review import demo_mail


@unittest.skipIf(baseline is None, "Training dependencies are installed with requirements-train.txt")
class BaselineTests(unittest.TestCase):
    def test_html_first_uses_same_appointment_text_as_plain_and_records_version(self):
        message = EmailMessage()
        message["From"] = "office@example.test"
        message["Subject"] = "Appointment"
        message.set_content("Read the HTML version")
        message.add_alternative("<p>Your appointment is at 10.</p><script>ignored</script>", subtype="html")
        raw = message.as_bytes()
        self.assertEqual(baseline.message_features(raw)[0][2], "Read the HTML version")
        with TemporaryDirectory() as directory:
            root = Path(directory)
            keep, spam = root / "keep.eml", root / "spam.eml"
            keep.write_bytes(raw)
            spam.write_bytes(demo_mail(3).as_bytes())
            artifact = baseline.fit_baseline({keep: "ham", spam: "spam"},
                                             preprocessing_version=baseline.HTML_FIRST)
            self.assertEqual(artifact["preprocessing_version"], baseline.HTML_FIRST)
            features, _ = baseline.message_features(raw, preprocessing_version=artifact["preprocessing_version"])
            self.assertEqual(features[2], "Your appointment is at 10.")
            self.assertEqual(artifact["pipeline"].predict([features]).tolist(), ["keep"])

    def test_structured_features_compare_paired_urls_and_distinguish_missing_authentication(self):
        message = EmailMessage()
        message["From"] = "notice@sender.example.test"
        message["Reply-To"] = "contact@reply.example.test"
        message["Subject"] = "Fictional delivery notice"
        message.set_content("HTML notice")
        message.add_alternative(
            '<a href="https://display.example.test/1">https://display.example.test/1</a>'
            '<a href="https://destination.example.test/2"><b>https://shown.example.test/2</b></a>'
            '<a href="https://other.example.test/3">Open receipt</a>',
            subtype="html",
        )
        without_auth, _ = baseline.message_features(message.as_bytes(), preprocessing_version=baseline.STRUCTURED)
        self.assertEqual(without_auth[3]["auth_origin"], "missing")
        self.assertEqual(without_auth[3]["dmarc_reported"], "missing")
        message["Authentication-Results"] = (
            "mx.example.test; dkim=pass header.d=sender.example.test; dmarc=fail header.from=sender.example.test"
        )
        with_auth, _ = baseline.message_features(message.as_bytes(), preprocessing_version=baseline.STRUCTURED)
        self.assertEqual(with_auth[3]["auth_origin"], "unverified")
        self.assertEqual(with_auth[3]["dkim_reported"], "aligned_pass")
        self.assertEqual(with_auth[3]["dmarc_reported"], "failure")
        self.assertEqual(with_auth[3]["reply_to_relation"], "different")
        self.assertEqual(with_auth[3]["display_url_relation"], "different+match")
        self.assertTrue(all(".example.test" not in str(value) for value in with_auth[3].values()))
        with TemporaryDirectory() as directory:
            root = Path(directory)
            keep, spam = root / "keep.eml", root / "spam.eml"
            keep.write_bytes(demo_mail(0).as_bytes())
            spam.write_bytes(message.as_bytes())
            artifact = baseline.fit_baseline({keep: "ham", spam: "spam"},
                                             preprocessing_version=baseline.STRUCTURED)
            self.assertEqual(artifact["input_fields"], (*baseline.FIELDS, "header_link"))
            self.assertEqual(artifact["pipeline"].predict([with_auth]).tolist(), ["spam"])

    def test_round_trip_trains_three_fields_and_skips_unknown_without_reading_it(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            labels = {}
            for number, label in ((0, "ham"), (2, "marketing"), (3, "spam")):
                path = root / f"{number}.eml"
                path.write_bytes(demo_mail(number).as_bytes())
                labels[path] = label
            labels[root / "unavailable.eml"] = "unknown"
            artifact = baseline.fit_baseline(labels, expected_count=3)
            report = artifact["report"]
            self.assertEqual(report["class_counts"], {"keep": 2, "spam": 1})
            self.assertEqual(report["excluded_unknown"], 1)
            self.assertEqual(report["fields"], ["sender", "subject", "body"])
            output = root / "baseline.sift-model.joblib"
            baseline.save_baseline(output, artifact)
            self.assertEqual(output.stat().st_mode & 0o777, 0o600)
            restored = baseline.joblib.load(output)
            sample, _ = baseline.message_features(demo_mail(0).as_bytes())
            scores = restored["pipeline"].predict_proba(baseline.np.asarray([sample], dtype=object))
            self.assertEqual(scores.shape, (1, 2))
            self.assertAlmostEqual(float(scores.sum()), 1.0)
            with self.assertRaises(baseline.TrainingError):
                baseline.save_baseline(output, artifact)

    def test_duplicate_eml_is_rejected_without_exposing_its_path(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            raw = demo_mail(0).as_bytes()
            paths = [root / "fixture-left.eml", root / "fixture-right.eml"]
            for path in paths:
                path.write_bytes(raw)
            with self.assertRaises(baseline.TrainingError) as error:
                baseline.fit_baseline(dict(zip(paths, ("ham", "spam"))))
            self.assertNotIn("fixture-", str(error.exception))
