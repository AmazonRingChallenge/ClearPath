"""Persistence for Ring tokens, walking routes, sign-ins, webhook de-duplication and refresh locks.

DynamoDB single-table layout (PK / SK):

  ACCOUNT#<ring_account_id> / PENDING        tokens between exchange and link (15 min TTL)
  ACCOUNT#<ring_account_id> / TOKEN          the linked account's current token pair
  ACCOUNT#<ring_account_id> / REFRESH_LOCK   short lease so only one refresh runs at a time
  ACCOUNT#<ring_account_id> / SESSION#<hash>     a browser the resident is signed in on (TTL)
  ACCOUNT#<ring_account_id> / ROUTE#<camera>     the walking route drawn for a camera
  ACCOUNT#<ring_account_id> / WATCH#<camera>     what is new on that route, and for how long
  ACCOUNT#<ring_account_id> / ALERTS             the address alerts go to, and how often
  ACCOUNT#<ring_account_id> / FINDING#<id>       a possible obstruction, for the history page (TTL)
  WEBHOOK#<request_id>      / SEEN           de-duplication marker (2 day TTL)

`status` ("pending" or "linked") is indexed by StatusIndex so pending links
can be matched against a nonce and linked accounts can be refreshed in bulk.
Only the data needed is stored: no name, and no email address unless the resident gives one
for alerts. Images are kept in S3 (images.py), not here.
"""

from __future__ import annotations

import copy
import hashlib
import json
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field, replace
from typing import Protocol

PENDING_TTL_SECONDS = 15 * 60
WEBHOOK_TTL_SECONDS = 2 * 24 * 60 * 60
# How long the history goes back. Counted from when a finding was last seen or ended.
FINDING_DAYS = 30


@dataclass
class TokenRecord:
    account_id: str
    access_token: str
    refresh_token: str
    expires_at: int  # epoch seconds
    updated_at: int  # epoch seconds
    account_identifier: str = "ClearPath account"  # masked label Ring shows the resident


@dataclass
class WalkingRoute:
    account_id: str
    camera: str  # device id, plus /component for devices with several cameras (see images.image_key)
    taken_ms: int  # the approved reference image
    points: list[tuple[float, float]]  # polygon corners, as shares of the image's width and height
    updated_at: int  # epoch seconds
    also_clear: list[int] = field(default_factory=list)  # more approved pictures, for other light

    @property
    def version(self) -> str:
        """Changes whenever the route or an approved picture does, so older findings no longer apply."""
        parts = json.dumps([self.updated_at, self.taken_ms, self.points, self.also_clear])
        return hashlib.sha256(parts.encode()).hexdigest()[:16]


@dataclass
class WatchedThing:
    """Something that isn't in the approved pictures (see obstructions.py)."""

    mask: str  # the spot it covers, packed
    first_ms: int
    seen_ms: int  # the newest picture that shows it
    counted_ms: int  # the newest one that counted as a sighting
    shift: tuple[int, int]
    box: list[float]  # left, top, right, bottom in that picture, as shares of its width and height
    sightings: int = 1
    covered: int = 0  # pictures in a row where something was in front of it
    flagged_ms: int = 0  # when it became a possible obstruction; 0 if it isn't one


@dataclass
class RouteWatch:
    account_id: str
    camera: str
    route_version: str
    last_ms: int  # the newest picture looked at
    checked_ms: int = 0  # the newest one that could be compared
    problem: str | None = None  # why the newest one couldn't be: moved, night, dark
    problem_count: int = 0
    things: list[WatchedThing] = field(default_factory=list)
    version: int = 0  # for conditional writes


@dataclass
class AlertSettings:
    """Email alerts to the resident (see alerts.py and alert_pages.py)."""

    account_id: str
    link_token: str  # in the links of every email we send; see alerts.py for what it allows
    email: str | None = None  # confirmed with a code
    enabled: bool = False
    every_days: int = 1  # at most one alert in this many days
    last_sent_at: int = 0  # epoch seconds
    alerted: dict[str, int] = field(default_factory=dict)  # camera -> flagged_ms of the newest thing told about
    # A code we emailed, to confirm `code_email` or to sign in. Hashing six digits would hide nothing.
    code: str | None = None
    code_for: str = ""  # "address" or "sign-in"
    code_email: str = ""
    code_until: int = 0
    code_tries: int = 0
    mails_at: list[int] = field(default_factory=list)  # codes and test emails, to limit how many we send
    version: int = 0  # for conditional writes


@dataclass
class Finding:
    """One possible obstruction, from being flagged until it's gone. Times and a spot, no picture."""

    account_id: str
    id: str  # starts with flagged_ms, so ids sort by time
    camera: str
    first_ms: int  # the first picture that showed it
    flagged_ms: int
    seen_ms: int  # the newest picture that shows it; the picture itself is deleted after 7 days
    box: list[float]  # as in WatchedThing
    ended_ms: int = 0  # 0 while it's still there
    ended: str | None = None  # cleared: a picture showed the route clear. dismissed: the resident
    # said nothing was there. restarted: the route or its approved pictures changed.

    @property
    def expires_at(self) -> int:
        return (self.ended_ms or self.seen_ms) // 1000 + FINDING_DAYS * 24 * 60 * 60


class Store(Protocol):
    def put_pending(self, record: TokenRecord) -> None: ...
    def list_pending(self) -> list[TokenRecord]: ...
    def promote_pending(self, account_id: str) -> TokenRecord | None: ...
    def get_linked(self, account_id: str) -> TokenRecord | None: ...
    def list_linked(self) -> list[TokenRecord]: ...
    def replace_linked(self, record: TokenRecord, expected_refresh_token: str) -> bool: ...
    def acquire_refresh_lock(self, account_id: str, lease_seconds: int) -> str | None: ...
    def release_refresh_lock(self, account_id: str, owner: str) -> None: ...
    def mark_webhook_seen(self, request_id: str) -> bool: ...
    def unmark_webhook_seen(self, request_id: str) -> None: ...
    def put_session(self, account_id: str, token_hash: str, seconds: int) -> None: ...
    def has_session(self, account_id: str, token_hash: str) -> bool: ...
    def delete_session(self, account_id: str, token_hash: str) -> None: ...
    def put_route(self, route: WalkingRoute) -> WalkingRoute | None: ...  # returns the one it replaced
    def list_routes(self, account_id: str) -> list[WalkingRoute]: ...
    def get_watch(self, account_id: str, camera: str) -> RouteWatch | None: ...
    def put_watch(self, watch: RouteWatch, expected_version: int) -> bool: ...  # 0 means none exists yet
    def get_alerts(self, account_id: str) -> AlertSettings | None: ...
    def put_alerts(self, settings: AlertSettings) -> bool: ...  # False if someone else saved first
    def put_finding(self, finding: Finding) -> None: ...  # new, or seen again; never reopens an ended one
    def end_finding(self, account_id: str, finding_id: str, ended_ms: int, ended: str) -> bool: ...  # False if it had
    def get_finding(self, account_id: str, finding_id: str) -> Finding | None: ...
    def list_findings(self, account_id: str) -> list[Finding]: ...  # newest first
    def delete_account(self, account_id: str) -> None: ...


# ── In-memory store (tests and local runs) ─────────────────────────────────


class MemoryStore:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.pending: dict[str, tuple[TokenRecord, int]] = {}
        self.linked: dict[str, TokenRecord] = {}
        self.locks: dict[str, tuple[str, float]] = {}
        self.webhooks: set[str] = set()
        self.sessions: dict[tuple[str, str], float] = {}
        self.routes: dict[tuple[str, str], WalkingRoute] = {}
        self.watches: dict[tuple[str, str], RouteWatch] = {}
        self.alerts: dict[str, AlertSettings] = {}
        self.findings: dict[tuple[str, str], Finding] = {}

    def put_pending(self, record: TokenRecord) -> None:
        with self._lock:
            self.pending[record.account_id] = (record, int(time.time()) + PENDING_TTL_SECONDS)

    def list_pending(self) -> list[TokenRecord]:
        now = time.time()
        with self._lock:
            return [r for r, ttl in self.pending.values() if ttl > now]

    def promote_pending(self, account_id: str) -> TokenRecord | None:
        with self._lock:
            entry = self.pending.pop(account_id, None)
            if not entry or entry[1] <= time.time():
                return None
            self.linked[account_id] = entry[0]
            return entry[0]

    def get_linked(self, account_id: str) -> TokenRecord | None:
        with self._lock:
            return self.linked.get(account_id)

    def list_linked(self) -> list[TokenRecord]:
        with self._lock:
            return list(self.linked.values())

    def replace_linked(self, record: TokenRecord, expected_refresh_token: str) -> bool:
        with self._lock:
            current = self.linked.get(record.account_id)
            if not current or current.refresh_token != expected_refresh_token:
                return False
            self.linked[record.account_id] = record
            return True

    def acquire_refresh_lock(self, account_id: str, lease_seconds: int) -> str | None:
        with self._lock:
            held = self.locks.get(account_id)
            if held and held[1] > time.time():
                return None
            owner = uuid.uuid4().hex
            self.locks[account_id] = (owner, time.time() + lease_seconds)
            return owner

    def release_refresh_lock(self, account_id: str, owner: str) -> None:
        with self._lock:
            if self.locks.get(account_id, ("",))[0] == owner:
                del self.locks[account_id]

    def mark_webhook_seen(self, request_id: str) -> bool:
        with self._lock:
            if request_id in self.webhooks:
                return False
            self.webhooks.add(request_id)
            return True

    def unmark_webhook_seen(self, request_id: str) -> None:
        with self._lock:
            self.webhooks.discard(request_id)

    def put_session(self, account_id: str, token_hash: str, seconds: int) -> None:
        with self._lock:
            self.sessions[account_id, token_hash] = time.time() + seconds

    def has_session(self, account_id: str, token_hash: str) -> bool:
        with self._lock:
            return self.sessions.get((account_id, token_hash), 0) > time.time()

    def delete_session(self, account_id: str, token_hash: str) -> None:
        with self._lock:
            self.sessions.pop((account_id, token_hash), None)

    def put_route(self, route: WalkingRoute) -> WalkingRoute | None:
        with self._lock:
            old = self.routes.get((route.account_id, route.camera))
            self.routes[route.account_id, route.camera] = route
            return old

    def list_routes(self, account_id: str) -> list[WalkingRoute]:
        with self._lock:
            return [r for (owner, _), r in self.routes.items() if owner == account_id]

    def get_watch(self, account_id: str, camera: str) -> RouteWatch | None:
        with self._lock:
            return self.watches.get((account_id, camera))

    def put_watch(self, watch: RouteWatch, expected_version: int) -> bool:
        with self._lock:
            current = self.watches.get((watch.account_id, watch.camera))
            if (current.version if current else 0) != expected_version:
                return False
            self.watches[watch.account_id, watch.camera] = watch
            return True

    def get_alerts(self, account_id: str) -> AlertSettings | None:
        with self._lock:
            return copy.deepcopy(self.alerts.get(account_id))

    def put_alerts(self, settings: AlertSettings) -> bool:
        with self._lock:
            current = self.alerts.get(settings.account_id)
            if (current.version if current else 0) != settings.version:
                return False
            self.alerts[settings.account_id] = replace(settings, version=settings.version + 1)
            return True

    def put_finding(self, finding: Finding) -> None:
        with self._lock:
            current = self.findings.get((finding.account_id, finding.id))
            if current is None or (not current.ended_ms and current.seen_ms <= finding.seen_ms):
                self.findings[finding.account_id, finding.id] = finding

    def end_finding(self, account_id: str, finding_id: str, ended_ms: int, ended: str) -> bool:
        with self._lock:
            current = self.findings.get((account_id, finding_id))
            if current is None or current.ended_ms:
                return False
            self.findings[account_id, finding_id] = replace(current, ended_ms=ended_ms, ended=ended)
            return True

    def get_finding(self, account_id: str, finding_id: str) -> Finding | None:
        with self._lock:
            found = self.findings.get((account_id, finding_id))
        return found if found and found.expires_at > time.time() else None

    def list_findings(self, account_id: str) -> list[Finding]:
        with self._lock:
            found = [f for (owner, _), f in self.findings.items() if owner == account_id and f.expires_at > time.time()]
        return sorted(found, key=lambda f: f.id, reverse=True)

    def delete_account(self, account_id: str) -> None:
        with self._lock:
            self.pending.pop(account_id, None)
            self.linked.pop(account_id, None)
            self.locks.pop(account_id, None)
            self.alerts.pop(account_id, None)
            self.sessions = {k: v for k, v in self.sessions.items() if k[0] != account_id}
            self.routes = {k: v for k, v in self.routes.items() if k[0] != account_id}
            self.watches = {k: v for k, v in self.watches.items() if k[0] != account_id}
            self.findings = {k: v for k, v in self.findings.items() if k[0] != account_id}


# ── DynamoDB store ─────────────────────────────────────────────────────────


def _pk(account_id: str) -> str:
    return f"ACCOUNT#{account_id}"


class DynamoStore:
    def __init__(self, table_name: str, table=None) -> None:
        if table is None:
            import boto3

            table = boto3.resource("dynamodb").Table(table_name)
        self.table = table
        from boto3.dynamodb.conditions import Attr, Key

        self._Attr, self._Key = Attr, Key
        from botocore.exceptions import ClientError

        self._ClientError = ClientError

    def _conditional_failed(self, exc: Exception) -> bool:
        return (
            isinstance(exc, self._ClientError)
            and exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException"
        )

    @staticmethod
    def _to_record(item: dict) -> TokenRecord:
        return TokenRecord(
            account_id=item["account_id"],
            access_token=item["access_token"],
            refresh_token=item["refresh_token"],
            expires_at=int(item["expires_at"]),
            updated_at=int(item["updated_at"]),
            account_identifier=item.get("account_identifier", "ClearPath account"),
        )

    def put_pending(self, record: TokenRecord) -> None:
        self.table.put_item(
            Item={
                "PK": _pk(record.account_id),
                "SK": "PENDING",
                "status": "pending",
                "ttl": int(time.time()) + PENDING_TTL_SECONDS,
                **asdict(record),
            }
        )

    def _query_status(self, status: str) -> list[dict]:
        items, kwargs = [], {"IndexName": "StatusIndex", "KeyConditionExpression": self._Key("status").eq(status)}
        while True:
            page = self.table.query(**kwargs)
            items.extend(page.get("Items", []))
            if "LastEvaluatedKey" not in page:
                return items
            kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]

    def list_pending(self) -> list[TokenRecord]:
        # TTL deletion is lazy, so filter expired items ourselves.
        now = int(time.time())
        return [self._to_record(i) for i in self._query_status("pending") if int(i.get("ttl", 0)) > now]

    def promote_pending(self, account_id: str) -> TokenRecord | None:
        try:
            old = self.table.delete_item(
                Key={"PK": _pk(account_id), "SK": "PENDING"},
                ConditionExpression=self._Attr("ttl").gt(int(time.time())),
                ReturnValues="ALL_OLD",
            ).get("Attributes")
        except Exception as exc:
            if self._conditional_failed(exc):
                return None
            raise
        if not old:
            return None
        record = self._to_record(old)
        self.table.put_item(Item={"PK": _pk(account_id), "SK": "TOKEN", "status": "linked", **asdict(record)})
        return record

    def get_linked(self, account_id: str) -> TokenRecord | None:
        item = self.table.get_item(Key={"PK": _pk(account_id), "SK": "TOKEN"}, ConsistentRead=True).get("Item")
        return self._to_record(item) if item else None

    def list_linked(self) -> list[TokenRecord]:
        return [self._to_record(i) for i in self._query_status("linked")]

    def replace_linked(self, record: TokenRecord, expected_refresh_token: str) -> bool:
        try:
            self.table.put_item(
                Item={"PK": _pk(record.account_id), "SK": "TOKEN", "status": "linked", **asdict(record)},
                ConditionExpression=self._Attr("refresh_token").eq(expected_refresh_token),
            )
            return True
        except Exception as exc:
            if self._conditional_failed(exc):
                return False
            raise

    def acquire_refresh_lock(self, account_id: str, lease_seconds: int) -> str | None:
        owner, now = uuid.uuid4().hex, int(time.time())
        try:
            self.table.put_item(
                Item={
                    "PK": _pk(account_id),
                    "SK": "REFRESH_LOCK",
                    "owner": owner,
                    "lease_until": now + lease_seconds,
                    "ttl": now + lease_seconds + 3600,
                },
                ConditionExpression=self._Attr("PK").not_exists() | self._Attr("lease_until").lt(now),
            )
            return owner
        except Exception as exc:
            if self._conditional_failed(exc):
                return None
            raise

    def release_refresh_lock(self, account_id: str, owner: str) -> None:
        try:
            self.table.delete_item(
                Key={"PK": _pk(account_id), "SK": "REFRESH_LOCK"},
                ConditionExpression=self._Attr("owner").eq(owner),
            )
        except Exception as exc:
            if not self._conditional_failed(exc):
                raise

    def mark_webhook_seen(self, request_id: str) -> bool:
        try:
            self.table.put_item(
                Item={"PK": f"WEBHOOK#{request_id}", "SK": "SEEN", "ttl": int(time.time()) + WEBHOOK_TTL_SECONDS},
                ConditionExpression=self._Attr("PK").not_exists(),
            )
            return True
        except Exception as exc:
            if self._conditional_failed(exc):
                return False
            raise

    def unmark_webhook_seen(self, request_id: str) -> None:
        self.table.delete_item(Key={"PK": f"WEBHOOK#{request_id}", "SK": "SEEN"})

    def put_session(self, account_id: str, token_hash: str, seconds: int) -> None:
        self.table.put_item(
            Item={"PK": _pk(account_id), "SK": f"SESSION#{token_hash}", "ttl": int(time.time()) + seconds}
        )

    def has_session(self, account_id: str, token_hash: str) -> bool:
        key = {"PK": _pk(account_id), "SK": f"SESSION#{token_hash}"}
        item = self.table.get_item(Key=key, ConsistentRead=True).get("Item")
        return bool(item) and int(item["ttl"]) > time.time()

    def delete_session(self, account_id: str, token_hash: str) -> None:
        self.table.delete_item(Key={"PK": _pk(account_id), "SK": f"SESSION#{token_hash}"})

    @staticmethod
    def _to_route(item: dict) -> WalkingRoute:
        return WalkingRoute(
            account_id=item["account_id"],
            camera=item["camera"],
            taken_ms=int(item["taken_ms"]),
            points=[(x, y) for x, y in json.loads(item["points"])],
            updated_at=int(item["updated_at"]),
            also_clear=[int(ms) for ms in item.get("also_clear", [])],
        )

    def put_route(self, route: WalkingRoute) -> WalkingRoute | None:
        # Points are saved as JSON because DynamoDB's client doesn't accept floats.
        item = {**asdict(route), "points": json.dumps(route.points)}
        old = self.table.put_item(
            Item={"PK": _pk(route.account_id), "SK": f"ROUTE#{route.camera}", **item}, ReturnValues="ALL_OLD"
        ).get("Attributes")
        return self._to_route(old) if old else None

    def list_routes(self, account_id: str) -> list[WalkingRoute]:
        condition = self._Key("PK").eq(_pk(account_id)) & self._Key("SK").begins_with("ROUTE#")
        # A home has a handful of cameras, far below the 1 MB that one query returns.
        page = self.table.query(KeyConditionExpression=condition, ConsistentRead=True)
        return [self._to_route(i) for i in page["Items"]]

    def get_watch(self, account_id: str, camera: str) -> RouteWatch | None:
        key = {"PK": _pk(account_id), "SK": f"WATCH#{camera}"}
        item = self.table.get_item(Key=key, ConsistentRead=True).get("Item")
        if not item:
            return None
        data = json.loads(item["data"])
        things = [WatchedThing(**{**t, "shift": tuple(t["shift"])}) for t in data.pop("things")]
        return RouteWatch(**data, things=things)

    def put_watch(self, watch: RouteWatch, expected_version: int) -> bool:
        # One JSON field, like a route's points. Only the version is needed on its own.
        item = {
            "PK": _pk(watch.account_id),
            "SK": f"WATCH#{watch.camera}",
            "version": watch.version,
            "data": json.dumps(asdict(watch)),
        }
        unchanged = self._Attr("version").eq(expected_version) if expected_version else self._Attr("PK").not_exists()
        try:
            self.table.put_item(Item=item, ConditionExpression=unchanged)
            return True
        except Exception as exc:
            if self._conditional_failed(exc):
                return False
            raise

    def get_alerts(self, account_id: str) -> AlertSettings | None:
        item = self.table.get_item(Key={"PK": _pk(account_id), "SK": "ALERTS"}, ConsistentRead=True).get("Item")
        return AlertSettings(**json.loads(item["data"])) if item else None

    def put_alerts(self, settings: AlertSettings) -> bool:
        new = replace(settings, version=settings.version + 1)
        item = {
            "PK": _pk(new.account_id),
            "SK": "ALERTS",
            "version": new.version,
            "data": json.dumps(asdict(new)),
        }
        # An existing version must still be there, so this can't bring back a deleted account.
        unchanged = self._Attr("version").eq(settings.version) if settings.version else self._Attr("PK").not_exists()
        try:
            self.table.put_item(Item=item, ConditionExpression=unchanged)
            return True
        except Exception as exc:
            if self._conditional_failed(exc):
                return False
            raise

    def put_finding(self, finding: Finding) -> None:
        item = {
            "PK": _pk(finding.account_id),
            "SK": f"FINDING#{finding.id}",
            **asdict(finding),
            "box": json.dumps(finding.box),
            "ttl": finding.expires_at,
        }
        still_open = self._Attr("ended_ms").eq(0) & self._Attr("seen_ms").lte(finding.seen_ms)
        try:
            self.table.put_item(Item=item, ConditionExpression=self._Attr("PK").not_exists() | still_open)
        except Exception as exc:
            if not self._conditional_failed(exc):
                raise

    def end_finding(self, account_id: str, finding_id: str, ended_ms: int, ended: str) -> bool:
        try:
            self.table.update_item(
                Key={"PK": _pk(account_id), "SK": f"FINDING#{finding_id}"},
                UpdateExpression="SET ended_ms = :ms, ended = :how, #ttl = :ttl",
                ExpressionAttributeNames={"#ttl": "ttl"},
                ExpressionAttributeValues={
                    ":ms": ended_ms,
                    ":how": ended,
                    ":ttl": ended_ms // 1000 + FINDING_DAYS * 24 * 60 * 60,
                },
                # Also false for an item that isn't there, so this never brings back deleted data.
                ConditionExpression=self._Attr("ended_ms").eq(0),
            )
            return True
        except Exception as exc:
            if self._conditional_failed(exc):
                return False
            raise

    @staticmethod
    def _to_finding(item: dict) -> Finding:
        times = {name: int(item[name]) for name in ("first_ms", "flagged_ms", "seen_ms", "ended_ms")}
        return Finding(
            item["account_id"], item["id"], item["camera"], box=json.loads(item["box"]), ended=item["ended"], **times
        )

    def get_finding(self, account_id: str, finding_id: str) -> Finding | None:
        key = {"PK": _pk(account_id), "SK": f"FINDING#{finding_id}"}
        item = self.table.get_item(Key=key, ConsistentRead=True).get("Item")
        found = self._to_finding(item) if item else None
        return found if found and found.expires_at > time.time() else None  # TTL deletion is lazy

    def list_findings(self, account_id: str) -> list[Finding]:
        condition = self._Key("PK").eq(_pk(account_id)) & self._Key("SK").begins_with("FINDING#")
        kwargs = {"KeyConditionExpression": condition, "ConsistentRead": True, "ScanIndexForward": False}
        findings: list[Finding] = []
        while True:
            page = self.table.query(**kwargs)
            findings.extend(self._to_finding(i) for i in page["Items"])
            if "LastEvaluatedKey" not in page:
                break
            kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]
        return [f for f in findings if f.expires_at > time.time()]

    def delete_account(self, account_id: str) -> None:
        """Delete every item stored for this Ring account."""
        kwargs = {"KeyConditionExpression": self._Key("PK").eq(_pk(account_id)), "ProjectionExpression": "PK, SK"}
        while True:
            page = self.table.query(**kwargs)
            with self.table.batch_writer() as batch:
                for item in page.get("Items", []):
                    batch.delete_item(Key={"PK": item["PK"], "SK": item["SK"]})
            if "LastEvaluatedKey" not in page:
                return
            kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]
