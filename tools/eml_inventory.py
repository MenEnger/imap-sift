"""Summarize an EML export using message headers only."""

import argparse
from collections import Counter, defaultdict
from datetime import timezone, tzinfo
from email.parser import BytesHeaderParser
from email.utils import parsedate_to_datetime
import json
import os
from pathlib import Path
import re
from typing import BinaryIO
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


HEADER_LIMIT = 256 * 1024
HEADER_FIELD = re.compile(rb"[!-9;-~]+:")
MESSAGE_ID = re.compile(r"<[^<>@\s]+@[^<>@\s]+>")


def read_headers(source: BinaryIO) -> tuple[bytes, str]:
    """Stop at the first empty line. Never pass the body to the parser."""
    headers = bytearray()
    while len(headers) < HEADER_LIMIT:
        line = source.readline(HEADER_LIMIT - len(headers) + 1)
        if line in (b"\r\n", b"\n"):
            return bytes(headers), "ok" if headers else "empty_headers"
        if not line:
            return bytes(headers), "missing_separator" if headers else "empty_file"
        if len(headers) + len(line) >= HEADER_LIMIT:
            break
        if not HEADER_FIELD.match(line) and not (headers and line.startswith((b" ", b"\t"))):
            return bytes(headers), "invalid_header_line"
        headers.extend(line)
    return b"", "header_limit"


def date_month(values: list[str], month_zone: tzinfo) -> tuple[str, str | None]:
    if not values:
        return "missing", None
    if len(values) != 1:
        return "multiple", None
    try:
        parsed = parsedate_to_datetime(values[0])
        if parsed.tzinfo is None:
            return "unknown_offset", None
        local_date = parsed.astimezone(month_zone)
        return "dated", f"{local_date.year:04d}-{local_date.month:02d}"
    except (ValueError, OverflowError):
        return "invalid", None


def inventory(root: Path, month_zone: tzinfo) -> dict:
    parser = BytesHeaderParser()
    by_folder = defaultdict(lambda: {
        "files": 0,
        "header_status": Counter(),
        "date_status": Counter(),
        "date_header_by_month": Counter(),
        "message_id_status": Counter(),
    })
    message_ids: dict[str, Counter] = defaultdict(Counter)
    walk_errors = 0

    def count_walk_error(_error: OSError) -> None:
        nonlocal walk_errors
        walk_errors += 1

    for directory, _, names in os.walk(root, onerror=count_walk_error):
        parent = Path(directory)
        for name in names:
            path = parent / name
            if path.suffix.lower() != ".eml" or path.is_symlink() or not path.is_file():
                continue
            folder_name = parent.relative_to(root).as_posix()
            folder = by_folder[folder_name]
            folder["files"] += 1
            try:
                with path.open("rb") as source:
                    header_bytes, status = read_headers(source)
            except OSError:
                folder["header_status"]["unreadable"] += 1
                continue

            message = parser.parsebytes(header_bytes)
            if status == "ok" and message.defects:
                status = "malformed_headers"
            folder["header_status"][status] += 1
            if status in {"empty_file", "empty_headers", "header_limit"}:
                continue

            dates = []
            ids = []
            for field, value in message.raw_items():
                field = field.lower()
                if field == "date":
                    dates.append(value)
                elif field == "message-id":
                    ids.append(value.strip())

            date_status, month = date_month(dates, month_zone)
            folder["date_status"][date_status] += 1
            if month is not None:
                folder["date_header_by_month"][month] += 1

            if not ids:
                folder["message_id_status"]["missing"] += 1
            elif len(ids) != 1 or not ids[0].isascii() or not MESSAGE_ID.fullmatch(ids[0]):
                folder["message_id_status"]["invalid_or_multiple"] += 1
            else:
                folder["message_id_status"]["counted"] += 1
                message_ids[ids[0]][folder_name] += 1

    duplicates = Counter()
    repeated_files_by_folder = Counter()
    for locations in message_ids.values():
        count = locations.total()
        if count > 1:
            duplicates["groups"] += 1
            duplicates["files_in_groups"] += count
            duplicates["groups_across_folders"] += len(locations) > 1
            repeated_files_by_folder.update(locations)
    return {
        "files": sum(folder["files"] for folder in by_folder.values()),
        "walk_errors": walk_errors,
        "folders": dict(by_folder),
        "repeated_message_ids": {
            "groups": duplicates["groups"],
            "files_in_groups": duplicates["files_in_groups"],
            "groups_across_folders": duplicates["groups_across_folders"],
            "files_in_groups_by_folder": repeated_files_by_folder,
        },
    }


def main() -> None:
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("root", type=Path, help="root of the EML export")
    cli.add_argument("--timezone", default="UTC", help="timezone used to group dates by month")
    args = cli.parse_args()
    if not args.root.is_dir():
        cli.error("root must be a directory")
    try:
        month_zone = timezone.utc if args.timezone == "UTC" else ZoneInfo(args.timezone)
    except (ValueError, ZoneInfoNotFoundError):
        cli.error("unknown timezone or missing timezone database")
    report = inventory(args.root, month_zone)
    print(json.dumps({"month_timezone": args.timezone, **report}, ensure_ascii=False,
                     indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
