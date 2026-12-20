"""Offline equivalence and distribution tests. All EML bytes are synthetic."""

from contextlib import closing
from email.message import EmailMessage
from hashlib import sha256
import importlib.util
import json
import math
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from zipfile import ZipFile

from infra.aws.sift.features import extract
from infra.aws.sift.model import FILES, Model, ngrams
from tools import build_worker as build
from tools import pilot_review as pilot


def structured_mail():
    mail = EmailMessage()
    mail["From"] = "Ｔｅｓｔ <prize@example.test>"
    mail["Reply-To"] = "test@other.test"
    mail["Authentication-Results"] = (
        "mx.example.test; dkim=pass header.d=example.test; spf=fail; dmarc=pass header.from=else.test"
    )
    mail["Subject"] = "ＡＢ / PRIZE PRIZE"
    mail.set_content("hidden fallback")
    mail.add_alternative('<head>abc</head><p>prize prize 日本語</p>'
                         '<a href="https://one.test">https://two.test</a>'
                         '<script>script</script><pre>first\r\nsecond</pre>', subtype="html")
    mail.add_attachment(b"ignored", maintype="application", subtype="octet-stream", filename="file.txt")
    return mail.as_bytes()


@unittest.skipUnless(importlib.util.find_spec("sklearn"), "requires requirements-train.txt")
class WorkerModelTest(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)

    def test_structured_extraction_and_analyzer_match_reference(self):
        from sklearn.feature_extraction.text import CountVectorizer
        from tools.train_baseline import message_features, STRUCTURED

        analyze = CountVectorizer(analyzer="char", ngram_range=(2, 4)).build_analyzer()
        for text in ("ab  cd\nef\tgh", "PRIZE " * 7, "東京\r\n大阪\u3000\u3000港", "İÆab", ""):
            self.assertEqual(list(ngrams(text)), analyze(text))
        for raw in [structured_mail(), b"Subject: abc\r\n\r\n" + b"x" * 8010,
                    b"From: absent\r\nReply-To: <>\r\n\r\n", *[r for r, _ in build.synthetic_rows()]]:
            self.assertEqual(extract(raw), message_features(raw, preprocessing_version=STRUCTURED)[0])

    def test_export_matches_independent_sklearn_reference_and_strict_threshold(self):
        import numpy as np
        from sklearn.base import clone
        from sklearn.naive_bayes import MultinomialNB
        from sklearn.svm import LinearSVC
        from tools import train_baseline as reference

        rows = [*build.synthetic_rows(), (structured_mail(), "spam")]
        labels = {}
        for i, (raw, label) in enumerate(rows):
            path = self.root / f"{i}.eml"
            path.write_bytes(raw)
            labels[path] = "ham" if label == "keep" else "spam"
        baseline = reference.fit_baseline(labels, preprocessing_version=reference.STRUCTURED)
        vectorizer = clone(baseline["pipeline"].named_steps["features"]).set_params(body__binary=True)
        y = np.asarray([label for _, label in rows])

        def features(inputs):
            return np.array([reference.message_features(raw, preprocessing_version=reference.STRUCTURED)[0]
                             for raw in inputs], dtype=object)

        x = vectorizer.fit_transform(features([raw for raw, _ in rows]))
        nb = MultinomialNB(alpha=1.0, fit_prior=False).fit(x, y)
        ratio = nb.feature_log_prob_[1] - nb.feature_log_prob_[0]
        svc = LinearSVC(C=1.0, random_state=1212, max_iter=20000).fit(x.multiply(ratio).tocsr(), y)
        weights = svc.coef_[0]
        coef = ratio * (0.75 * np.mean(np.abs(weights)) + 0.25 * weights)
        samples = [raw for raw, _ in rows] + [
            b"Subject: PRIZE PRIZE PRIZE\r\n\r\nprize prize prize",
            b"From: meeting@example.test\r\n\r\nmeeting\nprize",
            b"Subject: unseen\r\n\r\n", structured_mail(),
        ]
        expected = vectorizer.transform(features(samples)) @ coef + svc.intercept_[0]
        payload, counts = build.fit(rows, "synthetic-v1", build.SYNTHETIC_THRESHOLD)
        self.assertEqual(counts, {"spam": 5, "keep": 4})
        model = Model.decode(*payload)
        actual = [model.score(raw) for raw in samples]
        np.testing.assert_allclose(actual, expected, atol=1e-13, rtol=0)
        self.assertFalse(model.isolate(build.SYNTHETIC_THRESHOLD))
        self.assertTrue(model.isolate(math.nextafter(build.SYNTHETIC_THRESHOLD, math.inf)))
        self.assertFalse(model.isolate(math.nextafter(build.SYNTHETIC_THRESHOLD, -math.inf)))

    def test_omitted_empty_columns_and_dense_features(self):
        payload, _ = build.fit([(b"Subject: ab\r\n\r\n", "keep"), (b"Subject: ab\r\n\r\nc", "spam")],
                               "dense", build.SYNTHETIC_THRESHOLD)
        model = Model.decode(*payload)
        self.assertEqual(model.weights["sender"], {})
        self.assertEqual(model.weights["body"], {})
        self.assertTrue(math.isfinite(model.score(b"Subject: ab\r\n\r\n")))

    def test_review_loader_reads_confirmed_labels_only_and_refuses_duplicates(self):
        from tools.train_baseline import TrainingError

        folder = self.root / "samples"
        folder.mkdir()
        manifest = self.root / "list.json"
        reviews = self.root / "local.sift-review.sqlite3"
        entries = []
        for i, (raw, _) in enumerate(build.synthetic_rows()):
            name = f"{i}.eml"
            (folder / name).write_bytes(raw)
            entries.append({"sample_id": f"pilot-{i:02d}", "relative_path": name})
        manifest.write_text(json.dumps(dict(source_directory="samples", files=entries)))
        samples, fingerprint = pilot.read_manifest(manifest)
        batch = [(str(manifest), str(reviews), pilot.HUMAN_REVIEW_MODE)]
        with closing(pilot.open_results(reviews, "rwc")) as db:
            pilot.prepare_review(db, samples, fingerprint)
            with self.assertRaises(TrainingError):
                list(build.reviewed_rows(batch, 8))
            with db:
                for (key, _), label in zip(samples, ["unknown", "marketing", "ham", "ham"] + ["spam"] * 4):
                    db.execute("UPDATE result SET reviewed_label = ? WHERE sample_id = ?", (label, key))
        rows = list(build.reviewed_rows(batch, 7))
        self.assertEqual([label for _, label in rows], ["keep"] * 3 + ["spam"] * 4)
        with self.assertRaises(ValueError):
            list(build.reviewed_rows(batch, 8))
        with self.assertRaises(ValueError):
            build.fit(rows + rows[:1], "duplicate", build.SYNTHETIC_THRESHOLD)
        self.assertEqual(build.fit(rows, "reviewed", build.SYNTHETIC_THRESHOLD)[1], {"keep": 3, "spam": 4})

    def test_corrupt_mismatched_unsupported_and_nonfinite_models_are_rejected(self):
        (manifest, data), _ = build.fit(build.synthetic_rows(), "synthetic-v1", build.SYNTHETIC_THRESHOLD)
        for key, value in (("threshold", 0.7), ("model_id", "different"), ("format", "v9"),
                           ("dependencies", {}), ("preprocessing_version", 4), ("sha256", "0" * 64)):
            changed = {**json.loads(manifest), key: value}
            with self.subTest(key=key), self.assertRaises(ValueError):
                Model.decode(build.encode(changed), data)
        bad = json.dumps({**json.loads(data), "intercept": float("inf")}).encode()
        changed = {**json.loads(manifest), "sha256": sha256(bad).hexdigest()}
        with self.assertRaises(ValueError):
            Model.decode(build.encode(changed), bad)

    def test_packaged_worker_imports_and_runs_trial_without_network_or_training_dependencies(self):
        directory = self.root / "model"
        build.export(directory, build.fit(build.synthetic_rows(), "synthetic-v1", build.SYNTHETIC_THRESHOLD)[0])
        (directory / "ignore.eml").write_bytes(b"private")
        (directory / "ignore.sqlite3").write_bytes(b"private")
        first, second = self.root / "first.zip", self.root / "second.zip"
        report = build.package(directory, first)
        self.assertEqual(build.package(directory, second), report)
        with self.assertRaises(FileExistsError):
            build.package(directory, first)
        with ZipFile(first) as bundle:
            self.assertEqual(set(bundle.namelist()), set(build.SOURCE_FILES) | {"model/" + k for k in FILES})
            self.assertEqual(report["expanded"], sum(info.file_size for info in bundle.infolist()))
            bundle.extractall(self.root / "unpacked")
        script = """
import os, sys
from unittest.mock import Mock
sys.path.insert(0, os.getcwd())
import worker
os.environ.update(WORKER_MODE='read_only', IMAP_PARAMETER_NAME='/test', STATE_TABLE='local',
                  IMAP_HOST='imap.spmode.ne.jp', IMAP_PORT='993', MAILBOX_ID='spmode_mail')
boto3 = sys.modules['boto3'] = Mock()
sys.modules['botocore'] = sys.modules['botocore.config'] = Mock()
boto3.client.return_value.get_parameter.return_value = {
    'Parameter': dict(Type='SecureString', Name='/test', Value='{"username":"user","password":"secret"}')}
mail = worker.Mailbox.connect = Mock()
mail.return_value.writable = False
mail.return_value.selected = "INBOX"
mail.return_value.select.return_value.next_uid = 2
mail.return_value.search.return_value = [1]
mail.return_value.fetch.return_value = Mock(deleted=False, older_than_cutoff=False,
                                          raw=b'Comparison: fictional\\r\\n\\r\\nprize prize')
assert worker.handler({}, Mock()) is None
assert [c.args[0] for c in boto3.client.call_args_list] == ['ssm']
mail.return_value.logout.assert_called_once()
"""
        result = subprocess.run([sys.executable, "-I", "-S", "-c", script], cwd=self.root / "unpacked",
                                capture_output=True, check=True, text=True)
        self.assertEqual(json.loads(result.stdout.splitlines()[-1])["processed"], 1)
        self.assertNotIn("secret", result.stdout + result.stderr)

        example = Path(__file__).resolve().parents[1] / "examples" / "keep_all_classifier.py"
        output = self.root / "custom.zip"
        build.package_classifier(example, output)
        with ZipFile(output) as bundle:
            self.assertEqual(set(bundle.namelist()), set(build.SOURCE_FILES) | {"sift/custom_classifier.py"})
            bundle.extractall(self.root / "unpacked-custom")
        result = subprocess.run([sys.executable, "-I", "-S", "-c", script], cwd=self.root / "unpacked-custom",
                                capture_output=True, check=True, text=True)
        logs = [json.loads(line) for line in result.stdout.splitlines()]
        decision, = [row for row in logs if "decision" in row]
        self.assertEqual(decision["modelId"], "example-keep-all-v1")
        self.assertEqual(decision["result"], "keep")
        self.assertIsNone(decision["score"])
        self.assertEqual(logs[-1]["processed"], 1)
        self.assertNotIn("secret", result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
