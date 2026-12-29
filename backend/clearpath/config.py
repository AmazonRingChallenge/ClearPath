"""Runtime configuration.

Secrets never live in the repo. In AWS they come from one Secrets Manager
secret (JSON with client_id, client_secret, hmac_signing_key), named by
RING_SECRET_ARN. Locally they can come straight from environment variables.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from functools import lru_cache


@dataclass(frozen=True)
class RingCredentials:
    client_id: str
    client_secret: str
    hmac_signing_key: str


@dataclass(frozen=True)
class Settings:
    stage: str
    table_name: str | None
    events_queue_url: str | None
    secret_arn: str | None
    images_bucket: str | None = None
    email_from: str | None = None  # an address verified in SES
    base_url: str | None = None  # where people open ClearPath, for links in emails
    # For the privacy policy, terms and support pages (legal.py). They say "draft" until the date is set.
    support_email: str | None = None
    operator: str | None = None  # the business or person who runs ClearPath
    policy_date: str | None = None  # YYYY-MM-DD, set once the texts are approved
    ai_model: str | None = None  # the model on Amazon Bedrock for the second opinion (ai_check.py); None turns it off
    app_name: str = "ClearPath"
    app_version: str = "0.1.0"

    @property
    def user_agent(self) -> str:
        return f"{self.app_name}/{self.app_version}"


def load_settings() -> Settings:
    return Settings(
        stage=os.environ.get("CLEARPATH_STAGE", "local"),
        table_name=os.environ.get("CLEARPATH_TABLE"),
        events_queue_url=os.environ.get("CLEARPATH_EVENTS_QUEUE_URL"),
        secret_arn=os.environ.get("RING_SECRET_ARN"),
        images_bucket=os.environ.get("CLEARPATH_IMAGES_BUCKET"),
        email_from=os.environ.get("CLEARPATH_EMAIL_FROM"),
        base_url=(os.environ.get("CLEARPATH_BASE_URL") or "").rstrip("/") or None,
        support_email=os.environ.get("CLEARPATH_SUPPORT_EMAIL") or None,
        operator=os.environ.get("CLEARPATH_OPERATOR") or None,
        policy_date=os.environ.get("CLEARPATH_POLICY_DATE") or None,
        ai_model=os.environ.get("CLEARPATH_AI_MODEL") or None,
    )


def missing_settings(settings: Settings) -> list[str]:
    """What production can't do without. The names of the environment variables, never their values."""
    needed = {
        "CLEARPATH_TABLE": settings.table_name,
        "CLEARPATH_EVENTS_QUEUE_URL": settings.events_queue_url,
        "CLEARPATH_IMAGES_BUCKET": settings.images_bucket,
        "RING_SECRET_ARN": settings.secret_arn,
        "CLEARPATH_BASE_URL": settings.base_url and settings.base_url.startswith("https://"),
        "CLEARPATH_SUPPORT_EMAIL": settings.support_email,
        "CLEARPATH_OPERATOR": settings.operator,
        "CLEARPATH_POLICY_DATE": settings.policy_date,
    }
    return [name for name, value in needed.items() if not value]


@lru_cache(maxsize=1)
def load_ring_credentials() -> RingCredentials:
    """Read Ring credentials once per process (cached across Lambda invocations)."""
    secret_arn = os.environ.get("RING_SECRET_ARN")
    if secret_arn:
        import boto3

        raw = boto3.client("secretsmanager").get_secret_value(SecretId=secret_arn)["SecretString"]
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise RuntimeError(
                "The Ring secret must be JSON with client_id, client_secret and hmac_signing_key"
            ) from exc
        missing = [k for k in ("client_id", "client_secret", "hmac_signing_key") if not data.get(k)]
        if missing:
            raise RuntimeError(f"The Ring secret is missing: {', '.join(missing)}")
        return RingCredentials(data["client_id"], data["client_secret"], data["hmac_signing_key"])

    try:
        return RingCredentials(
            client_id=os.environ["RING_CLIENT_ID"],
            client_secret=os.environ["RING_CLIENT_SECRET"],
            hmac_signing_key=os.environ["RING_HMAC_SIGNING_KEY"],
        )
    except KeyError as exc:
        raise RuntimeError(
            f"Missing {exc.args[0]}. Set RING_SECRET_ARN, or RING_CLIENT_ID, "
            "RING_CLIENT_SECRET and RING_HMAC_SIGNING_KEY for local runs."
        ) from None
