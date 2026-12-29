"""Run the API locally with in-memory storage: `python -m clearpath.local`.

Useful for working on pages and webhook handling. Real account linking needs
the deployed HTTPS URLs, because Ring won't call back to localhost.

To try the walking-route page without Ring or AWS, point CLEARPATH_SAMPLE_PICTURES
at a folder of .jpg files and open http://localhost:8000/local/sign-in. That
address exists only here, never in the deployed app. Emails are printed, not sent.
"""

from __future__ import annotations

import os
import time
from pathlib import Path

import uvicorn
from fastapi import FastAPI
from fastapi.responses import RedirectResponse

from .app import Deps, create_app
from .config import RingCredentials, load_ring_credentials, load_settings
from .emails import Email, MemoryEmailSender
from .events import MemoryEventQueue
from .images import MemoryImageStore, image_key
from .push import MemoryPushSender
from .ring_client import RingClient
from .sessions import sign_in
from .store import MemoryStore, TokenRecord

SAMPLE_ACCOUNT = "sample-account"


class PrintingEmailSender(MemoryEmailSender):
    def send(self, email: Email) -> bool:
        print(f"\n--- Email to {email.to}: {email.subject}\n{email.text}---\n", flush=True)
        return super().send(email)


def create_local_app(sample_pictures: str | None) -> FastAPI:
    creds = RingCredentials("sample", "sample", "sample") if sample_pictures else load_ring_credentials()
    store, images = MemoryStore(), MemoryImageStore()
    app = create_app(
        Deps(
            store=store,
            queue=MemoryEventQueue(),
            ring=RingClient(creds.client_id, creds.client_secret, load_settings().user_agent),
            creds=creds,
            images=images,
            emails=PrintingEmailSender(),
            push=MemoryPushSender(),
            ai=bool(load_settings().ai_model),
            base_url=f"http://localhost:{os.environ.get('PORT', '8000')}",
        )
    )
    if sample_pictures:
        store.linked[SAMPLE_ACCOUNT] = TokenRecord(SAMPLE_ACCOUNT, "", "", 0, 0, "s***e@example.com")
        now_ms = int(time.time() * 1000)
        for i, path in enumerate(sorted(Path(sample_pictures).glob("*.jpg"))):
            images.put(image_key(SAMPLE_ACCOUNT, "sample-camera", now_ms - i * 3_600_000), path.read_bytes())

        @app.get("/local/sign-in")
        def local_sign_in() -> RedirectResponse:
            response = RedirectResponse("/routes")
            sign_in(store, response, SAMPLE_ACCOUNT)
            return response

    return app


def main() -> None:
    app = create_local_app(os.environ.get("CLEARPATH_SAMPLE_PICTURES"))
    uvicorn.run(app, host="127.0.0.1", port=int(os.environ.get("PORT", "8000")))


if __name__ == "__main__":
    main()
