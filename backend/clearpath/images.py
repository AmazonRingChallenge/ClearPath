"""Where captured camera images are kept.

Images live in one private S3 bucket:

  images/<account>/<device>/<taken_ms>.jpg      every captured image
  reference/<account>/<device>/<taken_ms>.jpg   copies the resident approved as "route clear"

  deletions/<reference>.json                    proof of a deletion, without the account id

The deletion records are here as well as in the table, because a table that is restored from a
backup has the deleted accounts in it again (docs/OPERATIONS.md says how to delete them again).

The bucket's lifecycle rule deletes images/ after a few days (set in infra or in
the console). It must not cover reference/, which is kept while the route uses it, or deletions/.
Everything for an account goes when the resident removes ClearPath.
Camera images are sensitive: never log them, and never make them public.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Iterator
from typing import Protocol
from urllib.parse import quote

log = logging.getLogger(__name__)


def account_prefix(account_id: str) -> str:
    return f"images/{quote(account_id, safe='')}/"


def reference_prefix(account_id: str) -> str:
    return f"reference/{quote(account_id, safe='')}/"


def reference_key(account_id: str, camera: str, taken_ms: int) -> str:
    return f"{reference_prefix(account_id)}{camera}/{taken_ms}.jpg"


def picture_key(account_id: str, camera: str, taken_ms: int) -> str:
    """`camera` is what camera_id builds from the device and component ids."""
    return f"{account_prefix(account_id)}{camera}/{taken_ms}.jpg"


def _parse_pictures(account_id: str, keys: list[str]) -> list[tuple[str, int]]:
    pictures = []
    for key in keys:
        camera, _, name = key.removeprefix(account_prefix(account_id)).rpartition("/")
        taken = name.removesuffix(".jpg")
        if camera and taken.isdigit():
            pictures.append((camera, int(taken)))
    return pictures


def camera_id(device_id: str, component_id: str | None = None) -> str:
    camera = quote(device_id, safe="")
    if component_id is not None:
        camera += f"/{quote(component_id, safe='')}"
    return camera


def image_key(account_id: str, device_id: str, taken_ms: int, component_id: str | None = None) -> str:
    """Built from when the image was taken, so saving the same image twice overwrites it."""
    return picture_key(account_id, camera_id(device_id, component_id), taken_ms)


def _camera_prefixes(account_id: str, camera: str) -> tuple[str, str]:
    return f"{account_prefix(account_id)}{camera}/", f"{reference_prefix(account_id)}{camera}/"


class ImageStore(Protocol):
    def put(self, key: str, content: bytes) -> None: ...
    def ping(self) -> None: ...  # raises if pictures can't be reached
    def list_pictures(self, account_id: str) -> list[tuple[str, int]]: ...  # (camera, taken_ms)
    def get_picture(self, account_id: str, camera: str, taken_ms: int) -> bytes | None: ...
    def put_reference(self, account_id: str, camera: str, taken_ms: int, content: bytes) -> None: ...
    def get_reference(self, account_id: str, camera: str, taken_ms: int) -> bytes | None: ...
    def delete_reference(self, account_id: str, camera: str, taken_ms: int) -> None: ...
    def delete_camera(self, account_id: str, camera: str) -> None: ...  # its pictures and approved ones
    def delete_picture(self, account_id: str, camera: str, taken_ms: int) -> None: ...
    # With `before` (epoch seconds), only what was saved before that.
    def delete_account(self, account_id: str, before: int | None = None) -> None: ...
    def put_deletion_record(self, reference: str, record: dict) -> None: ...
    def deletion_records(self) -> list[dict]: ...


class MemoryImageStore:
    """Tests and local runs: keeps images in a dict."""

    def __init__(self) -> None:
        self.images: dict[str, bytes] = {}
        self.saved: dict[str, float] = {}
        self.records: dict[str, dict] = {}

    def ping(self) -> None:
        pass

    def put(self, key: str, content: bytes) -> None:
        self.images[key] = content
        self.saved[key] = time.time()

    def list_pictures(self, account_id: str) -> list[tuple[str, int]]:
        return _parse_pictures(account_id, [k for k in self.images if k.startswith(account_prefix(account_id))])

    def get_picture(self, account_id: str, camera: str, taken_ms: int) -> bytes | None:
        return self.images.get(picture_key(account_id, camera, taken_ms))

    def put_reference(self, account_id: str, camera: str, taken_ms: int, content: bytes) -> None:
        self.put(reference_key(account_id, camera, taken_ms), content)

    def get_reference(self, account_id: str, camera: str, taken_ms: int) -> bytes | None:
        return self.images.get(reference_key(account_id, camera, taken_ms))

    def delete_reference(self, account_id: str, camera: str, taken_ms: int) -> None:
        self.images.pop(reference_key(account_id, camera, taken_ms), None)

    def delete_camera(self, account_id: str, camera: str) -> None:
        prefixes = _camera_prefixes(account_id, camera)
        self.images = {k: v for k, v in self.images.items() if k[: k.rfind("/") + 1] not in prefixes}

    def delete_picture(self, account_id: str, camera: str, taken_ms: int) -> None:
        self.images.pop(picture_key(account_id, camera, taken_ms), None)

    def delete_account(self, account_id: str, before: int | None = None) -> None:
        prefixes = (account_prefix(account_id), reference_prefix(account_id))
        kept = {k for k in self.images if before is not None and self.saved.get(k, 0) >= before}
        self.images = {k: v for k, v in self.images.items() if k in kept or not k.startswith(prefixes)}

    def put_deletion_record(self, reference: str, record: dict) -> None:
        self.records[reference] = record

    def deletion_records(self) -> list[dict]:
        return list(self.records.values())


class S3ImageStore:
    def __init__(self, bucket: str, client=None) -> None:
        if client is None:
            import boto3

            client = boto3.client("s3")
        self.client = client
        self.bucket = bucket

    def ping(self) -> None:
        self.client.list_objects_v2(Bucket=self.bucket, MaxKeys=1, Prefix="images/")

    def put(self, key: str, content: bytes) -> None:
        self.client.put_object(Bucket=self.bucket, Key=key, Body=content, ContentType="image/jpeg")

    def _keys(self, prefix: str, before: int | None = None) -> Iterator[list[str]]:
        """Keys under a prefix, up to 1,000 at a time."""
        for page in self.client.get_paginator("list_objects_v2").paginate(Bucket=self.bucket, Prefix=prefix):
            found = page.get("Contents", [])
            if keys := [o["Key"] for o in found if before is None or o["LastModified"].timestamp() < before]:
                yield keys

    def _get(self, key: str) -> bytes | None:
        try:
            return self.client.get_object(Bucket=self.bucket, Key=key)["Body"].read()
        except self.client.exceptions.NoSuchKey:
            return None

    def list_pictures(self, account_id: str) -> list[tuple[str, int]]:
        return [p for keys in self._keys(account_prefix(account_id)) for p in _parse_pictures(account_id, keys)]

    def get_picture(self, account_id: str, camera: str, taken_ms: int) -> bytes | None:
        return self._get(picture_key(account_id, camera, taken_ms))

    def put_reference(self, account_id: str, camera: str, taken_ms: int, content: bytes) -> None:
        result = self.client.put_object(
            Bucket=self.bucket,
            Key=reference_key(account_id, camera, taken_ms),
            Body=content,
            ContentType="image/jpeg",
        )
        # S3 only sends this when a lifecycle rule is going to delete the object.
        if result.get("Expiration"):
            log.error("the reference image will expire: limit the bucket's lifecycle rule to the images/ prefix")

    def get_reference(self, account_id: str, camera: str, taken_ms: int) -> bytes | None:
        return self._get(reference_key(account_id, camera, taken_ms))

    def delete_reference(self, account_id: str, camera: str, taken_ms: int) -> None:
        self.client.delete_object(Bucket=self.bucket, Key=reference_key(account_id, camera, taken_ms))

    def delete_camera(self, account_id: str, camera: str) -> None:
        for prefix in _camera_prefixes(account_id, camera):
            self._delete_prefix(prefix, only_here=True)

    def delete_picture(self, account_id: str, camera: str, taken_ms: int) -> None:
        self.client.delete_object(Bucket=self.bucket, Key=picture_key(account_id, camera, taken_ms))

    def delete_account(self, account_id: str, before: int | None = None) -> None:
        for prefix in (account_prefix(account_id), reference_prefix(account_id)):
            self._delete_prefix(prefix, before=before)

    def put_deletion_record(self, reference: str, record: dict) -> None:
        body = json.dumps(record).encode()
        self.client.put_object(
            Bucket=self.bucket, Key=f"deletions/{reference}.json", Body=body, ContentType="application/json"
        )

    def deletion_records(self) -> list[dict]:
        return [json.loads(self._get(key) or b"{}") for keys in self._keys("deletions/") for key in keys]

    def _delete_prefix(self, prefix: str, only_here: bool = False, before: int | None = None) -> None:
        """`only_here` leaves out what is deeper: a device's other cameras are at <device>/<camera>/."""
        for page in self._keys(prefix, before):
            keys = [{"Key": key} for key in page if not only_here or "/" not in key.removeprefix(prefix)]
            if not keys:
                continue
            result = self.client.delete_objects(Bucket=self.bucket, Delete={"Objects": keys, "Quiet": True})
            if result.get("Errors"):
                # Raise so the event is retried: a removal must not leave images behind.
                raise RuntimeError(f"{len(result['Errors'])} images could not be deleted")
