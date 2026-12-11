#!/usr/bin/env python3
"""List Ring devices and save the latest image from each camera.

Use it on the development Ring account to see how fresh motion-triggered
images really are, which decides what "persistent" can mean for ClearPath.

Token sources (pick one):
  --account-id ID     read the linked token from the deployed DynamoDB table
                      (needs AWS credentials, CLEARPATH_TABLE and RING_SECRET_ARN
                      or RING_CLIENT_ID/RING_CLIENT_SECRET/RING_HMAC_SIGNING_KEY);
                      refreshes and saves the rotated pair when needed
  RING_ACCESS_TOKEN   an access token in the environment, with --account-id for
                      a stable Hardware_Id (no refresh)

Examples:
  python scripts/ring_images.py --account-id <id> --hours 6 --out images/
  RING_ACCESS_TOKEN=... python scripts/ring_images.py --account-id <id> --list-only

Images are written to --out (default ./ring-images, which git ignores).
Treat them as sensitive and delete them when you're done.
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from clearpath.config import load_settings  # noqa: E402
from clearpath.ring_client import RingAuth, RingClient, RingError  # noqa: E402


def build_auth(account_id: str) -> tuple[RingClient, RingAuth]:
    settings = load_settings()
    token = os.environ.get("RING_ACCESS_TOKEN")
    if token:
        # Client credentials aren't needed for plain API calls with a ready token.
        ring = RingClient(os.environ.get("RING_CLIENT_ID", "unused"), "unused", settings.user_agent)
        return ring, RingAuth.for_account(token, account_id)

    from clearpath.config import load_ring_credentials
    from clearpath.store import DynamoStore
    from clearpath.tokens import get_valid_auth

    if not settings.table_name:
        sys.exit("Set CLEARPATH_TABLE (or RING_ACCESS_TOKEN) first.")
    creds = load_ring_credentials()
    ring = RingClient(creds.client_id, creds.client_secret, settings.user_agent)
    return ring, get_valid_auth(DynamoStore(settings.table_name), ring, account_id)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--account-id", required=True, help="Ring account id (from the link logs or DynamoDB)")
    parser.add_argument("--hours", type=float, default=24, help="look back this many hours (max 24)")
    parser.add_argument("--out", default="ring-images", help="folder for downloaded images")
    parser.add_argument("--list-only", action="store_true", help="list devices without downloading")
    args = parser.parse_args()

    ring, auth = build_auth(args.account_id)
    devices = ring.list_devices(auth)
    if not devices:
        print("No devices shared with ClearPath on this account.")
        return

    print(f"{'name':28} {'online':7} {'camera':7} {'e2ee':5} id")
    for d in devices:
        print(f"{str(d['name'])[:28]:28} {str(d['online']):7} {str(d['has_camera']):7} {str(d['e2e_encrypted']):5} {d['id']}")
    if args.list_only:
        return

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    end_ms = int(time.time() * 1000)
    start_ms = end_ms - int(min(args.hours, 24) * 3600 * 1000)
    for d in devices:
        if not d["has_camera"]:
            continue  # sensors have no media endpoints
        if d["e2e_encrypted"]:
            print(f"- {d['name']}: end-to-end encrypted, images can't be read (expected)")
            continue
        try:
            img = ring.download_image(auth, d["id"], start_ms=start_ms, end_ms=end_ms)
        except RingError as exc:
            print(f"- {d['name']}: no image ({exc.status})")
            continue
        ext = "png" if img.content_type == "image/png" else "jpg"
        taken = (
            datetime.fromtimestamp(img.timestamp_ms / 1000, tz=timezone.utc)
            if img.timestamp_ms
            else None
        )
        age = f"{(end_ms - img.timestamp_ms) / 60000:.0f} min old" if img.timestamp_ms else "age unknown"
        path = out / f"{d['id'][:16]}-{img.timestamp_ms or end_ms}.{ext}"
        path.write_bytes(img.content)
        print(f"- {d['name']}: saved {path} ({len(img.content)} bytes, taken {taken or '?'}, {age})")


if __name__ == "__main__":
    main()
