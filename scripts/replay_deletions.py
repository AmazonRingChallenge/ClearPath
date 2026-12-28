#!/usr/bin/env python3
"""Delete accounts again after the table was restored from a backup.

A backup still has the accounts that were deleted after it was made. The images bucket keeps a record of
every deletion for 2 years, so this finds them. Run it on the restored table before ClearPath uses that
table (docs/OPERATIONS.md, "Restoring a backup"):

    export CLEARPATH_TABLE=<the restored table> CLEARPATH_IMAGES_BUCKET=<the images bucket>
    python scripts/replay_deletions.py            shows what it would delete
    python scripts/replay_deletions.py --delete   deletes it
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Iterator
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from clearpath.config import load_settings  # noqa: E402
from clearpath.deletion import delete_again  # noqa: E402
from clearpath.images import S3ImageStore  # noqa: E402
from clearpath.store import DynamoStore  # noqa: E402


def accounts(table) -> Iterator[str]:
    """Everyone the table has something about, connected or not."""
    seen, start = set(), {}
    while True:
        page = table.scan(ProjectionExpression="PK", **start)
        for item in page["Items"]:
            kind, _, account_id = item["PK"].partition("#")
            if kind == "ACCOUNT" and account_id not in seen:
                seen.add(account_id)
                yield account_id
        if "LastEvaluatedKey" not in page:
            return
        start = {"ExclusiveStartKey": page["LastEvaluatedKey"]}


def main() -> None:
    parser = argparse.ArgumentParser(description="Delete accounts again after restoring a backup")
    parser.add_argument("--delete", action="store_true", help="really delete them")
    really = parser.parse_args().delete
    settings = load_settings()
    if not settings.table_name or not settings.images_bucket:
        sys.exit("Set CLEARPATH_TABLE and CLEARPATH_IMAGES_BUCKET first.")
    store = DynamoStore(settings.table_name)
    found = delete_again(store, S3ImageStore(settings.images_bucket), accounts(store.table), really=really)
    for reference in found:
        print(("deleted again: " if really else "would delete: ") + reference)
    print(f"{len(found)} accounts" + ("" if really or not found else ". Run it again with --delete."))


if __name__ == "__main__":
    main()
