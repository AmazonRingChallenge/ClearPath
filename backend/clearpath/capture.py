"""Getting a real picture from the camera after a motion event.

Ring can't take a picture on demand. It hands back images the camera already
captured, mostly around motion, and one may not be ready the moment the webhook
arrives. So we ask for the latest image since the motion started, wait a little
and ask again if there isn't one, and then leave the event on the queue so SQS
brings it back a few minutes later.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from .images import ImageStore, camera_id, image_key
from .ring_client import Image, RelinkRequired, RingClient, RingError
from .store import Store
from .tokens import get_valid_auth

if TYPE_CHECKING:
    from .alerts import ObstructionAlerts
    from .obstructions import ObstructionFinder

log = logging.getLogger(__name__)

RETRY_DELAYS_SECONDS = (3, 7, 15)
# Don't start another attempt with less time than this left in the Lambda run.
MIN_SECONDS_PER_ATTEMPT = 40
# The camera's clock and the event's can differ slightly.
WINDOW_LEAD_MS = 5_000
MAX_WINDOW_MS = 24 * 60 * 60 * 1000  # Ring's limit for latest_in_range

# Nothing recorded in the window yet (416), recording not ready (425), or rate limited (429).
# Ring's 404 means the device is unknown, so it isn't here.
_TRY_AGAIN = {416, 425, 429}


class ImageNotReady(Exception):
    """No image yet. Raised so SQS delivers the event again later."""


def _is_retryable(exc: RingError) -> bool:
    return exc.status in _TRY_AGAIN or exc.status >= 500


def _to_ms(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


class ImageCapture:
    def __init__(
        self,
        store: Store,
        ring: RingClient,
        images: ImageStore | None,
        sleep: Callable[[float], None] = time.sleep,
        now: Callable[[], float] = time.time,
        finder: ObstructionFinder | None = None,
        alerts: ObstructionAlerts | None = None,
    ) -> None:
        self.store = store
        self.ring = ring
        self.images = images
        self.sleep = sleep
        self.now = now
        self.finder = finder
        self.alerts = alerts

    def after_motion(
        self,
        account_id: str,
        device_id: str,
        event_ms: Any,
        *,
        component_id: str | None = None,
        last_attempt: bool = False,
        seconds_left: Callable[[], float] = lambda: float("inf"),
    ) -> str | None:
        """Fetch and save the latest image since the motion. Returns its key, if saved."""
        ids = {"account_id": account_id, "device": device_id}
        camera = camera_id(device_id, component_id)
        if self._is_off(account_id, camera):
            log.info("no image: the resident turned this camera off", extra=ids)
            return None
        start_ms = (_to_ms(event_ms) or int(self.now() * 1000)) - WINDOW_LEAD_MS
        try:
            image = self._fetch(account_id, device_id, start_ms, component_id, seconds_left)
        except RelinkRequired:
            log.warning("no image: the account needs relinking", extra=ids)
            return None
        except ImageNotReady as exc:
            if last_attempt:
                log.warning("no image: gave up after several tries", extra={**ids, "reason": str(exc)})
                return None
            log.info("no image yet; will try again in a few minutes", extra={**ids, "reason": str(exc)})
            raise
        except RingError as exc:
            # Bad request, no permission or blocked (406): trying again won't help.
            log.error("no image: Ring refused the request", extra={**ids, "status": exc.status, "reason": str(exc)})
            return None

        if not image.content.startswith(b"\xff\xd8\xff"):
            # With end-to-end encryption on, Ring still answers 200 but the content can't be read.
            log.warning(
                "no image: the content isn't a readable JPEG (is end-to-end encryption on?)",
                extra={**ids, "content_type": image.content_type, "bytes": len(image.content)},
            )
            return None

        taken_ms = image.timestamp_ms or int(self.now() * 1000)
        details = {
            **ids,
            "bytes": len(image.content),
            "taken_ms": image.timestamp_ms,
            "origin": image.origin,
            "seconds_after_motion": round((taken_ms - start_ms - WINDOW_LEAD_MS) / 1000, 1),
        }
        if self.images is None:
            log.warning("image captured but not saved: CLEARPATH_IMAGES_BUCKET is not set", extra=details)
            return None
        if self.store.get_linked(account_id) is None:
            # The resident removed ClearPath while we were fetching. Keep nothing.
            log.info("image discarded: the account is no longer linked", extra=ids)
            return None
        if self._is_off(account_id, camera):
            log.info("image discarded: the resident just turned this camera off", extra=ids)
            return None
        key = image_key(account_id, device_id, taken_ms, component_id)
        self.images.put(key, image.content)
        if self.store.get_linked(account_id) is None:
            # Everything was deleted while this was saving, so delete this one too.
            self.images.delete_account(account_id)
            log.info("image discarded: the account is no longer linked", extra=ids)
            return None
        log.info("image captured", extra={**details, "key": key})
        if self.finder:
            try:
                for watch in self.finder.check(account_id, camera, taken_ms, image.content):
                    if self.alerts:
                        self.alerts.after_check(watch)
            except Exception:
                # The picture is saved. Raising would only make the queue fetch it again.
                log.exception("route check failed", extra=ids)
        return key

    def _is_off(self, account_id: str, camera: str) -> bool:
        choice = self.store.get_camera(account_id, camera)
        return bool(choice and choice.off)

    def _fetch(
        self,
        account_id: str,
        device_id: str,
        start_ms: int,
        component_id: str | None,
        seconds_left: Callable[[], float],
    ) -> Image:
        reason = "not enough time left in this run"
        force_refresh = False
        delays = iter((0, *RETRY_DELAYS_SECONDS))
        delay = next(delays)
        while True:
            if seconds_left() - delay < MIN_SECONDS_PER_ATTEMPT:
                raise ImageNotReady(reason)
            if delay:
                self.sleep(delay)
            end_ms = min(int(self.now() * 1000), start_ms + MAX_WINDOW_MS)
            try:
                auth = get_valid_auth(self.store, self.ring, account_id, force_refresh=force_refresh)
                return self.ring.download_image(
                    auth, device_id, start_ms=start_ms, end_ms=end_ms, component_id=component_id
                )
            except RingError as exc:
                if exc.status == 401 and not force_refresh:
                    # The token stopped working early: get a new one and ask again straight away.
                    force_refresh, delay = True, 0
                    continue
                force_refresh = False
                if not _is_retryable(exc):
                    raise
                reason = str(exc)
                try:
                    delay = next(delays)
                except StopIteration:
                    raise ImageNotReady(reason) from exc
                if exc.retry_after and exc.retry_after.isdigit():
                    delay = max(delay, int(exc.retry_after))
