"""Getting a real picture from the camera after a motion event.

Ring can't take a picture on demand. It hands back images the camera already
captured, mostly around motion, and one may not be ready the moment the webhook
arrives. So we ask for the latest image since the motion started, wait a little
and ask again if there isn't one, and then leave the event on the queue so SQS
brings it back a few minutes later.

Only cameras the resident chose are asked (cameras.py). That is checked before asking Ring, and again
after saving, so switching a camera off or removing ClearPath leaves nothing behind.

If comparing a saved picture fails, a message on the queue tries it again from the saved copy, and one
that keeps failing ends up in the dead-letter queue, where an alarm sees it.
"""

from __future__ import annotations

import logging
import math
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from . import metrics
from .cameras import Permission, device_of, is_off, permission
from .deletion import forget_if_gone
from .events import EventQueue
from .images import ImageStore, camera_id, picture_key
from .jobs import CHECK_PICTURE, job
from .ring_client import Image, RelinkRequired, RingClient, RingError
from .store import Camera, Store
from .tokens import get_valid_auth

if TYPE_CHECKING:
    from .obstructions import ObstructionFinder
    from .reminders import Reminders
    from .store import RouteWatch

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
CHECK_AGAIN_SECONDS = 60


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
        alerts: Reminders | None = None,
        queue: EventQueue | None = None,
    ) -> None:
        self.store = store
        self.ring = ring
        self.images = images
        self.sleep = sleep
        self.now = now
        self.finder = finder
        self.alerts = alerts
        self.queue = queue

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
        link = self.store.get_linked(account_id)
        if link is None:
            log.info("no image: the account isn't connected", extra=ids)
            return None
        moved_ms = _to_ms(event_ms) or int(self.now() * 1000)
        if moved_ms < link.installed_at * 1000:
            log.info("no image: from before ClearPath was connected", extra=ids)
            return None
        allowed = permission(self.store, account_id, camera, self.now())
        if allowed is None:
            self._not_chosen(account_id, camera, ids)
            return None
        start_ms = max(moved_ms - WINDOW_LEAD_MS, link.installed_at * 1000)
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
            "seconds_after_motion": round((taken_ms - moved_ms) / 1000, 1),
        }
        if self.images is None:
            log.warning("image captured but not saved: CLEARPATH_IMAGES_BUCKET is not set", extra=details)
            return None
        if permission(self.store, account_id, camera, self.now()) != allowed:
            log.info("image discarded: the resident just turned this camera off or removed ClearPath", extra=ids)
            return None
        key = picture_key(account_id, camera, taken_ms)
        self.images.put(key, image.content)
        if self._withdrawn(account_id, camera, taken_ms, allowed):
            log.info("image discarded: the resident just turned this camera off or removed ClearPath", extra=ids)
            return None
        log.info("image captured", extra=details)
        try:
            self._check(account_id, camera, taken_ms, image.content, seconds_left)
        except Exception:
            # The picture is saved. Raising would fetch it again, so only the comparison is repeated.
            log.exception("route check failed; it will be tried again", extra=ids)
            if self.queue is None:
                raise
            again = job(CHECK_PICTURE, account_id, camera=camera, taken_ms=taken_ms)
            self.queue.send(again, delay_seconds=CHECK_AGAIN_SECONDS)
        if self._withdrawn(account_id, camera, taken_ms, allowed):
            log.info("image discarded: the resident just turned this camera off or removed ClearPath", extra=ids)
            return None
        return key

    def check_again(
        self, account_id: str, camera: str, taken_ms: int, seconds_left: Callable[[], float] = lambda: math.inf
    ) -> None:
        """Raises if it fails again, so the queue keeps trying."""
        if self.images is None or permission(self.store, account_id, camera, self.now()) is None:
            return
        content = self.images.get_picture(account_id, camera, taken_ms)
        if content is None:
            log.info("not checked again: the picture has been deleted", extra={"account_id": account_id})
            return
        self._check(account_id, camera, taken_ms, content, seconds_left)

    def _check(
        self, account_id: str, camera: str, taken_ms: int, content: bytes, seconds_left: Callable[[], float]
    ) -> None:
        if self.finder is None:
            return

        def tell(watch: RouteWatch) -> None:
            if self.alerts:
                self.alerts.after_check(watch)

        try:
            self.finder.check(account_id, camera, taken_ms, content, tell, seconds_left)
        except Exception:
            metrics.count("ChecksFailed")
            raise

    def _not_chosen(self, account_id: str, camera: str, ids: dict) -> None:
        if is_off(self.store, account_id, camera):
            if self.images:
                # Nothing should be left. This is for a run that was cut off between saving and looking again.
                self.images.delete_camera(account_id, camera)
            log.info("no image: the resident turned this camera off", extra=ids)
            return
        # So it can be chosen, also if Ring's list of devices doesn't have it.
        self.store.note_camera(Camera(account_id, camera))
        forget_if_gone(self.store, self.images, account_id)
        log.info("no image: the resident hasn't chosen this camera", extra=ids)

    def _withdrawn(self, account_id: str, camera: str, taken_ms: int, allowed: Permission) -> bool:
        """Whether the resident changed their mind while this ran. If so, the picture is gone again."""
        now = permission(self.store, account_id, camera, self.now())
        if now == allowed:
            return False
        gone = not any(self.store.get_camera(account_id, c) for c in {camera, device_of(camera)})  # at Ring (worker.py)
        if now is None and not gone and self.store.get_linked(account_id) and not is_off(self.store, account_id, camera):
            # Only the days for choosing a picture ran out, or the route was removed. The usual 7 days apply.
            return False
        self.images.delete_picture(account_id, camera, taken_ms)
        forget_if_gone(self.store, self.images, account_id)
        return True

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
