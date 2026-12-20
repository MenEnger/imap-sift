from contextlib import closing, redirect_stdout
from email.message import EmailMessage
from io import StringIO
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from tools import pilot_review


class PilotTests(unittest.TestCase):
    def test_demo_uses_fictional_family_mail_and_prints_only_counts(self):
        with TemporaryDirectory() as directory:
            results = Path(directory) / "demo.sift-review.sqlite3"
            with patch.object(sys, "argv", ["pilot_review.py", "demo", str(results), "--model", "fake-local-model"]), \
                    patch.object(pilot_review.os, "umask"), \
                    patch.object(pilot_review, "classify", return_value=("ok", "ham", "personal")) as classify, \
                    redirect_stdout(StringIO()) as output:
                self.assertEqual(pilot_review.main(), 0)
            first_mail = classify.call_args_list[0].args[2]
            self.assertIn("family@example.test", first_mail["sender"])
            self.assertEqual(json.loads(output.getvalue())["processed"], 4)
            self.assertNotIn(first_mail["body"], output.getvalue())
            self.assertNotIn(first_mail["body"].encode(), results.read_bytes())

    def test_html_extraction_skips_file_attachments_and_inactive_content(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "sample.eml"
            mail = EmailMessage()
            mail["From"] = "family@example.test"
            mail["Subject"] = "日曜日の予定"
            mail["Authentication-Results"] = "mx.example.test; dmarc=pass header.from=example.test"
            mail["Reply-To"] = "reply@example.test"
            mail["List-Unsubscribe"] = "<https://lists.example.test/stop>"
            mail.set_content('<p>日曜に会いましょう</p><a href="https://landing.example.test/path?token=secret">'
                             'https://visible.example.test</a><script>hidden</script><img src="https://image.example.test/image">',
                             subtype="html")
            mail.add_attachment("attached text", filename="attachment.txt")
            path.write_bytes(mail.as_bytes())
            payload, truncated = pilot_review.mail_input(path)
        self.assertEqual(payload["body"], "日曜に会いましょう\nhttps://visible.example.test")
        self.assertEqual(payload["visible_link_domains"], ["visible.example.test"])
        self.assertEqual(payload["html_target_domains"], ["landing.example.test"])
        self.assertEqual(payload["headers"]["reply_to"], "reply@example.test")
        self.assertTrue(payload["headers"]["list_unsubscribe_present"])
        self.assertTrue(payload["headers"]["attachment_present"])
        self.assertEqual(payload["headers"]["authentication_reports_unverified"], [{
            "authserv_id": "mx.example.test", "results": [
                {"method": "dmarc", "result": "pass", "domains": {"header.from": "example.test"}},
            ],
        }])
        self.assertNotIn("token=secret", json.dumps(payload))
        self.assertFalse(truncated)

    def test_html_markdown_preserves_semantics_and_flattens_presentation_tables(self):
        markdown = pilot_review.html_to_markdown(
            "<h1>Statement</h1><p>First paragraph</p><p>Second paragraph</p>"
            "<ul><li>One item</li></ul>"
            '<table role="presentation"><tr><td>Account</td><td>Summary</td></tr></table>'
            "<table><tr><th>Fee</th><th>Amount</th></tr><tr><td>Base</td><td>100</td></tr></table>"
            '<p><a href="https://example.test/token">Receipt</a>'
            '<img src="https://example.test/pixel" alt=""></p><script>hidden()</script>'
        )
        self.assertIn("# Statement\n\nFirst paragraph\n\nSecond paragraph", markdown)
        self.assertIn("- One item", markdown)
        self.assertIn("Account Summary", markdown)
        self.assertIn("| Fee | Amount |\n| --- | --- |\n| Base | 100 |", markdown)
        self.assertIn("Receipt", markdown)
        self.assertNotIn("https://example.test", markdown)
        self.assertNotIn("hidden()", markdown)

    def test_html_markdown_retains_image_link_destinations_as_code(self):
        html = (
            '<p><a href="https://operator.example.test/home">会社ホーム</a></p>'
            '<p><a href="https://destination.example.test/login?a=1&amp;b=2">'
            '<img alt="続ける" src="https://images.example.test/button.png"></a></p>'
            '<p><a href="https://no-alt.example.test/"><img src="cid:inline-button"></a></p>'
            '<a href="https://hidden.example.test/" hidden><img alt="隠す"></a>'
        )
        markdown = pilot_review.html_to_markdown(html)
        self.assertIn("続ける（画像リンク先 `https://destination.example.test/login?a=1&b=2`）", markdown)
        self.assertIn("（画像リンク先 `https://no-alt.example.test/`）", markdown)
        self.assertIn("会社ホーム", markdown)
        for excluded in ("operator.example.test", "images.example.test", "inline-button", "hidden.example.test", "]("):
            self.assertNotIn(excluded, markdown)
        self.assertEqual(pilot_review.html_to_markdown(html, include_image_links=False), "会社ホーム\n\n続ける")

    def test_new_runs_use_markdown_and_existing_runs_keep_their_body_selection(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            message = EmailMessage()
            message.set_content("HTML-only notice. See https://plain.example.test.")
            message.add_alternative(
                "<table>\n  <tr>\n <td>Actual appointment</td>\n <td>details</td></tr></table>",
                subtype="html",
            )
            path = root / "sample.eml"
            path.write_bytes(message.as_bytes())
            samples = [("pilot-01", path)]
            for existing in (None, "plain_first", "html_first", "html_compact", pilot_review.LEGACY_HTML_BODY_SOURCE):
                with self.subTest(existing=existing), closing(pilot_review.open_results(
                    root / f"run-{existing}.sift-review.sqlite3", "rwc"
                )) as db, patch.object(
                    pilot_review, "classify_with_confidence", return_value=("ok", "ham", "transaction", 4)
                ) as classify, redirect_stdout(StringIO()):
                    if existing:
                        pilot_review.prepare_store(db, "fixture", "model", confidence_mode=True, body_source=existing)
                    self.assertEqual(pilot_review.process(db, samples, "fixture", "model", 1234,
                                                          confidence_mode=True), 0)
                    payload = classify.call_args.args[2]
                    expected = {
                        None: "Actual appointment details",
                        "plain_first": "HTML-only notice. See https://plain.example.test.",
                        "html_first": "Actual appointment\n\n \ndetails",
                        "html_compact": "Actual appointment details",
                        pilot_review.LEGACY_HTML_BODY_SOURCE: "Actual appointment details",
                    }
                    self.assertEqual(payload["body"], expected[existing])
                    self.assertEqual(payload["visible_link_domains"], ["plain.example.test"])
                    self.assertTrue(pilot_review.source_matches(db, "fixture", "model"))

    def test_image_only_button_is_available_to_new_qwen_runs(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "image-button.eml"
            mail = EmailMessage()
            mail["From"] = "sender@example.test"
            mail["Subject"] = "Fictional notice"
            mail.set_content(
                '<a href="https://button.example.test/verify"><img src="cid:inline"></a>',
                subtype="html",
            )
            path.write_bytes(mail.as_bytes())
            new, _ = pilot_review.mail_input(path, body_source=pilot_review.HTML_BODY_SOURCE)
            legacy, _ = pilot_review.mail_input(path, body_source=pilot_review.LEGACY_HTML_BODY_SOURCE)
        self.assertIn("画像リンク先 `https://button.example.test/verify`", new["body"])
        self.assertEqual(new["html_target_domains"], ["button.example.test"])
        self.assertEqual(new["visible_link_domains"], [])
        self.assertTrue(legacy["body_missing"])

    def test_new_body_format_can_classify_an_empty_body_using_headers(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "empty.eml"
            message = EmailMessage()
            message["From"] = "sender@example.test"
            message["Subject"] = "Fictional notice"
            message.set_content("")
            message.add_attachment("Attachment is not a body", filename="attachment.txt")
            path.write_bytes(message.as_bytes())
            payload, truncated = pilot_review.mail_input(path, body_source=pilot_review.HTML_BODY_SOURCE)
            self.assertTrue(payload["body_missing"])
            self.assertEqual(payload["body"], "")
            self.assertEqual(payload["subject"], "Fictional notice")
            self.assertFalse(truncated)
            with self.assertRaisesRegex(ValueError, "no readable inline body"):
                pilot_review.mail_input(path)

    def test_header_facts_compare_domains_and_do_not_trust_authentication_claims(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "sample.eml"
            mail = EmailMessage()
            mail["From"] = "Example <notice@Example.Test>"
            mail["Reply-To"] = "reply@another.test"
            mail["Return-Path"] = "<bounce@EXAMPLE.TEST>"
            mail["Authentication-Results"] = "mx.example.test; dmarc=pass header.from=example.test"
            mail.set_content("Synthetic message")
            path.write_bytes(mail.as_bytes())
            self.assertNotIn("header_facts", pilot_review.mail_input(path)[0])
            facts = pilot_review.mail_input(path, include_header_facts=True)[0]["header_facts"]
            self.assertEqual(facts["domains"]["from"], {"status": "single", "domain": "example.test"})
            self.assertEqual(facts["compared_with_from"], {"reply_to": "different", "return_path": "match"})
            self.assertEqual(facts["authentication_results_origin"], "unverified")

    def test_header_facts_distinguish_missing_multiple_invalid_and_null_sender(self):
        mail = pilot_review.parse_mail(
            b"From: one@example.test\r\nFrom: two@example.test\r\n"
            b"Reply-To: local-only\r\nReturn-Path: <>\r\n\r\nSynthetic message"
        )
        facts = pilot_review.structured_header_facts(mail)
        self.assertEqual({key: value["status"] for key, value in facts["domains"].items()},
                         {"from": "ambiguous", "reply_to": "invalid", "return_path": "null_sender"})
        self.assertEqual(facts["compared_with_from"], {"reply_to": "unavailable", "return_path": "unavailable"})
        self.assertEqual(facts["authentication_results_origin"], "missing")
        self.assertEqual(pilot_review.header_domain(mail, "Sender")["status"], "missing")

    def test_header_facts_recover_domain_after_encoded_display_name(self):
        mail = pilot_review.parse_mail(
            b"From: =?utf-8?B?44OG44K544OI?=<sender@example.test>\r\n"
            b"Reply-To: reply@EXAMPLE.TEST\r\n\r\nSynthetic message"
        )
        facts = pilot_review.structured_header_facts(mail)
        self.assertEqual(facts["compared_with_from"]["reply_to"], "match")

    def test_api_body_echo_is_rejected_and_not_stored(self):
        secret = "fictional-message-body-marker"
        with TemporaryDirectory() as directory, patch.object(pilot_review, "HTTPConnection") as connect:
            path = Path(directory) / "sample.eml"
            mail = EmailMessage()
            mail.set_content(secret)
            path.write_bytes(mail.as_bytes())
            results = Path(directory) / "demo.sift-review.sqlite3"
            response = connect.return_value.getresponse.return_value.__enter__.return_value
            response.status = 200
            response.read.return_value = json.dumps({"choices": [{
                "finish_reason": "stop",
                "message": {"content": json.dumps({"label": "ham", "reason": secret})},
            }]}).encode()
            with closing(pilot_review.open_results(results, "rwc")) as db:
                pilot_review.prepare_store(db, "sample", "fake-local-model")
                pilot_review.run_pilot(db, [("pilot-01", path)], "fake-local-model", 1234)
                self.assertEqual(db.execute("SELECT status, label, reason FROM result").fetchone(),
                                 ("invalid_response", None, None))
                self.assertEqual(pilot_review.summary(db)["status"], {"invalid_response": 1})
            self.assertNotIn(secret.encode(), results.read_bytes())
            connect.assert_called_once_with("127.0.0.1", 1234, timeout=120)
            method, endpoint, request, _ = connect.return_value.request.call_args.args
            self.assertEqual((method, endpoint), ("POST", "/v1/chat/completions"))
            self.assertIn(secret, request)
            self.assertNotIn("tools", json.loads(request))

    def test_inconsistent_label_and_reason_are_retried_as_one_decision(self):
        with patch.object(pilot_review, "request_decision", side_effect=[
            ("ok", {"label": "ham", "reason": "impersonation"}),
            ("ok", {"reason": "insufficient_evidence"}),
        ]) as decide:
            result = pilot_review.classify("local", 1234, {"body": "Fictional mail"}, False)
        self.assertEqual(result, ("ok", "unknown", "insufficient_evidence"))
        schema = decide.call_args.args[1]["response_format"]["json_schema"]["schema"]
        self.assertEqual(set(schema["properties"]), {"reason"})

    def test_confidence_requires_an_integer_in_range_and_uses_qwen_reason(self):
        for score in (0, 6, True, "4"):
            with self.subTest(score=score), patch.object(pilot_review, "request_decision", return_value=(
                "ok", {"reason": "promotion", "confidence": score},
            )):
                self.assertEqual(pilot_review.classify_with_confidence("local", 1234, {}, False, True),
                                 ("invalid_response", None, None, None))
        with patch.object(pilot_review, "request_decision", return_value=(
            "ok", {"reason": "promotion", "confidence": 4},
        )) as request:
            self.assertEqual(pilot_review.classify_with_confidence("local", 1234, {"body": "架空"}, False, True),
                             ("ok", "marketing", "promotion", 4))
        payload = request.call_args.args[1]
        self.assertEqual(payload["reasoning_effort"], "none")
        self.assertIn("架空", payload["messages"][1]["content"])

    def test_audit_selects_all_low_and_unknown_then_samples_each_remaining_group(self):
        with TemporaryDirectory() as directory:
            results = Path(directory) / "audit.sift-review.sqlite3"
            with closing(pilot_review.open_results(results, "rwc")) as db:
                pilot_review.prepare_store(db, "fixture", "local", confidence_mode=True)
                fixture = [("pilot-81", "ham", 2), ("pilot-82", "unknown", 5), ("pilot-83", "spam", 3)] + [
                    (f"pilot-{index}", "marketing", 5) for index in range(100, 111)
                ]
                with db:
                    for sample, label, score in fixture:
                        db.execute("INSERT INTO result (sample_id, status, label, truncated) VALUES (?, 'ok', ?, 0)", (sample, label))
                        db.execute("INSERT INTO confidence (sample_id, score) VALUES (?, ?)", (sample, score))
                report = pilot_review.prepare_audit(db)
                self.assertEqual(report["audit"], {"low": 2, "sample": 3})
                self.assertEqual(report, pilot_review.prepare_audit(db))
                self.assertEqual(db.execute("SELECT COUNT(*) FROM result WHERE reviewed_label IS NOT NULL").fetchone(), (0,))
                # A resumed classification can add required review entries.
                with db:
                    db.execute("INSERT INTO result (sample_id, status, label, truncated) VALUES ('pilot-999', 'ok', 'unknown', 0)")
                    db.execute("INSERT INTO confidence (sample_id, score) VALUES ('pilot-999', 5)")
                updated = pilot_review.prepare_audit(db)
                self.assertEqual(updated["audit"], {"low": 3, "sample": 3})
                self.assertEqual(updated, pilot_review.prepare_audit(db))
                with db:
                    db.executemany("UPDATE confidence SET audit_reason = ? WHERE sample_id = ?", [
                        ("source", "pilot-81"), ("auth", "pilot-82"), ("disagreement", "pilot-83"),
                    ])
                    db.execute("UPDATE result SET reviewed_label = 'ham' WHERE sample_id = 'pilot-81'")
                updated = pilot_review.prepare_audit(db)
                for sample, reason in (("pilot-81", "source"), ("pilot-82", "auth"),
                                       ("pilot-83", "disagreement")):
                    self.assertEqual(db.execute("SELECT audit_reason FROM confidence WHERE sample_id = ?",
                                                (sample,)).fetchone(), (reason,))
                self.assertEqual(db.execute("SELECT reviewed_label FROM result WHERE sample_id = 'pilot-81'").fetchone(),
                                 ("ham",))
                self.assertEqual(updated, pilot_review.prepare_audit(db))

    def test_manifest_refuses_paths_outside_the_export(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "mail").mkdir()
            manifest = root / "manifest.json"
            manifest.write_text(json.dumps({"source_directory": "mail", "files": [
                {"sample_id": "pilot-01", "relative_path": "../outside.eml"},
            ]}))
            with self.assertRaises(pilot_review.PilotError):
                pilot_review.read_manifest(manifest)

    def test_manifest_accepts_a_batch_of_40_distinct_samples(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "mail").mkdir()
            manifest = root / "manifest.json"
            manifest.write_text(json.dumps({"source_directory": "mail", "files": [
                {"sample_id": f"pilot-{number:02d}", "relative_path": f"{number}.eml"}
                for number in range(11, 51)
            ]}))
            samples, digest = pilot_review.read_manifest(manifest)
            self.assertEqual(len(samples), 40)
            with closing(pilot_review.open_results(root / "batch.sift-review.sqlite3", "rwc")) as db:
                pilot_review.prepare_store(db, digest, "local-qwen", reasoning_off=True)
                self.assertTrue(pilot_review.source_matches(db, digest, "local-qwen"))
                with self.assertRaises(pilot_review.PilotError):
                    pilot_review.prepare_store(db, digest, "local-qwen")
                with db:
                    db.execute("UPDATE run SET signature=? WHERE id=1", (
                        pilot_review.run_signature(digest, "local-qwen", pilot_review.PREVIOUS_PROMPT, True),
                    ))
                self.assertTrue(pilot_review.source_matches(db, digest, "local-qwen"))

    def test_prepare_review_creates_rows_without_reading_mail_or_network(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "mail").mkdir()
            manifest = root / "manifest.json"
            manifest.write_text(json.dumps({"source_directory": "mail", "files": [
                {"sample_id": "pilot-51", "relative_path": "sample.eml"},
            ]}))
            results = root / "human.sift-review.sqlite3"
            args = ["pilot_review.py", "prepare-review", str(manifest), str(results)]
            with patch.object(sys, "argv", args), patch.object(pilot_review.os, "umask"), \
                    patch.object(pilot_review, "read_mail") as read_mail, \
                    patch.object(pilot_review, "HTTPConnection") as connection, redirect_stdout(StringIO()):
                self.assertEqual(pilot_review.main(), 0)
                read_mail.assert_not_called()
                connection.assert_not_called()
            with closing(pilot_review.open_results(results, "rw")) as db:
                self.assertEqual(db.execute("SELECT status, label, reason, reviewed_label FROM result").fetchone(),
                                 ("awaiting_review", None, None, None))
                _, digest = pilot_review.read_manifest(manifest)
                with self.assertRaises(pilot_review.PilotError):
                    pilot_review.prepare_store(db, digest, "local-qwen")


class ReviewScreenTests(unittest.TestCase):
    def streamlit_fixture(self):
        try:
            from streamlit import config
            from streamlit.testing.v1 import AppTest
        except ImportError:
            self.skipTest("Streamlit is installed with requirements-review.txt")

        previous_address = config.get_option("server.address")
        config.set_option("server.address", "127.0.0.1")
        self.addCleanup(config.set_option, "server.address", previous_address)
        tools = Path(__file__).resolve().parents[1] / "tools"
        script_path = patch.object(sys, "path", [str(tools), *sys.path])
        script_path.start()
        self.addCleanup(script_path.stop)
        return AppTest, tools / "pilot_review_app.py"

    def test_real_preview_displays_by_default_and_can_be_hidden(self):
        AppTest, script = self.streamlit_fixture()
        with TemporaryDirectory() as directory:
            root = Path(directory)
            export = root / "export"
            export.mkdir()
            manifest = root / "manifest.json"
            manifest.write_text(json.dumps({"source_directory": "export", "files": [
                {"sample_id": "pilot-01", "relative_path": "sample.eml"},
            ]}))
            _, manifest_hash = pilot_review.read_manifest(manifest)
            message = EmailMessage()
            message["From"] = "sender@example.test"
            message["Subject"] = "Fictional subject"
            message.set_content("Fictional private message")
            (export / "sample.eml").write_bytes(message.as_bytes())

            results = root / "pilot.sift-review.sqlite3"
            with closing(pilot_review.open_results(results, "rwc")) as db:
                pilot_review.prepare_store(db, manifest_hash, "fake-model")
                with db:
                    db.execute("UPDATE run SET signature = ? WHERE id = 1",
                               (pilot_review.run_signature(manifest_hash, "fake-model", pilot_review.LEGACY_PROMPT),))
                    db.execute("INSERT INTO result (sample_id, status, label, reason, truncated) VALUES (?, 'ok', 'ham', 'personal', 0)",
                               ("pilot-01",))
            args = [str(script), str(results), "--manifest", str(manifest), "--model", "fake-model"]
            with patch.object(sys, "argv", args):
                app = AppTest.from_file(script).run()
                self.assertEqual(app.get("code")[0].proto.code_text, "Fictional private message")
                self.assertTrue(any("Fictional subject" in text.value for text in app.text))
                app.checkbox(key="mail-pilot-01").uncheck().run()
                self.assertFalse(app.get("code"))
                self.assertFalse(app.text)
                app.checkbox(key="mail-pilot-01").check().run()
                message.add_alternative(
                    "<p>Fictional HTML body with extra details</p>"
                    "<script>hidden script</script><img src='https://example.test/pixel'>",
                    subtype="html",
                )
                (export / "sample.eml").write_bytes(message.as_bytes())
                app.run()
                self.assertEqual(
                    [item.proto.code_text for item in app.get("code")],
                    ["Fictional HTML body with extra details", "Fictional private message"],
                )
                manifest.write_text(manifest.read_text() + "\n")
                app.run()
                self.assertTrue(app.error)
                self.assertFalse(app.get("code"))
            self.assertNotIn(b"Fictional private message", results.read_bytes())

    def test_review_approves_corrects_and_reopens_deferred_samples(self):
        AppTest, script = self.streamlit_fixture()
        with TemporaryDirectory() as directory:
            results = Path(directory) / "demo.sift-review.sqlite3"
            with closing(pilot_review.open_results(results, "rwc")) as db:
                pilot_review.prepare_store(db, pilot_review.demo_hash(), "fake-local-model")
                with db:
                    db.executemany("INSERT INTO result (sample_id, status, label, reason, truncated) VALUES (?, 'ok', ?, ?, 0)", [
                        ("pilot-01", "ham", "personal"),
                        ("pilot-02", "spam", "unsolicited"),
                        ("pilot-03", "unknown", "insufficient_evidence"),
                    ])
            args = [str(script), str(results), "--demo", "--model", "fake-local-model"]
            with patch.object(sys, "argv", args):
                app = AppTest.from_file(script).run()
                self.assertFalse(app.exception)
                self.assertIn("日曜のお昼", app.get("code")[0].proto.code_text)
                self.assertTrue(any("family@example.test" in text.value for text in app.text))
                app.button(key="approve-pilot-01").click().run()
                self.assertEqual(app.subheader[0].value, "pilot-02")
                self.assertTrue(app.get("code"))
                app.selectbox(key="label-pilot-02").select("marketing").run()
                app.button(key="correct-pilot-02").click().run()
                app.button(key="hold-pilot-03").click().run()
                self.assertFalse(app.exception)
                with closing(pilot_review.open_results(results)) as db:
                    counts = pilot_review.summary(db)
                self.assertEqual(counts["reviewed_labels"], {"ham": 1, "marketing": 1})
                self.assertEqual((counts["corrected"], counts["deferred"]), (1, 1))
                app.button(key="resume-deferred").click().run()
                self.assertEqual(app.subheader[0].value, "pilot-03")
                self.assertFalse(app.exception)
                app.selectbox(key="review-selection").select("pilot-02").run()
                self.assertEqual(app.subheader[0].value, "pilot-02")
                app.selectbox(key="label-pilot-02").select("ham").run()
                app.button(key="correct-pilot-02").click().run()
                self.assertFalse(app.exception)
                with closing(pilot_review.open_results(results)) as db:
                    saved = db.execute("SELECT label, reviewed_label FROM result WHERE sample_id = 'pilot-02'").fetchone()
                self.assertEqual(saved, ("spam", "ham"))

    def test_navigation_returns_from_reviewed_rows_to_pending_rows(self):
        AppTest, script = self.streamlit_fixture()
        with TemporaryDirectory() as directory:
            results = Path(directory) / "demo.sift-review.sqlite3"
            with closing(pilot_review.open_results(results, "rwc")) as db:
                pilot_review.prepare_store(db, "fixture", "fake-local-model")
                with db:
                    db.executemany("""INSERT INTO result (sample_id, status, label, reason, truncated, reviewed_label)
                        VALUES (?, 'ok', 'ham', 'personal', 0, ?)""",
                        [("pilot-09", "ham"), ("pilot-10", None), ("pilot-11", None)])
            with patch.object(sys, "argv", [str(script), str(results)]):
                app = AppTest.from_file(script).run()
                self.assertEqual(app.subheader[0].value, "pilot-10")
                app.button(key="previous-mail").click().run()
                self.assertEqual(app.subheader[0].value, "pilot-09")
                app.button(key="next-mail").click().run()
                self.assertEqual(app.subheader[0].value, "pilot-10")
                app.button(key="next-mail").click().run()
                self.assertEqual(app.subheader[0].value, "pilot-11")
                app.button(key="resume-review").click().run()
                self.assertEqual(app.subheader[0].value, "pilot-10")
                self.assertFalse(app.exception)
            with closing(pilot_review.open_results(results)) as db:
                self.assertEqual(pilot_review.summary(db)["reviewed_labels"], {"ham": 1})

    def test_blind_label_buttons_save_and_advance(self):
        AppTest, script = self.streamlit_fixture()
        with TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "mail"
            source.mkdir()
            ids = ("pilot-01", "pilot-02")
            for index, sample_id in enumerate(ids):
                (source / f"{sample_id}.eml").write_bytes(pilot_review.demo_mail(index).as_bytes())
            manifest = root / "manifest.json"
            manifest.write_text(json.dumps({"source_directory": "mail", "files": [
                {"sample_id": sample_id, "relative_path": f"{sample_id}.eml"} for sample_id in ids
            ]}))
            samples, digest = pilot_review.read_manifest(manifest)
            results = root / "human.sift-review.sqlite3"
            with closing(pilot_review.open_results(results, "rwc")) as db:
                pilot_review.prepare_review(db, samples, digest)
            args = [str(script), str(results), "--manifest", str(manifest), "--blind", "--label-buttons"]
            with patch.object(sys, "argv", args):
                app = AppTest.from_file(script).run()
                self.assertEqual(app.subheader[0].value, ids[0])
                actual = [button.label for button in app.button if (button.key or "").startswith("direct-label-")]
                self.assertEqual(actual, ["ham", "marketing", "spam", "unknown"])
                app.button(key="direct-label-pilot-01-ham").click().run()
                self.assertEqual(app.subheader[0].value, ids[1])
                app.button(key="direct-label-pilot-02-unknown").click().run()
                self.assertTrue(any("All messages reviewed" in element.value for element in app.success))
                self.assertFalse(app.exception)
            with closing(pilot_review.open_results(results)) as db:
                rows = db.execute("SELECT sample_id, reviewed_label FROM result ORDER BY sample_id").fetchall()
                self.assertEqual(rows, [(ids[0], "ham"), (ids[1], "unknown")])

    def test_blind_review_allows_save_without_exposing_model_fields(self):
        AppTest, script = self.streamlit_fixture()
        with TemporaryDirectory() as directory:
            root = Path(directory)
            export = root / "mail"
            export.mkdir()
            (export / "sample.eml").write_bytes(pilot_review.demo_mail(0).as_bytes())
            manifest = root / "manifest.json"
            manifest.write_text(json.dumps({"source_directory": "mail", "files": [
                {"sample_id": "pilot-51", "relative_path": "sample.eml"},
            ]}))
            samples, digest = pilot_review.read_manifest(manifest)
            results = root / "human.sift-review.sqlite3"
            with closing(pilot_review.open_results(results, "rwc")) as db:
                pilot_review.prepare_review(db, samples, digest)
                with db:
                    db.execute("UPDATE result SET status='ok', label='spam', reason='impersonation', truncated=1")
            args = [str(script), str(results), "--manifest", str(manifest), "--blind"]
            with patch.object(sys, "argv", args):
                app = AppTest.from_file(script).run()
                self.assertEqual(app.subheader[0].value, "pilot-51")
                self.assertIn("日曜のお昼", app.get("code")[0].proto.code_text)
                self.assertFalse(any("Model decision" in item.value or "Suspected impersonation" in item.value for item in app.markdown))
                self.assertFalse(any("truncated body" in item.value for item in app.caption))
                self.assertNotIn("Approve model decision", [button.label for button in app.button])
                app.selectbox(key="label-pilot-51").select("ham").run()
                app.button(key="correct-pilot-51").click().run()
                self.assertFalse(app.exception)
            with closing(pilot_review.open_results(results)) as db:
                self.assertEqual(db.execute("SELECT reviewed_label FROM result").fetchone(), ("ham",))
            predicted = root / "model.sift-review.sqlite3"
            with closing(pilot_review.open_results(predicted, "rwc")) as db:
                pilot_review.prepare_store(db, digest, "fake-model")
                with db:
                    db.execute("""INSERT INTO result (sample_id, status, label, reason, truncated)
                        VALUES ('pilot-51', 'ok', 'spam', 'impersonation', 0)""")
            args = [str(script), str(predicted), "--manifest", str(manifest), "--model", "fake-model",
                    "--reference", str(results)]
            with patch.object(sys, "argv", args):
                app = AppTest.from_file(script).run()
                self.assertEqual(app.subheader[0].value, "pilot-51")
                self.assertTrue(any("Model decision" in item.value and "spam" in item.value for item in app.markdown))
                self.assertTrue(any("Confirmed label" in item.value and "ham" in item.value for item in app.markdown))
                self.assertNotIn("Save correction", [button.label for button in app.button])
                self.assertFalse(app.exception)

    def test_lan_review_requires_a_code_before_showing_results(self):
        AppTest, script = self.streamlit_fixture()
        from streamlit import config

        config.set_option("server.address", "192.168.50.12")
        with TemporaryDirectory() as directory:
            results = Path(directory) / "demo.sift-review.sqlite3"
            with closing(pilot_review.open_results(results, "rwc")) as db:
                pilot_review.prepare_store(db, "fixture", "fake-local-model")
                with db:
                    db.execute("""INSERT INTO result (sample_id, status, label, reason, truncated)
                        VALUES ('pilot-01', 'ok', 'ham', 'personal', 0)""")
            args = [str(script), str(results), "--lan"]
            with patch.object(sys, "argv", args), patch.dict(pilot_review.os.environ, {"SIFT_REVIEW_ACCESS_CODE": "local-fixture"}):
                app = AppTest.from_file(script).run()
                self.assertFalse(app.subheader)
                app.text_input[0].input("wrong")
                app.button[0].click().run()
                self.assertFalse(app.subheader)
                self.assertTrue(app.error)
                app.text_input[0].input("local-fixture")
                app.button[0].click().run()
                self.assertEqual(app.subheader[0].value, "pilot-01")
                self.assertFalse(app.exception)

                config.set_option("server.address", "0.0.0.0")
                app = AppTest.from_file(script).run()
                self.assertFalse(app.subheader)
                self.assertTrue(app.error)

    def test_audit_screen_shows_only_selected_messages_and_confidence(self):
        AppTest, script = self.streamlit_fixture()
        with TemporaryDirectory() as directory:
            root = Path(directory)
            export = root / "mail"
            export.mkdir()
            sample_ids = ("pilot-81", "pilot-100", "pilot-101", "pilot-102")
            for sample_id in sample_ids:
                (export / f"{sample_id}.eml").write_bytes(pilot_review.demo_mail(0).as_bytes())
            manifest = root / "manifest.json"
            manifest.write_text(json.dumps({"source_directory": "mail", "files": [
                {"sample_id": sample_id, "relative_path": f"{sample_id}.eml"}
                for sample_id in sample_ids
            ]}))
            _, digest = pilot_review.read_manifest(manifest)
            results = root / "audit.sift-review.sqlite3"
            with closing(pilot_review.open_results(results, "rwc")) as db:
                pilot_review.prepare_store(db, digest, "local-model", confidence_mode=True)
                with db:
                    for sample_id, score, selected in (("pilot-81", 5, None), ("pilot-100", 5, "sample"),
                                                       ("pilot-101", 2, "low"), ("pilot-102", 5, "source")):
                        db.execute("INSERT INTO result (sample_id, status, label, reason, truncated) VALUES (?, 'ok', 'ham', 'personal', 0)",
                                   (sample_id,))
                        db.execute("INSERT INTO confidence VALUES (?, ?, ?)", (sample_id, score, selected))
            args = [str(script), str(results), "--manifest", str(manifest), "--model", "local-model", "--audit"]
            with patch.object(sys, "argv", args):
                app = AppTest.from_file(script).run()
                self.assertFalse(app.exception)
                self.assertEqual(app.subheader[0].value, "pilot-102")
                self.assertTrue(any("From the quarantine folder" in item.value for item in app.caption))
                self.assertEqual(len(app.selectbox(key="review-selection").options), 3)
                app.button(key="approve-pilot-102").click().run()
                self.assertEqual(app.subheader[0].value, "pilot-101")
                self.assertTrue(any("Model confidence 2 / 5" in item.value for item in app.markdown))
                app.button(key="approve-pilot-101").click().run()
                self.assertEqual(app.subheader[0].value, "pilot-100")
                app.checkbox(key="audit-show-all").check().run()
                self.assertEqual(len(app.selectbox(key="review-selection").options), 4)
                app.selectbox(key="review-selection").select("pilot-81").run()
                self.assertEqual(app.subheader[0].value, "pilot-81")
                app.checkbox(key="audit-show-all").uncheck().run()
                self.assertEqual(app.subheader[0].value, "pilot-100")

    def test_bulk_review_displays_suggestions_and_saves_confirmed_labels_together(self):
        AppTest, script = self.streamlit_fixture()
        with TemporaryDirectory() as directory:
            root = Path(directory)
            export = root / "mail"
            export.mkdir()
            sample_ids = ("pilot-01", "pilot-02", "pilot-03")
            for sample_id in sample_ids:
                (export / f"{sample_id}.eml").write_bytes(pilot_review.demo_mail(0).as_bytes())
            manifest = root / "manifest.json"
            manifest.write_text(json.dumps({"source_directory": "mail", "files": [
                {"sample_id": key, "relative_path": f"{key}.eml"} for key in sample_ids
            ]}))
            samples, digest = pilot_review.read_manifest(manifest)
            results = root / "bulk.sift-review.sqlite3"
            with closing(pilot_review.open_results(results, "rwc")) as db:
                pilot_review.prepare_review(db, samples, digest)
            suggestions = root / "suggestions.json"
            suggestions.write_text(json.dumps({"manifest_sha256": digest, "suggestions": {
                "pilot-01": {"label": "ham", "highlights": ["知人から待ち合わせの連絡"]},
                "pilot-02": {"label": "marketing", "highlights": ["新刊トークイベントの告知"]},
            }}))
            args = [str(script), str(results), "--manifest", str(manifest), "--blind",
                    "--suggestions", str(suggestions)]
            with patch.object(sys, "argv", args):
                app = AppTest.from_file(script).run()
                self.assertFalse(app.exception)
                self.assertTrue(any("知人から待ち合わせの連絡" in text.value for text in app.text))
                self.assertEqual(app.radio(key="bulk-0-pilot-01").value, "ham")
                self.assertEqual(app.radio(key="bulk-0-pilot-02").value, "marketing")
                self.assertIsNone(app.radio(key="bulk-0-pilot-03").value)
                with closing(pilot_review.open_results(results)) as db:
                    self.assertEqual(pilot_review.summary(db)["pending"], 3)
                app.radio(key="bulk-0-pilot-02").set_value("ham").run()
                app.button(key="bulk-save").click().run()
                self.assertFalse(app.exception)
                with closing(pilot_review.open_results(results)) as db:
                    chosen = dict(db.execute("SELECT sample_id, reviewed_label FROM result"))
                self.assertEqual(chosen, {"pilot-01": "ham", "pilot-02": "ham", "pilot-03": None})
                self.assertEqual(app.radio(key="bulk-1-pilot-02").value, "ham")
                suggestions.write_text(json.dumps({"manifest_sha256": "wrong", "suggestions": {}}))
                app.run()
                self.assertTrue(app.error)
                self.assertFalse(app.radio)
