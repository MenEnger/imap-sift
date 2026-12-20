from datetime import timedelta, timezone
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from tools.eml_inventory import inventory, read_headers


class HeaderReadTests(unittest.TestCase):
    def test_stops_at_header_separator(self):
        for newline in (b"\n", b"\r\n"):
            with self.subTest(newline=newline):
                headers = b"Subject: test" + newline + b" folded" + newline
                body = b"Date: 1 Jan 2025 00:00:00 +0000" + newline
                source = BytesIO(headers + newline + body)
                self.assertEqual(read_headers(source), (headers, "ok"))
                self.assertEqual(source.tell(), len(headers + newline))

    def test_stops_at_first_invalid_header_line_without_separator(self):
        headers = b"Subject: test\n"
        invalid_line = b"This is not a header.\n"
        source = BytesIO(headers + invalid_line + b"Message-ID: <body@example.test>\n")
        self.assertEqual(read_headers(source), (headers, "invalid_header_line"))
        self.assertEqual(source.tell(), len(headers + invalid_line))


class InventoryTests(unittest.TestCase):
    def test_reports_aggregate_counts_without_messages_or_identifiers(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            for folder in ("inbox", "quarantine"):
                export = root / folder
                export.mkdir()
                (export / "individual.EML").write_bytes(
                    b"Date: 31 Dec 2025 16:00:00 +0000\r\n"
                    b"Message-ID: <private@example.test>\r\n"
                    b"Subject: private subject\r\n\r\nprivate body"
                )
            (root / "inbox" / "no-date.eml").write_bytes(
                b"Message-ID: \xff\r\n\r\nDate: 31 Dec 2025 16:00:00 +0000"
            )
            report = inventory(root, timezone(timedelta(hours=9)))

        self.assertEqual(report["files"], 3)
        inbox = report["folders"]["inbox"]
        self.assertEqual(inbox["date_header_by_month"], {"2026-01": 1})
        self.assertEqual(inbox["date_status"]["missing"], 1)
        self.assertEqual(inbox["message_id_status"]["invalid_or_multiple"], 1)
        self.assertEqual(report["repeated_message_ids"]["groups_across_folders"], 1)
        rendered = json.dumps(report)
        for private_value in ("individual.EML", "private subject", "private body", "private@example.test"):
            self.assertNotIn(private_value, rendered)
