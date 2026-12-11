"""Run the API locally with in-memory storage: `python -m clearpath.local`.

Useful for working on pages and webhook handling. Real account linking needs
the deployed HTTPS URLs, because Ring won't call back to localhost.
"""

from __future__ import annotations

import os

import uvicorn

from .app import Deps, create_app
from .config import load_ring_credentials, load_settings
from .events import MemoryEventQueue
from .ring_client import RingClient
from .store import MemoryStore


def main() -> None:
    creds = load_ring_credentials()
    deps = Deps(
        store=MemoryStore(),
        queue=MemoryEventQueue(),
        ring=RingClient(creds.client_id, creds.client_secret, load_settings().user_agent),
        creds=creds,
    )
    uvicorn.run(create_app(deps), host="127.0.0.1", port=int(os.environ.get("PORT", "8000")))


if __name__ == "__main__":
    main()
