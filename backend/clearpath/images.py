"""Where captured camera images are kept.

Images live in one private S3 bucket, under images/<account>/<device>/. The
bucket's lifecycle rule deletes them after a few days (set in infra or in the
console), and everything for an account goes when the resident removes ClearPath.
Camera images are sensitive: never log them, and never make them public.
"""

from __future__ import annotations

from typing import Protocol
from urllib.parse import quote


def account_prefix(account_id: str) -> str:
    return f"images/{quote(account_id, safe='')}/"


def image_key(account_id: str, device_id: str, taken_ms: int, component_id: str | None = None) -> str:
    """Built from when the image was taken, so saving the same image twice overwrites it."""
    camera = quote(device_id, safe="")
    if component_id is not None:
        camera += f"/{quote(component_id, safe='')}"
    return f"{account_prefix(account_id)}{camera}/{taken_ms}.jpg"


class ImageStore(Protocol):
    def put(self, key: str, content: bytes) -> None: ...
    def delete_account(self, account_id: str) -> None: ...


class MemoryImageStore:
    """Tests: keeps images in a dict."""

    def __init__(self) -> None:
        self.images: dict[str, bytes] = {}

    def put(self, key: str, content: bytes) -> None:
        self.images[key] = content

    def delete_account(self, account_id: str) -> None:
        prefix = account_prefix(account_id)
        self.images = {k: v for k, v in self.images.items() if not k.startswith(prefix)}


class S3ImageStore:
    def __init__(self, bucket: str, client=None) -> None:
        if client is None:
            import boto3

            client = boto3.client("s3")
        self.client = client
        self.bucket = bucket

    def put(self, key: str, content: bytes) -> None:
        self.client.put_object(Bucket=self.bucket, Key=key, Body=content, ContentType="image/jpeg")

    def delete_account(self, account_id: str) -> None:
        pages = self.client.get_paginator("list_objects_v2").paginate(
            Bucket=self.bucket, Prefix=account_prefix(account_id)
        )
        for page in pages:
            keys = [{"Key": o["Key"]} for o in page.get("Contents", [])]
            if not keys:
                continue
            result = self.client.delete_objects(Bucket=self.bucket, Delete={"Objects": keys, "Quiet": True})
            if result.get("Errors"):
                # Raise so the event is retried: a removal must not leave images behind.
                raise RuntimeError(f"{len(result['Errors'])} images could not be deleted")
