"""Our own messages on the events queue, next to Ring's. Ring's event types never contain a dot.

  FINISH_DELETION   deletion.py: finish deleting an account
  CHECK_PICTURE     capture.py: compare a saved picture again, because the first time failed
  REMINDERS         reminders.py: what is due now for one home
  REFRESH           tokens.py: renew one account's tokens
  FAN_OUT           handlers.py: go on sending one message for each home

Work for every home is one message per home. So one slow or failing home holds up nobody else,
and each is tried again by itself.
"""

from __future__ import annotations

from typing import Any

FINISH_DELETION = "clearpath.finish_deletion"
CHECK_PICTURE = "clearpath.check_picture"
REMINDERS = "clearpath.reminders"
REFRESH = "clearpath.refresh"
FAN_OUT = "clearpath.fan_out"


def job(kind: str, account_id: str | None = None, /, **attributes: Any) -> dict[str, Any]:
    return {"meta": {"account_id": account_id}, "data": {"type": kind, "attributes": attributes}}
